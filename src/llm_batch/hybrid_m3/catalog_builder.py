"""Hybrid M3 카탈로그를 정답 누출 없이 빌드하고 결과를 점진적으로 누적한다.

expert_main.py가 만든 검증된 출력 JSON이나 checkpoint JSONL에서 HybridCatalog 호환
SQLite 카탈로그(FTS5 + 별칭·인물·posting)를 새로 만들거나 갱신한다.

안전 불변식:
  - exclude_post_ids에 있는 post_id는 모두 제외한다(홀드아웃 누출 방지).
  - 공개됐거나 High 신뢰도이고 정규 공식 플랫폼 URL이 있는 작품만 받는다.
  - staging 파일에 쓴 뒤 os.replace로 바꾸므로 읽고 있는 프로세스를 방해하지 않는다.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .catalog import (
    CHOSEONG,
    GENERIC_2CHAR_WORDS,
    GENERIC_ENTITY_NAMES,
    WORD_SPLIT_RE,
    canonical_official_url,
    digest_json,
    edition_text,
    norm_compact,
    strip_trailing_hanja_paren,
)
from .metadata_gate import clean_official_display_title, clean_platform_title

GENERIC_ALIAS_BLOCK = GENERIC_2CHAR_WORDS | GENERIC_ENTITY_NAMES


def _hangul_initials(text: str) -> str:
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if 0xAC00 <= code <= 0xD7A3:
            out.append(CHOSEONG[(code - 0xAC00) // 588])
    return "".join(out)


def _iter_rows_from_file(path: Path) -> Iterable[Dict[str, Any]]:
    if path.suffix.lower() == ".jsonl":
        with path.open("r", encoding="utf-8", errors="replace") as fp:
            for line in fp:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if isinstance(obj, dict):
                    yield obj.get("result") if isinstance(obj.get("result"), dict) else obj
    else:
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception:
            return
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict):
                    yield item
        elif isinstance(data, dict) and isinstance(data.get("rows"), list):
            for item in data["rows"]:
                if isinstance(item, dict):
                    yield item


def extract_verified_catalog_records(
    input_paths: Sequence[Path | str],
    *,
    exclude_post_ids: Optional[Set[str]] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """expert_main 출력·checkpoint에서 신뢰도가 높은 검증된 작품 레코드를 추출한다."""
    excluded = {str(x) for x in (exclude_post_ids or set())}
    stats = {
        "rows_scanned": 0,
        "excluded_holdout_rows": 0,
        "accepted_rows": 0,
        "skipped_unverified": 0,
    }
    records: list[dict[str, Any]] = []

    for raw_path in input_paths:
        path = Path(raw_path)
        if not path.is_file():
            continue
        for row in _iter_rows_from_file(path):
            stats["rows_scanned"] += 1
            pid = str(row.get("post_id") or "")
            if pid and pid in excluded:
                stats["excluded_holdout_rows"] += 1
                continue

            analysis_res = row.get("analysis_result") if isinstance(row.get("analysis_result"), dict) else row
            ident = analysis_res.get("identity") if isinstance(analysis_res.get("identity"), dict) else {}
            if not ident:
                stats["skipped_unverified"] += 1
                continue

            pub_dec = ident.get("promotion_decision") if isinstance(ident.get("promotion_decision"), dict) else {}
            nov = ident.get("novel_identity") if isinstance(ident.get("novel_identity"), dict) else {}
            conf = str(nov.get("confidence") or ident.get("identity_confidence") or "")
            publish_allowed = bool(pub_dec.get("publish_allowed")) if pub_dec else (conf in ("High", "Max") and bool(ident.get("is_relevant")))

            raw_title = str(nov.get("official_title") or "").strip()
            curl = canonical_official_url(str(nov.get("heretic_url") or ""))
            if not (publish_allowed and raw_title and curl):
                stats["skipped_unverified"] += 1
                continue

            title = clean_official_display_title(strip_trailing_hanja_paren(clean_platform_title(raw_title, curl))) or raw_title
            aliases: set[str] = set()
            slang = ident.get("slang_insight")
            if isinstance(slang, dict):
                for k in ("detected_term", "canonical_work_alias"):
                    val = str(slang.get(k) or "").strip()
                    nval = norm_compact(val)
                    if 2 <= len(nval) <= 20 and nval not in GENERIC_ALIAS_BLOCK:
                        aliases.add(val)

            authors: set[str] = set()
            characters: set[str] = set()
            for ent in (ident.get("entity_mentions") or ()):
                if not isinstance(ent, dict):
                    continue
                etype = str(ent.get("entity_type") or "")
                etext = str(ent.get("canonical_value") or ent.get("text") or "").strip()
                ntext = norm_compact(etext)
                if not (2 <= len(ntext) <= 20) or ntext in GENERIC_ALIAS_BLOCK:
                    continue
                if etype == "author":
                    authors.add(etext)
                elif etype == "character":
                    characters.add(etext)
                elif etype == "slang":
                    aliases.add(etext)

            stats["accepted_rows"] += 1
            records.append({
                "title": title,
                "url": curl,
                "post_id": pid,
                "source_file": path.name,
                "aliases": sorted(aliases),
                "authors": sorted(authors),
                "characters": sorted(characters),
            })

    return records, stats


def _load_existing_works(db_path: Path) -> List[Dict[str, Any]]:
    if not db_path.is_file():
        return []
    conn = sqlite3.connect(str(db_path))
    try:
        rows = [json.loads(data_json) for (data_json,) in conn.execute("SELECT data FROM work")]
        return rows
    finally:
        conn.close()


def build_or_update_catalog_sqlite(
    db_path: Path | str,
    new_records: Sequence[Dict[str, Any]],
    *,
    append_existing: bool = False,
    exclude_post_ids: Optional[Set[str]] = None,
) -> Dict[str, Any]:
    """HybridCatalog 호환 SQLite 데이터베이스를 빌드하거나 원자적으로 갱신한다."""
    target = Path(db_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    excluded = {str(x) for x in (exclude_post_ids or set())}

    merged: dict[tuple[str, str], dict[str, Any]] = {}

    if append_existing and target.is_file():
        for item in _load_existing_works(target):
            t = str(item.get("title") or "").strip()
            u = canonical_official_url(str(item.get("url") or "")) or str(item.get("url") or "")
            t = clean_platform_title(t, u)
            if not t:
                continue
            origin_ids = [str(x) for x in (item.get("origin_ids") or []) if str(x) not in excluded]
            key = (norm_compact(edition_text(t)) or norm_compact(t), u)
            previous = merged.get(key, {})
            preferred = previous if previous.get("binding_verified") else item
            merged[key] = {
                **preferred,
                "title": t,
                "url": u,
                "aliases": sorted(set(item.get("aliases") or ()) | set(previous.get("aliases") or ())),
                "authors": sorted(set(item.get("authors") or ()) | set(previous.get("authors") or ())),
                "characters": sorted(set(item.get("characters") or ()) | set(previous.get("characters") or ())),
                "origin_ids": sorted(set(origin_ids) | set(previous.get("origin_ids") or ())),
            }

    added_new_buckets = 0
    updated_buckets = 0
    for rec in new_records:
        pid = str(rec.get("post_id") or "")
        if pid and pid in excluded:
            continue
        t = str(rec.get("title") or "").strip()
        u = canonical_official_url(str(rec.get("url") or ""))
        t = clean_platform_title(t, u)
        if not t or not u:
            continue
        key = (norm_compact(edition_text(t)) or norm_compact(t), u)
        if key not in merged:
            added_new_buckets += 1
            wid = "m3c:" + digest_json([key[0]])[:12]
            eid = "m3ce:" + digest_json([u])[:12]
            merged[key] = {
                "title": t,
                "url": u,
                "work_id": wid,
                "edition_id": eid,
                "source_id": f"m3_cat:{wid}",
                "source_hash": digest_json([t, u]),
                "source_kind": "official_fetched_detail",
                "source_partition": "hybrid_m3_production_catalog",
                "binding_verified": True,
                "aliases": sorted(set(rec.get("aliases") or ())),
                "authors": sorted(set(rec.get("authors") or ())),
                "characters": sorted(set(rec.get("characters") or ())),
                "origin_ids": [pid] if pid else [],
            }
        else:
            updated_buckets += 1
            cur = merged[key]
            cur["aliases"] = sorted(set(cur.get("aliases") or ()) | set(rec.get("aliases") or ()))
            cur["authors"] = sorted(set(cur.get("authors") or ()) | set(rec.get("authors") or ()))
            cur["characters"] = sorted(set(cur.get("characters") or ()) | set(rec.get("characters") or ()))
            if pid:
                cur["origin_ids"] = sorted(set(cur.get("origin_ids") or ()) | {pid})
            cur["binding_verified"] = True

    staging = target.with_suffix(target.suffix + ".partial")
    staging.unlink(missing_ok=True)
    conn = sqlite3.connect(str(staging))
    try:
        conn.executescript("""
            CREATE TABLE work (
                id INTEGER PRIMARY KEY,
                normalized_title TEXT NOT NULL,
                data TEXT NOT NULL
            );
            CREATE TABLE person (
                work_no INTEGER NOT NULL,
                kind TEXT NOT NULL,
                name TEXT NOT NULL
            );
            CREATE TABLE posting (
                kind TEXT NOT NULL,
                key TEXT NOT NULL,
                work_no INTEGER NOT NULL
            );
            CREATE VIRTUAL TABLE terms USING fts5(title, aliases, entities);
            CREATE TABLE provenance_audit (
                work_no INTEGER PRIMARY KEY,
                source_post_ids TEXT NOT NULL
            );
            CREATE INDEX idx_posting ON posting(kind, key);
            CREATE INDEX idx_person ON person(name);
        """)

        ordered_items = [merged[k] for k in sorted(merged.keys())]
        for work_no, item in enumerate(ordered_items, 1):
            ctitle = norm_compact(item["title"])
            conn.execute(
                "INSERT INTO work(id, normalized_title, data) VALUES (?, ?, ?)",
                (work_no, ctitle, json.dumps(item, ensure_ascii=False, sort_keys=True)),
            )
            conn.execute(
                "INSERT INTO provenance_audit(work_no, source_post_ids) VALUES (?, ?)",
                (work_no, json.dumps(item.get("origin_ids") or [], ensure_ascii=False)),
            )

            # 인물 색인
            for kind in ("authors", "characters"):
                for name in item.get(kind) or ():
                    if name:
                        conn.execute("INSERT INTO person(work_no, kind, name) VALUES (?, ?, ?)", (work_no, kind, name))

            # posting 색인(제목·별칭의 음절과 초성)
            posted: set[tuple[str, str]] = set()
            for ch in set(ctitle):
                if "가" <= ch <= "힣":
                    posted.add(("syllable", ch))
            for ch in set(_hangul_initials(ctitle)):
                posted.add(("initial", ch))
            for al in item.get("aliases") or ():
                for sub_al in re.split(r"[,/]+", str(al)):
                    cal = norm_compact(sub_al)
                    for ch in set(cal):
                        if "가" <= ch <= "힣":
                            posted.add(("alias_syllable", ch))
                    for ch in set(_hangul_initials(cal)):
                        posted.add(("alias_initial", ch))
            conn.executemany(
                "INSERT INTO posting(kind, key, work_no) VALUES (?, ?, ?)",
                [(k, v, work_no) for k, v in sorted(posted)],
            )

            # FTS5 검색어
            title_words = " ".join(w for w in WORD_SPLIT_RE.split(item["title"]) if w)
            alias_str = " ".join(item.get("aliases") or ())
            ent_str = " ".join(list(item.get("authors") or ()) + list(item.get("characters") or ()))
            conn.execute(
                "INSERT INTO terms(rowid, title, aliases, entities) VALUES (?, ?, ?, ?)",
                (work_no, f"{item['title']} {title_words}", alias_str, ent_str),
            )

        conn.commit()
    finally:
        conn.close()

    os.replace(staging, target)
    return {
        "db_path": str(target),
        "total_works": len(merged),
        "added_new_buckets": added_new_buckets,
        "updated_buckets": updated_buckets,
        "excluded_holdout_ids_count": len(excluded),
    }
