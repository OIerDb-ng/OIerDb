import difflib
import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Trigger:
    kind: str
    action: str
    actor: str
    item: dict
    previous: dict
    pr_number: int | None

    @property
    def key(self) -> str:
        revision = self.item.get("updated_at") or self.item.get("submitted_at")
        return digest(
            [
                self.kind,
                self.action,
                self.item.get("id"),
                revision,
                self.item.get("title"),
                self.item.get("body"),
                self.item.get("state"),
            ]
        )

    def matches(self, entry: dict) -> bool:
        if self.kind == "pull_request_review":
            return (entry["kind"] == "Review" and entry["id"] == self.item["id"]) or (
                entry["kind"] == "行级批注" and entry.get("review_id") == self.item["id"]
            )
        return (
            self.kind == "issue_comment"
            and entry["kind"] in ("Issue", "PR")
            and entry["id"] == self.item["id"]
        )

    def additions(self, field: str) -> str:
        now = self.item.get(field) or ""
        if self.action != "edited":
            return now
        if field not in self.previous:
            return ""
        old = unquoted(self.previous[field].get("from") or "")
        return "\n".join(
            s[2:] for s in difflib.ndiff(old.splitlines(), unquoted(now).splitlines()) if s.startswith("+ ")
        )


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def trigger_from_event(name: str, event: dict) -> Trigger | None:
    events = {
        "issues": ("issue", ("opened", "edited", "reopened")),
        "issue_comment": ("comment", ("created", "edited")),
        "pull_request_review": ("review", ("submitted",)),
    }
    if name not in events:
        return None
    key, actions = events[name]
    if event["action"] not in actions:
        raise ValueError(f"不支持的事件 {name}.{event['action']}")
    issue = event.get("issue", {})
    pr = issue if "pull_request" in issue else event.get("pull_request", {})
    return Trigger(
        name,
        event["action"],
        event["sender"]["login"],
        event[key],
        event.get("changes", {}),
        pr.get("number"),
    )


def unquoted(text: str) -> str:
    text = re.sub(r"<!--.*?-->|<blockquote\b.*?</blockquote>", "", text, flags=re.S | re.I)
    text = re.sub(r"(?ms)^ *(\x60{3,}|~{3,}).*?(?:^ *\1 *$|\Z)", "", text)
    return "\n".join(line.strip() for line in text.splitlines() if not line.lstrip().startswith(">")).strip()


def applied_events(body: str | None) -> list[str]:
    match = re.search(r"<!-- oierdb-applied: ([0-9a-f ]+) -->", body or "")
    return match[1].split() if match else []


if __name__ == "__main__":
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    trigger = trigger_from_event(os.environ["GITHUB_EVENT_NAME"], event)
    if trigger:
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            print(f"key=issue-bot-event-{trigger.key}", file=output)
