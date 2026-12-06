import base64
from collections.abc import Iterator
from contextlib import ExitStack
from html import unescape
from html.parser import HTMLParser
import os
import re
from typing import Any
from urllib.parse import urljoin, urlparse

from github import Github, GithubException
from github.Issue import Issue
from github.Repository import Repository
import requests
from requests.utils import parse_header_links

from issue_bot.runtime import log_progress
from issue_bot.models import IssueBotError, IssueSnapshot, SubjectKind
from tools.comment import github_client, upsert_comment

SUBJECT_LABELS: dict[SubjectKind, str] = {"oier": "选手信息错误", "school": "学校信息错误"}
LABEL_COLORS: dict[SubjectKind, str] = {"oier": "1d76db", "school": "0e8a16"}
MANAGED_LABELS = {label.casefold() for label in (*SUBJECT_LABELS.values(), "bug", "enhancement")}

MAX_IMAGES = 4
MAX_IMAGE_BYTES = 5 * 1024 * 1024

EXPECTED_WORKFLOW_ERRORS = (
    IssueBotError,
    GithubException,
    requests.RequestException,
)


def validate_repository(repository: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository or ""):
        raise IssueBotError("请通过 --repo 或 GITHUB_REPOSITORY 指定 owner/repo")
    return repository


def require_github_token() -> str:
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
    if not token:
        raise IssueBotError("缺少 GITHUB_TOKEN 或 GH_TOKEN")
    return token


def require_api_key(api_key: str) -> str:
    if not api_key:
        raise IssueBotError("缺少 OPENROUTER_API_KEY")
    return api_key


def is_bot_actor(actor: Any) -> bool:
    if not actor:
        return False
    if isinstance(actor, dict):
        actor_type = actor.get("type")
        login = actor.get("login") or ""
    else:
        actor_type = getattr(actor, "type", None)
        login = getattr(actor, "login", "") or ""
    return actor_type == "Bot" or login.endswith("[bot]")


def skip_issue_reason(data: dict[str, Any]) -> str | None:
    if (
        data.get("state") != "open"
        or "pull_request" in data
        or is_bot_actor(data.get("user"))
    ):
        return "跳过已关闭的 issue、Pull Request 或机器人提交。"
    return None


def label_names(issue: dict[str, Any]) -> list[str]:
    return sorted(label["name"] if isinstance(label, dict) else label for label in issue.get("labels", []))


class _ImageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.urls: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "img":
            source = dict(attrs).get("src")
            if source:
                self.urls.append(source)


def image_urls(body: str | None) -> list[str]:
    urls: list[str] = []
    pattern = r"!\[[^\]]*\]\(\s*(?:<([^>]+)>|([^\s)]+))(?:\s+[^)]*)?\)|<img\b[^>]*>"
    for match in re.finditer(pattern, body or "", re.IGNORECASE):
        if match[1] or match[2]:
            urls.append(unescape(match[1] or match[2]))
        else:
            parser = _ImageParser()
            parser.feed(match[0])
            urls.extend(parser.urls)
    return list(dict.fromkeys(urls))


def allowed_image_url(value: str, *, redirect: bool = False) -> bool:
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
                r"github-production-user-asset-[0-9a-f]+\.s3(?:[.-][a-z0-9-]+)?\.amazonaws\.com",
                url.hostname or "",
            )
        )
    return False


def image_mime(data: bytes | bytearray) -> str:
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


def download_image(session: requests.Session, url: str) -> dict[str, Any]:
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


def collect_images(*bodies: str) -> tuple[list[dict[str, Any]], list[str]]:
    images: list[dict[str, Any]] = []
    warnings: list[str] = []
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


def fetch_issue_snapshot(issue: Issue) -> IssueSnapshot:
    data = issue.raw_data
    body = data.get("body") or ""
    comments = [
        {"author": comment.user.login, "body": comment.body}
        for comment in issue.get_comments()
        if comment.user and comment.user.type == "User" and (comment.body or "").strip()
    ]
    images, warnings = collect_images(body, *(comment["body"] for comment in comments))
    log_progress(f"已读取 {len(comments)} 条评论和 {len(images)} 张截图")
    return IssueSnapshot(
        number=data["number"],
        title=data["title"],
        body=body,
        state=data["state"],
        state_reason=data.get("state_reason"),
        labels=label_names(data),
        comments=comments,
        images=images,
        warnings=warnings,
    )


def ensure_label(repository: Repository, subject: SubjectKind) -> None:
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


def _has_human_rename(issue: Issue) -> bool:
    return any(event.event == "renamed" and not is_bot_actor(event.actor) for event in issue.get_events())


class GitHubGateway:
    """统一管理主 Token 与可选的 oierdb-bot App Token 会话。"""

    def __init__(
        self,
        repository_name: str,
        token: str,
        *,
        bot_token: str = "",
        bot_slug: str = "",
    ) -> None:
        self.repository_name = validate_repository(repository_name)
        self._token = token
        self._bot_token = bot_token
        self._bot_slug = bot_slug
        self._stack = ExitStack()
        self.client: Github | None = None
        self.repository: Repository | None = None
        self._bot_repository: Repository | None = None

    def __enter__(self) -> "GitHubGateway":
        self.client = self._stack.enter_context(github_client(self._token))
        self.repository = self.client.get_repo(self.repository_name)
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._stack.close()

    def get_issue(self, number: int) -> Issue:
        assert self.repository is not None
        return self.repository.get_issue(number)

    def iter_issues(self) -> Iterator[dict[str, Any]]:
        assert self.repository is not None
        url: str | None = f"{self.repository.url}/issues"
        parameters: dict[str, str | int] | None = {"state": "all", "per_page": 100}
        while url:
            headers, issues = self.repository.requester.requestJsonAndCheck("GET", url, parameters=parameters)
            yield from issues
            links = parse_header_links(headers.get("link", ""))
            url = next((link["url"] for link in links if link.get("rel") == "next"), None)
            parameters = None

    def apply_classification(
        self,
        issue: Issue,
        *,
        subjects: list[SubjectKind],
        proposed_title: str | None,
    ) -> dict[str, Any]:
        assert self.repository is not None
        issue.update()
        data = issue.raw_data
        old_title = data["title"]
        old_labels = label_names(data)
        labels = sorted({
            *(label for label in old_labels if label.casefold() not in MANAGED_LABELS),
            *(SUBJECT_LABELS[subject] for subject in subjects),
        })

        changes: dict[str, Any] = {}
        if labels != old_labels:
            for subject in subjects:
                ensure_label(self.repository, subject)
            changes["labels"] = labels

        title = proposed_title or old_title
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

    def sync_comment(
        self,
        issue: Issue,
        body: str | None,
        marker: str,
        *,
        require_bot: bool = False,
    ) -> dict[str, Any]:
        if require_bot or self._bot_token:
            if not self._bot_token or not self._bot_slug:
                raise IssueBotError("需要 OIERDB_BOT_TOKEN 和 OIERDB_BOT_SLUG")
            if self._bot_repository is None:
                bot_client = self._stack.enter_context(github_client(self._bot_token))
                self._bot_repository = bot_client.get_repo(self.repository_name)
            bot_issue = self._bot_repository.get_issue(issue.number)
            return upsert_comment(bot_issue, body, f"{self._bot_slug}[bot]", marker)

        assert self.client is not None
        author = "github-actions[bot]" if os.environ.get("GITHUB_ACTIONS") == "true" else self.client.get_user().login
        return upsert_comment(issue, body, author, marker)


def error_summary(error: Exception) -> str:
    if isinstance(error, IssueBotError):
        return str(error)
    if isinstance(error, GithubException):
        return f"GitHub HTTP {error.status}"
    return type(error).__name__
