import re
import threading
from dataclasses import dataclass, field
from functools import partial, wraps
from typing import Annotated, Literal

from agents import RunContextWrapper, function_tool
from agents.exceptions import ModelBehaviorError
from pydantic import Field, NonNegativeInt, PositiveInt

from issue_bot.models import ToolInputError
from issue_bot.snapshots import VERSIONS, Snapshots, Version
from loader import iter_data_lines, parse_raw_line, reload_schools
from query import lookup_oiers, lookup_schools, search_schools as search_school_names
from tools.school_check import collect_groups

_REPOSITORY_LOCK = threading.Lock()
RecordLimit = Annotated[int, Field(ge=0, le=200)]


@dataclass
class QuerySession:
    snapshots: Snapshots
    cache: dict = field(default_factory=dict)

    def lookup(self, version, query, **args):
        files = self.snapshots.files(version)
        key = (files, query, tuple(args.items()))
        if key not in self.cache:
            self.cache[key] = query(raw_file=files.raw, school_file=files.school, **args)
        return self.cache[key]

    def school_result(self, version, tool, matched, details):
        status = "符合期望" if matched else "不符合期望"
        return f"## {VERSIONS[version]} · 学校核对 · {status}\n\n{details}"


def _tool_error(_ctx, error: Exception) -> str:
    if isinstance(error, ToolInputError):
        detail = re.sub(r"\x1b\[[0-9;]*m", "", str(error))
        return f"调用未成功，请核对参数后重试。{detail[:500]}"
    if isinstance(error, ModelBehaviorError):
        return "工具参数格式不正确，请按工具定义检查 JSON、必填字段、类型和取值范围后重试。"
    raise error


def repo_tool(func=None, *, is_enabled=True):
    if func is None:
        return partial(repo_tool, is_enabled=is_enabled)

    @wraps(func)
    def run(*args, **kwargs):
        # 学校注册表由生成器全局共享。
        with _REPOSITORY_LOCK:
            return func(*args, **kwargs)

    return function_tool(run, failure_error_function=_tool_error, is_enabled=is_enabled)


def _page(total, offset, limit):
    if not limit:
        return f"共 {total} 条，仅显示摘要"
    if offset >= total:
        return f"共 {total} 条，本页无记录"
    end = min(total, offset + limit)
    more = f"，下一页 offset={end}" if end < total else ""
    return f"共 {total} 条，第 {offset + 1}–{end} 条{more}"


def _table(header, rows):
    def row(values):
        return "| " + " | ".join(str(v).replace("|", "\\|").replace("\n", " ") for v in values) + " |"

    return "\n".join([row(header), row(["---"] * len(header)), *(row(values) for values in rows)])


def _records(profile, offset, limit):
    lines = [_page(profile["record_count"], offset, limit)]
    rows = []
    for r in profile["records"]:
        school = r["original_school_name"]
        if school != r["school_name"]:
            school += " → " + r["school_name"]
        if r["school_resolution"] == "global_fallback":
            school += "（全局回退）"
        rows.append(
            (
                r["physical_line"],
                r["name"],
                r["contest"],
                r["award"],
                r["grade"],
                r["gender"],
                r["score"],
                r["province"],
                school,
                r["school_id"],
                r["school_province"],
                r["identifier"] or "空",
            )
        )
    if rows:
        headers = "物理行 姓名 比赛 奖项 年级 性别 分数 参赛省 学校 学校ID 所在地 标识符".split()
        keep, common = [], []
        for i, label in enumerate(headers):
            if label == "姓名" and "uid" in profile:
                continue
            if label in ("学校ID", "所在地") and "id" in profile:
                continue
            if len(rows) > 1 and label not in ("物理行", "比赛", "奖项") and len({r[i] for r in rows}) == 1:
                if rows[0][i] != "":
                    common.append(f"{label} {rows[0][i]}")
            else:
                keep.append(i)
        if common:
            lines.append("本页共用　" + " · ".join(common))
        lines.append(_table([headers[i] for i in keep], [[r[i] for i in keep] for r in rows]))
    return "\n\n".join(lines)


def _oiers(session, version, offset, limit, **args):
    data = session.lookup(version, lookup_oiers, offset=offset, limit=limit, **args)
    title = f"## {VERSIONS[version]} · 选手\n\n"
    if not data["matches"]:
        return title + (
            "该 UID 已失效，请按姓名查询"
            if data["requests"][0]["status"] == "not_current_uid"
            else "未找到选手"
        )
    return title + "\n\n".join(
        f"### {p['name']} · UID {p['uid']} · 估计初中入学年份 {p['estimated_enrollment_year']}\n\n"
        + _records(p, offset, limit)
        for p in data["matches"]
    )


@repo_tool
def get_oier(
    ctx: RunContextWrapper[QuerySession],
    uid: PositiveInt,
    version: Version = "base",
    offset: NonNegativeInt = 0,
    limit: RecordLimit = 100,
) -> str:
    """按 UID 查询选手及参赛记录。limit 为 0 时仅返回摘要。"""
    return _oiers(ctx.context, version, offset, limit, uids=(uid,))


@repo_tool
def find_oiers(
    ctx: RunContextWrapper[QuerySession],
    name: str,
    version: Version = "base",
    offset: NonNegativeInt = 0,
    limit: RecordLimit = 100,
) -> str:
    """按完整姓名查询全部同名分组。offset 和 limit 分别作用于每组的获奖记录。"""
    return _oiers(ctx.context, version, offset, limit, names=(name,))


@repo_tool
def get_school(
    ctx: RunContextWrapper[QuerySession],
    school_id: NonNegativeInt,
    version: Version = "base",
    offset: NonNegativeInt = 0,
    limit: RecordLimit = 20,
) -> str:
    """按学校 ID 查询正式名、别名和关联获奖记录。limit 为 0 时仅返回摘要。"""
    data = ctx.context.lookup(version, lookup_schools, ids=(school_id,), offset=offset, limit=limit)
    if not data["matches"]:
        return f"{VERSIONS[version]} 未找到学校 {school_id}"
    school = data["matches"][0]
    title = f"## {VERSIONS[version]} · {school['name'] or '占位行'} · ID {school_id} · 物理行 {school['physical_line']}"
    if school["placeholder"]:
        return title
    counts = "、".join(
        f"{c['original_school_name']}（{c['province']}）×{c['count']}" for c in school["record_counts"]
    )
    return "\n\n".join(
        [
            title,
            f"{school['province']} / {school['city']}　别名　{'、'.join(school['aliases']) or '无'}",
            f"共 {school['member_count']} 个姓名　{counts}",
            _records(school, offset, limit),
        ]
    )


@repo_tool
def search_schools(
    ctx: RunContextWrapper[QuerySession],
    keyword: str,
    province: str | None = None,
    version: Version = "base",
    offset: NonNegativeInt = 0,
    limit: Annotated[int, Field(ge=1, le=100)] = 20,
) -> str:
    """按校名或别名片段搜索学校 ID，可限定省份。"""
    if not keyword.strip():
        raise ToolInputError("请输入非空的学校名称片段")
    data = ctx.context.lookup(
        version, search_school_names, keyword=keyword, province=province, offset=offset, limit=limit
    )
    summary = f"## {VERSIONS[version]} · " + _page(data["match_count"], offset, limit)
    rows = [(s["id"], s["province"], s["city"], s["name"], "、".join(s["aliases"])) for s in data["matches"]]
    if not rows:
        return summary
    return summary + "\n\n" + _table(["ID", "省份", "城市", "正式名称", "别名"], rows)


@repo_tool
def get_data_lines(
    ctx: RunContextWrapper[QuerySession],
    file: Literal["raw", "school"],
    lines: Annotated[list[PositiveInt], Field(min_length=1, max_length=50)],
    version: Version = "base",
) -> str:
    """按指定版本物理行号核对 data/raw.txt 或 data/school.txt 原文及当前归属。"""
    files = ctx.context.snapshots.files(version)
    wanted = set(lines)
    schools = reload_schools(files.school)
    output = {}
    if file == "school":
        for physical, _, text, school in schools:
            if physical in wanted:
                output[physical] = f"学校 ID {school.id}\n\n`{text}`"
    else:
        records = {
            i: (text, parse_raw_line(text)) for i, _, text in iter_data_lines(files.raw) if i in wanted
        }
        groups = collect_groups({p.name for _, p in records.values()}, files.raw)
        first = {min(group) for people in groups.values() for group in people}
        uids = {i: valid for i, valid, _ in iter_data_lines(files.raw) if i in first}
        for i, (text, parsed) in records.items():
            uid = next(uids[min(g)] for g in groups[parsed.name] if i in g)
            output[i] = (
                f"{parsed.name}（UID {uid}） · {parsed.school.name}（ID {parsed.school.id}）\n\n`{text}`"
            )
    return f"## {VERSIONS[version]}\n\n" + "\n\n".join(
        f"### {file}.txt 第 {i} 行 · {output.get(i, '非数据行或超出范围')}" for i in sorted(wanted)
    )


@repo_tool(is_enabled=lambda ctx, agent: len(ctx.context.snapshots.versions) >= 2)
def compare_effects(ctx: RunContextWrapper[QuerySession], before: Version, after: Version) -> str:
    """比较不同版本的学校信息、奖项归属、选手分组和标识符策略。"""
    if before == after:
        raise ToolInputError("请选择两个不同的可用版本进行比较")
    effects = ctx.context.snapshots.compare(before, after)
    return f"## {VERSIONS[before]} → {VERSIONS[after]}\n\n{effects.describe()}"


@repo_tool
def check_school_groups(
    ctx: RunContextWrapper[QuerySession], expected_groups: list[list[str]], version: Version = "base"
) -> str:
    """核对学校目前的分组。每组填写应属于同一条目的精确校名或别名。"""
    school_file = ctx.context.snapshots.files(version).school
    names = [name for group in expected_groups for name in group]
    matches = {name: set() for name in names}
    if len(matches) < 2 or len(matches) != len(names) or not all(expected_groups):
        raise ToolInputError("请提供至少两个已定位的校名，每个名称只填写一次")

    for _, _, _, school in reload_schools(school_file):
        for name in matches.keys() & {school.name, *school.aliases}:
            matches[name].add(school.id)
    if any(len(ids) != 1 for ids in matches.values()):
        return f"{VERSIONS[version]} 有名称无法唯一对应学校条目"

    groups = [set().union(*(matches[name] for name in group)) for group in expected_groups]
    already_correct = all(len(ids) == 1 for ids in groups) and len(set().union(*groups)) == len(groups)
    details = "\n".join(f"- {name} → 学校 {next(iter(ids))}" for name, ids in matches.items())
    return ctx.context.school_result(version, "check_school_groups", already_correct, details)


@repo_tool
def check_school_fields(
    ctx: RunContextWrapper[QuerySession],
    school_id: NonNegativeInt,
    version: Version = "base",
    name: str | None = None,
    province: str | None = None,
    city: str | None = None,
    required_aliases: list[str] | None = None,
    excluded_aliases: list[str] | None = None,
    exact_aliases: list[str] | None = None,
) -> str:
    """核对正式名、地区及必需、排除或完整别名集合。不检查的字段传 null。"""
    school_file = ctx.context.snapshots.files(version).school
    row = next((r for r in reload_schools(school_file) if r[3].id == school_id), None)
    if not row or not row[3].name:
        return f"{VERSIONS[version]} 学校 {school_id} 不存在或为占位行"
    physical, _, _, school = row
    aliases = set(school.aliases)
    checks = []
    for label, actual, expected in (
        ("正式名称", school.name, name),
        ("省份", school.province, province),
        ("城市", school.city, city),
    ):
        if expected is not None:
            checks.append((label, actual, expected, actual == expected))
    for label, expected, ok in (
        ("必须包含", required_aliases, set(required_aliases or []) <= aliases),
        ("必须排除", excluded_aliases, aliases.isdisjoint(excluded_aliases or [])),
        ("全部别名", exact_aliases, aliases == set(exact_aliases or [])),
    ):
        if expected or (label == "全部别名" and expected is not None):
            checks.append((label, "、".join(sorted(aliases)), "、".join(expected), ok))
    if not checks:
        raise ToolInputError("请指定要核对的字段")
    table = _table(
        ["字段", "当前值", "期望值", "结果"],
        [(label, actual, expected, "符合" if ok else "不符") for label, actual, expected, ok in checks],
    )
    details = f"学校 {school_id} · 物理行 {physical}\n\n{table}"
    return ctx.context.school_result(version, "check_school_fields", all(c[-1] for c in checks), details)


READONLY_QUERY_TOOLS = [
    get_oier,
    find_oiers,
    get_school,
    search_schools,
    get_data_lines,
    check_school_groups,
    check_school_fields,
    compare_effects,
]
