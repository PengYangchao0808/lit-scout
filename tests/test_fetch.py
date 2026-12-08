"""LitScout V0.2 Phase 1.5 fetch.py 离线测试（不联网、不调用 pyalex）。

覆盖 task-6 契约：
  * 多源瀑布顺序：openalex_oa → landing_page → pmc_pow → semantic_scholar；
  * 注入 http_get / session 的离线传输层（含瞬时错误重试）；
  * 一文一档目录命名与 paper.meta.json 必需字段；
  * 身份核验：DOI 命中 / 标题 token 命中 / 明显不匹配 / 无法核验；
  * SI 链接发现、下载、si_status = found_downloaded / found_failed / none / unknown；
  * 失败逐篇写 exports/manual_pdf_queue.csv，不阻塞其余文献，重复运行去重；
  * 幂等：verified 归档跳过、第二次运行零网络请求、失败后成功会清掉队列行；
  * text.txt 生成与前 80 页上限、events.jsonl 审计事件、--only-dois / --limit /
    dry-run / CLI 行为；
  * OpenAlex 批量补 OA 信息（50/批）与 _work_info 解析、落地页链接解析的纯函数测试。

PDF 用 PyPDF2 现场生成（并在 EOF 后填充注释以满足 download.is_pdf 的 >10KB
门槛），因此全部测试可完全离线运行。
"""

import csv
import io
import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import db  # noqa: E402
import download  # noqa: E402
import fetch  # noqa: E402

PyPDF2 = pytest.importorskip("PyPDF2")

DOI_A = "10.1021/ja00527a032"
DOI_B = "10.1016/j.tet.2021.132456"
DOI_C = "10.1039/d3sc00127j"
TITLE_A = "Copper-Catalyzed Asymmetric Allylic Alkylation of Cyclic Ethers"
TITLE_B = "Stereoselective Total Synthesis of Natural Product Scaffolds"
TITLE_C = "Semantic Scholar Resolved Paper on Catalysis"

PDF_A = "https://publisher.example/oa/paper-a.pdf"
PDF_B = "https://repository.example/b/paper-b.pdf"
PDF_LANDING = "https://publisher.example/article/a/pdf"
LANDING_A = "https://publisher.example/article/a"
SI_PDF = "https://publisher.example/article/a/si/mmc1.pdf"
SI_ZIP = "https://publisher.example/article/a/si/mmc2.zip"
PMC_PDF = "https://pmc.ncbi.nlm.nih.gov/articles/PMC7654321/pdf/"
S2_API = "https://api.semanticscholar.org/graph/v1/paper/"
S2_PDF = "https://s2.example/oa/paper-c.pdf"
DOI_A_JOINED = fetch.DOI_RESOLVER + DOI_A          # https://doi.org/...

REQUIRED_META = {"doi", "title", "year", "journal", "first_author",
                 "openalex_id", "label", "evidence_level", "source_chain",
                 "verified", "si_status", "fetched_at"}


# --------------------------------------------------------------------------
# 离线传输层 / 假 PDF / 假 OpenAlex 元数据
# --------------------------------------------------------------------------

class FakeHttp:
    """替换 download.http_get 的离线传输层。

    routes: {url: payload}，payload 可为
      * (bytes, content-type) / bytes —— 正常返回；
      * Exception 实例 —— 抛出（模拟 403/DNS/超时）；
      * list —— 依次消费（模拟"第一次失败、重试成功"）；
      * callable(url) —— 现场生成响应。
    key 以 ``*`` 结尾表示前缀匹配（用于 S2 带 query string 的 URL）。
    """

    def __init__(self, routes=None):
        self.routes = dict(routes or {})
        self.calls = []

    def add(self, url, payload):
        self.routes[url] = payload
        return self

    def _lookup(self, url):
        if url in self.routes:
            return self.routes[url]
        for key, value in self.routes.items():
            if key.endswith("*") and url.startswith(key[:-1]):
                return value
        return None

    def __call__(self, url, timeout=30, jar=None):
        self.calls.append({"url": url, "timeout": timeout, "jar": jar is not None})
        payload = self._lookup(url)
        if payload is None:
            raise OSError(f"fake: no route for {url}")
        if isinstance(payload, list):
            payload = payload.pop(0) if len(payload) > 1 else payload[0]
        if isinstance(payload, BaseException):
            raise payload
        if callable(payload):
            payload = payload(url)
        if isinstance(payload, bytes):
            return payload, "application/octet-stream"
        return payload

    def urls(self):
        return [call["url"] for call in self.calls]

    def count(self, prefix):
        return sum(1 for url in self.urls() if url.startswith(prefix))


class FakeResponse:
    def __init__(self, content, ctype="application/octet-stream"):
        self.content = content
        self.headers = {"Content-Type": ctype}


class FakeSession:
    """requests.Session 的最小替身（只实现 .get）。"""

    def __init__(self, routes=None):
        self.routes = dict(routes or {})
        self.calls = []

    def get(self, url, timeout=30):
        self.calls.append(url)
        payload = self.routes.get(url)
        if payload is None:
            raise OSError(f"fake session: no route for {url}")
        if isinstance(payload, BaseException):
            raise payload
        if isinstance(payload, bytes):
            return FakeResponse(payload, "application/pdf")
        data, ctype = payload
        return FakeResponse(data, ctype)


def make_pdf_bytes(lines=(), *, pages=1, page_lines=None, min_size=11000):
    """生成可被 PyPDF2 抽回文本的极简 PDF；填充到 is_pdf 的 10KB 门槛以上。"""
    from PyPDF2 import PdfWriter
    from PyPDF2.generic import (DecodedStreamObject, DictionaryObject,
                                NameObject)

    writer = PdfWriter()
    page_sets = page_lines if page_lines is not None else [list(lines)] * max(1, pages)
    for page_lines_i in page_sets:
        writer.add_blank_page(width=612, height=792)
        page = writer.pages[-1]
        content = DecodedStreamObject()
        parts = ["BT /F1 10 Tf 50 750 Td"]
        for line in page_lines_i:
            safe = str(line).replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")
            parts.append("0 -14 Td (%s) Tj" % safe)
        parts.append("ET")
        content.set_data(" ".join(parts).encode("latin-1"))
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
    buffer = io.BytesIO()
    writer.write(buffer)
    raw = buffer.getvalue()
    if len(raw) < min_size:          # EOF 后追加注释不影响解析/对象偏移
        raw += b"\n%" + b"A" * (min_size - len(raw) - 2) + b"\n"
    return raw


def make_blank_pdf_bytes(min_size=11000):
    """无文本页（模拟扫描件）：可读出页数但 extract_text() 为空。"""
    from PyPDF2 import PdfWriter
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    buffer = io.BytesIO()
    writer.write(buffer)
    raw = buffer.getvalue()
    if len(raw) < min_size:
        raw += b"\n%" + b"A" * (min_size - len(raw) - 2) + b"\n"
    return raw


def make_work(paper_id, doi, title, year=2021, *, pdf_url=None, landing_url=None,
              journal="JACS", first_author="Alice Smith", pmcid=None,
              other_pdf_urls=()):
    """OpenAlex Work dict 的最小真实结构（供 _work_info / 批量查询使用）。"""
    best = {"pdf_url": pdf_url, "landing_page_url": landing_url,
            "source": {"display_name": journal}}
    primary = {"pdf_url": None, "landing_page_url": landing_url,
               "source": {"display_name": journal}}
    locations = [dict(best)]
    for url in other_pdf_urls:
        locations.append({"pdf_url": url, "landing_page_url": None,
                          "source": {"display_name": journal}})
    ids = {"doi": "https://doi.org/" + doi}
    if pmcid:
        ids["pmcid"] = f"https://www.ncbi.nlm.nih.gov/pmc/articles/{pmcid}/"
    return {
        "id": "https://openalex.org/" + paper_id,
        "doi": "https://doi.org/" + doi,
        "title": title,
        "display_name": title,
        "publication_year": year,
        "authorships": [{"author": {"display_name": first_author}}],
        "primary_location": primary,
        "best_oa_location": best,
        "locations": locations,
        "ids": ids,
        "open_access": {},
    }


def lookup_for(works):
    def lookup(ids):
        return {pid: works[pid] for pid in ids if pid in works}
    return lookup


# --------------------------------------------------------------------------
# workspace / DB 辅助
# --------------------------------------------------------------------------

def make_workspace(tmp_path):
    return db.connect(Path(tmp_path) / db.DB_NAME, create=True)


def add_paper(conn, paper_id="W100", doi=DOI_A, title=TITLE_A, year=2021,
              label="DIRECT", evidence_level="E2"):
    result = db.upsert_paper(conn, {"id": paper_id, "doi": doi,
                                    "title": title, "year": year})
    assert result in ("inserted", "exists", "merged_doi"), result
    db.set_screening(conn, paper_id, label=label,
                     evidence_level=evidence_level, screened_by="test")
    conn.commit()
    return paper_id


def run_fetch(conn, workspace, http, works=None, **kwargs):
    """统一入口：默认 sleep=0；works 给出时用注入的 OpenAlex 批量查询。"""
    kwargs.setdefault("sleep", 0.0)
    if works is None:
        kwargs.setdefault("enrich_openalex", False)
    else:
        kwargs.setdefault("openalex_lookup", lookup_for(works))
        kwargs.setdefault("enrich_openalex", True)
    return fetch.fetch_papers(conn, workspace, http_get=http, **kwargs)


def archive_dirs(workspace):
    root = Path(workspace) / fetch.ARCHIVE_DIRNAME
    if not root.is_dir():
        return []
    return sorted(path for path in root.iterdir() if path.is_dir())


def only_archive_dir(workspace):
    dirs = archive_dirs(workspace)
    assert len(dirs) == 1, f"expected exactly one archive dir, got {dirs}"
    return dirs[0]


def read_queue(workspace):
    path = Path(workspace) / fetch.EXPORT_DIRNAME / fetch.QUEUE_NAME
    if not path.is_file():
        return []
    with open(path, encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def read_events(workspace):
    path = Path(workspace) / fetch.EVENTS_NAME
    if not path.is_file():
        return []
    return [json.loads(line) for line in
            path.read_text(encoding="utf-8").splitlines() if line.strip()]


def chain_sources(entry):
    return [item["source"] for item in entry["source_chain"]]


@pytest.fixture(autouse=True)
def _forbid_real_network(monkeypatch):
    """兜底：任何测试里真正的 download.http_get 网络调用都会立刻失败。"""
    def guard(url, timeout=30, jar=None):
        raise AssertionError(f"real network call attempted: {url}")

    monkeypatch.setattr(download, "http_get", guard)


# --------------------------------------------------------------------------
# 1. 纯函数：链接解析 / 身份核验 / OpenAlex 解析与批量
# --------------------------------------------------------------------------

def test_extract_pdf_and_si_links():
    html = """
    <html><head>
      <meta name="citation_pdf_url" content="/article/a/pdf/1">
      <link rel="alternate" type="application/pdf" href="/article/a/alt.pdf">
    </head><body>
      <a href="/article/a/supporting-information.pdf">Supporting Information</a>
      <a href="/article/a/full.pdf">PDF</a>
      <a href="/article/a/si/mmc3.docx" title="Supplementary Data">Supplementary</a>
      <iframe src="https://cdn.example/embed.pdf"></iframe>
    </body></html>
    """
    pdf_links = fetch.extract_pdf_links(html, "https://journal.example/")
    assert "https://journal.example/article/a/pdf/1" in pdf_links
    assert "https://journal.example/article/a/alt.pdf" in pdf_links
    assert "https://journal.example/article/a/full.pdf" in pdf_links
    assert not any("supporting" in link for link in pdf_links)
    assert not any("mmc3" in link for link in pdf_links)

    si_links = fetch.extract_si_links(html, "https://journal.example/")
    assert "https://journal.example/article/a/supporting-information.pdf" in si_links
    assert "https://journal.example/article/a/si/mmc3.docx" in si_links

    assert fetch.extract_pdf_links("", "https://x/") == []
    assert fetch.extract_si_links("", "https://x/") == []


def test_check_identity_rules():
    doi, title = DOI_A, TITLE_A
    by_doi = fetch.check_identity([f"See doi {doi} for details"], doi, title)
    assert by_doi["verified"] is True and by_doi["verified_by"] == "doi"

    by_title = fetch.check_identity([title.upper()], doi, title)
    assert by_title["verified"] is True and by_title["verified_by"] == "title"
    assert by_title["title_overlap"] >= 0.6

    unrelated = ("Unrelated microscopy of mineral surfaces and grain boundaries. "
                 * 10)
    mismatch = fetch.check_identity([unrelated], doi, title)
    assert mismatch["verified"] is False
    assert mismatch["reason"] == "identity_mismatch"

    thin = fetch.check_identity(["completely unrelated"], doi, title)
    assert thin["verified"] is None and thin["reason"] == "text_too_thin"

    blank = fetch.check_identity(["", ""], doi, title)
    assert blank["verified"] is None and blank["reason"] == "text_unreadable"

    unreadable = fetch.check_identity(None, doi, title)
    assert unreadable["verified"] is None
    assert unreadable["reason"] == "text_unreadable"

    no_title_tokens = fetch.check_identity(["纯中文标题无英文 token"],
                                           doi, "纯中文标题")
    assert no_title_tokens["verified"] is None
    assert no_title_tokens["reason"] == "title_unverifiable"


def test_work_info_and_archive_dirname():
    work = make_work("W9", DOI_A, TITLE_A, 2020,
                     pdf_url="https://best.example/1.pdf",
                     journal="Org Lett",
                     first_author="Yoshinori Yamamoto",
                     pmcid="PMC12345",
                     other_pdf_urls=["https://second.example/2.pdf"])
    info = fetch._work_info(work)
    assert info["pdf_urls"] == ["https://best.example/1.pdf",
                                "https://second.example/2.pdf"]
    assert info["journal"] == "Org Lett"
    assert info["first_author"] == "Yoshinori Yamamoto"
    assert info["year"] == 2020
    assert info["pmcid"] == "PMC12345"
    assert info["doi"] == DOI_A

    assert (fetch.archive_dirname(2020, info["first_author"], info["journal"],
                                  "W9")
            == "2020_Yamamoto_Org_Lett_W9")
    assert fetch.archive_dirname(None, None, None, "W9") == "Unknown_Unknown_Unknown_W9"
    assert fetch.archive_dirname(1999, "van der Berg", "Chem. Sci.", "W1") == \
        "1999_Berg_Chem_Sci_W1"


def test_openalex_batches_of_fifty_and_partial_failure():
    ids = [f"W{n}" for n in range(120)]
    seen = []

    def lookup(chunk):
        seen.append(list(chunk))
        return {pid: make_work(pid, f"10.1000/x{pid[1:]}", f"Title {pid}",
                               pdf_url=f"https://e.example/{pid}.pdf")
                for pid in chunk}

    infos, warnings = fetch._enrich_openalex(ids, lookup=lookup)
    assert [len(chunk) for chunk in seen] == [50, 50, 20]
    assert len(infos) == 120
    assert warnings == []

    def flaky(chunk):
        if chunk[0] == "W50":
            raise RuntimeError("openalex 500")
        return {pid: make_work(pid, f"10.1000/x{pid[1:]}", f"Title {pid}")
                for pid in chunk}

    infos, warnings = fetch._enrich_openalex(ids, lookup=flaky)
    assert len(infos) == 70
    assert len(warnings) == 1 and "openalex 500" in warnings[0]


# --------------------------------------------------------------------------
# 2. 多源瀑布顺序
# --------------------------------------------------------------------------

def test_openalex_first_archives_one_paper_per_dir(tmp_path):
    conn = make_workspace(tmp_path)
    add_paper(conn, "W100", DOI_A, TITLE_A, 2021)
    pdf = make_pdf_bytes([TITLE_A, DOI_A, "Abstract text. " * 30])
    works = {"W100": make_work("W100", DOI_A, TITLE_A, 2021, pdf_url=PDF_A,
                               journal="JACS", first_author="Alice Smith")}
    http = FakeHttp({PDF_A: (pdf, "application/pdf")})

    report = run_fetch(conn, tmp_path, http, works)

    assert report["attempted"] == 1 and report["succeeded"] == 1
    assert report["failed"] == 0 and report["skipped_existing"] == 0
    assert report["verification"] == {"verified": 1, "unverified": 0,
                                      "mismatch": 0}

    directory = only_archive_dir(tmp_path)
    assert directory.name == "2021_Smith_JACS_W100"
    assert (directory / "paper.pdf").read_bytes() == pdf
    assert (directory / "si").is_dir()
    meta = json.loads((directory / "paper.meta.json").read_text(encoding="utf-8"))
    assert REQUIRED_META <= set(meta)
    assert meta["doi"] == DOI_A
    assert meta["title"] == TITLE_A
    assert meta["year"] == 2021
    assert meta["journal"] == "JACS"
    assert meta["first_author"] == "Alice Smith"
    assert meta["openalex_id"] == "W100"
    assert meta["label"] == "DIRECT" and meta["evidence_level"] == "E2"
    assert meta["source_chain"][0]["source"] == "openalex_oa"
    assert meta["verified"] is True and meta["verified_by"] == "doi"
    assert meta["si_status"] == "unknown"
    assert meta["pages_total"] == 1

    text = (directory / "text.txt").read_text(encoding="utf-8")
    assert TITLE_A in text and DOI_A in text
    assert meta["text_chars"] == len(text)

    row = db.get_paper(conn, "W100")
    assert row["archive_path"] == "archive/2021_Smith_JACS_W100"
    assert row["full_text"] == 1

    events = read_events(tmp_path)
    assert any(event["type"] == "fetch_result"
               and event["status"] == "succeeded" for event in events)
    assert any(event["type"] == "fetch_finish" for event in events)


def test_waterfall_openalex_fails_then_landing_page_with_si(tmp_path):
    conn = make_workspace(tmp_path)
    add_paper(conn, "W100", DOI_A, TITLE_A, 2021)
    pdf = make_pdf_bytes([TITLE_A, DOI_A])
    landing_html = f"""
    <html><head><meta name="citation_pdf_url" content="{PDF_LANDING}"></head>
    <body>
      <a href="/article/a/si/mmc1.pdf">Supporting Information (PDF)</a>
      <a href="/article/a/si/mmc2.zip">Supplementary Data (ZIP)</a>
    </body></html>
    """.encode("utf-8")
    http = FakeHttp({
        PDF_A: OSError("404 from repository"),
        LANDING_A: (landing_html, "text/html"),
        PDF_LANDING: (pdf, "application/pdf"),
        SI_PDF: (b"%PDF-1.4 fake supporting information", "application/pdf"),
        SI_ZIP: (b"PK\x03\x04fake supplementary zip", "application/zip"),
    })
    works = {"W100": make_work("W100", DOI_A, TITLE_A, 2021, pdf_url=PDF_A,
                               landing_url=LANDING_A)}

    report = run_fetch(conn, tmp_path, http, works)

    assert report["succeeded"] == 1 and report["failed"] == 0
    entry = report["papers"][0]
    assert entry["source"] == "landing_page"
    assert chain_sources(entry)[:2] == ["openalex_oa", "landing_page"]
    assert report["si_downloaded"] == 2

    directory = only_archive_dir(tmp_path)
    meta = json.loads((directory / "paper.meta.json").read_text(encoding="utf-8"))
    assert meta["si_status"] == "found_downloaded"
    assert len(meta["si_files"]) == 2
    names = sorted(path.name for path in (directory / "si").iterdir())
    assert names == ["mmc1.pdf", "mmc2.zip"]
    assert any(file["file"].startswith("si/") for file in meta["si_files"])


def test_landing_page_uses_base_href_for_relative_links(tmp_path):
    """doi.org 302 到出版商页面后，<base href> 决定相对链接的解析基准。"""
    conn = make_workspace(tmp_path)
    add_paper(conn, "W100", DOI_A, TITLE_A, 2021)
    pdf = make_pdf_bytes([TITLE_A, DOI_A])
    landing_html = f"""
    <html><head><base href="https://journals.example/">
      <meta name="citation_pdf_url"
            content="article/a/file?id={DOI_A}&type=printable"></head>
    <body><a href="article/a/si/mmc1.pdf">Supporting Information</a></body>
    </html>
    """.encode("utf-8")
    printable = (f"https://journals.example/article/a/file?id={DOI_A}"
                 "&type=printable")
    si_url = "https://journals.example/article/a/si/mmc1.pdf"
    http = FakeHttp({
        PDF_A: OSError("404"),
        DOI_A_JOINED: (landing_html, "text/html"),
        printable: (pdf, "application/pdf"),
        si_url: (b"%PDF-1.4 fake si", "application/pdf"),
    })
    works = {"W100": make_work("W100", DOI_A, TITLE_A, 2021, pdf_url=PDF_A,
                               landing_url=DOI_A_JOINED)}

    report = run_fetch(conn, tmp_path, http, works)

    assert report["succeeded"] == 1 and report["si_downloaded"] == 1
    entry = report["papers"][0]
    assert entry["source"] == "landing_page"
    urls = [item.get("url") for item in entry["source_chain"]]
    assert printable in urls
    directory = only_archive_dir(tmp_path)
    meta = json.loads((directory / "paper.meta.json").read_text(encoding="utf-8"))
    assert [file["url"] for file in meta["si_files"]] == [si_url]
    assert (directory / "si" / "mmc1.pdf").is_file()


def test_pmc_pow_stage_reuses_download_function(tmp_path):
    conn = make_workspace(tmp_path)
    add_paper(conn, "W200", DOI_B, TITLE_B, 2020)
    pdf = make_pdf_bytes([TITLE_B, DOI_B])
    http = FakeHttp({PMC_PDF: (pdf, "application/pdf")})
    works = {"W200": make_work("W200", DOI_B, TITLE_B, 2020, pmcid="PMC7654321")}

    report = run_fetch(conn, tmp_path, http, works)

    assert report["succeeded"] == 1
    entry = report["papers"][0]
    assert entry["source"] == "pmc_pow"
    assert "pmc_pow" in chain_sources(entry)
    # pmc_pow_get 用 CookieJar 走 PoW 路径：确认注入的传输层收到 jar 参数
    assert any(call["jar"] for call in http.calls)


def test_semantic_scholar_stage(tmp_path):
    conn = make_workspace(tmp_path)
    add_paper(conn, "W300", DOI_C, TITLE_C, 2022)
    pdf = make_pdf_bytes([TITLE_C])
    s2_metadata = json.dumps({
        "title": TITLE_C, "year": 2022, "venue": "Chem Sci",
        "openAccessPdf": {"url": S2_PDF}, "externalIds": {},
    }).encode("utf-8")
    http = FakeHttp({
        S2_API + "*": (s2_metadata, "application/json"),
        S2_PDF: (pdf, "application/pdf"),
    })
    works = {"W300": make_work("W300", DOI_C, TITLE_C, 2022)}

    report = run_fetch(conn, tmp_path, http, works)

    assert report["succeeded"] == 1
    entry = report["papers"][0]
    assert entry["source"] == "semantic_scholar"
    assert http.count(S2_API) >= 1 and http.count(S2_PDF) == 1
    meta = json.loads(
        (only_archive_dir(tmp_path) / "paper.meta.json").read_text(encoding="utf-8"))
    assert meta["verified"] is True
    assert meta["verified_by"] == "title"


def test_transient_error_is_retried_once(tmp_path):
    conn = make_workspace(tmp_path)
    add_paper(conn, "W100", DOI_A, TITLE_A, 2021)
    pdf = make_pdf_bytes([TITLE_A, DOI_A])
    http = FakeHttp({PDF_A: [OSError("temporary DNS failure"),
                             (pdf, "application/pdf")]})
    works = {"W100": make_work("W100", DOI_A, TITLE_A, 2021, pdf_url=PDF_A)}

    report = run_fetch(conn, tmp_path, http, works)

    assert report["succeeded"] == 1
    assert http.count(PDF_A) == 2          # 首次失败 + 最多 1 次重试
    assert report["verification"]["verified"] == 1


# --------------------------------------------------------------------------
# 3. 身份核验失败 / 无法核验
# --------------------------------------------------------------------------

def test_identity_mismatch_not_archived_and_queue_does_not_block(tmp_path):
    conn = make_workspace(tmp_path)
    add_paper(conn, "W100", DOI_A, TITLE_A, 2021)
    add_paper(conn, "W200", DOI_B, TITLE_B, 2020)
    unrelated_pdf = make_pdf_bytes(
        ["Unrelated microscopy of mineral surfaces and grain boundaries. " * 10])
    good_pdf = make_pdf_bytes([TITLE_B, DOI_B])
    works = {
        "W100": make_work("W100", DOI_A, TITLE_A, 2021, pdf_url=PDF_A),
        "W200": make_work("W200", DOI_B, TITLE_B, 2020, pdf_url=PDF_B),
    }
    http = FakeHttp({PDF_A: (unrelated_pdf, "application/pdf"),
                     PDF_B: (good_pdf, "application/pdf")})

    report = run_fetch(conn, tmp_path, http, works)

    assert report["attempted"] == 2
    assert report["succeeded"] == 1 and report["failed"] == 1
    assert report["verification"] == {"verified": 1, "unverified": 0,
                                      "mismatch": 1}
    dirs = archive_dirs(tmp_path)
    assert len(dirs) == 1 and "W200" in dirs[0].name
    assert not any("W100" in path.name for path in dirs)

    rows = read_queue(tmp_path)
    assert len(rows) == 1
    row = rows[0]
    assert row["id"] == "W100" and row["doi"] == DOI_A
    assert "identity_mismatch" in row["reason"]
    assert "openalex_oa" in row["attempted_sources"]
    assert PDF_A in row["urls"]
    assert row["last_tried_at"]

    queue_header = list(csv.reader(
        open(tmp_path / fetch.EXPORT_DIRNAME / fetch.QUEUE_NAME,
             encoding="utf-8", newline="")))[0]
    assert tuple(queue_header) == fetch.QUEUE_COLUMNS

    failed_event = [event for event in read_events(tmp_path)
                    if event.get("status") == "failed"]
    assert len(failed_event) == 1
    assert failed_event[0]["paper_id"] == "W100"


def test_different_verification_paths(tmp_path):
    conn = make_workspace(tmp_path)
    add_paper(conn, "W100", DOI_A, TITLE_A, 2021)
    add_paper(conn, "W200", DOI_B, TITLE_B, 2020)
    doi_pdf = make_pdf_bytes([DOI_A, "Unrelated body text. " * 20])
    title_pdf = make_pdf_bytes([TITLE_B, "Body text without the doi. " * 20])
    works = {
        "W100": make_work("W100", DOI_A, TITLE_A, 2021, pdf_url=PDF_A),
        "W200": make_work("W200", DOI_B, TITLE_B, 2020, pdf_url=PDF_B),
    }
    http = FakeHttp({PDF_A: (doi_pdf, "application/pdf"),
                     PDF_B: (title_pdf, "application/pdf")})

    report = run_fetch(conn, tmp_path, http, works)
    assert report["succeeded"] == 2 and report["verification"]["verified"] == 2

    metas = []
    for directory in archive_dirs(tmp_path):
        metas.append(json.loads(
            (directory / "paper.meta.json").read_text(encoding="utf-8")))
    by_id = {meta["openalex_id"]: meta for meta in metas}
    assert by_id["W100"]["verified_by"] == "doi"
    assert by_id["W200"]["verified_by"] == "title"


def test_unreadable_pdf_is_archived_as_unverified(tmp_path):
    conn = make_workspace(tmp_path)
    add_paper(conn, "W100", DOI_A, TITLE_A, 2021)
    blank_pdf = make_blank_pdf_bytes()
    works = {"W100": make_work("W100", DOI_A, TITLE_A, 2021, pdf_url=PDF_A)}
    http = FakeHttp({PDF_A: (blank_pdf, "application/pdf")})

    report = run_fetch(conn, tmp_path, http, works)

    assert report["succeeded"] == 1
    assert report["verification"] == {"verified": 0, "unverified": 1,
                                      "mismatch": 0}
    directory = only_archive_dir(tmp_path)
    meta = json.loads((directory / "paper.meta.json").read_text(encoding="utf-8"))
    assert meta["verified"] is None
    assert meta["verification_reason"] == "text_unreadable"
    assert (directory / "text.txt").read_text(encoding="utf-8") == ""
    assert db.get_paper(conn, "W100")["full_text"] == 0

    # 未 verified 的归档不算完整：第二次运行会重试（幂等只跳过 verified）
    again = run_fetch(conn, tmp_path, http, works)
    assert again["skipped_existing"] == 0 and again["attempted"] == 1


def test_incomplete_archive_is_refetched_and_replaced(tmp_path):
    conn = make_workspace(tmp_path)
    add_paper(conn, "W100", DOI_A, TITLE_A, 2021)
    directory = tmp_path / fetch.ARCHIVE_DIRNAME / "2021_Smith_JACS_W100"
    directory.mkdir(parents=True)
    (directory / "paper.pdf").write_bytes(b"old broken file")
    (directory / "paper.meta.json").write_text(
        json.dumps({"verified": False}), encoding="utf-8")
    db.set_archive(conn, "W100", archive_path="archive/2021_Smith_JACS_W100")
    conn.commit()

    pdf = make_pdf_bytes([TITLE_A, DOI_A])
    works = {"W100": make_work("W100", DOI_A, TITLE_A, 2021, pdf_url=PDF_A)}
    http = FakeHttp({PDF_A: (pdf, "application/pdf")})

    report = run_fetch(conn, tmp_path, http, works)

    assert report["succeeded"] == 1 and report["skipped_existing"] == 0
    assert (directory / "paper.pdf").read_bytes() == pdf
    meta = json.loads((directory / "paper.meta.json").read_text(encoding="utf-8"))
    assert meta["verified"] is True


def test_mismatch_moves_previous_archive_into_rejected(tmp_path):
    conn = make_workspace(tmp_path)
    add_paper(conn, "W100", DOI_A, TITLE_A, 2021)
    directory = tmp_path / fetch.ARCHIVE_DIRNAME / "2021_Smith_JACS_W100"
    directory.mkdir(parents=True)
    (directory / "paper.pdf").write_bytes(b"old candidate file")
    (directory / "paper.meta.json").write_text(
        json.dumps({"verified": None}), encoding="utf-8")
    (directory / "text.txt").write_text("", encoding="utf-8")
    db.set_archive(conn, "W100", archive_path="archive/2021_Smith_JACS_W100")
    conn.commit()

    unrelated_pdf = make_pdf_bytes(
        ["Unrelated microscopy of mineral surfaces. " * 12])
    works = {"W100": make_work("W100", DOI_A, TITLE_A, 2021, pdf_url=PDF_A)}
    http = FakeHttp({PDF_A: (unrelated_pdf, "application/pdf")})

    report = run_fetch(conn, tmp_path, http, works)

    assert report["failed"] == 1
    assert not (directory / "paper.pdf").exists()
    assert (directory / "rejected" / "paper.pdf").is_file()
    entry = report["papers"][0]
    assert entry["rejected"] == "rejected/paper.pdf"
    assert report["papers"][0]["verified"] is False


# --------------------------------------------------------------------------
# 4. SI 探测的 none / failed 分支
# --------------------------------------------------------------------------

def test_si_none_and_si_download_failure(tmp_path):
    conn = make_workspace(tmp_path)
    add_paper(conn, "W100", DOI_A, TITLE_A, 2021)
    add_paper(conn, "W200", DOI_B, TITLE_B, 2020)

    landing_a = f"""<html><head>
        <meta name="citation_pdf_url" content="{PDF_LANDING}"></head>
        <body>No supplementary files here.</body></html>""".encode("utf-8")
    landing_b = """<html><body>
        <a href="/article/b/si/mmc9.pdf">Supporting Information</a>
        </body></html>""".encode("utf-8")
    pdf_a = make_pdf_bytes([TITLE_A, DOI_A])
    pdf_b = make_pdf_bytes([TITLE_B, DOI_B])
    http = FakeHttp({
        PDF_A: (pdf_a, "application/pdf"),
        LANDING_A: (landing_a, "text/html"),
        PDF_LANDING: (pdf_a, "application/pdf"),
        PDF_B: (pdf_b, "application/pdf"),
        "https://publisher.example/article/b/si/mmc9.pdf": OSError("403"),
        "https://publisher.example/article/b": (landing_b, "text/html"),
    })
    works = {
        "W100": make_work("W100", DOI_A, TITLE_A, 2021, pdf_url=PDF_A,
                          landing_url=LANDING_A),
        "W200": make_work("W200", DOI_B, TITLE_B, 2020, pdf_url=PDF_B,
                          landing_url="https://publisher.example/article/b"),
    }

    report = run_fetch(conn, tmp_path, http, works)

    assert report["succeeded"] == 2 and report["failed"] == 0
    assert report["si_downloaded"] == 0
    metas = {}
    for directory in archive_dirs(tmp_path):
        meta = json.loads((directory / "paper.meta.json").read_text(encoding="utf-8"))
        metas[meta["openalex_id"]] = meta
    assert metas["W100"]["si_status"] == "none"
    assert metas["W200"]["si_status"] == "found_failed"
    assert metas["W200"]["si_errors"]
    assert all("403" in json.dumps(error) or "OSError" in json.dumps(error)
               for error in metas["W200"]["si_errors"])


# --------------------------------------------------------------------------
# 5. 幂等 / dry-run / only-dois / limit
# --------------------------------------------------------------------------

def test_skip_existing_verified_is_network_free_and_idempotent(tmp_path):
    conn = make_workspace(tmp_path)
    add_paper(conn, "W100", DOI_A, TITLE_A, 2021)
    pdf = make_pdf_bytes([TITLE_A, DOI_A])
    works = {"W100": make_work("W100", DOI_A, TITLE_A, 2021, pdf_url=PDF_A)}
    http = FakeHttp({PDF_A: (pdf, "application/pdf")})

    first = run_fetch(conn, tmp_path, http, works)
    assert first["succeeded"] == 1
    calls_after_first = len(http.calls)

    second = run_fetch(conn, tmp_path, http, works)
    assert second["skipped_existing"] == 1
    assert second["attempted"] == 0 and second["succeeded"] == 0
    assert second["openalex"]["requested"] == 0
    assert len(http.calls) == calls_after_first      # 跳过 archived 时零网络

    third = run_fetch(conn, tmp_path, http, works)
    assert third["skipped_existing"] == 1
    assert len(http.calls) == calls_after_first


def test_dry_run_writes_nothing_and_does_not_network(tmp_path):
    conn = make_workspace(tmp_path)
    add_paper(conn, "W100", DOI_A, TITLE_A, 2021)
    http = FakeHttp({})

    report = fetch.fetch_papers(
        conn, tmp_path, sleep=0, dry_run=True, enrich_openalex=False,
        http_get=http)

    assert report["dry_run"] is True
    assert report["selected"] == 1 and report["attempted"] == 0
    assert report["papers"][0]["planned"] == "would_fetch"
    assert http.calls == []
    assert not (tmp_path / fetch.ARCHIVE_DIRNAME).exists()
    assert not (tmp_path / fetch.EXPORT_DIRNAME).exists()
    assert not (tmp_path / fetch.EVENTS_NAME).exists()


def test_only_dois_and_limit(tmp_path):
    conn = make_workspace(tmp_path)
    for index, (doi, title) in enumerate(
            [(DOI_A, TITLE_A), (DOI_B, TITLE_B), (DOI_C, TITLE_C)]):
        add_paper(conn, f"W10{index}", doi, title, 2020 + index)
    works = {
        "W100": make_work("W100", DOI_A, TITLE_A, 2020, pdf_url=PDF_A),
        "W101": make_work("W101", DOI_B, TITLE_B, 2021, pdf_url=PDF_B),
        "W102": make_work("W102", DOI_C, TITLE_C, 2022, pdf_url=S2_PDF),
    }
    http = FakeHttp({PDF_A: (make_pdf_bytes([TITLE_A, DOI_A]), "application/pdf"),
                     PDF_B: (make_pdf_bytes([TITLE_B, DOI_B]), "application/pdf"),
                     S2_PDF: (make_pdf_bytes([TITLE_C, DOI_C]), "application/pdf")})

    dois_file = tmp_path / "only.txt"
    dois_file.write_text(f"# 只抓这一篇\n{DOI_B.upper()}\n", encoding="utf-8")
    report = run_fetch(conn, tmp_path, http, works, only_dois=str(dois_file))
    assert report["selected"] == 1 and report["succeeded"] == 1
    assert report["papers"][0]["doi"] == DOI_B
    assert any("W101" in path.name for path in archive_dirs(tmp_path))

    limited = run_fetch(conn, tmp_path, http, works, limit=1)
    assert limited["selected"] == 1
    assert limited["candidates_total"] == 3
    assert limited["skipped_existing"] == 0        # limit 截断到尚未归档的 W100
    assert limited["attempted"] == 1
    assert any("W100" in path.name for path in archive_dirs(tmp_path))


def test_only_dois_unknown_doi_produces_warning(tmp_path):
    conn = make_workspace(tmp_path)
    add_paper(conn, "W100", DOI_A, TITLE_A, 2021)
    dois_file = tmp_path / "only.txt"
    dois_file.write_text("10.9999/not-in-db\n", encoding="utf-8")
    http = FakeHttp({})
    report = run_fetch(conn, tmp_path, http, works=None,
                       only_dois=str(dois_file))
    assert report["selected"] == 0
    assert any("only-dois" in warning for warning in report["warnings"])


def test_no_doi_paper_uses_openalex_pdf(tmp_path):
    conn = make_workspace(tmp_path)
    add_paper(conn, "W100", None, TITLE_A, 2021)
    pdf = make_pdf_bytes([TITLE_A])
    works = {"W100": make_work("W100", DOI_A, TITLE_A, 2021, pdf_url=PDF_A)}
    http = FakeHttp({PDF_A: (pdf, "application/pdf")})

    report = run_fetch(conn, tmp_path, http, works)

    assert report["succeeded"] == 1
    assert report["papers"][0]["verified_by"] == "title"
    assert http.calls == [{"url": PDF_A, "timeout": fetch.HTTP_TIMEOUT_PDF,
                           "jar": False}]


# --------------------------------------------------------------------------
# 6. 队列去重 / 失败后成功清理 / text.txt 页数上限 / session 注入 / CLI
# --------------------------------------------------------------------------

def test_queue_is_deduped_and_cleared_after_success(tmp_path):
    conn = make_workspace(tmp_path)
    add_paper(conn, "W100", DOI_A, TITLE_A, 2021)
    works = {"W100": make_work("W100", DOI_A, TITLE_A, 2021, pdf_url=PDF_A)}
    http = FakeHttp({PDF_A: OSError("connection reset")})

    first = run_fetch(conn, tmp_path, http, works)
    assert first["failed"] == 1
    rows_first = read_queue(tmp_path)
    assert len(rows_first) == 1 and rows_first[0]["id"] == "W100"
    assert "all_sources_failed" in rows_first[0]["reason"]

    second = run_fetch(conn, tmp_path, http, works)
    assert second["failed"] == 1
    rows_second = read_queue(tmp_path)
    assert len(rows_second) == 1 and rows_second[0]["id"] == "W100"
    assert rows_second[0]["last_tried_at"]

    http.routes[PDF_A] = (make_pdf_bytes([TITLE_A, DOI_A]), "application/pdf")
    third = run_fetch(conn, tmp_path, http, works)
    assert third["succeeded"] == 1
    assert read_queue(tmp_path) == []                # 成功即出队
    assert not (tmp_path / fetch.EXPORT_DIRNAME / fetch.QUEUE_NAME).exists()


def test_text_txt_caps_at_eighty_pages(tmp_path):
    conn = make_workspace(tmp_path)
    add_paper(conn, "W100", DOI_A, TITLE_A, 2021)
    page_lines = [["Page %d of 82" % index] for index in range(1, 83)]
    page_lines[0] = [TITLE_A, DOI_A, "Page 1 of 82"]
    pdf = make_pdf_bytes(page_lines=page_lines)
    works = {"W100": make_work("W100", DOI_A, TITLE_A, 2021, pdf_url=PDF_A)}
    http = FakeHttp({PDF_A: (pdf, "application/pdf")})

    report = run_fetch(conn, tmp_path, http, works)

    assert report["succeeded"] == 1
    directory = only_archive_dir(tmp_path)
    meta = json.loads((directory / "paper.meta.json").read_text(encoding="utf-8"))
    text = (directory / "text.txt").read_text(encoding="utf-8")
    assert meta["pages_total"] == 80
    assert "Page 1 of 82" in text and "Page 80 of 82" in text
    assert "Page 81 of 82" not in text and "Page 82 of 82" not in text


def test_session_injection(tmp_path):
    conn = make_workspace(tmp_path)
    add_paper(conn, "W100", DOI_A, TITLE_A, 2021)
    pdf = make_pdf_bytes([TITLE_A, DOI_A])
    works = {"W100": make_work("W100", DOI_A, TITLE_A, 2021, pdf_url=PDF_A)}
    session = FakeSession({PDF_A: (pdf, "application/pdf")})

    report = fetch.fetch_papers(
        conn, tmp_path, sleep=0, session=session,
        openalex_lookup=lookup_for(works), enrich_openalex=True)

    assert report["succeeded"] == 1
    assert session.calls[0] == PDF_A


def test_cli_help_missing_db_and_dry_run(tmp_path, capsys):
    with pytest.raises(SystemExit) as help_exit:
        fetch.main(["--help"])
    assert help_exit.value.code == 0

    with pytest.raises(SystemExit) as missing_exit:
        fetch.main(["--workspace", str(tmp_path / "nowhere")])
    assert "no database" in str(missing_exit.value)

    conn = make_workspace(tmp_path)
    add_paper(conn, "W100", DOI_A, TITLE_A, 2021)
    conn.close()
    returncode = fetch.main(["--workspace", str(tmp_path), "--dry-run"])
    assert returncode == 0
    output = capsys.readouterr().out
    assert "dry-run" in output
    assert not (tmp_path / fetch.REPORT_NAME).exists()
