#!/usr/bin/env python3
"""Uniqueness checker — local SQLite-backed antiplagiarism via word shingles.

Subcommands:
    add     — add a text to the base
    check   — check a text against the base
    list    — list texts in the base
    remove  — remove a text by id
    stats   — overall stats

Reads text from --file or stdin. All outputs are JSON unless --pretty.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

DB_PATH = Path(__file__).parent / "db.sqlite"
SHINGLE_N = 5  # words per shingle — standard antiplagiarism window
MIN_WORDS_FOR_SHINGLES = SHINGLE_N

SCHEMA = """
CREATE TABLE IF NOT EXISTS texts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT,
    source TEXT,
    tags TEXT,
    content TEXT NOT NULL,
    content_hash TEXT NOT NULL UNIQUE,
    word_count INTEGER NOT NULL,
    shingle_count INTEGER NOT NULL,
    added_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS shingles (
    shingle_hash TEXT NOT NULL,
    text_id INTEGER NOT NULL,
    position INTEGER NOT NULL,
    FOREIGN KEY(text_id) REFERENCES texts(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_shingles_hash ON shingles(shingle_hash);
CREATE INDEX IF NOT EXISTS idx_shingles_text ON shingles(text_id);
"""


def db() -> sqlite3.Connection:
    con = sqlite3.connect(DB_PATH)
    con.execute("PRAGMA foreign_keys = ON")
    con.executescript(SCHEMA)
    return con


_word_re = re.compile(r"[\w'-]+", re.UNICODE)


def tokenize(text: str) -> list[str]:
    return [w.lower() for w in _word_re.findall(text)]


def tokenize_with_spans(text: str) -> list[tuple[str, int, int]]:
    """Return [(lowercased_word, char_start, char_end), ...] preserving offsets in original text."""
    return [(m.group(0).lower(), m.start(), m.end()) for m in _word_re.finditer(text)]


def normalize_for_hash(text: str) -> str:
    return " ".join(tokenize(text))


def content_hash(text: str) -> str:
    return hashlib.sha256(normalize_for_hash(text).encode("utf-8")).hexdigest()


def shingle_hashes(words: list[str], n: int = SHINGLE_N) -> list[str]:
    if len(words) < n:
        return []
    return [
        hashlib.sha1(" ".join(words[i : i + n]).encode("utf-8")).hexdigest()
        for i in range(len(words) - n + 1)
    ]


def read_input(file_arg: str | None) -> str:
    if file_arg and file_arg != "-":
        return Path(file_arg).read_text(encoding="utf-8")
    return sys.stdin.read()


def cmd_add(args: argparse.Namespace) -> dict:
    text = read_input(args.file)
    if not text.strip():
        return {"ok": False, "error": "empty_input"}

    h = content_hash(text)
    words = tokenize(text)
    shingles = shingle_hashes(words)

    con = db()
    cur = con.cursor()

    existing = cur.execute("SELECT id, title FROM texts WHERE content_hash = ?", (h,)).fetchone()
    if existing:
        con.close()
        return {
            "ok": False,
            "error": "duplicate",
            "existing_id": existing[0],
            "existing_title": existing[1],
        }

    cur.execute(
        """INSERT INTO texts (title, source, tags, content, content_hash,
                              word_count, shingle_count, added_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            args.title,
            args.source,
            args.tags,
            text,
            h,
            len(words),
            len(shingles),
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
        ),
    )
    text_id = cur.lastrowid

    if shingles:
        cur.executemany(
            "INSERT INTO shingles (shingle_hash, text_id, position) VALUES (?, ?, ?)",
            [(sh, text_id, pos) for pos, sh in enumerate(shingles)],
        )

    con.commit()
    con.close()
    return {
        "ok": True,
        "id": text_id,
        "title": args.title,
        "word_count": len(words),
        "shingle_count": len(shingles),
        "warning": "too_short_for_shingles" if not shingles else None,
    }


def merge_shingle_positions(matched_positions: list[int]) -> list[tuple[int, int]]:
    """Merge adjacent matched shingle positions into [(word_start, word_end), ...] spans."""
    if not matched_positions:
        return []
    positions = sorted(set(matched_positions))
    spans: list[tuple[int, int]] = []
    start = positions[0]
    end = start + SHINGLE_N
    for p in positions[1:]:
        if p <= end:
            end = max(end, p + SHINGLE_N)
        else:
            spans.append((start, end))
            start = p
            end = p + SHINGLE_N
    spans.append((start, end))
    return spans


def spans_to_original_fragments(
    original_text: str,
    spans_with_spans: list[tuple[str, int, int]],
    word_spans: list[tuple[int, int]],
    max_fragments: int | None = None,
) -> list[dict]:
    """Convert (word_start, word_end) shingle spans → fragments with original text + char offsets."""
    fragments = []
    for word_start, word_end in word_spans:
        word_end = min(word_end, len(spans_with_spans))
        if word_start >= word_end:
            continue
        char_start = spans_with_spans[word_start][1]
        char_end = spans_with_spans[word_end - 1][2]
        fragments.append(
            {
                "text": original_text[char_start:char_end],
                "char_start": char_start,
                "char_end": char_end,
                "word_count": word_end - word_start,
            }
        )
    fragments.sort(key=lambda f: f["word_count"], reverse=True)
    if max_fragments is not None:
        fragments = fragments[:max_fragments]
    return fragments


def cmd_check(args: argparse.Namespace) -> dict:
    text = read_input(args.file)
    if not text.strip():
        return {"ok": False, "error": "empty_input"}

    h = content_hash(text)
    word_spans = tokenize_with_spans(text)
    words = [w for w, _, _ in word_spans]
    shingles = shingle_hashes(words)

    con = db()
    cur = con.cursor()

    exact = cur.execute(
        "SELECT id, title, source, added_at FROM texts WHERE content_hash = ?", (h,)
    ).fetchone()

    result: dict = {
        "ok": True,
        "input": {
            "word_count": len(words),
            "shingle_count": len(shingles),
            "content_hash": h,
        },
        "exact_match": None,
        "matches": [],
        "overall": {},
    }

    if exact:
        result["exact_match"] = {
            "id": exact[0],
            "title": exact[1],
            "source": exact[2],
            "added_at": exact[3],
        }

    if not shingles:
        result["overall"] = {
            "max_jaccard": 0.0,
            "max_coverage": 1.0 if exact else 0.0,
            "verdict": "duplicate" if exact else "too_short_to_compare",
        }
        con.close()
        return result

    placeholders = ",".join("?" * len(shingles))
    rows = cur.execute(
        f"""SELECT text_id, shingle_hash, position
            FROM shingles
            WHERE shingle_hash IN ({placeholders})""",
        shingles,
    ).fetchall()

    input_shingle_positions: dict[str, list[int]] = {}
    for pos, sh in enumerate(shingles):
        input_shingle_positions.setdefault(sh, []).append(pos)

    matched_by_text: dict[int, dict] = {}
    for text_id, sh, pos_in_base in rows:
        entry = matched_by_text.setdefault(
            text_id,
            {"shared_hashes": set(), "input_positions": set(), "base_positions": []},
        )
        entry["shared_hashes"].add(sh)
        for input_pos in input_shingle_positions.get(sh, []):
            entry["input_positions"].add(input_pos)
        entry["base_positions"].append(pos_in_base)

    matches = []
    input_shingle_set = set(shingles)
    all_matched_input_positions: set[int] = set()
    position_to_text_ids: dict[int, set[int]] = {}

    for text_id, data in matched_by_text.items():
        meta = cur.execute(
            "SELECT title, source, tags, added_at, shingle_count FROM texts WHERE id = ?",
            (text_id,),
        ).fetchone()
        if not meta:
            continue
        title, source, tags, added_at, base_shingle_count = meta
        shared = len(data["shared_hashes"])
        union = len(input_shingle_set | data["shared_hashes"]) + (
            base_shingle_count - len(data["shared_hashes"])
        )
        jaccard = shared / union if union else 0.0
        coverage_input = shared / len(input_shingle_set) if input_shingle_set else 0.0
        coverage_base = shared / base_shingle_count if base_shingle_count else 0.0

        per_match_spans = merge_shingle_positions(sorted(data["input_positions"]))
        per_match_fragments = spans_to_original_fragments(text, word_spans, per_match_spans)

        for pos in data["input_positions"]:
            all_matched_input_positions.add(pos)
            position_to_text_ids.setdefault(pos, set()).add(text_id)

        matches.append(
            {
                "text_id": text_id,
                "title": title,
                "source": source,
                "tags": tags,
                "added_at": added_at,
                "shared_shingles": shared,
                "jaccard": round(jaccard, 4),
                "coverage_input": round(coverage_input, 4),
                "coverage_base": round(coverage_base, 4),
                "matched_fragments": per_match_fragments,
            }
        )

    matches.sort(key=lambda m: m["coverage_input"], reverse=True)
    top_matches = matches[: args.top]

    max_coverage = max((m["coverage_input"] for m in matches), default=0.0)
    max_jaccard = max((m["jaccard"] for m in matches), default=0.0)

    union_spans = merge_shingle_positions(sorted(all_matched_input_positions))
    rewrite_targets = spans_to_original_fragments(text, word_spans, union_spans)
    title_lookup = {m["text_id"]: m["title"] for m in matches}
    for fragment, (word_start, word_end) in zip(rewrite_targets, sorted(union_spans, key=lambda s: -(s[1] - s[0]))):
        matched_text_ids: set[int] = set()
        for pos in range(word_start, word_end - SHINGLE_N + 1):
            if pos in position_to_text_ids:
                matched_text_ids |= position_to_text_ids[pos]
        fragment["matched_in"] = [
            {"text_id": tid, "title": title_lookup.get(tid)} for tid in sorted(matched_text_ids)
        ]

    if exact:
        verdict = "duplicate"
    elif max_coverage >= 0.95:
        verdict = "duplicate"
    elif max_coverage >= 0.30:
        verdict = "highly_similar"
    elif max_coverage >= 0.10:
        verdict = "partially_similar"
    else:
        verdict = "mostly_unique"

    matched_word_count = sum(f["word_count"] for f in rewrite_targets)
    pct_text_to_rewrite = (
        round(matched_word_count / len(words) * 100, 1) if words else 0.0
    )

    result["matches"] = top_matches
    result["rewrite_targets"] = rewrite_targets
    result["overall"] = {
        "max_jaccard": round(max_jaccard, 4),
        "max_coverage": round(max_coverage, 4),
        "uniqueness_pct": round((1 - max_coverage) * 100, 1),
        "pct_text_to_rewrite": pct_text_to_rewrite,
        "verdict": verdict,
        "total_matched_texts": len(matches),
        "rewrite_fragment_count": len(rewrite_targets),
    }
    con.close()
    return result


def cmd_list(args: argparse.Namespace) -> dict:
    con = db()
    q = "SELECT id, title, source, tags, word_count, added_at FROM texts"
    conds, params = [], []
    if args.tag:
        conds.append("tags LIKE ?")
        params.append(f"%{args.tag}%")
    if args.source:
        conds.append("source = ?")
        params.append(args.source)
    if conds:
        q += " WHERE " + " AND ".join(conds)
    q += " ORDER BY id DESC LIMIT ?"
    params.append(args.limit)
    rows = con.execute(q, params).fetchall()
    con.close()
    return {
        "ok": True,
        "count": len(rows),
        "items": [
            {
                "id": r[0],
                "title": r[1],
                "source": r[2],
                "tags": r[3],
                "word_count": r[4],
                "added_at": r[5],
            }
            for r in rows
        ],
    }


def cmd_remove(args: argparse.Namespace) -> dict:
    con = db()
    cur = con.cursor()
    row = cur.execute("SELECT title FROM texts WHERE id = ?", (args.id,)).fetchone()
    if not row:
        con.close()
        return {"ok": False, "error": "not_found", "id": args.id}
    cur.execute("DELETE FROM texts WHERE id = ?", (args.id,))
    cur.execute("DELETE FROM shingles WHERE text_id = ?", (args.id,))
    con.commit()
    con.close()
    return {"ok": True, "removed_id": args.id, "title": row[0]}


def cmd_stats(_args: argparse.Namespace) -> dict:
    con = db()
    cur = con.cursor()
    text_count = cur.execute("SELECT COUNT(*) FROM texts").fetchone()[0]
    word_total = cur.execute("SELECT COALESCE(SUM(word_count), 0) FROM texts").fetchone()[0]
    shingle_total = cur.execute("SELECT COUNT(*) FROM shingles").fetchone()[0]
    sources = cur.execute(
        "SELECT source, COUNT(*) FROM texts GROUP BY source ORDER BY COUNT(*) DESC"
    ).fetchall()
    con.close()
    return {
        "ok": True,
        "db_path": str(DB_PATH),
        "texts": text_count,
        "total_words": word_total,
        "total_shingles": shingle_total,
        "by_source": [{"source": s or "(none)", "count": c} for s, c in sources],
    }


def main() -> int:
    parser = argparse.ArgumentParser(prog="uniq", description=__doc__)
    parser.add_argument("--pretty", action="store_true", help="Pretty-print JSON output")
    sub = parser.add_subparsers(dest="cmd", required=True)

    def _with_pretty(p: argparse.ArgumentParser) -> argparse.ArgumentParser:
        p.add_argument("--pretty", action="store_true", help="Pretty-print JSON output")
        return p

    p_add = _with_pretty(sub.add_parser("add", help="Add text to the base"))
    p_add.add_argument("--file", "-f", help="File path or '-' for stdin (default: stdin)")
    p_add.add_argument("--title", help="Short human-readable title")
    p_add.add_argument("--source", help="Source label (e.g. 'vc-draft', 'claude-output')")
    p_add.add_argument("--tags", help="Comma-separated tags")
    p_add.set_defaults(func=cmd_add)

    p_check = _with_pretty(sub.add_parser("check", help="Check text against the base"))
    p_check.add_argument("--file", "-f", help="File path or '-' for stdin (default: stdin)")
    p_check.add_argument("--top", type=int, default=5, help="Max matches to return (default 5)")
    p_check.set_defaults(func=cmd_check)

    p_list = _with_pretty(sub.add_parser("list", help="List texts in the base"))
    p_list.add_argument("--tag", help="Filter by tag (substring match)")
    p_list.add_argument("--source", help="Filter by exact source")
    p_list.add_argument("--limit", type=int, default=50)
    p_list.set_defaults(func=cmd_list)

    p_rm = _with_pretty(sub.add_parser("remove", help="Remove a text by id"))
    p_rm.add_argument("id", type=int)
    p_rm.set_defaults(func=cmd_remove)

    p_stats = _with_pretty(sub.add_parser("stats", help="DB stats"))
    p_stats.set_defaults(func=cmd_stats)

    args = parser.parse_args()
    result = args.func(args)
    indent = 2 if args.pretty else None
    print(json.dumps(result, ensure_ascii=False, indent=indent))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
