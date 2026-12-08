#!/usr/bin/env python3
"""LitScout V0.2 · Phase 2 READ-BUNDLE — R1/R2/R3 reading slices.

Deep reading is expensive, so the agent never reads a whole PDF blindly. This
module turns an archived paper into three deterministic, page-anchored reading
slices plus page-level quality statistics:

  R1  first + last page            introduction / conclusions
  R2  continuous core body pages   skips the References section, token-budgeted
  R3  supporting information       SI PDF from the archive, else the
                                   "Supporting Information" section of the main
                                   text, else an explicit not_found marker

Every slice keeps literal ``[Page N]`` anchors (SI PDFs use ``[SI Page N]``) so
quotes used later in a Paper Card digest can be traced back to a page.

Archive layout (owned by ``scripts/fetch.py``, tolerated here when missing)::

    <workspace>/archive/{year}_{first_author}_{journal}_{short_id}/
        paper.pdf
        paper.meta.json
        text.txt
        si/                # optional supporting-information PDFs

Outputs::

    <workspace>/reads/<paper_id>/R1.md
    <workspace>/reads/<paper_id>/R2.md
    <workspace>/reads/<paper_id>/R3.md
    <workspace>/reads/<paper_id>/bundle.json
    <workspace>/reads/<paper_id>/pages.json

Hard rules:
  * offline: PyPDF2 only, no network calls;
  * read-only with respect to the database (write files only);
  * missing archive / PDF / SI is a recorded state, never an exception.

Usage:
  python3 scripts/read_bundle.py --workspace ./phobol --paper W123
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:      # allows `python scripts/read_bundle.py`
    sys.path.insert(0, str(SCRIPT_DIR))

import db  # noqa: E402

# ---------------- contract constants ----------------

READS_DIR = "reads"
ARCHIVE_DIR = "archive"

SLICE_NAMES = ("R1", "R2", "R3")

# A page with fewer characters than this cannot be read as text: it is either a
# scanned/image-only page or an empty template page -> needs multimodal render.
MIN_PAGE_CHARS = 80
# Token control: R2 / R3 are truncated at these character budgets.
R2_MAX_CHARS = 24000
R3_MAX_CHARS = 30000

RENDER_HINT = "chemdata_document render-page"

REFERENCES_HEADING_RE = re.compile(
    r"(?im)^[ \t]*(?:\d{1,2}[.)]?[ \t]*)?"
    r"(?:references|bibliography|literature\s+cited|works\s+cited|参考文献)"
    r"[ \t]*$")
SI_HEADING_RE = re.compile(
    r"supporting\s+information|supplementary\s+(?:information|materials|data)"
    r"|supporting\s+materials", re.I)
SCANNED_HINT_RE = re.compile(
    r"image[- ]only|scanned(?:\s+(?:page|copy|document|article|version))?"
    r"|ocr(?:'?d|ed)?\b|this\s+page\s+intentionally\s+left\s+blank"
    r"|text\s+not\s+available", re.I)

# archive meta sidecar keys are read case-insensitively; fetch.py may add more.
META_PAPER_ID_KEYS = ("paper_id", "id", "openalex_id", "work_id", "openalex")
META_TITLE_KEYS = ("title", "paper_title")
META_DOI_KEYS = ("doi", "DOI")
META_YEAR_KEYS = ("year", "publication_year", "published_year")
META_JOURNAL_KEYS = ("journal", "venue", "publication", "journal_name",
                     "container_title")
META_AUTHOR_KEYS = ("first_author", "author", "authors", "first_author_name")
FULLTEXT_FILENAMES = ("text.txt", "fulltext.txt", "full_text.txt", "text.md")


# --------------------------------------------------------------------------
# small file helpers
# --------------------------------------------------------------------------

def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _write_text(path, text):
    """Write UTF-8 with LF newlines (byte-stable across platforms)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def _write_json(path, payload):
    _write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _rel(workspace, path):
    """Workspace-relative POSIX path when possible, else absolute POSIX path."""
    try:
        return Path(path).resolve().relative_to(Path(workspace).resolve()).as_posix()
    except (ValueError, OSError):
        return Path(path).as_posix()


def read_text_file(path):
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


# --------------------------------------------------------------------------
# archive resolution (tolerates a missing / differently named archive)
# --------------------------------------------------------------------------

def _read_meta_file(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    out = {}
    for key, value in data.items():
        out.setdefault(str(key).lower(), value)
    # keep original-case aliases available for callers that ask for "DOI"
    for key, value in data.items():
        out[str(key)] = value
    return out


def read_archive_meta(archive_dir):
    """Read ``paper.meta.json`` (tolerates ``meta.json`` / ``*.meta.json``)."""
    if not archive_dir:
        return {}
    archive_dir = Path(archive_dir)
    if not archive_dir.is_dir():
        return {}
    candidates = [archive_dir / "paper.meta.json", archive_dir / "meta.json"]
    candidates += sorted(archive_dir.glob("*.meta.json"))
    for candidate in candidates:
        if candidate.is_file():
            return _read_meta_file(candidate)
    return {}


def meta_value(meta, *keys):
    """Case-tolerant lookup; empty strings are treated as missing (returns None)."""
    if not meta:
        return None
    for key in keys:
        if key in meta and meta[key] not in (None, ""):
            return meta[key]
        lowered = str(key).lower()
        for existing, value in meta.items():
            if str(existing).lower() == lowered and value not in (None, ""):
                return value
    return None


def _meta_paper_id(meta):
    value = meta_value(meta, *META_PAPER_ID_KEYS)
    normalized = db.normalize_id(value) if value else None
    return normalized or (str(value).strip() if value else None)


def _archive_path_from_db(workspace, paper_id):
    """Read ``papers.archive_path`` (set by fetch.py) without writing the DB."""
    import sqlite3
    dbfile = Path(workspace) / db.DB_NAME
    if not dbfile.is_file():
        return None
    conn = None
    try:
        conn = sqlite3.connect(str(dbfile))
        row = conn.execute(
            "SELECT archive_path FROM papers WHERE id = ?", (paper_id,)).fetchone()
    except sqlite3.Error:
        return None
    finally:
        if conn is not None:
            conn.close()
    return row[0] if row and row[0] else None


def resolve_archive_dir(workspace, paper_id, archive_root=None):
    """Locate one paper's archive directory; returns ``None`` when absent.

    Resolution order (most explicit first):
      1. ``<archive_root>/<paper_id>/``;
      2. ``archive/*/paper.meta.json`` whose recorded paper id matches;
      3. directory name suffix ``_<paper_id>`` (archive naming convention);
      4. the ``papers.archive_path`` column written by fetch.py.
    """
    workspace = Path(workspace)
    root = Path(archive_root) if archive_root else workspace / ARCHIVE_DIR
    pid = db.normalize_id(paper_id) or (str(paper_id) if paper_id else None)
    if pid and (root / pid).is_dir():
        return root / pid
    if root.is_dir():
        for child in sorted(root.iterdir()):
            if not child.is_dir():
                continue
            meta = read_archive_meta(child)
            if _meta_paper_id(meta) == pid:
                return child
        if pid:
            for child in sorted(root.iterdir()):
                if child.is_dir() and child.name.endswith("_" + pid):
                    return child
    if pid:
        recorded = _archive_path_from_db(workspace, pid)
        if recorded:
            candidate = Path(recorded)
            if not candidate.is_absolute():
                candidate = workspace / candidate
            if candidate.is_dir():
                return candidate
    return None


def find_archive_pdf(archive_dir):
    """Main PDF of an archive dir (``paper.pdf`` preferred)."""
    if not archive_dir:
        return None
    archive_dir = Path(archive_dir)
    if not archive_dir.is_dir():
        return None
    preferred = archive_dir / "paper.pdf"
    if preferred.is_file():
        return preferred
    pdfs = [p for p in sorted(archive_dir.glob("*.pdf"))
            if not p.name.lower().startswith("si")]
    return pdfs[0] if pdfs else None


def find_fulltext_text(archive_dir):
    """Archived ``text.txt`` (or accepted aliases); None when absent/empty."""
    if not archive_dir:
        return None
    archive_dir = Path(archive_dir)
    for name in FULLTEXT_FILENAMES:
        candidate = archive_dir / name
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate
    return None


def find_si_pdfs(archive_dir):
    """SI PDFs under ``<archive>/si/`` (sorted, deterministic)."""
    if not archive_dir:
        return []
    si_dir = Path(archive_dir) / "si"
    if not si_dir.is_dir():
        return []
    return sorted(path for path in si_dir.rglob("*.pdf") if path.is_file())


# --------------------------------------------------------------------------
# PDF text extraction + page quality
# --------------------------------------------------------------------------

def extract_pdf_pages(pdf_path, max_pages=None):
    """Extract per-page text with PyPDF2.

    Returns ``{"pages": [str, ...], "total": int, "error": str|None}``.
    ``total`` is the real document page count even when ``max_pages`` caps the
    number of extracted pages. Unreadable PDFs yield ``total=0`` + ``error``.
    """
    try:
        import PyPDF2
    except ImportError:                       # pragma: no cover - dependency guard
        return {"pages": [], "total": 0, "error": "PyPDF2_not_installed"}
    try:
        with open(pdf_path, "rb") as handle:
            reader = PyPDF2.PdfReader(handle)
            try:
                total = len(reader.pages)
            except TypeError:                 # very old PyPDF2 API
                total = len(reader.getNumPages())
            pages = []
            for index, page in enumerate(reader.pages):
                if max_pages is not None and index >= int(max_pages):
                    break
                try:
                    pages.append(page.extract_text() or "")
                except Exception:             # one broken page must not kill the paper
                    pages.append("")
        return {"pages": pages, "total": total, "error": None}
    except Exception as exc:                  # noqa: BLE001 - corrupt PDFs are data
        return {"pages": [], "total": 0,
                "error": f"{type(exc).__name__}: {exc}"}


def page_stats(text):
    """Page-level quality statistics used for the multimodal triage."""
    text = text or ""
    chars = len(text)
    letters = sum(1 for char in text if char.isalpha())
    ratio = round(1.0 - (letters / chars), 3) if chars else 1.0
    reason = None
    if chars < MIN_PAGE_CHARS:
        reason = "text_too_thin"
    elif SCANNED_HINT_RE.search(text) and chars < 1200:
        reason = "scanned_or_image_only"
    return {
        "chars": chars,
        "non_letter_ratio": ratio,
        "needs_multimodal": reason is not None,
        "reason": reason,
    }


def _is_references_page(text):
    return bool(REFERENCES_HEADING_RE.search(text or ""))


def _multimodal_entry(page, reason):
    return {"page": page, "reason": reason, "render_hint": RENDER_HINT}


# --------------------------------------------------------------------------
# slice assembly
# --------------------------------------------------------------------------

def _slice_header(name, paper_id, title, source, note):
    lines = [f"# {name} · {paper_id} · {title}",
             f"<!-- source: {source}; note: {note} -->", ""]
    return lines


def _render_pages(entries):
    """entries: list of (anchor, text) -> markdown body."""
    blocks = []
    for anchor, text in entries:
        blocks.append(f"[{anchor}]\n{text.rstrip()}")
    return "\n\n".join(blocks).rstrip() + "\n"


def _select_r2_pages(pages, references_start):
    """Continuous core-body pages between page 1 and the References section."""
    total = len(pages)
    last_page = total if total > 1 else 1
    candidates = [number for number in range(2, last_page)]
    if references_start:
        candidates = [number for number in candidates if number < references_start]
    selected, chars, truncated = [], 0, False
    for number in candidates:
        page_text = pages[number - 1]
        if selected and chars + len(page_text) > R2_MAX_CHARS:
            truncated = True
            break
        selected.append(number)
        chars += len(page_text)
    return selected, chars, truncated


def _build_r2(pages, references_start, paper_id, title, pdf_rel):
    selected, chars, truncated = _select_r2_pages(pages, references_start)
    note = f"core body pages {selected[0]}-{selected[-1]}" if selected else "no body pages"
    if references_start:
        note += f"; skipped References from page {references_start}"
    if truncated:
        note += f"; truncated at {R2_MAX_CHARS} chars"
    header = _slice_header("R2", paper_id, title, pdf_rel, note)
    if not selected:
        status = "not_found"
        content = "\n".join(header) + "\n(no core body pages: " + note + ")\n"
    else:
        status = "ok"
        body = _render_pages((f"Page {number}", pages[number - 1]) for number in selected)
        content = "\n".join(header) + "\n" + body
    return {
        "content": content,
        "pages": selected,
        "status": status,
        "source": "main_text" if selected else None,
        "chars": chars,
        "truncated": truncated,
        "note": note,
    }


def _build_r1(pages, paper_id, title, pdf_rel):
    total = len(pages)
    selected = [1, total] if total > 1 else ([1] if total else [])
    header = _slice_header("R1", paper_id, title, pdf_rel,
                           "first page + last page (introduction + conclusions)")
    if selected:
        content = "\n".join(header) + "\n" + _render_pages(
            (f"Page {number}", pages[number - 1]) for number in selected)
        status = "ok"
    else:
        content = "\n".join(header) + "\n(no extractable pages: PDF missing or unreadable)\n"
        status = "not_found"
    return {"content": content, "pages": selected, "status": status,
            "source": "main_text" if selected else None,
            "chars": sum(len(pages[number - 1]) for number in selected),
            "truncated": False,
            "note": "first page + last page" if selected else "pdf_missing"}


def _build_r3(pages, article_dir, paper_id, title, pdf_rel):
    si_pdfs = find_si_pdfs(article_dir)
    si_dir = Path(article_dir) / "si" if article_dir else None
    si_non_pdf = ([path.name for path in sorted(si_dir.rglob("*"))
                   if path.is_file() and path.suffix.lower() != ".pdf"]
                  if si_dir is not None and si_dir.is_dir() else [])
    header_note = ""
    entries, truncated = [], False
    if si_pdfs:
        remaining = R3_MAX_CHARS
        for pdf in si_pdfs:
            extracted = extract_pdf_pages(pdf)
            if extracted["error"]:
                header_note += f"SI unreadable ({pdf.name}): {extracted['error']}; "
                continue
            for number, text in enumerate(extracted["pages"], 1):
                anchor = (f"SI Page {number}" if len(si_pdfs) == 1
                          else f"SI {pdf.stem} Page {number}")
                if entries and remaining - len(text) < 0:
                    truncated = True
                    break
                entries.append((anchor, text))
                remaining -= len(text)
        status = "ok" if entries else "not_found"
        source = "si_pdf"
        note = f"SI PDFs: {', '.join(pdf.name for pdf in si_pdfs)}"
    else:
        si_page = None
        for number, text in enumerate(pages, 1):
            if SI_HEADING_RE.search(text or ""):
                si_page = number
                break
        if si_page is not None:
            source = "main_text"
            status = "ok"
            remaining = R3_MAX_CHARS
            for number in range(si_page, len(pages) + 1):
                text = pages[number - 1]
                if entries and remaining - len(text) < 0:
                    truncated = True
                    break
                entries.append((f"Page {number}", text))
                remaining -= len(text)
            note = (f"no SI PDF in archive; sliced the Supporting Information "
                    f"section from main-text page {si_page}")
        else:
            source = None
            status = "not_found"
            note = "no SI PDF in archive and no 'Supporting Information' section in the main text"
    if si_pdfs and not any(text for _, text in entries):
        header_note += ("SI PDF has no extractable text layer (scanned); render its "
                        "pages with " + RENDER_HINT + "; ")
    if not si_pdfs and si_non_pdf:
        header_note += ("SI dir holds non-PDF files that were not sliced: "
                        + ", ".join(si_non_pdf) + "; ")
    if header_note:
        note = note + "; " + header_note.rstrip("; ")
    if truncated:
        note += f"; truncated at {R3_MAX_CHARS} chars"
    header = _slice_header("R3", paper_id, title, pdf_rel, note)
    if status == "ok":
        content = "\n".join(header) + "\n" + _render_pages(entries)
    else:
        content = "\n".join(header) + "\n(not_found: " + note + ")\n"
    return {"content": content, "pages": [int(entry[0].split()[-1]) for entry in entries],
            "status": status, "source": source,
            "chars": sum(len(text) for _, text in entries),
            "truncated": truncated, "note": note,
            "si_files": [pdf.name for pdf in si_pdfs],
            "si_non_pdf": si_non_pdf}


# --------------------------------------------------------------------------
# public API
# --------------------------------------------------------------------------

def build_bundle(workspace, paper_id, *, slices=SLICE_NAMES, archive_root=None,
                 max_pages=None):
    """Build R1/R2/R3 reading slices for one archived paper.

    Never raises for missing archive/PDF/SI: the bundle records
    ``full_text_available``/slice ``status`` instead. Returns the parsed
    ``bundle.json`` payload (all paths workspace-relative POSIX strings).
    """
    workspace = Path(workspace)
    pid = db.normalize_id(paper_id) or str(paper_id)
    requested = tuple(name for name in slices if name in SLICE_NAMES)
    unknown = [name for name in slices if name not in SLICE_NAMES]
    warnings = []
    if unknown:
        warnings.append(f"unknown slices ignored: {unknown}")

    archive_dir = resolve_archive_dir(workspace, pid, archive_root=archive_root)
    meta = read_archive_meta(archive_dir)
    title = meta_value(meta, *META_TITLE_KEYS) or ""
    pdf_path = find_archive_pdf(archive_dir)
    text_path = find_fulltext_text(archive_dir)

    pages, pages_total, pdf_error = [], 0, None
    if pdf_path is not None:
        extracted = extract_pdf_pages(pdf_path, max_pages=max_pages)
        pages = extracted["pages"]
        pages_total = extracted["total"]
        pdf_error = extracted["error"]
        if pdf_error:
            warnings.append(f"PDF unreadable: {pdf_error}")
    elif archive_dir is not None:
        warnings.append("archive dir has no main PDF")
    else:
        warnings.append("no archive dir for this paper")

    text_chars = len(read_text_file(text_path)) if text_path is not None else 0
    extracted_chars = sum(len(page) for page in pages)
    # Any machine-readable text counts; an empty text.txt (scanned PDF) does not.
    full_text_available = max(text_chars, extracted_chars) > 0

    # per-page statistics + multimodal triage
    per_page = []
    needs_multimodal = []
    for number, page_text in enumerate(pages, 1):
        stats = page_stats(page_text)
        is_references = _is_references_page(page_text)
        per_page.append({"page": number, "chars": stats["chars"],
                         "non_letter_ratio": stats["non_letter_ratio"],
                         "is_references": is_references,
                         "needs_multimodal": stats["needs_multimodal"],
                         "reason": stats["reason"]})
        if stats["needs_multimodal"]:
            needs_multimodal.append(_multimodal_entry(number, stats["reason"]))

    references_start = None
    for entry in per_page:
        if entry["is_references"] and entry["page"] > 1:
            references_start = entry["page"]
            break

    pdf_rel = _rel(workspace, pdf_path) if pdf_path else None
    read_dir = workspace / READS_DIR / pid
    builders = {
        "R1": lambda: _build_r1(pages, pid, title, pdf_rel),
        "R2": lambda: _build_r2(pages, references_start, pid, title, pdf_rel),
        "R3": lambda: _build_r3(pages, archive_dir, pid, title, pdf_rel),
    }
    slice_payloads, slices_paths = {}, {}
    for name in requested:
        payload = builders[name]()
        path = read_dir / f"{name}.md"
        _write_text(path, payload.pop("content"))
        payload["path"] = _rel(workspace, path)
        slice_payloads[name] = payload
        slices_paths[name] = payload["path"]

    generated_at = _now_iso()
    bundle = {
        "paper_id": pid,
        "generated_at": generated_at,
        "archive_dir": _rel(workspace, archive_dir) if archive_dir else None,
        "pdf_path": pdf_rel,
        "text_path": _rel(workspace, text_path) if text_path else None,
        "pages_total": pages_total,
        "pages_extracted": len(pages),
        "max_pages": max_pages,
        "full_text_available": full_text_available,
        "references_start_page": references_start,
        "slices": slice_payloads,
        "slices_paths": slices_paths,
        "per_page": per_page,
        "needs_multimodal": needs_multimodal,
        "warnings": warnings,
    }

    pages_payload = {
        "paper_id": pid,
        "generated_at": generated_at,
        "pages_total": pages_total,
        "pages": [{"page": entry["page"], "text": pages[entry["page"] - 1]}
                  for entry in per_page],
        "needs_multimodal": needs_multimodal,
    }
    _write_json(read_dir / "pages.json", pages_payload)
    _write_json(read_dir / "bundle.json", bundle)
    return bundle


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def build_parser():
    parser = argparse.ArgumentParser(
        description="LitScout V0.2 read-bundle: build R1/R2/R3 page-anchored "
                    "reading slices for one archived paper (offline).")
    parser.add_argument("--workspace", default=".", help="workspace dir")
    parser.add_argument("--paper", required=True, help="OpenAlex Work ID (W...)")
    parser.add_argument("--slices", default=None,
                        help="comma separated subset of R1,R2,R3 (default all)")
    parser.add_argument("--max-pages", type=int, default=None,
                        help="cap the number of PDF pages extracted")
    parser.add_argument("--json", action="store_true",
                        help="print the whole bundle (default: summary)")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    slices = tuple(args.slices.split(",")) if args.slices else SLICE_NAMES
    bundle = build_bundle(args.workspace, args.paper, slices=slices,
                          max_pages=args.max_pages)
    if args.json:
        print(json.dumps(bundle, ensure_ascii=False, indent=2))
    else:
        print(json.dumps({key: value for key, value in bundle.items()
                          if key != "per_page"}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
