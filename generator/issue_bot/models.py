from dataclasses import dataclass, field
from typing import Any, Literal, TypedDict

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


class IssueSummary(TypedDict):
    number: int
    title: str
    body: str
    state: str
    state_reason: str | None


@dataclass
class LinkedPullRequestSnapshot:
    number: int
    html_url: str
    title: str
    head_ref: str
    mergeable: bool | None = None
    current_patch: str = ""
    comments: list[dict[str, Any]] = field(default_factory=list)
    reviews: list[dict[str, Any]] = field(default_factory=list)
    review_comments: list[dict[str, Any]] = field(default_factory=list)

    def to_agent_payload(self) -> dict[str, Any]:
        return {
            "number": self.number,
            "title": self.title,
            "head_ref": self.head_ref,
            "current_patch": self.current_patch,
            "comments": self.comments,
            "reviews": self.reviews,
            "review_comments": self.review_comments,
        }


@dataclass
class IssueSnapshot:
    number: int
    title: str
    body: str
    state: str
    state_reason: str | None
    labels: list[str]
    author: str = ""
    comments: list[dict[str, Any]] = field(default_factory=list)
    linked_pr: LinkedPullRequestSnapshot | None = None
    images: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_agent_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "number": self.number,
            "author": self.author,
            "title": self.title,
            "body": self.body,
            "labels": self.labels,
            "comments": self.comments,
        }
        if self.linked_pr is not None:
            payload["linked_pr"] = self.linked_pr.to_agent_payload()
        return payload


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
    provinces: tuple[str, ...] = ()


class OierGroupChange(TypedDict):
    before: list[list[int]]
    after: list[list[int]]
    records: list[dict[str, int | str]]


@dataclass(frozen=True)
class MaterializedPatch:
    changed_files: dict[str, bytes]
    commit_title: str
    commit_body: str
    group_changes: dict[str, OierGroupChange] = field(default_factory=dict)
