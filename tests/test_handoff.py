"""LitScout V0.1 handoff.py 离线测试（不联网，不真正调用 download.py / rename.py）。

覆盖 task-1 契约：
  * 5 个导出文件的字段 / 去重 / 排序；
  * sidecar DOI + DOI 临时文件名索引 → 重跑不重复下载（关键修复）；
  * 下载部分失败不阻断其余文献（download.py 退出码 1 属正常）；
  * PDF 身份核验：DOI 命中 / 标题 token 命中 / 不匹配 / 无法读取（unverified）；
  * SI 状态扫描（supporting information / supplementary）；
  * 幂等：重复运行不重复下载、不破坏已归档文件；
  * --limit / --help / 数据库缺失等 CLI 行为。

subprocess 调用全部通过 monkeypatch 替换为 FakeScripts（模拟落盘行为），
PDF 用 PyPDF2 现场生成极简单页文本 PDF，因此整个测试套件可完全离线运行。
"""

import csv
import hashlib
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import db  # noqa: E402
import handoff  # noqa: E402

PyPDF2 = pytest.importorskip("PyPDF2")

DOI_A = "10.1021/ja00527a032"
DOI_B = "10.1016/0040-4039(84)80012-X"
DOI_C = "10.1039/D3SC00127J"
DOI_D = "10.1002/anie.202001234"


# --------------------------------------------------------------------------
# 测试辅助：造数据库 / 造 PDF / 假 subprocess
# --------------------------------------------------------------------------

def build_db(workspace, papers):
    """按 task 契约构造 lit_graph.sqlite（db.py 的 upsert + set_decision）。"""
    conn = db.connect(Path(workspace) / db.DB_NAME, create=True)
    for paper in papers:
        result = db.upsert_paper(conn, {
            "id": paper["id"],
            "doi": paper.get("doi"),
            "title": paper["title"],
            "year": paper.get("year"),
        })
        assert result in ("inserted", "exists", "merged_doi"), result
        status = paper.get("status", "CONFIRMED")
        if status != "PENDING":
            db.set_decision(conn, paper["id"], status,
                            score=paper.get("score"),
                            reason=paper.get("reason"))
    conn.commit()
    conn.close()


def insert_raw_paper(workspace, **fields):
    """绕过 db.py 的规范化直接 INSERT（模拟历史脏数据，例如大小写不同的同一 DOI）。"""
    conn = db.connect(Path(workspace) / db.DB_NAME, create=False)
    conn.execute(
        "INSERT INTO papers (id, doi, title, year, status, score, is_review, depth) "
        "VALUES (:id, :doi, :title, :year, :status, :score, 0, 0)",
        {
            "id": fields["id"],
            "doi": fields.get("doi"),
            "title": fields["title"],
            "year": fields.get("year"),
            "status": fields.get("status", "CONFIRMED"),
            "score": fields.get("score"),
        },
    )
    conn.commit()
    conn.close()


def make_text_pdf(path, text):
    """生成一个含单行文本的极简 PDF（PyPDF2 3.x 能读回文本）。"""
    from PyPDF2 import PdfWriter
    from PyPDF2.generic import DecodedStreamObject, DictionaryObject, NameObject

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    page = writer.pages[0]
    content = DecodedStreamObject()
    safe = text.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")
    content.set_data(("BT /F1 18 Tf 72 720 Td (%s) Tj ET" % safe).encode("latin-1"))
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
    with open(path, "wb") as f:
        writer.write(f)
    return path


def make_blank_pdf(path):
    """无文本页：PyPDF2 读得出页数但 extract_text() 为空 → 应记 unverified。"""
    from PyPDF2 import PdfWriter

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    with open(path, "wb") as f:
        writer.write(f)
    return path


def add_existing_paper(papers_dir, doi, text=None, blank=False):
    """模拟 papers 目录里已有一篇 PDF：DOI 临时名 + sidecar（download.py 的落盘形态）。"""
    papers_dir = Path(papers_dir)
    papers_dir.mkdir(parents=True, exist_ok=True)
    stem = doi.replace("/", "_")
    pdf = papers_dir / f"{stem}.pdf"
    if blank:
        make_blank_pdf(pdf)
    else:
        make_text_pdf(pdf, text if text is not None else f"paper {doi}")
    (papers_dir / f"{stem}.meta.json").write_text(
        json.dumps({"doi": doi, "title": "sidecar"}, ensure_ascii=False),
        encoding="utf-8",
    )
    return pdf


class FakeScripts:
    """替代 handoff.run_subprocess，模拟 download.py / rename.py 的真实落盘行为。"""

    def __init__(self, papers_dir, fail_dois=(), text_by_doi=None,
                 rename=True, download_returncode=None):
        self.papers_dir = Path(papers_dir)
        # handoff 交给 download.py 的是规范化（小写）DOI，这里同样规范化
        self.fail_dois = {db.normalize_doi(d) or d for d in fail_dois}
        self.text_by_doi = {db.normalize_doi(k) or k: v
                            for k, v in (text_by_doi or {}).items()}
        self.rename_enabled = rename
        self.forced_download_rc = download_returncode
        self.calls = []
        self.last_pending_dois = []

    # -- 断言辅助 --
    def calls_for(self, script_name):
        return [call for call in self.calls if Path(call[1]).name == script_name]

    # -- 假脚本 --
    def __call__(self, cmd, **kwargs):
        cmd = [str(part) for part in cmd]
        self.calls.append(cmd)
        script = Path(cmd[1]).name
        if script == "download.py":
            return self._download(cmd)
        if script == "rename.py":
            return self._rename(cmd)
        return 0, ""

    def _download(self, cmd):
        pending = Path(cmd[cmd.index("--file") + 1])
        out_dir = Path(cmd[cmd.index("--out") + 1])
        out_dir.mkdir(parents=True, exist_ok=True)
        dois = [line.strip() for line in
                pending.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.last_pending_dois = dois
        lines, failed = [], []
        for doi in dois:
            if doi in self.fail_dois:
                failed.append(doi)
                lines.append(f"[FAIL] {doi}: fake all mirrors failed")
                continue
            text = self.text_by_doi.get(doi) or f"Paper text for {doi}"
            stem = doi.replace("/", "_")
            make_text_pdf(out_dir / f"{stem}.pdf", text)
            (out_dir / f"{stem}.meta.json").write_text(
                json.dumps({"doi": doi}, ensure_ascii=False), encoding="utf-8")
            lines.append(f"[OK  ] {stem}.pdf")
        if self.forced_download_rc is not None:
            returncode = self.forced_download_rc
        else:
            returncode = 1 if failed else 0
        return returncode, "\n".join(lines)

    def _rename(self, cmd):
        out_dir = Path(cmd[cmd.index("--dir") + 1])
        if not self.rename_enabled or not out_dir.is_dir():
            return 0, ""
        index = 0
        for pdf in sorted(out_dir.glob("*.pdf")):
            if not handoff.DOI_FILENAME_RE.match(pdf.stem):
                continue
            new_pdf = out_dir / f"1984_Author_JACS_Paper{index:02d}.pdf"
            while new_pdf.exists():
                index += 1
                new_pdf = out_dir / f"1984_Author_JACS_Paper{index:02d}.pdf"
            index += 1
            sidecar = pdf.with_suffix(".meta.json")
            pdf.rename(new_pdf)
            if sidecar.exists():
                sidecar.rename(new_pdf.with_suffix(".meta.json"))
        return 0, ""


# --------------------------------------------------------------------------
# 读取辅助
# --------------------------------------------------------------------------

def read_report(workspace):
    return json.loads((Path(workspace) / "handoff_report.json")
                      .read_text(encoding="utf-8"))


def read_csv_rows(path):
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def snapshot_files(root, exclude=()):
    root = Path(root)
    result = {}
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if rel in exclude:
            continue
        result[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


EXPORT_NAMES = ("confirmed_dois.txt", "confirmed_no_doi.csv", "summary.csv",
                "deferred.csv", "missing_pdf.csv")


# --------------------------------------------------------------------------
# 1. 导出正确性
# --------------------------------------------------------------------------

def test_exports_all_five_files(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    build_db(ws, [
        {"id": "W1", "doi": DOI_A, "title": "Copper Catalyzed Asymmetric Allylation",
         "year": 1984, "score": 9.0},
        {"id": "W2", "doi": f"https://doi.org/{DOI_B}",
         "title": "Reactivity of RCu BF3 Towards Allylic Acetals", "year": 1984,
         "score": 8.0},
        {"id": "W3", "title": "Paper Without DOI", "year": 2001, "score": 7.0},
        {"id": "W4", "doi": DOI_C, "title": "Deferred Review", "year": 2023,
         "score": 5.0, "status": "DEFERRED", "reason": "low relevance"},
        {"id": "W5", "title": "Still Pending", "year": 2020, "status": "PENDING"},
    ])
    # 历史脏数据：大小写不同的同一 DOI（db 层 UNIQUE 区分大小写，handoff 必须去重）
    insert_raw_paper(ws, id="W6", doi="10.1021/JA00527A032",
                     title="Duplicate DOI Variant", year=1984,
                     status="CONFIRMED", score=6.0)

    assert handoff.main(["--workspace", str(ws),
                         "--skip-download", "--skip-rename"]) == 0

    # confirmed_dois.txt：规范化 + 去重 + 排序
    dois = (ws / "confirmed_dois.txt").read_text(encoding="utf-8").splitlines()
    assert dois == [DOI_B.lower(), DOI_A]
    assert len(dois) == len(set(dois))

    # confirmed_no_doi.csv
    no_doi = read_csv_rows(ws / "confirmed_no_doi.csv")
    assert list(no_doi[0].keys()) == ["id", "title", "year"]
    assert [row["id"] for row in no_doi] == ["W3"]

    # summary.csv：全部文献 + 规定列
    summary = read_csv_rows(ws / "summary.csv")
    assert list(summary[0].keys()) == ["id", "doi", "title", "year", "status",
                                       "score", "is_review", "depth", "reason"]
    assert len(summary) == 6
    assert {row["status"] for row in summary} == {"CONFIRMED", "DEFERRED", "PENDING"}
    w1 = next(row for row in summary if row["id"] == "W1")
    assert w1["doi"] == DOI_A and w1["score"] == "9.0" and w1["year"] == "1984"

    # deferred.csv
    deferred = read_csv_rows(ws / "deferred.csv")
    assert [row["id"] for row in deferred] == ["W4"]
    assert deferred[0]["reason"] == "low relevance"

    # missing_pdf.csv：CONFIRMED 有 DOI 的（去重后）2 篇，均未下载
    missing = read_csv_rows(ws / "missing_pdf.csv")
    assert list(missing[0].keys()) == ["id", "doi", "title", "reason"]
    assert [row["id"] for row in missing] == ["W1", "W2"]      # W6 与 W1 同 DOI，不重复
    assert {row["reason"] for row in missing} == {"download_skipped"}

    report = read_report(ws)
    assert report["exports"] == {
        "confirmed_dois": 2, "confirmed_no_doi": 1, "summary": 6,
        "deferred": 1, "missing_pdf": 2,
    }
    assert report["processing"]["confirmed"] == 4
    assert report["processing"]["confirmed_with_doi"] == 2
    assert len(report["papers"]) == 2
    assert set(report["papers_by_doi"]) == {DOI_A, DOI_B.lower()}


# --------------------------------------------------------------------------
# 2. 关键修复：sidecar / DOI 文件名索引 → 不重复下载
# --------------------------------------------------------------------------

def test_existing_pdf_index_prevents_redownload(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    papers = ws / "papers"
    build_db(ws, [
        {"id": "W1", "doi": DOI_A,
         "title": "Copper Catalyzed Asymmetric Allylation of Cyclic Ethers",
         "year": 1984, "score": 9.0},
        {"id": "W2", "doi": DOI_B,
         "title": "Sakurai Reaction of Allylic Silanes", "year": 1984,
         "score": 8.0},
    ])
    # 1) rename.py 已经改名：规范化文件名 + sidecar 仍在（doi 字段可索引）
    renamed = papers / "1984_Ghribi_Tetrahedron Lett_RCu_BF3_Allylic_Acetals.pdf"
    make_text_pdf(renamed, f"{DOI_A} Copper Catalyzed Asymmetric Allylation "
                           "of Cyclic Ethers")
    renamed.with_suffix(".meta.json").write_text(
        json.dumps({"doi": DOI_A}), encoding="utf-8")
    # 2) 只下载、还没改名、也没有 sidecar 的 DOI 临时文件名
    make_text_pdf(papers / f"{DOI_B.replace('/', '_')}.pdf",
                  f"{DOI_B} Sakurai Reaction of Allylic Silanes")

    fake = FakeScripts(papers)
    monkeypatch.setattr(handoff, "run_subprocess", fake)

    assert handoff.main(["--workspace", str(ws), "--skip-rename"]) == 0

    # 关键断言：已有 PDF 的 DOI 绝不能再交给 download.py
    assert fake.calls_for("download.py") == []
    report = read_report(ws)
    assert report["download"]["called"] is False
    assert report["download"]["attempted"] == 0
    for doi in (DOI_A, DOI_B.lower()):
        entry = report["papers_by_doi"][doi]
        assert entry["skipped_existing"] is True
        assert entry["downloaded"] is False
        assert entry["verified"] is True
        assert entry["failed_reason"] is None
        assert entry["pdf"].startswith("papers/")


# --------------------------------------------------------------------------
# 3. 下载部分失败不阻断其余文献
# --------------------------------------------------------------------------

def test_download_partial_failure_does_not_block(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    build_db(ws, [
        {"id": "W1", "doi": DOI_A, "title": "Copper Catalyzed Allylation",
         "year": 1984, "score": 9.0},
        {"id": "W2", "doi": DOI_B, "title": "Sakurai Reaction of Allylic Silanes",
         "year": 1984, "score": 8.0},
    ])
    fake = FakeScripts(ws / "papers", fail_dois={DOI_B})
    monkeypatch.setattr(handoff, "run_subprocess", fake)

    assert handoff.main(["--workspace", str(ws), "--skip-rename"]) == 0

    # 两个 DOI 都交给了 download.py（批量一次调用）
    download_calls = fake.calls_for("download.py")
    assert len(download_calls) == 1
    assert set(fake.last_pending_dois) == {db.normalize_doi(DOI_A),
                                           db.normalize_doi(DOI_B)}
    # 临时 DOI 清单已清理
    pending_path = Path(download_calls[0][download_calls[0].index("--file") + 1])
    assert not pending_path.exists()

    report = read_report(ws)
    assert report["download"]["returncode"] == 1
    assert report["download"]["succeeded"] == 1
    assert report["download"]["failed"] == 1
    assert any("退出码 1" in warning for warning in report["warnings"])

    entry_a = report["papers_by_doi"][DOI_A]
    entry_b = report["papers_by_doi"][DOI_B.lower()]
    assert entry_a["downloaded"] is True
    assert entry_a["verified"] is True
    assert entry_b["downloaded"] is False
    assert entry_b["pdf"] is None
    assert "fake all mirrors failed" in entry_b["failed_reason"]

    missing = read_csv_rows(ws / "missing_pdf.csv")
    assert [row["id"] for row in missing] == ["W2"]
    assert "fake all mirrors failed" in missing[0]["reason"]


# --------------------------------------------------------------------------
# 4. PDF 身份核验：DOI 命中 / 标题 token 命中 / 不匹配 / 无法读取
# --------------------------------------------------------------------------

def test_identity_verification_hit_miss_and_unreadable(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    papers = ws / "papers"
    build_db(ws, [
        {"id": "W1", "doi": DOI_A,
         "title": "Copper Catalyzed Asymmetric Allylation of Cyclic Ethers",
         "score": 9.0},
        {"id": "W2", "doi": DOI_B, "title": "Sakurai Reaction of Allylic Silanes",
         "score": 8.0},
        {"id": "W3", "doi": DOI_C, "title": "Enantioselective Organocatalysis",
         "score": 7.0},
        {"id": "W4", "doi": DOI_D, "title": "Synthetic Studies", "score": 6.0},
    ])
    add_existing_paper(papers, DOI_A, f"{DOI_A}")                       # 只有 DOI
    add_existing_paper(papers, DOI_B,
                       "The Sakurai reaction of allylic silanes was studied")  # 只有标题
    add_existing_paper(papers, DOI_C,
                       "Boron trifluoride etherate promoted allylation of silyl "
                       "enol ethers under mild conditions in dichloromethane, "
                       "giving the corresponding homoallylic alcohols in good "
                       "to excellent yields after aqueous workup and column "
                       "chromatography on silica gel.")  # 长但无关的文本
    add_existing_paper(papers, DOI_D, blank=True)                       # 读不出文本

    monkeypatch.setattr(handoff, "run_subprocess", FakeScripts(papers))
    assert handoff.main(["--workspace", str(ws),
                         "--skip-download", "--skip-rename"]) == 0

    report = read_report(ws)
    entries = report["papers_by_doi"]
    assert entries[DOI_A]["verified"] is True
    assert entries[DOI_A]["verified_by"] == "doi"
    assert entries[DOI_B.lower()]["verified"] is True
    assert entries[DOI_B.lower()]["verified_by"] == "title"
    assert entries[DOI_B.lower()]["title_overlap"] >= handoff.TITLE_OVERLAP_MIN
    assert entries[DOI_C.lower()]["verified"] is False
    assert entries[DOI_C.lower()]["failed_reason"] == "identity_mismatch"
    assert entries[DOI_D.lower()]["verified"] is None          # 读不出文本 ≠ 失败
    assert entries[DOI_D.lower()]["failed_reason"] is None

    assert report["verification"] == {"verified": 2, "mismatch": 1, "unverified": 1}
    # missing_pdf 只收"不匹配"和"没有 PDF"，unverified 不算失败
    missing = read_csv_rows(ws / "missing_pdf.csv")
    assert [row["id"] for row in missing] == ["W3"]
    assert missing[0]["reason"] == "identity_mismatch"


def test_scanned_pdf_with_thin_text_is_unverified_not_mismatch(tmp_path, monkeypatch):
    """扫描版 PDF 只能抽出样板文字时，应记 unverified（不算失败/不匹配）。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    build_db(ws, [
        {"id": "W1", "doi": DOI_A,
         "title": "1,3-Dipolar Cycloaddition Reaction of Aziridinedicarboximide",
         "score": 9.0},
    ])
    add_existing_paper(ws / "papers", DOI_A, "NII-Electronic Library Service")

    identity = handoff.check_identity(
        handoff.extract_pdf_pages(ws / "papers" / (DOI_A.replace("/", "_") + ".pdf")),
        DOI_A, "1,3-Dipolar Cycloaddition Reaction of Aziridinedicarboximide")
    assert identity["verified"] is None
    assert identity["reason"] == "text_too_thin"

    monkeypatch.setattr(handoff, "run_subprocess", FakeScripts(ws / "papers"))
    assert handoff.main(["--workspace", str(ws),
                         "--skip-download", "--skip-rename"]) == 0
    report = read_report(ws)
    assert report["papers_by_doi"][DOI_A]["verified"] is None
    assert report["verification"]["unverified"] == 1
    assert report["verification"]["mismatch"] == 0
    assert read_csv_rows(ws / "missing_pdf.csv") == []  # unverified 不算失败


# --------------------------------------------------------------------------
# 5. SI 状态
# --------------------------------------------------------------------------

def test_si_status_tracking(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    papers = ws / "papers"
    build_db(ws, [
        {"id": "W1", "doi": DOI_A, "title": "Paper With SI", "score": 9.0},
        {"id": "W2", "doi": DOI_B, "title": "Paper With Supplementary", "score": 8.0},
        {"id": "W3", "doi": DOI_C, "title": "Paper Without SI", "score": 7.0},
        {"id": "W4", "doi": DOI_D, "title": "Unreadable Paper", "score": 6.0},
    ])
    add_existing_paper(papers, DOI_A,
                       f"{DOI_A} See the Supporting Information for details")
    add_existing_paper(papers, DOI_B,
                       f"{DOI_B} Supplementary data are available")
    add_existing_paper(papers, DOI_C, f"{DOI_C} no appendix in this article")
    add_existing_paper(papers, DOI_D, blank=True)

    monkeypatch.setattr(handoff, "run_subprocess", FakeScripts(papers))
    assert handoff.main(["--workspace", str(ws),
                         "--skip-download", "--skip-rename"]) == 0

    report = read_report(ws)
    entries = report["papers_by_doi"]
    assert entries[DOI_A]["si_status"] == "mentioned"
    assert entries[DOI_A]["si_mentioned"] is True
    assert entries[DOI_B.lower()]["si_status"] == "mentioned"
    assert entries[DOI_C.lower()]["si_status"] == "not_mentioned"
    assert entries[DOI_C.lower()]["si_mentioned"] is False
    assert entries[DOI_D.lower()]["si_status"] == "unknown"
    assert entries[DOI_D.lower()]["si_mentioned"] is None
    assert all(entry["si_downloaded"] is False for entry in entries.values())
    assert report["si"]["mentioned"] == 2
    assert report["si"]["not_mentioned"] == 1
    assert report["si"]["unknown"] == 1
    assert report["si"]["downloaded"] == 0


# --------------------------------------------------------------------------
# 6. 幂等：重跑不重复下载、不破坏已归档文件
# --------------------------------------------------------------------------

def test_idempotent_rerun(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    build_db(ws, [
        {"id": "W1", "doi": DOI_A, "title": "Copper Catalyzed Allylation",
         "score": 9.0},
        {"id": "W2", "doi": DOI_B, "title": "Sakurai Reaction of Allylic Silanes",
         "score": 8.0},
    ])
    fake = FakeScripts(ws / "papers")
    monkeypatch.setattr(handoff, "run_subprocess", fake)

    assert handoff.main(["--workspace", str(ws)]) == 0
    assert len(fake.calls_for("download.py")) == 1
    exports_first = {name: (ws / name).read_bytes() for name in EXPORT_NAMES}
    snapshot_first = snapshot_files(ws, exclude={"handoff_report.json"})
    report_first = read_report(ws)
    assert all(entry["downloaded"] for entry in report_first["papers"])
    assert all(entry["verified"] is True for entry in report_first["papers"])

    assert handoff.main(["--workspace", str(ws)]) == 0
    # 第二次运行绝不能再下载
    assert len(fake.calls_for("download.py")) == 1
    # 归档文件集合与内容不变（幂等）
    snapshot_second = snapshot_files(ws, exclude={"handoff_report.json"})
    assert snapshot_second == snapshot_first
    assert {name: (ws / name).read_bytes() for name in EXPORT_NAMES} == exports_first
    # 第二次全部识别为已有 PDF
    report_second = read_report(ws)
    assert len(report_second["papers"]) == 2
    assert all(entry["skipped_existing"] for entry in report_second["papers"])
    assert all(entry["downloaded"] is False for entry in report_second["papers"])
    assert all(entry["verified"] is True for entry in report_second["papers"])
    # papers 目录里没有重复 PDF
    assert len(list((ws / "papers").glob("*.pdf"))) == 2


# --------------------------------------------------------------------------
# 7. --limit 只限制处理量，不影响导出
# --------------------------------------------------------------------------

def test_limit_caps_processing_but_exports_all(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    build_db(ws, [
        {"id": "W1", "doi": DOI_A, "title": "Top Scored Paper", "score": 9.0},
        {"id": "W2", "doi": DOI_B, "title": "Second Paper", "score": 8.0},
        {"id": "W3", "doi": DOI_C, "title": "Third Paper", "score": 7.0},
    ])
    fake = FakeScripts(ws / "papers")
    monkeypatch.setattr(handoff, "run_subprocess", fake)

    assert handoff.main(["--workspace", str(ws), "--limit", "1",
                         "--skip-rename"]) == 0

    assert fake.last_pending_dois == [DOI_A]
    report = read_report(ws)
    assert report["processing"]["processed"] == 1
    assert report["processing"]["not_processed"] == 2
    assert [entry["doi"] for entry in report["papers"]] == [DOI_A]
    # 导出文件仍包含全部 CONFIRMED
    assert len((ws / "confirmed_dois.txt").read_text(encoding="utf-8").splitlines()) == 3
    assert len(read_csv_rows(ws / "summary.csv")) == 3


def test_only_dois_caps_processing_but_exports_all(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    build_db(ws, [
        {"id": "W1", "doi": DOI_A, "title": "Top Scored Paper", "score": 9.0},
        {"id": "W2", "doi": DOI_B, "title": "Second Paper", "score": 8.0},
        {"id": "W3", "doi": DOI_C, "title": "Third Paper", "score": 7.0},
    ])
    fake = FakeScripts(ws / "papers")
    monkeypatch.setattr(handoff, "run_subprocess", fake)
    wanted = tmp_path / "wanted.txt"
    wanted.write_text(f"# targeted archive\n{DOI_C}\n10.9999/not-in-confirmed\n",
                      encoding="utf-8")

    assert handoff.main(["--workspace", str(ws), "--only-dois", str(wanted),
                         "--skip-rename"]) == 0

    assert fake.last_pending_dois == [db.normalize_doi(DOI_C)]
    report = read_report(ws)
    assert report["processing"]["worklist"] == 1
    assert [entry["doi"] for entry in report["papers"]] == [db.normalize_doi(DOI_C)]
    assert len((ws / "confirmed_dois.txt").read_text(encoding="utf-8").splitlines()) == 3
    assert any("不在 CONFIRMED" in note for note in report["warnings"])


# --------------------------------------------------------------------------
# 8. CLI / subprocess 冒烟
# --------------------------------------------------------------------------

def test_help_and_missing_database(tmp_path, capsys):
    with pytest.raises(SystemExit) as excinfo:
        handoff.main(["--help"])
    assert excinfo.value.code == 0
    out = capsys.readouterr().out
    for option in ("--workspace", "--papers-dir", "--skip-download",
                   "--skip-rename", "--sleep", "--limit", "--json-out"):
        assert option in out

    with pytest.raises(SystemExit):
        handoff.main(["--workspace", str(tmp_path / "no-db"), "--skip-download"])


def test_run_subprocess_real_smoke():
    returncode, output = handoff.run_subprocess(
        [sys.executable, "-c", "print('handoff-ok')"], echo=False)
    assert returncode == 0
    assert "handoff-ok" in output
