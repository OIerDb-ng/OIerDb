from collections import Counter
from dataclasses import dataclass, field
from itertools import zip_longest
from pathlib import Path
from typing import Literal

from issue_bot.models import ToolInputError
from loader import reload_schools
from school import School
from tools.school_check import collect_groups

Version = Literal["base", "pr", "candidate"]
VERSIONS = {"base": "主分支", "pr": "当前 PR", "candidate": "候选方案"}


@dataclass(frozen=True)
class Files:
    raw: Path
    school: Path

    def overlay(self, directory: Path, changes: dict[str, bytes]) -> "Files":
        directory.mkdir(parents=True, exist_ok=True)
        paths = []
        for original in (self.raw, self.school):
            content = changes.get(f"data/{original.name}")
            if content is None:
                paths.append(original)
            else:
                target = directory / original.name
                target.write_bytes(content)
                paths.append(target)
        return Files(*paths)


@dataclass(frozen=True)
class SchoolInfo:
    name: str
    province: str
    city: str
    aliases: frozenset[str]

    def display(self) -> str:
        if not self.name:
            return "占位"
        aliases = "、".join(sorted(self.aliases))
        return f"{self.name}（{self.province} / {self.city}）" + (f" 别名 {aliases}" if aliases else "")


def _schools(path: Path) -> dict[int, SchoolInfo]:
    return {
        s.id: SchoolInfo(s.name, s.province, s.city, frozenset(filter(None, s.aliases)))
        for _, _, _, s in reload_schools(path)
    }


def format_groups(groups) -> str:
    return " / ".join("、".join(map(str, group)) for group in groups)


@dataclass
class Effects:
    schools: dict[int, tuple[SchoolInfo | None, SchoolInfo | None]] = field(default_factory=dict)
    transfers: Counter[tuple[int, int]] = field(default_factory=Counter)
    groups: dict[str, tuple[list[list[int]], list[list[int]]]] = field(default_factory=dict)
    locks: dict[int, bool] = field(default_factory=dict)

    @property
    def equivalent(self) -> bool:
        return not (self.schools or self.transfers or self.groups or self.locks)

    def describe(self) -> str:
        if self.equivalent:
            return "实际效果等价。学校信息、奖项归属、选手分组和自动聚类策略一致。"
        lines = [
            f"- 学校信息变化 {len(self.schools)} 项，奖项学校归属变化 {self.transfers.total()} 条，"
            f"分组变化 {len(self.groups)} 个姓名，自动聚类状态变化 {len(self.locks)} 条。"
        ]
        for sid, (old, new) in self.schools.items():
            lines.append(f"- 学校 {sid}　{old.display() if old else '无'} → {new.display() if new else '无'}")
        for (old, new), count in self.transfers.items():
            lines.append(f"- 学校 {old} → {new}，共 {count} 条获奖记录")
        for name, (old, new) in self.groups.items():
            lines.append(f"- {name}（物理行）　{format_groups(old)} → {format_groups(new)}")
        for locked in (True, False):
            rows = [str(i) for i, state in self.locks.items() if state == locked]
            if rows:
                lines.append(f"- {'锁定' if locked else '恢复自动聚类'}的物理行　{'、'.join(rows)}")
        limit = 30
        if len(lines) > limit:
            lines = [*lines[:limit], f"- 另有 {len(lines) - limit} 项未展开"]
        return "\n".join(lines)


def compare_files(before: Files, after: Files) -> Effects:
    result = Effects()
    if before.school != after.school:
        left, right = _schools(before.school), _schools(after.school)
        for sid in sorted(left.keys() | right.keys()):
            if left.get(sid) != right.get(sid):
                result.schools[sid] = left.get(sid), right.get(sid)
    if before.raw == after.raw and not result.schools:
        return result
    changed_names = {
        name
        for pair in result.schools.values()
        for school in pair
        if school and school.name
        for name in (school.name, *school.aliases)
    }
    affected = Counter()
    names = set()
    with before.raw.open(encoding="utf-8") as a, after.raw.open(encoding="utf-8") as b:
        for i, (x, y) in enumerate(zip_longest(a, b), 1):
            if x == y and (not changed_names or not x.strip() or x.startswith("#")):
                continue
            if x is None or y is None or x.rpartition(",")[0] != y.rpartition(",")[0]:
                raise ValueError(f"raw.txt 第 {i} 行无法和主分支对齐")
            fields = x.strip().split(",")
            if len(fields) != 9:
                raise ValueError(f"raw.txt 第 {i} 行格式异常")
            name, school, province = fields[2], fields[4], fields[6]
            if x != y:
                names.add(name)
                locked = bool(y.strip().rsplit(",", 1)[1])
                if bool(fields[8]) != locked:
                    result.locks[i] = locked
            if school in changed_names:
                affected[school, province] += 1
                names.add(name)
    if names:
        reload_schools(before.school)
        owners = {(s, p): School.resolve(s, p).id for s, p in affected}
        previous = collect_groups(names, before.raw)
        reload_schools(after.school)
        for (school, province), count in affected.items():
            orig = owners[school, province]
            dest = School.resolve(school, province).id
            if orig != dest:
                result.transfers[orig, dest] += count
        current = collect_groups(names, after.raw)
        for name in sorted(names):
            if previous[name] != current[name]:
                result.groups[name] = sorted(map(sorted, previous[name])), sorted(map(sorted, current[name]))
    return result


@dataclass
class Snapshots:
    directory: Path
    versions: dict[Version, Files] = field(default_factory=dict, init=False)
    comparisons: dict[tuple[Files, Files], Effects] = field(default_factory=dict)

    def __post_init__(self):
        self.versions["base"] = Files(self.directory / "raw.txt", self.directory / "school.txt")

    def files(self, version: Version) -> Files:
        if version not in self.versions:
            available = "、".join(self.versions)
            raise ToolInputError(f"{version}（{VERSIONS[version]}）不可用。当前可用版本为 {available}，不能代用其他版本")
        return self.versions[version]

    def compare(self, before: Version, after: Version) -> Effects:
        pair = self.files(before), self.files(after)
        if pair not in self.comparisons:
            self.comparisons[pair] = compare_files(*pair)
        return self.comparisons[pair]

    def candidate(self, changes: dict[str, bytes], label: str) -> None:
        self.versions["candidate"] = self.files("base").overlay(self.directory / label, changes)
