#!/usr/bin/env python3
"""LitScout V0.2 offline tests for ``scripts/citations.py``.

No network: a deterministic ``FakeClient`` stands in for ``PyAlexClient``
(``fetch`` / ``citations`` / ``stats``).  Coverage:

  * the graded expansion policy table (DIRECT E2+ / E1-E0 / REVIEW / terminal
    labels / unlabeled legacy CONFIRMED);
  * backward expansion from local edges + metadata fetch at depth+1;
  * bounded, paginated forward expansion and the global forward budget;
  * max_depth / max_papers / already-expanded skips;
  * audit events ``expand_paper``.

Run:
  python -m pytest tests/test_citations.py -q
"""

import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import citations  # noqa: E402
import db  # noqa: E402


# ==========================================================================
# helpers / fake client
# ==========================================================================

REF_MAP = {
    "W1": ["W101", "W102", "W103"],
    "W2": ["W201", "W202", "W203", "W204"],
    "W3": ["W301", "W302"],
    "W4": ["W401"],
    "W5": ["W501"],
    "W6": ["W601"],
    "W7": ["W701"],
    "W9": ["W901"],
    "W10": ["W1001"],
}

FORWARD_MAP = {
    "W1": ["W1200", "W1201", "W1202"],
    "W2": ["W2200", "W2201"],
    "W3": ["W3200", "W3201"],
    "W4": ["W4200"],
    "W5": ["W5200"],
    "W9": ["W9200"],
    "W10": ["W100200"],
}


def make_work(wid, title, *, abstract="", refs=(), year=2020):
    return {
        "id": f"https://openalex.org/{wid}",
        "doi": None,
        "title": title,
        "abstract": abstract,
        "publication_year": year,
        "cited_by_count": 0,
        "type": "article",
        "referenced_works": [f"https://openalex.org/{ref}" for ref in refs],
    }


class FakeClient:
    """Deterministic stand-in for ``search_loop.PyAlexClient``."""

    def __init__(self, works, citations_map=None):
        self.works = dict(works)
        self.citations_map = {key: list(value)
                              for key, value in (citations_map or {}).items()}
        self.fetch_calls = []
        self.citation_calls = []

    def fetch(self, work_ids):
        ids = [db.normalize_id(wid) or wid for wid in work_ids]
        self.fetch_calls.append(ids)
        return [self.works[wid] for wid in ids if wid in self.works]

    def citations(self, work_id, *, cursor="*", per_page=200):
        wid = db.normalize_id(work_id) or work_id
        self.citation_calls.append((wid, cursor, per_page))
        ids = self.citations_map.get(wid, [])
        start = 0 if cursor in ("*", None) else int(cursor)
        page = ids[start:start + per_page]
        next_cursor = (str(start + per_page)
                       if start + per_page < len(ids) else None)
        return ([self.works[cid] for cid in page],
                {"count": len(ids), "next_cursor": next_cursor})

    def stats(self):
        return {"requests": 0, "cost_usd": 0.0, "remaining_usd": None}


def add_paper(conn, pid, title, abstract="", *, depth=0, is_review=0):
    action = db.upsert_paper(conn, {
        "id": pid, "title": title, "abstract": abstract or None,
        "year": 2020, "is_review": is_review,
    }, depth=depth)
    assert action == "inserted"
    conn.commit()


def add_labeled(conn, pid, label_name, level, *, depth=0, is_review=0,
                priority=None, title=None):
    add_paper(conn, pid, title or f"Paper {pid}",
              "Relevant abstract text.", depth=depth, is_review=is_review)
    db.set_screening(conn, pid, label=label_name, evidence_level=level)
    if priority is not None:
        db.set_priority(conn, pid, priority=priority)
    conn.commit()


def build_graph(tmp_path):
    """One DIRECT/REVIEW per policy row + terminal labels + legacy CONFIRMED."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    conn = db.connect(workspace / db.DB_NAME, create=True)

    add_labeled(conn, "W1", "DIRECT", "E2", priority=0.9,
                title="Direct full-text report")
    add_labeled(conn, "W2", "REVIEW", "E2", priority=0.8, is_review=1,
                title="Review article")
    add_labeled(conn, "W3", "DIRECT", "E1", priority=0.7,
                title="Direct abstract-only report")
    add_labeled(conn, "W4", "DIRECT", "E0", priority=0.6,
                title="Direct metadata-only report")
    add_labeled(conn, "W5", "SUPPORTING", "E1", priority=0.5)
    add_labeled(conn, "W6", "EXCLUDE", "E0", priority=0.4)
    add_labeled(conn, "W7", "UNCERTAIN", "E1", priority=0.3)
    add_labeled(conn, "W9", "DIRECT", "E2", priority=0.4, depth=2,
                title="At max depth")
    add_labeled(conn, "W10", "DIRECT", "E2", priority=0.35,
                title="Already expanded")

    add_paper(conn, "W8", "Legacy CONFIRMED paper")
    db.set_decision(conn, "W8", "CONFIRMED", reason="LLM")
    db.set_expanded(conn, "W10", 1)

    for src, refs in REF_MAP.items():
        for dst in refs:
            db.add_edge(conn, src, dst)
    conn.commit()

    works = {}
    for refs in REF_MAP.values():
        for ref_id in refs:
            works[ref_id] = make_work(ref_id, f"Reference {ref_id}",
                                      refs=[ref_id + "0"])
    for ids in FORWARD_MAP.values():
        for citer in ids:
            works[citer] = make_work(
                citer, f"Citing {citer}",
                refs=["W1300"] if citer == "W1200" else [])
    client = FakeClient(works, FORWARD_MAP)
    return workspace, conn, client


@pytest.fixture()
def graph(tmp_path):
    workspace, conn, client = build_graph(tmp_path)
    yield workspace, conn, client
    conn.close()


def read_events(workspace):
    path = Path(workspace) / citations.EVENTS_FILE
    if not path.exists():
        return []
    return [json.loads(line) for line in
            path.read_text(encoding="utf-8").splitlines() if line.strip()]


# ==========================================================================
# policy table
# ==========================================================================

def test_expansion_policy_table():
    assert citations.expansion_policy("DIRECT", "E2") == {
        "backward": 200, "forward": 200}
    assert citations.expansion_policy("DIRECT", "E3", is_review=1) == {
        "backward": 2000, "forward": 200}
    assert citations.expansion_policy("DIRECT", "E4", is_review=1) == {
        "backward": 2000, "forward": 200}
    assert citations.expansion_policy("DIRECT", "E1") == {
        "backward": 200, "forward": 200}
    assert citations.expansion_policy("DIRECT", "E0") == {
        "backward": 200, "forward": 200}
    assert citations.expansion_policy("REVIEW", "E0") == {
        "backward": 2000, "forward": 200}
    for label in ("SUPPORTING", "EXCLUDE", "UNCERTAIN", None):
        assert citations.expansion_policy(label, "E2") is None
    # limits override every cap; unknown keys are rejected (no silent typos)
    assert citations.expansion_policy(
        "DIRECT", "E2", limits={"refs": 5, "refs_review": 7, "forward": 9}
    ) == {"backward": 5, "forward": 9}
    with pytest.raises(ValueError):
        citations.expansion_policy("DIRECT", "E2", limits={"bogus": 1})


# ==========================================================================
# main graded expansion
# ==========================================================================

def test_expand_graded_policy_and_depth(graph):
    workspace, conn, client = graph
    stats = citations.expand_graded(
        conn, client, workspace=workspace, max_depth=2, forward_budget=20,
        limits={"refs": 2, "refs_review": 3, "forward": 1})

    # four expandable papers: DIRECT E2/E1/E0 + REVIEW
    assert stats["expanded"] == 4
    assert stats["by_label"] == {"DIRECT": 3, "REVIEW": 1}
    assert stats["considered"] == 6          # DIRECT/REVIEW rows incl. skips
    assert stats["skipped_expanded"] == 1    # W10 already expanded
    assert stats["skipped_depth"] == 1       # W9 at depth == max_depth
    assert stats["not_expandable"] == 4      # SUPPORTING/EXCLUDE/UNCERTAIN/NULL
    assert db.get_paper(conn, "W1")["expanded"] == 1
    assert db.get_paper(conn, "W2")["expanded"] == 1
    assert db.get_paper(conn, "W3")["expanded"] == 1
    assert db.get_paper(conn, "W4")["expanded"] == 1
    for pid in ("W5", "W6", "W7", "W8", "W9"):
        assert db.get_paper(conn, pid)["expanded"] == 0

    # backward: refs cap 2, review cap 3, and no ref for terminal labels
    assert stats["backward_refs"] == 2 + 3 + 2 + 1
    assert len(client.fetch_calls) == 4
    assert sorted(client.fetch_calls[0]) == ["W101", "W102"]
    assert sorted(client.fetch_calls[1]) == ["W201", "W202", "W203"]
    assert sorted(client.fetch_calls[2]) == ["W301", "W302"]
    assert client.fetch_calls[3] == ["W401"]
    fetched = {pid for call in client.fetch_calls for pid in call}
    assert "W501" not in fetched and "W601" not in fetched
    assert "W701" not in fetched and "W1001" not in fetched
    assert "W901" not in fetched
    # metadata is stored at depth+1 and its own references become edges
    assert db.get_paper(conn, "W101")["depth"] == 1
    assert db.references_of(conn, "W101") == ["W1010"]
    assert stats["backward_fetched"] == 8
    assert stats["backward_inserted"] == 8

    # forward: one paginated query per paper, bounded at 1 citation
    assert stats["forward_calls"] == 4
    assert [call[0] for call in client.citation_calls] == [
        "W1", "W2", "W3", "W4"]
    assert all(call[1] == "*" and call[2] == 1
               for call in client.citation_calls)
    assert stats["forward_fetched"] == 4
    assert stats["forward_inserted"] == 4
    assert stats["forward_budget_left"] == 16
    assert db.get_paper(conn, "W1200")["depth"] == 1
    assert "W1200" in db.citations_of(conn, "W1")
    # the fetched citer keeps its own reference list as edges (+ the cited id)
    assert set(db.references_of(conn, "W1200")) == {"W1", "W1300"}
    assert stats["inserted"] == 12
    assert stats["edges_added"] == 9
    assert stats["duplicates"] == 0

    # events: one expand_paper per expanded paper, with the applied policy
    events = [event for event in read_events(workspace)
              if event["type"] == "expand_paper"]
    assert len(events) == 4
    first = events[0]
    assert first["paper_id"] == "W1"
    assert first["label"] == "DIRECT"
    assert first["evidence_level"] == "E2"
    assert first["backward_limit"] == 2
    assert first["forward_limit"] == 1
    review_event = next(event for event in events
                        if event["paper_id"] == "W2")
    assert review_event["label"] == "REVIEW"
    assert review_event["backward_limit"] == 3


def test_expand_graded_legacy_confirmed_and_terminal_labels_never_expand(
        graph):
    workspace, conn, client = graph
    citations.expand_graded(conn, client, workspace=workspace, max_depth=2)
    legacy = db.get_paper(conn, "W8")
    assert legacy["label"] is None          # no automatic CONFIRMED->DIRECT
    assert legacy["expanded"] == 0
    for pid in ("W5", "W6", "W7"):
        assert db.get_paper(conn, pid)["expanded"] == 0
    # ... and nothing referenced them
    fetched = {pid for call in client.fetch_calls for pid in call}
    assert not fetched & {"W501", "W601", "W701"}
    expanded_ids = {event["paper_id"]
                    for event in read_events(workspace)
                    if event["type"] == "expand_paper"}
    assert expanded_ids == {"W1", "W2", "W3", "W4"}


def test_expand_graded_max_papers(graph):
    workspace, conn, client = graph
    stats = citations.expand_graded(
        conn, client, workspace=workspace, max_papers=1,
        limits={"refs": 1, "refs_review": 1, "forward": 1})
    assert stats["expanded"] == 1
    assert stats["max_papers_reached"] is True
    assert db.get_paper(conn, "W1")["expanded"] == 1     # highest priority
    assert db.get_paper(conn, "W2")["expanded"] == 0
    assert len(client.citation_calls) == 1
    assert len(client.fetch_calls) == 1


def test_expand_graded_forward_budget_bounds_queries(graph):
    workspace, conn, client = graph
    stats = citations.expand_graded(
        conn, client, workspace=workspace, forward_budget=1,
        limits={"refs": 1, "refs_review": 1, "forward": 1})
    assert stats["expanded"] == 4
    assert stats["forward_budget_left"] == 0
    assert len(client.citation_calls) == 1
    assert client.citation_calls[0][0] == "W1"
    # papers past the budget are still expanded backward-only
    assert db.get_paper(conn, "W2")["expanded"] == 1
    assert stats["forward_fetched"] == 1


def test_expand_graded_forward_pagination(graph, monkeypatch):
    workspace, conn, client = graph
    monkeypatch.setattr(citations, "PAGE_SIZE", 2)
    stats = citations.expand_graded(
        conn, client, workspace=workspace, forward_budget=1,
        limits={"refs": 0, "refs_review": 0, "forward": 3})

    w1_calls = [call for call in client.citation_calls if call[0] == "W1"]
    assert w1_calls == [("W1", "*", 2), ("W1", "2", 1)]
    assert stats["forward_fetched"] == 3
    for pid in ("W1200", "W1201", "W1202"):
        assert db.get_paper(conn, pid) is not None
        assert db.get_paper(conn, pid)["depth"] == 1
        assert pid in db.citations_of(conn, "W1")


def test_expand_graded_noop_when_nothing_eligible(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    conn = db.connect(workspace / db.DB_NAME, create=True)
    try:
        add_paper(conn, "W1", "Only an unlabeled legacy row")
        db.set_decision(conn, "W1", "CONFIRMED")
        conn.commit()
        client = FakeClient({})
        stats = citations.expand_graded(conn, client, workspace=workspace)
        assert stats["expanded"] == 0
        assert stats["considered"] == 0
        assert client.fetch_calls == []
        assert client.citation_calls == []
        assert read_events(workspace) == []
    finally:
        conn.close()
