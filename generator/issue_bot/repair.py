import re
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path
from typing import Annotated, Any, Literal, TypedDict

from agents import RunContextWrapper
from pydantic import BaseModel, ConfigDict, Field, PositiveInt

from issue_bot.classify import ClassificationResult
from issue_bot.context import current_material, render_issue, render_review
from issue_bot.models import (
    SKILL_NAMES,
    CommitTarget,
    IssueBotError,
    IssueSnapshot,
    MaterializedPatch,
    OierExpectationCheck,
    RawIdentifierEdit,
    RepairSkill,
    SchoolRowEdit,
    ToolInputError,
)
from issue_bot.patcher import _apply_raw_edits, _apply_school_edits, materialize_patch
from issue_bot.runtime import run_agent
from issue_bot.snapshots import VERSIONS, Version, format_groups
from issue_bot.workspace import READONLY_QUERY_TOOLS, QuerySession, repo_tool
from loader import iter_data_lines, reload_schools
from tools import oier_check, school_check

PROMPTS_DIR = Path(__file__).parent / "prompts"
REPAIR_BASE_PROMPT = (PROMPTS_DIR / "repair.md").read_text(encoding="utf-8")
REPAIR_OIER_PROMPT = (PROMPTS_DIR / "repair_oier.md").read_text(encoding="utf-8")
REPAIR_SCHOOL_PROMPT = (PROMPTS_DIR / "repair_school.md").read_text(encoding="utf-8")
REVIEW_GROUPS_PROMPT = (PROMPTS_DIR / "review_groups.md").read_text(encoding="utf-8")

REPAIR_COMMENT_MARKER = "<!-- oierdb-repair-plan -->"
PR_FEEDBACK_MARKER = "<!-- oierdb-pr-feedback -->"
ISSUE_PR_MARKER_TEMPLATE = "<!-- oierdb-issue-pr: #{number} -->"
NO_ISSUE_MESSAGE = "经初步自动化分析发现目前 issue 中提到的问题在检查时已不存在，请检查问题描述是否正确"
MARKDOWN_ENTITIES = str.maketrans({char: f"&#{ord(char)};" for char in "\\`*_{}[]<>&~|!#"})

SchoolRow = Annotated[str, Field(min_length=2, max_length=2000, pattern=r"^[^\r\n\x00]+$")]


class ComparisonEntry(TypedDict):
    label: str
    items: list[str]


class Comparison(TypedDict):
    target: str
    before: list[ComparisonEntry]
    after: list[ComparisonEntry]
    directions: list[str]


@dataclass
class SimulationRecord:
    tool: str
    raw_edits: tuple[RawIdentifierEdit, ...] = ()
    school_edits: tuple[SchoolRowEdit, ...] = ()
    oier_check: OierExpectationCheck | None = None
    commit_targets: tuple[CommitTarget, ...] = ()
    candidate_school_lines: tuple[str, ...] | None = None
    school_simulation_id: int | None = None
    comparison: Comparison | None = None


class RepairSection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    skill: RepairSkill
    simulation_ids: Annotated[list[PositiveInt], Field(min_length=1, max_length=8)]


class RepairPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    decision: Literal["keep", "clarify", "apply", "already_correct"]
    reason: Annotated[str, Field(min_length=1, max_length=500)]
    sections: Annotated[list[RepairSection], Field(max_length=5)]


class GroupConcern(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    skill: RepairSkill
    reason: str


class GroupReview(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    concerns: list[GroupConcern]


@dataclass
class ResolvedRepair:
    kept: str | None = None
    comparisons: list[tuple[RepairSkill, Comparison]] = field(default_factory=list)
    already_correct: list[RepairSkill] = field(default_factory=list)
    unplanned: dict[RepairSkill, str] = field(default_factory=dict)
    patch: MaterializedPatch | None = None


@dataclass
class RepairSession(QuerySession):
    simulations: dict[int, SimulationRecord] = field(default_factory=dict)

    def school_result(self, version, tool, matched, details):
        text = super().school_result(version, tool, matched, details)
        if version == "base" and matched:
            number = len(self.simulations) + 1
            self.simulations[number] = SimulationRecord(tool=tool)
            text += f"\n\nsimulation_id={number}"
        return text

    def record(self, record: SimulationRecord, details: list[str]) -> str:
        number = len(self.simulations) + 1
        base = self.snapshots.files("base")
        changes = {}
        source = "主分支"
        schools = record.candidate_school_lines
        if record.school_simulation_id:
            source += f" + 学校模拟 {record.school_simulation_id}"
            schools = self.simulations[record.school_simulation_id].candidate_school_lines
        if schools:
            changes["data/school.txt"] = "".join(schools).encode()
        if record.raw_edits:
            lines = base.raw.read_text(encoding="utf-8").splitlines(keepends=True)
            changes["data/raw.txt"] = "".join(_apply_raw_edits(lines, record.raw_edits)).encode()
        self.snapshots.candidate(changes, f"simulation-{number}")
        self.simulations[number] = record
        status = "校验通过" if record.comparison else "已符合期望"
        parts = [f"## {record.tool} · {source} · {status}", f"当前候选 simulation_id={number}"]
        if record.comparison:
            parts.append("操作方向　" + "、".join(record.comparison["directions"]))
            parts.append(
                "\n".join(
                    f"- 物理行 {e.physical_line}　{e.before or '空'} → {e.after or '空'}"
                    for e in (*record.raw_edits, *record.school_edits)
                )
            )
        return "\n\n".join([*parts, *details])

    def resolve_plan(
        self, plan: RepairPlan, classification: ClassificationResult, issue_number: int, repository: str
    ) -> ResolvedRepair:
        skills = classification.skills
        if sorted(section.skill for section in plan.sections) != sorted(skills):
            raise ValueError("方案所用技能与分类结果不一致")

        result = ResolvedRepair()
        selected: dict[int, SimulationRecord] = {}
        for section in plan.sections:
            direction, subject = section.skill.split("-", 1)
            valid_tools = (
                {"simulate_oier_groups"}
                if subject == "oier"
                else {
                    "simulate_school_changes",
                    "check_school_fields" if direction == "edit" else "check_school_groups",
                }
            )
            changed = False
            for number in section.simulation_ids:
                record = self.simulations.get(number)
                if not record or record.tool not in valid_tools:
                    raise ValueError(f"模拟 {number} 不存在或与所选技能不匹配")
                if record.comparison:
                    if direction not in record.comparison["directions"]:
                        result.unplanned[section.skill] = "模拟变更与所选技能的方向不一致"
                        return result
                    changed = True
                    if number not in selected:
                        result.comparisons.append((section.skill, record.comparison))
                selected[number] = record
            if not changed:
                result.already_correct.append(section.skill)

        records = selected.values()
        for record in records:
            if record.school_simulation_id and record.school_simulation_id not in selected:
                raise ValueError(f"选手模拟引用了未入选的学校模拟 {record.school_simulation_id}")

        if result.comparisons:
            result.patch = materialize_patch(
                raw_edits=[edit for r in records for edit in r.raw_edits],
                school_edits=[edit for r in records for edit in r.school_edits],
                oier_checks=[r.oier_check for r in records if r.oier_check],
                targets=[target for r in records for target in r.commit_targets],
                repository=repository,
                issue_number=issue_number,
                fallback_title=classification.title,
                base=self.snapshots.files("base"),
            )
        return result


def _operation_directions(
    before: list[set[Any]], after: list[set[Any]], *, allow_edit: bool = False
) -> list[str]:
    directions = []
    if any(sum(bool(entry & other) for other in before) > 1 for entry in after):
        directions.append("merge")
    if any(sum(bool(entry & other) for other in after) > 1 for entry in before):
        directions.append("split")
    if allow_edit and not directions and before and len(before) == len(after):
        directions.append("edit")
    return directions


def _oier_entries(groups: list[list[oier_check.LineRecord]], affected: set[int]) -> list[ComparisonEntry]:
    entries = []
    for group in groups:
        if not any(row.phys_line in affected for row in group):
            continue
        items = []
        for row in group:
            p = row.parsed
            details = " · ".join(filter(None, (p.province, p.school_name, p.grade_name)))
            items.append(f"{p.contest.name} {p.level}（{details}）")
        entries.append({"label": group[0].identifier, "items": items})
    return sorted(entries, key=lambda entry: (not entry["label"], entry["label"]))


@repo_tool
def simulate_oier_groups(
    ctx: RunContextWrapper[RepairSession],
    name: str,
    expected_groups: list[list[PositiveInt]],
    split_line: PositiveInt | None = None,
    school_simulation_id: PositiveInt | None = None,
) -> str:
    """验证同名记录的期望分组。拆出单条奖项时，split_line 填该记录物理行号，否则填 null。若依赖前置学校模拟，填 school_simulation_id。"""
    session = ctx.context
    base = session.snapshots.files("base")
    if school_simulation_id:
        school = session.simulations.get(school_simulation_id)
        if not school or not school.school_edits:
            raise ToolInputError(f"学校模拟 {school_simulation_id} 不存在或未生成候选学校表")
        reload_schools(lines=school.candidate_school_lines, label="candidate/school.txt")
    else:
        reload_schools(base.school)

    records, malformed = oier_check.load_name(name, base.raw)
    if malformed:
        raise ValueError("该姓名存在格式错误的记录")
    if not records:
        raise ToolInputError("没有可模拟的同名记录，请核对完整姓名")
    lines = [line for group in expected_groups for line in group]
    if not all(expected_groups) or sorted(lines) != sorted(row.phys_line for row in records):
        raise ToolInputError("期望分组必须恰好包含该姓名的全部物理行，每行只出现一次")

    expected = tuple(map(frozenset, expected_groups))
    try:
        plan = oier_check.plan_oier_groups(records, expected, split_line=split_line)
    except ValueError as error:
        raise ToolInputError(str(error)) from error
    current = [[row.phys_line for row in group] for group in plan.current_groups]
    details = [
        "模拟前分组　" + format_groups(current),
        "期望分组　" + format_groups(expected_groups),
        plan.notes,
    ]
    if not plan.verified:
        return "\n\n".join(["## 选手模拟 · 校验未通过", *details])

    record = SimulationRecord(
        tool="simulate_oier_groups",
        oier_check=OierExpectationCheck(name, expected),
        school_simulation_id=school_simulation_id,
    )
    if not plan.already_correct:
        affected = plan.changed_lines | {line for line, _, _ in plan.changes}
        record.comparison = {
            "target": name,
            "before": _oier_entries(plan.current_groups, affected),
            "after": _oier_entries(plan.simulated_groups, affected),
            "directions": _operation_directions(list(map(set, current)), list(map(set, expected_groups))),
        }
        provinces = tuple(dict.fromkeys(row.parsed.province for row in records if row.phys_line in affected))
        record.commit_targets = (CommitTarget("oier", name, provinces),)
        record.raw_edits = tuple(RawIdentifierEdit(line, name, old, new) for line, old, new in plan.changes)
    return session.record(record, details)


@repo_tool
def find_school_placeholders(
    ctx: RunContextWrapper[RepairSession],
    limit: Annotated[int, Field(ge=1, le=20)] = 10,
    version: Version = "base",
) -> str:
    """查找可复用的学校占位行（,,），返回最多 limit 个物理行号；无可用占位行时才可在末尾追加。"""

    path = ctx.context.snapshots.files(version).school
    rows = (str(i) for i, _, text in iter_data_lines(path) if text == ",,")
    return f"{VERSIONS[version]} · 占位物理行　" + ("、".join(islice(rows, limit)) or "无")


class SchoolChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    physical_line: PositiveInt
    before: SchoolRow
    after: SchoolRow


def _school_entries(rows: Any) -> tuple[list[ComparisonEntry], list[set[str]]]:
    entries: list[ComparisonEntry] = []
    names: list[set[str]] = []
    for row in rows:
        if not row or row == ",,":
            continue
        province, city, name, *aliases = row.split(",")
        location = " · ".join(value for value in (province, city) if value and value != name)
        label = f"{name}（{location}）" if location else name
        clean_aliases = list(dict.fromkeys(alias for alias in aliases if alias and alias != name))
        entries.append({"label": label, "items": clean_aliases})
        names.append({name, *clean_aliases})
    return entries, names


@repo_tool
def simulate_school_changes(
    ctx: RunContextWrapper[RepairSession],
    changes: Annotated[list[SchoolChange], Field(min_length=1, max_length=12)],
    append_rows: Annotated[list[SchoolRow], Field(max_length=8)],
) -> str:
    """模拟候选学校表，列出学校归属与选手分组变化。append_rows 仅用于没有可用占位行时，否则传空列表 []。"""
    base = ctx.context.snapshots.files("base")
    source = base.school.read_text(encoding="utf-8").splitlines(keepends=True)
    school_edits = [SchoolRowEdit(c.physical_line, c.before.strip(), c.after.strip()) for c in changes]
    school_edits.extend(
        SchoolRowEdit(i, None, row.strip()) for i, row in enumerate(append_rows, len(source) + 1)
    )
    try:
        rows = _apply_school_edits(source, school_edits)
    except ValueError as error:
        raise ToolInputError(str(error)) from error
    try:
        sim = school_check.simulate_school_table(rows, raw_file=base.raw, school_file=base.school)
    except school_check.InvalidSchoolTable as error:
        raise ToolInputError(str(error).replace(str(base.raw), "raw.txt")) from error
    targets = []
    primary = [e for e in school_edits if e.before not in (None, ",,") and e.after != ",,"]
    for edit in primary or [e for e in school_edits if e.after != ",,"]:
        province, _, name, *_ = edit.after.split(",")
        targets.append(CommitTarget(kind="school", label=name, provinces=(province,)))
    school_edits.sort(key=lambda edit: (edit.before in (None, ",,"), edit.physical_line))
    before, before_names = _school_entries(edit.before for edit in school_edits)
    after, after_names = _school_entries(edit.after for edit in school_edits)
    comparison: Comparison = {
        "target": "",
        "before": before,
        "after": after,
        "directions": _operation_directions(before_names, after_names, allow_edit=True),
    }
    if "edit" not in comparison["directions"] and any(
        e.before
        and e.before != ",,"
        and e.after != ",,"
        and e.before.split(",")[:3] != e.after.split(",")[:3]
        for e in school_edits
    ):
        comparison["directions"].append("edit")
    record = SimulationRecord(
        tool="simulate_school_changes",
        school_edits=tuple(school_edits),
        commit_targets=tuple(targets),
        candidate_school_lines=tuple(rows),
        comparison=comparison,
    )
    impact = school_check.format_simulation(sim)
    if len(impact) > 12000:
        impact = impact[:12000] + "\n影响摘要已截断，可调用 compare_effects 核对。"
    return ctx.context.record(record, [impact])


def run_repair(
    issue: IssueSnapshot,
    queries: QuerySession,
    classification: ClassificationResult,
    repository: str,
) -> ResolvedRepair:
    skills = classification.skills
    snapshots = queries.snapshots
    session = RepairSession(snapshots, queries.cache)
    instructions = [REPAIR_BASE_PROMPT.strip()]
    tools: list[Any] = list(READONLY_QUERY_TOOLS)
    if any(skill.endswith("-oier") for skill in skills):
        instructions.append(REPAIR_OIER_PROMPT.strip())
        tools.append(simulate_oier_groups)
    if any(skill.endswith("-school") for skill in skills):
        instructions.append(REPAIR_SCHOOL_PROMPT.strip())
        tools.extend((find_school_placeholders, simulate_school_changes))
    plan = run_agent(
        name="OIerDb issue repair plan",
        label="修复方案",
        header_title="OIerDb Issue Repair",
        instructions="\n\n".join(instructions),
        output_type=RepairPlan,
        tools=tools,
        payload=render_issue(issue, skills),
        context=session,
        images=issue.images,
    )
    if plan.decision == "keep":
        return ResolvedRepair(kept=plan.reason)
    if plan.decision == "clarify":
        return ResolvedRepair(unplanned={s: plan.reason for s in skills})
    if plan.decision == "apply" or issue.linked_pr:
        if classification.update_basis == "insufficient":
            return ResolvedRepair(kept="本次反馈不足以修改分支")
        if issue.linked_pr or classification.update_basis == "explicit_request":
            evidence = classification.evidence.strip()
            if not evidence or evidence not in current_material(issue):
                return ResolvedRepair(kept="本次反馈未包含引用的修改依据")

    repair = session.resolve_plan(plan, classification, issue.number, repository)
    if repair.unplanned:
        return repair
    if plan.decision == "already_correct":
        if repair.patch or set(repair.already_correct) != set(skills):
            raise ValueError("主分支尚未通过全部核对，不能关闭 PR")
        if issue.linked_pr and not snapshots.compare("base", "pr").equivalent:
            return ResolvedRepair(kept="已有 PR 还包含主分支未覆盖的修改，保留分支")
        return repair
    if not repair.patch:
        return ResolvedRepair(kept="未得到可应用的修改")
    snapshots.candidate(repair.patch.changed_files, "final")
    candidate = snapshots.compare("base", "candidate")
    if candidate.equivalent:
        return ResolvedRepair(kept="候选修改没有改变主分支的实际效果")
    if issue.linked_pr:
        if snapshots.compare("pr", "candidate").equivalent:
            return ResolvedRepair(kept="候选修改与已有 PR 效果相同")
        prior = snapshots.compare("base", "pr")
        missing_names = prior.groups.keys() - candidate.groups.keys()
        missing_schools = prior.schools.keys() - candidate.schools.keys()
        if missing_names or missing_schools:
            targets = sorted(missing_names) + [f"学校 {n}" for n in sorted(missing_schools)]
            return ResolvedRepair(
                unplanned={skills[0]: "请确认是否撤回原方案中的修改：" + "、".join(targets)}
            )

    review = run_agent(
        name="OIerDb grouping review",
        label="修复复核",
        header_title="OIerDb Grouping Review",
        instructions=REVIEW_GROUPS_PROMPT,
        output_type=GroupReview,
        tools=READONLY_QUERY_TOOLS,
        payload=render_review(issue, skills, snapshots, repair.patch),
        context=queries,
        images=issue.images,
    )
    if review.concerns:
        if any(item.skill not in skills or not item.reason.strip() for item in review.concerns):
            raise IssueBotError("复核结果与所选技能不一致")
        repair.unplanned = {item.skill: item.reason for item in review.concerns}
        repair.patch = None
    return repair


def _markdown_text(value: str) -> str:
    return " ".join(value.splitlines()).translate(MARKDOWN_ENTITIES)


def _format_entries(entries: list[ComparisonEntry]) -> str:
    lines = []
    for entry in entries:
        lines.append(f"- {_markdown_text(entry['label'] or '(空)')}")
        lines.extend(f"  - {_markdown_text(item)}" for item in entry["items"])
    return "\n".join(lines)


def _render_comparisons(comparisons: list[tuple[RepairSkill, Comparison]]) -> list[str]:
    parts: list[str] = []
    for skill, comparison in comparisons:
        if len(comparisons) > 1:
            target = comparison["target"]
            title = SKILL_NAMES[skill] + (f"「{_markdown_text(target)}」" if target else "")
            parts.append(f"**{title}**")
        before, after = comparison["before"], comparison["after"]
        current = "当前为单一条目：" if len(before) == 1 else f"当前为 {len(before)} 个条目："
        direction = SKILL_NAMES[skill][:2]
        parts.extend((current, _format_entries(before), f"应作如下{direction}：", _format_entries(after)))
    return parts


def _render_footer(commit: str, repository: str, *, extra_note: str | None = None) -> list[str]:
    footer_lines = ["<sub>此内容由 AI 生成，采纳或合并前请检查准确性。</sub>"]
    if extra_note:
        footer_lines.append(f"<sub>{extra_note}</sub>")
    if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit or ""):
        footer_lines.append(
            f"<sub>基于 [`{commit[:7]}`](https://github.com/{repository}/tree/{commit}) 时的仓库生成。</sub>"
        )
    return ["<hr />", "<br />".join(footer_lines)]


def format_pr_body(
    issue_number: int,
    comparisons: list[tuple[RepairSkill, Comparison]],
    commit: str,
    repository: str,
    event_keys: list[str],
) -> str:
    marker = ISSUE_PR_MARKER_TEMPLATE.format(number=issue_number)
    parts = [
        marker,
        f"Resolves #{issue_number}.",
        "**预期处理前后对比**",
        *_render_comparisons(comparisons),
        *_render_footer(
            commit,
            repository,
            extra_note="如需调整方案，可直接在本 PR 或原 Issue 下留言 / 提交 Review，机器人会自动重新核对并更新此 PR。",
        ),
    ]
    if event_keys:
        parts.append(f"<!-- oierdb-applied: {' '.join(event_keys)} -->")
    body = "\n\n".join(parts)
    if len(body) > 60000:
        raise IssueBotError("PR 正文超出长度限制")
    return body


def format_repair_comment(
    comparisons: list[tuple[RepairSkill, Comparison]],
    commit: str,
    repository: str,
    *,
    already_correct: bool = False,
    unplanned: dict[RepairSkill, str] | None = None,
    pr_number: int | None = None,
    pr_url: str | None = None,
) -> str | None:
    unplanned = unplanned or {}
    if not comparisons and not already_correct and not unplanned:
        return None

    parts = [REPAIR_COMMENT_MARKER]
    if pr_number and pr_url and not unplanned:
        parts.append(f"已根据当前讨论自动创建/更新修复 PR：[#{pr_number}]({pr_url})。")
        if comparisons:
            parts.extend(("**预期处理前后对比**", *_render_comparisons(comparisons)))
    elif unplanned:
        lines = [
            f"- **{SKILL_NAMES[skill]}**：{_markdown_text(reason)}" for skill, reason in unplanned.items()
        ]
        parts.append("**暂未能自动创建或更新修复 PR，需要补充或确认以下信息：**\n\n" + "\n".join(lines))
        if pr_number and pr_url:
            parts.append(f"现有 PR [#{pr_number}]({pr_url}) 分支已保持原样，未作覆盖。")
    elif comparisons:
        parts.extend(("**预期处理前后对比**", *_render_comparisons(comparisons)))
    elif already_correct:
        parts.append(NO_ISSUE_MESSAGE)

    parts.extend(_render_footer("" if unplanned else commit, repository))
    body = "\n\n".join(parts)
    if len(body) > 60000:
        raise IssueBotError("修复方案超出评论长度限制")
    return body


def format_pr_feedback_comment(
    *,
    unplanned: dict[RepairSkill, str] | None = None,
    human_commits: bool = False,
) -> str | None:
    if human_commits:
        return (
            f"{PR_FEEDBACK_MARKER}\n\n"
            "检测到当前分支包含非机器人提交；为避免覆盖人工修改，本次讨论未自动重写 PR 分支。\n\n"
            "<sub>如需机器人继续接管，请先合并或撤销人工提交后重新触发。</sub>"
        )
    if not unplanned:
        return None
    lines = [f"- **{SKILL_NAMES[skill]}**：{_markdown_text(reason)}" for skill, reason in unplanned.items()]
    return (
        f"{PR_FEEDBACK_MARKER}\n\n"
        "**根据最新讨论暂无法自动更新本 PR，分支已保持原样，请确认以下问题：**\n\n"
        + "\n".join(lines)
        + "\n\n<sub>补充明确信息后，机器人将自动重新核对并更新本 PR。</sub>"
    )
