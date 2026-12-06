from html import escape
import json
import os
import re

from github import Github, GithubException
from github.Issue import Issue
import requests

from generator.agents.issue_runner import IssueAgentError
from generator.tools.comment import upsert_bot_comment, upsert_comment


class IssueToolError(RuntimeError):
    pass


EXPECTED_WORKFLOW_ERRORS = (
    IssueToolError,
    IssueAgentError,
    GithubException,
    requests.RequestException,
)


def validate_repository(repository: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository or ""):
        raise IssueToolError("请通过 --repository 或 GITHUB_REPOSITORY 指定 owner/repo")
    return repository


def require_github_token() -> str:
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
    if not token:
        raise IssueToolError("缺少 GITHUB_TOKEN 或 GH_TOKEN")
    return token


def is_bot_actor(actor) -> bool:
    if not actor:
        return False
    if isinstance(actor, dict):
        actor_type = actor.get("type")
        login = actor.get("login") or ""
    else:
        actor_type = getattr(actor, "type", None)
        login = getattr(actor, "login", "") or ""
    return actor_type == "Bot" or login.endswith("[bot]")


def skip_issue_reason(data: dict) -> str | None:
    if (
        data.get("state") != "open"
        or "pull_request" in data
        or is_bot_actor(data.get("user"))
    ):
        return "跳过已关闭的 issue、Pull Request 或机器人提交。"
    return None


def sync_issue_comment(
    client: Github,
    repository_name: str,
    issue: Issue,
    body: str | None,
    marker: str,
    *,
    require_bot: bool = False,
) -> dict:
    if require_bot or os.environ.get("OIERDB_BOT_TOKEN"):
        try:
            return upsert_bot_comment(repository_name, issue.number, body, marker)
        except ValueError as error:
            raise IssueToolError(str(error)) from None
    if os.environ.get("GITHUB_ACTIONS") == "true":
        author = "github-actions[bot]"
    else:
        author = client.get_user().login
    return upsert_comment(issue, body, author, marker)


def emit_report(report: dict, *, heading: str) -> None:
    rendered = json.dumps(report, ensure_ascii=False, indent=2)
    print(rendered)
    if summary_path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary_path, "a", encoding="utf-8") as output:
            output.write(f"## {heading}\n\n<pre>{escape(rendered)}</pre>\n")


def error_summary(error: Exception) -> str:
    if isinstance(error, (IssueToolError, IssueAgentError)):
        return str(error)
    if isinstance(error, GithubException):
        return f"GitHub HTTP {error.status}"
    return type(error).__name__
