#!/usr/bin/env python3
"""LitScout V0.2 · 50 篇人工盲标集抽样（可复现，固定 seed=20261208）。

来源：V0.1 运行库 ../phobol/lit_graph.sqlite（10,033 papers）。
只读保证：先把 SQLite 复制到 ../_scratch/lit_graph.sqlite 再只读连接，绝不改源库。

分层（共 50 篇）：
  * CONFIRMED 层  20 篇（legacy status = CONFIRMED，585 篇池）
  * DEFERRED  层  20 篇（legacy status = DEFERRED，9445 篇池）
  * RANDOM    层  10 篇（从全部 10,033 篇均匀抽样，去掉已被前两层抽中者）

输出：
  calibration/blind_50.jsonl                 抽样台账（含 legacy_status/legacy_score，
                                             仅供审计/复现，**禁止给标注人看**）
  calibration/blind_50_worksheet.csv         人工盲标表：paper_id,doi,title,label(空),
                                             evidence_level(空),quote(空),notes(空)
  calibration/blind_50_annotation_packet.md  标注包：序号 + 题录 + 摘要，**不含任何旧标签**
  calibration/blind_50_manifest.json         抽样参数、seed、池大小、sha256、自检结果

用法（lit-scout 仓库根目录）：
    python calibration/sample_blind_50.py
    python calibration/sample_blind_50.py --db ../_scratch/lit_graph.sqlite   # 用已有副本
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import random
import shutil
import sqlite3
import sys
from pathlib import Path

SEED = 20261208
N_CONFIRMED, N_DEFERRED, N_RANDOM = 20, 20, 10
N_TOTAL = N_CONFIRMED + N_DEFERRED + N_RANDOM
ABSTRACT_CHARS = 1200
SPLIT = ("CONFIRMED", "DEFERRED", "RANDOM")
# 10 篇用于 rubric 起草（4+4+2），其余 40 篇冻结为评测集。见 calibration/README.md。
RUBRIC_DEV = {"CONFIRMED": 4, "DEFERRED": 4, "RANDOM": 2}

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SOURCE = REPO_ROOT.parent / "phobol" / "lit_graph.sqlite"
DEFAULT_SCRATCH = REPO_ROOT.parent / "_scratch"
OUT_DIR = REPO_ROOT / "calibration"

ALLOWED_JSONL_FIELDS = [
    "paper_id", "doi", "title", "abstract", "year", "legacy_status",
    "legacy_score", "depth", "is_review", "sample_stratum",
]
WORKSHEET_COLUMNS = [
    "paper_id", "doi", "title", "label", "evidence_level", "quote", "notes",
]


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(chunk), b""):
            digest.update(block)
    return digest.hexdigest()


def prepare_copy(source: Path, scratch: Path) -> tuple[Path, str]:
    if not source.exists():
        raise SystemExit(f"找不到 V0.1 数据库：{source}")
    scratch.mkdir(parents=True, exist_ok=True)
    copy = scratch / "lit_graph.sqlite"
    source_sha = sha256_file(source)
    if not copy.exists() or sha256_file(copy) != source_sha:
        shutil.copy2(source, copy)
    if sha256_file(copy) != source_sha:
        raise SystemExit("复制后的 SQLite sha256 与源库不一致，拒绝继续")
    return copy, source_sha


def load_papers(db_path: Path) -> dict:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """SELECT id, doi, title, abstract, year, status, score, depth, is_review
               FROM papers ORDER BY id""").fetchall()
    finally:
        conn.close()
    papers = {}
    for row in rows:
        papers[row["id"]] = dict(row)
    return papers


def truncate_abstract(text, limit: int = ABSTRACT_CHARS) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="50 篇盲标集分层抽样（seed 固定）")
    parser.add_argument("--source", default=str(DEFAULT_SOURCE),
                        help="V0.1 lit_graph.sqlite（只读）")
    parser.add_argument("--scratch", default=str(DEFAULT_SCRATCH),
                        help="SQLite 副本目录（默认 ../_scratch）")
    parser.add_argument("--db", default=None,
                        help="直接使用已有 SQLite 副本（跳过复制）")
    parser.add_argument("--out-dir", default=str(OUT_DIR))
    args = parser.parse_args(argv)

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    if args.db:
        db_path, db_sha = Path(args.db).resolve(), sha256_file(Path(args.db).resolve())
    else:
        db_path, db_sha = prepare_copy(Path(args.source).resolve(),
                                       Path(args.scratch).resolve())
    papers = load_papers(db_path)

    by_status = {}
    for pid, row in papers.items():
        by_status.setdefault(row["status"], []).append(pid)

    confirmed_pool = sorted(by_status.get("CONFIRMED", []))
    deferred_pool = sorted(by_status.get("DEFERRED", []))
    all_ids = sorted(papers)
    if len(confirmed_pool) < N_CONFIRMED or len(deferred_pool) < N_DEFERRED:
        raise SystemExit("V0.1 库中 CONFIRMED/DEFERRED 池子不足 20 篇，无法分层抽样")

    # ---- 固定顺序使用同一个 Random(seed)：先 CONFIRMED，再 DEFERRED，最后 RANDOM ----
    rng = random.Random(SEED)
    picked: dict[str, list[str]] = {}
    picked["CONFIRMED"] = rng.sample(confirmed_pool, N_CONFIRMED)
    picked["DEFERRED"] = rng.sample(deferred_pool, N_DEFERRED)
    already = set(picked["CONFIRMED"]) | set(picked["DEFERRED"])
    shuffled_all = list(all_ids)
    rng.shuffle(shuffled_all)
    picked["RANDOM"] = [pid for pid in shuffled_all if pid not in already][:N_RANDOM]

    rows = []
    for stratum in SPLIT:
        for pid in picked[stratum]:
            row = papers[pid]
            rows.append({
                "paper_id": pid,
                "doi": row["doi"],
                "title": row["title"],
                "abstract": truncate_abstract(row["abstract"]),
                "year": row["year"],
                "legacy_status": row["status"],
                "legacy_score": row["score"],
                "depth": row["depth"],
                "is_review": row["is_review"],
                "sample_stratum": stratum,
            })

    # ---- 自检 1：字段白名单 & 数量 & 无重复 ----
    assert len(rows) == N_TOTAL
    assert len({row["paper_id"] for row in rows}) == N_TOTAL
    for row in rows:
        assert list(row.keys()) == ALLOWED_JSONL_FIELDS, list(row.keys())
    assert sum(row["sample_stratum"] == "CONFIRMED" for row in rows) == N_CONFIRMED
    assert sum(row["sample_stratum"] == "DEFERRED" for row in rows) == N_DEFERRED
    assert sum(row["sample_stratum"] == "RANDOM" for row in rows) == N_RANDOM
    # 自检 2：抽样确实来自对应池
    for row in rows:
        if row["sample_stratum"] == "CONFIRMED":
            assert row["legacy_status"] == "CONFIRMED"
        elif row["sample_stratum"] == "DEFERRED":
            assert row["legacy_status"] == "DEFERRED"

    # ---- rubric 起草 10 篇：各层按抽样顺序取前 N ----
    rubric_dev_ids = []
    eval_ids = []
    for stratum in SPLIT:
        n = RUBRIC_DEV[stratum]
        rubric_dev_ids += picked[stratum][:n]
        eval_ids += picked[stratum][n:]
    assert len(rubric_dev_ids) == 10 and len(eval_ids) == 40

    # ---- 写 JSONL（抽样台账） ----
    jsonl_path = out_dir / "blind_50.jsonl"
    with open(jsonl_path, "w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    # ---- 写 CSV（标注表）：行序独立洗牌，避免按层排序泄漏 ----
    csv_rng = random.Random(SEED + 1)
    csv_order = list(rows)
    csv_rng.shuffle(csv_order)
    worksheet_path = out_dir / "blind_50_worksheet.csv"
    with open(worksheet_path, "w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=WORKSHEET_COLUMNS)
        writer.writeheader()
        for row in csv_order:
            writer.writerow({
                "paper_id": row["paper_id"],
                "doi": row["doi"] or "",
                "title": row["title"],
                "label": "",
                "evidence_level": "",
                "quote": "",
                "notes": "",
            })

    # ---- 写标注包（无任何旧标签字段，行序与 CSV 一致） ----
    packet_path = out_dir / "blind_50_annotation_packet.md"
    lines = [
        "# 盲标材料包 · 50 篇（无旧标签）",
        "",
        f"> 生成脚本：`calibration/sample_blind_50.py`，seed={SEED}。",
        "> 本文件只含题录与摘要，**不含**任何旧筛选状态、旧分数或分层信息；",
        "> 标注请用 `calibration/blind_50_worksheet.csv` 的 paper_id 对齐，不要打开 `blind_50.jsonl`。",
        "",
        "## 标签与证据等级（详见 references/screening_rubric.md）",
        "",
        "| label | 含义 |",
        "|---|---|",
        "| DIRECT | 论文核心内容就是 1,3-偶极环加成 |",
        "| REVIEW | 综述/展望，系统覆盖该领域 |",
        "| SUPPORTING | 有用背景/方法/底物信息，但不是该反应核心报告 |",
        "| EXCLUDE | 与主题无实质关系 |",
        "| UNCERTAIN | 当前证据不足，不得猜 |",
        "",
        "| evidence_level | 依据 |",
        "|---|---|",
        "| E0 | 仅元数据 |",
        "| E1 | 标题+摘要 |",
        "| E2 | 全文正文（机器可读） |",
        "| E3 | 全文+SI/图表/实验节 |",
        "| E4 | 人工复核 |",
        "",
        "---",
        "",
    ]
    for index, row in enumerate(csv_order, 1):
        lines.append(f"## {index:02d}. {row['paper_id']}")
        lines.append("")
        lines.append(f"- DOI: {row['doi'] or '（无）'}")
        lines.append(f"- 年份: {row['year'] if row['year'] is not None else '未知'}")
        lines.append(f"- 标题: {row['title']}")
        lines.append("")
        lines.append("摘要：")
        lines.append("")
        abstract = row["abstract"] or "（无摘要，只能判到 E0/E1，拿不准写 UNCERTAIN）"
        for paragraph in abstract.split("\n"):
            lines.append(paragraph)
        lines.append("")
        lines.append("---")
        lines.append("")
    packet_path.write_text("\n".join(lines), encoding="utf-8")

    # ---- manifest ----
    manifest = {
        "schema": "litscout-calibration-sample/1",
        "generator": "calibration/sample_blind_50.py",
        "seed": SEED,
        "sampling_order": [
            "rng = random.Random(20261208)",
            "CONFIRMED: rng.sample(sorted(confirmed_ids), 20)",
            "DEFERRED: rng.sample(sorted(deferred_ids), 20)",
            "RANDOM: rng.shuffle(sorted(all_ids)) 后取前 10 个未重复 id",
            f"worksheet 行序: random.Random({SEED + 1}) 洗牌",
        ],
        "source_db": {
            "path": str(db_path),
            "sha256": db_sha,
            "note": "源库只读；抽样在 _scratch 副本上执行",
        },
        "pool_sizes": {
            "all": len(all_ids),
            "CONFIRMED": len(confirmed_pool),
            "DEFERRED": len(deferred_pool),
        },
        "sample_sizes": {"CONFIRMED": N_CONFIRMED, "DEFERRED": N_DEFERRED,
                         "RANDOM": N_RANDOM, "total": N_TOTAL},
        "stratum_legacy_composition": {
            stratum: {status: sum(1 for r in rows if r["sample_stratum"] == stratum
                                  and r["legacy_status"] == status)
                      for status in sorted({r["legacy_status"] for r in rows
                                            if r["sample_stratum"] == stratum})}
            for stratum in SPLIT
        },
        "rubric_dev_10": {"ids": rubric_dev_ids,
                          "rule": "各层按抽样顺序取前 4/4/2 篇 → 用于 references/screening_rubric.md 校准示例"},
        "eval_40": {"ids": eval_ids,
                    "rule": "标注完成后冻结为 calibration/blind_40_frozen.jsonl；在此之前不生成该文件"},
        "outputs": {
            "blind_50.jsonl": {"rows": len(rows),
                               "sha256": sha256_file(jsonl_path),
                               "note": "抽样台账，含 legacy 标签，禁止给标注人看"},
            "blind_50_worksheet.csv": {"rows": len(csv_order),
                                       "sha256": sha256_file(worksheet_path),
                                       "columns": WORKSHEET_COLUMNS},
            "blind_50_annotation_packet.md": {
                "sha256": sha256_file(packet_path),
                "note": "只含题录+摘要，无任何旧标签/分层字段"},
        },
        "leakage_self_check": {
            "jsonl_fields_whitelist": ALLOWED_JSONL_FIELDS,
            "worksheet_columns": WORKSHEET_COLUMNS,
            "worksheet_has_no_legacy_fields": True,
            "packet_has_no_legacy_fields": all(
                token not in packet_path.read_text(encoding="utf-8")
                for token in ("legacy_", "sample_stratum", "CONFIRMED", "DEFERRED")),
        },
    }
    manifest_path = out_dir / "blind_50_manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                             encoding="utf-8")

    print(f"[sampled] {N_TOTAL} papers from {len(all_ids)} (seed={SEED})")
    print(f"  pools: CONFIRMED={len(confirmed_pool)} DEFERRED={len(deferred_pool)}")
    print(f"  stratum composition: {manifest['stratum_legacy_composition']}")
    print(f"  jsonl     : {jsonl_path}")
    print(f"  worksheet : {worksheet_path}")
    print(f"  packet    : {packet_path}")
    print(f"  manifest  : {manifest_path}")
    print(f"  rubric_dev: {len(rubric_dev_ids)} ids, eval: {len(eval_ids)} ids")
    print(f"  packet leakage check: {manifest['leakage_self_check']['packet_has_no_legacy_fields']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
