import argparse
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from github.Issue import Issue
from github.PullRequest import PullRequest

import util
from issue_bot.classify import run_classification
from issue_bot.duplicates import (
    DUPLICATES_COMMENT_MARKER,
    MAX_ISSUE_BODY,
    comparison_issue,
    format_duplicates_comment,
    run_duplicate_check,
    select_candidates,
)
from issue_bot.events import Trigger, applied_events, trigger_from_event
from issue_bot.git_ops import (
    BranchState,
    check_remote_heads,
    delete_remote_branch,
    fetch_branch_state,
    issue_branch_name,
    locate_review_line,
    prepare_snapshots,
    sync_patch_branch,
)
from issue_bot.github_gateway import (
    EXPECTED_WORKFLOW_ERRORS,
    GitHubGateway,
    collect_images,
    error_summary,
    extract_linked_issue_number,
    fetch_issue_snapshot,
    is_bot_actor,
    skip_issue_reason,
)
from issue_bot.models import IssueBotError, IssueSnapshot
from issue_bot.repair import (
    PR_FEEDBACK_MARKER,
    REPAIR_COMMENT_MARKER,
    ResolvedRepair,
    format_pr_body,
    format_pr_feedback_comment,
    format_repair_comment,
    run_repair,
)
from issue_bot.runtime import log_progress
from issue_bot.snapshots import Snapshots
from issue_bot.workspace import QuerySession
from loader import reload_schools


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
    snapshot: IssueSnapshot,
    plan: ResolvedRepair,
    linked_pr: PullRequest | None,
    branch_state: BranchState,
) -> dict[str, Any]:
    if plan.kept:
        return {"status": "kept", "summary": plan.kept}
    base_commit = branch_state.base_sha
    fresh = fetch_issue_snapshot(
        gateway.repository.get_issue(issue.number),
        linked_pr=gateway.find_open_issue_pr(issue.number),
    )
    if fresh.revision != snapshot.revision:
        return {"status": "kept", "summary": "处理期间报告或讨论已变化，保留现有方案。"}

    if plan.patch:
        keys = applied_events(linked_pr.body) if linked_pr else []
        if snapshot.trigger:
            keys.append(snapshot.trigger.key)
        pr_body = format_pr_body(issue.number, plan.comparisons, base_commit, gateway.repository_name, keys)
        push = sync_patch_branch(
            branch_state,
            plan.patch,
            gateway.bot_git_author(),
            token=gateway.git_token,
        )
        if push.status == "unchanged" and linked_pr:
            return {"status": "kept", "summary": "补丁无变化。"}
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
            gateway.sync_comment(
                linked_pr.number, format_pr_feedback_comment(unplanned=plan.unplanned), PR_FEEDBACK_MARKER
            )
            result.update(pr_number=linked_pr.number, pr_url=linked_pr.html_url)
    elif plan.already_correct:
        check_remote_heads(branch_state, gateway.git_token)
        issue_body = format_repair_comment([], base_commit, gateway.repository_name, already_correct=True)
        result = gateway.sync_comment(issue, issue_body, REPAIR_COMMENT_MARKER)
        result["status"] = "already_correct"
        if linked_pr is not None:
            result["closed_pr"] = gateway.close_pull_request(
                linked_pr.number,
                "经最新主分支自动化核对，本 issue 提及的问题已不存在，自动关闭此过时 PR。",
            )
            if branch_state.remote_head_sha:
                delete_remote_branch(
                    branch_state.pr_branch,
                    branch_state.remote_head_sha,
                    token=gateway.git_token,
                )
    else:
        result = {"status": "skipped", "summary": "没有可执行的修复方案。"}

    if plan.unplanned:
        result["unplanned"] = plan.unplanned
    if plan.already_correct:
        result["already_correct"] = plan.already_correct
    return result


def triage_issue(
    gateway: GitHubGateway,
    number: int,
    *,
    plan_repair: bool,
    trigger: Trigger | None,
) -> dict[str, Any]:
    issue = gateway.repository.get_issue(number)
    report = {"issue_number": number, "status": "skipped", "warnings": []}
    if reason := skip_issue_reason(issue.raw_data):
        return dict(report, summary=reason)
    linked_pr = gateway.find_open_issue_pr(number)
    if trigger and trigger.pr_number and (not linked_pr or linked_pr.number != trigger.pr_number):
        return dict(report, summary="触发事件不属于当前开放的修复 PR。")
    if trigger and linked_pr and trigger.key in applied_events(linked_pr.body):
        return dict(report, summary="该事件已应用到当前 PR，跳过重复提交。")
    state = None
    if plan_repair:
        state = fetch_branch_state(
            gateway.repository.default_branch,
            issue_branch_name(number),
            bot_names=gateway.bot_author_names(),
            token=gateway.git_token,
        )
        if linked_pr and state.remote_head_sha != linked_pr.head.sha:
            return dict(report, summary="PR 分支在读取期间已更新，跳过本次任务。")
        if state.has_human_commits:
            if linked_pr:
                gateway.sync_comment(
                    linked_pr.number, format_pr_feedback_comment(human_commits=True), PR_FEEDBACK_MARKER
                )
            return dict(report, status="skipped_human_commits", summary="分支包含人工提交，保留原方案。")
        if (
            linked_pr
            and trigger
            and trigger.kind == "pull_request_review"
            and trigger.item.get("commit_id") != state.remote_head_sha
        ):
            return dict(report, summary="该 Review 不是针对当前 PR 版本提交的，已保留原方案。")

    with TemporaryDirectory() as temp:
        try:
            if state:
                snapshots, diff = prepare_snapshots(state, Path(temp), linked=linked_pr is not None)
                util.load_data(Path(temp))
            else:
                snapshots, diff = Snapshots(util.DATA_DIR), ""
            snapshot = fetch_issue_snapshot(issue, linked_pr, trigger)
            if snapshot.stale:
                return dict(report, summary="触发内容已编辑、删除或解决，跳过过期事件。")
            collect_images(snapshot)
            log_progress(
                f"已读取 {len(snapshot.feedback) + len(snapshot.timeline)} 条讨论和 {len(snapshot.images)} 张截图"
            )
            if state and snapshot.linked_pr:
                snapshot.linked_pr.current_patch = diff
                snapshot.linked_pr.effects = snapshots.compare("base", "pr").describe()
                for entry in (*snapshot.feedback, *snapshot.timeline):
                    if entry["kind"] == "行级批注":
                        entry["location"] = locate_review_line(state, snapshots, entry)

            queries = QuerySession(snapshots)
            classification = run_classification(snapshot, queries)
            report.update(summary=classification.summary, warnings=snapshot.warnings)
            if not classification.applicable:
                return report
            report["skills"] = classification.skills
            if state and classification.skills:
                plan = run_repair(snapshot, queries, classification, gateway.repository_name)
                report["repair"] = _sync_repair_result(gateway, issue, snapshot, plan, linked_pr, state)
                if report["repair"]["status"] == "kept":
                    return dict(report, status="kept")
        finally:
            if state:
                util.load_data()
                reload_schools()
    report.update(
        gateway.apply_classification(
            issue, subjects=classification.subjects, proposed_title=classification.title
        )
    )
    return report


def check_duplicate_issues(gateway: GitHubGateway, number: int) -> dict[str, Any]:
    report: dict[str, Any] = {"issue_number": number}
    data = gateway.repository.get_issue(number).raw_data
    for _ in range(2):
        if reason := skip_issue_reason(data):
            return dict(report, status="skipped", summary=reason)
        issue = comparison_issue(data, MAX_ISSUE_BODY)
        candidates = select_candidates(gateway.iter_issues(), issue)
        log_progress(f"Issue #{number} 筛选出 {len(candidates)} 个候选")
        duplicates = run_duplicate_check(issue, candidates) if candidates else []
        current_issue = gateway.repository.get_issue(number)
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


def main() -> int:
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

    p_triage = sub.add_parser(
        "triage", parents=[common], help="整理 Issue 标题与标签，并自动创建或更新修复 PR"
    )
    p_triage.add_argument("--no-repair", action="store_true", help="仅执行分类，跳过修复与 PR 创建")

    sub.add_parser("duplicates", parents=[common], help="检查重复 Issue 并同步提示评论")

    args = parser.parse_args()
    heading = "Issue triage & PR sync" if args.command == "triage" else "Issue duplicate check"
    formatter = _format_triage_markdown if args.command == "triage" else _format_duplicates_markdown

    try:
        number = args.issue
        trigger = None
        if number is None:
            path = os.environ.get("GITHUB_EVENT_PATH")
            event = json.loads(Path(path).read_text(encoding="utf-8")) if path else {}
            issue = event.get("issue", {})
            number = issue.get("number")
            if args.command == "triage":
                trigger = trigger_from_event(os.environ.get("GITHUB_EVENT_NAME", ""), event)
            if trigger:
                skip = None
                if is_bot_actor(event["sender"]) or is_bot_actor(trigger.item.get("user")):
                    skip = "跳过机器人事件。"
                elif (
                    trigger.kind == "pull_request_review"
                    and trigger.item["state"].lower() == "approved"
                    and not (trigger.item.get("body") or "").strip()
                ):
                    skip = "跳过无正文说明的 Approved Review。"
                elif trigger.pr_number:
                    pr = event.get("pull_request", issue)
                    number = extract_linked_issue_number(pr.get("body"))
                    if not number:
                        skip = "跳过非机器人管理的 PR。"
                if skip:
                    report = {"status": "skipped", "summary": skip}
                    _emit_summary(heading, report, formatter(report))
                    return 0
        if not number or number < 1:
            raise IssueBotError("必须通过参数或 GITHUB_EVENT_PATH 提供正整数 issue 编号")

        log_progress(f"开始执行 {args.command}（issue #{number}）")
        with GitHubGateway(args.repo) as gateway:
            if args.command == "triage":
                report = triage_issue(gateway, number, plan_repair=not args.no_repair, trigger=trigger)
            else:
                report = check_duplicate_issues(gateway, number)
    except EXPECTED_WORKFLOW_ERRORS as error:
        report = {"status": "failed", "summary": error_summary(error)}

    _emit_summary(heading, report, formatter(report))
    return 1 if report["status"] == "failed" else 0
