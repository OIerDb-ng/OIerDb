from collections.abc import Callable
from dataclasses import dataclass, field
import json
import threading
from typing import Annotated, Any

from agents import RunContextWrapper, function_tool
from pydantic import Field

from query import lookup_oiers, lookup_schools, search_schools

_REPOSITORY_LOCK = threading.Lock()


@dataclass(frozen=True)
class SimulationRecord:
    tool: str
    verified_changes: list[tuple[Any, ...]] = field(default_factory=list)
    comparison: dict[str, Any] | None = None
    already_correct: bool = False


@dataclass
class QueryContext:
    warnings: list[str] = field(default_factory=list)
    data_sources: dict[str, Any] = field(default_factory=dict)
    queries: list[dict[str, Any]] = field(default_factory=list)
    simulations: dict[int, SimulationRecord] = field(default_factory=dict)

    def run_tool(self, tool: str, callback: Callable[..., dict], **arguments) -> dict[str, Any]:
        with _REPOSITORY_LOCK:
            self.queries.append({"tool": tool, "arguments": arguments})
            try:
                result = callback(**arguments)
            except (ValueError, OSError) as error:
                message = f"{tool} 查询失败：{error}"
                self.warnings.append(message)
                result = {"error": message}
            if "source" in result:
                self.data_sources["repository"] = result["source"]
            return result

    def call_tool(self, tool: str, callback: Callable[..., dict], **arguments) -> str:
        return json.dumps(self.run_tool(tool, callback, **arguments), ensure_ascii=False)

    def register_simulation(self, record: SimulationRecord) -> int:
        with _REPOSITORY_LOCK:
            simulation_id = len(self.simulations) + 1
            self.simulations[simulation_id] = record
            return simulation_id


RecordLimit = Annotated[int, Field(ge=0, le=200)]


@function_tool
def get_oier(ctx: RunContextWrapper[QueryContext], uid: int, record_limit: RecordLimit = 100) -> str:
    """按 UID 查询选手及参赛记录。"""
    return ctx.context.call_tool("get_oier", lookup_oiers, uids=[uid], limit=record_limit)


@function_tool
def find_oiers(ctx: RunContextWrapper[QueryContext], name: str, record_limit: RecordLimit = 100) -> str:
    """按完整姓名查询全部同名选手分组。"""
    return ctx.context.call_tool("find_oiers", lookup_oiers, names=[name], limit=record_limit)


@function_tool
def get_school(
    ctx: RunContextWrapper[QueryContext], school_id: int, record_limit: RecordLimit = 20
) -> str:
    """按学校 ID 查询学校及关联记录。"""
    return ctx.context.call_tool("get_school", lookup_schools, ids=[school_id], limit=record_limit)


@function_tool(name_override="search_schools")
def find_schools(
    ctx: RunContextWrapper[QueryContext], keyword: str, province: str | None = None
) -> str:
    """按校名或别名片段搜索学校 ID，可限定省份。"""
    return ctx.context.call_tool("search_schools", search_schools, keyword=keyword, province=province)


ISSUE_QUERY_TOOLS = [get_oier, find_oiers, get_school, find_schools]
