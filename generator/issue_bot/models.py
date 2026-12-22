from dataclasses import dataclass, field
from typing import Any, Literal, TypedDict

from issue_bot.events import Trigger

RepairSkill = Literal["merge-oier", "split-oier", "merge-school", "split-school", "edit-school"]
SubjectKind = Literal["oier", "school"]

SKILL_NAMES: dict[RepairSkill, str] = {
    "merge-oier": "合并选手",
    "split-oier": "拆分选手",
    "merge-school": "合并学校",
    "split-school": "拆分学校",
    "edit-school": "更正学校",
}


class IssueBotError(RuntimeError):
    """Issue 自动化流程中可预期的业务或外部服务错误。"""


class ToolInputError(ValueError):
    """可反馈给 Agent 以便修正参数的工具调用错误。"""


class IssueSummary(TypedDict):
    number: int
    title: str
    body: str
    state: str
    state_reason: str | None


@dataclass
class LinkedPullRequestSnapshot:
    number: int
    title: str
    current_patch: str = ""
    effects: str = ""


@dataclass
class IssueSnapshot:
    number: int
    title: str
    body: str
    author: str
    created: str
    trigger: Trigger | None
    linked_pr: LinkedPullRequestSnapshot | None = None
    images: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    feedback: list[dict[str, Any]] = field(default_factory=list)
    timeline: list[dict[str, Any]] = field(default_factory=list)
    image_numbers: dict[str, int] = field(default_factory=dict)
    revision: str = ""
    stale: bool = False


@dataclass(frozen=True)
class RawIdentifierEdit:
    physical_line: int
    name: str
    before: str
    after: str


@dataclass(frozen=True)
class SchoolRowEdit:
    physical_line: int
    before: str | None
    after: str


@dataclass(frozen=True)
class OierExpectationCheck:
    name: str
    expected_groups: tuple[frozenset[int], ...]


@dataclass(frozen=True)
class CommitTarget:
    kind: SubjectKind
    label: str
    provinces: tuple[str, ...]


class OierGroupChange(TypedDict):
    before: list[list[int]]
    after: list[list[int]]
    records: list[dict[str, int | str]]


@dataclass(frozen=True)
class MaterializedPatch:
    changed_files: dict[str, bytes]
    commit_title: str
    commit_body: str
    group_changes: dict[str, OierGroupChange]
