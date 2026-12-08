#!/usr/bin/env python3
"""LitScout V0.3 · thin bridge to the *existing* full-text acquisition skill.

Full-text acquisition is deliberately NOT re-implemented here. The original
lit-organizer downloader (``scripts/download.py``: Sci-Hub mirror chain with an
OA / PMC-PoW fallback) remains the single acquisition implementation; this
module only

  1. pulls the PENDING acquisition queue out of the two-table DB
     (``acq_status`` is independent of ``label`` / ``evidence_level``),
  2. invokes ``download.py`` as a subprocess and records the exact command,
  3. hands downloaded PDFs to ``ingest_pdf.ingest_pdf`` (identity check,
     one-paper-one-folder archive, text.txt, E1→E2 support),
  4. marks genuinely failed DOIs as ``FAILED`` without touching screening.

Nothing is deleted; papers that fail stay in the DB for citation chasing.
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import db  # noqa: E402
import ingest_pdf  # noqa: E402

DEFAULT_LABELS = ("DIRECT", "REVIEW")


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _append_event(workspace, event):
    event = {"ts": _now_iso(), **event}
    with open(Path(workspace) / "events.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, ensure_ascii=False) + "\n")


def _doi_stem(doi):
    return doi.strip().replace("/", "_")


def queue_rows(conn, labels=DEFAULT_LABELS, *, limit=None,
               include_failed=False, dois=None):
    rows = db.iter_acq_queue(conn, labels, limit=None,
                             include_failed=include_failed)
    if dois:
        wanted = {db.normalize_doi(doi) for doi in dois if db.normalize_doi(doi)}
        rows = [row for row in rows if db.normalize_doi(row["doi"]) in wanted]
        if limit:
            rows = rows[:int(limit)]
    elif limit:
        rows = rows[:int(limit)]
    return rows


def read_dois_file(path):
    """Read a DOI list (one per line, ``#`` comments) and normalize it."""
    dois = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            dois.append(line)
    return dois


def write_queue(workspace, rows, *, txt_name="exports/fulltext_queue.txt",
                json_name="exports/fulltext_queue.jsonl"):
    """Write the DOI-only list consumed by the existing download skill."""
    workspace = Path(workspace)
    txt_path = Path(txt_name)
    if not txt_path.is_absolute():
        txt_path = workspace / txt_path
    json_path = Path(json_name)
    if not json_path.is_absolute():
        json_path = workspace / json_path
    txt_path.parent.mkdir(parents=True, exist_ok=True)
    dojs = [row["doi"] for row in rows if row["doi"]]
    txt_path.write_text("\n".join(dojs) + ("\n" if dojs else ""),
                        encoding="utf-8")
    json_path.write_text("".join(json.dumps({
        "paper_id": row["id"], "doi": row["doi"], "title": row["title"],
        "label": row["label"], "evidence_level": row["evidence_level"],
    }, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    return {"txt": str(txt_path), "json": str(json_path), "count": len(dojs)}


def run_download_skill(queue_path, out_dir, *, python=None, sleep=1.0,
                       log_path=None, timeout=3600):
    """Invoke the existing lit-organizer downloader (scripts/download.py)."""
    python = python or sys.executable
    download_py = SCRIPT_DIR / "download.py"
    if not download_py.exists():
        raise FileNotFoundError(f"existing full-text skill not found: {download_py}")
    cmd = [python, str(download_py), "--file", str(queue_path),
           "--out", str(out_dir), "--sleep", str(sleep)]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    output = (proc.stdout or "") + (proc.stderr or "")
    if log_path:
        Path(log_path).parent.mkdir(parents=True, exist_ok=True)
        Path(log_path).write_text(output, encoding="utf-8")
    return {"cmd": cmd, "returncode": proc.returncode,
            "stdout_tail": "\n".join(output.splitlines()[-30:])}


def _read_sidecar(meta_path):
    try:
        return json.loads(Path(meta_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def bridge_downloads(conn, workspace, downloads_dir, rows=None, *,
                     source="fulltext_skill", mark_failed=True,
                     dry_run=False):
    """Ingest downloaded PDFs and mark the rest of the queue FAILED."""
    workspace = Path(workspace)
    downloads_dir = Path(downloads_dir)
    rows = list(rows or [])
    by_doi = {db.normalize_doi(row["doi"]): row for row in rows if row["doi"]}
    by_stem = {_doi_stem(doi): doi for doi in by_doi if doi}

    acquired, failed, unmatched, errors = [], [], [], []
    pdfs = sorted(downloads_dir.glob("*.pdf")) if downloads_dir.exists() else []

    for pdf in pdfs:
        sidecar = pdf.with_suffix(".meta.json")
        meta = _read_sidecar(sidecar) if sidecar.exists() else {}
        doi = db.normalize_doi(meta.get("doi")) or by_stem.get(pdf.stem)
        row = by_doi.get(doi) if doi else None
        if row is None and doi:
            existing = db.get_by_doi(conn, doi)
            if existing is not None:
                row = {"id": existing["id"], "doi": doi}
        if row is None:
            unmatched.append({"file": pdf.name, "doi": doi})
            continue
        if dry_run:
            acquired.append({"paper_id": row["id"], "doi": doi,
                             "file": pdf.name, "dry_run": True})
            continue
        try:
            report = ingest_pdf.ingest_pdf(
                conn, workspace, row["id"], pdf,
                meta_path=str(sidecar) if sidecar.exists() else None,
                source=source)
            acquired.append({"paper_id": report["paper_id"],
                             "archive_path": report["archive_path"],
                             "verified": report["verified"],
                             "pages": report["pages"]})
        except Exception as exc:  # noqa: BLE001 - report, never abort the batch
            errors.append({"paper_id": row["id"], "doi": doi,
                           "file": pdf.name, "error": f"{type(exc).__name__}: {exc}"})

    acquired_ids = {item["paper_id"] for item in acquired}
    if mark_failed:
        for doi, row in by_doi.items():
            if row["id"] in acquired_ids:
                continue
            if any(item.get("doi") == doi for item in errors):
                detail = "ingest_error"
            else:
                detail = "fulltext_skill_miss"
            if dry_run:
                failed.append({"paper_id": row["id"], "doi": doi,
                               "detail": detail, "dry_run": True})
                continue
            previous = db.set_acquisition(conn, row["id"], "FAILED", detail=detail)
            failed.append({"paper_id": row["id"], "doi": doi,
                           "detail": detail, "previous": previous["acq_status"]})
            _append_event(workspace, {
                "type": "acq_result", "status": "failed",
                "paper_id": row["id"], "doi": doi, "detail": detail,
                "source": source})

    report = {
        "queued": len(rows), "pdfs_seen": len(pdfs),
        "acquired": acquired, "failed": failed,
        "unmatched": unmatched, "ingest_errors": errors,
        "source": source, "dry_run": bool(dry_run),
    }
    if not dry_run:
        _append_event(workspace, {
            "type": "acq_bridge", "source": source,
            "queued": len(rows), "pdfs_seen": len(pdfs),
            "acquired": len(acquired), "failed": len(failed),
            "unmatched": len(unmatched), "ingest_errors": len(errors)})
    return report


def fetch_fulltext(conn, workspace, *, labels=DEFAULT_LABELS, limit=None,
                   include_failed=False, dois=None, out_dir=None, python=None,
                   sleep=1.0, dry_run=False):
    """queue -> existing download skill -> bridge; one deterministic call."""
    workspace = Path(workspace)
    rows = queue_rows(conn, labels, limit=limit, include_failed=include_failed,
                      dois=dois)
    if not rows:
        return {"queued": 0, "message": "no PENDING full-text DOI in queue"}
    paths = write_queue(workspace, rows)
    downloads = Path(out_dir) if out_dir else workspace / "downloads"
    downloads.mkdir(parents=True, exist_ok=True)
    if dry_run:
        return {"queued": len(rows), **paths, "dry_run": True,
                "downloads": str(downloads)}
    skill = run_download_skill(
        paths["txt"], downloads, python=python, sleep=sleep,
        log_path=downloads / "fulltext_download.log")
    _append_event(workspace, {
        "type": "fulltext_skill_call", "skill": str(SCRIPT_DIR / "download.py"),
        "cmd": skill["cmd"], "returncode": skill["returncode"],
        "queued": len(rows)})
    bridge = bridge_downloads(conn, workspace, downloads, rows)
    return {"queued": len(rows), **paths, "downloads": str(downloads),
            "skill": skill, **bridge}
