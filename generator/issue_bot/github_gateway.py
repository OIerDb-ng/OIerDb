import base64
import os
import re
from collections.abc import Iterator
from contextlib import ExitStack
from html import unescape
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlparse

import requests
from github import Github, GithubException
from github.Issue import Issue
from github.PullRequest import PullRequest
from github.Repository import Repository
from requests.utils import parse_header_links

from issue_bot.events import Trigger, digest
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
    OSError,
    ValueError,
)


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


class _ImageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.urls: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "img" and (source := dict(attrs).get("src")):
            self.urls.append(source)


IMAGE_PATTERN = r"!\[[^\]]*\]\(\s*(?:<([^>]+)>|([^\s)]+))(?:\s+[^)]*)?\)|<img\b[^>]*>"


def image_urls(body: str | None) -> list[str]:
    urls: list[str] = []
    for match in re.finditer(IMAGE_PATTERN, body or "", re.IGNORECASE):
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
                content_length = (
                    int(response.headers["Content-Length"]) if "Content-Length" in response.headers else None
                )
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


def collect_images(snapshot: IssueSnapshot) -> None:
    bodies = [*(c["body"] for c in snapshot.feedback), snapshot.body, *(c["body"] for c in snapshot.timeline)]
    urls = list(dict.fromkeys(url for body in bodies for url in image_urls(body)))
    with requests.Session() as session:
        session.trust_env = False
        for index, url in enumerate(urls[:MAX_IMAGES], 1):
            try:
                snapshot.images.append(download_image(session, url))
                snapshot.image_numbers[url] = len(snapshot.images)
            except ValueError as error:
                snapshot.warnings.append(f"第 {index} 张截图不可用（{error}）。")
            except requests.RequestException as error:
                snapshot.warnings.append(f"第 {index} 张截图不可用（{type(error).__name__}）。")
    if len(urls) > MAX_IMAGES:
        snapshot.warnings.append(f"截图共 {len(urls)} 张，仅读取前 {MAX_IMAGES} 张。")


def _comment_entry(item: Any, issue_author: str, kind: str) -> dict[str, Any]:
    data = item.raw_data
    created = data.get("submitted_at") or data.get("created_at") or ""
    role = "issue_author" if item.user.login == issue_author else "commenter"
    if data.get("author_association") in MAINTAINER_ASSOCIATIONS:
        role = "maintainer"
    return {
        "id": item.id,
        "kind": kind,
        "author": item.user.login,
        "author_role": role,
        "body": item.body or "",
        "created": created,
        "updated": data.get("updated_at") or created,
    }


_THREAD_QUERY = """
query($id: ID!, $after: String) {
  node(id: $id) {
    ... on PullRequest {
      reviewThreads(first: 100, after: $after) {
        nodes { isResolved isOutdated comments(first: 1) { nodes { id } } }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
"""


def _thread_states(pr: PullRequest) -> dict[str, dict]:
    states = {}
    cursor = None
    while True:
        _, response = pr.requester.graphql_query(_THREAD_QUERY, {"id": pr.node_id, "after": cursor})
        page = response["data"]["node"]["reviewThreads"]
        for thread in page["nodes"]:
            for root in thread["comments"]["nodes"]:
                states[root["id"]] = thread
        if not page["pageInfo"]["hasNextPage"]:
            return states
        cursor = page["pageInfo"]["endCursor"]


def _review_comments(pr: PullRequest, author: str, warnings: list[str]) -> list[dict]:
    comments = list(pr.get_review_comments())
    if not comments:
        return []
    try:
        threads = _thread_states(pr)
    except (GithubException, requests.RequestException, KeyError, TypeError):
        threads = {}
        warnings.append("无法取得批注线程状态，已保留全部批注。")
    roots = {c.id: c.raw_data.get("node_id") for c in comments}
    entries = []
    for c in comments:
        if not c.user or is_bot_actor(c.user) or not (c.body or "").strip():
            continue
        data = c.raw_data
        status = threads.get(roots.get(data.get("in_reply_to_id") or c.id), {})
        if status.get("isResolved"):
            continue
        outdated = status.get("isOutdated", False) or data.get("line") is None
        entries.append(
            {
                **_comment_entry(c, author, "行级批注"),
                "review_id": data.get("pull_request_review_id"),
                "path": data.get("path", ""),
                "line": data.get("original_line") if outdated else data.get("line"),
                "side": data.get("side", "RIGHT"),
                "commit": data.get("original_commit_id") if outdated else data.get("commit_id"),
                "diff_hunk": (data.get("diff_hunk") or "")[-1200:],
                "outdated": outdated,
            }
        )
    return entries


def fetch_issue_snapshot(
    issue: Issue,
    linked_pr: PullRequest | None,
    trigger: Trigger | None = None,
) -> IssueSnapshot:
    data = issue.raw_data
    author = (data.get("user") or {}).get("login") or ""
    snapshot = IssueSnapshot(
        number=data["number"],
        title=data["title"],
        body=data.get("body") or "",
        author=author,
        created=data["created_at"],
        trigger=trigger,
    )
    entries = [
        _comment_entry(c, author, "Issue")
        for c in issue.get_comments()
        if c.user and not is_bot_actor(c.user) and (c.body or "").strip()
    ]
    if linked_pr is not None:
        snapshot.linked_pr = LinkedPullRequestSnapshot(
            number=linked_pr.number,
            title=linked_pr.title,
        )
        entries.extend(
            _comment_entry(c, author, "PR")
            for c in linked_pr.get_issue_comments()
            if c.user and not is_bot_actor(c.user) and (c.body or "").strip()
        )
        entries.extend(
            dict(_comment_entry(r, author, "Review"), state=(r.state or "").lower())
            for r in linked_pr.get_reviews()
            if r.user
            and not is_bot_actor(r.user)
            and ((r.body or "").strip() or (r.state or "").upper() == "CHANGES_REQUESTED")
        )
        entries.extend(_review_comments(linked_pr, author, snapshot.warnings))

    entries.sort(key=lambda c: (c["updated"], c["created"], c["id"]))
    snapshot.revision = digest(
        [data["state"], snapshot.title, snapshot.body, entries, linked_pr.number if linked_pr else None]
    )
    for entry in entries:
        (snapshot.feedback if trigger and trigger.matches(entry) else snapshot.timeline).append(entry)
    if trigger:
        if trigger.kind == "issues":
            snapshot.stale = (trigger.item.get("body") or "") != snapshot.body
            if trigger.action == "edited" and "title" in trigger.previous:
                snapshot.stale |= trigger.item["title"] != snapshot.title
        else:
            snapshot.stale = not snapshot.feedback or any(
                c["kind"] != "行级批注" and c["body"] != (trigger.item.get("body") or "")
                for c in snapshot.feedback
            )
    return snapshot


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


class GitHubGateway:
    """统一管理主 Token 与可选的 oierdb-bot App Token 会话。"""

    def __init__(self, repository_name: str) -> None:
        token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository_name):
            raise IssueBotError("请通过 --repo 或 GITHUB_REPOSITORY 指定 owner/repo")
        if not token:
            raise IssueBotError("缺少 GITHUB_TOKEN 或 GH_TOKEN")
        self.repository_name = repository_name
        self._token = token
        self._bot_token = os.environ.get("OIERDB_BOT_TOKEN", "")
        self._bot_slug = os.environ.get("OIERDB_BOT_SLUG", "")
        self._stack = ExitStack()
        self._bot_repository: Repository | None = None

    def __enter__(self) -> "GitHubGateway":
        self.client: Github = self._stack.enter_context(github_client(self._token))
        self.repository = self.client.get_repo(self.repository_name)
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._stack.close()

    @property
    def git_token(self) -> str:
        return self._bot_token or self._token

    def bot_author_names(self) -> set[str]:
        return {f"{self._bot_slug}[bot]", self._bot_slug} if self._bot_slug else {"github-actions[bot]"}

    def bot_git_author(self) -> GitAuthor:
        if not self._bot_slug:
            return GitAuthor("github-actions[bot]", "41898282+github-actions[bot]@users.noreply.github.com")
        login = f"{self._bot_slug}[bot]"
        email = f"{login}@users.noreply.github.com"
        try:
            email = f"{self.client.get_user(login).id}+{email}"
        except GithubException:
            pass
        return GitAuthor(login, email)

    def _bot_repo(self) -> Repository:
        if not self._bot_token or not self._bot_slug:
            raise IssueBotError("需要 OIERDB_BOT_TOKEN 和 OIERDB_BOT_SLUG")
        if self._bot_repository is None:
            bot_client = self._stack.enter_context(github_client(self._bot_token))
            self._bot_repository = bot_client.get_repo(self.repository_name)
        return self._bot_repository

    def _write_repo(self) -> Repository:
        return self._bot_repo() if self._bot_token else self.repository

    def find_open_issue_pr(self, issue_number: int) -> PullRequest | None:
        owner = self.repository_name.split("/", 1)[0]
        branch = issue_branch_name(issue_number)
        for pr in self.repository.get_pulls(state="open", head=f"{owner}:{branch}"):
            if extract_linked_issue_number(pr.body) == issue_number or (
                is_bot_actor(pr.user) and pr.head.ref == branch
            ):
                return pr
        return None

    def iter_issues(self) -> Iterator[dict[str, Any]]:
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
        old_title = data["title"]
        old_labels = sorted(label["name"] for label in data["labels"])
        labels = sorted(
            {
                *(label for label in old_labels if label.casefold() not in MANAGED_LABELS),
                *(SUBJECT_LABELS[subject] for subject in subjects),
            }
        )

        changes: dict[str, Any] = {}
        if labels != old_labels:
            for subject in subjects:
                ensure_label(repo, subject)
            changes["labels"] = labels

        title = proposed_title or old_title
        if title != old_title:
            if any(e.event == "renamed" and not is_bot_actor(e.actor) for e in target.get_events()):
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
        target = self.repository.get_issue(number) if isinstance(issue_or_number, int) else issue_or_number
        author = (
            "github-actions[bot]"
            if os.environ.get("GITHUB_ACTIONS") == "true"
            else self.client.get_user().login
        )
        return upsert_comment(target, body, author, marker)

    def upsert_pull_request(
        self,
        *,
        branch: str,
        base_branch: str,
        title: str,
        body: str,
        existing_pr: PullRequest | None,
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
    if isinstance(error, (IssueBotError, ValueError)):
        return str(error)
    if isinstance(error, GithubException):
        return f"GitHub HTTP {error.status}"
    return type(error).__name__
