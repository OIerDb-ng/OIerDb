from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
from typing import Annotated, Any, TypedDict

from agents import RunContextWrapper, function_tool
from pydantic import BaseModel, ConfigDict, Field, model_validator

from issue_bot.runtime import AgentSpec, run_agent
from issue_bot.models import IssueBotError, IssueSnapshot, RepairSkill, SKILL_NAMES
from issue_bot.workspace import QuerySession, READONLY_QUERY_TOOLS, _REPOSITORY_LOCK
from loader import DEFAULT_RAW_FILE, DEFAULT_SCHOOL_FILE, iter_data_lines
from tools import oier_check, school_check

PROMPTS_DIR = Path(__file__).parent / "prompts"
REPAIR_BASE_PROMPT = (PROMPTS_DIR / "repair.md").read_text(encoding="utf-8")
REPAIR_OIER_PROMPT = (PROMPTS_DIR / "repair_oier.md").read_text(encoding="utf-8")
REPAIR_SCHOOL_PROMPT = (PROMPTS_DIR / "repair_school.md").read_text(encoding="utf-8")

REPAIR_COMMENT_MARKER = "<!-- oierdb-repair-plan -->"
NO_ISSUE_MESSAGE = "经初步自动化分析发现目前 issue 中提到的问题在检查时已不存在，请检查问题描述是否正确"
MARKDOWN_ENTITIES = str.maketrans({char: f"&#{ord(char)};" for char in "\\`*_{}[]<>&~|!#"})

PositiveInt = Annotated[int, Field(gt=0)]
SchoolRow = Annotated[str, Field(min_length=3, max_length=2000, pattern=r"^[^\r\n\x00]+$")]


class ComparisonEntry(TypedDict):
    label: str
    items: list[str]


class Comparison(TypedDict):
    target: str
    before: list[ComparisonEntry]
    after: list[ComparisonEntry]
    directions: list[str]


@dataclass(frozen=True)
class SimulationRecord:
    tool: str
    verified_changes: list[tuple[Any, ...]] = field(default_factory=list)
    comparison: Comparison | None = None
    already_correct: bool = False


@dataclass
class RepairSession(QuerySession):
    simulations: dict[int, SimulationRecord] = field(default_factory=dict)

    def register_simulation(self, record: SimulationRecord) -> int:
        with _REPOSITORY_LOCK:
            simulation_id = len(self.simulations) + 1
            self.simulations[simulation_id] = record
            return simulation_id


class RepairSection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    skill: RepairSkill
    simulation_ids: Annotated[list[PositiveInt], Field(max_length=8)]
    reason: Annotated[str, Field(min_length=1, max_length=500)] | None

    @model_validator(mode="after")
    def consistent_comparison(self) -> "RepairSection":
        if bool(self.simulation_ids) == bool(self.reason):
            raise ValueError("请引用有结论的检查，或说明无法确定处理方案的原因")
        return self


class RepairPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    sections: Annotated[list[RepairSection], Field(min_length=1, max_length=4)]


@dataclass
class ResolvedRepair:
    comparisons: list[tuple[RepairSkill, Comparison]] = field(default_factory=list)
    already_correct: list[RepairSkill] = field(default_factory=list)
    unplanned: dict[RepairSkill, str] = field(default_factory=dict)


def _record_simulation(
    session: RepairSession, tool: str, simulate: Callable[..., dict[str, Any]], **arguments: Any
) -> str:
    result = session.run_tool(tool, simulate, **arguments)
    comparison = result.pop("comparison", None)
    if result.get("verified") and comparison:
        simulation_id = session.register_simulation(
            SimulationRecord(
                tool=tool,
                verified_changes=list(result["changes"]),
                comparison=comparison,
                already_correct=False,
            )
        )
        result["simulation_id"] = simulation_id
        result["directions"] = comparison["directions"]
    elif result.get("already_correct"):
        simulation_id = session.register_simulation(
            SimulationRecord(tool=tool, already_correct=True)
        )
        result["simulation_id"] = simulation_id
    return json.dumps(result, ensure_ascii=False)


def _operation_directions(before: Any, after: Any) -> list[str]:
    directions = []
    if any(sum(bool(entry & other) for other in before) > 1 for entry in after):
        directions.append("merge")
    if any(sum(bool(entry & other) for other in after) > 1 for entry in before):
        directions.append("split")
    return directions


def _award_text(row: oier_check.LineRecord) -> str:
    parsed = row.parsed
    details = " · ".join(value for value in (parsed.province, parsed.school_name, parsed.grade_name) if value)
    return f"{parsed.contest.name} {parsed.level}（{details}）" if details else f"{parsed.contest.name} {parsed.level}"


def _oier_entries(groups: list[list[oier_check.LineRecord]], affected: set[int]) -> list[ComparisonEntry]:
    entries: list[ComparisonEntry] = [
        {"label": group[0].identifier, "items": [_award_text(row) for row in group]}
        for group in groups
        if any(row.phys_line in affected for row in group)
    ]
    return sorted(entries, key=lambda entry: (not entry["label"], entry["label"]))


def _simulate_oier_groups(
    name: str, expected_groups: list[list[int]], split_line: int | None = None
) -> dict[str, Any]:
    school_check.load_table(DEFAULT_SCHOOL_FILE)
    records, malformed = oier_check.load_name(name, DEFAULT_RAW_FILE)
    lines = [line for group in expected_groups for line in group]
    if not records or malformed:
        raise ValueError("没有可模拟的同名记录，或该姓名存在格式错误")
    if (
        not all(expected_groups)
        or len(lines) != len(records)
        or set(lines) != {row.phys_line for row in records}
    ):
        raise ValueError("期望分组必须恰好包含该姓名的全部物理行，每行只出现一次")

    expected_sets = [frozenset(group) for group in expected_groups]
    plan = oier_check.plan_oier_groups(records, expected_sets, split_line=split_line)
    result: dict[str, Any] = {
        "current_groups": [[row.phys_line for row in group] for group in plan.current_groups],
        "verified": plan.verified,
        "changes": plan.changes,
        "notes": plan.notes,
    }
    if plan.already_correct:
        result["already_correct"] = True
        return result
    if plan.verified and plan.changes:
        current_sets = {frozenset(group) for group in result["current_groups"]}
        affected = plan.changed_lines | {line for line, _, _ in plan.changes}
        result["comparison"] = {
            "target": name,
            "before": _oier_entries(plan.current_groups, affected),
            "after": _oier_entries(plan.simulated_groups, affected),
            "directions": _operation_directions(current_sets, expected_sets),
        }
    return result


@function_tool
def simulate_oier_groups(
    ctx: RunContextWrapper[RepairSession],
    name: str,
    expected_groups: list[list[PositiveInt]],
    split_line: PositiveInt | None = None,
) -> str:
    """验证同名记录的期望分组。拆出单条奖项时，split_line 填这条记录的物理行号，否则填 null。"""
    return _record_simulation(
        ctx.context,
        "simulate_oier_groups",
        _simulate_oier_groups,
        name=name,
        expected_groups=expected_groups,
        split_line=split_line,
    )


def _find_school_placeholder() -> dict[str, Any]:
    for physical, _, text in iter_data_lines(DEFAULT_SCHOOL_FILE):
        if text == ",,":
            return {"physical_line": physical}
    return {"physical_line": None, "message": "无可用占位行"}


@function_tool
def find_school_placeholder(ctx: RunContextWrapper[RepairSession]) -> str:
    """查找可复用的学校占位行，返回物理行号；无占位时可在末尾追加。"""
    return ctx.context.call_tool("find_school_placeholder", _find_school_placeholder)


class SchoolChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    physical_line: PositiveInt
    before: SchoolRow
    after: SchoolRow


def _check_school_groups(expected_groups: list[list[str]]) -> dict[str, Any]:
    names = [name for group in expected_groups for name in group]
    matches: dict[str, set[int]] = {name: set() for name in names}
    if len(matches) < 2 or len(matches) != len(names) or not all(expected_groups):
        raise ValueError("请提供至少两个已定位的校名，每个名称只填写一次")

    for _, _, _, school in school_check.load_table(DEFAULT_SCHOOL_FILE):
        for name in matches.keys() & {school.name, *school.aliases}:
            matches[name].add(school.id)
    if any(len(ids) != 1 for ids in matches.values()):
        return {"already_correct": False, "notes": "有名称无法唯一对应学校条目"}

    groups = [set().union(*(matches[name] for name in group)) for group in expected_groups]
    already_correct = all(len(ids) == 1 for ids in groups) and len(set().union(*groups)) == len(groups)
    notes = "当前学校条目已符合期望" if already_correct else "当前学校条目与期望分组不同"
    return {"already_correct": already_correct, "notes": notes}


@function_tool
def check_school_groups(
    ctx: RunContextWrapper[RepairSession], expected_groups: list[list[str]]
) -> str:
    """核对学校目前的分组。每组填写应属于同一条目的精确校名或别名。"""
    return _record_simulation(
        ctx.context, "check_school_groups", _check_school_groups, expected_groups=expected_groups
    )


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


def _simulate_school_changes(
    changes: list[dict[str, Any]], append_row: str | None
) -> dict[str, Any]:
    with DEFAULT_SCHOOL_FILE.open(encoding="utf-8", newline="") as source:
        rows = source.readlines()
    lines = {change["physical_line"] for change in changes}
    if len(lines) != len(changes) or not changes:
        raise ValueError("请提供要改动的物理行，每行只能修改一次")
    verified_changes: list[tuple[int, str | None, str]] = []
    for change in changes:
        physical = change["physical_line"]
        index = physical - 1
        before, after = change["before"].strip(), change["after"].strip()
        if not 0 <= index < len(rows) or rows[index].strip() != before:
            raise ValueError(f"物理行 {physical} 与仓库原文不符")
        if before == after or any(text.startswith("#") or text.count(",") < 2 for text in (before, after)):
            raise ValueError(f"物理行 {physical} 的候选改动无效")
        rows[index] = after + "\n"
        verified_changes.append((physical, before, after))
    if append_row is not None:
        append_row = append_row.strip()
        if append_row.startswith("#") or append_row.count(",") < 2:
            raise ValueError("候选追加行格式无效")
        if rows:
            rows[-1] = rows[-1].rstrip("\r\n") + "\n"
        rows.append(append_row + "\n")
        verified_changes.append((len(rows), None, append_row))

    sim = school_check.simulate_school_table(
        rows, raw_file=DEFAULT_RAW_FILE, school_file=DEFAULT_SCHOOL_FILE, label="candidate/school.txt"
    )
    text = school_check.format_simulation(sim)
    verified_changes.sort(key=lambda change: (change[1] in (None, ",,"), change[0]))
    before, before_names = _school_entries(old for _, old, _ in verified_changes)
    after, after_names = _school_entries(new for _, _, new in verified_changes)
    return {
        "verified": True,
        "changes": verified_changes,
        "comparison": {
            "target": "",
            "before": before,
            "after": after,
            "directions": _operation_directions(before_names, after_names),
        },
        "impact": text[:12000],
        "output_truncated": len(text) > 12000,
    }


@function_tool
def simulate_school_changes(
    ctx: RunContextWrapper[RepairSession],
    changes: Annotated[list[SchoolChange], Field(min_length=1, max_length=12)],
    append_row: SchoolRow | None,
) -> str:
    """模拟候选学校表，列出学校归属与选手分组变化。append_row 仅用于没有可用占位行时。"""
    return _record_simulation(
        ctx.context,
        "simulate_school_changes",
        _simulate_school_changes,
        changes=[change.model_dump() for change in changes],
        append_row=append_row,
    )


def repair_agent_config(skills: list[RepairSkill]) -> tuple[str, list[Any]]:
    instructions = [REPAIR_BASE_PROMPT.strip()]
    tools: list[Any] = list(READONLY_QUERY_TOOLS)
    if any(skill.endswith("-oier") for skill in skills):
        instructions.append(REPAIR_OIER_PROMPT.strip())
        tools.append(simulate_oier_groups)
    if any(skill.endswith("-school") for skill in skills):
        instructions.append(REPAIR_SCHOOL_PROMPT.strip())
        tools.extend((check_school_groups, find_school_placeholder, simulate_school_changes))
    return "\n\n".join(instructions), tools


def _select_comparisons(
    section: RepairSection, simulations: dict[int, SimulationRecord]
) -> tuple[list[Comparison], bool]:
    direction, subject = section.skill.split("-", 1)
    tools = {"simulate_oier_groups"} if subject == "oier" else {"check_school_groups", "simulate_school_changes"}
    rows: dict[int, tuple[Any, Any]] = {}
    comparisons: list[Comparison] = []
    already_correct = bool(section.simulation_ids)
    for number in dict.fromkeys(section.simulation_ids):
        record = simulations.get(number)
        if record is None:
            raise ValueError(f"模拟 {number} 不存在")
        if record.tool not in tools:
            raise ValueError(f"检查 {number} 与所选技能不匹配")
        if record.already_correct:
            continue
        already_correct = False
        if not record.comparison:
            raise ValueError(f"检查 {number} 未得出结论")
        if direction not in record.comparison["directions"]:
            continue
        for line, before, after in record.verified_changes:
            if rows.setdefault(line, (before, after)) != (before, after):
                raise ValueError("拟议修改中的模拟对同一行给出了不同建议")
        comparisons.append(record.comparison)
    return comparisons, already_correct


def resolve_plan(
    plan: RepairPlan, skills: list[RepairSkill], simulations: dict[int, SimulationRecord]
) -> ResolvedRepair:
    if sorted(section.skill for section in plan.sections) != sorted(skills):
        raise ValueError("方案所用技能与分类结果不一致")

    result = ResolvedRepair()
    for section in plan.sections:
        comparisons, already_correct = _select_comparisons(section, simulations)
        if comparisons:
            result.comparisons.extend((section.skill, comparison) for comparison in comparisons)
        elif already_correct:
            result.already_correct.append(section.skill)
        else:
            result.unplanned[section.skill] = section.reason or "模拟变更与所选技能的方向不一致"
    return result


def run_repair(
    api_key: str,
    issue: IssueSnapshot,
    session: RepairSession,
    skills: list[RepairSkill],
) -> ResolvedRepair:
    instructions, tools = repair_agent_config(skills)
    spec = AgentSpec[RepairSession, RepairPlan](
        name="OIerDb issue repair plan",
        label="修复方案",
        header_title="OIerDb Issue Classification",
        instructions=instructions,
        output_type=RepairPlan,
        tools=tools,
        append_comment_guard=True,
    )
    payload = {"issue": issue.to_agent_payload(), "skills": skills, "warnings": session.warnings}
    plan = run_agent(api_key, spec, payload, session, images=issue.images)
    try:
        return resolve_plan(plan, skills, session.simulations)
    except ValueError as error:
        raise IssueBotError(str(error)) from None


def _markdown_text(value: str) -> str:
    return " ".join(value.splitlines()).translate(MARKDOWN_ENTITIES)


def _format_entries(entries: list[ComparisonEntry]) -> str:
    lines = []
    for entry in entries:
        lines.append(f"- {_markdown_text(entry['label'] or '(空)')}")
        lines.extend(f"  - {_markdown_text(item)}" for item in entry["items"])
    return "\n".join(lines)


def format_repair_comment(
    comparisons: list[tuple[RepairSkill, Comparison]],
    commit: str,
    repository: str,
    *,
    already_correct: bool = False,
) -> str | None:
    if not comparisons and not already_correct:
        return None
    parts = [REPAIR_COMMENT_MARKER, "**预期处理前后对比**" if comparisons else NO_ISSUE_MESSAGE]
    for skill, comparison in comparisons:
        if len(comparisons) > 1:
            target = comparison["target"]
            title = SKILL_NAMES[skill] + (f"「{_markdown_text(target)}」" if target else "")
            parts.append(f"**{title}**")
        before, after = comparison["before"], comparison["after"]
        current = "当前为单一条目：" if len(before) == 1 else f"当前为 {len(before)} 个条目："
        direction = "合并" if skill.startswith("merge-") else "拆分"
        parts.extend((current, _format_entries(before), f"应作如下{direction}：", _format_entries(after)))
    generated_at = datetime.now(timezone(timedelta(hours=8))).isoformat(sep=" ", timespec="seconds")
    footer_lines = ["<sub>此建议由 AI 生成，采纳前请检查准确性。</sub>"]
    if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit or ""):
        footer_lines.append(
            f"<sub>基于 [`{commit[:7]}`](https://github.com/{repository}/tree/{commit}) 时的仓库生成。</sub>"
        )
    footer_lines.append(f"<sub>最后更新于：{generated_at}</sub>")
    parts.extend(("<hr />", "<br />".join(footer_lines)))
    body = "\n\n".join(parts)
    if len(body) > 60000:
        raise IssueBotError("修复方案超出评论长度限制")
    return body
