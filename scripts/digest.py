#!/usr/bin/env python3
"""LitScout V0.2 · Phase 2 DIGEST — Paper Card (7 fields) validation and save.

The Paper Card is the frozen V0.2 deep-read artifact. It has exactly seven
top-level fields, validated against ``schemas/digest.schema.json``:

    metadata / relevance / core_theme / research_profile / key_findings /
    data_inventory / new_leads

Saving a digest (``save_digest``):
  1. schema-validates the payload (jsonschema draft-07, additionalProperties
     false everywhere);
  2. enforces the evidence red lines:
       * E2/E3/E4 require an archived full text (``text.txt``) and a
         ``relevance.quote`` that is locatable in that text (NFKC + case/
         punctuation/whitespace-insensitive substring, same normalization as
         screening.py) —— otherwise the save is refused;
       * the payload is never "repaired": missing chemical data stays
         null / reported=false, nothing is invented;
  3. writes ``<archive_dir>/digest.json`` + human-readable ``digest.md``;
  4. updates ``papers.archive_path / digest_path / full_text`` via
     ``db.set_archive``;
  5. applies label / evidence_level changes **only when** ``upgrade=True``
     (via ``db.set_screening``) and appends every change to
     ``<workspace>/events.jsonl`` (``digest_saved`` / ``label_change`` /
     ``evidence_upgrade``).

Usage:
  python3 scripts/digest.py --workspace ./phobol --paper W123 --input card.json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:      # allows `python scripts/digest.py`
    sys.path.insert(0, str(SCRIPT_DIR))

import db  # noqa: E402
import read_bundle  # noqa: E402

SCHEMA_PATH = Path(__file__).resolve().parents[1] / "schemas" / "digest.schema.json"

DIGEST_FIELDS = ("metadata", "relevance", "core_theme", "research_profile",
                 "key_findings", "data_inventory", "new_leads")
DIGEST_JSON_NAME = "digest.json"
DIGEST_MD_NAME = "digest.md"
FALLBACK_DIGEST_DIR = "digests"
EVENTS_FILE = "events.jsonl"

# E2+ means "the machine read the full text": those levels cannot be claimed
# without a non-empty archived text.txt and a locatable quote.
FULLTEXT_LEVELS = ("E2", "E3", "E4")
MIN_QUOTE_CHARS = 8

_WORD_SPLIT_RE = re.compile(r"[^\w]+", re.UNICODE)
_SCHEMA_CACHE = {}


# --------------------------------------------------------------------------
# errors
# --------------------------------------------------------------------------

class DigestError(ValueError):
    """Base class for digest rejections."""


class DigestValidationError(DigestError):
    """The payload does not satisfy schemas/digest.schema.json."""

    def __init__(self, errors):
        self.errors = list(errors)
        super().__init__("digest schema validation failed: "
                         + "; ".join(self.errors))


class DigestEvidenceError(DigestError):
    """The payload claims E2+ but the evidence does not support it."""

    def __init__(self, problems):
        self.problems = list(problems)
        super().__init__("digest evidence rejected: " + "; ".join(self.problems))


# --------------------------------------------------------------------------
# schema validation
# --------------------------------------------------------------------------

def load_schema(schema_path=None):
    """Load and self-check the Paper Card schema (cached by path)."""
    path = Path(schema_path) if schema_path else SCHEMA_PATH
    key = str(path)
    if key in _SCHEMA_CACHE:
        return _SCHEMA_CACHE[key]
    try:
        schema = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise DigestError(f"cannot read digest schema {path}: {exc}") from exc
    except ValueError as exc:
        raise DigestError(f"digest schema {path} is not valid JSON: {exc}") from exc
    try:
        import jsonschema
    except ImportError as exc:            # pragma: no cover - dependency guard
        raise DigestError("jsonschema is required to validate digests "
                          "(pip install jsonschema)") from exc
    jsonschema.Draft7Validator.check_schema(schema)
    _SCHEMA_CACHE[key] = schema
    return schema


def validate_digest(payload, schema_path=None):
    """Validate a digest payload; returns a list of ``"<path>: message"`` errors.

    An empty list means the payload satisfies the 7-field contract. This only
    checks structure/enums; quote provenance is enforced by ``save_digest``.
    """
    import jsonschema
    schema = load_schema(schema_path)
    validator = jsonschema.Draft7Validator(schema)
    errors = []
    for error in validator.iter_errors(payload):
        location = "/".join(str(part) for part in error.absolute_path) or "<root>"
        errors.append(f"{location}: {error.message}")
    return sorted(errors)


# --------------------------------------------------------------------------
# quote provenance
# --------------------------------------------------------------------------

def normalize_text(text):
    """Case/punctuation/whitespace-insensitive form used to locate a quote.

    Same normalization as ``screening.normalize_quote_text`` so a quote accepted
    by Phase 1 screening is also accepted here: NFKC folds ligatures/full-width
    characters, then case and punctuation are folded away. This is substring
    matching on a token stream — it never tolerates a paraphrase, a reordered
    sentence or an ellipsis-spliced quote, only typographic variance.
    """
    if not text:
        return ""
    text = unicodedata.normalize("NFKC", str(text)).lower()
    text = _WORD_SPLIT_RE.sub(" ", text)
    return " ".join(text.split())


def quote_locatable(full_text, quote, *, min_chars=MIN_QUOTE_CHARS):
    """True when ``quote`` is locatable in ``full_text`` after normalization."""
    normalized_quote = normalize_text(quote)
    if len(normalized_quote) < min_chars:
        return False
    return normalized_quote in normalize_text(full_text)


# --------------------------------------------------------------------------
# small file helpers
# --------------------------------------------------------------------------

def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _write_text(path, text):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def _write_json(path, payload):
    _write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _rel(workspace, path):
    try:
        return Path(path).resolve().relative_to(Path(workspace).resolve()).as_posix()
    except (ValueError, OSError):
        return Path(path).as_posix()


def append_event(workspace, event):
    """Append one audit event to ``<workspace>/events.jsonl`` (same shape as
    search_loop.py events: ``{"ts": ..., **event}``)."""
    payload = {"ts": _now_iso(), **event}
    path = Path(workspace) / EVENTS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(payload, ensure_ascii=False) + "\n")
    return payload


def read_events(workspace):
    """Read events.jsonl back (used by tests / status tooling)."""
    path = Path(workspace) / EVENTS_FILE
    events = []
    if not path.is_file():
        return events
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except ValueError:
            continue
    return events


# --------------------------------------------------------------------------
# full text + archive resolution
# --------------------------------------------------------------------------

def locate_fulltext(workspace, paper_id, archive_dir=None):
    """Return ``(archive_dir, text_path, full_text)`` for one paper.

    Missing archive / text.txt is a normal state: ``(None/-, None, "")``.
    """
    archive = Path(archive_dir) if archive_dir else read_bundle.resolve_archive_dir(
        workspace, paper_id)
    text_path = read_bundle.find_fulltext_text(archive) if archive else None
    text = read_bundle.read_text_file(text_path) if text_path else ""
    return archive, text_path, text


def load_digest(workspace, paper_id, digest_path=None, archive_dir=None):
    """Load a stored digest.json (tolerates a missing / stale DB path)."""
    workspace = Path(workspace)
    pid = db.normalize_id(paper_id) or str(paper_id)
    candidates = []
    if digest_path:
        candidate = Path(digest_path)
        candidates.append(candidate if candidate.is_absolute()
                          else workspace / candidate)
    if archive_dir:
        candidates.append(Path(archive_dir) / DIGEST_JSON_NAME)
    archive = read_bundle.resolve_archive_dir(workspace, pid)
    if archive:
        candidates.append(archive / DIGEST_JSON_NAME)
    candidates.append(workspace / FALLBACK_DIGEST_DIR / pid / DIGEST_JSON_NAME)
    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            return data
    return None


# --------------------------------------------------------------------------
# payload normalisation
# --------------------------------------------------------------------------

def _inject_paper_id(payload, paper_id):
    """Fill metadata.paper_id from the CLI argument; refuse silent mismatches."""
    payload = dict(payload)
    metadata = dict(payload.get("metadata") or {})
    existing = metadata.get("paper_id")
    if existing:
        existing_id = db.normalize_id(existing)
        if existing_id != paper_id:
            raise DigestValidationError([
                f"metadata/paper_id: {existing!r} does not match --paper {paper_id}"])
    else:
        metadata["paper_id"] = paper_id
    payload["metadata"] = metadata
    return payload


def _ordered(payload):
    """Return the payload with the frozen seven-field top-level order."""
    return {field: payload[field] for field in DIGEST_FIELDS}


# --------------------------------------------------------------------------
# human-readable digest.md
# --------------------------------------------------------------------------

def _fmt(value):
    if value is None:
        return "not_reported"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple)):
        return ", ".join(_fmt(item) for item in value) if value else "—"
    return str(value)


def _md_escape(value):
    text = _fmt(value)
    return text.replace("|", "\\|").replace("\n", " ")


def render_markdown(payload, paper_id, *, source="dsh", saved_at=None,
                    digest_rel=None):
    """Render the Paper Card as deterministic, human-readable Markdown."""
    saved_at = saved_at or _now_iso()
    metadata = payload["metadata"]
    relevance = payload["relevance"]
    core = payload["core_theme"]
    profile = payload["research_profile"]
    findings = payload["key_findings"]
    inventory = payload["data_inventory"]
    leads = payload["new_leads"]

    lines = [
        f"# Paper Card · {paper_id}",
        "",
        f"> LitScout V0.2 Paper Card（7 字段）· source={source} · saved_at={saved_at}",
        f"> 判定：label={relevance['label']} · evidence_level="
        f"{relevance['evidence_level']} · 缺失化学数据一律 null / reported=false，不臆造",
        "",
        "## 1. metadata",
        "",
        f"- title: {_fmt(metadata.get('title'))}",
        f"- doi: {_fmt(metadata.get('doi'))}",
        f"- year: {_fmt(metadata.get('year'))}",
        f"- journal: {_fmt(metadata.get('journal'))}",
        f"- authors: {_fmt(metadata.get('authors'))}",
        f"- paper_id: {_fmt(metadata.get('paper_id'))}",
        "",
        "## 2. relevance",
        "",
        f"- label: {relevance['label']}",
        f"- evidence_level: {relevance['evidence_level']}",
        f"- reason: {_fmt(relevance.get('reason'))}",
        f"- quote: {_fmt(relevance.get('quote'))}",
        f"- source: {_fmt(relevance.get('source'))}",
        f"- confidence: {_fmt(relevance.get('confidence'))}",
        "",
        "## 3. core_theme",
        "",
        f"- summary: {_fmt(core.get('summary'))}",
        f"- reaction_family: {_fmt(core.get('reaction_family'))}",
        f"- substrates: {_fmt(core.get('substrates'))}",
        f"- catalysts: {_fmt(core.get('catalysts'))}",
        f"- keywords: {_fmt(core.get('keywords'))}",
        "",
        "## 4. research_profile",
        "",
        f"- paper_type: {profile['paper_type']}",
        f"- methods: {_fmt(profile.get('methods'))}",
        f"- techniques: {_fmt(profile.get('techniques'))}",
        f"- novelty: {_fmt(profile.get('novelty'))}",
        f"- limitations: {_fmt(profile.get('limitations'))}",
        "",
        "## 5. key_findings",
        "",
        f"- headline: {_fmt(findings.get('headline'))}",
        "",
        "| # | finding | evidence_quote | page |",
        "|---|---------|----------------|------|",
    ]
    for index, item in enumerate(findings["findings"], 1):
        lines.append(f"| {index} | {_md_escape(item.get('finding'))} | "
                     f"{_md_escape(item.get('evidence_quote'))} | "
                     f"{_fmt(item.get('page'))} |")
    lines += [
        "",
        "## 6. data_inventory",
        "",
        f"- notes: {_fmt(inventory.get('notes'))}",
        "",
        "| data_type | reported | description | locator | page |",
        "|-----------|----------|-------------|---------|------|",
    ]
    for item in inventory["items"]:
        lines.append(f"| {item['data_type']} | {_fmt(item['reported'])} | "
                     f"{_md_escape(item.get('description'))} | "
                     f"{_md_escape(item.get('locator'))} | "
                     f"{_fmt(item.get('page'))} |")
    lines += [
        "",
        "> data_inventory 只记录“哪里有数据”，不替代 ChemEx 抽取反应 SMILES/产率。",
        "",
        "## 7. new_leads",
        "",
    ]
    if leads:
        for lead in leads:
            extra = [f"source_paper_id={lead['source_paper_id']}"]
            if lead.get("kind"):
                extra.append(f"kind={lead['kind']}")
            if lead.get("locator"):
                extra.append(f"locator={lead['locator']}")
            lines.append(f"- {lead['lead']}（{'；'.join(extra)}）")
            if lead.get("rationale"):
                lines.append(f"  - rationale: {lead['rationale']}")
    else:
        lines.append("- none")
    lines += ["", f"<!-- digest: {digest_rel or DIGEST_JSON_NAME} -->", ""]
    return "\n".join(lines)


# --------------------------------------------------------------------------
# save
# --------------------------------------------------------------------------

def save_digest(conn, workspace, paper_id, payload, *, upgrade=False,
                source="dsh"):
    """Validate + persist one Paper Card digest for ``paper_id``.

    Returns ``{digest_path, md_path, label, evidence_level, changed, ...}``.
    Raises ``DigestValidationError`` (schema) or ``DigestEvidenceError``
    (E2+ without full text / locatable quote). Label and evidence_level are
    written to the DB only when ``upgrade=True``; every applied change is
    appended to events.jsonl.
    """
    workspace = Path(workspace)
    pid = db.normalize_id(paper_id) or str(paper_id)
    row = db.get_paper(conn, pid)
    if row is None:
        raise KeyError(f"unknown paper id: {pid}")
    if not isinstance(payload, dict):
        raise DigestValidationError(["<root>: digest payload must be a JSON object"])

    errors = validate_digest(payload)
    if errors:
        raise DigestValidationError(errors)
    payload = _inject_paper_id(payload, pid)
    payload = _ordered(payload)

    relevance = payload["relevance"]
    label = relevance["label"]
    level = relevance["evidence_level"]
    quote = relevance.get("quote")
    fulltext_required = level in FULLTEXT_LEVELS

    archive_dir, text_path, full_text = locate_fulltext(workspace, pid)
    warnings = []
    if archive_dir is None:
        warnings.append("no archive dir; digest saved under "
                        f"{FALLBACK_DIGEST_DIR}/<paper_id>/ (run fetch first)")
    if fulltext_required:
        problems = []
        if not full_text.strip():
            problems.append(
                f"evidence_level {level} requires an archived full text "
                "(text.txt missing or empty; run fetch or render the scanned PDF)")
        if not normalize_text(quote):
            problems.append(
                f"evidence_level {level} requires a non-null relevance.quote")
        elif full_text and not quote_locatable(full_text, quote):
            problems.append(
                "relevance.quote is not locatable in text.txt (a verbatim "
                "substring after normalization is required; fabricated or "
                "paraphrased quotes are rejected)")
        if problems:
            raise DigestEvidenceError(problems)
    elif quote and full_text and not quote_locatable(full_text, quote):
        warnings.append("relevance.quote is not locatable in text.txt "
                        "(allowed below E2, e.g. abstract-scoped quotes)")

    # ---- label / evidence_level changes: only on explicit upgrade=True ----
    old_label = row["label"]
    old_level = row["evidence_level"]
    label_changed = label != old_label
    level_changed = level != old_level
    changed = False
    change_events = []
    reason = relevance.get("reason")
    if label_changed or level_changed:
        if upgrade:
            db.set_screening(conn, pid, label=label, evidence_level=level,
                             reason=reason, quote=quote, screened_by=source)
            changed = True
            if label_changed:
                change_events.append({
                    "type": "label_change", "paper_id": pid,
                    "old": old_label, "new": label, "reason": reason,
                    "source": source})
            if level_changed:
                change_events.append({
                    "type": "evidence_upgrade", "paper_id": pid,
                    "old": old_level, "new": level, "reason": reason,
                    "source": source})
        else:
            warnings.append(
                f"digest says {label}/{level} but DB has {old_label}/{old_level}; "
                "upgrade=False so the DB judgement was left unchanged")

    # ---- files ----
    digest_dir = archive_dir if archive_dir is not None else (
        workspace / FALLBACK_DIGEST_DIR / pid)
    digest_json_path = Path(digest_dir) / DIGEST_JSON_NAME
    digest_md_path = Path(digest_dir) / DIGEST_MD_NAME
    digest_rel = _rel(workspace, digest_json_path)
    md_rel = _rel(workspace, digest_md_path)
    saved_at = _now_iso()
    _write_json(digest_json_path, payload)
    _write_text(digest_md_path, render_markdown(
        payload, pid, source=source, saved_at=saved_at, digest_rel=digest_rel))

    # ---- DB archive state ----
    db.set_archive(
        conn, pid,
        archive_path=_rel(workspace, archive_dir) if archive_dir else None,
        full_text=1 if fulltext_required else None,
        digest_path=digest_rel)

    # ---- audit events ----
    events = []
    for event in change_events:
        events.append(append_event(workspace, event))
    digest_event = append_event(workspace, {
        "type": "digest_saved", "paper_id": pid,
        "digest_path": digest_rel, "md_path": md_rel,
        "label": label, "evidence_level": level,
        "old_label": old_label, "old_evidence_level": old_level,
        "changed": changed, "upgrade": bool(upgrade), "source": source,
        # provenance of follow-up leads (schema requires source_paper_id)
        "new_lead_source_ids": sorted({lead["source_paper_id"]
                                       for lead in payload["new_leads"]})})
    events.append(digest_event)

    return {
        "paper_id": pid,
        "digest_path": digest_rel,
        "md_path": md_rel,
        "label": label,
        "evidence_level": level,
        "changed": changed,
        "upgrade": bool(upgrade),
        "archive_dir": _rel(workspace, archive_dir) if archive_dir else None,
        "full_text_verified": bool(fulltext_required),
        "events": [event["type"] for event in events],
        "warnings": warnings,
    }


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def build_parser():
    parser = argparse.ArgumentParser(
        description="LitScout V0.2 save-digest: schema-validate a 7-field Paper "
                    "Card and store digest.json/digest.md (E2+ requires full text).")
    parser.add_argument("--workspace", default=".", help="workspace dir")
    parser.add_argument("--paper", required=True, help="OpenAlex Work ID (W...)")
    parser.add_argument("--input", required=True, help="digest JSON file")
    parser.add_argument("--upgrade", action="store_true",
                        help="allow label / evidence_level changes in the DB")
    parser.add_argument("--source", default="dsh", help="who produced the digest")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    payload = json.loads(Path(args.input).read_text(encoding="utf-8"))
    conn = db.connect(db.db_path(args.workspace))
    try:
        report = save_digest(conn, args.workspace, args.paper, payload,
                             upgrade=args.upgrade, source=args.source)
        conn.commit()
    except DigestError as exc:
        conn.rollback()
        conn.close()
        detail = getattr(exc, "errors", None) or getattr(exc, "problems", None)
        print(json.dumps({"ok": False, "error": str(exc),
                          "problems": detail}, ensure_ascii=False, indent=2))
        return 2
    finally:
        try:
            conn.close()
        except Exception:                # pragma: no cover - already closed
            pass
    print(json.dumps({"ok": True, **report}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
