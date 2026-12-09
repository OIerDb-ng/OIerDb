#!/usr/bin/env python3
# -*- coding: UTF-8 -*-

from collections import Counter, defaultdict
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import sqlite3

import util
from contest import Contest
from oier import OIer
from school import School

SCHEMA_SQL = """
CREATE TABLE meta (
  summary TEXT NOT NULL
);

CREATE TABLE oiers (
  uid INTEGER PRIMARY KEY,
  name TEXT NOT NULL COLLATE NOCASE,
  initials TEXT NOT NULL COLLATE NOCASE,
  enroll_middle INTEGER NOT NULL,
  gender INTEGER NOT NULL,
  provinces BLOB NOT NULL,
  oierdb_score_x100 INTEGER NOT NULL,
  ccf_level INTEGER NOT NULL,
  rank INTEGER NOT NULL
);

CREATE TABLE oier_provinces (
  province INTEGER NOT NULL,
  rank INTEGER NOT NULL,
  uid INTEGER NOT NULL,
  PRIMARY KEY (province, rank, uid)
) WITHOUT ROWID;

CREATE TABLE schools (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  province INTEGER NOT NULL,
  city TEXT NOT NULL,
  score_x100 INTEGER NOT NULL,
  rank INTEGER NOT NULL,
  award_counts TEXT NOT NULL
);

CREATE TABLE contests (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  year INTEGER NOT NULL,
  type INTEGER NOT NULL,
  fall_semester INTEGER NOT NULL,
  full_score NUMERIC NOT NULL,
  capacity INTEGER,
  length INTEGER NOT NULL,
  level_counts TEXT NOT NULL
);

CREATE TABLE records (
  contest_id INTEGER NOT NULL,
  rank INTEGER NOT NULL,
  uid INTEGER NOT NULL,
  school_id INTEGER NOT NULL,
  score NUMERIC,
  province INTEGER NOT NULL,
  award INTEGER NOT NULL,
  enroll_middle INTEGER,
  is_stay_down INTEGER,
  PRIMARY KEY (contest_id, rank, uid)
) WITHOUT ROWID;
"""

INDEX_SQLS = (
    "CREATE INDEX idx_oiers_rank_uid ON oiers(rank, uid);",
    "CREATE INDEX idx_oiers_name ON oiers(name);",
    "CREATE INDEX idx_oiers_initials ON oiers(initials);",
    "CREATE INDEX idx_schools_rank_id ON schools(rank, id);",
    "CREATE INDEX idx_schools_province_rank_id ON schools(province, rank, id);",
    "CREATE INDEX idx_records_uid ON records(uid);",
    "CREATE INDEX idx_records_school_id ON records(school_id);",
)


def _normalize_numeric(value):
    if value is None:
        return None
    formatted = float(f"{float(value):.5g}")
    return int(formatted) if formatted.is_integer() else formatted


def _normalize_full_score(value):
    f = float(value)
    return int(f) if f.is_integer() else f


def _oier_score_x100(score) -> int:
    return int(Decimal(f"{score:.2f}") * 100)


def _school_score_x100(score) -> int:
    return int(round(Decimal(score), 2) * 100)


def _counts_json(counter: Counter) -> str:
    return json.dumps(
        {str(k): v for k, v in sorted(counter.items())},
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _sha512_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha512()
    size = 0
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def export_sqlite(dist_dir="dist") -> dict:
    """将当前内存中的 OIerDb 数据集导出为预建索引的紧凑 SQLite 产物。"""
    dist_path = Path(dist_dir)
    dist_path.mkdir(parents=True, exist_ok=True)

    all_oiers = list(OIer.get_all())
    all_schools = list(School.get_all())
    all_contests = list(Contest.get_all())

    province_to_id = {name: idx for idx, name in enumerate(util.provinces)}
    award_to_id = {name: idx for idx, name in enumerate(util.award_levels)}
    contest_type_to_id = {name: idx for idx, name in enumerate(util.contest_types)}

    # 1. 计算 OIer 两位小数定点数与 0-based 并列排名（与 result.txt / ResultParser 严格一致）
    ranked_oiers = sorted(all_oiers, key=lambda o: (-o.oierdb_score, o.uid))

    oier_rows = []
    oier_province_rows = []
    record_rows = []
    school_award_counts: dict[int, Counter] = defaultdict(Counter)
    contest_level_counts: dict[int, Counter] = defaultdict(Counter)
    contest_lengths: dict[int, int] = defaultdict(int)
    enroll_middle_years: set[int] = set()

    last_score_x100 = None
    last_rank = 0
    for idx, oier in enumerate(ranked_oiers):
        score_x100 = _oier_score_x100(oier.oierdb_score)
        rank = last_rank if score_x100 == last_score_x100 else idx
        last_score_x100 = score_x100
        last_rank = rank

        enroll_middle_years.add(oier.enroll_middle)

        sorted_records = sorted(oier.records, key=lambda r: r.contest.id)
        provinces_list = list(
            dict.fromkeys(province_to_id[r.province] for r in sorted_records)
        )
        provinces_blob = bytes(provinces_list)

        oier_rows.append(
            (
                oier.uid,
                oier.name,
                oier.initials,
                oier.enroll_middle,
                oier.gender,
                provinces_blob,
                score_x100,
                oier.ccf_level,
                rank,
            )
        )

        for prov_id in provinces_list:
            oier_province_rows.append((prov_id, rank, oier.uid))

        for record in sorted_records:
            prov_id = province_to_id[record.province]
            award_id = award_to_id[record.level]
            contest_id = record.contest.id
            school_id = record.school.id

            if record.is_keep_grade():
                rec_em = util.get_weighted_mode([record.ems])[0]
                rec_stay_down = 1
            elif oier.enroll_middle not in record.ems:
                rec_em = util.get_weighted_mode([record.ems])[0]
                rec_stay_down = 0
            else:
                rec_em = None
                rec_stay_down = None

            record_rows.append(
                (
                    contest_id,
                    record.rank,
                    oier.uid,
                    school_id,
                    _normalize_numeric(record.score),
                    prov_id,
                    award_id,
                    rec_em,
                    rec_stay_down,
                )
            )
            school_award_counts[school_id][award_id] += 1
            contest_level_counts[contest_id][award_id] += 1
            contest_lengths[contest_id] += 1

    # 2. 过滤废弃空学校并计算 0-based 并列排名（与 static.json / OIerDbDataBuilder 严格一致）
    valid_schools = [s for s in all_schools if s.name != ""]
    ranked_schools = sorted(
        valid_schools, key=lambda s: (-_school_score_x100(s.score), s.id)
    )
    school_rows = []
    last_school_score = None
    last_school_rank = 0
    for idx, school in enumerate(ranked_schools):
        score_x100 = _school_score_x100(school.score)
        rank = last_school_rank if score_x100 == last_school_score else idx
        last_school_score = score_x100
        last_school_rank = rank
        school_rows.append(
            (
                school.id,
                school.name,
                province_to_id[school.province],
                school.city,
                score_x100,
                rank,
                _counts_json(school_award_counts[school.id]),
            )
        )

    # 3. 构造比赛表
    contest_rows = [
        (
            contest.id,
            contest.name,
            int(contest.year),
            contest_type_to_id[contest.type],
            1 if contest.fall_semester else 0,
            _normalize_full_score(contest.full_score),
            int(contest.capacity) if contest.capacity is not None else None,
            contest_lengths[contest.id],
            _counts_json(contest_level_counts[contest.id]),
        )
        for contest in sorted(all_contests, key=lambda c: c.id)
    ]

    # 按各自主键升序排列以获得确定性 B-tree 填充布局
    oier_rows.sort(key=lambda row: row[0])
    oier_province_rows.sort()
    school_rows.sort(key=lambda row: row[0])
    record_rows.sort(key=lambda row: (row[0], row[1], row[2]))

    summary = {
        "provinces": list(util.provinces),
        "contestTypes": list(util.contest_types),
        "awards": list(util.award_levels),
        "enrollMiddleYears": sorted(enroll_middle_years),
        "oierCount": len(oier_rows),
        "schoolCount": len(school_rows),
        "contestCount": len(contest_rows),
    }
    summary_json = json.dumps(summary, ensure_ascii=False, separators=(",", ":"))

    tmp_path = dist_path / ".oierdb.tmp.sqlite"
    if tmp_path.exists():
        tmp_path.unlink()

    con = sqlite3.connect(tmp_path)
    try:
        con.execute("PRAGMA page_size = 4096;")
        con.execute("PRAGMA encoding = 'UTF-8';")
        con.execute("PRAGMA journal_mode = OFF;")
        con.execute("PRAGMA synchronous = OFF;")
        con.execute("PRAGMA temp_store = MEMORY;")

        con.executescript(SCHEMA_SQL)

        with con:
            con.execute("INSERT INTO meta (summary) VALUES (?);", (summary_json,))
            con.executemany("INSERT INTO oiers VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);", oier_rows)
            con.executemany("INSERT INTO oier_provinces VALUES (?, ?, ?);", oier_province_rows)
            con.executemany("INSERT INTO schools VALUES (?, ?, ?, ?, ?, ?, ?);", school_rows)
            con.executemany("INSERT INTO contests VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);", contest_rows)
            con.executemany("INSERT INTO records VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);", record_rows)

        for idx_sql in INDEX_SQLS:
            con.execute(idx_sql)

        con.execute("ANALYZE;")
        con.execute("VACUUM;")

        integrity = con.execute("PRAGMA integrity_check;").fetchone()[0]
        if integrity != "ok":
            raise RuntimeError(f"SQLite integrity_check failed: {integrity}")
        freelist = con.execute("PRAGMA freelist_count;").fetchone()[0]
        if freelist != 0:
            raise RuntimeError(f"SQLite freelist_count is non-zero after VACUUM: {freelist}")
    except Exception:
        con.close()
        if tmp_path.exists():
            tmp_path.unlink()
        raise
    else:
        con.close()

    sha512, size = _sha512_file(tmp_path)
    final_path = dist_path / f"oierdb.{sha512[:8]}.db"
    os.replace(tmp_path, final_path)

    info_path = dist_path / "sqlite.info.json"
    info_path.write_text(json.dumps({"sha512": sha512, "size": size}, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8",)

    return {"sha512": sha512, "size": size, "path": final_path}
