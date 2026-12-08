#!/usr/bin/env python3
"""LitScout V0.1 · Phase 4 HANDOFF — CONFIRMED 文献 → 下载/重命名/核验/导出.

输入：``<workspace>/lit_graph.sqlite``（scripts/db.py 定义的两表 schema）。
输出（全部写到 ``<workspace>``）：
  confirmed_dois.txt    每行一个规范化 DOI（去重、排序）
  confirmed_no_doi.csv  CONFIRMED 但没有 DOI 的文献（id/title/year）
  summary.csv           全部文献一览
  deferred.csv          status=DEFERRED 的文献
  missing_pdf.csv       CONFIRMED 且下载/核验后仍无可用 PDF 的文献
  handoff_report.json   逐 DOI 报告（下载 / 核验 / SI 状态）

流程：
  1. 用 db.py 导出清单；
  2. 递归扫描 <papers-dir> 的 ``*.meta.json``（doi 字段）和 DOI 临时文件名
     （``10.1021_ja00527a032.pdf``），建立"已有 DOI 索引"——这是避免重跑
     handoff 时 download.py 因 rename.py 已改名而重复下载的关键修复；
  3. 只把索引里没有的 DOI 交给 scripts/download.py（--file 批量）；
     download.py 退出码 1 视为正常部分失败，单篇失败不阻断其余文献；
  4. 调 scripts/rename.py 把 DOI 临时名转成规范化文件名（sidecar 随文件改名）；
  5. 重新扫描索引，用 PyPDF2 读第一页做身份核验（规范化 DOI 命中，或标题
     token 重叠率 >= 0.6），并扫描前几页记录 SI（supporting information）状态；
  6. 写出报告与清单。PDF 存在但读不出文本时记 unverified，不算失败。

V0.1 不下载 SI（``si_downloaded`` 恒为 false），也不重写下载框架：handoff 只做
编排与核验，真正的联网下载/重命名复用 download.py / rename.py。

用法：
  python3 scripts/handoff.py --workspace ./phobol
  python3 scripts/handoff.py --workspace ./phobol --skip-download --skip-rename
  python3 scripts/handoff.py --workspace ./phobol --limit 20

退出码：0 = 流程完成（单篇下载/核验失败见 handoff_report.json 与
missing_pdf.csv）；非 0 = 致命错误（如数据库不存在）。
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:      # 允许 `python scripts/handoff.py` 与 pytest 直接导入
    sys.path.insert(0, str(SCRIPT_DIR))

import db  # noqa: E402  （scripts/db.py：V0.1 唯一数据库层）

# ---------------- 常量 ----------------

DOWNLOAD_SCRIPT = SCRIPT_DIR / "download.py"
RENAME_SCRIPT = SCRIPT_DIR / "rename.py"

DEFAULT_PAPERS_DIR = "papers"
REPORT_NAME = "handoff_report.json"

EXPORT_CONFIRMED_DOIS = "confirmed_dois.txt"
EXPORT_CONFIRMED_NO_DOI = "confirmed_no_doi.csv"
EXPORT_SUMMARY = "summary.csv"
EXPORT_DEFERRED = "deferred.csv"
EXPORT_MISSING_PDF = "missing_pdf.csv"

SUMMARY_COLUMNS = ("id", "doi", "title", "year", "status",
                   "score", "is_review", "depth", "reason")
DEFERRED_COLUMNS = ("id", "doi", "title", "year",
                    "score", "is_review", "depth", "reason")
NO_DOI_COLUMNS = ("id", "title", "year")
MISSING_COLUMNS = ("id", "doi", "title", "reason")

# 标题 token 重叠率阈值（task-1 契约）
TITLE_OVERLAP_MIN = 0.6
# 扫描版 PDF 只能抽出极少的样板文字：低于该字符数视为“无法核验”而非不匹配
MIN_IDENTITY_TEXT_CHARS = 200

# download.py 的临时文件名：DOI 的 "/" 换成 "_"
DOI_FILENAME_RE = re.compile(r"^(10\.\d{4,9})_(.+)$")
# download.py 失败行： "[FAIL] 10.xxx/yyy: reason"
DOWNLOAD_FAIL_RE = re.compile(r"^\[FAIL\]\s+(\S+):\s*(.*)$")
# SI 提及（V0.1 只记录状态，不下载）
SI_PATTERN = re.compile(r"supporting\s+information|supplementary", re.IGNORECASE)
_TOKEN_RE = re.compile(r"[a-z0-9]+")

# 标题 token 比对时忽略的英文虚词（避免 "of/the" 把重叠率撑高）
TITLE_STOPWORDS = {
    "a", "an", "the", "of", "in", "on", "to", "for", "and", "or", "by",
    "from", "with", "via", "under", "into", "at", "as", "is", "are", "was",
    "were", "be", "been", "being", "this", "that", "these", "those", "its",
    "their", "our", "using", "between", "towards", "toward", "within",
    "without", "during", "through", "after", "before",
}


# --------------------------------------------------------------------------
# 导出清单
# --------------------------------------------------------------------------

def write_text_lines(path, lines):
    """每行一个值；固定 UTF-8 + LF，保证重复运行字节稳定。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        for line in lines:
            f.write(str(line) + "\n")


def write_csv(path, columns, rows):
    """写 CSV；None → 空串，固定 LF。rows 可以是 dict 或与 columns 等长的序列。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(columns)
        for row in rows:
            if isinstance(row, dict):
                values = [row.get(col) for col in columns]
            else:
                values = list(row)
            writer.writerow(["" if v is None else v for v in values])


def _as_dict(row):
    return {key: row[key] for key in row.keys()}


def _row_order(row):
    """确定性排序：score 降序（None 视作 0），同分按 OpenAlex ID。"""
    score = row.get("score")
    return (-(float(score) if score is not None else 0.0), row.get("id") or "")


def export_tables(conn, workspace):
    """导出 4 个数据库级清单（missing_pdf.csv 要等下载/核验后才知道）。"""
    workspace = Path(workspace)

    all_rows = [_as_dict(r) for r in db.iter_papers(conn, order="score DESC, id ASC")]
    confirmed_rows = sorted((_as_dict(r) for r in db.confirmed(conn)), key=_row_order)
    deferred_rows = [_as_dict(r)
                     for r in db.iter_papers(conn, status="DEFERRED",
                                             order="score DESC, id ASC")]

    confirmed_dois, seen = [], set()
    for row in confirmed_rows:
        doi = db.normalize_doi(row.get("doi"))
        if doi and doi not in seen:
            seen.add(doi)
            confirmed_dois.append(doi)
    confirmed_dois.sort()
    no_doi_rows = [r for r in confirmed_rows if not db.normalize_doi(r.get("doi"))]

    write_text_lines(workspace / EXPORT_CONFIRMED_DOIS, confirmed_dois)
    write_csv(workspace / EXPORT_CONFIRMED_NO_DOI, NO_DOI_COLUMNS, no_doi_rows)
    write_csv(workspace / EXPORT_SUMMARY, SUMMARY_COLUMNS, all_rows)
    write_csv(workspace / EXPORT_DEFERRED, DEFERRED_COLUMNS, deferred_rows)

    return {
        "confirmed_rows": confirmed_rows,
        "confirmed_dois": confirmed_dois,
        "confirmed_no_doi": no_doi_rows,
        "summary_rows": all_rows,
        "deferred_rows": deferred_rows,
        "counts": {
            "confirmed_dois": len(confirmed_dois),
            "confirmed_no_doi": len(no_doi_rows),
            "summary": len(all_rows),
            "deferred": len(deferred_rows),
        },
    }


# --------------------------------------------------------------------------
# 已有 PDF 索引（关键修复：rename.py 改名后仍能认出已下载的 DOI）
# --------------------------------------------------------------------------

def scan_existing_pdfs(papers_dir):
    """递归扫描 papers 目录，建立 DOI → PDF 索引。

    两个来源（缺一不可）：
      1. ``*.meta.json`` 的 ``doi`` 字段——download.py 写，rename.py 改名时保留；
      2. DOI 临时文件名（``10.1021_ja00527a032.pdf``）——覆盖没有 sidecar 的老文件。
    只登记真实存在的 PDF，避免 sidecar 存在但 PDF 丢失时误判"已有"。
    """
    by_doi, by_stem, pdf_count = {}, {}, 0
    papers_dir = Path(papers_dir)
    if not papers_dir.is_dir():
        return {"by_doi": by_doi, "by_stem": by_stem, "pdf_count": pdf_count}

    for meta in sorted(papers_dir.rglob("*.meta.json")):
        pdf = meta.with_name(meta.name[: -len(".meta.json")] + ".pdf")
        if not pdf.is_file():
            continue
        try:
            data = json.loads(meta.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        doi = db.normalize_doi(data.get("doi") if isinstance(data, dict) else None)
        if doi:
            by_doi.setdefault(doi, pdf)
            by_stem.setdefault(doi.replace("/", "_"), pdf)

    for pdf in sorted(papers_dir.rglob("*.pdf")):
        pdf_count += 1
        match = DOI_FILENAME_RE.match(pdf.stem)
        if not match:
            continue
        by_stem.setdefault(pdf.stem, pdf)
        doi = db.normalize_doi(f"{match.group(1)}/{match.group(2)}")
        if doi:
            by_doi.setdefault(doi, pdf)
    return {"by_doi": by_doi, "by_stem": by_stem, "pdf_count": pdf_count}


def _index_has(index, doi):
    return bool(doi) and (doi in index["by_doi"]
                          or doi.replace("/", "_") in index["by_stem"])


def _index_path(index, doi):
    if not doi:
        return None
    return index["by_doi"].get(doi) or index["by_stem"].get(doi.replace("/", "_"))


def _relpath(path, base):
    try:
        return Path(path).relative_to(Path(base)).as_posix()
    except ValueError:
        return Path(path).as_posix()


# --------------------------------------------------------------------------
# PDF 核验：身份 + SI 状态
# --------------------------------------------------------------------------

def extract_pdf_pages(pdf_path, max_pages=3):
    """用 PyPDF2 提取前 max_pages 页文本；文件损坏 / 未装 PyPDF2 返回 None。"""
    try:
        import PyPDF2
    except ImportError:
        return None
    try:
        with open(pdf_path, "rb") as f:
            reader = PyPDF2.PdfReader(f)
            pages = []
            for i, page in enumerate(reader.pages):
                if i >= max_pages:
                    break
                try:
                    pages.append(page.extract_text() or "")
                except Exception:          # 单页解析失败不应拖垮整篇
                    pages.append("")
            return pages
    except Exception:
        return None


def title_tokens(title):
    """标题 → 小写内容 token（去掉虚词；标题无英文 token 时返回空表）。"""
    if not title:
        return []
    tokens = _TOKEN_RE.findall(str(title).lower())
    content = [t for t in tokens if t not in TITLE_STOPWORDS and len(t) >= 2]
    return content or tokens


def title_overlap(title, text):
    """标题 token 在页面文本中的命中比例（0~1）。"""
    tokens = title_tokens(title)
    if not tokens or not text:
        return 0.0
    page_tokens = set(_TOKEN_RE.findall(text.lower()))
    hits = sum(1 for token in tokens if token in page_tokens)
    return hits / len(tokens)


def check_identity(pages, doi, title):
    """第一页身份核验 → dict(verified, verified_by, title_overlap, reason)。

    verified 取值：True=通过，False=不匹配，None=无法核验（不算失败）。
    扫描版 PDF 往往只能抽出极少样板文字（如 "NII-Electronic Library Service"），
    这种情况记 text_too_thin（无法核验），不当作身份不匹配。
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
        # 标题没有可比对的英文 token（例如纯中文标题）→ 记为无法核验
        return {"verified": None, "verified_by": None,
                "title_overlap": None, "reason": "title_unverifiable"}

    overlap = title_overlap(title, first_page)
    if overlap >= TITLE_OVERLAP_MIN:
        return {"verified": True, "verified_by": "title",
                "title_overlap": round(overlap, 3), "reason": None}
    if len(text.strip()) < MIN_IDENTITY_TEXT_CHARS:
        # scanned PDFs often expose only a boilerplate line or two; that is
        # "cannot verify", not "wrong paper".
        return {"verified": None, "verified_by": None,
                "title_overlap": round(overlap, 3), "reason": "text_too_thin"}
    return {"verified": False, "verified_by": None,
            "title_overlap": round(overlap, 3), "reason": "identity_mismatch"}


def check_si(pages):
    """SI 提及状态 → dict(si_status, si_mentioned)。V0.1 只记录，不下载。"""
    if pages is None or not any((p or "").strip() for p in pages):
        return {"si_status": "unknown", "si_mentioned": None}
    mentioned = bool(SI_PATTERN.search("\n".join(pages)))
    return {"si_status": "mentioned" if mentioned else "not_mentioned",
            "si_mentioned": mentioned}


# --------------------------------------------------------------------------
# 复用现有脚本（subprocess，不重写下载框架）
# --------------------------------------------------------------------------

def _child_env():
    """子脚本统一用 UTF-8 输出。

    Windows 下 python 写管道时默认用 locale 编码（如 GBK），父进程按 UTF-8
    解码会把中文路径变成替换字符，甚至让回显 print 在 GBK 控制台崩掉。
    """
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _echo(line):
    """回显一行子进程输出；控制台编码不兼容时降级为 ASCII，绝不因回显崩溃。"""
    try:
        print(f"  {line}", flush=True)
    except UnicodeEncodeError:
        safe = line.encode("ascii", "replace").decode("ascii")
        print(f"  {safe}", flush=True)


def run_subprocess(cmd, echo=True):
    """运行子进程并流式回显输出；返回 (returncode, 合并后的输出文本)。"""
    try:
        proc = subprocess.Popen(
            [str(part) for part in cmd],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_child_env(),
        )
    except (OSError, ValueError) as exc:
        return 127, f"{type(exc).__name__}: {exc}"
    lines = []
    try:
        for line in proc.stdout:
            line = line.rstrip("\r\n")
            lines.append(line)
            if echo:
                _echo(line)
        returncode = proc.wait()
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    return returncode, "\n".join(lines)


def _tail(text, limit=20):
    lines = (text or "").splitlines()
    return lines[-limit:]


def parse_download_failures(output):
    """从 download.py 输出里解析 ``[FAIL] <doi>: <reason>`` → {normalized_doi: reason}。"""
    reasons = {}
    for line in (output or "").splitlines():
        match = DOWNLOAD_FAIL_RE.match(line.strip())
        if not match:
            continue
        doi = db.normalize_doi(match.group(1))
        if doi:
            reasons[doi] = match.group(2).strip() or "download_failed"
    return reasons


def call_download(dois, papers_dir, sleep, tmp_dir):
    """批量调用 scripts/download.py；返回 dict(returncode, attempted, reasons...)。"""
    if not dois:
        return {"called": False, "returncode": None, "attempted": 0,
                "reasons": {}, "output_tail": []}

    papers_dir = Path(papers_dir)
    papers_dir.mkdir(parents=True, exist_ok=True)
    fd, pending_name = tempfile.mkstemp(prefix=".handoff_dois_", suffix=".txt",
                                        dir=str(tmp_dir))
    os.close(fd)
    pending = Path(pending_name)
    try:
        pending.write_text("\n".join(dois) + "\n", encoding="utf-8")
        cmd = [sys.executable, str(DOWNLOAD_SCRIPT),
               "--file", str(pending),
               "--out", str(papers_dir),
               "--sleep", str(sleep)]
        returncode, output = run_subprocess(cmd)
    finally:
        try:
            pending.unlink()
        except OSError:
            pass
    return {"called": True, "returncode": returncode, "attempted": len(dois),
            "reasons": parse_download_failures(output),
            "output_tail": _tail(output)}


def call_rename(papers_dir):
    """调用 scripts/rename.py；返回 dict(returncode, output_tail...)。"""
    if not RENAME_SCRIPT.exists():
        return {"called": False, "returncode": None,
                "output_tail": [f"not found: {RENAME_SCRIPT}"]}
    cmd = [sys.executable, str(RENAME_SCRIPT), "--dir", str(papers_dir)]
    returncode, output = run_subprocess(cmd)
    return {"called": True, "returncode": returncode, "output_tail": _tail(output)}


# --------------------------------------------------------------------------
# 处理 + 报告
# --------------------------------------------------------------------------

def _build_worklist(confirmed_rows):
    """CONFIRMED 行 → [(normalized_doi, row)]，按 DOI 去重（保留 score 最高者）。"""
    worklist, seen = [], set()
    for row in confirmed_rows:
        doi = db.normalize_doi(row.get("doi"))
        if not doi or doi in seen:
            continue
        seen.add(doi)
        worklist.append((doi, row))
    return worklist


def _read_doi_file(path):
    """Reading a one-DOI-per-line file (# comments, blank lines skipped)."""
    dois = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        doi = db.normalize_doi(line)
        if doi:
            dois.append(doi)
    return dois


def _verify_worklist(worklist, index, existing_dois, download, skip_download,
                     workspace):
    """逐 DOI 核验，返回 (entries, missing_rows)。"""
    entries, missing = [], []
    fail_reasons = download.get("reasons") or {}
    for doi, row in worklist:
        pdf = _index_path(index, doi)
        was_existing = doi in existing_dois
        if pdf is None:
            if was_existing:
                reason = "pdf_lost_after_rename"
            elif skip_download:
                reason = "download_skipped"
            else:
                reason = fail_reasons.get(doi) or "download_failed"
            entries.append({
                "doi": doi,
                "paper_id": row.get("id"),
                "title": row.get("title"),
                "downloaded": False,
                "skipped_existing": was_existing,
                "verified": None,
                "verified_by": None,
                "title_overlap": None,
                "pdf": None,
                "si_status": "unknown",
                "si_mentioned": None,
                "si_downloaded": False,
                "failed_reason": reason,
                "verify_reason": None,
            })
            missing.append({"id": row.get("id"), "doi": doi,
                            "title": row.get("title"), "reason": reason})
            continue

        pages = extract_pdf_pages(pdf)
        identity = check_identity(pages, doi, row.get("title"))
        si = check_si(pages)
        failed_reason = identity["reason"] if identity["verified"] is False else None
        entries.append({
            "doi": doi,
            "paper_id": row.get("id"),
            "title": row.get("title"),
            "downloaded": (not was_existing) and not skip_download,
            "skipped_existing": was_existing,
            "verified": identity["verified"],
            "verified_by": identity["verified_by"],
            "title_overlap": identity["title_overlap"],
            "pdf": _relpath(pdf, workspace),
            "si_status": si["si_status"],
            "si_mentioned": si["si_mentioned"],
            "si_downloaded": False,
            "failed_reason": failed_reason,
            "verify_reason": identity["reason"],
        })
        if identity["verified"] is False:
            missing.append({"id": row.get("id"), "doi": doi,
                            "title": row.get("title"),
                            "reason": "identity_mismatch"})
    return entries, missing


def _summarize(entries, skip_download):
    verification = {"verified": 0, "mismatch": 0, "unverified": 0}
    si = {"mentioned": 0, "not_mentioned": 0, "unknown": 0, "downloaded": 0}
    downloaded = failed = skipped_existing = 0
    for entry in entries:
        if entry["pdf"] is not None:
            if entry["verified"] is True:
                verification["verified"] += 1
            elif entry["verified"] is False:
                verification["mismatch"] += 1
            else:
                verification["unverified"] += 1
            si[entry["si_status"]] = si.get(entry["si_status"], 0) + 1
        if entry["downloaded"]:
            downloaded += 1
        if entry["skipped_existing"]:
            skipped_existing += 1
        if entry["pdf"] is None and not entry["skipped_existing"] and not skip_download:
            failed += 1
    return verification, si, downloaded, failed, skipped_existing


def run_handoff(args):
    """执行 handoff 全流程并写报告；返回报告 dict。"""
    workspace = Path(args.workspace)
    papers_dir = Path(args.papers_dir) if args.papers_dir else workspace / DEFAULT_PAPERS_DIR
    report_path = Path(args.json_out) if args.json_out else workspace / REPORT_NAME
    db_file = db.db_path(workspace)
    if not db_file.exists():
        raise SystemExit(f"no database at {db_file}")

    warnings = []
    conn = db.connect(db_file, create=False)
    try:
        exports = export_tables(conn, workspace)
        db_stats = db.stats(conn)
    finally:
        conn.close()

    worklist_all = _build_worklist(exports["confirmed_rows"])
    worklist = worklist_all
    only_dois = None
    if args.only_dois:
        only_dois = _read_doi_file(args.only_dois)
        wanted = set(only_dois)
        worklist = [(doi, row) for doi, row in worklist_all if doi in wanted]
        known = {doi for doi, _ in worklist_all}
        missing_requested = [doi for doi in only_dois if doi not in known]
        if missing_requested:
            warnings.append(f"--only-dois：{len(missing_requested)} 个 DOI 不在 "
                            f"CONFIRMED 集合中，已忽略（{missing_requested[:3]}…）")
    if args.limit is not None:
        worklist = worklist[: max(0, args.limit)]

    # ---- 已有 PDF 索引（关键修复） ----
    index = scan_existing_pdfs(papers_dir)
    existing_dois = {doi for doi, _ in worklist if _index_has(index, doi)}
    pending = [doi for doi, _ in worklist if doi not in existing_dois]

    # ---- 下载（只传索引里没有的 DOI） ----
    download = {"called": False, "returncode": None, "attempted": 0,
                "reasons": {}, "output_tail": []}
    if pending and args.skip_download:
        warnings.append(f"--skip-download：{len(pending)} 个 DOI 未尝试下载")
    elif pending:
        if DOWNLOAD_SCRIPT.exists():
            download = call_download(pending, papers_dir, args.sleep, workspace)
            if download.get("returncode") == 1:
                warnings.append("download.py 退出码 1：部分 DOI 下载失败（属正常，"
                                "失败明细见 handoff_report.json / missing_pdf.csv）")
            elif download.get("returncode") not in (0, None):
                warnings.append(f"download.py 返回异常退出码 {download.get('returncode')}，"
                                "已继续处理其余文献")
            index = scan_existing_pdfs(papers_dir)
        else:
            warnings.append(f"未找到 {DOWNLOAD_SCRIPT}，跳过下载")

    # ---- 重命名（复用 rename.py；改名后 sidecar 仍在，重新扫描索引） ----
    rename = {"called": False, "returncode": None, "output_tail": []}
    if not args.skip_rename and index["pdf_count"] > 0:
        if RENAME_SCRIPT.exists():
            rename = call_rename(papers_dir)
            if rename.get("returncode") not in (0, None):
                warnings.append(f"rename.py 返回 {rename.get('returncode')}："
                                "部分文件未重命名，见 rename_log.json")
            index = scan_existing_pdfs(papers_dir)
        else:
            warnings.append(f"未找到 {RENAME_SCRIPT}，跳过重命名")

    # ---- 核验 + 缺失清单 ----
    entries, missing = _verify_worklist(worklist, index, existing_dois,
                                        download, args.skip_download, workspace)
    write_csv(workspace / EXPORT_MISSING_PDF, MISSING_COLUMNS, missing)

    verification, si, downloaded, failed, skipped_existing = _summarize(
        entries, args.skip_download)

    counts = dict(exports["counts"])
    counts["missing_pdf"] = len(missing)
    report = {
        "version": "V0.1",
        "workspace": str(workspace),
        "papers_dir": str(papers_dir),
        "database": str(db_file),
        "report_path": str(report_path),
        "db_stats": db_stats,
        "exports": counts,
        "processing": {
            "limit": args.limit,
            "only_dois": len(only_dois) if only_dois is not None else None,
            "worklist": len(worklist),
            "confirmed": len(exports["confirmed_rows"]),
            "confirmed_with_doi": len(worklist_all),
            "confirmed_no_doi": len(exports["confirmed_no_doi"]),
            "processed": len(worklist),
            "not_processed": len(worklist_all) - len(worklist),
        },
        "download": {
            "called": download["called"],
            "returncode": download["returncode"],
            "attempted": download["attempted"],
            "succeeded": downloaded,
            "failed": failed,
            "skipped_existing": skipped_existing,
            "failed_reasons": download.get("reasons") or {},
            "output_tail": download.get("output_tail") or [],
        },
        "rename": rename,
        "verification": verification,
        "si": {
            "mentioned": si["mentioned"],
            "not_mentioned": si["not_mentioned"],
            "unknown": si["unknown"],
            "downloaded": 0,
            "note": "V0.1 只记录 SI 是否被提及，不下载 SI",
        },
        "papers": entries,
        "papers_by_doi": {entry["doi"]: entry for entry in entries},
        "missing_pdf": missing,
        "warnings": warnings,
    }

    report_path.parent.mkdir(parents=True, exist_ok=True)
    with open(report_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
        f.write("\n")
    return report


def print_summary(report):
    processing = report["processing"]
    exports = report["exports"]
    download = report["download"]
    rename = report["rename"]
    verification = report["verification"]
    si = report["si"]

    print("\n=== LitScout V0.1 handoff ===")
    print(f"数据库: {report['database']}")
    print(f"CONFIRMED {processing['confirmed']} 篇"
          f"（有 DOI {processing['confirmed_with_doi']}，"
          f"无 DOI {processing['confirmed_no_doi']}）；"
          f"本次处理 {processing['processed']} 篇")
    print(f"导出: confirmed_dois.txt({exports['confirmed_dois']}) "
          f"confirmed_no_doi.csv({exports['confirmed_no_doi']}) "
          f"summary.csv({exports['summary']}) "
          f"deferred.csv({exports['deferred']}) "
          f"missing_pdf.csv({exports['missing_pdf']})")
    if download["called"]:
        print(f"下载: 尝试 {download['attempted']}，成功 {download['succeeded']}，"
              f"失败 {download['failed']}，已有跳过 {download['skipped_existing']}"
              f"（download.py rc={download['returncode']}）")
    else:
        print(f"下载: 未调用 download.py（已有跳过 {download['skipped_existing']}）")
    if rename["called"]:
        print(f"重命名: rename.py rc={rename['returncode']}")
    else:
        print("重命名: 未调用 rename.py")
    print(f"核验: 通过 {verification['verified']}，"
          f"不匹配 {verification['mismatch']}，"
          f"无法核验 {verification['unverified']}")
    print(f"SI: 提及 {si['mentioned']}，未提及 {si['not_mentioned']}，"
          f"未知 {si['unknown']}（V0.1 不下载 SI）")
    if report["warnings"]:
        print("警告:")
        for warning in report["warnings"]:
            print("  -", warning)
    print(f"报告: {report['report_path']}")


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def build_parser():
    parser = argparse.ArgumentParser(
        description="LitScout V0.1 · Phase 4 HANDOFF：把 SQLite 中 CONFIRMED 的文献"
                    "导出为清单，复用 download.py / rename.py 完成下载归档，"
                    "并做 PDF 身份核验与 SI 状态扫描（V0.1 不下载 SI）。",
        epilog="退出码：0=流程完成（单篇下载/核验失败见 handoff_report.json 与 "
               "missing_pdf.csv）；非 0=致命错误（如数据库不存在）。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--workspace", default=".",
                        help="workspace 目录，内含 lit_graph.sqlite（默认 .）")
    parser.add_argument("--papers-dir", default=None,
                        help="PDF 目录（默认 <workspace>/papers）")
    parser.add_argument("--skip-download", action="store_true",
                        help="跳过 download.py（只导出 + 核验已有 PDF）")
    parser.add_argument("--skip-rename", action="store_true",
                        help="跳过 rename.py")
    parser.add_argument("--sleep", type=float, default=1.5,
                        help="传给 download.py 的 DOI 间隔秒数（默认 1.5）")
    parser.add_argument("--limit", type=int, default=None,
                        help="只处理前 N 篇 CONFIRMED 文献（按 score 降序；"
                             "导出文件仍包含全部文献）")
    parser.add_argument("--only-dois", default=None,
                        help="只处理给定文件中的 DOI（每行一个，# 注释；"
                             "必须是 CONFIRMED 子集；导出文件仍包含全部文献）")
    parser.add_argument("--json-out", default=None,
                        help="报告输出路径（默认 <workspace>/handoff_report.json）")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    report = run_handoff(args)
    print_summary(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
