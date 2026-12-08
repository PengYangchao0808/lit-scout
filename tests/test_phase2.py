"""LitScout V0.2 · Phase 2 offline tests (read-bundle / digest / export).

Covers the frozen Phase 2 contract:
  * read_bundle: R1/R2/R3 slicing, ``[Page N]`` anchors, References skipping,
    token budgeting, scanned/blank page multimodal triage, SI PDF vs main-text
    SI fallback vs explicit ``not_found``, missing archive tolerated;
  * digest: 7-field schema pass/fail (missing field, extra field, bad enum,
    reported=false null discipline), E2+ full-text + locatable-quote red lines,
    fabricated/paraphrased quotes rejected, digest.json/digest.md written,
    DB archive state updated, label/evidence changes only on upgrade=True with
    events.jsonl audit trail;
  * export: coverage.csv grouping, library.bib fields/escaping, ChemEx manifest
    explicit-null pointer semantics, determinism/idempotence, out_dir override.

Everything runs offline: PDFs are generated in-test with PyPDF2, archives and
databases are built in ``tmp_path``, nothing touches the network.
"""

import csv
import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import db  # noqa: E402
import digest  # noqa: E402
import export  # noqa: E402
import read_bundle  # noqa: E402

PyPDF2 = pytest.importorskip("PyPDF2")

# --------------------------------------------------------------------------
# shared fixtures / helpers
# --------------------------------------------------------------------------

W_DIRECT = "W2000000001"
W_REVIEW = "W2000000002"
W_SUPPORTING = "W2000000003"
W_EXCLUDE = "W2000000004"
W_UNLABELED = "W2000000005"

DOI_DIRECT = "10.1002/anie.202400001"
TITLE_DIRECT = ("Copper-Catalyzed 1,3-Dipolar Cycloaddition of Azomethine "
                "Ylides for Pyrrolidine Synthesis")
QUOTE = ("Under the optimized conditions the cycloaddition gave the product "
         "in 92% yield as a single diastereomer.")
FILLER = ("The reaction was performed at room temperature and monitored by "
          "thin-layer chromatography until full conversion was observed. ")
SI_HEADING_PAGE = ("Supporting Information",
                   "Detailed experimental procedures, compound characterization "
                   "and NMR spectra are provided below.")
SI_DATA_PAGE = ("Supporting Information",
                "1H NMR (400 MHz, CDCl3) delta 7.31-7.26 (m, 3H), 4.21 (d, "
                "J = 8.0 Hz, 1H). HRMS (ESI) m/z calcd for C14H12NO2 226.0868.")

MAIN_PAGES = [
    [TITLE_DIRECT,
     "Authors: Li, Zhang, Wang",
     "Abstract: A copper-catalyzed 1,3-dipolar cycloaddition of azomethine "
     "ylides is reported."],
    ["1. Introduction",
     "The 1,3-dipolar cycloaddition of azomethine ylides is a powerful method "
     "for pyrrolidine synthesis. " + FILLER],
    ["2. Results and Discussion",
     "Optimization of the reaction conditions is summarized below. " + FILLER],
    [QUOTE, FILLER],
    ["3. Substrate scope",
     "A broad range of electron-poor alkenes was tolerated. " + FILLER],
    ["4. Conclusions",
     "We developed an efficient protocol with a broad substrate scope and high "
     "diastereoselectivity. " + FILLER],
    ["References",
     "[1] Smith et al. J. Am. Chem. Soc. 2001, 123, 4567. "
     "[2] Doe et al. Org. Lett. 2005, 7, 1234."],
    ["References",
     "[3] Roe et al. Chem. Sci. 2010, 1, 100. "
     "[4] Poe et al. Angew. Chem. Int. Ed. 2012, 51, 2000."],
    list(SI_HEADING_PAGE),
    list(SI_DATA_PAGE),
]
MAIN_PAGES_NO_SI = MAIN_PAGES[:8]


def make_text_pdf(path, pages):
    """Generate a multi-page text PDF; ``[]`` lines produce a blank page.

    PyPDF2 round-trips this reliably (see tests/test_handoff.py for the
    single-page variant). Keeping it local avoids any network/OCR dependency.
    """
    from PyPDF2 import PdfWriter
    from PyPDF2.generic import DecodedStreamObject, DictionaryObject, NameObject

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    writer = PdfWriter()
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    font_ref = writer._add_object(font)
    for lines in pages:
        writer.add_blank_page(width=612, height=792)
        page = writer.pages[-1]
        if not lines:
            continue
        ops = ["BT /F1 11 Tf 72 720 Td"]
        first = True
        for line in lines:
            safe = (line.replace("\\", r"\\")
                        .replace("(", r"\(")
                        .replace(")", r"\)"))
            ops.append((f"({safe}) Tj") if first else (f"0 -14 Td ({safe}) Tj"))
            first = False
        ops.append("ET")
        content = DecodedStreamObject()
        content.set_data((" ".join(ops)).encode("latin-1"))
        page[NameObject("/Contents")] = writer._add_object(content)
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject(
                {NameObject("/F1"): font_ref}),
        })
    with open(path, "wb") as handle:
        writer.write(handle)
    return path


def build_db(workspace, papers):
    """Create lit_graph.sqlite rows (V0.2 label/evidence via db.set_screening)."""
    conn = db.connect(db.db_path(workspace))
    for paper in papers:
        db.upsert_paper(conn, {
            "id": paper["id"],
            "doi": paper.get("doi"),
            "title": paper["title"],
            "year": paper.get("year"),
        })
        if paper.get("label"):
            db.set_screening(conn, paper["id"],
                             label=paper["label"],
                             evidence_level=paper.get("evidence_level", "E1"),
                             reason=paper.get("reason", "test fixture"),
                             quote=None, screened_by="test")
    conn.commit()
    conn.close()


def open_db(workspace):
    return db.connect(db.db_path(workspace))


def make_archive(workspace, paper_id, *, pages=None, with_text=True,
                 si_pages=None, meta=None, dir_name=None):
    """Self-build the fetch.py archive layout used by the Phase 2 contract."""
    workspace = Path(workspace)
    pages = MAIN_PAGES if pages is None else pages
    dir_name = dir_name or f"2023_Li_Angew_Chem_Int_Ed_{paper_id}"
    archive = workspace / "archive" / dir_name
    archive.mkdir(parents=True, exist_ok=True)
    make_text_pdf(archive / "paper.pdf", pages)
    meta_payload = {
        "paper_id": paper_id,
        "title": TITLE_DIRECT,
        "doi": DOI_DIRECT,
        "year": 2023,
        "journal": "Angew Chem Int Ed",
        "first_author": "Li",
    }
    if meta:
        meta_payload.update(meta)
    (archive / "paper.meta.json").write_text(
        json.dumps(meta_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    if with_text:
        text = "\n".join(line for page in pages for line in page)
        (archive / "text.txt").write_text(text, encoding="utf-8")
    if si_pages:
        make_text_pdf(archive / "si" / "si.pdf", si_pages)
    return archive


def make_card(**sections):
    """Valid 7-field Paper Card; replace whole sections via keyword arguments."""
    card = {
        "metadata": {
            "title": TITLE_DIRECT,
            "doi": DOI_DIRECT,
            "year": 2023,
            "journal": "Angew Chem Int Ed",
            "authors": ["Li", "Zhang", "Wang"],
        },
        "relevance": {
            "label": "DIRECT",
            "evidence_level": "E2",
            "reason": ("Primary report of a copper-catalyzed 1,3-dipolar "
                       "cycloaddition with substrate scope and yields."),
            "quote": QUOTE,
            "confidence": 0.9,
            "source": "fulltext",
        },
        "core_theme": {
            "summary": ("Copper-catalyzed 1,3-dipolar cycloaddition of azomethine "
                        "ylides to pyrrolidines."),
            "reaction_family": "1,3-dipolar cycloaddition",
            "substrates": ["azomethine ylides", "electron-poor alkenes"],
            "catalysts": ["Cu(I)"],
            "keywords": ["cycloaddition", "pyrrolidine"],
        },
        "research_profile": {
            "paper_type": "experimental",
            "methods": ["condition optimization", "substrate scope"],
            "techniques": ["NMR", "HRMS"],
            "novelty": "broad substrate scope",
            "limitations": None,
        },
        "key_findings": {
            "headline": "92% yield, single diastereomer",
            "findings": [
                {"finding": "The cycloaddition proceeds in 92% yield.",
                 "evidence_quote": QUOTE, "page": 4},
            ],
        },
        "data_inventory": {
            "notes": None,
            "items": [
                {"data_type": "reaction_table", "reported": True,
                 "description": "substrate scope table", "locator": "Table 1, p.5",
                 "page": 5},
                {"data_type": "characterization", "reported": True,
                 "description": "NMR/HRMS data", "locator": "SI p.10", "page": 10},
                {"data_type": "spectra", "reported": False, "description": None,
                 "locator": None, "page": None},
            ],
        },
        "new_leads": [
            {"lead": "Compare with the cited 2005 Org Lett protocol.",
             "source_paper_id": W_REVIEW, "kind": "method",
             "rationale": "different ligand set", "locator": "p.2"},
        ],
    }
    for name, value in sections.items():
        card[name] = value
    return card


def read_events(workspace):
    return digest.read_events(workspace)


# ==========================================================================
# 1. read_bundle
# ==========================================================================

class TestReadBundle:

    def test_r1_r2_r3_slices_and_page_anchors(self, tmp_path):
        make_archive(tmp_path, W_DIRECT)
        bundle = read_bundle.build_bundle(tmp_path, W_DIRECT)

        for key in ("paper_id", "generated_at", "pages_total", "per_page",
                    "slices_paths", "needs_multimodal", "full_text_available"):
            assert key in bundle, key
        assert bundle["paper_id"] == W_DIRECT
        assert bundle["pages_total"] == len(MAIN_PAGES)
        assert bundle["full_text_available"] is True
        assert bundle["archive_dir"].endswith(W_DIRECT)
        assert bundle["references_start_page"] == 7

        read_dir = tmp_path / "reads" / W_DIRECT
        for name in ("R1.md", "R2.md", "R3.md", "bundle.json", "pages.json"):
            assert (read_dir / name).is_file(), name

        r1 = (read_dir / "R1.md").read_text(encoding="utf-8")
        assert "[Page 1]" in r1
        assert f"[Page {len(MAIN_PAGES)}]" in r1
        assert TITLE_DIRECT in r1

        r2 = (read_dir / "R2.md").read_text(encoding="utf-8")
        assert "[Page 2]" in r2
        assert "[Page 6]" in r2
        assert "[Page 7]" not in r2       # References page excluded
        assert "[1] Smith" not in r2
        assert bundle["slices"]["R2"]["pages"] == [2, 3, 4, 5, 6]

        r3 = (read_dir / "R3.md").read_text(encoding="utf-8")
        assert "[Page 9]" in r3           # main-text SI fallback
        assert "Supporting Information" in r3
        assert bundle["slices"]["R3"]["status"] == "ok"
        assert bundle["slices"]["R3"]["source"] == "main_text"

        # bundle.json is the same payload and stays JSON-serializable
        stored = json.loads((read_dir / "bundle.json").read_text(encoding="utf-8"))
        assert stored["paper_id"] == W_DIRECT
        json.dumps(stored)

    def test_scanned_and_blank_pages_need_multimodal(self, tmp_path):
        scanned = ("This article has been scanned from a print copy; only an "
                   "image-only page is available for this part of the paper.")
        pages = [
            ["Page one has enough extractable text. " + FILLER],
            ["Page two also has plenty of extractable text. " + FILLER],
            [],                                   # blank -> text_too_thin
            ["Page four is normal text again. " + FILLER],
            [scanned],                            # scanned hint -> image-only
            ["Page six is normal. " + FILLER],
        ]
        make_archive(tmp_path, W_DIRECT, pages=pages)
        bundle = read_bundle.build_bundle(tmp_path, W_DIRECT)

        flags = {item["page"]: item for item in bundle["needs_multimodal"]}
        assert flags[3]["reason"] == "text_too_thin"
        assert flags[5]["reason"] == "scanned_or_image_only"
        assert flags[3]["render_hint"] == "chemdata_document render-page"
        assert flags[5]["render_hint"] == "chemdata_document render-page"
        assert 1 not in flags and 2 not in flags
        per_page = {item["page"]: item for item in bundle["per_page"]}
        assert per_page[3]["needs_multimodal"] is True
        assert per_page[3]["chars"] == 0
        assert 0.0 <= per_page[1]["non_letter_ratio"] <= 1.0

    def test_missing_archive_is_tolerated(self, tmp_path):
        build_db(tmp_path, [{"id": W_DIRECT, "title": TITLE_DIRECT,
                             "label": "DIRECT", "evidence_level": "E1"}])
        bundle = read_bundle.build_bundle(tmp_path, W_DIRECT)   # no archive at all
        assert bundle["pages_total"] == 0
        assert bundle["pages_extracted"] == 0
        assert bundle["full_text_available"] is False
        assert bundle["archive_dir"] is None
        assert bundle["warnings"]
        for name in ("R1", "R2", "R3"):
            assert bundle["slices"][name]["status"] == "not_found"
            assert (tmp_path / bundle["slices_paths"][name]).is_file()
        pages = json.loads((tmp_path / "reads" / W_DIRECT / "pages.json")
                           .read_text(encoding="utf-8"))
        assert pages["pages"] == []

    def test_si_pdf_from_archive_dir(self, tmp_path):
        make_archive(tmp_path, W_DIRECT, si_pages=[
            ["Experimental section: general procedure for the cycloaddition."],
            ["NMR data: 1H NMR (400 MHz, CDCl3) delta 7.31-7.26 (m, 3H)."],
        ])
        bundle = read_bundle.build_bundle(tmp_path, W_DIRECT)
        r3 = bundle["slices"]["R3"]
        assert r3["status"] == "ok"
        assert r3["source"] == "si_pdf"
        assert r3["si_files"] == ["si.pdf"]
        content = (tmp_path / r3["path"]).read_text(encoding="utf-8")
        assert "[SI Page 1]" in content
        assert "[SI Page 2]" in content
        assert "Experimental section" in content
        assert "[Page 9]" not in content          # main-text fallback not used

    def test_si_not_found_is_explicit(self, tmp_path):
        make_archive(tmp_path, W_DIRECT, pages=MAIN_PAGES_NO_SI)
        bundle = read_bundle.build_bundle(tmp_path, W_DIRECT)
        r3 = bundle["slices"]["R3"]
        assert r3["status"] == "not_found"
        assert r3["source"] is None
        assert r3["pages"] == []
        content = (tmp_path / r3["path"]).read_text(encoding="utf-8")
        assert "not_found" in content

    def test_si_dir_with_non_pdf_files_is_noted(self, tmp_path):
        archive = make_archive(tmp_path, W_DIRECT, pages=MAIN_PAGES_NO_SI)
        (archive / "si").mkdir(exist_ok=True)
        (archive / "si" / "procedures.docx").write_bytes(b"PK\x03\x04 fake docx")
        bundle = read_bundle.build_bundle(tmp_path, W_DIRECT)
        r3 = bundle["slices"]["R3"]
        assert r3["status"] == "not_found"
        assert r3["si_non_pdf"] == ["procedures.docx"]
        assert "procedures.docx" in r3["note"]

    def test_scanned_si_pdf_flagged_for_rendering(self, tmp_path):
        make_archive(tmp_path, W_DIRECT, si_pages=[[], []])
        bundle = read_bundle.build_bundle(tmp_path, W_DIRECT)
        r3 = bundle["slices"]["R3"]
        assert "no extractable text layer" in r3["note"]
        assert "chemdata_document render-page" in r3["note"]

    def test_archive_resolved_from_db_archive_path(self, tmp_path):
        # dir name carries no paper id, meta has no paper_id: only the DB column
        # written by fetch.py can resolve it.
        archive = tmp_path / "archive" / "2023_Li_JACS_oddname"
        make_archive(tmp_path, W_DIRECT, dir_name="2023_Li_JACS_oddname",
                     meta={"paper_id": None})
        meta_path = archive / "paper.meta.json"
        meta_payload = json.loads(meta_path.read_text(encoding="utf-8"))
        meta_payload.pop("paper_id", None)
        meta_path.write_text(json.dumps(meta_payload), encoding="utf-8")
        build_db(tmp_path, [{"id": W_DIRECT, "title": TITLE_DIRECT}])
        conn = open_db(tmp_path)
        db.set_archive(conn, W_DIRECT,
                       archive_path="archive/2023_Li_JACS_oddname")
        conn.commit()
        conn.close()

        bundle = read_bundle.build_bundle(tmp_path, W_DIRECT)
        assert bundle["archive_dir"] == "archive/2023_Li_JACS_oddname"
        assert bundle["pages_total"] == len(MAIN_PAGES)

    def test_max_pages_caps_extraction(self, tmp_path):
        make_archive(tmp_path, W_DIRECT)
        bundle = read_bundle.build_bundle(tmp_path, W_DIRECT, max_pages=2)
        assert bundle["pages_total"] == len(MAIN_PAGES)
        assert bundle["pages_extracted"] == 2
        assert bundle["slices"]["R1"]["pages"] == [1, 2]

    def test_r2_token_budget_truncation(self, tmp_path, monkeypatch):
        make_archive(tmp_path, W_DIRECT)
        monkeypatch.setattr(read_bundle, "R2_MAX_CHARS", 120)
        bundle = read_bundle.build_bundle(tmp_path, W_DIRECT)
        r2 = bundle["slices"]["R2"]
        assert r2["truncated"] is True
        assert r2["pages"] == [2]
        assert len(r2["pages"]) < 5

    def test_slices_argument_limits_outputs(self, tmp_path):
        make_archive(tmp_path, W_DIRECT)
        bundle = read_bundle.build_bundle(tmp_path, W_DIRECT, slices=("R1",))
        assert set(bundle["slices_paths"]) == {"R1"}
        assert (tmp_path / "reads" / W_DIRECT / "R1.md").is_file()
        assert not (tmp_path / "reads" / W_DIRECT / "R2.md").exists()

    def test_full_text_unavailable_for_empty_pdf(self, tmp_path):
        make_archive(tmp_path, W_DIRECT, pages=[[], []], with_text=False)
        bundle = read_bundle.build_bundle(tmp_path, W_DIRECT)
        assert bundle["pages_total"] == 2
        assert bundle["full_text_available"] is False
        assert {item["reason"] for item in bundle["needs_multimodal"]} == {
            "text_too_thin"}

    def test_short_but_nonempty_text_txt_counts_as_full_text(self, tmp_path):
        archive = make_archive(tmp_path, W_DIRECT, pages=[[], []], with_text=False)
        (archive / "text.txt").write_text(
            "The cycloaddition gave the product in 92% yield.", encoding="utf-8")
        bundle = read_bundle.build_bundle(tmp_path, W_DIRECT)
        assert bundle["full_text_available"] is True
        assert bundle["text_path"].endswith("text.txt")


# ==========================================================================
# 2. digest schema
# ==========================================================================

class TestDigestSchema:

    def test_valid_card_passes(self):
        assert digest.validate_digest(make_card()) == []

    def test_minimal_valid_card_passes(self):
        # only the required subfields: nullability is part of the contract.
        card = {
            "metadata": {"title": "A Minimal Title"},
            "relevance": {"label": "UNCERTAIN", "evidence_level": "E0",
                          "reason": "metadata only; no full text inspected"},
            "core_theme": {"summary": "Unverified summary of the paper topic."},
            "research_profile": {"paper_type": "other"},
            "key_findings": {"findings": [{"finding": "not assessed"}]},
            "data_inventory": {"items": [{"data_type": "other",
                                          "reported": False}]},
            "new_leads": [],
        }
        assert digest.validate_digest(card) == []

    def test_empty_inventory_rejected(self):
        card = make_card()
        card["data_inventory"]["items"] = []
        assert digest.validate_digest(card)

    def test_empty_findings_rejected(self):
        card = make_card()
        card["key_findings"]["findings"] = []
        assert digest.validate_digest(card)

    def test_missing_top_level_field_rejected(self):
        card = make_card()
        card.pop("data_inventory")
        errors = digest.validate_digest(card)
        assert errors
        assert any("data_inventory" in error for error in errors)

    def test_extra_top_level_field_rejected(self):
        card = make_card()
        card["extra_notes"] = "not allowed"
        errors = digest.validate_digest(card)
        assert errors
        assert any("extra_notes" in error or "Additional properties" in error
                   for error in errors)

    def test_bad_enum_rejected(self):
        card = make_card()
        card["relevance"]["label"] = "MAYBE"
        errors = digest.validate_digest(card)
        assert any("MAYBE" in error for error in errors)

    def test_evidence_level_enum_rejected(self):
        card = make_card()
        card["relevance"]["evidence_level"] = "E9"
        assert any("E9" in error for error in digest.validate_digest(card))

    def test_inventory_reported_false_requires_nulls(self):
        card = make_card()
        card["data_inventory"]["items"] = [
            {"data_type": "spectra", "reported": False,
             "description": "not reported", "locator": "Table 2", "page": 3},
        ]
        errors = digest.validate_digest(card)
        assert errors, "reported=false with a locator must be rejected"
        joined = " ".join(errors)
        assert "locator" in joined or "description" in joined

    def test_inventory_reported_false_with_nulls_passes(self):
        card = make_card()
        card["data_inventory"]["items"] = [
            {"data_type": "spectra", "reported": False, "description": None,
             "locator": None, "page": None},
        ]
        assert digest.validate_digest(card) == []

    def test_inventory_reported_must_be_boolean(self):
        card = make_card()
        card["data_inventory"]["items"] = [
            {"data_type": "spectra", "reported": "no"},
        ]
        assert digest.validate_digest(card)

    def test_new_leads_require_source_paper_id(self):
        card = make_card()
        card["new_leads"] = [{"lead": "look at the cited Org Lett paper"}]
        errors = digest.validate_digest(card)
        assert any("source_paper_id" in error for error in errors)

    def test_new_leads_source_paper_id_pattern(self):
        card = make_card()
        card["new_leads"] = [{"lead": "look at this", "source_paper_id": "doi:1"}]
        assert digest.validate_digest(card)

    def test_unknown_metadata_fields_rejected(self):
        card = make_card()
        card["metadata"]["guessed_author"] = "Somebody"
        assert digest.validate_digest(card)

    def test_missing_required_subfields_rejected(self):
        card = make_card()
        del card["metadata"]["title"]
        del card["relevance"]["reason"]
        card["research_profile"].pop("paper_type")
        card["key_findings"]["findings"] = []
        errors = digest.validate_digest(card)
        assert len(errors) >= 4

    def test_nulls_are_allowed_for_missing_chemistry(self):
        card = make_card()
        card["core_theme"].update({"reaction_family": None, "substrates": None,
                                   "catalysts": None})
        card["research_profile"]["techniques"] = None
        card["key_findings"]["findings"][0]["evidence_quote"] = None
        card["key_findings"]["findings"][0]["page"] = None
        assert digest.validate_digest(card) == []

    def test_schema_is_strict_draft7_7_fields(self):
        import jsonschema
        schema = digest.load_schema()
        jsonschema.Draft7Validator.check_schema(schema)
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == set(digest.DIGEST_FIELDS)
        assert set(schema["properties"]) == set(digest.DIGEST_FIELDS)
        assert len(digest.DIGEST_FIELDS) == 7

    def test_unknown_slice_error_types(self):
        assert issubclass(digest.DigestValidationError, digest.DigestError)
        assert issubclass(digest.DigestEvidenceError, digest.DigestError)


# ==========================================================================
# 3. save_digest
# ==========================================================================

class TestSaveDigest:

    def _workspace(self, tmp_path, *, label="DIRECT", level="E1",
                   full_text_level=None, with_archive=True, with_text=True):
        build_db(tmp_path, [{"id": W_DIRECT, "doi": DOI_DIRECT,
                             "title": TITLE_DIRECT, "year": 2023,
                             "label": label, "evidence_level": level}])
        if with_archive:
            make_archive(tmp_path, W_DIRECT, with_text=with_text)
        if full_text_level:
            conn = open_db(tmp_path)
            db.set_archive(conn, W_DIRECT, full_text=1)
            conn.commit()
            conn.close()
        return tmp_path

    def test_saves_json_md_db_and_events(self, tmp_path):
        ws = self._workspace(tmp_path)
        conn = open_db(ws)
        report = digest.save_digest(conn, ws, W_DIRECT, make_card(),
                                    upgrade=True, source="test")
        conn.commit()

        assert report["label"] == "DIRECT"
        assert report["evidence_level"] == "E2"
        assert report["changed"] is True
        assert report["full_text_verified"] is True
        assert report["digest_path"].endswith("digest.json")
        assert report["md_path"].endswith("digest.md")
        assert report["archive_dir"].endswith(W_DIRECT)

        digest_json = ws / report["digest_path"]
        digest_md = ws / report["md_path"]
        assert digest_json.is_file() and digest_md.is_file()
        stored = json.loads(digest_json.read_text(encoding="utf-8"))
        assert stored["metadata"]["paper_id"] == W_DIRECT
        assert stored["metadata"]["title"] == TITLE_DIRECT
        assert digest.validate_digest(stored) == []
        assert tuple(stored) == digest.DIGEST_FIELDS

        markdown = digest_md.read_text(encoding="utf-8")
        for heading in ("## 1. metadata", "## 2. relevance", "## 3. core_theme",
                        "## 4. research_profile", "## 5. key_findings",
                        "## 6. data_inventory", "## 7. new_leads"):
            assert heading in markdown
        assert "not_reported" in markdown          # limitations null rendered
        assert QUOTE in markdown

        row = db.get_paper(conn, W_DIRECT)
        assert row["label"] == "DIRECT"
        assert row["evidence_level"] == "E2"
        assert row["full_text"] == 1
        assert row["digest_path"] == report["digest_path"]
        assert row["archive_path"] == report["archive_dir"]

        events = read_events(ws)
        assert [event["type"] for event in events] == ["evidence_upgrade",
                                                       "digest_saved"]
        upgrade_event = events[0]
        assert upgrade_event["paper_id"] == W_DIRECT
        assert upgrade_event["old"] == "E1"
        assert upgrade_event["new"] == "E2"
        assert upgrade_event["source"] == "test"
        assert events[1]["digest_path"] == report["digest_path"]
        assert events[1]["new_lead_source_ids"] == [W_REVIEW]
        conn.close()

    def test_fabricated_quote_rejected(self, tmp_path):
        ws = self._workspace(tmp_path)
        card = make_card()
        card["relevance"]["quote"] = ("This sentence was never printed in the "
                                      "paper and is completely invented.")
        conn = open_db(ws)
        with pytest.raises(digest.DigestEvidenceError) as excinfo:
            digest.save_digest(conn, ws, W_DIRECT, card, upgrade=True)
        assert "verbatim substring" in str(excinfo.value)
        row = db.get_paper(conn, W_DIRECT)
        assert row["evidence_level"] == "E1"          # DB untouched
        assert row["digest_path"] is None
        assert not (ws / "archive" / f"2023_Li_Angew_Chem_Int_Ed_{W_DIRECT}"
                    / "digest.json").exists()
        assert read_events(ws) == []
        conn.close()

    def test_paraphrased_quote_rejected(self, tmp_path):
        ws = self._workspace(tmp_path)
        card = make_card()
        card["relevance"]["quote"] = QUOTE.replace("92%", "about 90%")
        conn = open_db(ws)
        with pytest.raises(digest.DigestEvidenceError):
            digest.save_digest(conn, ws, W_DIRECT, card, upgrade=True)
        conn.close()

    def test_quote_typographic_variance_is_locatable(self, tmp_path):
        # same normalization as screening.py: case/punctuation/whitespace are
        # folded (NFKC), but the wording itself must still be identical.
        ws = self._workspace(tmp_path)
        card = make_card()
        card["relevance"]["quote"] = (
            "under the optimized conditions, the cycloaddition gave the "
            "product in 92% yield as a single diastereomer")
        conn = open_db(ws)
        assert digest.quote_locatable(QUOTE, card["relevance"]["quote"]) is True
        report = digest.save_digest(conn, ws, W_DIRECT, card, upgrade=True)
        conn.commit()
        assert report["full_text_verified"] is True
        conn.close()

    def test_e2_without_full_text_rejected(self, tmp_path):
        ws = self._workspace(tmp_path, with_text=False)
        conn = open_db(ws)
        with pytest.raises(digest.DigestEvidenceError) as excinfo:
            digest.save_digest(conn, ws, W_DIRECT, make_card(), upgrade=True)
        assert "requires an archived full text" in str(excinfo.value)
        assert db.get_paper(conn, W_DIRECT)["evidence_level"] == "E1"
        conn.close()

    def test_e2_accepts_short_but_nonempty_text(self, tmp_path):
        # the contract requires an existing, non-empty text.txt + a locatable
        # quote; it deliberately does NOT impose an arbitrary length floor.
        ws = self._workspace(tmp_path, with_text=False)
        archive = ws / "archive" / f"2023_Li_Angew_Chem_Int_Ed_{W_DIRECT}"
        (archive / "text.txt").write_text(QUOTE, encoding="utf-8")
        conn = open_db(ws)
        report = digest.save_digest(conn, ws, W_DIRECT, make_card(), upgrade=True)
        conn.commit()
        assert report["full_text_verified"] is True
        assert report["evidence_level"] == "E2"
        conn.close()

    def test_e2_without_quote_rejected(self, tmp_path):
        ws = self._workspace(tmp_path)
        card = make_card()
        card["relevance"]["quote"] = None
        conn = open_db(ws)
        with pytest.raises(digest.DigestEvidenceError) as excinfo:
            digest.save_digest(conn, ws, W_DIRECT, card)
        assert "requires a non-null relevance.quote" in str(excinfo.value)
        conn.close()

    def test_no_upgrade_saves_card_but_keeps_db_judgement(self, tmp_path):
        ws = self._workspace(tmp_path)
        conn = open_db(ws)
        report = digest.save_digest(conn, ws, W_DIRECT, make_card())  # no upgrade
        conn.commit()
        assert report["changed"] is False
        assert report["label"] == "DIRECT"
        assert report["evidence_level"] == "E2"
        assert any("upgrade=False" in warning for warning in report["warnings"])
        row = db.get_paper(conn, W_DIRECT)
        assert row["evidence_level"] == "E1"          # unchanged
        assert row["digest_path"] == report["digest_path"]
        events = read_events(ws)
        assert [event["type"] for event in events] == ["digest_saved"]
        assert events[0]["changed"] is False
        assert "pending" not in events[0]
        conn.close()

    def test_label_and_evidence_changes_recorded(self, tmp_path):
        ws = self._workspace(tmp_path, label="REVIEW", level="E1")
        conn = open_db(ws)
        card = make_card()                             # DIRECT / E2
        report = digest.save_digest(conn, ws, W_DIRECT, card, upgrade=True)
        conn.commit()
        assert report["changed"] is True
        events = read_events(ws)
        assert [event["type"] for event in events] == [
            "label_change", "evidence_upgrade", "digest_saved"]
        label_event = events[0]
        assert label_event["old"] == "REVIEW"
        assert label_event["new"] == "DIRECT"
        level_event = events[1]
        assert level_event["old"] == "E1"
        assert level_event["new"] == "E2"
        row = db.get_paper(conn, W_DIRECT)
        assert (row["label"], row["evidence_level"]) == ("DIRECT", "E2")
        conn.close()

    def test_downgrade_requires_upgrade_and_is_recorded(self, tmp_path):
        ws = self._workspace(tmp_path, label="DIRECT", level="E2",
                             full_text_level=True)
        card = make_card()
        card["relevance"].update({"evidence_level": "E1",
                                  "quote": ("A copper-catalyzed 1,3-dipolar "
                                            "cycloaddition of azomethine ylides "
                                            "is reported."),
                                  "source": "abstract"})
        conn = open_db(ws)
        # without upgrade the DB keeps E2
        report = digest.save_digest(conn, ws, W_DIRECT, card)
        assert report["changed"] is False
        assert db.get_paper(conn, W_DIRECT)["evidence_level"] == "E2"
        # with upgrade the downgrade is applied and audited
        report = digest.save_digest(conn, ws, W_DIRECT, card, upgrade=True)
        conn.commit()
        assert report["changed"] is True
        events = read_events(ws)
        types = [event["type"] for event in events]
        assert types.count("evidence_upgrade") == 1
        event = [event for event in events
                 if event["type"] == "evidence_upgrade"][0]
        assert (event["old"], event["new"]) == ("E2", "E1")
        assert db.get_paper(conn, W_DIRECT)["evidence_level"] == "E1"
        conn.close()

    def test_second_save_idempotent_event_appended(self, tmp_path):
        ws = self._workspace(tmp_path)
        conn = open_db(ws)
        first = digest.save_digest(conn, ws, W_DIRECT, make_card(), upgrade=True)
        conn.commit()
        payload_first = (ws / first["digest_path"]).read_bytes()
        second = digest.save_digest(conn, ws, W_DIRECT, make_card(), upgrade=True)
        conn.commit()
        assert second["changed"] is False
        assert (ws / second["digest_path"]).read_bytes() == payload_first
        events = read_events(ws)
        assert [event["type"] for event in events] == [
            "evidence_upgrade", "digest_saved", "digest_saved"]
        conn.close()

    def test_paper_id_injected_and_mismatch_rejected(self, tmp_path):
        ws = self._workspace(tmp_path)
        conn = open_db(ws)
        report = digest.save_digest(conn, ws, W_DIRECT, make_card(), upgrade=True)
        conn.commit()
        stored = json.loads((ws / report["digest_path"]).read_text(encoding="utf-8"))
        assert stored["metadata"]["paper_id"] == W_DIRECT

        bad = make_card()
        bad["metadata"]["paper_id"] = "W9999999999"
        with pytest.raises(digest.DigestValidationError) as excinfo:
            digest.save_digest(conn, ws, W_DIRECT, bad, upgrade=True)
        assert "does not match" in str(excinfo.value)
        conn.close()

    def test_unknown_paper_raises_keyerror(self, tmp_path):
        ws = self._workspace(tmp_path)
        conn = open_db(ws)
        with pytest.raises(KeyError):
            digest.save_digest(conn, ws, "W9999999999", make_card())
        conn.close()

    def test_schema_error_rejected_before_writing(self, tmp_path):
        ws = self._workspace(tmp_path)
        card = make_card()
        del card["key_findings"]
        conn = open_db(ws)
        with pytest.raises(digest.DigestValidationError) as excinfo:
            digest.save_digest(conn, ws, W_DIRECT, card, upgrade=True)
        assert excinfo.value.errors
        assert read_events(ws) == []
        conn.close()

    def test_missing_archive_below_e2_uses_fallback_dir(self, tmp_path):
        ws = self._workspace(tmp_path, with_archive=False)
        card = make_card()
        card["relevance"].update({
            "evidence_level": "E1",
            "quote": ("A copper-catalyzed 1,3-dipolar cycloaddition of "
                      "azomethine ylides is reported."),
            "source": "abstract"})
        conn = open_db(ws)
        report = digest.save_digest(conn, ws, W_DIRECT, card)
        conn.commit()
        assert report["full_text_verified"] is False
        assert report["digest_path"] == f"digests/{W_DIRECT}/digest.json"
        assert (ws / report["digest_path"]).is_file()
        assert any("no archive dir" in warning for warning in report["warnings"])
        conn.close()

    def test_events_append_only_never_rewritten(self, tmp_path):
        ws = self._workspace(tmp_path)
        conn = open_db(ws)
        digest.save_digest(conn, ws, W_DIRECT, make_card(), upgrade=True)
        conn.commit()
        before = (ws / "events.jsonl").read_text(encoding="utf-8")
        digest.save_digest(conn, ws, W_DIRECT, make_card(), upgrade=True)
        conn.commit()
        after = (ws / "events.jsonl").read_text(encoding="utf-8")
        assert after.startswith(before)
        assert len(after.splitlines()) == len(before.splitlines()) + 1
        for line in after.splitlines():
            assert json.loads(line)["paper_id"] == W_DIRECT
        conn.close()


# ==========================================================================
# 4. export
# ==========================================================================

def build_export_fixture(tmp_path):
    """5 papers: DIRECT(+digest) / REVIEW / SUPPORTING / EXCLUDE / unlabeled."""
    special_title = "Dipolar Cycloadditions & Beyond: 100% Selectivity_Study"
    build_db(tmp_path, [
        {"id": W_DIRECT, "doi": DOI_DIRECT, "title": TITLE_DIRECT, "year": 2023,
         "label": "DIRECT", "evidence_level": "E1"},
        {"id": W_REVIEW, "doi": "10.1039/D3CS00127J",
         "title": "Recent Advances in 1,3-Dipolar Cycloaddition Chemistry",
         "year": 2022, "label": "REVIEW", "evidence_level": "E1"},
        {"id": W_SUPPORTING, "doi": None, "title": special_title, "year": 2022,
         "label": "SUPPORTING", "evidence_level": "E1"},
        {"id": W_EXCLUDE, "doi": "10.1002/prot.12345",
         "title": "Unrelated Protein Folding Study", "year": 2020,
         "label": "EXCLUDE", "evidence_level": "E1"},
        {"id": W_UNLABELED, "doi": None, "title": "Not Screened Yet",
         "year": None},
    ])
    make_archive(tmp_path, W_DIRECT)
    make_archive(tmp_path, W_REVIEW, dir_name=f"2022_Doe_Chem_Soc_Rev_{W_REVIEW}",
                 meta={"title": "Recent Advances in 1,3-Dipolar Cycloaddition "
                                "Chemistry", "doi": "10.1039/D3CS00127J",
                       "year": 2022, "journal": "Chem Soc Rev",
                       "first_author": "Doe"})
    conn = open_db(tmp_path)
    digest.save_digest(conn, tmp_path, W_DIRECT, make_card(), upgrade=True)
    conn.commit()
    conn.close()


class TestExport:

    def test_three_files_and_coverage_grouping(self, tmp_path):
        build_export_fixture(tmp_path)
        conn = open_db(tmp_path)
        report = export.export_all(conn, tmp_path)
        conn.close()

        assert report["files"] == {"coverage": "reports/coverage.csv",
                                   "bib": "exports/library.bib",
                                   "manifest": "exports/chemex_manifest.jsonl"}
        for rel in report["files"].values():
            assert (tmp_path / rel).is_file(), rel

        coverage_path = tmp_path / report["files"]["coverage"]
        with open(coverage_path, encoding="utf-8", newline="") as handle:
            rows = list(csv.DictReader(handle))
        assert list(rows[0]) == list(export.COVERAGE_COLUMNS)
        as_tuples = [(row["label"], row["evidence_level"], row["full_text"],
                      row["has_digest"], row["year"], int(row["count"]))
                     for row in rows]
        assert as_tuples == [
            ("DIRECT", "E2", "1", "1", "2023", 1),
            ("REVIEW", "E1", "0", "0", "2022", 1),
            ("SUPPORTING", "E1", "0", "0", "2022", 1),
            ("EXCLUDE", "E1", "0", "0", "2020", 1),
            ("UNLABELED", "NONE", "0", "0", "", 1),
        ]
        assert sum(item[-1] for item in as_tuples) == report["counts"]["papers"] == 5
        assert report["counts"]["bib_entries"] == 3
        assert report["counts"]["manifest_entries"] == 3

    def test_bibtex_fields_escaping_and_selection(self, tmp_path):
        build_export_fixture(tmp_path)
        conn = open_db(tmp_path)
        report = export.export_all(conn, tmp_path)
        conn.close()
        bib = (tmp_path / report["files"]["bib"]).read_text(encoding="utf-8")

        assert "@article{" + W_DIRECT in bib
        assert "@article{" + W_REVIEW in bib
        assert "@misc{" + W_SUPPORTING in bib
        assert W_EXCLUDE not in bib
        assert W_UNLABELED not in bib

        direct_block = re.search(r"@article\{" + W_DIRECT + r",(.*?)\n\}",
                                 bib, re.S).group(1)
        assert "author = {Li}" in direct_block
        assert "journal = {Angew Chem Int Ed}" in direct_block
        assert "year = {2023}" in direct_block
        assert "doi = {" + DOI_DIRECT + "}" in direct_block

        review_block = re.search(r"@article\{" + W_REVIEW + r",(.*?)\n\}",
                                 bib, re.S).group(1)
        assert "author = {Doe}" in review_block
        assert "journal = {Chem Soc Rev}" in review_block

        supporting_block = re.search(r"@misc\{" + W_SUPPORTING + r",(.*?)\n\}",
                                     bib, re.S).group(1)
        assert "author" not in supporting_block      # no meta -> omitted
        assert "journal" not in supporting_block
        assert "doi" not in supporting_block
        assert r"\&" in supporting_block
        assert r"\%" in supporting_block
        assert r"\_" in supporting_block

        body = bib.split("\n", 5)[-1]
        assert body.count("{") == body.count("}")

    def test_manifest_fields_and_null_semantics(self, tmp_path):
        build_export_fixture(tmp_path)
        conn = open_db(tmp_path)
        report = export.export_all(conn, tmp_path)
        conn.close()
        raw = (tmp_path / report["files"]["manifest"]).read_text(encoding="utf-8")
        lines = [json.loads(line) for line in raw.splitlines() if line.strip()]
        assert [item["paper_id"] for item in lines] == [
            W_DIRECT, W_REVIEW, W_SUPPORTING]
        expected_keys = {"paper_id", "doi", "title", "year", "label",
                         "evidence_level", "archive_path", "digest_path",
                         "data_inventory", "core_theme"}
        for item in lines:
            assert set(item) == expected_keys

        direct, review, supporting = lines
        assert direct["label"] == "DIRECT"
        assert direct["evidence_level"] == "E2"
        assert direct["archive_path"].endswith(W_DIRECT)
        assert direct["digest_path"].endswith("digest.json")
        assert isinstance(direct["data_inventory"], list)
        assert direct["data_inventory"][0]["data_type"] == "reaction_table"
        assert set(direct["data_inventory"][0]) == {
            "data_type", "description", "locator", "reported"}
        absent = [item for item in direct["data_inventory"]
                  if item["reported"] is False]
        assert absent and absent[0]["description"] is None
        assert absent[0]["locator"] is None
        assert direct["core_theme"]["reaction_family"] == "1,3-dipolar cycloaddition"

        assert review["data_inventory"] is None          # no digest -> explicit null
        assert review["core_theme"] is None
        assert review["archive_path"].endswith(W_REVIEW)
        assert review["digest_path"] is None

        assert supporting["data_inventory"] is None
        assert supporting["core_theme"] is None
        assert supporting["doi"] is None                 # explicit JSON null
        assert supporting["archive_path"] is None
        assert supporting["year"] == 2022
        assert '"doi": null' in raw
        assert '"archive_path": null' in raw

    def test_manifest_is_pointer_only(self, tmp_path):
        build_export_fixture(tmp_path)
        conn = open_db(tmp_path)
        report = export.export_all(conn, tmp_path)
        conn.close()
        raw = (tmp_path / report["files"]["manifest"]).read_text(encoding="utf-8")
        lowered = raw.lower()
        for forbidden in ('"smiles"', '"reaction_smiles"', '"yield"',
                          '"yield_percent"', '"ee"', '"conditions"'):
            assert forbidden not in lowered, forbidden
        lines = [json.loads(line) for line in raw.splitlines() if line.strip()]
        for item in lines:
            if item["data_inventory"]:
                for entry in item["data_inventory"]:
                    assert set(entry) == {"data_type", "description",
                                          "locator", "reported"}

    def test_export_is_deterministic_and_idempotent(self, tmp_path):
        build_export_fixture(tmp_path)
        conn = open_db(tmp_path)
        first = export.export_all(conn, tmp_path)
        first_bytes = {name: (tmp_path / rel).read_bytes()
                       for name, rel in first["files"].items()}
        second = export.export_all(conn, tmp_path)
        second_bytes = {name: (tmp_path / rel).read_bytes()
                        for name, rel in second["files"].items()}
        conn.close()
        assert first_bytes == second_bytes
        assert first["files"] == second["files"]

    def test_out_dir_override(self, tmp_path):
        build_export_fixture(tmp_path)
        conn = open_db(tmp_path)
        report = export.export_all(conn, tmp_path, out_dir="custom_out")
        conn.close()
        assert report["files"]["coverage"] == "custom_out/reports/coverage.csv"
        assert report["files"]["bib"] == "custom_out/exports/library.bib"
        for rel in report["files"].values():
            assert (tmp_path / rel).is_file()
        assert not (tmp_path / "reports" / "coverage.csv").exists()

    def test_empty_workspace_exports_headers_only(self, tmp_path):
        build_db(tmp_path, [])
        conn = open_db(tmp_path)
        report = export.export_all(conn, tmp_path)
        conn.close()
        coverage = (tmp_path / report["files"]["coverage"]).read_text(encoding="utf-8")
        assert coverage == ",".join(export.COVERAGE_COLUMNS) + "\n"
        bib = (tmp_path / report["files"]["bib"]).read_text(encoding="utf-8")
        assert "no DIRECT/REVIEW/SUPPORTING papers" in bib
        manifest = (tmp_path / report["files"]["manifest"]).read_text(encoding="utf-8")
        assert manifest == ""
        assert report["counts"]["papers"] == 0

    def test_invalid_stored_digest_degrades_to_null_with_warning(self, tmp_path):
        build_export_fixture(tmp_path)
        conn = open_db(tmp_path)
        baseline = export.export_all(conn, tmp_path)
        digest_path = tmp_path / baseline["files"]["manifest"]
        lines = [json.loads(line) for line in digest_path.read_text(
            encoding="utf-8").splitlines()]
        stored_digest = json.loads(
            (tmp_path / lines[0]["digest_path"]).read_text(encoding="utf-8"))
        stored_digest.pop("new_leads")               # corrupt the stored card
        (tmp_path / lines[0]["digest_path"]).write_text(
            json.dumps(stored_digest, ensure_ascii=False), encoding="utf-8")

        report = export.export_all(conn, tmp_path)
        conn.close()
        assert report["warnings"]
        assert any("does not validate" in warning for warning in report["warnings"])
        new_lines = [json.loads(line) for line in
                     (tmp_path / report["files"]["manifest"]).read_text(
                         encoding="utf-8").splitlines()]
        assert new_lines[0]["data_inventory"] is None
        assert new_lines[0]["core_theme"] is None
        assert new_lines[0]["digest_path"].endswith("digest.json")

    def test_missing_stored_digest_warns_and_degrades(self, tmp_path):
        build_export_fixture(tmp_path)
        conn = open_db(tmp_path)
        baseline = export.export_all(conn, tmp_path)
        first = json.loads(
            (tmp_path / baseline["files"]["manifest"]).read_text(
                encoding="utf-8").splitlines()[0])
        (tmp_path / first["digest_path"]).unlink()      # recorded but gone
        report = export.export_all(conn, tmp_path)
        conn.close()
        assert any("missing/unreadable" in warning
                   for warning in report["warnings"])
        lines = [json.loads(line) for line in
                 (tmp_path / report["files"]["manifest"]).read_text(
                     encoding="utf-8").splitlines()]
        assert lines[0]["data_inventory"] is None
        assert lines[0]["digest_path"].endswith("digest.json")


# ==========================================================================
# 5. integration / CLI
# ==========================================================================

class TestIntegration:

    def test_reports_are_json_serializable(self, tmp_path):
        build_export_fixture(tmp_path)
        bundle = read_bundle.build_bundle(tmp_path, W_DIRECT)
        assert isinstance(bundle["generated_at"], str)
        json.dumps(bundle)

        conn = open_db(tmp_path)
        card = make_card()
        card["relevance"]["quote"] = QUOTE
        report = digest.save_digest(conn, tmp_path, W_DIRECT, card, upgrade=True)
        conn.commit()
        exit_report = export.export_all(conn, tmp_path)
        conn.close()
        json.dumps(report)
        json.dumps(exit_report)
        assert all(isinstance(rel, str) for rel in exit_report["files"].values())

    def test_cli_read_bundle(self, tmp_path, capsys):
        make_archive(tmp_path, W_DIRECT)
        assert read_bundle.main(["--workspace", str(tmp_path),
                                 "--paper", W_DIRECT, "--slices", "R1,R2"]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["paper_id"] == W_DIRECT
        assert "per_page" not in payload
        assert set(payload["slices_paths"]) == {"R1", "R2"}

    def test_cli_save_digest_and_rejection(self, tmp_path, capsys):
        build_db(tmp_path, [{"id": W_DIRECT, "title": TITLE_DIRECT,
                             "label": "DIRECT", "evidence_level": "E1"}])
        make_archive(tmp_path, W_DIRECT)
        card_path = tmp_path / "card.json"
        card_path.write_text(json.dumps(make_card()), encoding="utf-8")
        assert digest.main(["--workspace", str(tmp_path), "--paper", W_DIRECT,
                            "--input", str(card_path), "--upgrade"]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is True
        assert payload["evidence_level"] == "E2"

        bad = make_card()
        bad["relevance"]["quote"] = "Quoted text that is not in the paper at all."
        bad_path = tmp_path / "bad_card.json"
        bad_path.write_text(json.dumps(bad), encoding="utf-8")
        assert digest.main(["--workspace", str(tmp_path), "--paper", W_DIRECT,
                            "--input", str(bad_path), "--upgrade"]) == 2
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is False
        assert payload["problems"]

    def test_cli_export(self, tmp_path, capsys):
        build_export_fixture(tmp_path)
        assert export.main(["--workspace", str(tmp_path)]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["counts"]["manifest_entries"] == 3
        assert (tmp_path / "exports" / "library.bib").is_file()

    def test_digest_module_docstring_contract(self):
        assert "E2" in digest.__doc__
        assert "events.jsonl" in digest.__doc__
        assert "pointer" in export.__doc__.lower()
        assert "[Page N]" in read_bundle.__doc__
