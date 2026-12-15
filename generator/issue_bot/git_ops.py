"""通过临时 Git 索引直接基于主分支构造单提交并同步到机器人分支，不污染工作区。"""

import base64
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from issue_bot.models import IssueBotError, MaterializedPatch
from issue_bot.patcher import AUX_DATA_FILES
from issue_bot.snapshots import Snapshots

REPO_ROOT = Path(__file__).resolve().parents[2]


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
    merged_tree: str | None


@dataclass(frozen=True)
class PushResult:
    status: Literal["created", "updated", "unchanged"]
    branch: str
    commit_sha: str
    base_sha: str


def _git(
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
    proc = subprocess.run(
        ["git", *auth, *args], cwd=REPO_ROOT, env=run_env, input=input_bytes, capture_output=True
    )
    if check and proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()
        if token:
            stderr = stderr.replace(token, "***")
        detail = stderr.splitlines()[-1] if stderr else f"exit {proc.returncode}"
        raise IssueBotError(f"Git 操作失败（git {' '.join(args[:2])}）：{detail}")
    return proc


def _has_human_commits(base_sha: str, head_sha: str, bot_names: set[str]) -> bool:
    lowered = {n.casefold() for n in bot_names if n}
    out = (
        _git(["log", "--format=%an%x00%ae%x00%cn%x00%ce", f"{base_sha}..{head_sha}"])
        .stdout.decode("utf-8", errors="replace")
        .strip()
    )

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
    base_branch: str,
    pr_branch: str,
    *,
    bot_names: set[str],
    token: str,
) -> BranchState:
    _git(
        ["fetch", "--no-tags", "origin", f"refs/heads/{base_branch}:refs/remotes/origin/{base_branch}"],
        token=token,
    )
    base_sha = _git(["rev-parse", f"refs/remotes/origin/{base_branch}"]).stdout.decode().strip()

    remote_head_sha: str | None = None
    merged_tree = None
    has_human = False
    if _git(["ls-remote", "--heads", "origin", f"refs/heads/{pr_branch}"], token=token).stdout.strip():
        _git(
            ["fetch", "--no-tags", "origin", f"refs/heads/{pr_branch}:refs/remotes/origin/{pr_branch}"],
            token=token,
        )
        remote_head_sha = _git(["rev-parse", f"refs/remotes/origin/{pr_branch}"]).stdout.decode().strip()
        has_human = _has_human_commits(base_sha, remote_head_sha, bot_names)

        if not has_human:
            merged = _git(["merge-tree", "--write-tree", base_sha, remote_head_sha], check=False)
            if merged.returncode:
                raise IssueBotError("修复分支无法干净地应用到主分支，已保留原方案")
            merged_tree = merged.stdout.decode().splitlines()[0]

    return BranchState(base_branch, base_sha, pr_branch, remote_head_sha, has_human, merged_tree)


def check_remote_heads(state: BranchState, token: str) -> None:
    base = f"refs/heads/{state.base_branch}"
    branch = f"refs/heads/{state.pr_branch}"
    output = _git(["ls-remote", "--heads", "origin", base, branch], token=token).stdout
    heads = {ref: sha for sha, ref in (line.split() for line in output.decode().splitlines())}
    if heads.get(base) != state.base_sha or heads.get(branch) != state.remote_head_sha:
        raise IssueBotError("主分支或修复分支已变化，跳过本次更新")


def prepare_snapshots(state: BranchState, directory: Path, *, linked: bool) -> tuple[Snapshots, str]:
    base = state.base_sha
    for name in ("raw.txt", "school.txt", *AUX_DATA_FILES):
        (directory / name).write_bytes(_git(["show", f"{base}:data/{name}"]).stdout)
    snapshots = Snapshots(directory)
    tree = state.merged_tree
    if not linked or not tree:
        return snapshots, ""
    paths = _git(["diff", "--name-only", base, tree]).stdout.decode().splitlines()
    if set(paths) - {"data/raw.txt", "data/school.txt"}:
        raise IssueBotError("现有 PR 涉及修复范围之外的文件，已保留原方案")
    changes = {path: _git(["show", f"{tree}:{path}"]).stdout for path in paths}
    snapshots.versions["pr"] = snapshots.files("base").overlay(directory / "pr", changes)
    diff = _git(["diff", "--unified=1", base, tree]).stdout.decode().strip()
    return snapshots, diff[:8000] + ("\n[PR 差异已截断]" if len(diff) > 8000 else "")


def locate_review_line(state: BranchState, snapshots: Snapshots, comment: dict) -> str:
    """批注可能在旧提交或 diff 左侧。只映射已核实的原文，不把旧行号直接套到新版本。"""
    path, line = comment["path"], comment["line"]
    sha = comment.get("commit") or ""
    if (
        path not in ("data/raw.txt", "data/school.txt")
        or not line
        or not re.fullmatch("[0-9a-f]{40,64}", sha)
    ):
        return "无法定位原文"
    left = comment.get("side") == "LEFT"
    if left:
        sha = _git(["merge-base", state.base_sha, sha], check=False).stdout.decode().strip()
        if not sha:
            return "无法定位原提交"
    blob = _git(["show", f"{sha}:{path}"], check=False)
    lines = blob.stdout.decode().splitlines()
    if blob.returncode or not 1 <= line <= len(lines):
        return "无法定位原提交"
    source = lines[line - 1]
    files = snapshots.files("base" if left else "pr")
    current = files.raw if path == "data/raw.txt" else files.school
    with current.open(encoding="utf-8") as stream:
        matches = [n for n, text in enumerate(stream, 1) if text.rstrip("\r\n") == source]
    if len(matches) != 1 or source.strip() in ("", ",,"):
        return "原文无法唯一映射，须重新核实"
    return f"{'主分支' if left else '当前 PR'} 第 {matches[0]} 行"


def sync_patch_branch(
    state: BranchState,
    patch: MaterializedPatch,
    author: GitAuthor,
    *,
    token: str,
) -> PushResult:
    with TemporaryDirectory() as temp:
        env = {"GIT_INDEX_FILE": str(Path(temp) / "index")}
        _git(["read-tree", state.base_sha], env=env)
        for path, content in patch.changed_files.items():
            blob = _git(["hash-object", "-w", "--stdin"], input_bytes=content).stdout.decode().strip()
            _git(["update-index", "--cacheinfo", f"100644,{blob},{path}"], env=env)
        new_tree = _git(["write-tree"], env=env).stdout.decode().strip()
    if state.remote_head_sha and new_tree == state.merged_tree:
        return PushResult("unchanged", state.pr_branch, state.remote_head_sha, state.base_sha)

    check_remote_heads(state, token)
    commit_env = {
        "GIT_AUTHOR_NAME": author.name,
        "GIT_AUTHOR_EMAIL": author.email,
        "GIT_COMMITTER_NAME": author.name,
        "GIT_COMMITTER_EMAIL": author.email,
    }
    commit_sha = (
        _git(
            ["-c", "commit.gpgsign=false", "commit-tree", new_tree, "-p", state.base_sha],
            env=commit_env,
            input_bytes=f"{patch.commit_title}\n\n{patch.commit_body}\n".encode("utf-8"),
        )
        .stdout.decode()
        .strip()
    )

    lease = f"--force-with-lease=refs/heads/{state.pr_branch}:{state.remote_head_sha or ''}"
    _git(["push", lease, "origin", f"{commit_sha}:refs/heads/{state.pr_branch}"], token=token)
    return PushResult(
        "updated" if state.remote_head_sha else "created", state.pr_branch, commit_sha, state.base_sha
    )


def delete_remote_branch(pr_branch: str, expected_sha: str, *, token: str) -> None:
    _git(
        [
            "push",
            f"--force-with-lease=refs/heads/{pr_branch}:{expected_sha}",
            "origin",
            f":refs/heads/{pr_branch}",
        ],
        token=token,
    )
