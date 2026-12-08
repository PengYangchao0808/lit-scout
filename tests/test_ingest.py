#!/usr/bin/env python3
"""LitScout V0.2 · offline tests for the DSH PDF ingest helper."""

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import db  # noqa: E402
import ingest_pdf  # noqa: E402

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


def build_workspace(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    conn = db.connect(db.db_path(ws))
    db.upsert_paper(conn, {"id": "W1", "doi": "10.1000/abc",
                           "title": "Nitrone cycloaddition total synthesis",
                           "year": 2010})
    db.set_screening(conn, "W1", label="DIRECT", evidence_level="E1",
                     reason="seed", screened_by="test")
    return ws, conn


def test_ingest_archives_verified_pdf(tmp_path):
    ws, conn = build_workspace(tmp_path)
    pdf = make_pdf(tmp_path / "p.pdf",
                   "Nitrone cycloaddition total synthesis and scope 10.1000/abc")
    report = ingest_pdf.ingest_pdf(conn, ws, "W1", pdf)
    conn.commit()
    assert report["verified"] is True
    archive = ws / report["archive_path"]
    assert (archive / "paper.pdf").exists()
    assert (archive / "text.txt").read_text(encoding="utf-8").strip()
    meta = json.loads((archive / "paper.meta.json").read_text(encoding="utf-8"))
    assert meta["paper_id"] == "W1" and meta["verified"] is True
    row = db.get_paper(conn, "W1")
    assert row["archive_path"] == report["archive_path"]
    assert row["full_text"] == 1
    events = [json.loads(line) for line in
              (ws / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert any(event["type"] == "fetch_result" and event["status"] == "imported"
               for event in events)
    conn.close()


def test_ingest_requires_label(tmp_path):
    ws, conn = build_workspace(tmp_path)
    db.upsert_paper(conn, {"id": "W2", "title": "unscreened"})
    pdf = make_pdf(tmp_path / "p.pdf", "some text about chemistry and more text")
    with pytest.raises(ValueError):
        ingest_pdf.ingest_pdf(conn, ws, "W2", pdf)
    conn.close()


def test_ingest_rejects_non_pdf(tmp_path):
    ws, conn = build_workspace(tmp_path)
    bad = tmp_path / "not.pdf"
    bad.write_bytes(b"<html>nope</html>")
    with pytest.raises(ValueError):
        ingest_pdf.ingest_pdf(conn, ws, "W1", bad)
    conn.close()


def test_ingest_sidecar_si_and_idempotent_overwrite(tmp_path):
    ws, conn = build_workspace(tmp_path)
    pdf = make_pdf(tmp_path / "p.pdf",
                   "Nitrone cycloaddition total synthesis and scope 10.1000/abc")
    sidecar = tmp_path / "p.meta.json"
    sidecar.write_text(json.dumps({"year": 2011, "first_author": "Doe",
                                   "venue": "Tetrahedron",
                                   "doi": "10.1000/abc"}), encoding="utf-8")
    si = tmp_path / "si.pdf"
    si.write_bytes(pdf.read_bytes())
    report = ingest_pdf.ingest_pdf(conn, ws, "W1", pdf, meta_path=sidecar,
                                   si_paths=[si])
    conn.commit()
    assert report["si_status"] == "found_downloaded"
    assert "2011_Doe_Tetrahedron" in report["archive_path"]
    # re-ingest is allowed (explicit), still one archive dir and one DB row
    ingest_pdf.ingest_pdf(conn, ws, "W1", pdf, meta_path=sidecar, si_paths=[si])
    conn.commit()
    assert len([p for p in (ws / "archive").iterdir() if p.is_dir()]) == 1
    assert conn.execute("SELECT COUNT(*) FROM papers").fetchone()[0] == 1
    conn.close()
