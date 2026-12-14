"""将模拟验证通过的选手/学校变更合成为候选快照，完成全量校验并生成提交信息。"""

from collections.abc import Sequence
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from issue_bot.models import (
    CommitTarget,
    MaterializedPatch,
    OierExpectationCheck,
    OierGroupChange,
    RawIdentifierEdit,
    SchoolRowEdit,
)
from loader import DEFAULT_RAW_FILE, DEFAULT_SCHOOL_FILE, iter_text_lines, reload_schools
from tools import pr_impact, school_check
import util

SAFE_IDENTIFIER_RE = re.compile(r"^[^\r\n,\x00]*$")
AUX_DATA_FILES = (
    "contests.json",
    "grades.json",
    "surnames.json",
    "scoring.json",
    "name_exceptions.json",
)


def _split_eol(line: str) -> tuple[str, str]:
    body = line.rstrip("\r\n")
    return body, line[len(body) :]


def _apply_raw_edits(raw_lines: Sequence[str], edits: Sequence[RawIdentifierEdit]) -> list[str]:
    result = list(raw_lines)
    seen: dict[int, RawIdentifierEdit] = {}
    for edit in edits:
        if seen.setdefault(edit.physical_line, edit) != edit:
            raise ValueError(f"raw.txt 第 {edit.physical_line} 行存在冲突修改")
        if not SAFE_IDENTIFIER_RE.fullmatch(edit.after):
            raise ValueError(f"raw.txt 第 {edit.physical_line} 行标识符包含非法字符")
        idx = edit.physical_line - 1
        if not 0 <= idx < len(result):
            raise ValueError(f"raw.txt 物理行 {edit.physical_line} 超出范围")
        body, eol = _split_eol(result[idx])
        fields = body.split(",")
        if not body or body.startswith("#") or len(fields) != 9:
            raise ValueError(f"raw.txt 第 {edit.physical_line} 行格式异常")
        if fields[2] != edit.name or fields[8] != edit.before:
            raise ValueError(f"raw.txt 第 {edit.physical_line} 行原文不匹配")
        result[idx] = body.rsplit(",", 1)[0] + "," + edit.after + eol
    return result


def _apply_school_edits(school_lines: Sequence[str], edits: Sequence[SchoolRowEdit]) -> list[str]:
    result = list(school_lines)
    seen: dict[int, SchoolRowEdit] = {}
    appends: list[str] = []

    for edit in edits:
        if edit.before is None:
            appends.append(edit.after.strip())
            continue
        if seen.setdefault(edit.physical_line, edit) != edit:
            raise ValueError(f"school.txt 第 {edit.physical_line} 行存在冲突修改")
        idx = edit.physical_line - 1
        if not 0 <= idx < len(result):
            raise ValueError(f"school.txt 物理行 {edit.physical_line} 超出范围")
        body, eol = _split_eol(result[idx])
        before, after = edit.before.strip(), edit.after.strip()
        if body.strip() != before or before == after:
            raise ValueError(f"school.txt 第 {edit.physical_line} 行原文不匹配或无改动")
        if any(t.startswith("#") or t.count(",") < 2 or "\n" in t or "\r" in t for t in (before, after)):
            raise ValueError(f"school.txt 第 {edit.physical_line} 行格式无效")
        result[idx] = after + (eol or "\n")

    if appends:
        if any(text == ",," for _, _, text in iter_text_lines(result)):
            raise ValueError("school.txt 仍有可用占位行，禁止在末尾追加")
        for row in dict.fromkeys(appends):
            if row.startswith("#") or row.count(",") < 2 or "\n" in row or "\r" in row:
                raise ValueError("school.txt 追加行格式无效")
            if result:
                result[-1] = result[-1].rstrip("\r\n") + "\n"
            result.append(row + "\n")
    return result


def _commit_message(
    targets: Sequence[CommitTarget],
    *,
    repository: str,
    issue_number: int,
    fallback_title: str | None,
) -> tuple[str, str]:
    deduped = list({(t.kind, t.label): t for t in targets if t.label}.values())
    if len(deduped) == 1:
        item = deduped[0]
        provinces = ",".join(dict.fromkeys(p for p in item.provinces if p))
        title = f"data: fix {item.label} ({provinces})" if provinces else f"data: fix {item.label}"
    elif len(deduped) > 1:
        labels = "、".join(t.label for t in deduped[:2]) + (f" 等 {len(deduped)} 项" if len(deduped) > 2 else "")
        provinces = ",".join(dict.fromkeys(p for t in deduped for p in t.provinces if p))
        title = f"data: fix {labels} ({provinces})" if provinces else f"data: fix {labels}"
        if len(title) > 72:
            title = f"data: fix issue #{issue_number} ({labels})"[:72].rstrip()
    else:
        title = (f"data: fix {fallback_title}" if fallback_title else f"data: fix issue #{issue_number}")[:72].rstrip()
    return title, f"Resolves {repository}#{issue_number}."


def materialize_patch(
    *,
    raw_edits: Sequence[RawIdentifierEdit],
    school_edits: Sequence[SchoolRowEdit],
    oier_checks: Sequence[OierExpectationCheck],
    targets: Sequence[CommitTarget],
    repository: str,
    issue_number: int,
    fallback_title: str | None = None,
    raw_file: Path = DEFAULT_RAW_FILE,
    school_file: Path = DEFAULT_SCHOOL_FILE,
) -> MaterializedPatch:
    raw_before = raw_file.read_text(encoding="utf-8")
    school_before = school_file.read_text(encoding="utf-8")
    raw_before_lines = raw_before.splitlines(keepends=True)
    raw_after_lines = _apply_raw_edits(raw_before_lines, raw_edits)
    school_after_lines = _apply_school_edits(school_before.splitlines(keepends=True), school_edits)
    raw_after = "".join(raw_after_lines)
    school_after = "".join(school_after_lines)

    changed_files: dict[str, bytes] = {}
    if raw_after != raw_before:
        changed_files["data/raw.txt"] = raw_after.encode("utf-8")
    if school_after != school_before:
        changed_files["data/school.txt"] = school_after.encode("utf-8")
    if not changed_files:
        raise ValueError("最终补丁未产生任何文件变更")

    source_dir = raw_file.parent
    with TemporaryDirectory() as temp:
        candidate = Path(temp)
        (candidate / "raw.txt").write_text(raw_after, encoding="utf-8", newline="")
        (candidate / "school.txt").write_text(school_after, encoding="utf-8", newline="")
        for name in AUX_DATA_FILES:
            if (src := source_dir / name).exists():
                (candidate / name).symlink_to(src.resolve())

        try:
            before = {}
            if "data/school.txt" in changed_files:
                school_sim = school_check.simulate_school_table(
                    school_after_lines,
                    raw_file=raw_file,
                    school_file=school_file,
                    label="candidate/school.txt",
                )
                before.update((name, groups) for name, groups, _ in school_sim.group_changes)
            names = {edit.name for edit in raw_edits} | {check.name for check in oier_checks}
            if names:
                reload_schools(school_file)
                before.update(school_check.collect_groups(names, raw_file))

            people, _ = pr_impact.load_snapshot(candidate, by_line=True)
            after = {name: set(map(frozenset, people[name])) for name in before}
            for check in oier_checks:
                if after.get(check.name) != set(check.expected_groups):
                    raise ValueError(f"组合补丁后姓名「{check.name}」分组与期望不一致")
        finally:
            util.load_data(source_dir)
            reload_schools(school_file)

    group_changes: dict[str, OierGroupChange] = {
        name: {
            "before": sorted(map(sorted, groups)),
            "after": sorted(map(sorted, after[name])),
            "records": [],
        }
        for name, groups in before.items()
        if groups != after[name]
    }
    if group_changes:
        for physical, valid, text in iter_text_lines(raw_before_lines):
            name = text.split(",", 3)[2]
            if name in group_changes:
                group_changes[name]["records"].append({
                    "physical_line": physical,
                    "valid_line": valid,
                    "raw": text,
                    "identifier_after": raw_after_lines[physical - 1].strip().rsplit(",", 1)[1],
                })

    title, body = _commit_message(
        targets, repository=repository, issue_number=issue_number, fallback_title=fallback_title
    )
    return MaterializedPatch(
        changed_files=changed_files, commit_title=title, commit_body=body, group_changes=group_changes
    )
