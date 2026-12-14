from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
from typing import Annotated, Any, TypedDict

from agents import RunContextWrapper, function_tool
from pydantic import BaseModel, ConfigDict, Field, model_validator

from issue_bot.models import (
    CommitTarget,
    IssueBotError,
    IssueSnapshot,
    MaterializedPatch,
    OierExpectationCheck,
    RawIdentifierEdit,
    RepairSkill,
    SKILL_NAMES,
    SchoolRowEdit,
)
from issue_bot.patcher import materialize_patch
from issue_bot.runtime import AgentSpec, run_agent
from issue_bot.workspace import QuerySession, READONLY_QUERY_TOOLS, _REPOSITORY_LOCK
from loader import DEFAULT_RAW_FILE, DEFAULT_SCHOOL_FILE, iter_data_lines, iter_text_lines, reload_schools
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
    raw_edits: tuple[RawIdentifierEdit, ...] = ()
    school_edits: tuple[SchoolRowEdit, ...] = ()
    oier_check: OierExpectationCheck | None = None
    commit_targets: tuple[CommitTarget, ...] = ()
    candidate_school_lines: tuple[str, ...] | None = None
    school_simulation_id: int | None = None
    comparison: Comparison | None = None
    already_correct: bool = False


@dataclass
class RepairSession(QuerySession):
    simulations: dict[int, SimulationRecord] = field(default_factory=dict)
    raw_file: Path = DEFAULT_RAW_FILE
    school_file: Path = DEFAULT_SCHOOL_FILE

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

    sections: Annotated[list[RepairSection], Field(min_length=1, max_length=5)]


class GroupConcern(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    skill: RepairSkill
    reason: str


class GroupReview(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    concerns: list[GroupConcern]


@dataclass
class ResolvedRepair:
    comparisons: list[tuple[RepairSkill, Comparison]] = field(default_factory=list)
    already_correct: list[RepairSkill] = field(default_factory=list)
    unplanned: dict[RepairSkill, str] = field(default_factory=dict)
    patch: MaterializedPatch | None = None


def _record_simulation(
    session: RepairSession, tool: str, simulate: Callable[..., dict[str, Any]], **arguments: Any
) -> str:
    result = session.run_tool(tool, simulate, **arguments)
    record: SimulationRecord | None = result.pop("_record", None)
    if record is not None:
        simulation_id = session.register_simulation(record)
        result["simulation_id"] = simulation_id
        if record.comparison:
            result["directions"] = record.comparison["directions"]
    return json.dumps(result, ensure_ascii=False)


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
    name: str,
    expected_groups: list[list[int]],
    split_line: int | None = None,
    *,
    raw_file: Path = DEFAULT_RAW_FILE,
    school_file: Path = DEFAULT_SCHOOL_FILE,
    candidate_school_lines: tuple[str, ...] | None = None,
    school_simulation_id: int | None = None,
) -> dict[str, Any]:
    if candidate_school_lines is not None:
        reload_schools(lines=list(candidate_school_lines), label="candidate/school.txt")
    else:
        school_check.load_table(school_file)
    try:
        records, malformed = oier_check.load_name(name, raw_file)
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
        check = OierExpectationCheck(name=name, expected_groups=tuple(expected_sets))
        if plan.already_correct:
            result["already_correct"] = True
            result["_record"] = SimulationRecord(
                tool="simulate_oier_groups",
                oier_check=check,
                school_simulation_id=school_simulation_id,
                already_correct=True,
            )
            return result
        if plan.verified and plan.changes:
            current_sets = [set(group) for group in result["current_groups"]]
            expected_as_sets = [set(group) for group in expected_sets]
            affected = plan.changed_lines | {line for line, _, _ in plan.changes}
            comparison: Comparison = {
                "target": name,
                "before": _oier_entries(plan.current_groups, affected),
                "after": _oier_entries(plan.simulated_groups, affected),
                "directions": _operation_directions(current_sets, expected_as_sets),
            }
            provinces = tuple(
                dict.fromkeys(
                    row.parsed.province
                    for group in plan.current_groups
                    for row in group
                    if row.phys_line in affected and row.parsed.province
                )
            )
            raw_edits = tuple(
                RawIdentifierEdit(physical_line=line, name=name, before=old, after=new)
                for line, old, new in plan.changes
            )
            result["_record"] = SimulationRecord(
                tool="simulate_oier_groups",
                raw_edits=raw_edits,
                oier_check=check,
                commit_targets=(CommitTarget(kind="oier", label=name, provinces=provinces),),
                school_simulation_id=school_simulation_id,
                comparison=comparison,
                already_correct=False,
            )
        return result
    finally:
        if candidate_school_lines is not None:
            school_check.load_table(school_file)


@function_tool
def simulate_oier_groups(
    ctx: RunContextWrapper[RepairSession],
    name: str,
    expected_groups: list[list[PositiveInt]],
    split_line: PositiveInt | None = None,
    school_simulation_id: PositiveInt | None = None,
) -> str:
    """验证同名记录的期望分组。拆出单条奖项时，split_line 填该记录物理行号，否则填 null。若依赖前置学校模拟，填 school_simulation_id。"""
    candidate_school_lines: tuple[str, ...] | None = None
    if school_simulation_id is not None:
        school_record = ctx.context.simulations.get(school_simulation_id)
        if school_record is None or school_record.candidate_school_lines is None:
            return json.dumps(
                {"error": f"学校模拟 {school_simulation_id} 不存在或未生成候选学校表"},
                ensure_ascii=False,
            )
        candidate_school_lines = school_record.candidate_school_lines
    return _record_simulation(
        ctx.context,
        "simulate_oier_groups",
        _simulate_oier_groups,
        name=name,
        expected_groups=expected_groups,
        split_line=split_line,
        raw_file=ctx.context.raw_file,
        school_file=ctx.context.school_file,
        candidate_school_lines=candidate_school_lines,
        school_simulation_id=school_simulation_id,
    )


def _find_school_placeholders(
    limit: int = 10, *, school_file: Path = DEFAULT_SCHOOL_FILE
) -> dict[str, Any]:
    lines: list[int] = []
    for physical, _, text in iter_data_lines(school_file):
        if text == ",,":
            lines.append(physical)
            if len(lines) >= limit:
                break
    if not lines:
        return {"physical_lines": [], "count": 0, "message": "无可用占位行"}
    return {"physical_lines": lines, "count": len(lines)}


@function_tool
def find_school_placeholders(
    ctx: RunContextWrapper[RepairSession],
    limit: Annotated[int, Field(ge=1, le=20)] = 10,
) -> str:
    """查找可复用的学校占位行（,,），返回最多 limit 个物理行号；无可用占位行时才可在末尾追加。"""
    return ctx.context.call_tool(
        "find_school_placeholders",
        _find_school_placeholders,
        limit=limit,
        school_file=ctx.context.school_file,
    )


class SchoolChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    physical_line: PositiveInt
    before: SchoolRow
    after: SchoolRow


def _check_school_groups(
    expected_groups: list[list[str]], *, school_file: Path = DEFAULT_SCHOOL_FILE
) -> dict[str, Any]:
    names = [name for group in expected_groups for name in group]
    matches: dict[str, set[int]] = {name: set() for name in names}
    if len(matches) < 2 or len(matches) != len(names) or not all(expected_groups):
        raise ValueError("请提供至少两个已定位的校名，每个名称只填写一次")

    for _, _, _, school in school_check.load_table(school_file):
        for name in matches.keys() & {school.name, *school.aliases}:
            matches[name].add(school.id)
    if any(len(ids) != 1 for ids in matches.values()):
        return {"already_correct": False, "notes": "有名称无法唯一对应学校条目"}

    groups = [set().union(*(matches[name] for name in group)) for group in expected_groups]
    already_correct = all(len(ids) == 1 for ids in groups) and len(set().union(*groups)) == len(groups)
    notes = "当前学校条目已符合期望" if already_correct else "当前学校条目与期望分组不同"
    result: dict[str, Any] = {"already_correct": already_correct, "notes": notes}
    if already_correct:
        result["_record"] = SimulationRecord(tool="check_school_groups", already_correct=True)
    return result


@function_tool
def check_school_groups(
    ctx: RunContextWrapper[RepairSession], expected_groups: list[list[str]]
) -> str:
    """核对学校目前的分组。每组填写应属于同一条目的精确校名或别名。"""
    return _record_simulation(
        ctx.context,
        "check_school_groups",
        _check_school_groups,
        expected_groups=expected_groups,
        school_file=ctx.context.school_file,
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


def _school_commit_targets(edits: list[SchoolRowEdit]) -> tuple[CommitTarget, ...]:
    primary = [edit for edit in edits if edit.before not in (None, ",,") and edit.after != ",,"]
    candidates = primary or [edit for edit in edits if edit.after != ",,"]
    targets: list[CommitTarget] = []
    for edit in candidates:
        parts = edit.after.split(",")
        if len(parts) >= 3 and parts[2]:
            province = parts[0]
            targets.append(
                CommitTarget(
                    kind="school",
                    label=parts[2],
                    provinces=(province,) if province else (),
                )
            )
    return tuple(targets)


def _simulate_school_changes(
    changes: list[dict[str, Any]],
    append_rows: list[str],
    *,
    raw_file: Path = DEFAULT_RAW_FILE,
    school_file: Path = DEFAULT_SCHOOL_FILE,
) -> dict[str, Any]:
    with school_file.open(encoding="utf-8", newline="") as source:
        rows = source.readlines()
    lines = {change["physical_line"] for change in changes}
    if len(lines) != len(changes) or not changes:
        raise ValueError("请提供要改动的物理行，每行只能修改一次")
    school_edits: list[SchoolRowEdit] = []
    for change in changes:
        physical = change["physical_line"]
        index = physical - 1
        before, after = change["before"].strip(), change["after"].strip()
        if not 0 <= index < len(rows) or rows[index].strip() != before:
            raise ValueError(f"物理行 {physical} 与仓库原文不符")
        if before == after or any(text.startswith("#") or text.count(",") < 2 for text in (before, after)):
            raise ValueError(f"物理行 {physical} 的候选改动无效")
        rows[index] = after + "\n"
        school_edits.append(SchoolRowEdit(physical_line=physical, before=before, after=after))

    if append_rows:
        remaining_placeholders = [
            phys for phys, _, text in iter_text_lines(rows) if text == ",,"
        ]
        if remaining_placeholders:
            raise ValueError(
                f"仍有可用占位行（如第 {remaining_placeholders[0]} 行），请先用 find_school_placeholders 复用占位行，不要使用 append_rows"
            )
        for raw_append in append_rows:
            append_row = raw_append.strip()
            if append_row.startswith("#") or append_row.count(",") < 2:
                raise ValueError("候选追加行格式无效")
            if rows:
                rows[-1] = rows[-1].rstrip("\r\n") + "\n"
            rows.append(append_row + "\n")
            school_edits.append(SchoolRowEdit(physical_line=len(rows), before=None, after=append_row))

    sim = school_check.simulate_school_table(
        rows, raw_file=raw_file, school_file=school_file, label="candidate/school.txt"
    )
    text = school_check.format_simulation(sim)
    school_edits.sort(key=lambda edit: (edit.before in (None, ",,"), edit.physical_line))
    before, before_names = _school_entries(edit.before for edit in school_edits)
    after, after_names = _school_entries(edit.after for edit in school_edits)
    comparison: Comparison = {
        "target": "",
        "before": before,
        "after": after,
        "directions": _operation_directions(before_names, after_names, allow_edit=True),
    }
    return {
        "verified": True,
        "changes": [(e.physical_line, e.before, e.after) for e in school_edits],
        "impact": text[:12000],
        "output_truncated": len(text) > 12000,
        "_record": SimulationRecord(
            tool="simulate_school_changes",
            school_edits=tuple(school_edits),
            commit_targets=_school_commit_targets(school_edits),
            candidate_school_lines=tuple(rows),
            comparison=comparison,
            already_correct=False,
        ),
    }


@function_tool
def simulate_school_changes(
    ctx: RunContextWrapper[RepairSession],
    changes: Annotated[list[SchoolChange], Field(min_length=1, max_length=12)],
    append_rows: Annotated[list[SchoolRow], Field(max_length=8)] = [],
) -> str:
    """模拟候选学校表，列出学校归属与选手分组变化。append_rows 仅用于没有可用占位行时，否则传空列表 []。"""
    return _record_simulation(
        ctx.context,
        "simulate_school_changes",
        _simulate_school_changes,
        changes=[change.model_dump() for change in changes],
        append_rows=list(append_rows),
        raw_file=ctx.context.raw_file,
        school_file=ctx.context.school_file,
    )


def repair_agent_config(skills: list[RepairSkill]) -> tuple[str, list[Any]]:
    instructions = [REPAIR_BASE_PROMPT.strip()]
    tools: list[Any] = list(READONLY_QUERY_TOOLS)
    if any(skill.endswith("-oier") for skill in skills):
        instructions.append(REPAIR_OIER_PROMPT.strip())
        tools.append(simulate_oier_groups)
    if any(skill.endswith("-school") for skill in skills):
        instructions.append(REPAIR_SCHOOL_PROMPT.strip())
        tools.extend((check_school_groups, find_school_placeholders, simulate_school_changes))
    return "\n\n".join(instructions), tools


def _select_section_records(
    section: RepairSection, simulations: dict[int, SimulationRecord]
) -> tuple[list[tuple[int, SimulationRecord]], bool]:
    direction, subject = section.skill.split("-", 1)
    tools = (
        {"simulate_oier_groups"}
        if subject == "oier"
        else {"check_school_groups", "simulate_school_changes"}
    )
    selected: list[tuple[int, SimulationRecord]] = []
    already_correct = bool(section.simulation_ids)
    for number in dict.fromkeys(section.simulation_ids):
        record = simulations.get(number)
        if record is None:
            raise ValueError(f"模拟 {number} 不存在")
        if record.tool not in tools:
            raise ValueError(f"检查 {number} 与所选技能不匹配")
        if record.already_correct:
            selected.append((number, record))
            continue
        already_correct = False
        if not record.comparison:
            raise ValueError(f"检查 {number} 未得出结论")
        if direction not in record.comparison["directions"]:
            continue
        selected.append((number, record))
    return selected, already_correct


def resolve_plan(
    plan: RepairPlan,
    skills: list[RepairSkill],
    simulations: dict[int, SimulationRecord],
    *,
    repository: str = "OIerDb-ng/OIerDb",
    issue_number: int = 0,
    fallback_title: str | None = None,
    raw_file: Path = DEFAULT_RAW_FILE,
    school_file: Path = DEFAULT_SCHOOL_FILE,
) -> ResolvedRepair:
    if sorted(section.skill for section in plan.sections) != sorted(skills):
        raise ValueError("方案所用技能与分类结果不一致")

    result = ResolvedRepair()
    seen_comparison_ids: set[int] = set()
    selected_ids: set[int] = set()
    raw_edits: list[RawIdentifierEdit] = []
    school_edits: list[SchoolRowEdit] = []
    oier_checks: list[OierExpectationCheck] = []
    commit_targets: list[CommitTarget] = []
    required_school_sim_ids: set[int] = set()

    raw_line_map: dict[int, RawIdentifierEdit] = {}
    school_line_map: dict[int, SchoolRowEdit] = {}

    for section in plan.sections:
        records, already_correct = _select_section_records(section, simulations)
        effective_comparisons = [
            (sim_id, rec) for sim_id, rec in records if not rec.already_correct and rec.comparison
        ]
        if effective_comparisons:
            for sim_id, rec in effective_comparisons:
                selected_ids.add(sim_id)
                if rec.school_simulation_id is not None:
                    required_school_sim_ids.add(rec.school_simulation_id)
                for edit in rec.raw_edits:
                    if raw_line_map.setdefault(edit.physical_line, edit) != edit:
                        raise ValueError("拟议修改中的模拟对同一选手行给出了不同建议")
                for edit in rec.school_edits:
                    if edit.before is not None:
                        if school_line_map.setdefault(edit.physical_line, edit) != edit:
                            raise ValueError("拟议修改中的模拟对同一学校行给出了不同建议")
                if sim_id not in seen_comparison_ids:
                    seen_comparison_ids.add(sim_id)
                    assert rec.comparison is not None
                    result.comparisons.append((section.skill, rec.comparison))
                    raw_edits.extend(rec.raw_edits)
                    school_edits.extend(rec.school_edits)
                    if rec.oier_check is not None:
                        oier_checks.append(rec.oier_check)
                    commit_targets.extend(rec.commit_targets)
        elif already_correct:
            result.already_correct.append(section.skill)
            for sim_id, rec in records:
                selected_ids.add(sim_id)
                if rec.school_simulation_id is not None:
                    required_school_sim_ids.add(rec.school_simulation_id)
                if rec.oier_check is not None:
                    oier_checks.append(rec.oier_check)
        else:
            result.unplanned[section.skill] = section.reason or "模拟变更与所选技能的方向不一致"

    missing_school_deps = required_school_sim_ids - selected_ids
    if missing_school_deps:
        raise ValueError(f"选手模拟引用了未入选最终方案的学校模拟：{sorted(missing_school_deps)}")

    if not result.unplanned and (raw_edits or school_edits):
        result.patch = materialize_patch(
            raw_edits=raw_edits,
            school_edits=school_edits,
            oier_checks=oier_checks,
            targets=commit_targets,
            repository=repository,
            issue_number=issue_number,
            fallback_title=fallback_title,
            raw_file=raw_file,
            school_file=school_file,
        )

    return result


def run_repair(
    api_key: str,
    issue: IssueSnapshot,
    session: RepairSession,
    skills: list[RepairSkill],
    *,
    repository: str = "OIerDb-ng/OIerDb",
    fallback_title: str | None = None,
) -> ResolvedRepair:
    instructions, tools = repair_agent_config(skills)
    spec = AgentSpec[RepairSession, RepairPlan](
        name="OIerDb issue repair plan",
        label="修复方案",
        header_title="OIerDb Issue Repair",
        instructions=instructions,
        output_type=RepairPlan,
        tools=tools,
        append_comment_guard=True,
    )
    payload = {"issue": issue.to_agent_payload(), "skills": skills, "warnings": session.warnings}
    plan = run_agent(api_key, spec, payload, session, images=issue.images)
    try:
        repair = resolve_plan(
            plan,
            skills,
            session.simulations,
            repository=repository,
            issue_number=issue.number,
            fallback_title=fallback_title,
            raw_file=session.raw_file,
            school_file=session.school_file,
        )
    except ValueError as error:
        raise IssueBotError(str(error)) from None

    if repair.patch and repair.patch.group_changes:
        review_spec = AgentSpec[None, GroupReview](
            name="OIerDb grouping review",
            label="选手分组复核",
            header_title="OIerDb Grouping Review",
            instructions=REVIEW_GROUPS_PROMPT,
            output_type=GroupReview,
            append_comment_guard=True,
        )
        payload["group_changes"] = repair.patch.group_changes
        payload["school_changes"] = [entry for skill, entry in repair.comparisons if skill.endswith("-school")]
        review = run_agent(api_key, review_spec, payload, images=issue.images)
        if review.concerns:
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


def _direction_label(skill: RepairSkill) -> str:
    if skill.startswith("merge-"):
        return "合并"
    if skill.startswith("split-"):
        return "拆分"
    return "更正"


def _render_comparisons(comparisons: list[tuple[RepairSkill, Comparison]]) -> list[str]:
    parts: list[str] = []
    for skill, comparison in comparisons:
        if len(comparisons) > 1:
            target = comparison["target"]
            title = SKILL_NAMES[skill] + (f"「{_markdown_text(target)}」" if target else "")
            parts.append(f"**{title}**")
        before, after = comparison["before"], comparison["after"]
        current = "当前为单一条目：" if len(before) == 1 else f"当前为 {len(before)} 个条目："
        direction = _direction_label(skill)
        parts.extend((current, _format_entries(before), f"应作如下{direction}：", _format_entries(after)))
    return parts


def _render_footer(commit: str, repository: str, *, extra_note: str | None = None) -> list[str]:
    generated_at = datetime.now(timezone(timedelta(hours=8))).isoformat(sep=" ", timespec="seconds")
    footer_lines = ["<sub>此内容由 AI 生成，采纳或合并前请检查准确性。</sub>"]
    if extra_note:
        footer_lines.append(f"<sub>{extra_note}</sub>")
    if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit or ""):
        footer_lines.append(
            f"<sub>基于 [`{commit[:7]}`](https://github.com/{repository}/tree/{commit}) 时的仓库生成。</sub>"
        )
    footer_lines.append(f"<sub>最后更新于：{generated_at}</sub>")
    return ["<hr />", "<br />".join(footer_lines)]


def format_pr_body(
    issue_number: int,
    comparisons: list[tuple[RepairSkill, Comparison]],
    commit: str,
    repository: str,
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
            f"- **{SKILL_NAMES[skill]}**：{_markdown_text(reason)}"
            for skill, reason in unplanned.items()
        ]
        parts.append(
            "**暂未能自动创建或更新修复 PR，需要补充或确认以下信息：**\n\n" + "\n".join(lines)
        )
        if pr_number and pr_url:
            parts.append(f"现有 PR [#{pr_number}]({pr_url}) 分支已保持原样，未作覆盖。")
    elif comparisons:
        parts.extend(("**预期处理前后对比**", *_render_comparisons(comparisons)))
    elif already_correct:
        parts.append(NO_ISSUE_MESSAGE)

    parts.extend(_render_footer(commit, repository))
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
    lines = [
        f"- **{SKILL_NAMES[skill]}**：{_markdown_text(reason)}"
        for skill, reason in unplanned.items()
    ]
    return (
        f"{PR_FEEDBACK_MARKER}\n\n"
        "**根据最新讨论暂无法自动更新本 PR，分支已保持原样，请确认以下问题：**\n\n"
        + "\n".join(lines)
        + "\n\n<sub>补充明确信息后，机器人将自动重新核对并更新本 PR。</sub>"
    )
