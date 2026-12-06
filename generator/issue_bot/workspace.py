from collections.abc import Callable
import copy
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import subprocess
import threading
from typing import Annotated, Any

from agents import RunContextWrapper, function_tool
from pydantic import Field

from query import lookup_oiers, lookup_schools, search_schools

REPO_ROOT = Path(__file__).resolve().parents[2]
_REPOSITORY_LOCK = threading.Lock()


def current_commit_sha() -> str:
    if env_sha := os.environ.get("GITHUB_SHA", "").strip():
        return env_sha
    try:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


class RepoQueryCache:
    """在单次工作流运行内共享的只读查询缓存，避免分类与修复阶段重复全表扫描。"""

    def __init__(self) -> None:
        self._entries: dict[tuple[str, str], dict[str, Any]] = {}

    def get_or_load(
        self, tool: str, arguments: dict[str, Any], loader: Callable[[], dict[str, Any]]
    ) -> dict[str, Any]:
        key = (tool, json.dumps(arguments, ensure_ascii=False, sort_keys=True))
        if key not in self._entries:
            self._entries[key] = loader()
        return copy.deepcopy(self._entries[key])


@dataclass
class QuerySession:
    warnings: list[str] = field(default_factory=list)
    cache: RepoQueryCache | None = field(default=None, repr=False)

    def run_tool(
        self,
        tool: str,
        callback: Callable[..., dict[str, Any]],
        *,
        cacheable: bool = False,
        **arguments: Any,
    ) -> dict[str, Any]:
        with _REPOSITORY_LOCK:
            try:
                if cacheable and self.cache is not None:
                    return self.cache.get_or_load(tool, arguments, lambda: callback(**arguments))
                return callback(**arguments)
            except (ValueError, OSError) as error:
                message = f"{tool} 查询失败：{error}"
                self.warnings.append(message)
                return {"error": message}

    def call_tool(
        self,
        tool: str,
        callback: Callable[..., dict[str, Any]],
        *,
        cacheable: bool = False,
        **arguments: Any,
    ) -> str:
        return json.dumps(self.run_tool(tool, callback, cacheable=cacheable, **arguments), ensure_ascii=False)


RecordLimit = Annotated[int, Field(ge=0, le=200)]


@function_tool
def get_oier(ctx: RunContextWrapper[QuerySession], uid: int, record_limit: RecordLimit = 100) -> str:
    """按 UID 查询选手及参赛记录。"""
    return ctx.context.call_tool("get_oier", lookup_oiers, cacheable=True, uids=[uid], limit=record_limit)


@function_tool
def find_oiers(ctx: RunContextWrapper[QuerySession], name: str, record_limit: RecordLimit = 100) -> str:
    """按完整姓名查询全部同名选手分组。"""
    return ctx.context.call_tool("find_oiers", lookup_oiers, cacheable=True, names=[name], limit=record_limit)


@function_tool
def get_school(
    ctx: RunContextWrapper[QuerySession], school_id: int, record_limit: RecordLimit = 20
) -> str:
    """按学校 ID 查询学校及关联记录。"""
    return ctx.context.call_tool("get_school", lookup_schools, cacheable=True, ids=[school_id], limit=record_limit)


@function_tool(name_override="search_schools")
def find_schools(
    ctx: RunContextWrapper[QuerySession], keyword: str, province: str | None = None
) -> str:
    """按校名或别名片段搜索学校 ID，可限定省份。"""
    return ctx.context.call_tool(
        "search_schools", search_schools, cacheable=True, keyword=keyword, province=province
    )


READONLY_QUERY_TOOLS = [get_oier, find_oiers, get_school, find_schools]
