#!/usr/bin/env python3
"""LitScout V0.1 · SQLite layer — exactly two tables: papers, edges.

Design rules (frozen for V0.1):
  * One SQLite file per workspace: ``lit_graph.sqlite``.
  * ``papers`` is keyed by the OpenAlex Work ID (``W123``); ``doi`` is a
    normalized unique secondary key so the same paper is never stored twice.
  * ``edges`` stores directed citation edges ``src -> dst`` meaning
    "src cites dst" (i.e. dst is in src's reference list).
  * Status vocabulary: PENDING / DEFERRED / CONFIRMED / REJECTED.
    DEFERRED is never deleted — it keeps a review opportunity.
  * No other tables. Run bookkeeping lives in run.json / events.jsonl.

The module is intentionally dependency-free (stdlib sqlite3 only) so that
handoff.py and tests can use it without PyAlex / sklearn installed.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

DB_NAME = "lit_graph.sqlite"

STATUSES = ("PENDING", "DEFERRED", "CONFIRMED", "REJECTED")

SCHEMA = """
CREATE TABLE IF NOT EXISTS papers (
    id TEXT PRIMARY KEY,
    doi TEXT UNIQUE,
    title TEXT NOT NULL,
    abstract TEXT,
    year INTEGER,
    cited_by_count INTEGER,
    status TEXT DEFAULT 'PENDING',
    score REAL,
    is_review INTEGER DEFAULT 0,
    depth INTEGER DEFAULT 0,
    expanded INTEGER DEFAULT 0,
    reason TEXT
);

CREATE TABLE IF NOT EXISTS edges (
    src TEXT NOT NULL,
    dst TEXT NOT NULL,
    PRIMARY KEY (src, dst)
);

CREATE INDEX IF NOT EXISTS idx_papers_status ON papers(status);
CREATE INDEX IF NOT EXISTS idx_edges_dst ON edges(dst);
"""

_DOI_RE = re.compile(r"^10\.\d{4,9}/\S+$")
_ID_RE = re.compile(r"^(?:https?://(?:www\.)?openalex\.org/)?([Ww]\d+)$")
_DOI_PREFIX_RE = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/|doi:\s*)", re.I)


# --------------------------------------------------------------------------
# key normalization
# --------------------------------------------------------------------------

def normalize_doi(doi):
    """Canonical DOI form used for dedup: lowercase, no resolver prefix.

    Returns None for empty / malformed values so they never collide.
    """
    if not doi:
        return None
    s = str(doi).strip()
    s = _DOI_PREFIX_RE.sub("", s)
    s = s.strip().strip(".").strip()
    if not s:
        return None
    s = s.lower()
    return s if _DOI_RE.match(s) else None


def normalize_id(work_id):
    """OpenAlex Work ID -> short form ``W123`` (upper-case W)."""
    if not work_id:
        return None
    m = _ID_RE.match(str(work_id).strip())
    return "W" + m.group(1)[1:] if m else None


# --------------------------------------------------------------------------
# connection / schema
# --------------------------------------------------------------------------

def db_path(workspace):
    return Path(workspace) / DB_NAME


def connect(path, *, create=True):
    """Open (and by default create) the LitScout database."""
    path = Path(path)
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    if create:
        conn.executescript(SCHEMA)
        conn.commit()
    return conn


def init_db(path):
    conn = connect(path, create=True)
    return conn


# --------------------------------------------------------------------------
# papers
# --------------------------------------------------------------------------

def _coalesce_update(conn, pid, paper):
    """Fill in fields that are still missing on an existing row."""
    conn.execute(
        """UPDATE papers SET
               doi            = COALESCE(doi, ?),
               abstract       = CASE WHEN (abstract IS NULL OR abstract = '')
                                     THEN ? ELSE abstract END,
               title          = CASE WHEN (title IS NULL OR title = '')
                                     THEN ? ELSE title END,
               year           = COALESCE(year, ?),
               cited_by_count = CASE WHEN cited_by_count IS NULL
                                     THEN ? ELSE cited_by_count END
           WHERE id = ?""",
        (
            normalize_doi(paper.get("doi")),
            paper.get("abstract"),
            paper.get("title") or "",
            paper.get("year"),
            paper.get("cited_by_count"),
            pid,
        ),
    )


def upsert_paper(conn, paper, *, depth=None):
    """Insert a paper unless already present (by OpenAlex ID or DOI).

    Returns one of:
      ``inserted``     new row
      ``exists``       same OpenAlex ID already present (metadata topped up)
      ``merged_doi``   different OpenAlex ID but same DOI: kept the first row
      ``invalid``      no usable OpenAlex ID
    ``depth`` is only applied on insert (first discovery wins, min depth).
    """
    pid = normalize_id(paper.get("id"))
    if not pid:
        return "invalid"
    paper = dict(paper)
    paper["id"] = pid
    paper["doi"] = normalize_doi(paper.get("doi"))

    row = conn.execute("SELECT id FROM papers WHERE id = ?", (pid,)).fetchone()
    if row:
        _coalesce_update(conn, pid, paper)
        return "exists"

    if paper["doi"]:
        dup = conn.execute(
            "SELECT id, depth FROM papers WHERE doi = ?", (paper["doi"],)
        ).fetchone()
        if dup:
            _coalesce_update(conn, dup["id"], paper)
            return "merged_doi"

    title = (paper.get("title") or "").strip() or "(untitled)"
    try:
        conn.execute(
            """INSERT INTO papers
                   (id, doi, title, abstract, year, cited_by_count,
                    status, score, is_review, depth, expanded, reason)
               VALUES (?, ?, ?, ?, ?, ?, 'PENDING', NULL, ?, ?, 0, NULL)""",
            (
                pid,
                paper["doi"],
                title,
                paper.get("abstract") or None,
                paper.get("year"),
                paper.get("cited_by_count"),
                1 if paper.get("is_review") else 0,
                int(depth or 0),
            ),
        )
    except sqlite3.IntegrityError:  # racing duplicate DOI — treat as merge
        return "merged_doi"
    return "inserted"


def get_paper(conn, pid):
    pid = normalize_id(pid) or pid
    return conn.execute("SELECT * FROM papers WHERE id = ?", (pid,)).fetchone()


def get_by_doi(conn, doi):
    doi = normalize_doi(doi)
    if not doi:
        return None
    return conn.execute("SELECT * FROM papers WHERE doi = ?", (doi,)).fetchone()


def set_decision(conn, pid, status, *, score=None, reason=None):
    """Record the screening outcome for one paper."""
    if status not in STATUSES:
        raise ValueError(f"unknown status: {status}")
    pid = normalize_id(pid) or pid
    conn.execute(
        """UPDATE papers SET status = ?,
                             score  = COALESCE(?, score),
                             reason = COALESCE(?, reason)
           WHERE id = ?""",
        (status, score, reason, pid),
    )


def set_score(conn, pid, score):
    conn.execute("UPDATE papers SET score = ? WHERE id = ?",
                 (float(score), normalize_id(pid) or pid))


def set_expanded(conn, pid, value=1):
    conn.execute("UPDATE papers SET expanded = ? WHERE id = ?",
                 (int(value), normalize_id(pid) or pid))


def set_depth(conn, pid, depth):
    conn.execute("UPDATE papers SET depth = ? WHERE id = ?",
                 (int(depth), normalize_id(pid) or pid))


def iter_papers(conn, *, status=None, unscreened=False, order="score DESC"):
    sql = "SELECT * FROM papers"
    args = ()
    if status:
        sql += " WHERE status = ?"
        args = (status,)
    elif unscreened:
        sql += " WHERE status = 'PENDING'"
    sql += f" ORDER BY {order}"
    return conn.execute(sql, args).fetchall()


def count_by_status(conn):
    rows = conn.execute(
        "SELECT status, COUNT(*) AS n FROM papers GROUP BY status"
    ).fetchall()
    counts = {s: 0 for s in STATUSES}
    counts.update({r["status"]: r["n"] for r in rows})
    counts["TOTAL"] = conn.execute("SELECT COUNT(*) FROM papers").fetchone()[0]
    return counts


def confirmed(conn, *, with_doi_only=False):
    sql = "SELECT * FROM papers WHERE status = 'CONFIRMED'"
    if with_doi_only:
        sql += " AND doi IS NOT NULL"
    sql += " ORDER BY score DESC"
    return conn.execute(sql).fetchall()


# --------------------------------------------------------------------------
# citation edges
# --------------------------------------------------------------------------

def add_edge(conn, src, dst):
    src = normalize_id(src) or src
    dst = normalize_id(dst) or dst
    if not src or not dst or src == dst:
        return False
    cur = conn.execute(
        "INSERT OR IGNORE INTO edges (src, dst) VALUES (?, ?)", (src, dst)
    )
    return cur.rowcount > 0


def add_edges(conn, pairs):
    """Bulk insert; pairs is an iterable of (src, dst). Returns new-row count."""
    rows = []
    for src, dst in pairs:
        src = normalize_id(src) or src
        dst = normalize_id(dst) or dst
        if src and dst and src != dst:
            rows.append((src, dst))
    if not rows:
        return 0
    before = conn.total_changes
    conn.executemany(
        "INSERT OR IGNORE INTO edges (src, dst) VALUES (?, ?)", rows
    )
    return conn.total_changes - before


def references_of(conn, pid):
    """Papers that ``pid`` cites (backward snowballing)."""
    pid = normalize_id(pid) or pid
    return [r["dst"] for r in conn.execute(
        "SELECT dst FROM edges WHERE src = ?", (pid,))]


def citations_of(conn, pid):
    """Papers citing ``pid`` (forward snowballing)."""
    pid = normalize_id(pid) or pid
    return [r["src"] for r in conn.execute(
        "SELECT src FROM edges WHERE dst = ?", (pid,))]


def citation_links(conn, anchors):
    """Map paper id -> number of citation edges connecting it to ``anchors``.

    Counts both directions (references and citations) so an unexpanded
    candidate still gets credit for pointing at a confirmed core paper.
    """
    anchors = [normalize_id(a) or a for a in anchors if a]
    if not anchors:
        return {}
    marks = ",".join("?" * len(anchors))
    counts = {}
    for sql in (
        f"SELECT src AS pid, COUNT(*) AS n FROM edges "
        f"WHERE dst IN ({marks}) GROUP BY src",
        f"SELECT dst AS pid, COUNT(*) AS n FROM edges "
        f"WHERE src IN ({marks}) GROUP BY dst",
    ):
        for row in conn.execute(sql, anchors):
            counts[row["pid"]] = counts.get(row["pid"], 0) + row["n"]
    return counts


def unexpanded_confirmed(conn, *, max_depth=None):
    sql = "SELECT * FROM papers WHERE status = 'CONFIRMED' AND expanded = 0"
    args = ()
    if max_depth is not None:
        sql += " AND depth < ?"
        args = (int(max_depth),)
    return conn.execute(sql + " ORDER BY depth ASC, score DESC", args).fetchall()


def stats(conn):
    counts = count_by_status(conn)
    edges = conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
    return {"papers": counts, "edges": edges}


# --------------------------------------------------------------------------
# CLI (inspection helper)
# --------------------------------------------------------------------------

def main(argv=None):
    import argparse
    import json

    ap = argparse.ArgumentParser(description="Inspect a LitScout database")
    ap.add_argument("--workspace", default=".", help="workspace dir")
    ap.add_argument("--db", default=None, help="explicit db path")
    ap.add_argument("--status", default=None, help="list papers with status")
    ap.add_argument("--limit", type=int, default=20)
    args = ap.parse_args(argv)

    path = Path(args.db) if args.db else db_path(args.workspace)
    if not path.exists():
        raise SystemExit(f"no database at {path}")
    conn = connect(path, create=False)
    print(json.dumps(stats(conn), indent=2))
    if args.status:
        for row in iter_papers(conn, status=args.status)[: args.limit]:
            print(f"{row['id']}\t{row['status']}\t{row['score']}\t"
                  f"{row['doi']}\t{row['title'][:90]}")


if __name__ == "__main__":
    main()
