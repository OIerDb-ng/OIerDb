from dataclasses import dataclass, field
from typing import Any, Literal, TypedDict

RepairSkill = Literal["merge-oier", "split-oier", "merge-school", "split-school"]
SubjectKind = Literal["oier", "school"]

SKILL_NAMES: dict[RepairSkill, str] = {
    "merge-oier": "合并选手",
    "split-oier": "拆分选手",
    "merge-school": "合并学校",
    "split-school": "拆分学校",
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
class IssueSnapshot:
    number: int
    title: str
    body: str
    state: str
    state_reason: str | None
    labels: list[str]
    comments: list[dict[str, str]] = field(default_factory=list)
    images: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def to_agent_payload(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "body": self.body,
            "labels": self.labels,
            "comments": self.comments,
        }
