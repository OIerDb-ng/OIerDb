import argparse
import json
import os
from pathlib import Path
from typing import Any

from github.Issue import Issue

from issue_bot.classify import run_classification
from issue_bot.duplicates import (
    DUPLICATES_COMMENT_MARKER,
    MAX_ISSUE_BODY,
    comparison_issue,
    format_duplicates_comment,
    run_duplicate_check,
    select_candidates,
)
from issue_bot.github_gateway import (
    EXPECTED_WORKFLOW_ERRORS,
    GitHubGateway,
    error_summary,
    fetch_issue_snapshot,
    require_api_key,
    require_github_token,
    skip_issue_reason,
)
from issue_bot.repair import (
    REPAIR_COMMENT_MARKER,
    RepairSession,
    format_repair_comment,
    run_repair,
)
from issue_bot.runtime import log_progress
from issue_bot.models import IssueBotError, IssueSnapshot, RepairSkill
from issue_bot.workspace import QuerySession, RepoQueryCache, current_commit_sha


def _load_github_event() -> dict[str, Any]:
    if event_path := os.environ.get("GITHUB_EVENT_PATH"):
        return json.loads(Path(event_path).read_text(encoding="utf-8"))
    return {}


def _resolve_issue_number(explicit: int | None, event: dict[str, Any]) -> int:
    number = explicit if explicit is not None else event.get("issue", {}).get("number")
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise IssueBotError("必须通过参数或 GITHUB_EVENT_PATH 提供正整数 issue 编号")
    return number


def _emit_summary(heading: str, report: dict[str, Any], markdown_lines: list[str]) -> None:
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if summary_path := os.environ.get("GITHUB_STEP_SUMMARY"):
        body = "\n".join([f"## {heading}", "", *markdown_lines, ""])
        with open(summary_path, "a", encoding="utf-8") as output:
            output.write(body)


def _format_triage_markdown(report: dict[str, Any]) -> list[str]:
    lines = [f"- **状态**：`{report['status']}`"]
    if number := report.get("issue_number"):
        lines.insert(0, f"- **Issue**：#{number}")
    if summary := report.get("summary"):
        lines.append(f"- **摘要**：{summary}")
    if report.get("old_title") != report.get("new_title") and report.get("new_title"):
        lines.append(f"- **标题更新**：`{report['old_title']}` → `{report['new_title']}`")
    if added := report.get("labels_added"):
        lines.append(f"- **新增标签**：{', '.join(f'`{x}`' for x in added)}")
    if removed := report.get("labels_removed"):
        lines.append(f"- **移除标签**：{', '.join(f'`{x}`' for x in removed)}")
    if skills := report.get("skills"):
        lines.append(f"- **匹配技能**：{', '.join(f'`{s}`' for s in skills)}")
    if repair := report.get("repair"):
        repair_line = f"- **修复方案**：`{repair['status']}`"
        if url := repair.get("comment_url"):
            repair_line += f"（[查看评论]({url})）"
        elif detail := repair.get("summary"):
            repair_line += f" — {detail}"
        lines.append(repair_line)
    for warning in report.get("warnings", ()):
        lines.append(f"- **警告**：{warning}")
    return lines


def _format_duplicates_markdown(report: dict[str, Any]) -> list[str]:
    lines = [f"- **状态**：`{report['status']}`"]
    if number := report.get("issue_number"):
        lines.insert(0, f"- **Issue**：#{number}")
    if summary := report.get("summary"):
        lines.append(f"- **摘要**：{summary}")
    if "duplicate_numbers" in report:
        nums = report["duplicate_numbers"]
        rendered = ", ".join(f"#{n}" for n in nums) if nums else "无"
        lines.append(f"- **疑似重复**：{rendered}")
    if comment := report.get("comment"):
        comment_line = f"- **评论同步**：`{comment['status']}`"
        if url := comment.get("comment_url"):
            comment_line += f"（[查看评论]({url})）"
        lines.append(comment_line)
    return lines


def _plan_repair(
    gateway: GitHubGateway,
    issue: Issue,
    api_key: str,
    snapshot: IssueSnapshot,
    skills: list[RepairSkill],
    *,
    cache: RepoQueryCache,
) -> dict[str, Any]:
    session = RepairSession(warnings=snapshot.warnings.copy(), cache=cache)
    try:
        plan = run_repair(api_key, snapshot, session, skills)
        body = format_repair_comment(
            plan.comparisons,
            current_commit_sha(),
            gateway.repository_name,
            already_correct=bool(plan.already_correct) and not plan.unplanned,
        )
        if body is None:
            result: dict[str, Any] = {"status": "skipped", "summary": "没有可展示的处理前后对比。"}
        else:
            log_progress("写入修复方案评论")
            result = gateway.sync_comment(issue, body, REPAIR_COMMENT_MARKER)
        if plan.unplanned:
            result["unplanned"] = plan.unplanned
        if plan.already_correct:
            result["already_correct"] = plan.already_correct
    except EXPECTED_WORKFLOW_ERRORS as error:
        result = {"status": "failed", "summary": error_summary(error)}
    if session.warnings:
        result["warnings"] = session.warnings
    return result


def triage_issue(
    gateway: GitHubGateway,
    number: int,
    api_key: str,
    *,
    plan_repair: bool = True,
) -> dict[str, Any]:
    issue = gateway.get_issue(number)
    data = issue.raw_data
    report: dict[str, Any] = {"issue_number": number, "status": "skipped", "warnings": []}
    if reason := skip_issue_reason(data):
        return dict(report, summary=reason)
    require_api_key(api_key)

    snapshot = fetch_issue_snapshot(issue)
    cache = RepoQueryCache()
    session = QuerySession(warnings=snapshot.warnings.copy(), cache=cache)
    classification = run_classification(api_key, snapshot, session)
    report.update(summary=classification.summary, warnings=session.warnings)
    if not classification.applicable:
        return report

    report["skills"] = classification.skills
    report.update(
        gateway.apply_classification(
            issue,
            subjects=classification.subjects,
            proposed_title=classification.title,
        )
    )
    if plan_repair and classification.skills:
        report["repair"] = _plan_repair(
            gateway, issue, api_key, snapshot, classification.skills, cache=cache
        )
    return report


def check_duplicate_issues(
    gateway: GitHubGateway,
    number: int,
    api_key: str,
) -> dict[str, Any]:
    report: dict[str, Any] = {"issue_number": number}
    issue_obj = gateway.get_issue(number)
    data = issue_obj.raw_data
    for _ in range(2):
        if reason := skip_issue_reason(data):
            return dict(report, status="skipped", summary=reason)

        issue = comparison_issue(data, MAX_ISSUE_BODY)
        candidates = select_candidates(gateway.iter_issues(), issue)
        log_progress(f"Issue #{number} 筛选出 {len(candidates)} 个候选")
        if candidates:
            require_api_key(api_key)
        duplicates = run_duplicate_check(api_key, issue, candidates) if candidates else []

        current_issue = gateway.get_issue(number)
        current = current_issue.raw_data
        if all(current.get(field) == data.get(field) for field in ("state", "title", "body")):
            comment = gateway.sync_comment(
                current_issue,
                format_duplicates_comment(duplicates),
                DUPLICATES_COMMENT_MARKER,
                require_bot=True,
            )
            return dict(report, status="checked", duplicate_numbers=duplicates, comment=comment)
        data = current
        log_progress(f"Issue #{number} 在检查期间发生变更")

    return dict(report, status="skipped", summary="Issue 在检查期间发生变更，跳过本次评论写入。")


def _build_gateway(repository_name: str) -> GitHubGateway:
    return GitHubGateway(
        repository_name,
        require_github_token(),
        bot_token=os.environ.get("OIERDB_BOT_TOKEN", ""),
        bot_slug=os.environ.get("OIERDB_BOT_SLUG", ""),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="issue_bot",
        description="OIerDb GitHub Issue 分类、修复方案模拟与查重机器人。",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("issue", nargs="?", type=int, help="Issue 编号（省略时从 GITHUB_EVENT_PATH 读取）")
    common.add_argument(
        "--repo",
        default=os.environ.get("GITHUB_REPOSITORY", "OIerDb-ng/OIerDb"),
        help="GitHub 仓库 owner/repo",
    )

    p_triage = sub.add_parser("triage", parents=[common], help="整理 Issue 标题与标签，并按需生成修复对比方案")
    p_triage.add_argument("--no-repair", action="store_true", help="仅执行分类，跳过修复方案模拟与评论")

    sub.add_parser("duplicates", parents=[common], help="检查重复 Issue 并同步提示评论")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    heading = "Issue triage" if args.command == "triage" else "Issue duplicate check"
    formatter = _format_triage_markdown if args.command == "triage" else _format_duplicates_markdown

    try:
        event = _load_github_event()
        if args.command == "triage":
            event_name = os.environ.get("GITHUB_EVENT_NAME") or ""
            expected_action = {"issues": "opened", "issue_comment": "created"}.get(event_name)
            if expected_action and event.get("action") != expected_action:
                report = {"status": "skipped", "summary": f"仅处理 {event_name}.{expected_action} 事件。"}
                _emit_summary(heading, report, formatter(report))
                return 0

        number = _resolve_issue_number(args.issue, event)
        api_key = os.environ.get("OPENROUTER_API_KEY", "")
        log_progress(f"开始执行 {args.command}（issue #{number}）")
        with _build_gateway(args.repo) as gateway:
            if args.command == "triage":
                report = triage_issue(gateway, number, api_key, plan_repair=not args.no_repair)
            else:
                report = check_duplicate_issues(gateway, number, api_key)
    except EXPECTED_WORKFLOW_ERRORS as error:
        report = {"status": "failed", "summary": error_summary(error)}

    _emit_summary(heading, report, formatter(report))
    if report["status"] == "failed" or report.get("repair", {}).get("status") == "failed":
        return 1
    return 0
