#!/usr/bin/env python3
"""LitScout V0.3 · offline tests for DSH web leads + full-text acquisition bridge.

Covers the two V0.3 promises:
  * leads found with DSH native search are persisted/de-duplicated in the same
    two tables without pretending an OpenAlex Work ID exists;
  * screening state (label / evidence_level) and full-text acquisition state
    (PENDING / ACQUIRED / FAILED) are decoupled, and the existing lit-organizer
    download skill is the only acquisition implementation.
"""

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import db  # noqa: E402
import fulltext_bridge  # noqa: E402

PyPDF2 = pytest.importorskip("PyPDF2")


def make_pdf(path, text):
    from PyPDF2 import PdfWriter
    from PyPDF2.generic import DecodedStreamObject, DictionaryObject, NameObject

    path = Path(path)
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    page = writer.pages[0]
    content = DecodedStreamObject()
    safe = text.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")
    content.set_data(("BT /F1 14 Tf 72 720 Td (%s) Tj ET" % safe).encode("latin-1"))
    page[NameObject("/Contents")] = writer._add_object(content)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    font_ref = writer._add_object(font)
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref}),
    })
    with open(path, "wb") as handle:
        writer.write(handle)
    return path


def new_workspace(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    conn = db.connect(db.db_path(ws))
    return ws, conn


def add_screened(conn, pid="W1", doi="10.1000/abc", label="DIRECT",
                 title="Nitrone cycloaddition total synthesis", year=2010):
    db.upsert_paper(conn, {"id": pid, "doi": doi, "title": title, "year": year})
    db.set_screening(conn, pid, label=label, evidence_level="E1",
                     reason="test", screened_by="test")
    return pid


# ---------------------------------------------------------------------------
# lead persistence
# ---------------------------------------------------------------------------

def test_upsert_lead_with_doi_gets_synthetic_id(tmp_path):
    ws, conn = new_workspace(tmp_path)
    pid, action = db.upsert_lead(conn, {
        "title": "Catalytic asymmetric nitrone cycloaddition",
        "doi": "https://doi.org/10.1021/JA1234567",
        "year": 2019, "url": "https://pubs.acs.org/doi/10.1021/JA1234567",
    }, source="dsh_web")
    conn.commit()
    assert action == "inserted"
    assert pid == "DOI:10.1021/ja1234567"
    row = db.get_paper(conn, pid)
    assert row["source"] == "dsh_web"
    assert row["source_url"].startswith("https://pubs.acs.org")
    assert row["acq_status"] == "PENDING"
    assert row["label"] is None          # screening stays explicit
    conn.close()


def test_upsert_lead_dedupes_existing_doi(tmp_path):
    ws, conn = new_workspace(tmp_path)
    add_screened(conn, pid="W1", doi="10.1000/abc")
    pid, action = db.upsert_lead(conn, {
        "title": "Nitrone cycloaddition total synthesis",
        "doi": "10.1000/ABC", "url": "https://example.org/paper"})
    conn.commit()
    assert action == "merged_doi"
    assert pid == "W1"
    assert db.count_by_status(conn)["TOTAL"] == 1
    row = db.get_paper(conn, "W1")
    assert row["label"] == "DIRECT"      # dedupe must not disturb screening
    assert row["source"] == "dsh_web"
    conn.close()


def test_upsert_lead_without_doi_is_stable(tmp_path):
    ws, conn = new_workspace(tmp_path)
    lead = {"title": "Huisgen reaction in water", "year": 2008}
    pid1, action1 = db.upsert_lead(conn, lead)
    pid2, action2 = db.upsert_lead(conn, dict(lead))
    conn.commit()
    assert action1 == "inserted" and action2 == "exists"
    assert pid1 == pid2 and pid1.startswith("LEAD-")
    assert db.count_by_status(conn)["TOTAL"] == 1
    conn.close()


def test_upsert_lead_requires_title(tmp_path):
    ws, conn = new_workspace(tmp_path)
    assert db.upsert_lead(conn, {"doi": "10.1000/abc"}) == (None, "invalid")
    conn.close()


def test_screening_accepts_synthetic_lead_ids(tmp_path):
    import screening

    ws, conn = new_workspace(tmp_path)
    abstract = ("This review discusses the intramolecular cycloaddition of "
                "nitrones in the total synthesis of natural products.")
    pid, action = db.upsert_lead(conn, {
        "title": "Intramolecular nitrone cycloaddition in total synthesis",
        "doi": "10.1000/xyz", "abstract": abstract})
    conn.commit()
    assert action == "inserted" and pid.startswith("DOI:")

    payload = {"schema": "litscout/screening/1", "batch_id": "B-v03-test",
               "judgments": [{
                   "paper_id": pid, "label": "REVIEW", "evidence_level": "E1",
                   "reason": "review of nitrone cycloadditions",
                   "quote": "intramolecular cycloaddition of nitrones in the total "
                            "synthesis of natural products"}]}
    assert screening.validate_screening(payload, conn) == []
    report = screening.apply_screening(conn, payload, workspace=ws)
    assert report["applied"] == 1
    assert db.get_paper(conn, pid)["label"] == "REVIEW"
    conn.close()


# ---------------------------------------------------------------------------
# decoupled acquisition queue
# ---------------------------------------------------------------------------

def test_acq_queue_only_screened_pending_with_doi(tmp_path):
    ws, conn = new_workspace(tmp_path)
    add_screened(conn, pid="W1", doi="10.1000/abc", label="DIRECT")
    add_screened(conn, pid="W2", doi="10.1000/def", label="REVIEW")
    add_screened(conn, pid="W3", doi="10.1000/ghi", label="SUPPORTING")
    db.upsert_paper(conn, {"id": "W4", "doi": "10.1000/jkl",
                           "title": "unlabeled"})
    db.upsert_paper(conn, {"id": "W5", "title": "no doi", "year": 2001})
    db.set_screening(conn, "W5", label="DIRECT", evidence_level="E1",
                     screened_by="test")
    conn.commit()

    ids = [row["id"] for row in db.iter_acq_queue(conn)]
    assert ids == ["W1", "W2"]           # no unlabeled, no SUPPORTING, no DOI-less

    db.set_acquisition(conn, "W1", "ACQUIRED")
    db.set_acquisition(conn, "W2", "FAILED")
    conn.commit()
    assert [row["id"] for row in db.iter_acq_queue(conn)] == []
    assert [row["id"] for row in db.iter_acq_queue(
        conn, include_failed=True)] == ["W2"]
    counts = db.count_acq(conn)
    assert counts["ACQUIRED"] == 1 and counts["FAILED"] == 1
    conn.close()


def test_acquisition_does_not_touch_screening(tmp_path):
    ws, conn = new_workspace(tmp_path)
    add_screened(conn, pid="W1")
    previous = db.set_acquisition(conn, "W1", "FAILED", detail="paywall")
    conn.commit()
    row = db.get_paper(conn, "W1")
    assert previous["acq_status"] is None
    assert row["acq_status"] == "FAILED"
    assert row["acq_detail"] == "paywall"
    assert row["label"] == "DIRECT" and row["evidence_level"] == "E1"
    with pytest.raises(ValueError):
        db.set_acquisition(conn, "W1", "BOGUS")
    conn.close()


def test_write_queue_is_doi_only(tmp_path):
    ws, conn = new_workspace(tmp_path)
    add_screened(conn, pid="W1", doi="10.1000/abc")
    conn.commit()
    rows = db.iter_acq_queue(conn)
    written = fulltext_bridge.write_queue(ws, rows)
    text = Path(written["txt"]).read_text(encoding="utf-8")
    assert text.strip() == "10.1000/abc"
    meta = [json.loads(line) for line in
            Path(written["json"]).read_text(encoding="utf-8").splitlines()]
    assert meta == [{"paper_id": "W1", "doi": "10.1000/abc",
                     "title": "Nitrone cycloaddition total synthesis",
                     "label": "DIRECT", "evidence_level": "E1"}]
    conn.close()


# ---------------------------------------------------------------------------
# bridge: existing download skill output -> archive -> ACQUIRED / FAILED
# ---------------------------------------------------------------------------

def test_bridge_ingests_pdf_and_marks_failed(tmp_path):
    ws, conn = new_workspace(tmp_path)
    add_screened(conn, pid="W1", doi="10.1000/abc",
                 title="Nitrone cycloaddition total synthesis")
    add_screened(conn, pid="W2", doi="10.1000/miss",
                 title="Unavailable azomethine ylide paper")
    conn.commit()
    rows = db.iter_acq_queue(conn)

    downloads = tmp_path / "downloads"
    downloads.mkdir()
    make_pdf(downloads / "10.1000_abc.pdf",
             "Nitrone cycloaddition total synthesis and scope 10.1000/abc")
    report = fulltext_bridge.bridge_downloads(conn, ws, downloads, rows)
    conn.commit()

    assert report["queued"] == 2
    assert [item["paper_id"] for item in report["acquired"]] == ["W1"]
    assert [item["paper_id"] for item in report["failed"]] == ["W2"]
    row = db.get_paper(conn, "W1")
    assert row["full_text"] == 1 and row["acq_status"] == "ACQUIRED"
    assert row["label"] == "DIRECT"      # evidence unchanged by acquisition
    assert (ws / row["archive_path"] / "text.txt").exists()
    assert db.get_paper(conn, "W2")["acq_status"] == "FAILED"
    assert db.get_paper(conn, "W2")["label"] == "DIRECT"

    events = [json.loads(line) for line in
              (ws / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert any(event["type"] == "acq_bridge" for event in events)
    assert sum(1 for event in events
               if event["type"] == "acq_result") == 1
    conn.close()


def test_fetch_fulltext_calls_existing_skill(monkeypatch, tmp_path):
    ws, conn = new_workspace(tmp_path)
    add_screened(conn, pid="W1", doi="10.1000/abc")
    conn.commit()

    calls = {}

    def fake_run(queue_path, out_dir, **kwargs):
        calls["queue"] = Path(queue_path)
        calls["out"] = Path(out_dir)
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        make_pdf(Path(out_dir) / "10.1000_abc.pdf",
                 "Nitrone cycloaddition total synthesis 10.1000/abc")
        return {"cmd": ["download.py"], "returncode": 0, "stdout_tail": "ok"}

    monkeypatch.setattr(fulltext_bridge, "run_download_skill", fake_run)
    report = fulltext_bridge.fetch_fulltext(conn, ws)
    conn.commit()

    assert calls["queue"].name == "fulltext_queue.txt"
    assert report["queued"] == 1
    assert report["skill"]["returncode"] == 0
    assert [item["paper_id"] for item in report["acquired"]] == ["W1"]
    events = [json.loads(line) for line in
              (ws / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert any(event["type"] == "fulltext_skill_call" for event in events)
    assert db.get_paper(conn, "W1")["acq_status"] == "ACQUIRED"
    conn.close()
