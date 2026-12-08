#!/usr/bin/env python3
"""LitScout V0.2 · Phase 1 CITATIONS — graded citation snowballing.

V0.1 expanded every CONFIRMED paper the same way and used the legacy
``status`` column.  V0.2 expands *graded* papers only: the amount of
snowballing depends on the label and the evidence level, because a paper read
in full (E2+) can justify a full backward reference sweep while an abstract
judgement (E1) must not drag in hundreds of noisy neighbours.

Policy (written down here, tunable through ``limits``):

  DIRECT  E2/E3/E4   backward: full reference list (2000 for reviews, else
                     200) + forward: limited
  DIRECT  E0/E1      backward + forward: both limited
  REVIEW  (any E)    backward first (2000) + forward: limited
  SUPPORTING / EXCLUDE / UNCERTAIN      no expansion
  label IS NULL (includes legacy CONFIRMED without a V0.2 judgement)
                     no expansion until explicitly re-screened

``forward_budget`` is the number of *papers* allowed to issue one (paginated)
forward-citation query, mirroring V0.1's global forward budget.  Per-page
request size is capped at 200 by OpenAlex.

Every expanded paper gets ``papers.expanded = 1``; ``events.jsonl`` receives
``{"type": "expand_paper", ...}`` records.  No network client is constructed
here: the caller injects a ``PyAlexClient``-compatible object (tests use an
offline fake).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import db
from search_loop import normalize_work

EVENTS_FILE = "events.jsonl"

#: client.fetch() takes at most 100 ids per call (PyAlexClient truncates at
#: 100); V0.1 used 50, we keep that for stable request accounting.
FETCH_BATCH = 50
#: OpenAlex per-page maximum.
PAGE_SIZE = 200

#: Default caps.  Keys are the only ones accepted by ``limits=`` overrides.
DEFAULT_LIMITS = {
    "refs": 200,        # backward cap for a non-review paper
    "refs_review": 2000,  # backward cap for a review / DIRECT-E2+ review
    "forward": 200,     # forward-citation cap per paper
}

__all__ = ["DEFAULT_LIMITS", "expansion_policy", "expand_graded"]


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _append_event(workspace, event):
    payload = {"ts": now_iso(), **event}
    path = Path(workspace) / EVENTS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False) + "\n")


def _merge_limits(limits=None):
    """Merge caller overrides into the frozen default caps (strict keys)."""
    merged = dict(DEFAULT_LIMITS)
    if not limits:
        return merged
    unknown = set(limits) - set(DEFAULT_LIMITS)
    if unknown:
        raise ValueError(
            f"unknown limits keys {sorted(unknown)}; allowed "
            f"{sorted(DEFAULT_LIMITS)}")
    for key, value in limits.items():
        value = int(value)
        if value < 0:
            raise ValueError(f"limit {key!r} must be >= 0, got {value!r}")
        merged[key] = value
    return merged


def expansion_policy(label, evidence_level, *, is_review=0, limits=None):
    """Return ``{"backward": int, "forward": int}`` or ``None`` (no expansion).

    ``None`` covers SUPPORTING / EXCLUDE / UNCERTAIN and every unlabeled row,
    including legacy V0.1 CONFIRMED rows (``label IS NULL``) — those must be
    explicitly re-screened before they can snowball.
    """
    merged = _merge_limits(limits)
    if label == "DIRECT":
        rank = db.evidence_rank(evidence_level)
        if rank >= db.evidence_rank("E2"):
            backward = (merged["refs_review"] if is_review
                        else merged["refs"])
        else:  # E1 / E0 (or a missing level): capped both ways
            backward = merged["refs"]
        return {"backward": backward, "forward": merged["forward"]}
    if label == "REVIEW":
        return {"backward": merged["refs_review"],
                "forward": merged["forward"]}
    return None


# --------------------------------------------------------------------------
# helpers around the injected client
# --------------------------------------------------------------------------

def _fetch_missing(conn, client, paper_ids, *, depth, stats):
    """Fetch metadata for ids missing from the DB and store depth+1 nodes.

    Returns ``{"requested", "fetched", "inserted", "duplicates"}``.
    Existing rows are left untouched (first discovery wins on depth).
    """
    ids = list(dict.fromkeys(pid for pid in paper_ids if pid))
    if not ids:
        return {"requested": 0, "fetched": 0, "inserted": 0, "duplicates": 0}
    known = {row["id"] for row in conn.execute("SELECT id FROM papers")}
    missing = [pid for pid in ids if pid not in known]
    summary = {"requested": len(ids), "fetched": 0, "inserted": 0,
               "duplicates": 0}
    for start in range(0, len(missing), FETCH_BATCH):
        chunk = missing[start:start + FETCH_BATCH]
        works = client.fetch(chunk)
        stats["fetch_calls"] += 1
        summary["fetched"] += len(works)
        for work in works:
            normalized = normalize_work(work)
            if not normalized:
                continue
            action = db.upsert_paper(conn, normalized, depth=depth)
            if action == "inserted":
                summary["inserted"] += 1
                stats["inserted"] += 1
                stats["edges_added"] += db.add_edges(conn, [
                    (normalized["id"], ref)
                    for ref in normalized["referenced_works"]])
            elif action in ("exists", "merged_doi"):
                summary["duplicates"] += 1
                stats["duplicates"] += 1
        conn.commit()
    return summary


def _forward_citations(conn, client, paper_id, *, limit, depth, stats):
    """Paginate forward citations (papers citing ``paper_id``), bounded."""
    summary = {"fetched": 0, "inserted": 0, "duplicates": 0}
    if limit <= 0:
        return summary
    cursor = "*"
    while summary["fetched"] < limit:
        per_page = min(PAGE_SIZE, limit - summary["fetched"])
        works, meta = client.citations(paper_id, cursor=cursor,
                                       per_page=per_page)
        stats["forward_calls"] += 1
        if not works:
            break
        summary["fetched"] += len(works)
        for work in works:
            normalized = normalize_work(work)
            if not normalized:
                continue
            action = db.upsert_paper(conn, normalized, depth=depth)
            db.add_edge(conn, normalized["id"], paper_id)  # citer -> cited
            if action == "inserted":
                summary["inserted"] += 1
                stats["inserted"] += 1
                stats["edges_added"] += db.add_edges(conn, [
                    (normalized["id"], ref)
                    for ref in normalized["referenced_works"]])
            elif action in ("exists", "merged_doi"):
                summary["duplicates"] += 1
                stats["duplicates"] += 1
        cursor = (meta or {}).get("next_cursor") or (meta or {}).get("next")
        if not cursor:
            break
    conn.commit()
    return summary


# --------------------------------------------------------------------------
# public entry point
# --------------------------------------------------------------------------

def expand_graded(conn, client, *, workspace, max_depth=2, max_papers=None,
                  forward_budget=20, limits=None):
    """Graded bidirectional snowballing from labeled papers.

    Only DIRECT/REVIEW rows with ``depth < max_depth`` and ``expanded = 0``
    are considered; depth is breadth-first so the graded frontier stays
    shallow.  Backward references come from the local ``edges`` table
    (metadata for unknown refs is fetched from the client), forward citations
    are queried paginated and bounded by ``limits["forward"]`` and the global
    ``forward_budget`` of papers allowed to issue such a query.

    Returns a stats dict.  Client failures propagate (the CLI maps them to
    BLOCKED); already-finished papers stay committed because each paper is
    committed before its event is written.
    """
    max_depth = int(max_depth)
    if max_depth < 0:
        raise ValueError(f"max_depth must be >= 0, got {max_depth!r}")
    forward_budget = int(forward_budget)
    if forward_budget < 0:
        raise ValueError(f"forward_budget must be >= 0, got {forward_budget!r}")
    if max_papers is not None:
        max_papers = int(max_papers)
        if max_papers < 0:
            raise ValueError(f"max_papers must be >= 0, got {max_papers!r}")
    merged = _merge_limits(limits)

    stats = {
        "considered": 0,
        "expanded": 0,
        "skipped_expanded": 0,
        "skipped_depth": 0,
        "skipped_no_policy": 0,
        "not_expandable": 0,
        "backward_refs": 0,
        "backward_fetched": 0,
        "backward_inserted": 0,
        "forward_calls": 0,
        "forward_fetched": 0,
        "forward_inserted": 0,
        "fetch_calls": 0,
        "inserted": 0,
        "duplicates": 0,
        "edges_added": 0,
        "max_papers_reached": False,
        "forward_budget_left": forward_budget,
        "by_label": {},
        "limits": dict(merged),
    }
    stats["not_expandable"] = conn.execute(
        "SELECT COUNT(*) FROM papers WHERE label IS NULL "
        "OR label NOT IN ('DIRECT', 'REVIEW')").fetchone()[0]

    rows = conn.execute(
        "SELECT * FROM papers WHERE label IN ('DIRECT', 'REVIEW') "
        "ORDER BY depth ASC, priority DESC, id ASC").fetchall()
    stats["considered"] = len(rows)

    expanded = 0
    for row in rows:
        paper_id = row["id"]
        label = row["label"]
        level = row["evidence_level"]
        if int(row["expanded"] or 0):
            stats["skipped_expanded"] += 1
            continue
        depth = int(row["depth"] or 0)
        if depth >= max_depth:
            stats["skipped_depth"] += 1
            continue
        policy = expansion_policy(label, level,
                                  is_review=int(row["is_review"] or 0),
                                  limits=merged)
        if policy is None:  # pragma: no cover - DIRECT/REVIEW always expand
            stats["skipped_no_policy"] += 1
            continue
        if max_papers is not None and expanded >= max_papers:
            stats["max_papers_reached"] = True
            break

        child_depth = depth + 1
        inserted_before = stats["inserted"]

        # ---- backward snowballing (references are already local edges) ----
        ref_ids = db.references_of(conn, paper_id)[:policy["backward"]]
        stats["backward_refs"] += len(ref_ids)
        backward = _fetch_missing(conn, client, ref_ids, depth=child_depth,
                                  stats=stats)
        stats["backward_fetched"] += backward["fetched"]
        stats["backward_inserted"] += stats["inserted"] - inserted_before

        # ---- forward snowballing (paginated, budgeted) --------------------
        did_forward = False
        forward = {"fetched": 0, "inserted": 0, "duplicates": 0}
        if forward_budget > 0 and policy["forward"] > 0:
            forward_budget -= 1
            did_forward = True
            backward_inserted = stats["inserted"] - inserted_before
            forward = _forward_citations(
                conn, client, paper_id, limit=policy["forward"],
                depth=child_depth, stats=stats)
            stats["forward_fetched"] += forward["fetched"]
            stats["forward_inserted"] += (stats["inserted"]
                                          - inserted_before
                                          - backward_inserted)

        db.set_expanded(conn, paper_id, 1)
        conn.commit()
        _append_event(workspace, {
            "type": "expand_paper",
            "paper_id": paper_id,
            "label": label,
            "evidence_level": level,
            "depth": depth,
            "backward_limit": policy["backward"],
            "backward_refs": len(ref_ids),
            "backward_fetched": backward["fetched"],
            "forward_limit": policy["forward"] if did_forward else 0,
            "forward_fetched": forward["fetched"],
            "forward_budget_left": forward_budget,
        })
        stats["expanded"] += 1
        stats["by_label"][label] = stats["by_label"].get(label, 0) + 1
        expanded += 1

    conn.commit()
    stats["forward_budget_left"] = forward_budget
    return stats
