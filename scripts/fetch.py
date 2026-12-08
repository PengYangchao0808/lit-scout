#!/usr/bin/env python3
"""LitScout V0.2 · Phase 1.5 FETCH — 多源瀑布下载 + 一文一档归档 + SI 探测 + 失败队列.

输入：``<workspace>/lit_graph.sqlite``（scripts/db.py 的两表 schema，label 已判定）。
输出（全部写到 ``<workspace>``）：

  archive/{year}_{first_author}_{journal}_{short_id}/
      paper.pdf         通过身份核验（或无法核验但确为 PDF）的全文
      paper.meta.json   doi,title,year,journal,first_author,openalex_id,label,
                        evidence_level,source_chain,verified,si_status,fetched_at
      text.txt          PyPDF2 前 80 页文本（供 digest/quote 校验；扫描件可为空）
      si/               支持信息文件（pdf/docx/xlsx/zip 等）
  exports/manual_pdf_queue.csv   下载/核验失败清单（不阻塞其余文献；幂等去重）
  events.jsonl                  追加 {type:"fetch_result",...} 审计事件
  fetch_report.json             fetch_papers() 的 report 落盘（CLI 默认写）

每篇候选（label IN labels 且未归档/归档不完整）按下面顺序尝试，前一步成功即停止：

  1. ``openalex_oa``        OpenAlex best_oa_location / oa_locations 的 pdf_url 直连
  2. ``landing_page``       出版商落地页 HTML（citation_pdf_url / <a> / iframe）→ PDF
                            并顺带解析 Supporting Information / Supplementary 链接
  3. ``pmc_pow``            复用 download.py 的 pmc_pow_get（PMC SHA-256 PoW）
  4. ``semantic_scholar``   复用 download.py 的 s2_lookup + oa_fetch

法律边界（与 download.py 的 Sci-Hub 链不同）：本模块只走 OpenAlex OA、出版商页面、
PMC、Semantic Scholar 的开放获取副本；不绕过付费墙、不模拟登录、不读 cookie、
不碰影子图书馆。开发网络下 Sci-Hub 不可用，且 V0.2 明确不把它放进瀑布。

身份核验：读 PDF 第一页文本，规范化 DOI 命中 **或** 标题 token 重叠率 >= 0.6
→ ``verified=true``；文本太薄/不可读 → ``verified=null``（记为无法核验，仍归档，
但要重试）；明显不匹配 → 不写入 paper.pdf（旧文件移入 ``rejected/``），记入失败队列。

设计要点：
  * ``http_get`` / ``session`` 可注入（离线测试不联网）；所有网络调用带超时，最多重试 1 次。
  * 注入 ``http_get`` 时临时替换 ``download.http_get``，因此 pmc_pow_get / s2_lookup /
    oa_fetch 也走注入的传输层（不修改 download.py）。
  * ``sleep`` 仅用于真实批量抓取时的礼貌间隔；dry_run 不联网、不写盘。
  * 已有归档且 verified 的论文直接跳过（幂等）；失败逐篇写队列，单篇失败绝不中断队列。

用法：
  python3 scripts/fetch.py --workspace ./phobol
  python3 scripts/fetch.py --workspace ./phobol --only-dois dois.txt --limit 5
  python3 scripts/fetch.py --workspace ./phobol --dry-run
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import re
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:      # 允许 `python scripts/fetch.py` 与 pytest 直接导入
    sys.path.insert(0, str(SCRIPT_DIR))

import db  # noqa: E402  （scripts/db.py：唯一数据库层）
import download  # noqa: E402  （只复用其 http_get/is_pdf/pmc_pow_get/s2_lookup/oa_fetch）

FETCHER_VERSION = "V0.2/1.5"

# ---------------- 契约常量 ----------------

ARCHIVE_DIRNAME = "archive"
EXPORT_DIRNAME = "exports"
QUEUE_NAME = "manual_pdf_queue.csv"
EVENTS_NAME = "events.jsonl"
REPORT_NAME = "fetch_report.json"

QUEUE_COLUMNS = ("id", "doi", "title", "year", "label", "reason",
                 "attempted_sources", "urls", "last_tried_at")

DEFAULT_LABELS = ("DIRECT", "REVIEW")

# 身份核验阈值（与 handoff.py 的 V0.1 契约保持一致）
TITLE_OVERLAP_MIN = 0.6
MIN_IDENTITY_TEXT_CHARS = 200
MAX_TEXT_PAGES = 80

# 网络大小/数量上限（防止落地页或 SI 把磁盘打满）
MAX_HTML_BYTES = 5 * 1024 * 1024
MAX_PDF_BYTES = 80 * 1024 * 1024
MAX_SI_BYTES = 25 * 1024 * 1024
MAX_PDF_URLS_PER_SOURCE = 4
MAX_LANDING_URLS = 3
MAX_LANDING_PDF_LINKS = 4
MAX_SI_FILES = 5
OPENALEX_BATCH_SIZE = 50
HTTP_TIMEOUT = 30
HTTP_TIMEOUT_PDF = 60
IMMEDIATE_RETRY_ATTEMPTS = 2          # 首次 + 最多 1 次重试

OPENALEX_API = "https://api.openalex.org"
DOI_RESOLVER = "https://doi.org/"
PMC_PDF_TMPL = "https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/pdf/"

ALLOWED_SI_EXTENSIONS = (".pdf", ".docx", ".doc", ".xlsx", ".xls",
                         ".zip", ".csv", ".txt")

SOURCE_OPENALEX = "openalex_oa"
SOURCE_LANDING = "landing_page"
SOURCE_PMC = "pmc_pow"
SOURCE_S2 = "semantic_scholar"

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_TITLE_STOPWORDS = {
    "a", "an", "the", "of", "in", "on", "to", "for", "and", "or", "by",
    "from", "with", "via", "under", "into", "at", "as", "is", "are", "was",
    "were", "be", "been", "being", "this", "that", "these", "those", "its",
    "their", "our", "using", "between", "towards", "toward", "within",
    "without", "during", "through", "after", "before",
}
_SI_TEXT_RE = re.compile(
    r"supporting\s+information|supplementary|supplemental", re.IGNORECASE)
_SI_HREF_RE = re.compile(
    r"mmc\d|suppl|supporting[-_ ]?info|supp[-_ ]?info|_si\.|(?:^|[/_.-])si\."
    r"(?:pdf|docx?|xlsx?|zip)|esm|emmm",
    re.IGNORECASE)
_PMCID_RE = re.compile(r"PMC(\d+)", re.IGNORECASE)


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------

def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _relpath(path, base):
    """相对 base 的 POSIX 路径；跨盘/异常时退回绝对 POSIX 路径。"""
    try:
        return Path(path).relative_to(Path(base)).as_posix()
    except ValueError:
        return Path(path).as_posix()


def _chunks(values, size):
    values = list(values)
    for start in range(0, len(values), size):
        yield values[start:start + size]


def _exc_reason(exc):
    """异常 → 稳定、可写 CSV 的短原因串。"""
    name = type(exc).__name__
    text = " ".join(str(exc).split())
    return f"{name}:{text[:80]}" if text else name


def _slug_component(value, default="Unknown", max_len=40):
    """目录名片段：保留字母数字/连字符，空白转下划线，超长截断。"""
    if value is None:
        return default
    text = str(value).strip()
    if not text:
        return default
    text = re.sub(r"[^\w\s-]", "", text, flags=re.UNICODE)
    text = re.sub(r"\s+", "_", text)
    text = re.sub(r"_+", "_", text).strip("_-")
    if not text:
        return default
    if len(text) > max_len:
        text = text[:max_len].rstrip("_-_")
    return text or default


def _surname(full_name):
    """'Yoshinori Yamamoto' → 'Yamamoto'；'van der Berg' → 'Berg'。"""
    if not full_name:
        return None
    parts = [p for p in re.split(r"\s+", str(full_name).strip()) if p]
    return parts[-1].strip(".,;") if parts else None


def _short_paper_id(paper_id):
    """OpenAlex id → 目录用短 id（W123…）；异常时退回安全截断。"""
    norm = db.normalize_id(paper_id)
    if norm:
        return norm
    text = re.sub(r"[^\w-]", "", str(paper_id or ""))
    return text[-24:] or "Unknown"


def archive_dirname(year, first_author, journal, paper_id):
    """一文一档的目录名：``{year}_{first_author}_{journal}_{short_id}``.

    暴露为公共函数，方便测试与下游模块复算目录名；字段缺失时用 Unknown。
    """
    return "_".join((
        _slug_component(year if year is not None else None, "Unknown", 8),
        _slug_component(_surname(first_author), "Unknown", 30),
        _slug_component(journal, "Unknown", 40),
        _slug_component(_short_paper_id(paper_id), "Unknown", 24),
    ))


def _write_bytes_atomic(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)


def _write_text_atomic(path, text):
    _write_bytes_atomic(path, text.encode("utf-8"))


# --------------------------------------------------------------------------
# HTTP 层（可注入 http_get / session）
# --------------------------------------------------------------------------

def _adapt_getter(fn):
    """把用户 http_get 包装成 download.http_get 兼容签名 (url, timeout, jar)。"""
    def get(url, timeout=HTTP_TIMEOUT, jar=None):
        if jar is None:
            return fn(url, timeout=timeout)
        try:
            return fn(url, timeout=timeout, jar=jar)
        except TypeError:            # 简单 fake 不接受 jar：退回无 cookie 调用
            return fn(url, timeout=timeout)
    return get


def _session_getter(session):
    """requests 风格 session → (bytes, content-type)。session 模式不支持 PoW cookie。"""
    def get(url, timeout=HTTP_TIMEOUT, jar=None):
        resp = session.get(url, timeout=timeout)
        data = getattr(resp, "content", None)
        if data is None:
            data = resp.read() if hasattr(resp, "read") else b""
        headers = getattr(resp, "headers", None) or {}
        try:
            ctype = headers.get("Content-Type") or headers.get("content-type") or ""
        except AttributeError:
            ctype = ""
        return data, ctype
    return get


def _make_getter(http_get=None, session=None):
    if http_get is not None:
        return _adapt_getter(http_get)
    if session is not None:
        return _adapt_getter(_session_getter(session))
    return None


class _Http:
    """统一传输层：注入 getter 优先；否则用 download.http_get。"""

    def __init__(self, getter=None):
        self._getter = getter

    def get(self, url, timeout=HTTP_TIMEOUT):
        if self._getter is not None:
            return self._getter(url, timeout=timeout)
        return download.http_get(url, timeout=timeout)


@contextmanager
def _patched_download_http(getter):
    """在 fetcher 运行期间把注入的传输层借给 download.py（不修改文件）。"""
    if getter is None:
        yield
        return
    original = download.http_get
    download.http_get = getter
    try:
        yield
    finally:
        download.http_get = original


def _get_bytes(client, url, *, timeout=HTTP_TIMEOUT,
               attempts=IMMEDIATE_RETRY_ATTEMPTS):
    """GET 一个 URL，返回 (bytes, content-type)；失败最多重试 1 次。"""
    last_exc = None
    for attempt in range(max(1, attempts)):
        try:
            data, ctype = client.get(url, timeout=timeout)
            if isinstance(data, str):
                data = data.encode("utf-8")
            elif data is None:
                data = b""
            return data, (ctype or "")
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception as exc:  # noqa: BLE001 — 网络错误不应中断整批
            last_exc = exc
    raise last_exc


def _retry_call(fn, attempts=IMMEDIATE_RETRY_ATTEMPTS):
    """对复用函数（s2_lookup/pmc_pow_get/oa_fetch）做最多 1 次重试。"""
    last = None
    for _ in range(max(1, attempts)):
        try:
            result = fn()
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception:            # noqa: BLE001
            result = None
        if result:
            return result
        last = result
    return last


# --------------------------------------------------------------------------
# OpenAlex 批量补 OA 位置（pyalex Works()[ids]，50/批）
# --------------------------------------------------------------------------

def _pyalex_lookup(ids):
    """默认 OpenAlex 批量查询：``Works()[ids]``（最多 100 ids/次，本项目 50/批）。"""
    from pyalex import Works  # 延迟导入：无 pyalex 时整个 fetch 仍可用
    works = Works()[list(ids)] or []
    out = {}
    for work in works:
        wid = db.normalize_id((work or {}).get("id"))
        if wid:
            out[wid] = work
    return out


def _work_info(work):
    """OpenAlex Work dict → fetch 需要的精简信息（纯函数，便于离线单测）。"""
    work = work or {}
    wid = db.normalize_id(work.get("id"))
    authors = work.get("authorships") or []
    first_author = None
    if authors:
        first = authors[0] or {}
        first_author = ((first.get("author") or {}).get("display_name")
                        or first.get("raw_author_name"))

    primary = work.get("primary_location") or {}
    best = work.get("best_oa_location") or {}
    journal = None
    for location in (primary, best):
        source = (location or {}).get("source") or {}
        if source.get("display_name"):
            journal = source["display_name"]
            break
    if not journal:
        journal = (work.get("host_venue") or {}).get("display_name")

    pdf_urls, landing_urls = [], []

    def _add(bucket, url):
        if url and url not in bucket:
            bucket.append(url)

    for location in [best] + list(work.get("locations") or []):
        location = location or {}
        _add(pdf_urls, location.get("pdf_url"))
    oa_url = ((work.get("open_access") or {}).get("oa_url") or "")
    if ".pdf" in oa_url.lower():
        _add(pdf_urls, oa_url)
    for location in [primary, best] + list(work.get("locations") or []):
        location = location or {}
        _add(landing_urls, location.get("landing_page_url"))

    ids = work.get("ids") or {}
    pmcid = None
    match = _PMCID_RE.search(str(ids.get("pmcid") or ""))
    if match:
        pmcid = "PMC" + match.group(1)

    return {
        "openalex_id": wid,
        "doi": db.normalize_doi(work.get("doi")),
        "title": work.get("title") or work.get("display_name"),
        "year": work.get("publication_year"),
        "journal": journal,
        "first_author": first_author,
        "pdf_urls": pdf_urls,
        "landing_urls": landing_urls,
        "pmcid": pmcid,
    }


def _enrich_openalex(paper_ids, *, lookup=None, batch_size=OPENALEX_BATCH_SIZE):
    """批量取 OpenAlex 元数据。返回 ({W id: info}, warnings)；失败不阻塞。"""
    ids = [pid for pid in paper_ids if pid]
    if not ids:
        return {}, []
    lookup = lookup or _pyalex_lookup
    infos, warnings = {}, []
    for chunk in _chunks(ids, batch_size):
        try:
            works = lookup(chunk) or {}
        except Exception as exc:     # noqa: BLE001 — 补元数据失败不阻塞下载
            warnings.append(f"openalex batch {chunk[0]}..{chunk[-1]} failed: "
                            f"{_exc_reason(exc)}")
            continue
        for wid, work in works.items():
            norm = db.normalize_id(wid) or wid
            if isinstance(work, dict):
                infos[norm] = _work_info(work)
    return infos, warnings


# --------------------------------------------------------------------------
# 落地页 HTML 解析：PDF 链接 / SI 链接
# --------------------------------------------------------------------------

def _absolute_url(base_url, href):
    if not href:
        return None
    href = href.strip().replace("&amp;", "&")
    low = href.lower()
    if low.startswith(("javascript:", "mailto:", "#", "data:")):
        return None
    url = urljoin(base_url, href)
    if not url.lower().startswith(("http://", "https://")):
        return None
    return url


def _add_link(bucket, base_url, href):
    url = _absolute_url(base_url, href)
    if url and url not in bucket:
        bucket.append(url)


def html_base_url(html, fallback_url):
    """落地页里相对链接的解析基准：``<base href>`` → canonical → 请求 URL。

    doi.org 解析会 302 到出版商页面；http_get 只回字节、拿不到最终 URL，
    因此优先用页面自己声明的 base/canonical（很多出版商都会给），否则退回请求 URL。
    """
    if not html:
        return fallback_url
    match = re.search(r'<base\b[^>]*href\s*=\s*["\']([^"\']+)',
                      html, re.IGNORECASE)
    if match:
        return _absolute_url(fallback_url, match.group(1)) or fallback_url
    for tag in re.finditer(r'<link\b[^>]*>', html, re.IGNORECASE):
        text = tag.group(0)
        if not re.search(r'rel\s*=\s*["\'][^"\']*canonical', text, re.I):
            continue
        href = re.search(r'href\s*=\s*["\']([^"\']+)', text, re.I)
        if href:
            return _absolute_url(fallback_url, href.group(1)) or fallback_url
    return fallback_url


def extract_pdf_links(html, base_url):
    """从落地页 HTML 提取候选正文 PDF 链接（有序、去重、最多 6 个）。

    覆盖出版商常见形态：Highwire ``citation_pdf_url`` meta、``<link
    type="application/pdf">``、锚文本/ href 含 pdf 的 <a>、iframe/embed/object。
    SI 链接（Supporting Information / mmc…）会被排除，避免把附件当正文。
    """
    if not html:
        return []
    links = []

    for pattern in (
        r'<meta[^>]+name\s*=\s*["\']citation_pdf_url["\'][^>]*'
        r'content\s*=\s*["\']([^"\']+)',
        r'<meta[^>]+content\s*=\s*["\']([^"\']+)["\'][^>]*'
        r'name\s*=\s*["\']citation_pdf_url',
    ):
        for match in re.finditer(pattern, html, re.IGNORECASE):
            _add_link(links, base_url, match.group(1))

    for tag in re.finditer(r'<link\b[^>]*>', html, re.IGNORECASE):
        text = tag.group(0)
        if not re.search(r'type\s*=\s*["\']application/pdf', text, re.I):
            continue
        href = re.search(r'href\s*=\s*["\']([^"\']+)', text, re.I)
        if href:
            _add_link(links, base_url, href.group(1))

    for match in re.finditer(r'<a\b([^>]*)>(.*?)</a>', html, re.IGNORECASE | re.S):
        attrs, inner = match.group(1), match.group(2)
        href_match = re.search(r'href\s*=\s*["\']([^"\']+)', attrs, re.I)
        if not href_match:
            continue
        href = href_match.group(1)
        text = re.sub(r"<[^>]+>", " ", inner)
        label = f"{href} {text}"
        if _SI_TEXT_RE.search(label) or _SI_HREF_RE.search(href):
            continue
        low_href = href.lower()
        looks_pdf = (".pdf" in low_href or "/pdf/" in low_href
                     or "pdfdirect" in low_href or "pdfft" in low_href
                     or "download" in low_href)
        if looks_pdf or re.search(r"\bpdf\b|full[\s-]*text|download",
                                  text, re.IGNORECASE):
            _add_link(links, base_url, href)

    for match in re.finditer(
            r'<(?:iframe|embed|object)\b[^>]*?(?:src|data)\s*=\s*["\']([^"\']+)',
            html, re.IGNORECASE):
        if ".pdf" in match.group(1).lower():
            _add_link(links, base_url, match.group(1))

    return links[:6]


def extract_si_links(html, base_url):
    """从落地页 HTML 提取 Supporting Information / Supplementary 链接。"""
    if not html:
        return []
    links = []

    for match in re.finditer(r'<a\b([^>]*)>(.*?)</a>', html, re.IGNORECASE | re.S):
        attrs, inner = match.group(1), match.group(2)
        href_match = re.search(r'href\s*=\s*["\']([^"\']+)', attrs, re.I)
        if not href_match:
            continue
        href = href_match.group(1)
        text = re.sub(r"<[^>]+>", " ", inner)
        labels = [href, text]
        for attr in ("title", "aria-label", "data-title"):
            attr_match = re.search(attr + r'\s*=\s*["\']([^"\']+)',
                                   attrs, re.I)
            if attr_match:
                labels.append(attr_match.group(1))
        label = " ".join(labels)
        if _SI_TEXT_RE.search(label) or _SI_HREF_RE.search(href):
            _add_link(links, base_url, href)

    for match in re.finditer(
            r'["\']([^"\']*(?:mmc\d+|suppl|supporting[-_ ]?info|supp[-_ ]?info'
            r'|_si\.|/si/)[^"\']*)["\']', html, re.IGNORECASE):
        _add_link(links, base_url, match.group(1))

    return links[:MAX_SI_FILES]


# --------------------------------------------------------------------------
# PDF 文本 / 身份核验
# --------------------------------------------------------------------------

def extract_pdf_pages(pdf_bytes, max_pages=MAX_TEXT_PAGES):
    """PDF bytes → 前 max_pages 页文本列表；PyPDF2 缺失/损坏返回 None。"""
    try:
        import PyPDF2
    except ImportError:
        return None
    try:
        reader = PyPDF2.PdfReader(io.BytesIO(pdf_bytes))
        pages = []
        for index, page in enumerate(reader.pages):
            if index >= max_pages:
                break
            try:
                pages.append(page.extract_text() or "")
            except Exception:        # 单页解析失败不应拖垮整篇
                pages.append("")
        return pages
    except Exception:                # noqa: BLE001 — 损坏 PDF 视为不可读
        return None


def title_tokens(title):
    """标题 → 小写内容 token（去虚词；无英文 token 时返回空表）。"""
    if not title:
        return []
    tokens = _TOKEN_RE.findall(str(title).lower())
    content = [t for t in tokens if t not in _TITLE_STOPWORDS and len(t) >= 2]
    return content or tokens


def title_overlap(title, text):
    """标题 token 在页面文本中的命中比例（0~1）。"""
    tokens = title_tokens(title)
    if not tokens or not text:
        return 0.0
    page_tokens = set(_TOKEN_RE.findall(str(text).lower()))
    hits = sum(1 for token in tokens if token in page_tokens)
    return hits / len(tokens)


def check_identity(pages, doi, title):
    """第一页身份核验 → dict(verified, verified_by, title_overlap, reason)。

    verified: True=通过 / False=不匹配（不得归档为 paper.pdf）/ None=无法核验。
    与 handoff.py 的 V0.1 规则一致：扫描件文本过薄记 unverified，不算不匹配。
    """
    text = "\n".join(pages or [])
    if pages is None or not text.strip():
        return {"verified": None, "verified_by": None,
                "title_overlap": None, "reason": "text_unreadable"}

    first_page = pages[0] if pages else ""
    low = first_page.lower()
    compact = re.sub(r"\s+", "", low)
    normalized = db.normalize_doi(doi)
    if normalized and (normalized in low or normalized in compact):
        return {"verified": True, "verified_by": "doi",
                "title_overlap": None, "reason": None}

    if not title_tokens(title):
        return {"verified": None, "verified_by": None,
                "title_overlap": None, "reason": "title_unverifiable"}

    overlap = title_overlap(title, first_page)
    if overlap >= TITLE_OVERLAP_MIN:
        return {"verified": True, "verified_by": "title",
                "title_overlap": round(overlap, 3), "reason": None}
    if len(text.strip()) < MIN_IDENTITY_TEXT_CHARS:
        return {"verified": None, "verified_by": None,
                "title_overlap": round(overlap, 3), "reason": "text_too_thin"}
    return {"verified": False, "verified_by": None,
            "title_overlap": round(overlap, 3), "reason": "identity_mismatch"}


# --------------------------------------------------------------------------
# 候选选取 / 归档状态
# --------------------------------------------------------------------------

def _paper_columns(conn):
    return {row[1] for row in conn.execute("PRAGMA table_info(papers)")}


def load_candidates(conn, labels=DEFAULT_LABELS):
    """按 label 取候选；返回 (rows_as_dict, warnings)。

    归档完整且 verified 的行在这里也只做"待判定"，具体跳过在 fetch_papers 内完成。
    """
    labels = tuple(labels or DEFAULT_LABELS)
    invalid = [label for label in labels if label not in db.LABELS]
    if invalid:
        raise ValueError(f"invalid labels {invalid}; allowed {db.LABELS}")
    columns = _paper_columns(conn)
    warnings = []
    if "label" not in columns:
        return [], ["papers.label 列不存在：请先用 scripts/db.py 的 connect() 迁移到 V0.2"]
    marks = ",".join("?" * len(labels))
    sql = (f"SELECT * FROM papers WHERE label IN ({marks}) "
           "ORDER BY COALESCE(priority, 0) DESC, COALESCE(score, 0) DESC, id ASC")
    rows = [dict(row) for row in conn.execute(sql, list(labels))]
    if "archive_path" not in columns:
        for row in rows:
            row["archive_path"] = None
        warnings.append("papers.archive_path 列不存在：按“未归档”处理")
    return rows, warnings


def archive_state(workspace, archive_path):
    """检查已有归档 → ('missing'|'complete'|'incomplete', dir, meta)。

    complete 要求：paper.pdf 非空 + paper.meta.json 可解析且 verified is True +
    text.txt 存在（text.txt 可为空：扫描件无法抽文本，但文件必须在）。
    """
    if not archive_path:
        return "missing", None, None
    directory = Path(archive_path)
    if not directory.is_absolute():
        directory = Path(workspace) / directory
    meta = None
    meta_path = directory / "paper.meta.json"
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = None
    pdf_path = directory / "paper.pdf"
    pdf_ok = pdf_path.is_file() and pdf_path.stat().st_size > 0
    text_ok = (directory / "text.txt").is_file()
    verified = bool(isinstance(meta, dict) and meta.get("verified") is True)
    if pdf_ok and text_ok and verified:
        return "complete", directory, meta
    return "incomplete", directory, meta


def _read_only_dois(path):
    """读取 --only-dois 文件：每行一个 DOI，# 注释；返回规范化 DOI 列表。"""
    dois = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        doi = db.normalize_doi(line)
        if doi:
            dois.append(doi)
    return dois


# --------------------------------------------------------------------------
# 失败队列 / 事件
# --------------------------------------------------------------------------

def _read_queue(path):
    path = Path(path)
    if not path.is_file():
        return []
    try:
        with open(path, encoding="utf-8", newline="") as fh:
            return [dict(row) for row in csv.DictReader(fh)]
    except (OSError, csv.Error, ValueError):
        return []


def update_manual_queue(workspace, failures, succeeded_ids=()):
    """幂等维护 manual_pdf_queue.csv：更新本次失败、移除本次成功，保留其余行。

    队列只增删"本次涉及的论文"，单篇失败绝不抛异常、绝不阻塞其余文献。
    """
    path = Path(workspace) / EXPORT_DIRNAME / QUEUE_NAME
    existing = _read_queue(path)
    by_id = {row.get("id"): row for row in existing if row.get("id")}
    for pid in succeeded_ids:
        by_id.pop(pid, None)
    for failure in failures:
        by_id[failure["id"]] = failure
    ordered = [by_id[pid] for pid in sorted(by_id)]
    if not ordered:
        if path.exists():
            try:
                path.unlink()
            except OSError:
                pass
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(QUEUE_COLUMNS),
                                lineterminator="\n")
        writer.writeheader()
        for row in ordered:
            writer.writerow({key: ("" if row.get(key) is None else row.get(key))
                             for key in QUEUE_COLUMNS})
    return path


def _safe_update_queue(workspace, failures, succeeded_ids=()):
    """写失败队列的防御包装：磁盘/权限问题也不能中断整批（返回预期路径）。"""
    try:
        return update_manual_queue(workspace, failures, succeeded_ids)
    except OSError:
        return Path(workspace) / EXPORT_DIRNAME / QUEUE_NAME


def append_events(workspace, events):
    """追加 events.jsonl（每行一个 JSON），任何失败都不影响主流程。"""
    if not events:
        return None
    path = Path(workspace) / EVENTS_NAME
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8", newline="\n") as fh:
            for event in events:
                fh.write(json.dumps(event, ensure_ascii=False) + "\n")
    except OSError:
        return None
    return path


# --------------------------------------------------------------------------
# 单篇文献的瀑布流
# --------------------------------------------------------------------------

def _chain_entry(source, url, status, reason=None, **extra):
    entry = {"source": source, "url": url, "status": status}
    if reason:
        entry["reason"] = reason
    entry.update(extra)
    return entry


def _try_pdf_url(client, url, chain, source):
    """下载一个 PDF URL 并通过 is_pdf/大小检查；失败返回 None 且写 chain。"""
    try:
        data, ctype = _get_bytes(client, url, timeout=HTTP_TIMEOUT_PDF)
    except Exception as exc:         # noqa: BLE001
        chain.append(_chain_entry(source, url, "error", _exc_reason(exc)))
        return None
    if not download.is_pdf(data):
        chain.append(_chain_entry(
            source, url, "not_pdf",
            f"content-type={ctype or 'unknown'}, {len(data)}B"))
        return None
    if len(data) > MAX_PDF_BYTES:
        chain.append(_chain_entry(source, url, "too_large", f"{len(data)}B"))
        return None
    return data


def _try_landing_page(client, url, chain):
    """取落地页 → ('pdf', bytes) / ('html', str) / (None, None)。"""
    try:
        data, ctype = _get_bytes(client, url, timeout=HTTP_TIMEOUT)
    except Exception as exc:         # noqa: BLE001
        chain.append(_chain_entry(SOURCE_LANDING, url, "error", _exc_reason(exc)))
        return None, None
    if download.is_pdf(data):
        chain.append(_chain_entry(SOURCE_LANDING, url, "pdf", "landing page is a PDF"))
        return "pdf", data
    if len(data) > MAX_HTML_BYTES:
        chain.append(_chain_entry(SOURCE_LANDING, url, "too_large", f"{len(data)}B"))
        return None, None
    html = data.decode("utf-8", errors="replace")
    chain.append(_chain_entry(SOURCE_LANDING, url, "ok",
                              f"content-type={ctype or 'unknown'}"))
    return "html", html


def _failure_reason(chain, mismatch):
    """把各源原因压成一条精确、可写入 CSV 的 reason。"""
    if mismatch:
        detail = ", ".join(
            entry["source"] for entry in chain
            if entry.get("status") == "identity_mismatch")
        return f"identity_mismatch({detail})" if detail else "identity_mismatch"
    pieces = []
    for entry in chain:
        if entry.get("source") == "si_probe" or entry.get("status") == "ok":
            continue
        reason = entry.get("reason") or entry.get("status")
        pieces.append(f"{entry.get('source')}:{reason}")
    return "all_sources_failed[" + "; ".join(pieces[:8]) + "]"


def _reject_existing_archive(directory):
    """把上一次不匹配/不完整的归档文件移入 <dir>/rejected/，返回移动后的相对名。"""
    if not directory or not Path(directory).is_dir():
        return None
    source = Path(directory)
    rejected = source / "rejected"
    moved = []
    for name in ("paper.pdf", "paper.meta.json", "text.txt"):
        path = source / name
        if not path.is_file():
            continue
        rejected.mkdir(parents=True, exist_ok=True)
        target = rejected / name
        if target.exists():
            stem, suffix = target.stem, target.suffix
            index = 2
            while target.exists():
                target = rejected / f"{stem}_{index}{suffix}"
                index += 1
        try:
            os.replace(path, target)
            moved.append(name)
        except OSError:
            pass
    return f"rejected/{moved[0]}" if moved else None


def _si_filename(url, data, ctype, index):
    """SI 文件落盘名：优先 URL basename；无扩展名时按 content-type/魔数推断。"""
    name = unquote(Path(urlparse(url).path).name)
    name = re.sub(r"[^\w.\-]", "_", name).strip("._")
    extension = Path(name).suffix.lower()
    if extension not in ALLOWED_SI_EXTENSIONS:
        guess = ""
        low_ctype = (ctype or "").lower()
        if "pdf" in low_ctype:
            guess = ".pdf"
        elif "word" in low_ctype or "officedocument.wordprocessing" in low_ctype:
            guess = ".docx"
        elif "sheet" in low_ctype or "officedocument.spreadsheet" in low_ctype:
            guess = ".xlsx"
        elif "zip" in low_ctype:
            guess = ".zip"
        elif data[:5] == b"%PDF-":
            guess = ".pdf"
        elif data[:2] == b"PK":
            guess = ".zip"
        if not guess:
            return None, "unsupported_type"
        base = name.rsplit(".", 1)[0] if "." in name else name
        name = (base or f"si_{index}") + guess
    return (name or f"si_{index}{extension}"), None


def _download_si(client, archive_directory, si_urls):
    """下载 SI 到 <archive>/si/；返回 (si_status, files, errors)。"""
    si_directory = Path(archive_directory) / "si"
    si_directory.mkdir(parents=True, exist_ok=True)
    saved, errors = [], []
    for index, url in enumerate(si_urls[:MAX_SI_FILES], start=1):
        try:
            data, ctype = _get_bytes(client, url, timeout=HTTP_TIMEOUT)
        except Exception as exc:     # noqa: BLE001
            errors.append({"url": url, "reason": _exc_reason(exc)})
            continue
        if not data:
            errors.append({"url": url, "reason": "empty"})
            continue
        if len(data) > MAX_SI_BYTES:
            errors.append({"url": url, "reason": f"too_large({len(data)}B)"})
            continue
        filename, problem = _si_filename(url, data, ctype, index)
        if problem:
            errors.append({"url": url, "reason": problem})
            continue
        target = si_directory / filename
        counter = 2
        while target.exists():
            target = si_directory / (Path(filename).stem + f"_{counter}"
                                     + Path(filename).suffix)
            counter += 1
        try:
            _write_bytes_atomic(target, data)
        except OSError as exc:
            errors.append({"url": url, "reason": _exc_reason(exc)})
            continue
        saved.append({
            "url": url,
            "file": _relpath(target, archive_directory),
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        })
    if not si_urls:
        return "none", saved, errors
    return ("found_downloaded" if saved else "found_failed"), saved, errors


def _probe_si(client, chain, info, doi, archive_directory):
    """SI 探测 + 下载：优先用瀑布阶段已抓到的落地页；否则补抓一次。"""
    landing_pages = info.get("_landing_pages") or []
    if not landing_pages:
        probe_urls = list((info.get("landing_urls") or [])[:1])
        if not probe_urls and doi:
            probe_urls = [DOI_RESOLVER + doi]
        for url in probe_urls[:1]:
            kind, payload = _try_landing_page(client, url, chain)
            if kind == "html":
                landing_pages.append((html_base_url(payload, url), payload))
                chain.append(_chain_entry("si_probe", url, "ok"))
                break
            chain.append(_chain_entry("si_probe", url, "miss", "no html for SI probe"))
    if not landing_pages:
        return "unknown", [], []

    si_urls = []
    for page_url, html in landing_pages:
        for url in extract_si_links(html, page_url):
            if url not in si_urls:
                si_urls.append(url)
    if not si_urls:
        return "none", [], []
    return _download_si(client, archive_directory, si_urls)


# --------------------------------------------------------------------------
# 单篇处理（瀑布 + 归档 + 队列行）
# --------------------------------------------------------------------------

def _process_paper(conn, workspace, client, row, info, *, sleep=0.0):
    """处理一篇论文；返回 (entry, failure_row_or_None, si_count)。永不抛异常。"""
    started = time.monotonic()
    paper_id = row.get("id")
    doi = db.normalize_doi(row.get("doi"))
    title = row.get("title") or ""
    year = row.get("year") or info.get("year")
    chain = []
    found = {"pdf": None, "source": None, "pages": None, "identity": None,
             "mismatch": False}
    info = dict(info or {})
    info.setdefault("_landing_pages", [])

    def consider(data, source, url):
        pages = extract_pdf_pages(data)
        identity = check_identity(pages, doi, title)
        if identity["verified"] is False:
            chain.append(_chain_entry(source, url, "identity_mismatch",
                                      "first-page DOI/title mismatch",
                                      title_overlap=identity["title_overlap"]))
            found["mismatch"] = True
            return False
        chain.append(_chain_entry(source, url, "ok",
                                  verified=identity["verified"],
                                  verified_by=identity["verified_by"]))
        found.update(pdf=data, source=source, pages=pages,
                     identity=identity)
        return True

    # ---- 1) OpenAlex OA 直连 ----
    for url in (info.get("pdf_urls") or [])[:MAX_PDF_URLS_PER_SOURCE]:
        data = _try_pdf_url(client, url, chain, SOURCE_OPENALEX)
        if data is not None and consider(data, SOURCE_OPENALEX, url):
            break

    # ---- 2) 出版商落地页 ----
    if found["pdf"] is None:
        landing_urls = list(info.get("landing_urls") or [])
        if doi:
            resolver = DOI_RESOLVER + doi
            if resolver not in landing_urls:
                landing_urls.append(resolver)
        for url in landing_urls[:MAX_LANDING_URLS]:
            kind, payload = _try_landing_page(client, url, chain)
            if kind == "pdf":
                if consider(payload, SOURCE_LANDING, url):
                    break
                continue
            if kind != "html":
                continue
            base_url = html_base_url(payload, url)
            info["_landing_pages"].append((base_url, payload))
            for pdf_url in extract_pdf_links(payload, base_url)[:MAX_LANDING_PDF_LINKS]:
                data = _try_pdf_url(client, pdf_url, chain, SOURCE_LANDING)
                if data is not None and consider(data, SOURCE_LANDING, pdf_url):
                    break
            if found["pdf"] is not None:
                break

    # ---- 3) PMC PoW（复用 download.pmc_pow_get） ----
    pmcid = info.get("pmcid")
    if found["pdf"] is None:
        if pmcid:
            pmc_url = PMC_PDF_TMPL.format(pmcid=pmcid)
            data = _retry_call(lambda: download.pmc_pow_get(pmc_url))
            if data is not None and download.is_pdf(data):
                consider(data, SOURCE_PMC, pmc_url)
            else:
                chain.append(_chain_entry(SOURCE_PMC, pmc_url, "miss",
                                          "pow_fail_or_not_pdf"))
        else:
            chain.append(_chain_entry(SOURCE_PMC, None, "skipped", "no_pmcid"))

    # ---- 4) Semantic Scholar（复用 download.s2_lookup + oa_fetch） ----
    if found["pdf"] is None:
        if doi:
            s2_meta = _retry_call(lambda: download.s2_lookup(doi))
            if s2_meta:
                data, reason = None, None
                for _attempt in range(IMMEDIATE_RETRY_ATTEMPTS):
                    try:
                        data, reason = download.oa_fetch(doi, s2_meta)
                    except Exception as exc:     # noqa: BLE001
                        data, reason = None, _exc_reason(exc)
                    if data is not None:
                        break
                if data is not None and download.is_pdf(data):
                    consider(data, SOURCE_S2,
                             f"https://api.semanticscholar.org/graph/v1/paper/DOI:{doi}")
                else:
                    chain.append(_chain_entry(SOURCE_S2, None, "miss",
                                              reason or "no_oa_pdf"))
            else:
                chain.append(_chain_entry(SOURCE_S2, None, "miss",
                                          "no_s2_metadata"))
        else:
            chain.append(_chain_entry(SOURCE_S2, None, "skipped", "no_doi"))

    # 礼貌间隔：仅真正联网尝试过的论文才等待
    if sleep and sleep > 0:
        time.sleep(sleep)

    # ---- 失败：写队列行（不创建归档目录；旧的不完整归档移入 rejected/） ----
    if found["pdf"] is None:
        state, directory, _ = archive_state(workspace, row.get("archive_path"))
        rejected = None
        if directory is not None and state == "incomplete":
            rejected = _reject_existing_archive(directory)
        reason = _failure_reason(chain, found["mismatch"])
        failure = {
            "id": paper_id,
            "doi": doi or "",
            "title": title,
            "year": year if year is not None else "",
            "label": row.get("label") or "",
            "reason": reason,
            "attempted_sources": ",".join(
                dict.fromkeys(entry["source"] for entry in chain
                              if entry.get("source") != "si_probe")),
            "urls": " | ".join(dict.fromkeys(
                entry["url"] for entry in chain if entry.get("url")))[:2000],
            "last_tried_at": _now_iso(),
        }
        entry = {
            "id": paper_id, "doi": doi, "title": title, "year": year,
            "label": row.get("label"),
            "evidence_level": row.get("evidence_level"),
            "status": "failed", "archive_path": None, "source": None,
            "source_chain": chain, "verified": found["identity"]["verified"]
            if found["identity"] else (False if found["mismatch"] else None),
            "verified_by": None,
            "verification_reason": ("identity_mismatch" if found["mismatch"]
                                    else "no_pdf_fetched"),
            "si_status": "unknown", "si_files": [], "reason": reason,
            "rejected": rejected, "elapsed_ms": int((time.monotonic() - started) * 1000),
        }
        return entry, failure, 0

    # ---- 成功：SI 探测/下载 + 写归档 + 更新 DB ----
    pdf_bytes = found["pdf"]
    pages = found["pages"]
    text = "\n".join(pages) if pages else ""
    directory_name = archive_dirname(year, info.get("first_author"),
                                     info.get("journal"), paper_id)
    directory = Path(workspace) / ARCHIVE_DIRNAME / directory_name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "si").mkdir(parents=True, exist_ok=True)
    _write_bytes_atomic(directory / "paper.pdf", pdf_bytes)
    _write_text_atomic(directory / "text.txt", text)

    si_status, si_files, si_errors = _probe_si(client, chain, info, doi, directory)

    identity = found["identity"] or {}
    meta = {
        "doi": doi,
        "title": title,
        "year": year,
        "journal": info.get("journal"),
        "first_author": info.get("first_author"),
        "openalex_id": db.normalize_id(paper_id) or paper_id,
        "label": row.get("label"),
        "evidence_level": row.get("evidence_level"),
        "source_chain": chain,
        "verified": identity.get("verified"),
        "verified_by": identity.get("verified_by"),
        "verification_reason": identity.get("reason"),
        "si_status": si_status,
        "si_files": si_files,
        "si_errors": si_errors,
        "fetched_at": _now_iso(),
        "archive_dir": _relpath(directory, workspace),
        "source": found["source"],
        "pdf_bytes": len(pdf_bytes),
        "pdf_sha256": hashlib.sha256(pdf_bytes).hexdigest(),
        "pages_total": len(pages or []),
        "text_chars": len(text),
        "fetcher": FETCHER_VERSION,
    }
    _write_text_atomic(directory / "paper.meta.json",
                       json.dumps(meta, ensure_ascii=False, indent=2) + "\n")

    archive_rel = _relpath(directory, workspace)
    try:
        db.set_archive(conn, paper_id, archive_path=archive_rel,
                       full_text=1 if text.strip() else 0)
        conn.commit()
    except Exception:                # noqa: BLE001 — DB 更新失败不回滚已落盘归档
        pass

    entry = {
        "id": paper_id, "doi": doi, "title": title, "year": year,
        "label": row.get("label"), "evidence_level": row.get("evidence_level"),
        "status": "succeeded", "archive_path": archive_rel,
        "source": found["source"], "source_chain": chain,
        "verified": identity.get("verified"),
        "verified_by": identity.get("verified_by"),
        "verification_reason": identity.get("reason"),
        "si_status": si_status, "si_files": si_files,
        "reason": None,
        "elapsed_ms": int((time.monotonic() - started) * 1000),
    }
    return entry, None, len(si_files)


# --------------------------------------------------------------------------
# 公共入口
# --------------------------------------------------------------------------

def fetch_papers(conn, workspace, *, labels=DEFAULT_LABELS, limit=None,
                 sleep=1.2, dry_run=False, http_get=None, session=None,
                 only_dois=None, openalex_lookup=None,
                 enrich_openalex=True) -> dict:
    """多源瀑布下载 + 一文一档归档；返回 report dict（永不因单篇失败抛异常）。

    参数：
      conn            db.connect() 打开的 sqlite 连接（row_factory=sqlite3.Row）。
      workspace       运行目录：archive/、exports/、events.jsonl 都写在这里。
      labels          只处理这些 label 的论文（默认 DIRECT,REVIEW）。
      limit           最多处理 N 篇候选（按 priority/score/id 排序后截断）。
      sleep           每篇真实尝试后的礼貌间隔秒数（测试传 0）。
      dry_run         只列计划：不联网、不写盘。
      http_get        注入的传输层，签名 (url, timeout=..., jar=None) →
                      (bytes, content-type)；用于离线测试/自定义会话。
      session         requests 风格 session（有 .get(url, timeout=...)）；优先用 http_get。
      only_dois       DOI 文件路径；只处理其中出现的 DOI。
      openalex_lookup 注入的批量查询函数：list[W id] → {W id: work dict}。
      enrich_openalex 是否调用 OpenAlex 补 OA 位置（默认 True；离线可关）。

    返回（契约字段 + 便于审计的附加字段）：
      {attempted, succeeded, failed, skipped_existing, si_downloaded,
       verification:{verified, unverified, mismatch}, failures:[...],
       papers:[...], candidates_total, selected, labels, dry_run,
       openalex:{requested, enriched, warnings}, warnings, ...}
    """
    workspace = Path(workspace)
    archive_root = workspace / ARCHIVE_DIRNAME
    started_at = _now_iso()
    warnings = []

    rows, load_warnings = load_candidates(conn, labels)
    warnings.extend(load_warnings)
    candidates_total = len(rows)
    if candidates_total == 0:
        warnings.append(
            f"没有 label IN {list(labels)} 的候选：请先运行筛选"
            "（screening.py / litscout）写入 label，再运行 fetch")

    only_dois_set = None
    if only_dois:
        requested = _read_only_dois(only_dois)
        only_dois_set = set(requested)
        known = {db.normalize_doi(row.get("doi")) for row in rows}
        missing = [doi for doi in requested if doi not in known]
        if missing:
            warnings.append(
                f"--only-dois：{len(missing)} 个 DOI 不在候选集合中，已忽略"
                f"（{missing[:3]}…）")
        rows = [row for row in rows
                if db.normalize_doi(row.get("doi")) in only_dois_set]
    if limit is not None:
        rows = rows[: max(0, int(limit))]

    selected = len(rows)
    report = {
        "version": FETCHER_VERSION,
        "phase": "1.5",
        "workspace": str(workspace),
        "archive_root": str(archive_root),
        "queue_path": str(workspace / EXPORT_DIRNAME / QUEUE_NAME),
        "started_at": started_at,
        "labels": list(labels),
        "dry_run": bool(dry_run),
        "candidates_total": candidates_total,
        "selected": selected,
        "attempted": 0,
        "succeeded": 0,
        "failed": 0,
        "skipped_existing": 0,
        "si_downloaded": 0,
        "verification": {"verified": 0, "unverified": 0, "mismatch": 0},
        "failures": [],
        "papers": [],
        "openalex": {"requested": 0, "enriched": 0, "warnings": []},
        "warnings": warnings,
    }

    if dry_run:
        planned = []
        for row in rows:
            state, directory, meta = archive_state(
                workspace, row.get("archive_path"))
            planned.append({
                "id": row.get("id"), "doi": row.get("doi"),
                "title": row.get("title"), "year": row.get("year"),
                "label": row.get("label"),
                "archive_path": (_relpath(directory, workspace)
                                 if directory is not None else None),
                "planned": "already_archived" if state == "complete"
                           else "would_fetch",
                "previous_state": state,
            })
        report["papers"] = planned
        report["skipped_existing"] = sum(
            1 for item in planned if item["planned"] == "already_archived")
        report["finished_at"] = _now_iso()
        return report

    # ---- 归档完整且 verified 的先跳过（幂等，且不为它们发任何网络请求） ----
    pending_rows = []
    for row in rows:
        paper_id = row.get("id")
        state, directory, meta = archive_state(
            workspace, row.get("archive_path"))
        if state == "complete":
            report["skipped_existing"] += 1
            report["papers"].append({
                "id": paper_id, "doi": row.get("doi"),
                "title": row.get("title"), "year": row.get("year"),
                "label": row.get("label"),
                "status": "skipped_existing",
                "archive_path": _relpath(directory, workspace),
                "source": None, "source_chain": [],
                "verified": True,
                "si_status": (meta or {}).get("si_status"),
                "reason": "already_archived_verified",
            })
        else:
            pending_rows.append(row)

    # ---- 批量补 OpenAlex OA 位置（只对真正要下载的候选） ----
    infos = {}
    if enrich_openalex and pending_rows:
        paper_ids = [row.get("id") for row in pending_rows]
        infos, openalex_warnings = _enrich_openalex(
            paper_ids, lookup=openalex_lookup)
        report["openalex"] = {
            "requested": len(paper_ids),
            "enriched": len(infos),
            "warnings": openalex_warnings,
        }
        warnings.extend(openalex_warnings)

    getter = _make_getter(http_get=http_get, session=session)
    client = _Http(getter)

    failures, succeeded_ids = [], []
    verification = {"verified": 0, "unverified": 0, "mismatch": 0}
    attempted = 0

    with _patched_download_http(getter):
        for row in pending_rows:
            paper_id = row.get("id")
            attempted += 1
            info = infos.get(db.normalize_id(paper_id)) or {}
            try:
                entry, failure, si_count = _process_paper(
                    conn, workspace, client, row, info, sleep=sleep)
            except Exception as exc:     # noqa: BLE001 — 防御：单篇异常不拖垮队列
                reason = f"internal_error:{_exc_reason(exc)}"
                failure = {
                    "id": paper_id, "doi": row.get("doi") or "",
                    "title": row.get("title") or "",
                    "year": row.get("year") or "",
                    "label": row.get("label") or "", "reason": reason,
                    "attempted_sources": "", "urls": "",
                    "last_tried_at": _now_iso(),
                }
                entry = {
                    "id": paper_id, "doi": row.get("doi"),
                    "title": row.get("title"), "year": row.get("year"),
                    "label": row.get("label"), "status": "failed",
                    "archive_path": None, "source": None, "source_chain": [],
                    "verified": None, "si_status": "unknown",
                    "si_files": [], "reason": reason,
                }
                si_count = 0

            event = {
                "type": "fetch_result",
                "status": entry["status"],
                "paper_id": paper_id,
                "doi": entry.get("doi"),
                "title": entry.get("title"),
                "label": row.get("label"),
                "archive_path": entry.get("archive_path"),
                "source": entry.get("source"),
                "attempted_sources": (failure or {}).get("attempted_sources"),
                "verified": entry.get("verified"),
                "si_status": entry.get("si_status"),
                "si_files": len(entry.get("si_files") or []),
                "reason": entry.get("reason"),
                "at": _now_iso(),
            }
            append_events(workspace, [event])

            report["papers"].append(entry)
            if failure is not None:
                failures.append(failure)
                report["failed"] += 1
                if entry.get("verification_reason") == "identity_mismatch":
                    verification["mismatch"] += 1
            else:
                report["succeeded"] += 1
                succeeded_ids.append(paper_id)
                report["si_downloaded"] += si_count
                verified = entry.get("verified")
                if verified is True:
                    verification["verified"] += 1
                elif verified is None:
                    verification["unverified"] += 1
                else:
                    verification["mismatch"] += 1

            # 失败不阻塞：立即落盘队列，保证中途崩溃也有记录
            if failures:
                _safe_update_queue(workspace, failures, succeeded_ids)

    report["attempted"] = attempted
    report["verification"] = verification
    report["failures"] = failures
    report["queue_path"] = str(_safe_update_queue(
        workspace, failures, succeeded_ids))
    append_events(workspace, [{
        "type": "fetch_finish",
        "attempted": report["attempted"],
        "succeeded": report["succeeded"],
        "failed": report["failed"],
        "skipped_existing": report["skipped_existing"],
        "si_downloaded": report["si_downloaded"],
        "at": _now_iso(),
    }])
    report["finished_at"] = _now_iso()
    return report


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def build_parser():
    parser = argparse.ArgumentParser(
        description="LitScout V0.2 · Phase 1.5 FETCH：按 label 对已筛选文献做"
                    "多源瀑布下载、一文一档归档、SI 探测与失败队列。",
        epilog="退出码：0=流程完成（单篇失败见 exports/manual_pdf_queue.csv 与 "
               "fetch_report.json）；非 0=致命错误（如数据库不存在）。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--workspace", default=".",
                        help="workspace 目录，内含 lit_graph.sqlite（默认 .）")
    parser.add_argument("--labels", default=",".join(DEFAULT_LABELS),
                        help="只处理这些 label（逗号分隔，默认 DIRECT,REVIEW）")
    parser.add_argument("--limit", type=int, default=None,
                        help="最多处理 N 篇候选")
    parser.add_argument("--only-dois", default=None,
                        help="只处理该文件里的 DOI（每行一个，# 注释）")
    parser.add_argument("--dry-run", action="store_true",
                        help="只列计划，不联网、不写盘")
    parser.add_argument("--sleep", type=float, default=1.2,
                        help="每篇真实尝试后的礼貌间隔秒数（默认 1.2）")
    parser.add_argument("--no-openalex", action="store_true",
                        help="跳过 OpenAlex 批量补 OA 位置（只用 DOI 落地页 + S2）")
    parser.add_argument("--json-out", default=None,
                        help="报告输出路径（默认 <workspace>/fetch_report.json）")
    return parser


def _print_summary(report):
    print("\n=== LitScout V0.2 · Phase 1.5 fetch ===")
    print(f"候选 {report['candidates_total']}，本次处理 {report['selected']}"
          f"（attempted {report['attempted']}）")
    print(f"归档成功 {report['succeeded']}，失败 {report['failed']}，"
          f"已有跳过 {report['skipped_existing']}，SI 文件 {report['si_downloaded']}")
    verification = report["verification"]
    print(f"核验: 通过 {verification['verified']}，"
          f"无法核验 {verification['unverified']}，不匹配 {verification['mismatch']}")
    if report["dry_run"]:
        print("dry-run：未联网、未写归档/队列/报告（DB 仅做幂等 V0.2 列迁移）")
        for item in report.get("papers") or []:
            print(f"  PLAN {item.get('id')} {item.get('planned')}"
                  f" {item.get('doi') or '-'}")
    for warning in report.get("warnings") or []:
        print("  WARN", warning)
    if not report["dry_run"]:
        print(f"报告: {report.get('report_path')}")


def main(argv=None):
    args = build_parser().parse_args(argv)
    workspace = Path(args.workspace)
    db_file = db.db_path(workspace)
    if not db_file.exists():
        raise SystemExit(f"no database at {db_file}（请先运行 search_loop.py / db.py）")

    labels = tuple(label.strip() for label in args.labels.split(",")
                   if label.strip())
    # create=True 只做幂等的 V0.2 列迁移（ALTER TABLE ADD COLUMN），不破坏数据
    conn = db.connect(db_file, create=True)
    try:
        report = fetch_papers(
            conn, workspace, labels=labels, limit=args.limit,
            sleep=args.sleep, dry_run=args.dry_run,
            only_dois=args.only_dois,
            enrich_openalex=not args.no_openalex)
    finally:
        conn.close()

    report_path = Path(args.json_out) if args.json_out else workspace / REPORT_NAME
    report["report_path"] = str(report_path)
    if not args.dry_run:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        with open(report_path, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
    _print_summary(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
