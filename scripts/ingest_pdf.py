#!/usr/bin/env python3
"""LitScout V0.2 · ingest a DSH-obtained PDF into the per-paper archive.

The DSH agent is allowed (and expected) to locate open-access full texts with
its native web search / fetch tools. This module is the deterministic归档 step:
identity verification (DOI or title), one-paper-one-folder layout, text cache
for quote validation, SI attachment, DB update and an audit event.

It is also used to migrate the 5 PDFs produced by LitScout V0.1 into the V0.2
`archive/` layout, so frozen assets are reused instead of re-downloaded.

Layout::

    <workspace>/archive/{year}_{first_author}_{journal}_{short_id}/
        paper.pdf
        paper.meta.json
        text.txt
        si/            (optional)

Usage:
    python scripts/ingest_pdf.py --workspace <ws> --paper W123 --pdf ./x.pdf
    python scripts/ingest_pdf.py --workspace <ws> --paper W123 --pdf ./x.pdf \
        --meta ./x.meta.json --si ./si1.pdf --si ./si2.docx
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import db  # noqa: E402
import fetch  # noqa: E402

KNOWN_SI_SUFFIXES = {".pdf", ".docx", ".doc", ".xlsx", ".xls", ".zip",
                     ".txt", ".csv", ".cif", ".mol"}


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _is_pdf(data):
    return isinstance(data, (bytes, bytearray)) and data[:5] == b"%PDF-"


def _rel(path, base):
    try:
        return str(Path(path).resolve().relative_to(Path(base).resolve()))
    except ValueError:
        return str(path)


def _meta_from_sidecar(path):
    if not path:
        return {}
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return {
        "year": payload.get("year"),
        "first_author": payload.get("first_author"),
        "journal": payload.get("venue") or payload.get("journal"),
        "title": payload.get("title"),
        "doi": payload.get("doi"),
    }


def _append_event(workspace, event):
    event = {"ts": _now_iso(), **event}
    path = Path(workspace) / "events.jsonl"
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, ensure_ascii=False) + "\n")


def ingest_pdf(conn, workspace, paper_id, pdf_path, *, si_paths=(), meta_path=None,
               source="dsh_manual", force=False):
    """Verify + archive one PDF. Returns a report dict (raises on fatal errors)."""
    workspace = Path(workspace).resolve()
    paper_id = db.normalize_id(paper_id) or paper_id
    row = db.get_paper(conn, paper_id)
    if row is None:
        raise KeyError(f"unknown paper id: {paper_id}")
    if not row["label"]:
        raise ValueError(
            f"{paper_id} has no V0.2 label yet; screen it before fetching full text")

    pdf_path = Path(pdf_path)
    data = pdf_path.read_bytes()
    if not _is_pdf(data):
        raise ValueError(f"not a PDF file: {pdf_path}")

    sidecar = _meta_from_sidecar(meta_path)
    pages = fetch.extract_pdf_pages(data)
    identity = fetch.check_identity(pages, row["doi"], row["title"])
    if identity["verified"] is False and not force:
        raise ValueError(
            f"identity mismatch for {paper_id} ({identity['reason']}); "
            "pass force=True only after manual inspection")

    title = row["title"]
    year = sidecar.get("year") or row["year"] or "Unknown"
    first_author = sidecar.get("first_author") or "Unknown"
    journal = sidecar.get("journal") or "Unknown"
    directory = Path(fetch.archive_dirname(year, first_author, journal, paper_id))
    archive_dir = workspace / "archive" / directory
    archive_dir.mkdir(parents=True, exist_ok=True)

    (archive_dir / "paper.pdf").write_bytes(data)
    (archive_dir / "text.txt").write_text("\n".join(pages), encoding="utf-8")
    si_saved = []
    if si_paths:
        si_dir = archive_dir / "si"
        si_dir.mkdir(exist_ok=True)
        for item in si_paths:
            si_file = Path(item)
            if not si_file.exists() or si_file.suffix.lower() not in KNOWN_SI_SUFFIXES:
                continue
            target = si_dir / si_file.name
            target.write_bytes(si_file.read_bytes())
            si_saved.append({"file": _rel(target, archive_dir),
                             "bytes": target.stat().st_size,
                             "source": "dsh"})
    si_status = "found_downloaded" if si_saved else "none"
    meta = {
        "paper_id": paper_id,
        "openalex_id": paper_id,
        "doi": row["doi"],
        "title": title,
        "year": row["year"],
        "journal": sidecar.get("journal"),
        "first_author": sidecar.get("first_author"),
        "label": row["label"],
        "evidence_level": row["evidence_level"],
        "archive_dir": str(directory),
        "source_chain": [{"source": source, "status": "imported",
                          "file": pdf_path.name}],
        "verified": identity["verified"],
        "verified_by": identity["verified_by"],
        "verification_reason": identity["reason"],
        "si_status": si_status,
        "si_files": si_saved,
        "pdf_bytes": len(data),
        "pages_total": len(pages),
        "fetched_at": _now_iso(),
    }
    (archive_dir / "paper.meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    rel_archive = _rel(archive_dir, workspace)
    db.set_archive(conn, paper_id, archive_path=rel_archive, full_text=1)
    db.set_acquisition(conn, paper_id, "ACQUIRED", detail=source)
    _append_event(workspace, {
        "type": "fetch_result", "status": "imported", "paper_id": paper_id,
        "doi": row["doi"], "archive_path": rel_archive, "source": source,
        "verified": identity["verified"], "verified_by": identity["verified_by"],
        "si_status": si_status, "si_files": len(si_saved),
        "bytes": len(data), "pages": len(pages),
        "acq_status": "ACQUIRED"})
    return {
        "paper_id": paper_id,
        "archive_path": rel_archive,
        "verified": identity["verified"],
        "verified_by": identity["verified_by"],
        "pages": len(pages),
        "text_chars": len("\n".join(pages)),
        "si_status": si_status,
        "si_files": len(si_saved),
        "acq_status": "ACQUIRED",
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description="Ingest a DSH-obtained PDF into archive/")
    ap.add_argument("--workspace", default=".")
    ap.add_argument("--paper", required=True, help="OpenAlex work id, e.g. W123")
    ap.add_argument("--pdf", required=True)
    ap.add_argument("--meta", default=None, help="V0.1 .meta.json sidecar (optional)")
    ap.add_argument("--si", action="append", default=[])
    ap.add_argument("--source", default="dsh_manual")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args(argv)
    conn, _paths = None, None
    try:
        conn = db.connect(db.db_path(args.workspace))
        report = ingest_pdf(
            conn, args.workspace, args.paper, args.pdf,
            si_paths=args.si, meta_path=args.meta,
            source=args.source, force=args.force)
        conn.commit()
    finally:
        if conn is not None:
            conn.close()
    print(json.dumps({**report, "ok": True}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
