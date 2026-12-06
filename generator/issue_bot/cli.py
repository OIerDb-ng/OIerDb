import argparse
import json
import os
from pathlib import Path
from typing import Any

from github.Issue import Issue
from github.PullRequest import PullRequest

from issue_bot.classify import run_classification
from issue_bot.duplicates import (
    DUPLICATES_COMMENT_MARKER,
    MAX_ISSUE_BODY,
    comparison_issue,
    format_duplicates_comment,
    run_duplicate_check,
    select_candidates,
)
from issue_bot.git_ops import (
    BranchState,
    delete_remote_branch,
    fetch_branch_state,
    issue_branch_name,
    read_branch_patch,
    sync_patch_branch,
)
from issue_bot.github_gateway import (
    EXPECTED_WORKFLOW_ERRORS,
    GitHubGateway,
    error_summary,
    extract_linked_issue_number,
    fetch_issue_snapshot,
    is_bot_actor,
    require_api_key,
    require_github_token,
    skip_issue_reason,
)
from issue_bot.models import IssueBotError, IssueSnapshot, RepairSkill
from issue_bot.repair import (
    PR_FEEDBACK_MARKER,
    REPAIR_COMMENT_MARKER,
    RepairSession,
    format_pr_body,
    format_pr_feedback_comment,
    format_repair_comment,
    run_repair,
)
from issue_bot.runtime import log_progress
from issue_bot.workspace import QuerySession, REPO_ROOT, RepoQueryCache, current_commit_sha


def _load_github_event() -> dict[str, Any]:
    if event_path := os.environ.get("GITHUB_EVENT_PATH"):
        return json.loads(Path(event_path).read_text(encoding="utf-8"))
    return {}


def _resolve_triage_target(
    explicit: int | None,
    event_name: str,
    event: dict[str, Any],
) -> tuple[int | None, str | None]:
    if explicit is not None:
        if isinstance(explicit, bool) or not isinstance(explicit, int) or explicit < 1:
            raise IssueBotError("issue 编号必须为正整数")
        return explicit, None

    if event_name == "issues":
        if event.get("action") not in {"opened", "edited", "reopened"} or is_bot_actor(event.get("sender")):
            return None, "跳过非预期的 issues 事件。"
        number = (event.get("issue") or {}).get("number")
    elif event_name == "issue_comment":
        if (
            event.get("action") not in {"created", "edited"}
            or is_bot_actor(event.get("sender"))
            or is_bot_actor((event.get("comment") or {}).get("user"))
        ):
            return None, "跳过非预期的评论事件。"
        issue_data = event.get("issue") or {}
        if "pull_request" in issue_data:
            linked = extract_linked_issue_number(issue_data.get("body"))
            return (linked, None) if linked else (None, "跳过非机器人管理的 PR 评论。")
        number = issue_data.get("number")
    elif event_name == "pull_request_review":
        review = event.get("review") or {}
        if (
            event.get("action") != "submitted"
            or is_bot_actor(event.get("sender"))
            or is_bot_actor(review.get("user"))
        ):
            return None, "跳过非预期的 Review 事件。"
        if (review.get("state") or "").lower() == "approved" and not (review.get("body") or "").strip():
            return None, "跳过无正文说明的 Approved Review。"
        linked = extract_linked_issue_number((event.get("pull_request") or {}).get("body"))
        return (linked, None) if linked else (None, "跳过非机器人管理的 PR Review。")
    else:
        number = (event.get("issue") or {}).get("number")

    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise IssueBotError("必须通过参数或 GITHUB_EVENT_PATH 提供正整数 issue 编号")
    return number, None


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
        line = f"- **修复执行**：`{repair['status']}`"
        if pr_url := repair.get("pr_url"):
            line += f"（PR [#{repair.get('pr_number')}]({pr_url})）"
        elif url := repair.get("comment_url"):
            line += f"（[查看评论]({url})）"
        elif detail := repair.get("summary"):
            line += f" — {detail}"
        lines.append(line)
        if branch := repair.get("branch"):
            sha = repair.get("commit_sha", "")
            lines.append(f"- **修复分支**：`{branch}`" + (f" @ `{sha[:7]}`" if sha else ""))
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
        lines.append(f"- **疑似重复**：{', '.join(f'#{n}' for n in nums) if nums else '无'}")
    if comment := report.get("comment"):
        line = f"- **评论同步**：`{comment['status']}`"
        if url := comment.get("comment_url"):
            line += f"（[查看评论]({url})）"
        lines.append(line)
    return lines


def _sync_repair_result(
    gateway: GitHubGateway,
    issue: Issue,
    api_key: str,
    snapshot: IssueSnapshot,
    skills: list[RepairSkill],
    *,
    cache: RepoQueryCache,
    fallback_title: str | None,
    linked_pr: PullRequest | None,
    branch_state: BranchState,
) -> dict[str, Any]:
    session = RepairSession(warnings=snapshot.warnings.copy(), cache=cache)
    try:
        plan = run_repair(
            api_key,
            snapshot,
            session,
            skills,
            repository=gateway.repository_name,
            fallback_title=fallback_title,
        )
        base_commit = branch_state.base_sha or current_commit_sha()

        if plan.patch is not None and not plan.unplanned:
            if branch_state.has_human_commits:
                log_progress("检测到分支存在人工提交，跳过重写分支")
                result: dict[str, Any] = {"status": "skipped_human_commits", "summary": "PR 分支包含人工提交，未自动覆盖。"}
                if linked_pr is not None:
                    gateway.sync_comment(linked_pr.number, format_pr_feedback_comment(human_commits=True), PR_FEEDBACK_MARKER)
                    result.update(pr_number=linked_pr.number, pr_url=linked_pr.html_url)
            else:
                push = sync_patch_branch(
                    REPO_ROOT,
                    branch_state,
                    plan.patch,
                    gateway.bot_git_author(),
                    pr_mergeable=linked_pr.mergeable if linked_pr is not None else None,
                    token=gateway.git_token,
                )
                pr_body = format_pr_body(issue.number, plan.comparisons, push.base_sha, gateway.repository_name)
                pr = gateway.upsert_pull_request(
                    branch=push.branch,
                    base_branch=branch_state.base_branch,
                    title=plan.patch.commit_title,
                    body=pr_body,
                    existing_pr=linked_pr,
                )
                gateway.sync_comment(pr["pr_number"], None, PR_FEEDBACK_MARKER)
                issue_body = format_repair_comment(
                    plan.comparisons,
                    push.base_sha,
                    gateway.repository_name,
                    pr_number=pr["pr_number"],
                    pr_url=pr["pr_url"],
                )
                comment = gateway.sync_comment(issue, issue_body, REPAIR_COMMENT_MARKER)
                result = {
                    "status": pr["status"],
                    "push_status": push.status,
                    "branch": push.branch,
                    "commit_sha": push.commit_sha,
                    "pr_number": pr["pr_number"],
                    "pr_url": pr["pr_url"],
                    "comment_url": comment.get("comment_url"),
                }
        elif plan.unplanned:
            issue_body = format_repair_comment(
                plan.comparisons,
                base_commit,
                gateway.repository_name,
                unplanned=plan.unplanned,
                pr_number=linked_pr.number if linked_pr is not None else None,
                pr_url=linked_pr.html_url if linked_pr is not None else None,
            )
            result = gateway.sync_comment(issue, issue_body, REPAIR_COMMENT_MARKER)
            result["status"] = "needs_clarification"
            if linked_pr is not None:
                gateway.sync_comment(linked_pr.number, format_pr_feedback_comment(unplanned=plan.unplanned), PR_FEEDBACK_MARKER)
                result.update(pr_number=linked_pr.number, pr_url=linked_pr.html_url)
        elif plan.already_correct:
            issue_body = format_repair_comment([], base_commit, gateway.repository_name, already_correct=True)
            result = gateway.sync_comment(issue, issue_body, REPAIR_COMMENT_MARKER)
            if linked_pr is not None and not branch_state.has_human_commits:
                result["closed_pr"] = gateway.close_pull_request(
                    linked_pr.number,
                    "经最新主分支自动化核对，本 issue 提及的问题已不存在，自动关闭此过时 PR。",
                )
                if branch_state.remote_head_sha:
                    delete_remote_branch(
                        REPO_ROOT, branch_state.pr_branch, branch_state.remote_head_sha, token=gateway.git_token
                    )
        else:
            result = {"status": "skipped", "summary": "没有可执行的修复方案。"}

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
    report: dict[str, Any] = {"issue_number": number, "status": "skipped", "warnings": []}
    if reason := skip_issue_reason(issue.raw_data):
        return dict(report, summary=reason)
    require_api_key(api_key)

    linked_pr = gateway.find_open_issue_pr(number)
    branch_state: BranchState | None = None
    current_patch = ""
    if plan_repair:
        branch_state = fetch_branch_state(
            REPO_ROOT,
            gateway.default_branch,
            issue_branch_name(number),
            bot_names=gateway.bot_author_names(),
            token=gateway.git_token,
        )
        if linked_pr is not None and branch_state.remote_head_sha:
            current_patch = read_branch_patch(REPO_ROOT, branch_state.base_sha, branch_state.remote_head_sha)

    snapshot = fetch_issue_snapshot(issue, linked_pr=linked_pr, current_patch=current_patch)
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
        assert branch_state is not None
        report["repair"] = _sync_repair_result(
            gateway,
            issue,
            api_key,
            snapshot,
            classification.skills,
            cache=cache,
            fallback_title=classification.title,
            linked_pr=linked_pr,
            branch_state=branch_state,
        )
    return report


def check_duplicate_issues(gateway: GitHubGateway, number: int, api_key: str) -> dict[str, Any]:
    report: dict[str, Any] = {"issue_number": number}
    data = gateway.get_issue(number).raw_data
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
                current_issue, format_duplicates_comment(duplicates), DUPLICATES_COMMENT_MARKER, require_bot=True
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
        description="OIerDb GitHub Issue 分类、自动修复建 PR 与查重机器人。",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("issue", nargs="?", type=int, help="Issue 编号（省略时从 GITHUB_EVENT_PATH 读取）")
    common.add_argument(
        "--repo",
        default=os.environ.get("GITHUB_REPOSITORY", "OIerDb-ng/OIerDb"),
        help="GitHub 仓库 owner/repo",
    )

    p_triage = sub.add_parser("triage", parents=[common], help="整理 Issue 标题与标签，并自动创建或更新修复 PR")
    p_triage.add_argument("--no-repair", action="store_true", help="仅执行分类，跳过修复与 PR 创建")

    sub.add_parser("duplicates", parents=[common], help="检查重复 Issue 并同步提示评论")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    heading = "Issue triage & PR sync" if args.command == "triage" else "Issue duplicate check"
    formatter = _format_triage_markdown if args.command == "triage" else _format_duplicates_markdown

    try:
        event = _load_github_event()
        if args.command == "triage":
            number, skip_reason = _resolve_triage_target(args.issue, os.environ.get("GITHUB_EVENT_NAME") or "", event)
            if skip_reason is not None or number is None:
                report = {"status": "skipped", "summary": skip_reason or "跳过本次事件。"}
                _emit_summary(heading, report, formatter(report))
                return 0
        else:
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
    return 1 if report["status"] == "failed" or report.get("repair", {}).get("status") == "failed" else 0
