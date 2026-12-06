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
from github.PullRequest import PullRequest
from github.Repository import Repository
import requests
from requests.utils import parse_header_links

from issue_bot.git_ops import GitAuthor, issue_branch_name
from issue_bot.models import IssueBotError, IssueSnapshot, LinkedPullRequestSnapshot, SubjectKind
from issue_bot.runtime import log_progress
from tools.comment import github_client, upsert_comment

SUBJECT_LABELS: dict[SubjectKind, str] = {"oier": "选手信息错误", "school": "学校信息错误"}
LABEL_COLORS: dict[SubjectKind, str] = {"oier": "1d76db", "school": "0e8a16"}
MANAGED_LABELS = {label.casefold() for label in (*SUBJECT_LABELS.values(), "bug", "enhancement")}
MAINTAINER_ASSOCIATIONS = {"OWNER", "MEMBER", "COLLABORATOR"}
ISSUE_PR_MARKER_RE = re.compile(r"<!--\s*oierdb-issue-pr:\s*#(\d+)\s*-->")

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
        actor_type, login = actor.get("type"), actor.get("login") or ""
    else:
        actor_type, login = getattr(actor, "type", None), getattr(actor, "login", "") or ""
    return actor_type == "Bot" or login.endswith("[bot]")


def extract_linked_issue_number(body: str | None) -> int | None:
    match = ISSUE_PR_MARKER_RE.search(body or "")
    number = int(match.group(1)) if match else 0
    return number if number > 0 else None


def skip_issue_reason(data: dict[str, Any]) -> str | None:
    if data.get("state") != "open" or "pull_request" in data or is_bot_actor(data.get("user")):
        return "跳过已关闭的 issue、Pull Request 或机器人提交。"
    return None


def label_names(issue: dict[str, Any]) -> list[str]:
    return sorted(label["name"] if isinstance(label, dict) else label for label in issue.get("labels", []))


class _ImageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.urls: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "img" and (source := dict(attrs).get("src")):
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
            try:
                content_length = int(response.headers["Content-Length"]) if "Content-Length" in response.headers else None
            except ValueError:
                content_length = None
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


def _author_role(login: str, association: str | None, issue_author: str) -> str:
    if (association or "").upper() in MAINTAINER_ASSOCIATIONS:
        return "maintainer"
    return "issue_author" if login and login == issue_author else "commenter"


def _comment_entry(item: Any, issue_author: str, **extra: Any) -> dict[str, Any]:
    return {
        "author": item.user.login,
        "author_role": _author_role(item.user.login, getattr(item, "author_association", None), issue_author),
        "body": item.body or "",
        **extra,
    }


def fetch_issue_snapshot(
    issue: Issue,
    *,
    linked_pr: PullRequest | None = None,
    current_patch: str = "",
) -> IssueSnapshot:
    data = issue.raw_data
    body = data.get("body") or ""
    issue_author = (data.get("user") or {}).get("login") or ""
    comments = [
        _comment_entry(c, issue_author)
        for c in issue.get_comments()
        if c.user and not is_bot_actor(c.user) and (c.body or "").strip()
    ]

    pr_snapshot: LinkedPullRequestSnapshot | None = None
    image_sources = [body, *(c["body"] for c in comments)]
    if linked_pr is not None:
        pr_comments = [
            _comment_entry(c, issue_author)
            for c in linked_pr.get_issue_comments()
            if c.user and not is_bot_actor(c.user) and (c.body or "").strip()
        ]
        reviews = [
            _comment_entry(r, issue_author, state=(r.state or "").lower())
            for r in linked_pr.get_reviews()
            if r.user and not is_bot_actor(r.user)
            and ((r.body or "").strip() or (r.state or "").upper() == "CHANGES_REQUESTED")
        ]
        review_comments = [
            _comment_entry(
                c,
                issue_author,
                path=getattr(c, "path", "") or "",
                line=getattr(c, "line", None) or getattr(c, "original_line", None),
                diff_hunk=(getattr(c, "diff_hunk", None) or "")[:1200],
            )
            for c in linked_pr.get_review_comments()
            if c.user and not is_bot_actor(c.user) and (c.body or "").strip()
        ]
        pr_snapshot = LinkedPullRequestSnapshot(
            number=linked_pr.number,
            html_url=linked_pr.html_url,
            title=linked_pr.title,
            head_ref=linked_pr.head.ref,
            mergeable=linked_pr.mergeable,
            current_patch=current_patch,
            comments=pr_comments,
            reviews=reviews,
            review_comments=review_comments,
        )
        image_sources.extend(
            item["body"] for group in (pr_comments, reviews, review_comments) for item in group if item["body"]
        )

    images, warnings = collect_images(*image_sources)
    log_progress(f"已读取 {len(comments)} 条 issue 评论和 {len(images)} 张截图")
    return IssueSnapshot(
        number=data["number"],
        title=data["title"],
        body=body,
        state=data["state"],
        state_reason=data.get("state_reason"),
        labels=label_names(data),
        author=issue_author,
        comments=comments,
        linked_pr=pr_snapshot,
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
        self._bot_author: GitAuthor | None = None

    def __enter__(self) -> "GitHubGateway":
        self.client = self._stack.enter_context(github_client(self._token))
        self.repository = self.client.get_repo(self.repository_name)
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._stack.close()

    @property
    def default_branch(self) -> str:
        assert self.repository is not None
        return self.repository.default_branch

    @property
    def git_token(self) -> str:
        return self._bot_token or self._token

    def bot_author_names(self) -> set[str]:
        return {f"{self._bot_slug}[bot]", self._bot_slug} if self._bot_slug else {"github-actions[bot]"}

    def bot_git_author(self) -> GitAuthor:
        if self._bot_author is not None:
            return self._bot_author
        if self._bot_slug:
            login = f"{self._bot_slug}[bot]"
            email = f"{login}@users.noreply.github.com"
            if self.client is not None:
                try:
                    email = f"{self.client.get_user(login).id}+{login}@users.noreply.github.com"
                except GithubException:
                    pass
            self._bot_author = GitAuthor(login, email)
        else:
            self._bot_author = GitAuthor(
                "github-actions[bot]", "41898282+github-actions[bot]@users.noreply.github.com"
            )
        return self._bot_author

    def _bot_repo(self) -> Repository:
        if not self._bot_token or not self._bot_slug:
            raise IssueBotError("需要 OIERDB_BOT_TOKEN 和 OIERDB_BOT_SLUG")
        if self._bot_repository is None:
            bot_client = self._stack.enter_context(github_client(self._bot_token))
            self._bot_repository = bot_client.get_repo(self.repository_name)
        return self._bot_repository

    def _write_repo(self, *, require_bot: bool = False) -> Repository:
        if require_bot or self._bot_token:
            return self._bot_repo()
        assert self.repository is not None
        return self.repository

    def get_issue(self, number: int) -> Issue:
        assert self.repository is not None
        return self.repository.get_issue(number)

    def find_open_issue_pr(self, issue_number: int) -> PullRequest | None:
        assert self.repository is not None
        owner = self.repository_name.split("/", 1)[0]
        branch = issue_branch_name(issue_number)
        for pr in self.repository.get_pulls(state="open", head=f"{owner}:{branch}"):
            if extract_linked_issue_number(pr.body) == issue_number or (is_bot_actor(pr.user) and pr.head.ref == branch):
                return pr
        return None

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
        repo = self._write_repo()
        target = repo.get_issue(issue.number) if repo is not self.repository else issue
        target.update()
        data = target.raw_data
        old_title, old_labels = data["title"], label_names(data)
        labels = sorted({
            *(label for label in old_labels if label.casefold() not in MANAGED_LABELS),
            *(SUBJECT_LABELS[subject] for subject in subjects),
        })

        changes: dict[str, Any] = {}
        if labels != old_labels:
            for subject in subjects:
                ensure_label(repo, subject)
            changes["labels"] = labels

        title = proposed_title or old_title
        if title != old_title:
            if _has_human_rename(target):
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
        target.edit(**changes)
        return dict(report, status="updated")

    def sync_comment(
        self,
        issue_or_number: Issue | int,
        body: str | None,
        marker: str,
        *,
        require_bot: bool = False,
    ) -> dict[str, Any]:
        number = issue_or_number if isinstance(issue_or_number, int) else issue_or_number.number
        if require_bot or self._bot_token:
            return upsert_comment(self._bot_repo().get_issue(number), body, f"{self._bot_slug}[bot]", marker)
        assert self.client is not None and self.repository is not None
        target = self.repository.get_issue(number) if isinstance(issue_or_number, int) else issue_or_number
        author = "github-actions[bot]" if os.environ.get("GITHUB_ACTIONS") == "true" else self.client.get_user().login
        return upsert_comment(target, body, author, marker)

    def upsert_pull_request(
        self,
        *,
        branch: str,
        base_branch: str,
        title: str,
        body: str,
        existing_pr: PullRequest | None = None,
    ) -> dict[str, Any]:
        repo = self._write_repo()
        if existing_pr is None:
            log_progress(f"创建 PR（{branch} -> {base_branch}）")
            pr = repo.create_pull(title=title, body=body, head=branch, base=base_branch, draft=False)
            return {"status": "pr_created", "pr_number": pr.number, "pr_url": pr.html_url}

        pr = repo.get_pull(existing_pr.number)
        updates = {k: v for k, v in (("title", title), ("body", body)) if (getattr(pr, k) or "") != v}
        if not updates:
            return {"status": "unchanged", "pr_number": pr.number, "pr_url": pr.html_url}
        log_progress(f"更新 PR #{pr.number}")
        pr.edit(**updates)
        return {"status": "pr_updated", "pr_number": pr.number, "pr_url": pr.html_url}

    def close_pull_request(self, pr_number: int, comment_body: str) -> dict[str, Any]:
        pr = self._write_repo().get_pull(pr_number)
        pr.create_issue_comment(comment_body)
        pr.edit(state="closed")
        return {"status": "pr_closed", "pr_number": pr.number, "pr_url": pr.html_url}


def error_summary(error: Exception) -> str:
    if isinstance(error, IssueBotError):
        return str(error)
    if isinstance(error, GithubException):
        return f"GitHub HTTP {error.status}"
    return type(error).__name__
