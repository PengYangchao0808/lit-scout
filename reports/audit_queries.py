#!/usr/bin/env python3
"""LitScout V0.1 数据审计 · 可复算脚本（只读，绝不修改 ../phobol/）。

四项审计（对应 reports/v01_audit.md 的 A1–A4）：
  A1  W0 初始 149 篇 CONFIRMED 的来源：首段（BLOCKED）与续跑段（screen_resume）拆分，
      llm_batch 的 keep/drop/unknown 聚合，149 而不是 150 的原因。
  A2  600 篇被 LLM 精判的论文中，未落入 CONFIRMED/REJECTED 的 12 篇：ID 列表与原因分类。
  A3  SYNERGY+ Filges_2018 未达 95% 召回的根因：labels.csv ∩ works_*.zip 重算，
      缺 work 元数据的 included 条数与 121/138 的来源。
  A4  引文边池内/池外比例：edges 的 src/dst 是否在 papers 表（总体 + 按 depth 分层）。

用法（在 lit-scout 仓库根目录执行）：
    python reports/audit_queries.py
    python reports/audit_queries.py --workspace ../phobol --out reports/audit_v01_result.json
    python reports/audit_queries.py --db ../_scratch/lit_graph.sqlite   # 跳过复制，直接用已有副本

只读保证：
  * 从不写入 --workspace（phobol/）；脚本只读取 run.json / events.jsonl / smoke_run.log /
    lit_graph.sqlite 与 ~/.synergy_dataset_source 缓存。
  * 连接 SQLite 之前先把 lit_graph.sqlite 复制到 ../_scratch/（默认），再连接副本；
    副本的 sha256 与源库一致性会被校验并写进结果 JSON。
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import re
import shutil
import sqlite3
import sys
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_WORKSPACE = REPO_ROOT.parent / "phobol"
DEFAULT_SCRATCH = REPO_ROOT.parent / "_scratch"
DEFAULT_SYNERGY_ROOT = Path.home() / ".synergy_dataset_source" / "synergy-dataset-plus"
FILGES_KEY = "Filges_2018"

LABEL_RE = re.compile(r"\s+")


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------
def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(chunk), b""):
            digest.update(block)
    return digest.hexdigest()


def read_text_any(path: Path) -> str:
    """Windows 上 smoke 日志常被 PowerShell Tee-Object 写成 UTF-16LE，逐个编码尝试。"""
    data = path.read_bytes()
    for encoding in ("utf-8-sig", "utf-16", "gbk"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def load_json(path: Path):
    return json.loads(read_text_any(path))


def load_events(path: Path):
    events = []
    with open(path, encoding="utf-8") as fh:
        for line_no, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError as exc:  # 数据损坏必须暴露，不能静默跳过
                raise SystemExit(f"events.jsonl 第 {line_no} 行不是合法 JSON: {exc}")
    return events


def normalize_text(value) -> str:
    if value is None:
        return ""
    return LABEL_RE.sub(" ", str(value)).strip()


def parse_label(value):
    """与 benchmarks/evaluate.py 的 parse_label 同构：1/0，无法识别返回 None。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return int(value) if int(value) == value and int(value) in (0, 1) else None
    text = str(value).strip().lower()
    if text in {"1", "true", "t", "yes", "y", "include", "included", "in"}:
        return 1
    if text in {"0", "false", "f", "no", "n", "exclude", "excluded", "out"}:
        return 0
    return None


def reconstruct_abstract(work) -> str:
    """OpenAlex inverted index -> 摘要文本（与 benchmarks/evaluate.py 同构）。"""
    for key in ("abstract_inverted_index_cleaned", "abstract_inverted_index"):
        index = work.get(key)
        if not index:
            continue
        positions = []
        for word, pos_list in index.items():
            for pos in pos_list or []:
                positions.append((pos, word))
        if not positions:
            continue
        positions.sort(key=lambda item: item[0])
        return normalize_text(" ".join(word for _, word in positions))
    return ""


def work_title(work) -> str:
    return normalize_text(work.get("display_name") or work.get("title"))


def short_id(openalex_id) -> str:
    match = re.search(r"(W\d+)$", str(openalex_id or "").strip(), re.I)
    return "W" + match.group(1)[1:] if match else str(openalex_id)


def aggregate_batches(batches):
    return {
        "n_batches": len(batches),
        "n_papers": sum(int(b.get("n_papers", 0)) for b in batches),
        "keep": sum(int(b.get("keep", 0)) for b in batches),
        "drop": sum(int(b.get("drop", 0)) for b in batches),
        "unknown": sum(int(b.get("unknown", 0)) for b in batches),
        "ids": [pid for b in batches for pid in b.get("ids", [])],
    }


# ---------------------------------------------------------------------------
# SQLite：先复制到 _scratch 再只读连接
# ---------------------------------------------------------------------------
def prepare_db(source: Path, scratch: Path) -> tuple[Path, dict]:
    if not source.exists():
        raise SystemExit(f"找不到 V0.1 数据库：{source}")
    scratch.mkdir(parents=True, exist_ok=True)
    copy = scratch / "lit_graph.sqlite"
    source_sha = sha256_file(source)
    if copy.exists() and sha256_file(copy) == source_sha:
        reused = True
    else:
        shutil.copy2(source, copy)
        reused = False
    copy_sha = sha256_file(copy)
    if copy_sha != source_sha:
        raise SystemExit("复制后的 SQLite sha256 与源库不一致，拒绝继续审计")
    return copy, {
        "source": str(source),
        "copy": str(copy),
        "sha256": source_sha,
        "reused_existing_copy": reused,
        "note": "源库只读；所有 SQL 都在 _scratch 副本上执行",
    }


def connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


# ---------------------------------------------------------------------------
# A1 · W0 初始 149 篇 CONFIRMED 的来源
# ---------------------------------------------------------------------------
def audit_w0_149(workspace: Path) -> dict:
    events = load_events(workspace / "events.jsonl")
    run = load_json(workspace / "run.json")

    stops = [e for e in events if e["type"] == "stop"]
    blocked = next((e for e in stops if e.get("status") == "BLOCKED"), None)
    waves = sorted((e for e in events if e["type"] == "wave"),
                   key=lambda e: e["ts"])
    batches = [e for e in events if e["type"] == "llm_batch"]
    resumes = [e for e in events if e["type"] == "screen_resume"]
    selects = [e for e in events if e["type"] == "screen_select"]
    if blocked is None or len(waves) < 1:
        raise SystemExit("events.jsonl 缺少 BLOCKED stop 或 wave 事件，无法拆分运行段")

    blocked_ts = blocked["ts"]
    wave0_ts = waves[0]["ts"]

    w0 = waves[0]
    wave0_counts = w0.get("counts", {})
    first = [b for b in batches if b["ts"] < blocked_ts]
    resume = [b for b in batches if blocked_ts <= b["ts"] <= wave0_ts]
    wave1 = [b for b in batches if wave0_ts < b["ts"] <= waves[1]["ts"]]
    wave2 = [b for b in batches if waves[1]["ts"] < b["ts"] <= waves[2]["ts"]]

    first_agg = aggregate_batches(first)
    resume_agg = aggregate_batches(resume)
    wave1_agg = aggregate_batches(wave1)
    wave2_agg = aggregate_batches(wave2)

    # smoke_run.log 记录的首段冻结快照（BLOCKED 时的 run 状态）
    smoke = {}
    smoke_path = workspace / "smoke_run.log"
    if smoke_path.exists():
        text = read_text_any(smoke_path)
        start = text.find("{")
        if start >= 0:
            try:
                smoke, _end = json.JSONDecoder().raw_decode(text[start:])
            except json.JSONDecodeError:
                smoke = {}
    smoke_papers = (smoke or {}).get("papers", {})
    smoke_llm = (smoke or {}).get("llm", {})

    # 149 的两条独立复算路径
    derived_from_wave0 = int(w0["total_confirmed"]) - int(w0["new_confirmed"])
    derived_from_first_batches = first_agg["keep"]
    select_w0 = selects[0] if selects else {}

    checks = {
        "A1-1 首段 llm_batch keep 之和 == 149": first_agg["keep"] == 149,
        "A1-2 首段 150 篇 = 149 keep + 1 drop + 0 unknown":
            (first_agg["n_papers"], first_agg["keep"], first_agg["drop"],
             first_agg["unknown"]) == (150, 149, 1, 0),
        "A1-3 续跑段 new_confirmed 49 == resume keep": resume_agg["keep"] == 49,
        "A1-4 wave0 total_confirmed 198 - new_confirmed 49 == 149":
            derived_from_wave0 == 149,
        "A1-5 wave0 CONFIRMED 198 == 首段 149 + 续跑 49":
            first_agg["keep"] + resume_agg["keep"] == int(wave0_counts.get("CONFIRMED", -1)),
        "A1-6 smoke_run.log 冻结快照 CONFIRMED == 149":
            int(smoke_papers.get("CONFIRMED", -1)) == 149,
        "A1-7 smoke_run.log 冻结快照 REJECTED == 1":
            int(smoke_papers.get("REJECTED", -1)) == 1,
        "A1-8 smoke_run.log 冻结快照 PENDING == 50":
            int(smoke_papers.get("PENDING", -1)) == 50,
        "A1-9 screen_select to_llm 200 - 已判 150 == 剩余 50":
            int(select_w0.get("to_llm", -1)) - first_agg["n_papers"] == 50,
    }
    return {
        "evidence_files": {
            "events": str(workspace / "events.jsonl"),
            "run": str(workspace / "run.json"),
            "smoke_log": str(workspace / "smoke_run.log"),
        },
        "blocked_stop": blocked,
        "screen_select_wave0": select_w0,
        "screen_resume_wave0": resumes[0] if resumes else None,
        "first_segment_before_blocked": first_agg,
        "resume_segment_after_blocked": resume_agg,
        "wave0_event": w0,
        "wave0_derivation": {
            "total_confirmed": int(w0["total_confirmed"]),
            "new_confirmed": int(w0["new_confirmed"]),
            "total_minus_new": derived_from_wave0,
            "first_segment_keep": derived_from_first_batches,
            "why_not_150": ("首段共判 150 篇（15 个 llm_batch × 10），其中 1 篇 keep=0 落 "
                            "REJECTED，故 CONFIRMED=149；其余 50 篇因 LLM 两次失败未判，"
                            "保持 PENDING 并写入 run.json: screening_queue"),
            "llm_calls_vs_batches": {
                "smoke_log_llm_calls": smoke_llm.get("calls"),
                "successful_batch_events": first_agg["n_batches"],
                "extra_calls": (smoke_llm.get("calls") or 0) - first_agg["n_batches"],
                "inference": ("19 - 15 = 4 次调用花在同一个 10 篇失败批次上；与 stop_reason "
                              "'failed twice on 10 papers' 一致（_judge_batch 一次调用+最多一次重试，"
                              "整批重试两次 = 2×2 次；events 只为成功批次记 llm_batch，失败批次无事件）"),
            },
        },
        "smoke_run_frozen_snapshot": {
            "status": (smoke or {}).get("status"),
            "stop_reason": (smoke or {}).get("stop_reason"),
            "papers": smoke_papers,
            "api": (smoke or {}).get("api"),
            "llm": smoke_llm,
        },
        "all_runs_llm_batches": {
            "wave1": wave1_agg,
            "wave2": wave2_agg,
            "total": aggregate_batches(batches),
        },
        "final_run_json_counts": run.get("counts"),
        "final_run_json_waves": run.get("waves"),
        "checks": checks,
        "all_checks_pass": all(checks.values()),
    }


# ---------------------------------------------------------------------------
# A2 · 600 篇 LLM 精判中未落入 CONFIRMED/REJECTED 的 12 篇
# ---------------------------------------------------------------------------
def audit_llm_600(conn: sqlite3.Connection, workspace: Path) -> dict:
    rows = [dict(r) for r in conn.execute(
        """SELECT id, doi, year, status, reason, is_review, depth, score, title
           FROM papers WHERE reason LIKE 'LLM%'
           ORDER BY CASE reason WHEN 'LLM' THEN 0 WHEN 'LLM_REVIEW_FLAG' THEN 1
                               WHEN 'LLM_UNKNOWN' THEN 2 ELSE 3 END, id""")]

    status_reason = {}
    for row in rows:
        key = f"{row['status']}/{row['reason']}"
        status_reason[key] = status_reason.get(key, 0) + 1

    # 事件侧：本批共判 600 篇、keep/drop/unknown 聚合
    events = load_events(workspace / "events.jsonl")
    batches = [e for e in events if e["type"] == "llm_batch"]
    batch_agg = aggregate_batches(batches)
    pid_to_batch = {}
    for index, batch in enumerate(batches):
        for pid in batch.get("ids", []):
            pid_to_batch[pid] = {"batch_index": index, "wave": batch.get("wave"),
                                 "ts": batch.get("ts")}

    def classify(row):
        """apply_judgements 的逆映射（scripts/search_loop.py:494-516）。"""
        reason, status = row["reason"], row["status"]
        if reason == "LLM" and status == "CONFIRMED":
            return "keep=1, review=0"
        if reason == "LLM_REVIEW_FLAG":
            return "keep=1, review=1"
        if reason == "LLM_UNKNOWN":
            return "keep=null (unknown)"
        if reason == "LLM_UNCERTAIN_REVIEW":
            return "keep=0, review=1"
        if reason == "LLM" and status == "REJECTED":
            return "keep=0, review=0"
        return "unmapped"

    twelve = [row for row in rows if row["status"] not in ("CONFIRMED", "REJECTED")]
    twelve_sorted = sorted(twelve, key=lambda r: (r["reason"], r["id"]))
    twelve_detail = []
    for row in twelve_sorted:
        item = dict(row)
        item["judgement"] = classify(row)
        item.update(pid_to_batch.get(row["id"], {}))
        twelve_detail.append(item)

    reason_counts = {}
    for row in twelve:
        reason_counts[row["reason"]] = reason_counts.get(row["reason"], 0) + 1

    checks = {
        "A2-1 事件 llm_batch 覆盖 600 篇且 600 个互不重复 id":
            (batch_agg["n_papers"], len(set(batch_agg["ids"]))) == (600, 600),
        "A2-2 DB 中 reason 以 LLM 开头的行数 == 600": len(rows) == 600,
        "A2-3 keep 总数 585 == CONFIRMED(576 LLM + 9 LLM_REVIEW_FLAG)": (
            status_reason.get("CONFIRMED/LLM", 0) +
            status_reason.get("CONFIRMED/LLM_REVIEW_FLAG", 0) == 585
            and batch_agg["keep"] == 585),
        "A2-4 drop 总数 4 == REJECTED(3) + DEFERRED/LLM_UNCERTAIN_REVIEW(1)":
            (status_reason.get("REJECTED/LLM", 0) +
             status_reason.get("DEFERRED/LLM_UNCERTAIN_REVIEW", 0) == 4
             and batch_agg["drop"] == 4),
        "A2-5 unknown 总数 11 == DEFERRED/LLM_UNKNOWN(11)":
            status_reason.get("DEFERRED/LLM_UNKNOWN", 0) == 11
            and batch_agg["unknown"] == 11,
        "A2-6 12 篇 == 11 LLM_UNKNOWN + 1 LLM_UNCERTAIN_REVIEW":
            len(twelve) == 12 and reason_counts == {"LLM_UNKNOWN": 11,
                                                    "LLM_UNCERTAIN_REVIEW": 1},
        "A2-7 600 = 585 + 3 + 12":
            status_reason.get("CONFIRMED/LLM", 0) +
            status_reason.get("CONFIRMED/LLM_REVIEW_FLAG", 0) +
            status_reason.get("REJECTED/LLM", 0) + len(twelve) == 600,
        "A2-8 12 篇 id 均出现在 events llm_batch 的 ids 中":
            all(pid in pid_to_batch for pid in (r["id"] for r in twelve)),
    }
    return {
        "status_reason_table": status_reason,
        "event_batch_totals": {
            "n_batches": batch_agg["n_batches"],
            "n_papers": batch_agg["n_papers"],
            "unique_ids": len(set(batch_agg["ids"])),
            "keep": batch_agg["keep"],
            "drop": batch_agg["drop"],
            "unknown": batch_agg["unknown"],
        },
        "judgement_mapping_evidence": {
            "source": "scripts/search_loop.py:apply_judgements (行 494-516)",
            "rules": [
                "keep is None -> DEFERRED / LLM_UNKNOWN",
                "keep=1 and review=1 -> CONFIRMED / LLM_REVIEW_FLAG",
                "keep=1 -> CONFIRMED / LLM",
                "keep=0 and review=1 -> DEFERRED / LLM_UNCERTAIN_REVIEW",
                "keep=0 -> REJECTED / LLM",
            ],
        },
        "not_confirmed_nor_rejected": {
            "count": len(twelve),
            "reason_breakdown": reason_counts,
            "papers": twelve_detail,
        },
        "checks": checks,
        "all_checks_pass": all(checks.values()),
    }


# ---------------------------------------------------------------------------
# A3 · Filges_2018 未达 95% 召回
# ---------------------------------------------------------------------------
def read_labels_csv(path: Path) -> dict:
    labels = {}
    with open(path, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        if not reader.fieldnames or "openalex_id" not in reader.fieldnames:
            raise SystemExit(f"{path}: 缺少 openalex_id 列")
        has_label = "label_included" in reader.fieldnames
        for row in reader:
            rid = (row.get("openalex_id") or "").strip().lower()
            if not rid:
                continue
            label = parse_label(row.get("label_included")) if has_label else None
            if label is None:
                continue
            labels[rid] = {
                "label": label,
                "doi": (row.get("doi") or "").strip(),
                "pmid": (row.get("pmid") or "").strip(),
            }
    return labels


def read_works_zipfiles(dirpath: Path) -> tuple[dict, int]:
    works, chunks = {}, 0
    for zpath in sorted(dirpath.glob("works_*.zip")):
        chunks += 1
        with zipfile.ZipFile(zpath) as archive:
            for name in archive.namelist():
                if name.endswith("/"):
                    continue
                for work in json.loads(archive.read(name)):
                    wid = (work.get("id") or "").strip().lower()
                    if wid:
                        works[wid] = work
    return works, chunks


def audit_filges(synergy_root: Path, synergy_json_path: Path) -> dict:
    review_dir = synergy_root / FILGES_KEY
    if not review_dir.exists():
        raise SystemExit(f"找不到 Filges_2018 缓存目录：{review_dir}")

    labels = read_labels_csv(review_dir / "labels.csv")
    works, chunks = read_works_zipfiles(review_dir)

    labeled_records = len(labels)
    labeled_included = sum(1 for meta in labels.values() if meta["label"] == 1)
    labeled_excluded = labeled_records - labeled_included
    works_in_files = len(works)
    works_unlabeled_excluded = len(set(works) - set(labels))
    labeled_without_workfile = len(set(labels) - set(works))

    docs, with_abstract, unrankable_no_text = [], 0, 0
    for wid, meta in labels.items():
        work = works.get(wid)
        if work is None:
            continue
        title = work_title(work)
        abstract = reconstruct_abstract(work)
        if abstract:
            with_abstract += 1
            text = normalize_text(f"{title}. {abstract}")
        else:
            text = title
        if not text:
            unrankable_no_text += 1
            continue
        docs.append({"id": wid, "label": meta["label"], "chars": len(text)})

    rankable_included = sum(1 for doc in docs if doc["label"] == 1)
    rankable_excluded = sum(1 for doc in docs if doc["label"] == 0)
    included_missing = [wid for wid, meta in labels.items()
                        if meta["label"] == 1 and wid not in works]
    target_hits_for_95 = math.ceil(0.95 * labeled_included)
    positive_coverage = rankable_included / labeled_included if labeled_included else None
    status = "reached" if rankable_included >= target_hits_for_95 else "not_reached"

    missing_detail = sorted(
        ({"openalex_id": short_id(wid), "doi": labels[wid]["doi"],
          "pmid": labels[wid]["pmid"]} for wid in included_missing),
        key=lambda item: item["openalex_id"])

    # 与已发布 benchmark 结果对照
    published = {}
    if synergy_json_path.exists():
        payload = load_json(synergy_json_path)
        for review in payload.get("reviews", []):
            if review.get("review_key") == FILGES_KEY:
                published = {
                    "pool": review.get("pool"),
                    "metrics": review.get("metrics"),
                    "status_from_json": review.get("metrics", {}).get("status"),
                    "not_reached_reason": review.get("metrics", {}).get(
                        "not_reached_reason"),
                }
                break
    pub_pool = published.get("pool", {})
    pub_metrics = published.get("metrics", {})

    checks = {
        "A3-1 labeled_records 6047": labeled_records == 6047,
        "A3-2 labeled_included 138": labeled_included == 138,
        "A3-3 labeled_excluded 5909": labeled_excluded == 5909,
        "A3-4 works_in_files 6030": works_in_files == 6030,
        "A3-5 works_unlabeled_excluded 0": works_unlabeled_excluded == 0,
        "A3-6 labeled_without_workfile 17": labeled_without_workfile == 17,
        "A3-7 缺 work 元数据的 included == 17（全部 missing 都是 included）":
            len(included_missing) == 17 and rankable_excluded == labeled_excluded,
        "A3-8 rankable_included 121 / positive_coverage 121/138":
            rankable_included == 121
            and abs((positive_coverage or 0) - 121 / 138) < 1e-12,
        "A3-9 unrankable_no_text 0": unrankable_no_text == 0,
        "A3-10 target_hits_for_95 == ceil(0.95*138) == 132": target_hits_for_95 == 132,
        "A3-11 池内上限 121 < 132 => not_reached": status == "not_reached",
        "A3-12 与 synergy.json pool/status 一致": (
            (not published)
            or (pub_pool.get("labeled_records") == labeled_records
                and pub_pool.get("labeled_included") == labeled_included
                and pub_pool.get("works_in_files") == works_in_files
                and pub_pool.get("labeled_without_workfile") == labeled_without_workfile
                and pub_metrics.get("rankable_included") == rankable_included
                and pub_metrics.get("status") == status)),
        "A3-13 with_abstract 与 synergy.json 相同": (
            (not published) or pub_pool.get("with_abstract") == with_abstract),
    }
    return {
        "review_dir": str(review_dir),
        "source_files": {
            "labels_csv": str(review_dir / "labels.csv"),
            "works_zips": [str(p) for p in sorted(review_dir.glob("works_*.zip"))],
            "works_chunks": chunks,
        },
        "pool": {
            "labeled_records": labeled_records,
            "labeled_included": labeled_included,
            "labeled_excluded": labeled_excluded,
            "works_in_files": works_in_files,
            "works_unlabeled_excluded": works_unlabeled_excluded,
            "labeled_without_workfile": labeled_without_workfile,
            "unrankable_no_text": unrankable_no_text,
            "with_abstract": with_abstract,
            "abstract_coverage": (with_abstract / labeled_records
                                  if labeled_records else None),
        },
        "metrics": {
            "rankable_records": len(docs),
            "rankable_included": rankable_included,
            "rankable_excluded": rankable_excluded,
            "positive_coverage": positive_coverage,
            "target_hits_for_95": target_hits_for_95,
            "max_possible_hits_in_pool": rankable_included,
            "status": status,
            "shortfall_hits": target_hits_for_95 - rankable_included,
            "arithmetic": (f"ceil(0.95 x {labeled_included}) = {target_hits_for_95} 条命中才达 95%，"
                           f"而可比对池只有 {rankable_included} 条 included（上限 "
                           f"{rankable_included}/{labeled_included} = {positive_coverage:.4f}）"),
        },
        "included_without_work_metadata": {
            "count": len(included_missing),
            "openalex_ids": [short_id(wid) for wid in included_missing],
            "detail": missing_detail,
        },
        "published_benchmark": published,
        "checks": checks,
        "all_checks_pass": all(checks.values()),
    }


# ---------------------------------------------------------------------------
# A4 · 引文边池内/池外比例
# ---------------------------------------------------------------------------
def audit_edges(conn: sqlite3.Connection) -> dict:
    total = conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
    src_in = conn.execute(
        "SELECT COUNT(*) FROM edges e JOIN papers p ON p.id = e.src").fetchone()[0]
    dst_in = conn.execute(
        "SELECT COUNT(*) FROM edges e JOIN papers p ON p.id = e.dst").fetchone()[0]
    both_in = conn.execute(
        "SELECT COUNT(*) FROM edges e JOIN papers p ON p.id = e.src "
        "JOIN papers q ON q.id = e.dst").fetchone()[0]
    distinct_src = conn.execute("SELECT COUNT(DISTINCT src) FROM edges").fetchone()[0]
    distinct_dst = conn.execute("SELECT COUNT(DISTINCT dst) FROM edges").fetchone()[0]
    distinct_dst_missing = conn.execute(
        "SELECT COUNT(DISTINCT e.dst) FROM edges e "
        "LEFT JOIN papers p ON p.id = e.dst WHERE p.id IS NULL").fetchone()[0]
    papers_total = conn.execute("SELECT COUNT(*) FROM papers").fetchone()[0]

    by_src_depth = []
    for row in conn.execute(
            """SELECT p.depth AS depth,
                      COUNT(*) AS edges,
                      SUM(CASE WHEN d.id IS NOT NULL THEN 1 ELSE 0 END) AS dst_in_papers,
                      COUNT(DISTINCT e.src) AS distinct_srcs,
                      SUM(CASE WHEN d.id IS NULL THEN 1 ELSE 0 END) AS dst_out_of_papers
               FROM edges e
               JOIN papers p ON p.id = e.src
               LEFT JOIN papers d ON d.id = e.dst
               GROUP BY p.depth ORDER BY p.depth"""):
        item = dict(row)
        item["dst_in_ratio"] = item["dst_in_papers"] / item["edges"]
        item["dst_out_ratio"] = item["dst_out_of_papers"] / item["edges"]
        by_src_depth.append(item)

    by_dst_depth = [dict(r) for r in conn.execute(
        """SELECT d.depth AS depth, COUNT(*) AS edges
           FROM edges e JOIN papers d ON d.id = e.dst
           GROUP BY d.depth ORDER BY d.depth""")]

    checks = {
        "A4-1 edges 总数 506689": total == 506689,
        "A4-2 src 全部命中 papers（池内比例 1.0）": src_in == total,
        "A4-3 dst 只有 106041 命中 papers（20.93%）": dst_in == 106041,
        "A4-4 dst 池外 400648（79.07%）": total - dst_in == 400648,
        "A4-5 both-in == dst-in（src 全在池内）": both_in == dst_in,
        "A4-6 按 src depth 的分层边数合计 == 总数":
            sum(row["edges"] for row in by_src_depth) == total,
    }
    return {
        "papers_total": papers_total,
        "edges_total": total,
        "src_in_papers": {"count": src_in, "ratio": src_in / total},
        "dst_in_papers": {"count": dst_in, "ratio": dst_in / total},
        "dst_out_of_papers": {"count": total - dst_in, "ratio": (total - dst_in) / total},
        "both_in_papers": {"count": both_in, "ratio": both_in / total},
        "distinct_src": distinct_src,
        "distinct_dst": distinct_dst,
        "distinct_dst_out_of_papers": distinct_dst_missing,
        "by_src_depth": by_src_depth,
        "by_dst_depth": by_dst_depth,
        "code_explanation": [
            "edges 在每次插入论文时一次性写入该论文的 OpenAlex referenced_works 全表"
            "（search_loop.py: retrieve_queries/_add_works_by_id/load_seed_dois/expand_citations "
            "里的 db.add_edges(... referenced_works ...)），但只为部分引用建 papers 节点。",
            "建节点的入口只有：wave0 的 8 条检索（每 query 1 页 100 篇）、展开 CONFIRMED 论文时"
            "按 refs_per_paper/refs_review 上限批量 fetch 的参考文献、以及向前引文（被引）结果。",
            "因此『引用的引用』与向前引文的参考文献只留下 edges 而不建节点 => dst 池外比例高；"
            "src 一定是被插入过的论文，所以 src 池内比例恒为 1.0。",
        ],
        "checks": checks,
        "all_checks_pass": all(checks.values()),
    }


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="LitScout V0.1 数据审计（只读可复算）")
    parser.add_argument("--workspace", default=str(DEFAULT_WORKSPACE),
                        help="V0.1 运行工作区（含 run.json/events.jsonl/lit_graph.sqlite）")
    parser.add_argument("--scratch", default=str(DEFAULT_SCRATCH),
                        help="SQLite 副本目录（默认 ../_scratch）")
    parser.add_argument("--db", default=None,
                        help="直接使用已有 SQLite 副本（默认从源库复制到 scratch 再连接）")
    parser.add_argument("--synergy-root", default=str(DEFAULT_SYNERGY_ROOT),
                        help="SYNERGY+ 缓存根目录（~/.synergy_dataset_source/synergy-dataset-plus）")
    parser.add_argument("--synergy-json", default=str(
        REPO_ROOT / "benchmarks" / "results" / "synergy.json"),
        help="已发布的 benchmark 结果（用于交叉核对）")
    parser.add_argument("--out", default=str(REPO_ROOT / "reports" / "audit_v01_result.json"),
                        help="结果 JSON 输出路径")
    args = parser.parse_args(argv)

    workspace = Path(args.workspace).resolve()
    if not workspace.exists():
        raise SystemExit(f"找不到工作区：{workspace}")

    if args.db:
        db_path = Path(args.db).resolve()
        db_meta = {"source": args.db, "copy": str(db_path), "sha256": sha256_file(db_path),
                   "reused_existing_copy": True,
                   "note": "--db 指定的副本，未从源库重新复制"}
    else:
        db_path, db_meta = prepare_db(workspace / "lit_graph.sqlite",
                                      Path(args.scratch).resolve())
    conn = connect(db_path)
    try:
        a1 = audit_w0_149(workspace)
        a2 = audit_llm_600(conn, workspace)
        a3 = audit_filges(Path(args.synergy_root).resolve(),
                          Path(args.synergy_json).resolve())
        a4 = audit_edges(conn)
        db_state = {
            "papers": conn.execute("SELECT COUNT(*) FROM papers").fetchone()[0],
            "edges": conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0],
            "status_counts": dict(conn.execute(
                "SELECT status, COUNT(*) FROM papers GROUP BY status")),
            "depth_counts": dict(conn.execute(
                "SELECT depth, COUNT(*) FROM papers GROUP BY depth")),
            "reason_counts": dict(conn.execute(
                "SELECT COALESCE(reason, '<NULL>'), COUNT(*) FROM papers GROUP BY reason")),
            "confirmed_by_depth": dict(conn.execute(
                "SELECT depth, COUNT(*) FROM papers WHERE status='CONFIRMED' GROUP BY depth")),
        }
    finally:
        conn.close()

    result = {
        "schema": "litscout-v01-audit/1",
        "generated_by": "reports/audit_queries.py",
        "workspace": str(workspace),
        "database_copy": db_meta,
        "db_state": db_state,
        "A1_w0_149_confirmed": a1,
        "A2_llm_judged_600": a2,
        "A3_filges_2018_recall": a3,
        "A4_citation_edges_pool_ratio": a4,
        "all_checks_pass": (a1["all_checks_pass"] and a2["all_checks_pass"]
                            and a3["all_checks_pass"] and a4["all_checks_pass"]),
    }
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")

    # ---- 终端摘要（中文，便于人工核对） ----
    print("=" * 78)
    print("LitScout V0.1 数据审计（只读）")
    print("=" * 78)
    print(f"workspace      : {workspace}")
    print(f"DB copy sha256 : {db_meta['sha256']}")
    print(f"DB state       : {db_state['papers']} papers / {db_state['edges']} edges, "
          f"status={db_state['status_counts']}, depth={db_state['depth_counts']}")
    print(f"result json    : {out_path}")

    print("\n[A1] W0 149 篇 CONFIRMED 的来源")
    print(f"  BLOCKED stop   : {a1['blocked_stop'].get('ts')} · "
          f"{a1['blocked_stop'].get('reason')}")
    print(f"  首段 llm_batch : {a1['first_segment_before_blocked']['n_batches']} 批 / "
          f"{a1['first_segment_before_blocked']['n_papers']} 篇 / "
          f"keep={a1['first_segment_before_blocked']['keep']} "
          f"drop={a1['first_segment_before_blocked']['drop']} "
          f"unknown={a1['first_segment_before_blocked']['unknown']}")
    print(f"  续跑 llm_batch : {a1['resume_segment_after_blocked']['n_batches']} 批 / "
          f"{a1['resume_segment_after_blocked']['n_papers']} 篇 / "
          f"keep={a1['resume_segment_after_blocked']['keep']} "
          f"drop={a1['resume_segment_after_blocked']['drop']}")
    print(f"  screen_resume  : queued={a1['screen_resume_wave0'].get('queued') if a1['screen_resume_wave0'] else None}")
    print(f"  wave0 事件     : new_confirmed={a1['wave0_event']['new_confirmed']} "
          f"total_confirmed={a1['wave0_event']['total_confirmed']} "
          f"counts={a1['wave0_event']['counts']}")
    print(f"  >>> 149 = 首段 keep = 150 判 - 1 drop；也 = 198 - 49（两条独立复算一致）")
    print(f"  smoke_run.log  : CONFIRMED={a1['smoke_run_frozen_snapshot']['papers'].get('CONFIRMED')} "
          f"REJECTED={a1['smoke_run_frozen_snapshot']['papers'].get('REJECTED')} "
          f"PENDING={a1['smoke_run_frozen_snapshot']['papers'].get('PENDING')} "
          f"llm.calls={a1['smoke_run_frozen_snapshot']['llm'].get('calls')}")
    print(f"  checks pass    : {a1['all_checks_pass']}")

    print("\n[A2] 600 篇 LLM 精判中未落入 CONFIRMED/REJECTED 的 12 篇")
    print(f"  status/reason  : {a2['status_reason_table']}")
    print(f"  event totals   : {a2['event_batch_totals']}")
    for item in a2["not_confirmed_nor_rejected"]["papers"]:
        print(f"    {item['id']:<14} {item['status']:<9} {item['reason']:<22} "
              f"depth={item['depth']} is_review={item['is_review']} "
              f"wave={item.get('wave')} batch={item.get('batch_index')} | "
              f"{(item.get('title') or '')[:60]}")
    print(f"  checks pass    : {a2['all_checks_pass']}")

    print("\n[A3] Filges_2018 未达 95% 召回")
    print(f"  pool           : {a3['pool']}")
    print(f"  metrics        : {a3['metrics']}")
    print(f"  缺 work 元数据 : {a3['included_without_work_metadata']['count']} 条 included "
          f"{a3['included_without_work_metadata']['openalex_ids']}")
    print(f"  checks pass    : {a3['all_checks_pass']}")

    print("\n[A4] 引文边池内/池外比例")
    print(f"  total edges    : {a4['edges_total']}")
    print(f"  src in papers  : {a4['src_in_papers']}")
    print(f"  dst in papers  : {a4['dst_in_papers']}")
    print(f"  dst out        : {a4['dst_out_of_papers']}")
    print(f"  distinct dst   : {a4['distinct_dst']} (in papers "
          f"{a4['distinct_dst'] - a4['distinct_dst_out_of_papers']}, out "
          f"{a4['distinct_dst_out_of_papers']})")
    print("  by src depth   :")
    for row in a4["by_src_depth"]:
        print(f"    depth={row['depth']}: edges={row['edges']} "
              f"dst_in={row['dst_in_papers']} ({row['dst_in_ratio']:.2%}) "
              f"dst_out={row['dst_out_of_papers']} ({row['dst_out_ratio']:.2%}) "
              f"distinct_src={row['distinct_srcs']}")
    print(f"  checks pass    : {a4['all_checks_pass']}")

    print(f"\nALL CHECKS PASS: {result['all_checks_pass']}")
    return 0 if result["all_checks_pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
