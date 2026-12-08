#!/usr/bin/env python3
"""LitScout V0.2 offline tests for ``scripts/screening.py``.

Every test is deterministic and network-free: no OpenAlex / LLM client is
constructed (``batch_screen`` gets an injected fake LLM).  Coverage:

  * rank_candidates: local co-citation ordering, generic soft-noise penalty
    (flagged but never deleted), title_only marking, cold start, only
    ``label IS NULL`` rows touched;
  * next_batch / load_batch: file + event emission, contract fields, no hard
    percentage cut, title-only / min-priority filters, batch-id uniqueness;
  * validate_screening: schema pass/fail, duplicate judgement, unknown id,
    quote presence + locatability (E1/E2/E3/E4), unavailable full text;
  * apply_screening: 5-class write with legacy status sync, atomic rejection,
    explicit-only legacy CONFIRMED re-screening, audit events;
  * batch_screen: optional L1 path with an injected fake client.

Run:
  python -m pytest tests/test_screening.py -q
"""

import json
import re
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import db  # noqa: E402
import screening  # noqa: E402


# ==========================================================================
# fixtures / helpers
# ==========================================================================

BATCH_ID = "B20261208T000000Z-test01"


@pytest.fixture()
def env(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    conn = db.connect(workspace / db.DB_NAME, create=True)
    yield workspace, conn
    conn.close()


def add_paper(conn, pid, title, abstract="", *, year=2020, is_review=0,
              depth=0, status="PENDING"):
    action = db.upsert_paper(conn, {
        "id": pid, "title": title, "abstract": abstract or None, "year": year,
        "is_review": is_review,
    }, depth=depth)
    assert action == "inserted"
    conn.execute("UPDATE papers SET status = ? WHERE id = ?", (status, pid))
    conn.commit()
    return pid


def label(conn, pid, label_name, level="E1", **kwargs):
    db.set_screening(conn, pid, label=label_name, evidence_level=level,
                     **kwargs)
    conn.commit()


def payload(judgments, *, batch_id=BATCH_ID, screened_by=None):
    body = {
        "schema": "litscout/screening/1",
        "batch_id": batch_id,
        "judgments": judgments,
    }
    if screened_by is not None:
        body["screened_by"] = screened_by
    return body


def judgment(pid, label_name, level, *, reason="Relevant primary report.",
             **extra):
    item = {
        "paper_id": pid,
        "label": label_name,
        "evidence_level": level,
        "reason": reason,
    }
    item.update(extra)
    return item


def read_events(workspace):
    path = Path(workspace) / screening.EVENTS_FILE
    if not path.exists():
        return []
    return [json.loads(line) for line in
            path.read_text(encoding="utf-8").splitlines() if line.strip()]


def paper_count(conn):
    return conn.execute("SELECT COUNT(*) FROM papers").fetchone()[0]


def add_anchor(conn, pid="W1"):
    add_paper(conn, pid, "Confirmed core paper on cycloadditions")
    label(conn, pid, "DIRECT", "E2")
    return pid


# ==========================================================================
# 1. rank_candidates
# ==========================================================================

def test_rank_candidates_local_cocitation_orders_and_persists(env):
    workspace, conn = env
    add_anchor(conn, "W1")
    add_paper(conn, "W2", "Review of dipolar cycloadditions")
    label(conn, "W2", "REVIEW", "E1")

    title = ("Stereoselective 1,3-dipolar cycloaddition of azomethine ylides")
    abstract = "We describe a silver-catalyzed reaction giving high yields."
    add_paper(conn, "W10", title, abstract)
    add_paper(conn, "W11", title, abstract)
    db.add_edge(conn, "W10", "W1")
    db.add_edge(conn, "W10", "W2")
    conn.commit()

    stats = screening.rank_candidates(
        conn, ["1,3-dipolar cycloaddition of azomethine ylides"])

    connected = db.get_paper(conn, "W10")
    isolated = db.get_paper(conn, "W11")
    assert connected["priority"] > isolated["priority"]
    assert connected["co_citation"] == 2
    assert isolated["co_citation"] == 0
    assert stats["anchors"] == 2
    assert stats["cold_start"] is False
    assert stats["scored"] == 2
    assert stats["co_cited"] == 1
    assert [item["paper_id"] for item in stats["top"]][0] == "W10"
    # ranking only writes rows that are still unlabeled
    assert db.get_paper(conn, "W1")["priority"] is None


def test_rank_candidates_generic_noise_flagged_downweighted_never_deleted(env):
    workspace, conn = env
    add_anchor(conn, "W1")
    add_paper(conn, "W20", "Copper-catalyzed cycloaddition of ylides",
              "A mild method for the title reaction.")
    add_paper(conn, "W21", "Copper-catalyzed cycloaddition of ylides dataset",
              "A benchmark and software package for the title reaction.")
    db.add_edge(conn, "W20", "W1")
    db.add_edge(conn, "W21", "W1")
    conn.commit()
    before = paper_count(conn)

    stats = screening.rank_candidates(conn, [])

    clean = db.get_paper(conn, "W20")
    noisy = db.get_paper(conn, "W21")
    assert screening.parse_flags(clean["flags"]) == []
    noisy_flags = screening.parse_flags(noisy["flags"])
    assert {"dataset", "benchmark", "software", "package"} <= set(noisy_flags)
    assert noisy["priority"] < clean["priority"]
    assert stats["generic_flagged"] == 1
    # never deleted / never relabeled
    assert paper_count(conn) == before
    assert noisy["label"] is None


def test_rank_candidates_title_only_and_cold_start(env):
    workspace, conn = env
    add_paper(conn, "W30", "1,3-dipolar cycloaddition of azomethine ylides")
    add_anchor(conn, "W31")
    stats = screening.rank_candidates(
        conn, ["1,3-dipolar cycloaddition"], anchors=[])

    row = db.get_paper(conn, "W30")
    assert row["title_only"] == 1
    assert row["co_citation"] == 0
    assert row["priority"] > 0
    assert stats["cold_start"] is True
    assert stats["anchors"] == 0
    assert stats["title_only"] == 1


# ==========================================================================
# 2. next_batch / load_batch
# ==========================================================================

BATCH_ITEM_KEYS = {
    "paper_id", "title", "abstract", "title_only", "priority",
    "co_citation", "flags", "evidence_ceiling",
}


def test_next_batch_contract_file_and_event(env):
    workspace, conn = env
    add_paper(conn, "W1", "Cycloaddition paper one", "Abstract one.")
    add_paper(conn, "W2", "Cycloaddition paper two", "Abstract two.")
    add_paper(conn, "W3", "Cycloaddition paper three", "Abstract three.")
    label(conn, "W3", "EXCLUDE", "E0")
    screening.rank_candidates(conn, ["cycloaddition"])

    batch = screening.next_batch(conn, workspace, size=10)

    assert batch["schema"] == "litscout/batch/1"
    assert re.match(r"^B[0-9A-Za-z._-]+$", batch["batch_id"])
    assert batch["generated_at"]
    ids = [item["paper_id"] for item in batch["items"]]
    assert ids == ["W1", "W2"]           # W3 already labeled -> excluded
    for item in batch["items"]:
        assert set(item) == BATCH_ITEM_KEYS
        assert item["evidence_ceiling"] == "E1"
        assert item["title_only"] == 0
    path = workspace / screening.BATCHES_DIR / f"{batch['batch_id']}.json"
    assert path.exists()
    assert json.loads(path.read_text(encoding="utf-8")) == batch
    assert screening.load_batch(workspace, batch["batch_id"]) == batch

    events = read_events(workspace)
    created = [event for event in events if event["type"] == "batch_created"]
    assert len(created) == 1
    assert created[0]["batch_id"] == batch["batch_id"]
    assert created[0]["size"] == 2
    assert created[0]["paper_ids"] == ["W1", "W2"]


def test_next_batch_filters_and_no_percentage_cut(env):
    workspace, conn = env
    add_paper(conn, "W1", "Paper with abstract", "Some abstract.")
    add_paper(conn, "W2", "Paper without abstract")
    add_paper(conn, "W3", "Another paper", "Another abstract.")
    db.set_priority(conn, "W1", priority=0.9)
    db.set_priority(conn, "W2", priority=0.1)
    conn.commit()

    full = screening.next_batch(conn, workspace, size=10, rerank=False)
    assert {item["paper_id"] for item in full["items"]} == {"W1", "W2", "W3"}
    assert len(full["items"]) == 3  # no 12% hard cut

    titles_only_excluded = screening.next_batch(
        conn, workspace, size=10, include_title_only=False, rerank=False)
    assert [item["paper_id"] for item in titles_only_excluded["items"]] == [
        "W1", "W3"]
    assert titles_only_excluded["items"][0]["priority"] == 0.9

    capped = screening.next_batch(conn, workspace, size=10, max_items=1,
                                  rerank=False)
    assert len(capped["items"]) == 1

    filtered = screening.next_batch(conn, workspace, size=10,
                                    min_priority=0.5, rerank=False)
    assert [item["paper_id"] for item in filtered["items"]] == ["W1"]


def test_next_batch_auto_ranks_from_topic(env):
    """SKILL.md promises next-batch does the co-citation + text ordering."""
    workspace, conn = env
    (workspace / "topic.json").write_text(json.dumps({
        "topic": "1,3-dipolar cycloaddition",
        "queries": ["1,3-dipolar cycloaddition"],
    }), encoding="utf-8")
    add_paper(conn, "W1", "1,3-dipolar cycloaddition of azomethine ylides",
              "A silver-catalyzed cycloaddition is reported.")
    add_paper(conn, "W2", "Unrelated polymer chemistry",
              "Free-radical polymerization of styrene.")

    batch = screening.next_batch(conn, workspace, size=10)

    assert len(batch["items"]) == 2
    for item in batch["items"]:
        assert item["priority"] is not None
    assert batch["items"][0]["paper_id"] == "W1"
    assert (db.get_paper(conn, "W1")["priority"]
            > db.get_paper(conn, "W2")["priority"])


def test_next_batch_ids_unique_and_load_errors(env):
    workspace, conn = env
    add_paper(conn, "W1", "Paper", "Abstract.")
    first = screening.next_batch(conn, workspace, size=1)
    second = screening.next_batch(conn, workspace, size=1)
    assert first["batch_id"] != second["batch_id"]
    for item in second["items"]:
        assert item["paper_id"] == "W1"  # still unlabeled, may repeat

    with pytest.raises(FileNotFoundError):
        screening.load_batch(workspace, "B20260101T000000Z-nope00")
    with pytest.raises(ValueError):
        screening.load_batch(workspace, "../escape")


# ==========================================================================
# 3. validate_screening
# ==========================================================================

def _quote_env(conn):
    add_paper(conn, "W1",
              "Stereoselective 1,3-dipolar cycloaddition of azomethine ylides",
              "We describe a silver-catalyzed cycloaddition giving high yields.")
    add_paper(conn, "W2", "Review of 1,3-dipolar cycloaddition chemistry",
              "This review covers mechanistic studies.")
    add_paper(conn, "W5", "Context paper", "A background survey.")


def test_validate_accepts_valid_payload(env):
    workspace, conn = env
    _quote_env(conn)
    add_paper(conn, "W6", "Excluded paper", "No relation.")
    body = payload([
        judgment("W1", "DIRECT", "E1",
                 quote="silver-catalyzed cycloaddition"),
        # punctuation/case-insensitive quote against the title
        judgment("W2", "REVIEW", "E1",
                 quote="review of 1,3 dipolar cycloaddition"),
        judgment("W5", "SUPPORTING", "E1"),
        judgment("W6", "EXCLUDE", "E0"),
    ])
    assert screening.validate_screening(body, conn) == []


@pytest.mark.parametrize("mutate", [
    lambda body: body["judgments"][0].update(label="MAYBE"),
    lambda body: body["judgments"][0].pop("reason"),
    lambda body: body["judgments"][0].update(unknown_field=1),
    lambda body: body.update(batch_id="not-a-batch"),
    lambda body: body.update(judgments=[]),
    lambda body: body.update(extra_top_level=True),
])
def test_validate_schema_failures(env, mutate):
    workspace, conn = env
    _quote_env(conn)
    body = payload([judgment("W1", "DIRECT", "E1",
                             quote="silver-catalyzed cycloaddition")])
    mutate(body)
    errors = screening.validate_screening(body, conn)
    assert errors
    assert all(error["code"] == "schema" for error in errors)


def test_validate_rejects_unknown_labeled_and_duplicate(env):
    workspace, conn = env
    _quote_env(conn)
    label(conn, "W2", "DIRECT", "E1")
    body = payload([
        judgment("W1", "DIRECT", "E1", quote="silver-catalyzed"),
        judgment("W1", "DIRECT", "E1", quote="silver-catalyzed"),
        judgment("W999", "EXCLUDE", "E0"),
        judgment("W2", "EXCLUDE", "E0"),
    ])
    errors = screening.validate_screening(body, conn)
    codes = {error["code"] for error in errors}
    assert "duplicate_judgment" in codes
    assert "unknown_paper_id" in codes
    assert "already_labeled" in codes


def test_validate_quote_presence_and_locatability(env):
    workspace, conn = env
    _quote_env(conn)
    add_paper(conn, "W7", "Another paper", "Text without the magic phrase.")

    missing = screening.validate_screening(payload([
        judgment("W1", "DIRECT", "E1")]), conn)
    assert [error["code"] for error in missing] == ["missing_quote"]

    not_found = screening.validate_screening(payload([
        judgment("W1", "REVIEW", "E1", quote="phrase absent from the paper"),
    ]), conn)
    assert [error["code"] for error in not_found] == ["quote_not_found"]

    # a quote on a non-DIRECT/REVIEW label is optional but still checked
    bad_optional = screening.validate_screening(payload([
        judgment("W7", "SUPPORTING", "E1", quote="phrase absent here too"),
    ]), conn)
    assert [error["code"] for error in bad_optional] == ["quote_not_found"]

    # E0 never needs or checks a quote
    assert screening.validate_screening(payload([
        judgment("W1", "EXCLUDE", "E0", quote="anything at all"),
    ]), conn) == []

    # rubric §7: an E1 quote shorter than 8 normalized characters is not
    # evidence (it would match almost anything)
    too_short = screening.validate_screening(payload([
        judgment("W1", "DIRECT", "E1", quote="silver"),
    ]), conn)
    assert [error["code"] for error in too_short] == ["quote_too_short"]

    # lenient mode only relaxes locatability, not quote presence
    assert screening.validate_screening(payload([
        judgment("W1", "REVIEW", "E1", quote="phrase absent from the paper"),
    ]), conn, strict_quote=False) == []
    lenient_missing = screening.validate_screening(payload([
        judgment("W1", "DIRECT", "E1")]), conn, strict_quote=False)
    assert [error["code"] for error in lenient_missing] == ["missing_quote"]


def test_validate_fulltext_levels(env):
    workspace, conn = env
    _quote_env(conn)
    archive_root = workspace / "archive"
    bundle = archive_root / "W1"
    bundle.mkdir(parents=True)
    (bundle / "text.txt").write_text(
        "Full text: the silver-catalyzed cycloaddition proceeds in water.",
        encoding="utf-8")

    ok = screening.validate_screening(payload([
        judgment("W1", "DIRECT", "E2", quote="silver-catalyzed cycloaddition"),
    ]), conn, archive_root=archive_root)
    assert ok == []

    no_text = screening.validate_screening(payload([
        judgment("W2", "DIRECT", "E2", quote="This review covers"),
    ]), conn, archive_root=archive_root)
    assert [error["code"] for error in no_text] == ["unavailable_fulltext"]

    # strict_quote=False allows importing already-verified E2 judgements
    assert screening.validate_screening(payload([
        judgment("W2", "DIRECT", "E2", quote="This review covers"),
    ]), conn, archive_root=archive_root, strict_quote=False) == []

    # an empty text.txt (scanned PDF, no text layer) is "no full text"
    empty_bundle = archive_root / "W5"
    empty_bundle.mkdir(parents=True)
    (empty_bundle / "text.txt").write_text("   \n", encoding="utf-8")
    empty = screening.validate_screening(payload([
        judgment("W5", "SUPPORTING", "E2"),
    ]), conn, archive_root=archive_root)
    assert [error["code"] for error in empty] == ["unavailable_fulltext"]


def test_validate_fulltext_via_db_archive_path(env):
    workspace, conn = env
    _quote_env(conn)
    archive_dir = workspace / "archive" / "2020_Doe_JACS_W1"
    archive_dir.mkdir(parents=True)
    (archive_dir / "text.txt").write_text(
        "The reaction was run in toluene at 110 C.", encoding="utf-8")
    db.set_archive(conn, "W1", archive_path=str(archive_dir), full_text=1)
    conn.commit()

    errors = screening.validate_screening(payload([
        judgment("W1", "DIRECT", "E3", quote="run in toluene at 110 C"),
    ]), conn)  # no archive_root needed: papers.archive_path is authoritative
    assert errors == []

    mismatch = screening.validate_screening(payload([
        judgment("W1", "DIRECT", "E2", quote="a sentence that is absent"),
    ]), conn)
    assert [error["code"] for error in mismatch] == ["quote_not_found"]


def test_validate_e4_manual_quote_rules(env):
    workspace, conn = env
    _quote_env(conn)
    # E4 human-verified: quote may be absent, manual attestation is trusted
    assert screening.validate_screening(payload([
        judgment("W1", "DIRECT", "E4", source="manual"),
    ]), conn) == []
    assert screening.validate_screening(payload([
        judgment("W1", "DIRECT", "E4", quote="not machine locatable",
                 source="manual"),
    ]), conn) == []
    # a non-manual E4 quote is checked best-effort against what we have
    bad = screening.validate_screening(payload([
        judgment("W1", "DIRECT", "E4", quote="not machine locatable",
                 source="fulltext"),
    ]), conn)
    assert [error["code"] for error in bad] == ["quote_not_found"]


# ==========================================================================
# 4. apply_screening
# ==========================================================================

def test_apply_five_labels_syncs_legacy_status_and_writes_events(env):
    workspace, conn = env
    _quote_env(conn)
    add_paper(conn, "W6", "Excluded paper", "No relation.")
    add_paper(conn, "W7", "Uncertain paper", "Unclear from the abstract.")
    add_paper(conn, "W8", "Review paper", "A review of the field.")
    add_paper(conn, "W9", "Supporting methodology", "A useful method.")
    total_before = paper_count(conn)

    body = payload([
        judgment("W1", "DIRECT", "E1", quote="silver-catalyzed cycloaddition"),
        judgment("W8", "REVIEW", "E1", quote="A review of the field"),
        judgment("W9", "SUPPORTING", "E1"),
        judgment("W6", "EXCLUDE", "E0"),
        judgment("W7", "UNCERTAIN", "E1"),
    ], screened_by=None)
    result = screening.apply_screening(conn, body, workspace=workspace)

    assert result["applied"] == 5
    assert result["skipped"] == 0
    assert result["errors"] == []
    expected = {
        "W1": ("DIRECT", "CONFIRMED"),
        "W8": ("REVIEW", "CONFIRMED"),
        "W9": ("SUPPORTING", "REJECTED"),
        "W6": ("EXCLUDE", "REJECTED"),
        "W7": ("UNCERTAIN", "DEFERRED"),
    }
    for pid, (expected_label, expected_status) in expected.items():
        row = db.get_paper(conn, pid)
        assert row["label"] == expected_label
        assert row["evidence_level"] in db.EVIDENCE_LEVELS
        assert row["status"] == expected_status
        assert row["screened_at"]
        assert row["screened_by"] == "dsh"
        assert row["reason"]
    assert db.get_paper(conn, "W1")["evidence_quote"] == (
        "silver-catalyzed cycloaddition")
    assert result["counts"]["DIRECT"] == 1
    assert result["counts"]["REVIEW"] == 1
    assert result["counts"]["TOTAL"] == total_before
    assert paper_count(conn) == total_before  # nothing deleted

    events = [event for event in read_events(workspace)
              if event["type"] == "label_set"]
    assert len(events) == 5
    direct_event = next(event for event in events
                        if event["paper_id"] == "W1")
    assert direct_event["old_label"] is None
    assert direct_event["new_label"] == "DIRECT"
    assert direct_event["evidence_level"] == "E1"
    assert direct_event["batch_id"] == BATCH_ID
    assert direct_event["quote_len"] == len("silver-catalyzed cycloaddition")


def test_apply_is_atomic_when_validation_fails(env):
    workspace, conn = env
    _quote_env(conn)
    body = payload([
        judgment("W1", "DIRECT", "E1", quote="silver-catalyzed"),
        judgment("W2", "DIRECT", "E1", quote="not in the abstract"),
    ])
    result = screening.apply_screening(conn, body, workspace=workspace)
    assert result["applied"] == 0
    assert result["errors"]
    for pid in ("W1", "W2"):
        row = db.get_paper(conn, pid)
        assert row["label"] is None
        assert row["status"] == "PENDING"
    assert [event for event in read_events(workspace)
            if event["type"] == "label_set"] == []


def test_apply_does_not_migrate_legacy_confirmed(env):
    workspace, conn = env
    _quote_env(conn)
    add_paper(conn, "W10", "Legacy confirmed paper", "Old V0.1 acceptance.")
    db.set_decision(conn, "W10", "CONFIRMED", reason="LLM")
    conn.commit()
    assert db.get_paper(conn, "W10")["label"] is None

    # judging other papers never touches the legacy CONFIRMED row
    first = payload([judgment("W1", "EXCLUDE", "E0")])
    assert screening.apply_screening(conn, first, workspace=workspace)[
        "applied"] == 1
    legacy = db.get_paper(conn, "W10")
    assert legacy["label"] is None
    assert legacy["status"] == "CONFIRMED"

    # ...but an explicit judgement re-screens it
    second = payload([judgment("W10", "DIRECT", "E1",
                               quote="Old V0.1 acceptance")])
    result = screening.apply_screening(conn, second, workspace=workspace)
    assert result["applied"] == 1
    legacy = db.get_paper(conn, "W10")
    assert legacy["label"] == "DIRECT"
    assert legacy["status"] == "CONFIRMED"

    # and a second judgement of the same paper is refused
    third = payload([judgment("W10", "EXCLUDE", "E0")])
    rejected = screening.apply_screening(conn, third, workspace=workspace)
    assert rejected["applied"] == 0
    assert {error["code"] for error in rejected["errors"]} == {
        "already_labeled"}


def test_apply_uses_payload_screened_by(env):
    workspace, conn = env
    _quote_env(conn)
    body = payload([judgment("W1", "UNCERTAIN", "E1")],
                   screened_by="dsh-v4.1-flash")
    screening.apply_screening(conn, body, workspace=workspace)
    assert db.get_paper(conn, "W1")["screened_by"] == "dsh-v4.1-flash"
    event = [event for event in read_events(workspace)
             if event["type"] == "label_set"][-1]
    assert event["screened_by"] == "dsh-v4.1-flash"


# ==========================================================================
# 5. batch_screen (optional L1 path, fake LLM client -> offline)
# ==========================================================================

class FakeBatchLLM:
    """Returns one fixed JSON array for the paper ids found in the prompt."""

    def __init__(self, judgments_by_id, *, model="fake-llm"):
        self.judgments_by_id = judgments_by_id
        self.model = model
        self.calls = []

    def chat(self, messages, *, max_tokens=2000, temperature=None):
        self.calls.append(messages)
        text = messages[-1]["content"]
        ids = list(dict.fromkeys(re.findall(r"\bW\d+\b", text)))
        rows = []
        for pid in ids:
            rows.append(self.judgments_by_id.get(pid, {
                "paper_id": pid, "label": "EXCLUDE", "evidence_level": "E0",
                "reason": "Fake client default exclusion.",
            }))
        return {"text": json.dumps(rows),
                "usage": {"prompt_tokens": 10, "completion_tokens": 10,
                          "total_tokens": 20}}

    def usage(self):
        return {"calls": len(self.calls)}


def test_batch_screen_with_fake_client(env):
    workspace, conn = env
    add_paper(conn, "W1", "Cycloaddition report",
              "A silver-catalyzed cycloaddition was developed.")
    add_paper(conn, "W2", "Unrelated paper", "Something else entirely.")
    add_paper(conn, "W3", "Another report", "A copper-catalyzed variant.")
    topic = {
        "topic": "1,3-dipolar cycloaddition",
        "inclusion": ["reports a cycloaddition"],
        "exclusion": ["not chemistry"],
        "queries": ["1,3-dipolar cycloaddition"],
    }
    (workspace / "topic.json").write_text(json.dumps(topic), encoding="utf-8")
    conn.close()

    client = FakeBatchLLM({
        "W1": {"paper_id": "W1", "label": "DIRECT", "evidence_level": "E1",
               "reason": "Primary report of the title reaction.",
               "quote": "silver-catalyzed cycloaddition"},
        "W2": {"paper_id": "W2", "label": "EXCLUDE", "evidence_level": "E0",
               "reason": "Not about cycloadditions at all."},
        # ungrounded quote -> downgraded to E0, never fabricated
        "W3": {"paper_id": "W3", "label": "DIRECT", "evidence_level": "E1",
               "reason": "Variant of the title reaction.",
               "quote": "a phrase the abstract does not contain"},
    })
    summary = screening.batch_screen(workspace, batch_size=10, client=client)
    assert summary["applied"] == 3
    assert summary["batches"] == 1
    assert summary["errors"] == []
    assert summary["usage"] == {"calls": 1}

    conn = db.connect(workspace / db.DB_NAME, create=False)
    try:
        first = db.get_paper(conn, "W1")
        assert first["label"] == "DIRECT"
        assert first["evidence_level"] == "E1"
        assert first["evidence_quote"] == "silver-catalyzed cycloaddition"
        second = db.get_paper(conn, "W2")
        assert second["label"] == "EXCLUDE"
        third = db.get_paper(conn, "W3")
        assert third["label"] == "DIRECT"
        assert third["evidence_level"] == "E0"   # quote was ungrounded
        assert third["evidence_quote"] is None
    finally:
        conn.close()
    events = read_events(workspace)
    assert any(event["type"] == "batch_created" for event in events)
    assert len([event for event in events
                if event["type"] == "label_set"]) == 3


def test_batch_screen_accepts_conn_first_call_style(env):
    """litscout.py calls ``batch_screen(conn, workspace, ...)``."""
    workspace, conn = env
    add_paper(conn, "W1", "Cycloaddition report",
              "A silver-catalyzed cycloaddition was developed.")
    topic = {
        "topic": "1,3-dipolar cycloaddition",
        "queries": ["1,3-dipolar cycloaddition"],
    }
    (workspace / "topic.json").write_text(json.dumps(topic), encoding="utf-8")
    client = FakeBatchLLM({
        "W1": {"paper_id": "W1", "label": "DIRECT", "evidence_level": "E1",
               "reason": "Primary report of the title reaction.",
               "quote": "silver-catalyzed cycloaddition"},
    })
    summary = screening.batch_screen(conn, workspace, client=client)
    assert summary["applied"] == 1
    # the caller-owned connection must stay usable
    assert db.get_paper(conn, "W1")["label"] == "DIRECT"
    conn.commit()


def test_batch_screen_requires_existing_db(tmp_path):
    workspace = tmp_path / "empty"
    workspace.mkdir()
    with pytest.raises(FileNotFoundError):
        screening.batch_screen(workspace, client=FakeBatchLLM({}))
