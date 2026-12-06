#!/usr/bin/env python3
"""整理 issue 的标题和标签，按需生成修复方案。"""

import argparse
import base64
from datetime import datetime, timedelta, timezone
from html import unescape
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import urljoin, urlparse

from github import Github, GithubException
from github.Issue import Issue
from github.Repository import Repository
import requests

GENERATOR_DIR = Path(__file__).resolve().parents[1]
# generator/agents 使用命名空间包，避免遮蔽第三方 agents SDK。
sys.path[:0] = [str(GENERATOR_DIR.parent), str(GENERATOR_DIR)]
from generator.agents.issue_classify import ClassificationResult  # noqa: E402
from generator.agents.issue_queries import QueryContext  # noqa: E402
from generator.agents.issue_repair import Comparison, ComparisonEntry, RepairSkill, SKILL_NAMES  # noqa: E402
from generator.agents.issue_runner import (  # noqa: E402
    IssueInput,
    log_progress,
    run_classification,
    run_repair,
)
from generator.tools.comment import github_client  # noqa: E402
from generator.tools.issue_common import (  # noqa: E402
    EXPECTED_WORKFLOW_ERRORS,
    IssueToolError,
    emit_report,
    error_summary,
    is_bot_actor,
    require_github_token,
    skip_issue_reason,
    sync_issue_comment,
    validate_repository,
)

SUBJECT_LABELS = {"oier": "选手信息错误", "school": "学校信息错误"}
LABEL_COLORS = {"oier": "1d76db", "school": "0e8a16"}
MANAGED_LABELS = {label.casefold() for label in (*SUBJECT_LABELS.values(), "bug", "enhancement")}
MAX_IMAGES = 4
MAX_IMAGE_BYTES = 5 * 1024 * 1024
REPAIR_COMMENT_MARKER = "<!-- oierdb-repair-plan -->"
NO_ISSUE_MESSAGE = "经初步自动化分析发现目前 issue 中提到的问题在检查时已不存在，请检查问题描述是否正确"
MARKDOWN_ENTITIES = str.maketrans({char: f"&#{ord(char)};" for char in "\\`*_{}[]<>&~|!#"})


def label_names(issue):
    return sorted(label["name"] if isinstance(label, dict) else label for label in issue.get("labels", []))


class ImageParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.urls = []

    def handle_starttag(self, tag, attrs):
        if tag == "img":
            source = dict(attrs).get("src")
            if source:
                self.urls.append(source)


def image_urls(body):
    urls = []
    pattern = r"!\[[^\]]*\]\(\s*(?:<([^>]+)>|([^\s)]+))(?:\s+[^)]*)?\)|<img\b[^>]*>"
    for match in re.finditer(pattern, body or "", re.IGNORECASE):
        if match[1] or match[2]:
            urls.append(unescape(match[1] or match[2]))
        else:
            parser = ImageParser()
            parser.feed(match[0])
            urls.extend(parser.urls)
    return list(dict.fromkeys(urls))


def allowed_image_url(value, *, redirect=False):
    try:
        url = urlparse(value)
        port = url.port
    except ValueError:
        return False
    if url.scheme != "https" or url.username or url.password or port not in (None, 443):
        return False
    if url.hostname == "github.com":
        return bool(re.fullmatch(r"/user-attachments/assets/[0-9a-fA-F-]+", url.path))
    if url.hostname in {"user-images.githubusercontent.com", "private-user-images.githubusercontent.com"}:
        return True
    if redirect:
        return url.hostname in {
            "objects.githubusercontent.com",
            "release-assets.githubusercontent.com",
        } or bool(
            re.fullmatch(
                r"github-production-user-asset-[0-9a-f]+\.s3(?:[.-][a-z0-9-]+)?\.amazonaws\.com", url.hostname or ""
            )
        )
    return False


def image_mime(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    raise ValueError("图片格式不是 PNG、JPEG 或 WebP")


def _parse_content_length(header_value: str | None) -> int | None:
    if not header_value:
        return None
    try:
        return int(header_value)
    except ValueError:
        return None


def download_image(session, url):
    for attempt in range(4):
        if not allowed_image_url(url, redirect=attempt > 0):
            raise ValueError("图片地址或重定向不在 GitHub 托管来源内")
        with session.get(url, stream=True, allow_redirects=False, timeout=(10, 15)) as response:
            if response.status_code in (301, 302, 303, 307, 308):
                url = urljoin(url, response.headers.get("Location", ""))
                continue
            if response.status_code != 200:
                raise ValueError(f"图片下载 HTTP {response.status_code}")
            content_length = _parse_content_length(response.headers.get("Content-Length"))
            if content_length is not None and content_length > MAX_IMAGE_BYTES:
                raise ValueError("图片超过 5 MiB")
            data = bytearray()
            for chunk in response.iter_content(65536):
                data.extend(chunk)
                if len(data) > MAX_IMAGE_BYTES:
                    raise ValueError("图片超过 5 MiB")
            mime = image_mime(data)
            return {
                "type": "input_image",
                "image_url": f"data:{mime};base64,{base64.b64encode(data).decode()}",
                "detail": "auto",
            }
    raise ValueError("图片重定向次数过多")


def collect_images(*bodies: str):
    images, warnings = [], []
    urls = list(dict.fromkeys(url for body in bodies for url in image_urls(body)))
    with requests.Session() as session:
        session.trust_env = False
        for index, url in enumerate(urls[:MAX_IMAGES], 1):
            try:
                images.append(download_image(session, url))
            except ValueError as error:
                warnings.append(f"第 {index} 张截图不可用（{error}）。")
            except requests.RequestException as error:
                warnings.append(f"第 {index} 张截图不可用（{type(error).__name__}）。")
    if len(urls) > MAX_IMAGES:
        warnings.append(f"截图共 {len(urls)} 张，仅读取前 {MAX_IMAGES} 张。")
    return images, warnings


def ensure_label(repository: Repository, subject: str) -> None:
    name = SUBJECT_LABELS[subject]
    try:
        repository.get_label(name)
        return
    except GithubException as error:
        if error.status != 404:
            raise
    try:
        repository.create_label(name, LABEL_COLORS[subject])
    except GithubException as error:
        if error.status != 422:
            raise
        repository.get_label(name)


def _markdown_text(value: str) -> str:
    return " ".join(value.splitlines()).translate(MARKDOWN_ENTITIES)


def _format_entries(entries: list[ComparisonEntry]) -> str:
    lines = []
    for entry in entries:
        lines.append(f"- {_markdown_text(entry['label'] or '(空)')}")
        lines.extend(f"  - {_markdown_text(item)}" for item in entry["items"])
    return "\n".join(lines)


def format_repair_comment(
    comparisons: list[tuple[RepairSkill, Comparison]], commit: str, repository: str, *, already_correct: bool = False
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
        raise IssueToolError("修复方案超出评论长度限制")
    return body


def plan_issue_repair(
    client: Github,
    repository_name: str,
    issue: Issue,
    api_key: str,
    agent_input: IssueInput,
    skills: list[RepairSkill],
    *,
    warnings: list[str],
) -> dict:
    context = QueryContext(warnings=warnings.copy())
    try:
        plan = run_repair(api_key, agent_input, context, skills)
        source = context.data_sources.get("repository", {})
        commit = source.get("commit") or os.environ.get("GITHUB_SHA", "")
        body = format_repair_comment(
            plan.comparisons,
            commit,
            repository_name,
            already_correct=bool(plan.already_correct) and not plan.unplanned,
        )
        if body is None:
            result = {"status": "skipped", "summary": "没有可展示的处理前后对比。"}
        else:
            log_progress("写入修复方案评论")
            result = sync_issue_comment(client, repository_name, issue, body, REPAIR_COMMENT_MARKER)
        if plan.unplanned:
            result["unplanned"] = plan.unplanned
        if plan.already_correct:
            result["already_correct"] = plan.already_correct
    except EXPECTED_WORKFLOW_ERRORS as error:
        result = {"status": "failed", "summary": error_summary(error)}
    return dict(result, warnings=context.warnings, data_sources=context.data_sources, queries=context.queries)


def _has_human_rename(issue: Issue) -> bool:
    return any(event.event == "renamed" and not is_bot_actor(event.actor) for event in issue.get_events())


def update_classification(repository: Repository, issue: Issue, classification: ClassificationResult) -> dict:
    issue.update()
    data = issue.raw_data
    old_title = data["title"]
    old_labels = label_names(data)
    labels = sorted({
        *(label for label in old_labels if label.casefold() not in MANAGED_LABELS),
        *(SUBJECT_LABELS[subject] for subject in classification.subjects),
    })

    changes = {}
    if labels != old_labels:
        for subject in classification.subjects:
            ensure_label(repository, subject)
        changes["labels"] = labels

    title = classification.title or old_title
    if title != old_title:
        if _has_human_rename(issue):
            log_progress("issue 标题已有人工修改记录，跳过改名")
            title = old_title
        else:
            changes["title"] = title

    report = {
        "old_title": old_title,
        "new_title": title,
        "labels_added": sorted(set(labels) - set(old_labels)),
        "labels_removed": sorted(set(old_labels) - set(labels)),
    }

    if not changes:
        return dict(report, status="unchanged")

    log_progress("更新 issue 分类结果")
    issue.edit(**changes)
    return dict(report, status="updated")


def classify_issue(client: Github, repository_name: str, number: int, api_key: str, *, plan_repair=False) -> dict:
    repository = client.get_repo(repository_name)
    issue = repository.get_issue(number)
    data = issue.raw_data
    report = {
        "issue_number": number,
        "status": "skipped",
        "warnings": [],
    }
    if reason := skip_issue_reason(data):
        return dict(report, summary=reason)
    if not api_key:
        raise IssueToolError("缺少 OPENROUTER_API_KEY")

    body = data.get("body") or ""
    comments = [
        {"author": comment.user.login, "body": comment.body}
        for comment in issue.get_comments()
        if comment.user and comment.user.type == "User" and (comment.body or "").strip()
    ]
    images, image_warnings = collect_images(body, *(comment["body"] for comment in comments))
    log_progress(f"已读取 {len(comments)} 条评论和 {len(images)} 张截图")
    agent_input = IssueInput(data["title"], body, label_names(data), images, comments=comments)
    context = QueryContext(warnings=image_warnings.copy())
    classification = run_classification(api_key, agent_input, context)
    report.update(
        summary=classification.summary,
        warnings=context.warnings,
        data_sources=context.data_sources,
        queries=context.queries,
    )
    if not classification.applicable:
        return report

    report["skills"] = classification.skills
    report.update(update_classification(repository, issue, classification))
    if plan_repair and classification.skills:
        report["repair_plan"] = plan_issue_repair(
            client, repository_name, issue, api_key, agent_input, classification.skills, warnings=image_warnings
        )
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--issue-number", type=int)
    parser.add_argument("--repository", default=os.environ.get("GITHUB_REPOSITORY", "OIerDb-ng/OIerDb"))
    parser.add_argument("--plan-repair", action="store_true", help="分类后为匹配的修复技能生成方案")
    args = parser.parse_args()
    try:
        event = {}
        if event_path := os.environ.get("GITHUB_EVENT_PATH"):
            event = json.loads(Path(event_path).read_text(encoding="utf-8"))
        event_name = os.environ.get("GITHUB_EVENT_NAME")
        expected_action = {"issues": "opened", "issue_comment": "created"}.get(event_name)
        if expected_action and event.get("action") != expected_action:
            emit_report(
                {"status": "skipped", "summary": f"仅处理 {event_name}.{expected_action} 事件。"},
                heading="Issue classification",
            )
            return 0
        number = args.issue_number if args.issue_number is not None else event.get("issue", {}).get("number")
        if isinstance(number, bool) or not isinstance(number, int) or number < 1:
            raise IssueToolError("issue_number 必须为正整数")
        repository_name = validate_repository(args.repository)
        token = require_github_token()
        log_progress(f"开始处理 issue #{number}")
        with github_client(token) as client:
            report = classify_issue(
                client,
                repository_name,
                number,
                os.environ.get("OPENROUTER_API_KEY", ""),
                plan_repair=args.plan_repair,
            )
        emit_report(report, heading="Issue classification")
        return int(report.get("repair_plan", {}).get("status") == "failed")
    except EXPECTED_WORKFLOW_ERRORS as error:
        emit_report({"status": "failed", "summary": error_summary(error)}, heading="Issue classification")
        return 1


if __name__ == "__main__":
    sys.exit(main())
