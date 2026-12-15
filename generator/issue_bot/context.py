import re
from datetime import datetime, timedelta, timezone

from issue_bot.duplicates import FORM_CONFIRMATION
from issue_bot.events import unquoted
from issue_bot.github_gateway import IMAGE_PATTERN, image_urls
from issue_bot.models import IssueSnapshot, MaterializedPatch, RepairSkill
from issue_bot.snapshots import Snapshots, format_groups

ROLES = {"maintainer": "（维护者）", "issue_author": "（报告人）"}
STATES = {"changes_requested": "请求修改", "approved": "批准", "commented": "评论", "dismissed": "已撤销"}
EVENTS = {"issues": "Issue", "issue_comment": "评论", "pull_request_review": "PR Review"}
ACTIONS = {"opened": "新建", "reopened": "重新打开", "created": "新增", "edited": "编辑", "submitted": "提交"}


def _date(stamp: str) -> str:
    if not stamp:
        return ""
    return datetime.fromisoformat(stamp).astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M")


def _material(text: str, issue: IssueSnapshot) -> str:
    def image_ref(match):
        urls = image_urls(match[0])
        index = issue.image_numbers.get(urls[0]) if urls else None
        return f"[图片 {index}]" if index else "[图片未载入]"

    return re.sub(IMAGE_PATTERN, image_ref, text, flags=re.I)


def _quote(text: str, issue: IssueSnapshot) -> str:
    return "\n".join("> " + line for line in _material(text, issue).strip().splitlines())


def _diff(text: str) -> str:
    fence = "`" * max(3, 1 + max(map(len, re.findall(r"`+", text)), default=0))
    return f"{fence}diff\n{text}\n{fence}"


def _discussion(entry: dict, issue: IssueSnapshot) -> str:
    author = "@" + entry["author"] + ROLES.get(entry["author_role"], "")
    labels = [_date(entry["created"]), entry["kind"], author, STATES.get(entry.get("state"))]
    if entry["created"] != entry["updated"]:
        labels.append("已编辑 " + _date(entry["updated"]))
    if entry.get("outdated"):
        labels.append("已过时")
    parts = ["### " + " · ".join(filter(None, labels))]
    if entry["kind"] == "行级批注":
        side = "修改前" if entry["side"] == "LEFT" else "修改后"
        path = entry["path"] if entry["path"] in ("data/raw.txt", "data/school.txt") else "其他文件"
        parts.append(
            f"{path} · {side}第 {entry['line'] or '未知'} 行 · {entry.get('location', '未核实位置')}"
        )
        if entry["diff_hunk"]:
            parts.append(_diff(entry["diff_hunk"]))
    parts.append(_quote(entry["body"], issue))
    return "\n\n".join(filter(None, parts))


def current_material(issue: IssueSnapshot) -> str:
    """只允许从本次新增的非引用文本中提取改动依据，历史讨论不具有强制更新效力。"""
    trigger = issue.trigger
    if not trigger:
        return ""
    if trigger.kind == "issues":
        if trigger.action == "reopened":
            return ""
        texts = [trigger.additions("title"), trigger.additions("body")]
    elif trigger.kind == "issue_comment":
        texts = [trigger.additions("body")]
    else:
        texts = [e["body"] for e in issue.feedback if not e.get("outdated") and e.get("state") != "dismissed"]
    return _material(unquoted("\n".join(texts)), issue)


def render_issue(issue: IssueSnapshot, skills: list[RepairSkill] | None = None) -> str:
    pr = issue.linked_pr
    trigger = issue.trigger
    lines = ["# 数据纠错任务", ""]
    if skills:
        lines.append("- 修复技能　" + "、".join(skills))
    lines.append(f"- 已有关联 PR #{pr.number}" if pr else "- 尚无关联 PR")
    if trigger:
        lines.append(f"- {ACTIONS[trigger.action]}{EVENTS[trigger.kind]} · @{trigger.actor}")
    if issue.feedback:
        lines.append("\n## 本次反馈")
        lines.extend("\n" + _discussion(c, issue) for c in issue.feedback)
    if trigger and trigger.action == "edited" and (added := current_material(issue)):
        lines.extend(["\n## 本次编辑新增的内容", "", _quote(added, issue)])
    body = FORM_CONFIRMATION.sub("", issue.body.replace("\r\n", "\n"))
    body = re.sub(r"<!--.*?-->", "", body, flags=re.S)
    body = re.sub(r"(?m)^### [^\n]+\n+_No response_\s*(?=^### |\Z)", "", body)
    lines.extend(
        [
            "\n## 原始报告",
            "",
            f"Issue #{issue.number} · @{issue.author} · {_date(issue.created)}",
            "",
            _quote(f"### {issue.title}\n\n{body.strip()}", issue),
        ]
    )
    if pr:
        lines.extend(["\n## 当前修复方案", "", f"PR #{pr.number}", "", _quote(pr.title, issue)])
        if pr.effects:
            lines.extend(["\n### 实际效果", "", pr.effects])
        if pr.current_patch:
            lines.extend(["\n### 相对于本次主分支的修改", "", _diff(pr.current_patch)])
    if issue.timeline:
        lines.append("\n## 历史讨论")
        lines.extend("\n" + _discussion(c, issue) for c in issue.timeline)
    if issue.warnings:
        lines.extend(["\n## 读取提示", "", *("- " + warning for warning in issue.warnings)])
    return "\n".join(lines)


def render_review(
    issue: IssueSnapshot, skills: list[RepairSkill], snapshots: Snapshots, patch: MaterializedPatch
) -> str:
    lines = [
        render_issue(issue, skills),
        "## 本次候选方案",
        "### 相对于主分支",
        snapshots.compare("base", "candidate").describe(),
    ]
    pr_groups = {}
    if issue.linked_pr:
        pr_groups = snapshots.compare("base", "pr").groups
        lines.extend(["### 相对于已有 PR", snapshots.compare("pr", "candidate").describe()])
    for name, change in sorted(patch.group_changes.items()):
        lines.extend([f"### {name}", "主分支　" + format_groups(change["before"])])
        if issue.linked_pr:
            groups = pr_groups[name][1] if name in pr_groups else change["before"]
            lines.append("当前 PR　" + format_groups(groups))
        lines.append("候选方案　" + format_groups(change["after"]))
        rows = ["物理行 | 有效行 | 主分支原文 | 候选标识符", "---|---|---|---"]
        for row in change["records"]:
            rows.append(
                f"{row['physical_line']} | {row['valid_line']} | {row['raw']} | {row['identifier_after'] or '空'}"
            )
        lines.append("\n".join(rows))
    return "\n\n".join(lines)
