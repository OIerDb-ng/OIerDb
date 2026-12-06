"""通过临时 Git 索引直接基于主分支构造单提交并同步到机器人分支，不污染工作区。"""

import base64
from dataclasses import dataclass
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from typing import Literal

from issue_bot.models import IssueBotError, MaterializedPatch


def issue_branch_name(issue_number: int) -> str:
    return f"bot/issue-{issue_number}"


@dataclass(frozen=True)
class GitAuthor:
    name: str
    email: str


@dataclass(frozen=True)
class BranchState:
    base_branch: str
    base_sha: str
    pr_branch: str
    remote_head_sha: str | None
    has_human_commits: bool


@dataclass(frozen=True)
class PushResult:
    status: Literal["created", "updated", "unchanged"]
    branch: str
    commit_sha: str
    base_sha: str


def _git(
    repo_dir: Path,
    args: list[str],
    *,
    token: str = "",
    env: dict[str, str] | None = None,
    input_bytes: bytes | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    auth: list[str] = []
    if token:
        encoded = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
        auth = ["-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {encoded}"]
    run_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})}
    proc = subprocess.run(["git", *auth, *args], cwd=repo_dir, env=run_env, input=input_bytes, capture_output=True)
    if check and proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()
        if token:
            stderr = stderr.replace(token, "***")
        detail = stderr.splitlines()[-1] if stderr else f"exit {proc.returncode}"
        raise IssueBotError(f"Git 操作失败（git {' '.join(args[:2])}）：{detail}")
    return proc


def _has_human_commits(repo_dir: Path, base_sha: str, head_sha: str, bot_names: set[str]) -> bool:
    lowered = {n.casefold() for n in bot_names if n}
    out = _git(repo_dir, ["log", "--format=%an%x00%ae%x00%cn%x00%ce", f"{base_sha}..{head_sha}"]).stdout.decode(
        "utf-8", errors="replace"
    ).strip()
    if not out or not lowered:
        return False

    def is_bot(name: str, email: str) -> bool:
        e = email.casefold()
        return name.casefold() in lowered or any(
            e.endswith(f"+{b}@users.noreply.github.com") or e == f"{b}@users.noreply.github.com"
            for b in lowered
        )

    for line in out.splitlines():
        parts = line.split("\x00")
        if len(parts) != 4 or not (is_bot(parts[0], parts[1]) and is_bot(parts[2], parts[3])):
            return True
    return False


def fetch_branch_state(
    repo_dir: Path,
    base_branch: str,
    pr_branch: str,
    *,
    bot_names: set[str],
    token: str = "",
) -> BranchState:
    _git(repo_dir, ["fetch", "--no-tags", "origin", f"refs/heads/{base_branch}:refs/remotes/origin/{base_branch}"], token=token)
    base_sha = _git(repo_dir, ["rev-parse", f"refs/remotes/origin/{base_branch}"]).stdout.decode().strip()

    remote_head_sha: str | None = None
    has_human = False
    if _git(repo_dir, ["ls-remote", "--heads", "origin", f"refs/heads/{pr_branch}"], token=token).stdout.strip():
        _git(repo_dir, ["fetch", "--no-tags", "origin", f"refs/heads/{pr_branch}:refs/remotes/origin/{pr_branch}"], token=token)
        remote_head_sha = _git(repo_dir, ["rev-parse", f"refs/remotes/origin/{pr_branch}"]).stdout.decode().strip()
        has_human = _has_human_commits(repo_dir, base_sha, remote_head_sha, bot_names)

    return BranchState(base_branch, base_sha, pr_branch, remote_head_sha, has_human)


def read_branch_patch(repo_dir: Path, base_sha: str, head_sha: str, *, max_chars: int = 8000) -> str:
    text = _git(
        repo_dir,
        ["diff", "--unified=1", f"{base_sha}...{head_sha}", "--", "data/raw.txt", "data/school.txt"],
    ).stdout.decode("utf-8", errors="replace").strip()
    return text[:max_chars] + "\n[PR 差异已截断]" if len(text) > max_chars else text


def _build_tree(repo_dir: Path, base_sha: str, changed_files: dict[str, bytes]) -> str:
    with TemporaryDirectory() as temp:
        env = {"GIT_INDEX_FILE": str(Path(temp) / "index")}
        _git(repo_dir, ["read-tree", base_sha], env=env)
        for rel_path, content in sorted(changed_files.items()):
            blob = _git(repo_dir, ["hash-object", "-w", "--stdin"], input_bytes=content).stdout.decode().strip()
            _git(repo_dir, ["update-index", "--cacheinfo", f"100644,{blob},{rel_path}"], env=env)
        return _git(repo_dir, ["write-tree"], env=env).stdout.decode().strip()


def _same_patch(
    repo_dir: Path, base_sha: str, remote_head_sha: str, new_tree_sha: str, *, pr_mergeable: bool | None
) -> bool:
    if _git(repo_dir, ["rev-parse", f"{remote_head_sha}^{{tree}}"]).stdout.decode().strip() == new_tree_sha:
        return True
    if pr_mergeable is False:
        return False
    mb = _git(repo_dir, ["merge-base", base_sha, remote_head_sha], check=False)
    if mb.returncode != 0:
        return False

    def lines(left: str, right: str) -> list[str]:
        diff = _git(
            repo_dir, ["diff", "--unified=0", left, right, "--", "data/raw.txt", "data/school.txt"]
        ).stdout.decode("utf-8", errors="replace")
        return [l for l in diff.splitlines() if l.startswith(("diff --git ", "--- ", "+++ ", "+", "-"))]

    return lines(mb.stdout.decode().strip(), remote_head_sha) == lines(base_sha, new_tree_sha)


def sync_patch_branch(
    repo_dir: Path,
    state: BranchState,
    patch: MaterializedPatch,
    author: GitAuthor,
    *,
    pr_mergeable: bool | None = None,
    token: str = "",
) -> PushResult:
    if state.has_human_commits:
        raise IssueBotError("分支包含人工提交，禁止自动覆盖")

    new_tree = _build_tree(repo_dir, state.base_sha, patch.changed_files)
    if state.remote_head_sha and _same_patch(
        repo_dir, state.base_sha, state.remote_head_sha, new_tree, pr_mergeable=pr_mergeable
    ):
        return PushResult("unchanged", state.pr_branch, state.remote_head_sha, state.base_sha)

    commit_env = {
        "GIT_AUTHOR_NAME": author.name,
        "GIT_AUTHOR_EMAIL": author.email,
        "GIT_COMMITTER_NAME": author.name,
        "GIT_COMMITTER_EMAIL": author.email,
    }
    commit_sha = _git(
        repo_dir,
        ["-c", "commit.gpgsign=false", "commit-tree", new_tree, "-p", state.base_sha],
        env=commit_env,
        input_bytes=f"{patch.commit_title}\n\n{patch.commit_body}\n".encode("utf-8"),
    ).stdout.decode().strip()

    lease = f"--force-with-lease=refs/heads/{state.pr_branch}:{state.remote_head_sha or ''}"
    _git(repo_dir, ["push", lease, "origin", f"{commit_sha}:refs/heads/{state.pr_branch}"], token=token)
    return PushResult("updated" if state.remote_head_sha else "created", state.pr_branch, commit_sha, state.base_sha)


def delete_remote_branch(repo_dir: Path, pr_branch: str, expected_sha: str, *, token: str = "") -> None:
    _git(
        repo_dir,
        ["push", f"--force-with-lease=refs/heads/{pr_branch}:{expected_sha}", "origin", f":refs/heads/{pr_branch}"],
        token=token,
    )
