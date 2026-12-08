#!/usr/bin/env python3
"""LitScout V0.2 · Phase 1 SCREENING — ranking, batches, contract validation.

This module owns the deterministic part of Phase 1 and the V0.2 screening
contract (``schemas/screening.schema.json``):

  rank_candidates()     TF-IDF + local co-citation ranking of unlabeled rows
  next_batch()          emit the next ``label IS NULL`` batch for DSH screening
  load_batch()          read a batch file emitted by :func:`next_batch`
  validate_screening()  JSON-Schema + semantic checks (duplicate/quote/archive)
  apply_screening()     write 5-class judgements into the DB + audit events
  batch_screen()        optional offline L1 LLM batch screener (bulk backfill)

Hard rules (frozen for V0.2):
  * Only ``papers.label IS NULL`` rows are ranked, batched or judged.
  * A legacy V0.1 CONFIRMED row keeps ``label = NULL`` until it is explicitly
    re-screened; nothing here migrates ``status`` -> ``label`` on its own.
  * Nothing is ever deleted: generic software/method noise is flagged and
    down-weighted, never dropped.
  * A DIRECT/REVIEW judgement at E1-E3 must carry a quote that is locatable
    in the inspected text (title+abstract for E1, archive ``text.txt`` for
    E2/E3).  E0 needs no quote; E4 is allowed a manual (human) attestation.
  * The module never opens a network connection on import.  ``batch_screen``
    takes an injected LLM client (or lazily builds ``expand.LLMClient``) and
    is *not* part of the DSH online flow — it exists for >1000-paper backfills
    and SYNERGY benchmarks only.

State files (inside ``--workspace``):
  batches/<batch_id>.json   one selection batch waiting for judgements
  events.jsonl              append-only audit log (batch_created, label_set)

The tokenizer is kept local (same rules as ``search_loop._tokens``) so this
module has no dependency on the CLI/LLM modules.  Only ``batch_screen``
imports ``expand`` / ``search_loop`` and it does so lazily.
"""

from __future__ import annotations

import json
import math
import os
import re
import secrets
import sqlite3
import string
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

import db

# --------------------------------------------------------------------------
# contract constants
# --------------------------------------------------------------------------

SCREENING_SCHEMA = "litscout/screening/1"
BATCH_SCHEMA = "litscout/batch/1"
EVENTS_FILE = "events.jsonl"
BATCHES_DIR = "batches"

SCHEMA_PATH = (Path(__file__).resolve().parents[1]
               / "schemas" / "screening.schema.json")

# DIRECT/REVIEW claims must be substantiated by a verbatim quote at E1-E3.
QUOTE_REQUIRED_LABELS = ("DIRECT", "REVIEW")
QUOTE_LEVELS = ("E1", "E2", "E3")
FULLTEXT_LEVELS = ("E2", "E3")
#: Screening rubric §7: an E1 quote shorter than this is not evidence.
MIN_QUOTE_CHARS = 8

# Generic software / database / benchmark noise.  Such a paper can still be
# SUPPORTING (methods) but is never evidence for the chemistry claim; we flag
# it and down-weight it.  It is *not* removed from the candidate pool.
GENERIC_MULTIPLIER = 0.6
_GENERIC_PATTERNS = (
    r"software", r"toolkits?", r"tools?", r"packages?", r"librar(?:y|ies)",
    r"databases?", r"datasets?", r"benchmarks?", r"protocols?",
    r"servers?", r"web\s*servers?", r"webservers?", r"pipelines?",
    r"platforms?", r"workflows?", r"apis?", r"guis?",
)
GENERIC_TERM_RE = re.compile(
    r"\b(?:" + "|".join(_GENERIC_PATTERNS) + r")\b", re.I)

# Same stopword list as search_loop.STOPWORDS (kept local on purpose).
_STOPWORDS = {
    "a", "an", "the", "of", "in", "on", "to", "for", "and", "or", "by",
    "from", "with", "via", "as", "at", "is", "are", "be", "using", "use",
    "new", "novel", "toward", "towards", "into", "under", "between",
}
_TOKEN_RE = re.compile(r"[a-z0-9]+")
_WORD_SPLIT_RE = re.compile(r"[^\w]+", re.UNICODE)
_BATCH_ID_RE = re.compile(r"^B[0-9A-Za-z._-]+$")

_SCHEMA_CACHE: dict[str, dict] = {}

__all__ = [
    "SCREENING_SCHEMA",
    "BATCH_SCHEMA",
    "MIN_QUOTE_CHARS",
    "rank_candidates",
    "next_batch",
    "load_batch",
    "validate_screening",
    "apply_screening",
    "batch_screen",
    "load_screening_schema",
    "locate_quote",
    "normalize_quote_text",
    "generic_flags",
]


# --------------------------------------------------------------------------
# small utilities
# --------------------------------------------------------------------------

def now_iso():
    """ISO-8601 UTC timestamp with second precision."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _atomic_write(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def append_event(workspace, event):
    """Append one JSONL audit record (same shape as ``search_loop`` events)."""
    payload = {"ts": now_iso(), **event}
    path = Path(workspace) / EVENTS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False) + "\n")


def _tokens(text):
    return [t for t in _TOKEN_RE.findall((text or "").lower())
            if t not in _STOPWORDS]


def _document(title, abstract):
    """Title + abstract (title only when the abstract is missing)."""
    return ((title or "").strip() + " " + (abstract or "").strip()).strip()


def normalize_quote_text(text):
    """Case/punctuation/whitespace-insensitive form used to locate a quote.

    ``1,3-dipolar`` and ``1,3 dipolar`` normalise to the same token stream and
    the NFKC pass folds ligatures/full-width characters.  Unicode letters
    (e.g. ``α`` or Chinese characters) are preserved, so a quote in a
    non-Latin title can still be located.
    """
    if not text:
        return ""
    text = unicodedata.normalize("NFKC", str(text)).lower()
    text = _WORD_SPLIT_RE.sub(" ", text)
    return " ".join(text.split())


def locate_quote(quote, source):
    """True when ``quote`` occurs in ``source`` after normalization."""
    normalized = normalize_quote_text(quote)
    if not normalized:
        return False
    return normalized in normalize_quote_text(source)


def generic_flags(title, abstract):
    """Return the sorted generic-noise terms found in title/abstract."""
    haystack = (title or "") + " \n " + (abstract or "")
    return sorted({match.group(0).lower()
                   for match in GENERIC_TERM_RE.finditer(haystack)})


def parse_flags(raw):
    """DB ``flags`` TEXT (JSON) -> list for batch JSON; tolerant by design."""
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        return [value]
    return []


def _title_hit(title, query_terms):
    """Fraction of the best query's content tokens present in the title."""
    title_tokens = set(_tokens(title))
    if not title_tokens or not query_terms:
        return 0.0
    best = 0.0
    for terms in query_terms:
        if not terms:
            continue
        best = max(best, len(terms & title_tokens) / float(len(terms)))
    return best


def _lexical_scores(conn, queries):
    """TF-IDF cosine of every paper's title+abstract to its best query."""
    if not queries:
        return {}
    try:  # sklearn is a hard requirement of the project; fail soft anyway.
        from sklearn.feature_extraction.text import TfidfVectorizer
        from sklearn.metrics.pairwise import cosine_similarity
    except ImportError:  # pragma: no cover - environment dependent
        return {}
    rows = conn.execute("SELECT id, title, abstract FROM papers").fetchall()
    if not rows:
        return {}
    corpus = [_document(row["title"], row["abstract"]) for row in rows]
    try:
        vectorizer = TfidfVectorizer(
            stop_words="english", ngram_range=(1, 2), sublinear_tf=True,
            min_df=1)
        matrix = vectorizer.fit_transform(corpus)
        query_matrix = vectorizer.transform(queries)
    except ValueError:  # e.g. empty vocabulary (only stopwords)
        return {}
    if not query_matrix.shape[1]:
        return {}
    sims = cosine_similarity(matrix, query_matrix)
    best = sims.max(axis=1)
    return {row["id"]: float(best[pos]) for pos, row in enumerate(rows)}


# --------------------------------------------------------------------------
# 1. ranking (local, deterministic; no network)
# --------------------------------------------------------------------------

def rank_candidates(conn, queries, *, cocite_weight=0.45,
                    lexical_weight=0.35, title_weight=0.20,
                    generic_penalty=True, anchors=None):
    """Score every ``label IS NULL`` candidate and persist priority state.

    priority = cocite_weight * log-normalised local co-citation
             + lexical_weight * TF-IDF(title+abstract, queries)
             + title_weight * title token hit
    with an extra multiplicative ``GENERIC_MULTIPLIER`` for generic
    software/method noise.  ``co_citation`` (raw bidirectional edge count to
    the anchors), ``title_only`` and ``flags`` (JSON array) are written too.

    ``anchors`` defaults to the DB rows labelled DIRECT/REVIEW.  An empty
    anchor set is a cold start: only the query corpus contributes.  Papers
    are never dropped; the caller decides by ``priority``.

    Returns a stats dict (including the top-ranked candidates).
    """
    queries = [str(q).strip() for q in (queries or []) if str(q or "").strip()]
    candidates = db.iter_unlabeled(conn)
    stats = {
        "candidates": len(candidates),
        "scored": 0,
        "anchors": 0,
        "cold_start": False,
        "queries": len(queries),
        "generic_flagged": 0,
        "title_only": 0,
        "co_cited": 0,
        "top": [],
    }
    if not candidates:
        return stats

    # ---- anchors / local co-citation -----------------------------------
    if anchors is None:
        anchor_ids = [row["id"] for row in conn.execute(
            "SELECT id FROM papers WHERE label IN ('DIRECT', 'REVIEW')")]
    else:
        anchor_ids = [a for a in (db.normalize_id(a) or str(a)
                                  for a in anchors if a)]
    anchor_ids = list(dict.fromkeys(anchor_ids))
    stats["anchors"] = len(anchor_ids)
    stats["cold_start"] = not anchor_ids

    links = db.citation_links(conn, anchor_ids) if anchor_ids else {}
    candidate_ids = [row["id"] for row in candidates]
    raw_links = {pid: int(links.get(pid, 0)) for pid in candidate_ids}
    max_links = max(raw_links.values()) if raw_links else 0

    # ---- lexical relevance ---------------------------------------------
    lexical = _lexical_scores(conn, queries)
    query_terms = [set(_tokens(query)) for query in queries]

    records = []
    for row in candidates:
        pid = row["id"]
        title = row["title"] or ""
        abstract = (row["abstract"] or "").strip()
        raw = raw_links.get(pid, 0)
        co_norm = (math.log1p(raw) / math.log1p(max_links)
                   if max_links > 0 else 0.0)
        title_hit = _title_hit(title, query_terms)
        priority = (cocite_weight * co_norm
                    + lexical_weight * lexical.get(pid, 0.0)
                    + title_weight * title_hit)
        flags = generic_flags(title, abstract)
        if generic_penalty and flags:
            priority *= GENERIC_MULTIPLIER
        records.append({
            "paper_id": pid,
            "title": title,
            "priority": round(priority, 6),
            "co_citation": raw,
            "title_only": 0 if abstract else 1,
            "flags": flags,
            "lexical": round(lexical.get(pid, 0.0), 6),
            "title_hit": round(title_hit, 6),
        })

    records.sort(key=lambda item: (-item["priority"], item["paper_id"]))
    for record in records:
        db.set_priority(
            conn, record["paper_id"],
            priority=record["priority"],
            co_citation=record["co_citation"],
            title_only=record["title_only"],
            flags=json.dumps(record["flags"], ensure_ascii=False),
        )
    conn.commit()

    stats.update({
        "scored": len(records),
        "generic_flagged": sum(1 for r in records if r["flags"]),
        "title_only": sum(1 for r in records if r["title_only"]),
        "co_cited": sum(1 for r in records if r["co_citation"] > 0),
        "top": records[:10],
    })
    return stats


# --------------------------------------------------------------------------
# 2. batch emission
# --------------------------------------------------------------------------

def _new_batch_id(batches_dir):
    """``B<UTCstamp>-<rand>``; unique against existing files (schema pattern)."""
    batches_dir = Path(batches_dir)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    alphabet = string.ascii_lowercase + string.digits
    for _ in range(32):
        token = "".join(secrets.choice(alphabet) for _ in range(6))
        batch_id = f"B{stamp}-{token}"
        if not (batches_dir / f"{batch_id}.json").exists():
            return batch_id
    raise RuntimeError("could not allocate a unique batch id")  # pragma: no cover


def _effective_title_only(row):
    """A missing abstract is authoritative even before ranking has run."""
    if not (row["abstract"] or "").strip():
        return 1
    return int(row["title_only"] or 0)


def _topic_queries(workspace):
    """Frozen topic queries (``topic.json``) used to bootstrap the ranking."""
    path = Path(workspace) / "topic.json"
    if not path.exists():
        return []
    try:
        topic = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(topic, dict):
        return []
    queries = [str(query) for query in (topic.get("queries") or [])
               if str(query or "").strip()]
    if topic.get("topic"):
        queries.append(str(topic["topic"]))
    return queries


def next_batch(conn, workspace, *, size=20, max_items=None,
               include_title_only=True, min_priority=None, rerank=None):
    """Emit the next batch of ``label IS NULL`` papers for semantic screening.

    Selection order is ``priority DESC, score DESC`` (``db.iter_unlabeled``).
    If any unlabeled row has no priority yet, the frozen ``topic.json``
    queries are used to bootstrap :func:`rank_candidates` first — SKILL.md
    makes ``next-batch`` responsible for the co-citation + text ordering, and
    this keeps the CLI usable even when nobody ran a separate rank step.
    There is deliberately no percentage cap (the V0.1 12% cut is gone);
    ``max_items`` is an explicit caller-supplied ceiling on the batch size.
    ``rerank=False`` disables the automatic bootstrap (e.g. for tests that
    control priorities by hand), ``rerank=True`` forces it.

    Writes ``<workspace>/batches/<batch_id>.json`` and appends
    ``events.jsonl {"type": "batch_created", ...}``; returns the dict.
    """
    workspace = Path(workspace)
    if rerank is None:
        rerank = any(row["priority"] is None for row in db.iter_unlabeled(conn))
    if rerank:
        rank_candidates(conn, _topic_queries(workspace))

    size = int(size)
    if size <= 0:
        raise ValueError(f"size must be positive, got {size!r}")
    if max_items is not None:
        max_items = int(max_items)
        if max_items < 0:
            raise ValueError(f"max_items must be >= 0, got {max_items!r}")
        size = min(size, max_items)
    min_priority = float(min_priority) if min_priority is not None else None

    items = []
    for row in db.iter_unlabeled(conn):
        title_only = _effective_title_only(row)
        if not include_title_only and title_only:
            continue
        if min_priority is not None:
            priority = row["priority"]
            if priority is None or float(priority) < min_priority:
                continue
        items.append({
            "paper_id": row["id"],
            "title": row["title"] or "",
            "abstract": row["abstract"],
            "title_only": title_only,
            "priority": (float(row["priority"])
                         if row["priority"] is not None else None),
            "co_citation": int(row["co_citation"] or 0),
            "flags": parse_flags(row["flags"]),
            # Batch evidence ceiling: DSH sees title+abstract only, so a batch
            # can never justify E2+ on its own.
            "evidence_ceiling": "E1",
        })
        if len(items) >= size:
            break

    batch_id = _new_batch_id(workspace / BATCHES_DIR)
    batch = {
        "schema": BATCH_SCHEMA,
        "batch_id": batch_id,
        "generated_at": now_iso(),
        "items": items,
    }
    path = workspace / BATCHES_DIR / f"{batch_id}.json"
    _atomic_write(path, json.dumps(batch, ensure_ascii=False, indent=2) + "\n")
    append_event(workspace, {
        "type": "batch_created",
        "batch_id": batch_id,
        "size": len(items),
        "paper_ids": [item["paper_id"] for item in items],
        "include_title_only": bool(include_title_only),
        "min_priority": min_priority,
    })
    return batch


def load_batch(workspace, batch_id):
    """Read a batch file emitted by :func:`next_batch`."""
    batch_id = str(batch_id or "").strip()
    if not _BATCH_ID_RE.match(batch_id):
        raise ValueError(f"invalid batch id: {batch_id!r}")
    path = Path(workspace) / BATCHES_DIR / f"{batch_id}.json"
    if not path.exists():
        raise FileNotFoundError(f"no batch {batch_id} in {Path(workspace) / BATCHES_DIR}")
    return json.loads(path.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------
# 3. validation (schema + semantics)
# --------------------------------------------------------------------------

def load_screening_schema(path=None):
    """Load (and cache) the frozen screening JSON Schema."""
    path = Path(path or SCHEMA_PATH)
    key = str(path)
    if key not in _SCHEMA_CACHE:
        _SCHEMA_CACHE[key] = json.loads(path.read_text(encoding="utf-8"))
    return _SCHEMA_CACHE[key]


def _error(code, message, *, path=None, paper_id=None):
    error = {"code": code, "message": message}
    if path is not None:
        error["path"] = path
    if paper_id is not None:
        error["paper_id"] = paper_id
    return error


def _schema_errors(payload, schema=None):
    """Validate against the frozen contract; returns a list of error dicts."""
    import jsonschema

    schema = schema or load_screening_schema()
    validator = jsonschema.Draft7Validator(schema)
    errors = []
    for error in sorted(validator.iter_errors(payload),
                        key=lambda item: tuple(str(part)
                                               for part in item.absolute_path)):
        dotted = ".".join(str(part) for part in error.absolute_path)
        errors.append(_error("schema",
                             f"{dotted or '<root>'}: {error.message}",
                             path=dotted or None))
    return errors


def _row_text(row):
    parts = [row["title"] or ""]
    if row["abstract"]:
        parts.append(row["abstract"])
    return " ".join(parts)


def _resolve_fulltext_path(row, archive_root):
    """Find the machine-readable full text for a paper row.

    Two layouts are supported:
      * the frozen archive layout: ``papers.archive_path`` -> ``text.txt``
        (written by ``fetch.py``; relative paths resolve against the
        workspace, i.e. ``archive_root.parent``);
      * the simple per-id layout ``<archive_root>/<paper_id>/text.txt``
        (handy for tests / manual bundles).
    Returns a ``Path`` when a readable file exists, else ``None``.
    """
    candidates = []
    root = Path(archive_root) if archive_root is not None else None
    if root is not None:
        candidates.append(root / row["id"] / "text.txt")
    try:
        stored = row["archive_path"]
    except (IndexError, KeyError):  # pragma: no cover - defensive
        stored = None
    if stored:
        stored_path = Path(stored)
        if stored_path.is_absolute():
            candidates.append(stored_path / "text.txt")
        else:
            if root is not None:
                candidates.append(root.parent / stored_path / "text.txt")
                candidates.append(root / stored_path / "text.txt")
            candidates.append(stored_path / "text.txt")
    for candidate in candidates:
        try:
            if candidate.is_file():
                return candidate
        except OSError:  # pragma: no cover - defensive
            continue
    return None


def _read_fulltext(row, archive_root):
    """(path string or None, text or None) for the paper's full text.

    An archive whose ``text.txt`` is missing, unreadable or empty (scanned PDF
    without a text layer) counts as *no* machine-readable full text.
    """
    path = _resolve_fulltext_path(row, archive_root)
    if path is None:
        return None, None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:  # pragma: no cover - defensive
        return str(path), None
    return str(path), (text if text.strip() else None)


def validate_screening(payload, conn, *, archive_root=None,
                       strict_quote=True):
    """Validate a ``litscout/screening/1`` payload against schema + DB state.

    Checks, in order:
      1. JSON Schema (``schemas/screening.schema.json``) — a schema error
         short-circuits semantic checks because field access is unsafe.
      2. ``paper_id`` exists in the DB and its ``label`` is still NULL
         (re-judging an already-labelled paper is rejected).
      3. No duplicate ``paper_id`` inside one payload.
      4. Quote presence: DIRECT/REVIEW at E1-E3 must carry a non-empty quote.
      5. Quote locatability (``strict_quote=True``): E1 -> title+abstract,
         E2/E3 -> archive ``text.txt`` (missing full text is an
         ``unavailable_fulltext`` error), E4 -> best effort, manual source
         exempt.  E0 never needs a quote.
      6. E2/E3 additionally require the archive full text to exist when
         ``strict_quote`` is on (the level claims machine-read text).

    Returns a list of error dicts ``{"code", "message", ...}``.
    """
    errors = _schema_errors(payload)
    if errors:
        return errors

    judgments = payload.get("judgments") or []
    seen = set()
    fulltext_cache: dict[str, tuple] = {}

    def fulltext(row):
        pid = row["id"]
        if pid not in fulltext_cache:
            fulltext_cache[pid] = _read_fulltext(row, archive_root)
        return fulltext_cache[pid]

    for index, judgment in enumerate(judgments):
        path = f"judgments[{index}]"
        paper_id = db.resolve_paper_id(judgment.get("paper_id"))
        row = db.get_paper(conn, paper_id) if paper_id else None
        if row is None:
            errors.append(_error(
                "unknown_paper_id",
                f"{path}: paper {judgment.get('paper_id')!r} is not in the DB",
                path=path, paper_id=paper_id))
            continue
        if paper_id in seen:
            errors.append(_error(
                "duplicate_judgment",
                f"{path}: paper {paper_id} judged more than once",
                path=path, paper_id=paper_id))
            continue
        seen.add(paper_id)
        if row["label"] is not None:
            errors.append(_error(
                "already_labeled",
                f"{path}: paper {paper_id} already has label "
                f"{row['label']} ({row['evidence_level']}); only label IS NULL "
                f"papers may be judged",
                path=path, paper_id=paper_id))
            continue

        label = judgment["label"]
        level = judgment["evidence_level"]
        quote = (judgment.get("quote") or "").strip()
        source = judgment.get("source") or ""

        needs_quote = label in QUOTE_REQUIRED_LABELS and level in QUOTE_LEVELS
        if needs_quote and not quote:
            errors.append(_error(
                "missing_quote",
                f"{path}: {label} at {level} requires a verbatim quote",
                path=path, paper_id=paper_id))

        if level in FULLTEXT_LEVELS:
            text_path, text = fulltext(row)
            if strict_quote and text is None:
                errors.append(_error(
                    "unavailable_fulltext",
                    f"{path}: {level} judgement needs "
                    f"{text_path or 'archive/<paper_id>/text.txt'} but no "
                    f"readable full text was found",
                    path=path, paper_id=paper_id))
            elif quote and text is not None and not locate_quote(quote, text):
                errors.append(_error(
                    "quote_not_found",
                    f"{path}: quote is not locatable in {text_path}",
                    path=path, paper_id=paper_id))
        elif level == "E1":
            if quote and strict_quote:
                if len(normalize_quote_text(quote)) < MIN_QUOTE_CHARS:
                    errors.append(_error(
                        "quote_too_short",
                        f"{path}: an E1 quote needs >= {MIN_QUOTE_CHARS} "
                        f"normalized characters, got "
                        f"{len(normalize_quote_text(quote))}",
                        path=path, paper_id=paper_id))
                elif not locate_quote(quote, _row_text(row)):
                    errors.append(_error(
                        "quote_not_found",
                        f"{path}: quote is not locatable in title+abstract",
                        path=path, paper_id=paper_id))
        elif level == "E4":
            # Human-verified: a manual quote needs no machine-locatable text,
            # any other quote is checked best-effort against what we have.
            if quote and strict_quote and source != "manual":
                _, text = fulltext(row)
                sources = [text] if text is not None else []
                sources.append(_row_text(row))
                if not any(locate_quote(quote, item) for item in sources):
                    errors.append(_error(
                        "quote_not_found",
                        f"{path}: E4 quote is not locatable in the available "
                        f"full text/title+abstract (source={source or 'null'})",
                        path=path, paper_id=paper_id))
        # E0: metadata-only by definition; no quote is required or checked.

    return errors


# --------------------------------------------------------------------------
# 4. apply (DB write + audit trail)
# --------------------------------------------------------------------------

def apply_screening(conn, payload, *, workspace, archive_root=None,
                    screened_by="dsh"):
    """Validate then write every judgement of a screening payload.

    All-or-nothing: if validation reports *any* error nothing is written.
    Each applied row goes through ``db.set_screening(sync_legacy_status=True)``
    so the legacy ``status`` column stays coherent for V0.1 consumers, while a
    legacy CONFIRMED row with ``label = NULL`` is only touched when the payload
    explicitly judges it.  Rows are never deleted.

    Appends ``events.jsonl {"type": "label_set", ...}`` per judgement and
    returns ``{"applied", "skipped", "errors", "counts"}``.
    """
    workspace = Path(workspace)
    errors = validate_screening(payload, conn, archive_root=archive_root)
    counts = db.count_by_label(conn)
    if errors:
        return {"applied": 0, "skipped": 0, "errors": errors, "counts": counts}

    batch_id = payload.get("batch_id")
    agent = payload.get("screened_by") or screened_by or "dsh"
    applied = 0
    skipped = 0
    for judgment in payload["judgments"]:
        paper_id = db.resolve_paper_id(judgment["paper_id"])
        row = db.get_paper(conn, paper_id)
        if row is None or row["label"] is not None:
            # Defensive race check: label appeared after validation.
            skipped += 1
            errors.append(_error(
                "already_labeled",
                f"paper {paper_id} is no longer unlabeled; skipped",
                paper_id=paper_id))
            continue
        quote = (judgment.get("quote") or "").strip() or None
        previous = db.set_screening(
            conn, paper_id,
            label=judgment["label"],
            evidence_level=judgment["evidence_level"],
            reason=judgment.get("reason"),
            quote=quote,
            screened_by=agent,
            sync_legacy_status=True,
        )
        append_event(workspace, {
            "type": "label_set",
            "paper_id": paper_id,
            "old_label": previous["label"],
            "new_label": judgment["label"],
            "evidence_level": judgment["evidence_level"],
            "quote_len": len(quote or ""),
            "batch_id": batch_id,
            "screened_by": agent,
        })
        applied += 1
    conn.commit()
    counts = db.count_by_label(conn)
    return {"applied": applied, "skipped": skipped, "errors": errors,
            "counts": counts}


# --------------------------------------------------------------------------
# 5. optional L1 LLM batch screening (bulk backfill / benchmark only)
# --------------------------------------------------------------------------

_BATCH_SCREEN_SYSTEM = (
    "You are a strict literature-screening assistant for a systematic review. "
    "You receive a research topic with inclusion/exclusion criteria and a "
    "small batch of candidate papers (title + abstract only). Classify every "
    "candidate and return ONLY a JSON array, no markdown, no commentary."
)

_BATCH_SCREEN_RULES = """\
Labels (exactly one per paper):
  DIRECT     primary report that matches the inclusion criteria
  REVIEW     review / perspective / tutorial about the topic
  SUPPORTING useful context, method, building block or benchmark
  EXCLUDE    not relevant to the topic
  UNCERTAIN  insufficient information to decide

Evidence level: use "E1" when your judgement is based on title+abstract,
"E0" when the metadata alone is not enough. You have NOT been given full text,
so never claim E2+.

For DIRECT and REVIEW you MUST copy a verbatim substring (<= 300 chars) of the
title or abstract into "quote"; do not paraphrase it.

Return one object per candidate:
[{"paper_id": "W123", "label": "DIRECT", "evidence_level": "E1",
  "reason": "short justification", "quote": "verbatim substring",
  "confidence": 0.0}]"""


def _topic_criteria_text(topic):
    topic = topic or {}
    lines = [f"Research topic: {topic.get('topic') or '(unspecified)'}"]
    inclusion = topic.get("inclusion") or []
    exclusion = topic.get("exclusion") or []
    if inclusion:
        lines.append("Inclusion criteria:")
        lines.extend(f"- {item}" for item in inclusion)
    if exclusion:
        lines.append("Exclusion criteria:")
        lines.extend(f"- {item}" for item in exclusion)
    return "\n".join(lines)


def _batch_screen_messages(topic, items, *, abstract_chars=900):
    lines = [_topic_criteria_text(topic), "", _BATCH_SCREEN_RULES, "",
             "Candidates:"]
    for item in items:
        abstract = (item.get("abstract") or "").strip()
        abstract = abstract[:abstract_chars] if abstract else "(no abstract)"
        lines.append(f"[{item['paper_id']}] {item['title']}")
        lines.append(f"Abstract: {abstract}")
        lines.append("")
    return [
        {"role": "system", "content": _BATCH_SCREEN_SYSTEM},
        {"role": "user", "content": "\n".join(lines)},
    ]


def _clamp_confidence(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return round(min(1.0, max(0.0, number)), 4)


def _judgments_from_reply(text, items):
    """Parse the model reply into schema-valid judgments (never fabricates).

    Quotes that are not verbatim substrings of the supplied title/abstract are
    dropped, and a DIRECT/REVIEW judgement that loses its quote is downgraded
    to E0 (metadata-level) instead of keeping an unsubstantiated E1 claim.
    Candidates the model skipped become UNCERTAIN/E0 so the batch is not
    re-selected forever.
    """
    from search_loop import JudgeError, extract_json_array

    by_id = {item["paper_id"]: item for item in items}
    payload = extract_json_array(text)
    if not isinstance(payload, list):
        raise JudgeError("screening reply is not a JSON array")

    judgments = {}
    for raw in payload:
        if not isinstance(raw, dict):
            continue
        paper_id = db.resolve_paper_id(raw.get("paper_id"))
        if not paper_id or paper_id not in by_id or paper_id in judgments:
            continue
        item = by_id[paper_id]
        label = str(raw.get("label") or "").strip().upper()
        if label not in db.LABELS:
            continue
        level = str(raw.get("evidence_level") or "E1").strip().upper()
        if level not in ("E0", "E1"):
            level = "E1"  # no full text was supplied to the model
        reason = str(raw.get("reason") or "").strip()
        if len(reason) < 3:
            reason = f"LLM batch screening classified as {label}"
        reason = reason[:300]
        quote = raw.get("quote")
        quote = str(quote).strip() if isinstance(quote, str) else None
        notes = "L1 LLM batch (title+abstract only)"
        if quote and len(quote) > 600:
            quote = None
            notes += "; over-long quote dropped"
        if quote and len(normalize_quote_text(quote)) < MIN_QUOTE_CHARS:
            quote = None
            notes += "; too-short quote dropped"
        if quote and not locate_quote(
                quote, _document(item["title"], item["abstract"])):
            quote = None
            notes += "; ungrounded quote dropped"
        if label in QUOTE_REQUIRED_LABELS and level == "E1" and not quote:
            level = "E0"
            notes += "; evidence downgraded to E0 (no grounded quote)"
        judgments[paper_id] = {
            "paper_id": paper_id,
            "label": label,
            "evidence_level": level,
            "reason": reason,
            "quote": quote,
            "confidence": _clamp_confidence(raw.get("confidence")),
            "source": "abstract" if (item.get("abstract") or "").strip()
                      else "title",
            "notes": notes,
        }
    for paper_id in by_id:
        if paper_id in judgments:
            continue
        judgments[paper_id] = {
            "paper_id": paper_id,
            "label": "UNCERTAIN",
            "evidence_level": "E0",
            "reason": "LLM batch screening returned no usable judgement",
            "quote": None,
            "confidence": None,
            "source": None,
            "notes": "fallback UNCERTAIN (missing model output)",
        }
    return [judgments[paper_id] for paper_id in by_id]


def batch_screen(workspace=None, conn=None, *, batch_size=10, limit=None,
                 model=None, client=None, archive_root=None,
                 screened_by="litscout-llm"):
    """Optional L1 LLM batch screener for >1000-paper backfills/benchmarks.

    Never called by the DSH online flow (the agent does semantic screening
    itself).  It batches ``label IS NULL`` papers (10 per call by default),
    asks an OpenAI-compatible model for 5-class judgements, repairs quotes
    deterministically and applies the result through :func:`apply_screening`.

    Two call styles are accepted:

      ``batch_screen(workspace, *, ...)``            the documented contract
      ``batch_screen(conn, workspace, *, ...)``      litscout.py convenience

    When a connection is supplied the caller owns it (we only commit, never
    close); otherwise the workspace database is opened and closed here.
    ``client`` may be injected (offline tests); otherwise
    ``expand.LLMClient`` is built lazily with ``model=``.  ``archive_root`` is
    forwarded to :func:`apply_screening` (L1 batches are E0/E1, so it is not
    needed for quote resolution, but keeping the flag avoids surprises).
    Returns a summary dict; stops at the first hard failure so a broken batch
    can never spin forever.
    """
    if isinstance(workspace, sqlite3.Connection):
        workspace, conn = conn, workspace
    if workspace is None:
        raise TypeError("batch_screen() requires a workspace path")
    workspace = Path(workspace)
    owns_conn = conn is None
    if owns_conn:
        db_path = db.db_path(workspace)
        if not db_path.exists():
            raise FileNotFoundError(f"no {db.DB_NAME} in {workspace}")
        conn = db.connect(db_path, create=False)
    from expand import TopicError, load_topic

    try:
        topic = load_topic(workspace)
    except TopicError as exc:  # no frozen plan -> this mode cannot run
        if owns_conn:
            conn.close()
        raise RuntimeError(
            f"batch_screen needs a frozen topic.json: {exc}") from exc

    try:
        if client is None:  # pragma: no cover - needs a live provider
            from expand import LLMClient
            client = LLMClient(model=model)

        # Cold workspace: give next_batch a deterministic order first.
        if not any(row["priority"] is not None
                   for row in db.iter_unlabeled(conn, limit=50)):
            queries = [q for q in (topic.get("queries") or [])
                       if str(q or "").strip()]
            if topic.get("topic"):
                queries.append(topic["topic"])
            if queries:
                rank_candidates(conn, queries)

        summary = {
            "batches": 0,
            "papers": 0,
            "judgments": 0,
            "applied": 0,
            "skipped": 0,
            "errors": [],
            "usage": {},
            "counts": {},
        }
        remaining = None if limit is None else max(0, int(limit))
        agent = getattr(client, "model", None) or "litscout-llm"
        while remaining is None or remaining > 0:
            size = int(batch_size)
            if remaining is not None:
                size = min(size, remaining)
            batch = next_batch(conn, workspace, size=size)
            items = batch["items"]
            if not items:
                break
            summary["batches"] += 1
            messages = _batch_screen_messages(topic, items)
            try:
                reply = client.chat(messages,
                                    max_tokens=len(items) * 160 + 400,
                                    temperature=0.0)
                judgments = _judgments_from_reply(
                    (reply or {}).get("text") or "", items)
            except Exception as exc:  # noqa: BLE001 - reported, not raised
                summary["errors"].append({
                    "code": "llm_batch_failed",
                    "batch_id": batch["batch_id"],
                    "message": f"{type(exc).__name__}: {exc}",
                })
                break
            payload = {
                "schema": SCREENING_SCHEMA,
                "batch_id": batch["batch_id"],
                "generated_at": now_iso(),
                "screened_by": agent,
                "judgments": judgments,
            }
            result = apply_screening(conn, payload, workspace=workspace,
                                     archive_root=archive_root,
                                     screened_by=agent)
            summary["papers"] += len(items)
            summary["judgments"] += len(judgments)
            summary["applied"] += result["applied"]
            summary["skipped"] += result["skipped"]
            summary["errors"].extend(result["errors"])
            if result["errors"]:
                break
            if remaining is not None:
                remaining -= len(items)
        usage = getattr(client, "usage", None)
        if callable(usage):
            summary["usage"] = usage()
        summary["counts"] = db.count_by_label(conn)
        return summary
    finally:
        if owns_conn:
            conn.close()
