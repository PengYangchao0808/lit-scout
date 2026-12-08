#!/usr/bin/env python3
"""LitScout V0.2 · SQLite layer — exactly two tables: papers, edges.

Design rules (frozen for V0.1/V0.2):
  * One SQLite file per workspace: ``lit_graph.sqlite``.
  * ``papers`` is keyed by the OpenAlex Work ID (``W123``); ``doi`` is a
    normalized unique secondary key so the same paper is never stored twice.
  * ``edges`` stores directed citation edges ``src -> dst`` meaning
    "src cites dst" (i.e. dst is in src's reference list).
  * Legacy status vocabulary (V0.1): PENDING / DEFERRED / CONFIRMED / REJECTED.
  * V0.2 screening vocabulary lives in ``label`` / ``evidence_level`` columns:
    DIRECT / REVIEW / SUPPORTING / EXCLUDE / UNCERTAIN and E0..E4.
    Old CONFIRMED rows keep ``label = NULL`` until DSH re-screens them — no
    automatic CONFIRMED→DIRECT migration is allowed.
  * All label/evidence changes and full-text upgrades are appended to
    ``events.jsonl`` by the CLI layer (this module only stores the current row).
  * No other tables. Run bookkeeping lives in run.json / events.jsonl.

The module is intentionally dependency-free (stdlib sqlite3 only) so that
fetch/read/digest modules and tests can use it without PyAlex / sklearn.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from pathlib import Path

DB_NAME = "lit_graph.sqlite"

STATUSES = ("PENDING", "DEFERRED", "CONFIRMED", "REJECTED")

# V0.2 screening contract (see schemas/screening.schema.json)
LABELS = ("DIRECT", "REVIEW", "SUPPORTING", "EXCLUDE", "UNCERTAIN")
EVIDENCE_LEVELS = ("E0", "E1", "E2", "E3", "E4")
EVIDENCE_RANK = {level: rank for rank, level in enumerate(EVIDENCE_LEVELS)}

# Columns added in V0.2. Keep in sync with ``_migrate`` below.
V02_COLUMNS = (
    ("label", "TEXT"),
    ("evidence_level", "TEXT"),
    ("evidence_quote", "TEXT"),
    ("screened_at", "TEXT"),
    ("screened_by", "TEXT"),
    ("full_text", "INTEGER DEFAULT 0"),
    ("archive_path", "TEXT"),
    ("digest_path", "TEXT"),
    ("priority", "REAL"),
    ("co_citation", "INTEGER DEFAULT 0"),
    ("title_only", "INTEGER DEFAULT 0"),
    ("flags", "TEXT"),
)

# Columns added in V0.3: discovery provenance + full-text acquisition state.
# Acquisition is deliberately decoupled from screening: a DIRECT/REVIEW paper
# whose PDF cannot be downloaded keeps its label and stays useful for citation
# chasing; only ``acq_status`` changes.
V03_COLUMNS = (
    ("source", "TEXT"),        # discovery provenance: openalex / dsh_web / ...
    ("source_url", "TEXT"),    # page or API URL the lead came from
    ("acq_status", "TEXT"),    # NULL = never requested; PENDING/ACQUIRED/FAILED
    ("acq_detail", "TEXT"),
    ("acq_at", "TEXT"),
)

ACQ_STATUSES = ("PENDING", "ACQUIRED", "FAILED")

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
    reason TEXT,
    label TEXT,
    evidence_level TEXT,
    evidence_quote TEXT,
    screened_at TEXT,
    screened_by TEXT,
    full_text INTEGER DEFAULT 0,
    archive_path TEXT,
    digest_path TEXT,
    priority REAL,
    co_citation INTEGER DEFAULT 0,
    title_only INTEGER DEFAULT 0,
    flags TEXT,
    source TEXT,
    source_url TEXT,
    acq_status TEXT,
    acq_detail TEXT,
    acq_at TEXT
);

CREATE TABLE IF NOT EXISTS edges (
    src TEXT NOT NULL,
    dst TEXT NOT NULL,
    PRIMARY KEY (src, dst)
);

CREATE INDEX IF NOT EXISTS idx_papers_status ON papers(status);
CREATE INDEX IF NOT EXISTS idx_papers_label ON papers(label);
CREATE INDEX IF NOT EXISTS idx_papers_acq ON papers(acq_status);
CREATE INDEX IF NOT EXISTS idx_edges_dst ON edges(dst);
"""


def _migrate(conn):
    """Idempotent V0.1 → V0.2 column migration (no new tables)."""
    tables = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "papers" not in tables:
        return
    existing = {row[1] for row in conn.execute("PRAGMA table_info(papers)")}
    for column, ddl in V02_COLUMNS + V03_COLUMNS:
        if column not in existing:
            conn.execute(f"ALTER TABLE papers ADD COLUMN {column} {ddl}")
    conn.commit()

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


def resolve_paper_id(value):
    """Accept both OpenAlex ids and V0.3 synthetic lead ids.

    Web leads are stored as ``DOI:10.…`` or ``LEAD-…``; screening/digest code
    must be able to address them exactly like ``W…`` rows.
    """
    if value is None:
        return None
    raw = str(value).strip()
    if not raw:
        return None
    return normalize_id(raw) or raw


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
        _migrate(conn)          # add V0.2 columns before the index DDL runs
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


def _fill_provenance(conn, pid, source=None, source_url=None):
    if not source and not source_url:
        return
    conn.execute(
        """UPDATE papers SET source = COALESCE(source, ?),
               source_url = COALESCE(source_url, ?)
           WHERE id = ?""", (source, source_url, pid))


def lead_id(*, doi=None, openalex_id=None, title="", year=None):
    """Stable paper id for leads that have no OpenAlex Work ID.

    Prefers the DOI (``DOI:10.1021/...``) and falls back to a short content
    hash so the same title+year never creates two rows.
    """
    pid = normalize_id(openalex_id)
    if pid:
        return pid
    doi = normalize_doi(doi)
    if doi:
        return "DOI:" + doi
    digest = hashlib.sha1(
        f"{(title or '').strip().lower()}|{year or ''}".encode("utf-8")
    ).hexdigest()
    return "LEAD-" + digest[:12]


def upsert_lead(conn, lead, *, source="dsh_web", source_url=None):
    """Insert or de-duplicate a paper discovered through DSH native search.

    ``upsert_paper`` requires an OpenAlex Work ID; DSH web leads often only
    carry a DOI (or just title+year). Identity order: OpenAlex ID -> DOI ->
    stable synthetic id. Returns ``(paper_id, action)`` with action in
    ``inserted`` / ``exists`` / ``merged_doi`` / ``invalid``.
    """
    title = (lead.get("title") or "").strip()
    if not title:
        return None, "invalid"
    doi = normalize_doi(lead.get("doi"))
    source_url = source_url or lead.get("source_url") or lead.get("url")
    pid = normalize_id(lead.get("openalex_id") or lead.get("id"))

    if pid:
        action = upsert_paper(conn, {
            "id": pid, "doi": doi, "title": title,
            "abstract": lead.get("abstract"), "year": lead.get("year"),
            "cited_by_count": lead.get("cited_by_count"),
            "is_review": lead.get("is_review"),
        }, depth=lead.get("depth"))
        if action != "invalid":
            _fill_provenance(conn, pid, source, source_url)
            return pid, action
        pid = None

    if doi:
        dup = get_by_doi(conn, doi)
        if dup is not None:
            _coalesce_update(conn, dup["id"], {
                "doi": doi, "abstract": lead.get("abstract"), "title": title,
                "year": lead.get("year"),
                "cited_by_count": lead.get("cited_by_count")})
            _fill_provenance(conn, dup["id"], source, source_url)
            return dup["id"], "merged_doi"

    pid = lead_id(doi=doi, title=title, year=lead.get("year"))
    row = get_paper(conn, pid)
    if row is not None:
        _coalesce_update(conn, pid, {
            "doi": doi, "abstract": lead.get("abstract"), "title": title,
            "year": lead.get("year"),
            "cited_by_count": lead.get("cited_by_count")})
        _fill_provenance(conn, pid, source, source_url)
        return pid, "exists"

    try:
        conn.execute(
            """INSERT INTO papers
                   (id, doi, title, abstract, year, cited_by_count, status,
                    is_review, depth, expanded, source, source_url, acq_status)
               VALUES (?, ?, ?, ?, ?, ?, 'PENDING', ?, ?, 0, ?, ?, 'PENDING')""",
            (pid, doi, title, lead.get("abstract") or None, lead.get("year"),
             lead.get("cited_by_count"), 1 if lead.get("is_review") else 0,
             int(lead.get("depth") or 0), source, source_url))
    except sqlite3.IntegrityError:  # racing duplicate DOI — treat as merge
        row = get_by_doi(conn, doi) if doi else None
        if row is not None:
            return row["id"], "merged_doi"
        return pid, "exists"
    return pid, "inserted"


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
# V0.2 screening / evidence / archive state
# --------------------------------------------------------------------------

LEGACY_STATUS_FOR_LABEL = {
    "DIRECT": "CONFIRMED",
    "REVIEW": "CONFIRMED",
    "SUPPORTING": "REJECTED",
    "EXCLUDE": "REJECTED",
    "UNCERTAIN": "DEFERRED",
}


def validate_label(label, evidence_level=None):
    if label not in LABELS:
        raise ValueError(f"invalid label {label!r}; allowed {LABELS}")
    if evidence_level is not None and evidence_level not in EVIDENCE_LEVELS:
        raise ValueError(
            f"invalid evidence_level {evidence_level!r}; allowed {EVIDENCE_LEVELS}")
    return True


def screening_state(conn, pid):
    row = get_paper(conn, pid)
    if not row:
        return None
    return {
        "id": row["id"],
        "label": row["label"],
        "evidence_level": row["evidence_level"],
        "evidence_quote": row["evidence_quote"],
        "screened_at": row["screened_at"],
        "screened_by": row["screened_by"],
        "status": row["status"],
    }


def set_screening(conn, pid, *, label, evidence_level, reason=None, quote=None,
                  screened_by="dsh", sync_legacy_status=True):
    """Write a V0.2 judgement; returns previous state for audit/events.

    Old CONFIRMED rows are untouched unless the caller explicitly re-screens
    them (no automatic migration).
    """
    validate_label(label, evidence_level)
    pid = normalize_id(pid) or pid
    row = get_paper(conn, pid)
    if row is None:
        raise KeyError(f"unknown paper id: {pid}")
    previous = {"label": row["label"],
                "evidence_level": row["evidence_level"],
                "status": row["status"]}
    status = LEGACY_STATUS_FOR_LABEL[label] if sync_legacy_status else None
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    conn.execute(
        """UPDATE papers SET label = ?, evidence_level = ?, evidence_quote = ?,
               screened_at = ?, screened_by = ?, reason = COALESCE(?, reason),
               status = COALESCE(?, status)
           WHERE id = ?""",
        (label, evidence_level, quote, now, screened_by, reason, status, pid))
    return previous


def set_priority(conn, pid, *, priority=None, co_citation=None,
                 title_only=None, flags=None):
    pid = normalize_id(pid) or pid
    conn.execute(
        """UPDATE papers SET
               priority = COALESCE(?, priority),
               co_citation = COALESCE(?, co_citation),
               title_only = COALESCE(?, title_only),
               flags = COALESCE(?, flags)
           WHERE id = ?""",
        (priority, co_citation, title_only, flags, pid))


def set_archive(conn, pid, *, archive_path=None, full_text=None,
                digest_path=None):
    pid = normalize_id(pid) or pid
    conn.execute(
        """UPDATE papers SET
               archive_path = COALESCE(?, archive_path),
               full_text = COALESCE(?, full_text),
               digest_path = COALESCE(?, digest_path)
           WHERE id = ?""",
        (archive_path, full_text, digest_path, pid))


def set_acquisition(conn, pid, status, detail=None):
    """Record full-text acquisition state (label/evidence are untouched).

    Decoupled on purpose: a high-value paper whose PDF cannot be obtained
    stays DIRECT/REVIEW and keeps working for citation chasing.
    """
    if status not in ACQ_STATUSES:
        raise ValueError(
            f"unknown acquisition status: {status}; allowed {ACQ_STATUSES}")
    pid = normalize_id(pid) or pid
    row = get_paper(conn, pid)
    if row is None:
        raise KeyError(f"unknown paper id: {pid}")
    previous = {"acq_status": row["acq_status"],
                "acq_detail": row["acq_detail"]}
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    conn.execute(
        """UPDATE papers SET acq_status = ?, acq_detail = ?, acq_at = ?
           WHERE id = ?""", (status, detail, now, pid))
    return previous


def iter_acq_queue(conn, labels=("DIRECT", "REVIEW"), *, limit=None,
                   include_failed=False):
    """Papers whose full text is still wanted (screening state untouched)."""
    labels = tuple(labels)
    marks = ",".join("?" * len(labels))
    status_sql = ("acq_status = 'FAILED'" if include_failed
                  else "(acq_status IS NULL OR acq_status = 'PENDING')")
    sql = (f"SELECT * FROM papers WHERE label IN ({marks}) AND doi IS NOT NULL "
           f"AND COALESCE(full_text, 0) = 0 AND {status_sql} "
           "ORDER BY priority DESC, score DESC")
    args = list(labels)
    if limit:
        sql += " LIMIT ?"
        args.append(int(limit))
    return conn.execute(sql, args).fetchall()


def count_acq(conn):
    rows = conn.execute(
        "SELECT CASE WHEN COALESCE(full_text, 0) = 1 THEN 'ACQUIRED' "
        "ELSE COALESCE(acq_status, 'NEVER_REQUESTED') END AS s, "
        "COUNT(*) AS n FROM papers GROUP BY s").fetchall()
    counts = {status: 0 for status in ACQ_STATUSES}
    counts["NEVER_REQUESTED"] = 0
    for row in rows:
        counts[row["s"]] = row["n"]
    counts["TOTAL"] = conn.execute("SELECT COUNT(*) FROM papers").fetchone()[0]
    return counts


def count_by_label(conn):
    rows = conn.execute(
        "SELECT label, COUNT(*) AS n FROM papers GROUP BY label").fetchall()
    counts = {label: 0 for label in LABELS}
    counts["UNLABELED"] = 0
    for row in rows:
        counts[row["label"] or "UNLABELED"] = row["n"]
    counts["TOTAL"] = conn.execute("SELECT COUNT(*) FROM papers").fetchone()[0]
    return counts


def iter_unlabeled(conn, limit=None, order="priority DESC, score DESC"):
    sql = ("SELECT * FROM papers WHERE label IS NULL "
           f"ORDER BY {order}")
    if limit:
        sql += f" LIMIT {int(limit)}"
    return conn.execute(sql).fetchall()


def iter_labeled(conn, labels=None, *, order="priority DESC, score DESC",
                 limit=None):
    labels = tuple(labels or LABELS)
    marks = ",".join("?" * len(labels))
    sql = (f"SELECT * FROM papers WHERE label IN ({marks}) "
           f"ORDER BY {order}")
    args = list(labels)
    if limit:
        sql += f" LIMIT {int(limit)}"
    return conn.execute(sql, args).fetchall()


def evidence_rank(level):
    return EVIDENCE_RANK.get(level, -1)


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
