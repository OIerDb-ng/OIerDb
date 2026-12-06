from collections import Counter
from collections.abc import Iterable
from math import fsum
from pathlib import Path
import re
from typing import Any
import unicodedata

from pydantic import BaseModel, ConfigDict, Field

from issue_bot.runtime import AgentSpec, run_agent
from issue_bot.models import IssueBotError, IssueSummary

DUPLICATES_PROMPT = (Path(__file__).parent / "prompts" / "duplicates.md").read_text(encoding="utf-8")
DUPLICATES_COMMENT_MARKER = "<!-- oierdb-issue-duplicates -->"

MAX_CANDIDATES = 16
MAX_ISSUE_BODY = 8000
MAX_CANDIDATE_BODY = 2000
FORM_CONFIRMATION = re.compile(
    r"(?m)^### 承诺[ \t]*\n+^- \[[ xX]\] 在提交这个 issue 前，我已确认我提交的信息是真实有效的。[ \t]*$"
)
SEARCH_TERMS = re.compile(r"(?:oier|school)/[0-9]+|[\u3400-\u9fff]+|[a-z0-9]+")


class DuplicateResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    duplicate_numbers: list[int] = Field(max_length=3)


def comparison_issue(data: dict[str, Any], body_limit: int = MAX_ISSUE_BODY) -> IssueSummary:
    body = FORM_CONFIRMATION.sub("", data.get("body") or "").strip()
    if len(body) > body_limit:
        body = body[:body_limit] + "\n[正文已截断]"
    return {
        "number": data["number"],
        "title": data["title"],
        "body": body,
        "state": data["state"],
        "state_reason": data.get("state_reason"),
    }


def search_terms(issue: IssueSummary) -> set[str]:
    body = re.sub(r"(?m)^### .*\n?", "", issue["body"].removesuffix("\n[正文已截断]"))
    text = unicodedata.normalize("NFKC", f"{issue['title']}\n{body}").casefold()
    terms: set[str] = set()
    for word in SEARCH_TERMS.findall(text):
        if "\u3400" <= word[0] <= "\u9fff" and len(word) > 1:
            terms.update(word[index : index + 2] for index in range(len(word) - 1))
        else:
            terms.add(word)
    return terms


def select_candidates(raw_issues: Iterable[dict[str, Any]], issue: IssueSummary) -> list[IssueSummary]:
    query = search_terms(issue)
    if not query:
        return []

    matches: list[tuple[IssueSummary, set[str]]] = []
    frequencies: Counter[str] = Counter()
    for data in raw_issues:
        if data["number"] >= issue["number"] or "pull_request" in data:
            continue
        candidate = comparison_issue(data, MAX_CANDIDATE_BODY)
        overlap = query & search_terms(candidate)
        if overlap:
            matches.append((candidate, overlap))
            frequencies.update(overlap)

    # 降低分类标题和模板用语的权重，保留姓名、校名和记录 ID 等区分度较高的词。
    matches.sort(
        key=lambda item: (
            -fsum(1 / frequencies[term] for term in item[1]),
            item[0]["state"] != "open",
            item[0]["number"],
        )
    )
    return [candidate for candidate, _ in matches[:MAX_CANDIDATES]]


def run_duplicate_check(
    api_key: str,
    issue: IssueSummary,
    candidates: list[IssueSummary],
) -> list[int]:
    spec = AgentSpec[None, DuplicateResult](
        name="OIerDb issue duplicate check",
        label="查重",
        header_title="OIerDb Issue Duplicates",
        instructions=DUPLICATES_PROMPT,
        output_type=DuplicateResult,
        tools=[],
        append_comment_guard=False,
    )
    payload = {"issue": issue, "candidates": candidates}
    result = run_agent(api_key, spec, payload, None)
    numbers = set(result.duplicate_numbers)
    if numbers - {candidate["number"] for candidate in candidates}:
        raise IssueBotError("查重 Agent 返回了候选范围之外的 issue 编号")
    return sorted(numbers)


def format_duplicates_comment(numbers: list[int]) -> str | None:
    if not numbers:
        return None
    links = "\n".join(f"- #{number}" for number in numbers)
    return (
        f"{DUPLICATES_COMMENT_MARKER}\n\n"
        f"**可能重复的 issue**\n\n{links}\n\n"
        "<sub>此提示由 AI 生成。</sub>"
    )
