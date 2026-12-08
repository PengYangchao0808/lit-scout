#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LitScout V0.1 · 本地排序/筛选效率离线评测（benchmarks/evaluate.py）

评测对象
--------
LitScout V0.1 的“本地 TF-IDF 粗排 → 批量 LLM 精判”两段式筛选：本脚本只测
**第一段**（本地 TF-IDF 排序）在公开系统综述数据上的召回效率，并给出第二段
（批量 LLM）的**估算** token 成本对比。全程离线：不调用 OpenAlex / LLM。

两种数据入口
------------
1) ``--dataset synergy``：读取 SYNERGY+（van de Schoot et al. 数据集，
   DOI 10.34894/DDCVCV，dataverse.nl 版本 4.0）中每个系统综述的
   ``labels.csv``（专家 include/exclude 标签）+ ``works_*.zip``（OpenAlex
   work 元数据）+ ``metadata_publication.json``（综述自身的公开 OpenAlex
   记录，取**标题**作为主题查询）。
2) ``--dataset local``：通用离线 JSONL，每行
   ``{"id": ..., "title": ..., "abstract": ..., "label": 0|1}``，
   配合 ``--query`` 直接跑同一套指标（无网络可复现 / 单测用）。

硬约束（实现保证，见 README 与输出 protocol 段）
----------------------------------------------
* 候选池 = 该综述**已人工筛选**的记录（labels.csv 与 works_*.zip 的交集）。
  works 里没有标签的外部引文节点一律**排除出池**，绝不当作负例。
  输出中单独计数 ``works_unlabeled_excluded``。
* 主题查询只能用综述的公开标题；**禁止**用专家 included 记录的标题/摘要
  拼查询（标签泄漏）。
* 95% 召回在池内达不到时，``status="not_reached"`` 且 ``wss_at_95=null``，
  不做任何替代计算。
* Token 数字一律标注 ``"estimate"``，并写出估算公式；不是实测。

用法
----
    python benchmarks/evaluate.py --dataset synergy --reviews 5 \
        --out benchmarks/results/synergy.json
    python benchmarks/evaluate.py --dataset local --input cands.jsonl \
        --query "..." --out benchmarks/results/local.json
    python benchmarks/evaluate.py --dataset synergy --reviews 10 --list-reviews
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import sys
import time
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

SCHEMA = "litscout-benchmark/1"

# --------------------------------------------------------------------------
# SYNERGY+ 数据源常量（均为 2026-12-08 实测值，见 benchmarks/README.md）
# --------------------------------------------------------------------------
SYNERGY_PLUS_DIR = "synergy-dataset-plus"
DATAVERSE_DOI = "10.34894/DDCVCV"
DATAVERSE_VERSION = "4.0"
DATAVERSE_API = "https://dataverse.nl/api"

# 默认评测的 10 个综述：覆盖学科（CS/软件工程、医学、口腔材料、环境、教育、
# 机器学习健康、地理健康）× 候选池规模（206–8669）× 入选率（0.90%–23.06%）。
# 选择依据与真实规模见 benchmarks/README.md，全部为 SYNERGY+ v4.0 中
# labels.csv 真实存在且入选数 ≥ 15 的综述。
DEFAULT_REVIEW_KEYS: Tuple[str, ...] = (
    "Hanlon_2022",                  # 医学/风湿  | 小池
    "Brons_2024",                   # ML 健康   | 小池、高入选率
    "Abgaz_2023",                   # 软件工程  | 小池
    "Eggmann_2023",                 # 口腔材料  | 中池
    "Cozim-Melges_2024",            # 环境/生物多样性 | 高入选率
    "Rinne_2021",                   # 地理/健康 | 高入选率
    "Clarinval_2021",               # 可视化/CS | 中池
    "Appenzeller-Herzog_2019",      # 医学      | 低入选率
    "Filges_2018",                  # 教育      | 大池
    "Hall_2011",                    # 软件工程  | 大池、低入选率
)

RECALL_TARGET = 0.95
RECALL_AT_FRACS = (0.10, 0.20, 0.50)

# 本地 TF-IDF 配置（与 LitScout V0.1 粗排保持一致：词 1-2 gram、sublinear tf）
TFIDF_KWARGS: Dict[str, Any] = dict(
    ngram_range=(1, 2),
    sublinear_tf=True,
    strip_accents="unicode",
    stop_words="english",
    lowercase=True,
    min_df=1,
    max_df=1.0,
)

# 批量 LLM 提示词成本模型（估算用；需求给定的构造，非实测）
TOKEN_MODEL: Dict[str, Any] = {
    "papers_per_batch": 10,
    "shared_instruction_tokens": 400,
    "chars_per_token": 4,
}

_HTML_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


# --------------------------------------------------------------------------
# 文本 / 标签工具
# --------------------------------------------------------------------------

def normalize_text(text: Optional[str]) -> str:
    """清洗为单行文本；None/空 -> ``""``。"""
    if not text:
        return ""
    s = _HTML_RE.sub(" ", str(text))
    s = s.replace("\u00ad", "").replace("\ufeff", " ")
    s = _WS_RE.sub(" ", s)
    return s.strip()


def reconstruct_abstract(work: Dict[str, Any]) -> str:
    """从 OpenAlex inverted index 还原摘要（优先 cleaned 版）。

    与 ``synergy_dataset.extractors._reconstruct_abstract`` 同构：
    index = {word: [positions]}，按位置拼接。
    """
    for key in ("abstract_inverted_index_cleaned", "abstract_inverted_index"):
        aii = work.get(key)
        if not aii:
            continue
        positions: List[Tuple[int, str]] = []
        for word, pos_list in aii.items():
            for pos in pos_list or []:
                positions.append((pos, word))
        if not positions:
            continue
        positions.sort(key=lambda x: x[0])
        return normalize_text(" ".join(word for _, word in positions))
    return ""


def work_title(work: Dict[str, Any]) -> str:
    return normalize_text(work.get("display_name") or work.get("title"))


def work_document(work: Dict[str, Any]) -> Tuple[str, bool]:
    """返回 (TF-IDF 文档文本, 是否有摘要)。

    文档 = 标题 + 摘要（有摘要时）。缺摘要的记录仍用标题参与排序，
    而不是从池中剔除——它们同样是专家筛选过的记录。
    """
    title = work_title(work)
    abstract = reconstruct_abstract(work)
    if abstract:
        return normalize_text(f"{title}. {abstract}"), True
    return title, False


def parse_label(value: Any) -> Optional[int]:
    """把各种标签写法归一为 1/0；无法识别返回 None。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        if int(value) == value and int(value) in (0, 1):
            return int(value)
        return None
    s = str(value).strip().lower()
    if s in {"1", "true", "t", "yes", "y", "include", "included", "in"}:
        return 1
    if s in {"0", "false", "f", "no", "n", "exclude", "excluded", "out"}:
        return 0
    return None


def short_id(openalex_id: str) -> str:
    """'https://openalex.org/W123' -> 'W123'（仅用于展示）。"""
    m = re.search(r"(W\d+)$", str(openalex_id).strip(), re.I)
    return "W" + m.group(1)[1:] if m else str(openalex_id)


# --------------------------------------------------------------------------
# SYNERGY+ 读取
# --------------------------------------------------------------------------

@dataclass
class ReviewData:
    """一个综述的离线候选池。"""
    key: str
    title: str                 # 主题查询文本（公开综述标题）
    title_source: str          # 标题来自哪个字段
    year: Optional[int]
    docs: List[Dict[str, Any]] = field(default_factory=list)
    # 池统计
    labeled_records: int = 0
    labeled_included: int = 0
    labeled_excluded: int = 0
    works_in_files: int = 0
    works_unlabeled_excluded: int = 0      # 硬约束：无标签外部节点，排除
    labeled_without_workfile: int = 0      # 有标签但缺 work 元数据，无法参与排序
    unrankable_no_text: int = 0            # 标题+摘要均为空
    with_abstract: int = 0
    works_chunks: int = 0


def read_labels_csv(path: Path) -> Dict[str, int]:
    """labels.csv -> {openalex_id_lower: 1|0}；非 0/1 标签视为缺失并跳过。"""
    labels: Dict[str, int] = {}
    with open(path, newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        if not reader.fieldnames or "openalex_id" not in reader.fieldnames:
            raise ValueError(f"{path}: 缺少 openalex_id 列")
        has_label = "label_included" in reader.fieldnames
        for row in reader:
            rid = (row.get("openalex_id") or "").strip().lower()
            if not rid:
                continue
            lab = parse_label(row.get("label_included")) if has_label else None
            if lab is None:
                continue
            labels[rid] = lab
    return labels


def read_works_zipfiles(dirpath: Path) -> Tuple[Dict[str, Dict[str, Any]], int]:
    """读 works_*.zip -> ({openalex_id_lower: work}, chunk 数)。"""
    works: Dict[str, Dict[str, Any]] = {}
    chunks = 0
    for zpath in sorted(dirpath.glob("works_*.zip")):
        chunks += 1
        with zipfile.ZipFile(zpath) as zf:
            for name in zf.namelist():
                if name.endswith("/"):
                    continue
                for work in json.loads(zf.read(name)):
                    wid = (work.get("id") or "").strip().lower()
                    if wid:
                        works[wid] = work
    return works, chunks


def read_review_title(dirpath: Path) -> Tuple[str, str, Optional[int]]:
    """取综述公开标题（主题查询）。只允许 metadata_publication.json 的标题字段。"""
    p = dirpath / "metadata_publication.json"
    if not p.exists():
        return "", "", None
    pub = json.loads(p.read_text(encoding="utf-8"))
    for fld in ("display_name", "title"):
        title = normalize_text(pub.get(fld))
        if title:
            return title, f"metadata_publication.json:{fld}", pub.get("publication_year")
    return "", "", pub.get("publication_year")


def load_review_dir(dirpath: Path, key: str) -> ReviewData:
    """读一个综述目录，构造已标注候选池（绝不把无标签节点当负例）。"""
    title, title_source, year = read_review_title(dirpath)
    labels = read_labels_csv(dirpath / "labels.csv")
    works, chunks = read_works_zipfiles(dirpath)

    rd = ReviewData(key=key, title=title, title_source=title_source,
                    year=year, works_chunks=chunks)
    rd.labeled_records = len(labels)
    rd.labeled_included = sum(labels.values())
    rd.labeled_excluded = rd.labeled_records - rd.labeled_included
    rd.works_in_files = len(works)

    # 硬约束：works 中没有专家标签的节点 -> 排除（不是负例）
    rd.works_unlabeled_excluded = len(set(works) - set(labels))
    # 有标签但 works 缺失元数据 -> 无法参与排序（单独计数，不计为负例）
    rd.labeled_without_workfile = len(set(labels) - set(works))

    for wid, lab in labels.items():
        work = works.get(wid)
        if work is None:
            continue
        text, has_abs = work_document(work)
        if has_abs:
            rd.with_abstract += 1
        if not text:
            rd.unrankable_no_text += 1
            continue
        rd.docs.append({
            "id": wid,
            "short_id": short_id(wid),
            "label": lab,
            "text": text,
            "chars": len(text),
            "has_abstract": has_abs,
        })
    return rd


# --------------------------------------------------------------------------
# 排序 + 指标
# --------------------------------------------------------------------------

def rank_by_tfidf(docs: Sequence[Dict[str, Any]], query: str,
                  tfidf_kwargs: Optional[Dict[str, Any]] = None
                  ) -> Tuple[List[int], List[float], Dict[str, Any]]:
    """TF-IDF(标题+摘要) 对查询余弦相似度排序。

    返回 (order, scores, info)；order 为 docs 下标，按 (score desc, id asc)
    排列，保证并列时结果确定。IDF 在**候选池内**拟合（离线评测协议）。
    """
    from sklearn.feature_extraction.text import TfidfVectorizer
    from sklearn.metrics.pairwise import cosine_similarity

    kw = dict(TFIDF_KWARGS)
    if tfidf_kwargs:
        kw.update(tfidf_kwargs)
    texts = [d["text"] for d in docs]
    vec = TfidfVectorizer(**kw)
    try:
        doc_mat = vec.fit_transform(texts)
    except ValueError:  # 语料全为空/全停用词
        order = sorted(range(len(docs)), key=lambda i: docs[i]["id"])
        return order, [0.0] * len(docs), {"error": "empty_vocabulary",
                                          "n_features": 0}
    q_vec = vec.transform([query])
    scores = cosine_similarity(q_vec, doc_mat)[0]

    ids = [d["id"] for d in docs]
    order = sorted(range(len(docs)), key=lambda i: (-float(scores[i]), ids[i]))
    info = {
        "n_features": int(doc_mat.shape[1]),
        "vectorizer": {
            "ngram_range": list(kw.get("ngram_range", (1, 1))),
            "sublinear_tf": bool(kw.get("sublinear_tf", False)),
            "stop_words": kw.get("stop_words"),
            "fit_corpus": "candidate_pool",
        },
        "score_max": float(max(scores)) if len(scores) else 0.0,
        "score_min": float(min(scores)) if len(scores) else 0.0,
    }
    return [int(i) for i in order], [float(s) for s in scores], info


def _recall_at(cum_hits: Sequence[int], k: int, positives: int) -> Optional[float]:
    if positives <= 0 or k <= 0 or not cum_hits:
        return None
    k = min(k, len(cum_hits))
    return cum_hits[k - 1] / positives


def compute_metrics(rd: ReviewData, order: Sequence[int]) -> Dict[str, Any]:
    """池内指标：Recall@10/20/50%、Recall@95% 处筛读数、WSS@95。

    召回分母 = 该综述**全部专家 included 记录**（labels.csv 中的 1）。
    若部分 included 记录无 work 元数据/无文本而无法参与排序，则池内 95%
    召回不可达 -> ``status = "not_reached"``，WSS 置 null（不强行计算）。
    """
    labeled_pos = rd.labeled_included
    n_total = rd.labeled_records
    ranked = [rd.docs[i] for i in order]
    n_rankable = len(ranked)

    hits: List[int] = []
    running = 0
    for d in ranked:
        running += 1 if d["label"] == 1 else 0
        hits.append(running)
    max_hits = running
    max_recall = (max_hits / labeled_pos) if labeled_pos else None

    metrics: Dict[str, Any] = {
        "pool_records": n_total,
        "pool_included": labeled_pos,
        "pool_excluded": rd.labeled_excluded,
        "rankable_records": n_rankable,
        "rankable_included": max_hits,
        "rankable_excluded": n_rankable - max_hits,
        "positive_coverage": (max_hits / labeled_pos) if labeled_pos else None,
        "recall_at_full_pool": max_recall,
        "recall_target": RECALL_TARGET,
        "recall_at": {},
        "screened_at_95": None,
        "screened_at_95_frac": None,
        "wss_at_95": None,
        "status": "not_reached",
        "not_reached_reason": None,
    }

    for frac in RECALL_AT_FRACS:
        k = max(1, math.ceil(frac * n_rankable)) if n_rankable else 0
        key = f"recall_at_{int(round(frac * 100))}pct"
        metrics["recall_at"][key] = {
            "screened_frac": frac,
            "screened_k": k,
            "recall": _recall_at(hits, k, labeled_pos),
        }

    if labeled_pos <= 0:
        metrics["not_reached_reason"] = (
            "候选池内没有专家 included 记录（pool_included=0），无法定义召回")
        return metrics
    if n_rankable <= 0:
        metrics["not_reached_reason"] = (
            "候选池内没有任何可排序记录（全部缺 work 元数据或无文本）")
        return metrics

    # 达到 recall>=95% 需要命中的正例数（ceil(0.95*P)）
    target_hits = math.ceil(RECALL_TARGET * labeled_pos - 1e-9)
    metrics["target_hits_for_95"] = target_hits
    if max_hits < target_hits:
        metrics["not_reached_reason"] = (
            f"95% 召回不可达：候选池 {labeled_pos} 条 included 中仅 {max_hits} 条"
            f"可参与排序（需命中 {target_hits} 条）；缺失的 included 记录"
            f"（无 work 元数据 {rd.labeled_without_workfile} 条 / 无文本 "
            f"{rd.unrankable_no_text} 条）使池内最大召回只有 "
            f"{max_recall:.4f} < 0.95")
        return metrics

    screened = next(i + 1 for i, h in enumerate(hits) if h >= target_hits)
    metrics["screened_at_95"] = screened
    metrics["screened_at_95_frac"] = screened / n_total
    metrics["wss_at_95"] = RECALL_TARGET - (screened / n_total)
    metrics["status"] = "reached"
    return metrics


def estimate_tokens(rd: ReviewData, order: Sequence[int],
                    llm_top_frac: float,
                    batch_size: int, instr_tokens: int,
                    chars_per_token: int) -> Dict[str, Any]:
    """批量 LLM 精判 token 成本（**估算**，非实测）。

    公式（与需求给定的提示词构造一致）::

        full_screen_tokens_est = ceil(N / B) * I + ceil(C_all / T)
        litscout_tokens_est    = ceil(M / B) * I + ceil(C_topM / T)
        M = ceil(f * N)                  # 本地 TF-IDF 后送 LLM 的条数
        其中 N=候选池条数, B=每批条数, I=共享指令 token, T=每 token 字符数,
             C_all=全池 title+abstract 字符数, C_topM=前 M 条字符数。

    注意：这是按提示词构造推算的**估算**；真实 token 数取决于分词器。
    """
    n = len(rd.docs)
    if n == 0:
        return {"method": "estimate", "error": "empty_pool"}
    m = max(1, min(n, math.ceil(llm_top_frac * n))) if n else 0
    ranked = [rd.docs[i] for i in order]
    c_all = sum(d["chars"] for d in rd.docs)
    c_top = sum(d["chars"] for d in ranked[:m])

    full_batches = math.ceil(n / batch_size)
    scout_batches = math.ceil(m / batch_size)
    full_tokens = full_batches * instr_tokens + math.ceil(c_all / chars_per_token)
    scout_tokens = scout_batches * instr_tokens + math.ceil(c_top / chars_per_token)
    ratio = (scout_tokens / full_tokens) if full_tokens else None

    # 管线召回天花板：LLM 只能在送进去的 M 条里挑，故 recall <= recall@M/N
    hits = 0
    for d in ranked[:m]:
        hits += 1 if d["label"] == 1 else 0
    ceiling = (hits / rd.labeled_included) if rd.labeled_included else None

    return {
        "method": "estimate",
        "note": "估算值，非实测；按提示词构造推算，真实 token 数取决于分词器",
        "formula": ("full=ceil(N/B)*I+ceil(C_all/T); "
                    "litscout=ceil(M/B)*I+ceil(C_topM/T); M=ceil(f*N)"),
        "n_pool": n,
        "n_llm_screened": m,
        "llm_screen_frac": m / n,
        "batches_full": full_batches,
        "batches_litscout": scout_batches,
        "chars_all": c_all,
        "chars_top_m": c_top,
        "full_screen_llm_tokens_est": full_tokens,
        "litscout_llm_tokens_est": scout_tokens,
        "ratio_litscout_over_full_screen": ratio,
        "recall_ceiling_at_llm_frac": ceiling,
        "token_model": {
            "papers_per_batch": batch_size,
            "shared_instruction_tokens": instr_tokens,
            "chars_per_token": chars_per_token,
            "llm_top_frac": llm_top_frac,
        },
    }


def evaluate_review_data(rd: ReviewData, cfg: "Config") -> Dict[str, Any]:
    """对一个综述跑完整评测（排序 + 指标 + token 估算）。"""
    if not rd.title:
        raise ValueError(f"{rd.key}: 找不到综述公开标题，无法构造查询（禁止用标签当查询）")
    order, _scores, rank_info = rank_by_tfidf(rd.docs, rd.title, cfg.tfidf)
    metrics = compute_metrics(rd, order)
    tokens = estimate_tokens(rd, order, cfg.llm_top_frac, cfg.batch_size,
                             cfg.instr_tokens, cfg.chars_per_token)
    return {
        "review_key": rd.key,
        "review_title": rd.title,
        "query_source": rd.title_source,
        "publication_year": rd.year,
        "pool": {
            "works_in_files": rd.works_in_files,
            "labeled_records": rd.labeled_records,
            "labeled_included": rd.labeled_included,
            "labeled_excluded": rd.labeled_excluded,
            "works_unlabeled_excluded": rd.works_unlabeled_excluded,
            "labeled_without_workfile": rd.labeled_without_workfile,
            "unrankable_no_text": rd.unrankable_no_text,
            "with_abstract": rd.with_abstract,
            "abstract_coverage": (rd.with_abstract / rd.labeled_records
                                  if rd.labeled_records else None),
            "works_chunks": rd.works_chunks,
        },
        "ranking": rank_info,
        "metrics": metrics,
        "token_estimate": tokens,
    }


# --------------------------------------------------------------------------
# SYNERGY+ 下载（仅在本地缓存缺失时触发；路径感知，避免文件错配）
# --------------------------------------------------------------------------

def _requests():
    try:
        import requests  # noqa: F401
        return requests
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError(
            "需要 requests 才能从 dataverse 下载 SYNERGY+：pip install requests"
        ) from exc


def synergy_root_dir() -> Path:
    env = os.environ.get("SYNERGY_PATH")
    if env and env != "development":
        return Path(env).expanduser()
    return Path.home() / ".synergy_dataset_source"


def fetch_listing(root: Path, version: str = DATAVERSE_VERSION,
                  force: bool = False) -> List[Dict[str, Any]]:
    """dataverse 文件清单（本地缓存 root/listing_v<version>.json）。"""
    cache = root / f"listing_v{version}.json"
    if cache.exists() and not force:
        return json.loads(cache.read_text(encoding="utf-8"))
    requests = _requests()
    url = (f"{DATAVERSE_API}/datasets/:persistentId/versions/{version}"
           f"?persistentId=doi:{DATAVERSE_DOI}")
    r = requests.get(url, timeout=(15, 180))
    r.raise_for_status()
    files = r.json()["data"]["files"]
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(files, ensure_ascii=False), encoding="utf-8")
    return files


def listing_by_review(files: Iterable[Dict[str, Any]]) -> Dict[str, Dict[str, int]]:
    """清单 -> {review_key: {filename: dataFileId}}。"""
    out: Dict[str, Dict[str, int]] = {}
    prefix = SYNERGY_PLUS_DIR + "/"
    for f in files:
        dl = f.get("directoryLabel", "")
        if not dl.startswith(prefix):
            continue
        parts = dl[len(prefix):].split("/")
        if not parts or not parts[0]:
            continue
        out.setdefault(parts[0], {})[f["dataFile"]["filename"]] = f["dataFile"]["id"]
    return out


def required_review_files(entry: Dict[str, int]) -> Dict[str, int]:
    req = {"labels.csv": entry.get("labels.csv"),
           "metadata_publication.json": entry.get("metadata_publication.json")}
    for fn, fid in entry.items():
        if fn.startswith("works_") and fn.endswith(".zip"):
            req[fn] = fid
    return {k: v for k, v in req.items() if v is not None}


def ensure_synergy_review(root: Path, key: str,
                          listing: Dict[str, Dict[str, int]],
                          allow_download: bool = True) -> Tuple[Path, List[str]]:
    """确保某综述的 labels/works/metadata 已在本地；返回 (目录, 缺失项)。"""
    dirpath = root / SYNERGY_PLUS_DIR / key
    req = required_review_files(listing.get(key, {}))
    missing = [fn for fn in req if not (dirpath / fn).exists()]
    if not missing:
        return dirpath, []
    if not allow_download:
        return dirpath, missing
    if key not in listing:
        return dirpath, missing + ["<不在 dataverse 清单中>"]
    requests = _requests()
    # dataverse datafiles 端点：一次请求多个文件，zip 内保留 <root>/<key>/<file> 路径
    CHUNK = 100
    ids = [req[fn] for fn in missing]
    for i in range(0, len(ids), CHUNK):
        batch = ids[i:i + CHUNK]
        url = f"{DATAVERSE_API}/access/datafiles/{','.join(str(x) for x in batch)}"
        r = requests.get(url, timeout=(20, 900))
        r.raise_for_status()
        import io
        with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
            for name in zf.namelist():
                if name.endswith("/") or name == "MANIFEST.TXT":
                    continue
                parts = name.split("/")
                if len(parts) != 3:
                    continue
                dest = dirpath / parts[2]
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(zf.read(name))
    still = [fn for fn in req if not (dirpath / fn).exists()]
    return dirpath, still


def dataset_level_stats(root: Path, listing: Dict[str, Dict[str, int]]
                        ) -> Optional[Dict[str, Any]]:
    """全数据集规模（仅当所有综述 labels.csv 均已缓存时可算，否则 None）。"""
    keys = sorted(listing)
    if not keys or not all((root / SYNERGY_PLUS_DIR / k / "labels.csv").exists()
                           for k in keys):
        return None
    n_records = 0
    n_included = 0
    n_reviews_with_labels = 0
    for k in keys:
        p = root / SYNERGY_PLUS_DIR / k / "labels.csv"
        lab = read_labels_csv(p)
        n_records += len(lab)
        n_included += sum(lab.values())
        n_reviews_with_labels += 1
    return {
        "n_reviews_in_listing": len(keys),
        "n_reviews_with_labels_cached": n_reviews_with_labels,
        "n_labeled_records": n_records,
        "n_included_records": n_included,
        "overall_inclusion_rate": (n_included / n_records) if n_records else None,
    }


# --------------------------------------------------------------------------
# local JSONL 模式
# --------------------------------------------------------------------------

def load_local_jsonl(path: Path, query: str) -> Tuple[ReviewData, Dict[str, Any]]:
    """通用离线 JSONL -> ReviewData。

    每行：{"id","title","abstract","label"}（label 可为 1/0、true/false 等）。
    **无 label / label 非法的行一律排除出池，绝不当负例**（硬约束），
    单独计数 reported。
    """
    rd = ReviewData(key=path.stem, title=normalize_text(query),
                    title_source="--query (CLI)", year=None)
    missing_label = 0
    bad_id = 0
    total_lines = 0
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            total_lines += 1
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                bad_id += 1
                continue
            rid = str(rec.get("id") or "").strip()
            if not rid:
                bad_id += 1
                continue
            lab = parse_label(rec.get("label"))
            if lab is None:
                missing_label += 1
                continue
            title = normalize_text(rec.get("title"))
            abstract = normalize_text(rec.get("abstract"))
            text = normalize_text(f"{title}. {abstract}") if abstract else title
            rd.labeled_records += 1
            rd.labeled_included += lab
            if not text:
                rd.unrankable_no_text += 1
                continue
            if abstract:
                rd.with_abstract += 1
            rd.docs.append({
                "id": rid.lower(),
                "short_id": rid,
                "label": lab,
                "text": text,
                "chars": len(text),
                "has_abstract": bool(abstract),
            })
    rd.labeled_excluded = rd.labeled_records - rd.labeled_included
    rd.works_in_files = total_lines
    return rd, {
        "input_file": str(path),
        "lines_read": total_lines,
        "records_missing_or_invalid_label_excluded": missing_label,
        "records_missing_id_excluded": bad_id,
    }


# --------------------------------------------------------------------------
# 汇总
# --------------------------------------------------------------------------

def summarize(results: Sequence[Dict[str, Any]],
              skipped: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    reached = [r for r in results if r["metrics"]["status"] == "reached"]
    not_reached = [r for r in results if r["metrics"]["status"] != "reached"]

    def _mean(vals: Iterable[Optional[float]]) -> Optional[float]:
        xs = [v for v in vals if v is not None]
        return sum(xs) / len(xs) if xs else None

    def _micro(frac_key: str) -> Optional[float]:
        """按各综述 included 数加权（micro recall）。"""
        num = 0.0
        den = 0
        for r in results:
            cell = r["metrics"]["recall_at"].get(frac_key) or {}
            if cell.get("recall") is None:
                continue
            p = r["metrics"]["pool_included"]
            num += cell["recall"] * p
            den += p
        return num / den if den else None

    summary: Dict[str, Any] = {
        "n_reviews_requested": len(results) + len(skipped),
        "n_reviews_evaluated": len(results),
        "n_reviews_skipped": len(skipped),
        "n_reached_95_recall": len(reached),
        "n_not_reached_95_recall": len(not_reached),
        "not_reached": [
            {"review_key": r["review_key"],
             "reason": r["metrics"]["not_reached_reason"]}
            for r in not_reached
        ],
        "skipped": list(skipped),
        "pool_records_total": sum(r["pool"]["labeled_records"] for r in results),
        "pool_included_total": sum(r["pool"]["labeled_included"] for r in results),
        "rankable_records_total": sum(r["metrics"]["rankable_records"] for r in results),
        "works_unlabeled_excluded_total": sum(
            r["pool"]["works_unlabeled_excluded"] for r in results),
        "labeled_without_workfile_total": sum(
            r["pool"]["labeled_without_workfile"] for r in results),
        "unrankable_no_text_total": sum(
            r["pool"]["unrankable_no_text"] for r in results),
        "macro": {},
        "micro": {},
        "token_estimate": {},
    }

    # --- recall@k 宏平均 ---
    for frac in RECALL_AT_FRACS:
        key = f"recall_at_{int(round(frac * 100))}pct"
        summary["macro"][key] = _mean(
            (r["metrics"]["recall_at"].get(key) or {}).get("recall")
            for r in results)
        summary["micro"][key] = _micro(key)

    summary["macro"]["screened_frac_at_95"] = _mean(
        r["metrics"]["screened_at_95_frac"] for r in reached)
    summary["macro"]["wss_at_95"] = _mean(
        r["metrics"]["wss_at_95"] for r in reached)
    summary["macro"]["positive_coverage"] = _mean(
        r["metrics"]["positive_coverage"] for r in results)
    summary["macro"]["abstract_coverage"] = _mean(
        r["pool"]["abstract_coverage"] for r in results)

    # --- token（估算）汇总：全量批处理 LLM 基线 vs LitScout 两段式 ---
    full = sum(r["token_estimate"].get("full_screen_llm_tokens_est", 0) for r in results)
    scout = sum(r["token_estimate"].get("litscout_llm_tokens_est", 0) for r in results)
    k = sum(r["token_estimate"]["n_pool"] for r in results)
    m = sum(r["token_estimate"]["n_llm_screened"] for r in results)
    tok_cfg = (results[0]["token_estimate"]["token_model"] if results else {})
    summary["token_estimate"] = {
        "method": "estimate",
        "note": "估算值，非实测（公式见 token_estimate_model 与 README）",
        "sum_pool_records": k,
        "sum_llm_screened_records": m,
        "llm_screen_frac_overall": (m / k) if k else None,
        "sum_full_screen_llm_tokens_est": full,
        "sum_litscout_llm_tokens_est": scout,
        "ratio_litscout_over_full_screen": (scout / full) if full else None,
        "token_saving_pct_est": (100.0 * (1 - scout / full)) if full else None,
        "token_model": tok_cfg,
    }
    summary["recall_at_llm_frac_ceiling_macro"] = _mean(
        r["token_estimate"].get("recall_ceiling_at_llm_frac") for r in results)
    return summary


# --------------------------------------------------------------------------
# Markdown 渲染
# --------------------------------------------------------------------------

def _fmt(v: Optional[float], nd: int = 4) -> str:
    return "n/a" if v is None else f"{v:.{nd}f}"


def _pct(v: Optional[float], nd: int = 2) -> str:
    return "n/a" if v is None else f"{100.0 * v:.{nd}f}%"


def render_markdown(report: Dict[str, Any]) -> str:
    ds = report.get("dataset") or {}
    cfg = report["config"]
    summary = report["summary"]
    lines: List[str] = []
    lines.append("# LitScout V0.1 · 本地 TF-IDF 排序离线评测报告")
    lines.append("")
    lines.append(f"- 生成时间（UTC）：`{report['generated_at_utc']}`")
    lines.append(f"- 模式：`{report['mode']}`")
    if ds:
        lines.append(f"- 数据：{ds.get('name', '')} v{ds.get('version', '')}"
                     f"（DOI {ds.get('doi', '')}，{ds.get('source', '')}）")
        st = ds.get("stats")
        if st:
            lines.append(f"- 数据集规模（实测）：{st['n_reviews_in_listing']} 个综述 / "
                         f"{st['n_labeled_records']:,} 条已标注记录 / "
                         f"{st['n_included_records']:,} 条 included"
                         f"（入选率 {_pct(st['overall_inclusion_rate'])}）")
    lines.append(f"- 候选池：{summary['pool_records_total']:,} 条记录 / "
                 f"{summary['pool_included_total']:,} 条 included；"
                 f"评测综述 {summary['n_reviews_evaluated']} 个"
                 f"（跳过 {summary['n_reviews_skipped']} 个）")
    lines.append("")
    lines.append("> **实测 / 估算 / 未完成**：Recall、WSS@95 为**实测**（离线候选池，"
                 "真实专家标签）；token 数字为**估算**（公式见下，非实测）；"
                 "`not_reached` 表示池内 95% 召回不可达，按规则不计算 WSS。")
    lines.append("")
    lines.append("## 1. 逐综述结果（实测）")
    lines.append("")
    lines.append("| 综述 | 年度 | 池记录 | included | 入选率 | "
                 "R@10% | R@20% | R@50% | 95%召回需筛 | 筛读比例 | WSS@95 | 状态 |")
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|")
    for r in report["reviews"]:
        m = r["metrics"]
        rid = r["review_key"]
        pool = r["pool"]
        inc_rate = (pool["labeled_included"] / pool["labeled_records"]
                    if pool["labeled_records"] else None)
        rec = m["recall_at"]
        screened = m["screened_at_95"]
        screened_txt = (f"{screened:,}" if screened is not None else "—")
        wss_txt = _fmt(m["wss_at_95"]) if m["wss_at_95"] is not None else "not_reached"
        status = "✅ reached" if m["status"] == "reached" else "⚠️ not_reached"
        lines.append(
            f"| `{rid}` | {r.get('publication_year') or ''} | "
            f"{pool['labeled_records']:,} | {pool['labeled_included']} | "
            f"{_pct(inc_rate)} | "
            f"{_pct((rec['recall_at_10pct'] or {}).get('recall'))} | "
            f"{_pct((rec['recall_at_20pct'] or {}).get('recall'))} | "
            f"{_pct((rec['recall_at_50pct'] or {}).get('recall'))} | "
            f"{screened_txt} | {_pct(m['screened_at_95_frac'])} | "
            f"{wss_txt} | {status} |")
    lines.append("")
    lines.append("## 2. 汇总（实测）")
    lines.append("")
    macro = summary["macro"]
    micro = summary["micro"]
    lines.append("| 指标 | 宏平均（逐综述均值） | 微平均（按 included 加权） |")
    lines.append("|---|---:|---:|")
    for frac in RECALL_AT_FRACS:
        key = f"recall_at_{int(round(frac * 100))}pct"
        lines.append(f"| Recall@{int(round(frac * 100))}% | "
                     f"{_pct(macro.get(key))} | {_pct(micro.get(key))} |")
    lines.append(f"| 达到 95% 召回所需筛读比例（达到者宏平均） | "
                 f"{_pct(macro.get('screened_frac_at_95'))} | — |")
    lines.append(f"| WSS@95（达到者宏平均） | {_fmt(macro.get('wss_at_95'))} | — |")
    lines.append(f"| included 可排序覆盖率 | {_pct(macro.get('positive_coverage'))} | — |")
    lines.append(f"| 摘要覆盖率（池内） | {_pct(macro.get('abstract_coverage'))} | — |")
    lines.append("")
    lines.append(f"池内记录 {summary['pool_records_total']:,} 条，其中可排序 "
                 f"{summary['rankable_records_total']:,} 条；"
                 f"无标签外部节点排除 {summary['works_unlabeled_excluded_total']} 条"
                 f"（未当负例），缺 work 元数据的 included "
                 f"{summary['labeled_without_workfile_total']} 条。")
    lines.append("")
    lines.append(f"**95% 召回达标：{summary['n_reached_95_recall']}/"
                 f"{summary['n_reviews_evaluated']} 个综述达到，"
                 f"{summary['n_not_reached_95_recall']} 个标记 `not_reached`。**")
    if summary["not_reached"]:
        lines.append("")
        lines.append("未达标综述及原因（**不强行计算 WSS@95**）：")
        for nr in summary["not_reached"]:
            lines.append(f"- `{nr['review_key']}`：{nr['reason']}")
    lines.append("")
    tok = summary["token_estimate"]
    lines.append("## 3. 批量 LLM token 成本（**估算**，非实测）")
    lines.append("")
    lines.append("估算公式（与需求给定的提示词构造一致，B=10 篇/批，"
                 "I=400 token 共享指令，T=4 字符/token）：")
    lines.append("")
    lines.append("```")
    lines.append("M = ceil(f * N)                         # 本地 TF-IDF 后送 LLM 的条数，f = --llm-top-frac")
    lines.append("full_screen_tokens_est = ceil(N/B)*I + ceil(C_all/T)      # 全量批处理 LLM")
    lines.append("litscout_tokens_est    = ceil(M/B)*I + ceil(C_topM/T)     # LitScout 两段式")
    lines.append("```")
    lines.append("")
    lines.append(f"- 估算覆盖：{tok['sum_pool_records']:,} 条可排序候选池记录，"
                 f"LitScout 送 LLM {tok['sum_llm_screened_records']:,} 条"
                 f"（{_pct(tok['llm_screen_frac_overall'])}，f={cfg['llm_top_frac']}）")
    lines.append(f"- 全量批处理 LLM 估算：**{tok['sum_full_screen_llm_tokens_est']:,}** tokens")
    lines.append(f"- LitScout 两段式估算：**{tok['sum_litscout_llm_tokens_est']:,}** tokens")
    lines.append(f"- 比值（LitScout / 全量）：**{_fmt(tok['ratio_litscout_over_full_screen'], 4)}**，"
                 f"节省约 **{_pct((tok['token_saving_pct_est'] or 0) / 100.0)}**"
                 if tok.get("token_saving_pct_est") is not None else "")
    lines.append(f"- 该 f 下管线召回天花板（均值）："
                 f"{_pct(summary.get('recall_at_llm_frac_ceiling_macro'))}"
                 f"（= Recall@{int(round(cfg['llm_top_frac'] * 100))}%，"
                 f"因为 LLM 只能从本地排序送进来的前 M 条里挑）")
    lines.append("")
    if (summary.get("recall_at_llm_frac_ceiling_macro") is not None
            and summary["recall_at_llm_frac_ceiling_macro"] < RECALL_TARGET):
        lines.append(
            f"> ⚠️ **关键结论**：在 f={cfg['llm_top_frac']} 时，管线召回天花板只有 "
            f"{_pct(summary['recall_at_llm_frac_ceiling_macro'])}，远低于 95%；"
            f"而实测要把池内 95% 的 included 找出来，平均需要筛读 "
            f"{_pct(macro.get('screened_frac_at_95'))} 的候选池。也就是说，"
            f"本地 TF-IDF 粗排本身达不到 95% 召回目标，LitScout 的 95% 召回"
            f"只能靠扩大送 LLM 的比例（≈ 上述筛读比例）来实现；"
            f"token 节省与召回目标之间存在此消彼长的取舍。")
        lines.append("")
    lines.append("⚠️ 以上 token 数字为**估算**：仅由“10 篇/批 + 400 token 共享指令 + "
                 "字符数/4”推算，未调用真实 LLM，未计入分词器差异与输出 token。")
    lines.append("")
    section = 4
    if summary["skipped"]:
        lines.append(f"## {section}. 跳过的综述")
        section += 1
        lines.append("")
        for s in summary["skipped"]:
            lines.append(f"- `{s.get('review_key')}`：{s.get('reason')}")
        lines.append("")
    lines.append(f"## {section}. 局限")
    lines.append("")
    for lim in report.get("limitations", []):
        lines.append(f"- {lim}")
    lines.append("")
    return "\n".join(line for line in lines if line is not None)


# --------------------------------------------------------------------------
# 配置 / 主流程
# --------------------------------------------------------------------------

@dataclass
class Config:
    llm_top_frac: float = 0.10
    batch_size: int = 10
    instr_tokens: int = 400
    chars_per_token: int = 4
    tfidf: Optional[Dict[str, Any]] = None


def _zero_label_warnings(rd: ReviewData) -> List[str]:
    w = []
    if rd.labeled_included == 0:
        w.append(f"{rd.key}: 池内无 included 记录")
    return w


def run_synergy(args: argparse.Namespace, cfg: Config) -> Dict[str, Any]:
    root = Path(args.synergy_root).expanduser() if args.synergy_root else synergy_root_dir()
    listing_raw = fetch_listing(root, version=args.version,
                                force=args.refresh_listing)
    listing = listing_by_review(listing_raw)
    keys = args.review_keys or list(DEFAULT_REVIEW_KEYS)[: args.reviews]

    results: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    for key in keys:
        try:
            dirpath, missing = ensure_synergy_review(
                root, key, listing, allow_download=not args.no_download)
            if missing:
                skipped.append({"review_key": key,
                                "reason": f"缺少文件且未下载：{', '.join(missing)}"})
                continue
            rd = load_review_dir(dirpath, key)
            if not rd.title:
                skipped.append({"review_key": key,
                                "reason": "metadata_publication.json 无公开标题，"
                                          "拒绝用标签构造查询"})
                continue
            res = evaluate_review_data(rd, cfg)
            res["source_path"] = str(dirpath)
            results.append(res)
        except Exception as exc:  # noqa: BLE001 - 单综述失败不阻断其余
            skipped.append({"review_key": key, "reason": f"{type(exc).__name__}: {exc}"})

    stats = dataset_level_stats(root, listing)
    ds = {
        "name": "SYNERGY+",
        "version": args.version,
        "doi": DATAVERSE_DOI,
        "source": "dataverse.nl（dataverse API，文件逐个下载）",
        "root": str(root / SYNERGY_PLUS_DIR),
        "reviews_requested": keys,
        "stats": stats,
        "stats_note": ("stats 为全数据集实测规模（需全部 labels.csv 已缓存），"
                       "reviews 段为本次实际评测子集"),
    }
    return {"mode": "synergy", "dataset": ds, "reviews": results, "skipped": skipped}


def run_local(args: argparse.Namespace, cfg: Config) -> Dict[str, Any]:
    input_path = Path(args.input)
    if not input_path.exists():
        raise SystemExit(f"找不到输入文件：{input_path}")
    if not args.query:
        raise SystemExit("local 模式必须提供 --query（主题查询文本）")
    rd, load_info = load_local_jsonl(input_path, args.query)
    res = evaluate_review_data(rd, cfg)
    res["source_path"] = str(input_path)
    res["load_info"] = load_info
    ds = {
        "name": "local-jsonl",
        "version": "n/a",
        "doi": None,
        "source": str(input_path),
        "stats": {
            "n_labeled_records": rd.labeled_records,
            "n_included_records": rd.labeled_included,
            "overall_inclusion_rate": (rd.labeled_included / rd.labeled_records
                                       if rd.labeled_records else None),
        },
        "load_info": load_info,
    }
    return {"mode": "local", "dataset": ds, "reviews": [res], "skipped": []}


def build_report(args: argparse.Namespace, cfg: Config) -> Dict[str, Any]:
    t0 = time.time()
    if args.dataset == "synergy":
        body = run_synergy(args, cfg)
    else:
        body = run_local(args, cfg)
    summary = summarize(body["reviews"], body["skipped"])

    import platform
    env = {
        "python": sys.version.split()[0],
        "platform": platform.platform(),
    }
    try:
        import sklearn
        env["sklearn"] = sklearn.__version__
    except Exception:  # noqa: BLE001
        env["sklearn"] = None
    try:
        import numpy
        env["numpy"] = numpy.__version__
    except Exception:  # noqa: BLE001
        env["numpy"] = None

    limitations = [
        "离线候选池 ≠ 开放文献空间：每个综述的候选池 = 该综述已人工筛选的记录"
        "（labels.csv ∩ works_*.zip）；真实 LitScout 在 OpenAlex 开放检索空间工作，"
        "候选池的召回/规模与真实检索到的集合不同。",
        "引文子图只含已标注候选：works_*.zip 中无专家标签的外部引文节点已被"
        "排除（works_unlabeled_excluded），既不当正例也不当负例；"
        "因此本评测衡量的是“给定候选池内用 TF-IDF 排序的效率”，"
        "不含候选池本身的召回率。",
        "主题查询仅为综述公开标题（metadata_publication.json 的 title/display_name）"
        "；未使用摘要、检索式或关键词，也未使用任何 included 标签构造查询（防标签泄漏）。"
        "真实 LitScout 的查询可包含用户问题/摘要，可能更强。",
        "TF-IDF 的 IDF 在候选池内拟合（离线评测协议），与在线 LitScout 在"
        "“本次检索候选集”上拟合等价，但池规模会影响 IDF 权重。",
        "摘要覆盖率有限：SYNERGY+ 中大量记录只有标题没有摘要（见逐综述 pool."
        "abstract_coverage），这些记录用标题参与排序；真实筛选通常有题录+摘要。",
        "95% 召回在池内不可达时（included 记录缺 work 元数据/无文本）标记 "
        "not_reached，不计算 WSS@95，也不做替代性“强行计算”。",
        "Token 数字为估算（按给定批量提示词构造推算），非实测；"
        "未计入分词器差异、输出 token 与重试开销。",
        "SYNERGY+ v4.0 的 119 个综述中不含化学/催化领域综述（本评测子集为 "
        "CS/医学/口腔材料/环境/教育/ML健康/地理健康），与 LitScout 的化学用例存在"
        "领域差异。",
    ]

    report: Dict[str, Any] = {
        "schema": SCHEMA,
        "tool": "LitScout V0.1 · benchmarks/evaluate.py",
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "elapsed_sec": round(time.time() - t0, 3),
        "mode": body["mode"],
        "protocol": {
            "evaluation": "offline candidate-pool evaluation（离线候选池评测）",
            "candidate_pool": ("该综述已人工筛选的记录 = labels.csv 与 works_*.zip 的交集；"
                               "无标签的外部引文节点排除，不当负例"),
            "labels": "专家 include(1)/exclude(0)（labels.csv: label_included）",
            "query": ("综述公开标题（metadata_publication.json 的 title/display_name），"
                      "禁止用专家 included 标签构造查询"),
            "ranking": "TF-IDF(title+abstract) 余弦相似度，IDF 在候选池内拟合，"
                       "并列按 OpenAlex ID 升序（结果确定）",
            "recall_denominator": "该综述全部专家 included 记录数",
            "screened_at_95": "按排序依次筛读，累计命中 ceil(0.95*P) 条 included 所需条数",
            "wss_at_95": "0.95 - N_screened@95 / N_total（N_total=候选池已标注记录数）",
            "not_reached_rule": "池内最大召回 < 0.95 时 status=not_reached，wss_at_95=null",
            "token_numbers": "estimate（估算），非实测；公式见 token_estimate.token_estimate_model",
        },
        "config": {
            "dataset": args.dataset,
            "llm_top_frac": cfg.llm_top_frac,
            "batch_size": cfg.batch_size,
            "instr_tokens": cfg.instr_tokens,
            "chars_per_token": cfg.chars_per_token,
            "tfidf": {"ngram_range": list(TFIDF_KWARGS["ngram_range"]),
                      "sublinear_tf": TFIDF_KWARGS["sublinear_tf"],
                      "stop_words": TFIDF_KWARGS["stop_words"]},
            "recall_target": RECALL_TARGET,
            "recall_at_fracs": list(RECALL_AT_FRACS),
            "synergy_version": args.version if args.dataset == "synergy" else None,
            "synergy_root": (str(Path(args.synergy_root).expanduser())
                             if args.dataset == "synergy" and args.synergy_root
                             else (str(synergy_root_dir())
                                   if args.dataset == "synergy" else None)),
        },
        "dataset": body["dataset"],
        "reviews": body["reviews"],
        "summary": summary,
        "limitations": limitations,
        "environment": env,
    }
    return report


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="LitScout V0.1 本地 TF-IDF 排序/筛选效率离线评测")
    ap.add_argument("--dataset", choices=["synergy", "local"], required=True,
                    help="synergy=SYNERGY+ 公开数据；local=通用离线 JSONL")
    ap.add_argument("--out", required=True, help="输出 JSON 路径")
    ap.add_argument("--markdown-out", default=None, help="可选：同时写 Markdown 报告")
    # synergy 选项
    ap.add_argument("--reviews", type=int, default=5,
                    help="评测前 N 个默认综述（默认 5，最多 10）")
    ap.add_argument("--review-keys", default=None,
                    help="逗号分隔的综述 key，覆盖 --reviews 的默认选择")
    ap.add_argument("--synergy-root", default=None,
                    help="SYNERGY+ 缓存根目录（默认 $SYNERGY_PATH 或 ~/.synergy_dataset_source）")
    ap.add_argument("--version", default=DATAVERSE_VERSION,
                    help=f"SYNERGY+ dataverse 版本（默认 {DATAVERSE_VERSION}）")
    ap.add_argument("--no-download", action="store_true",
                    help="不联网下载缺失文件（缺失综述计入 skipped）")
    ap.add_argument("--refresh-listing", action="store_true",
                    help="强制刷新 dataverse 文件清单缓存")
    ap.add_argument("--list-reviews", action="store_true",
                    help="打印默认评测综述列表后退出")
    # local 选项
    ap.add_argument("--input", default=None, help="local 模式：JSONL 输入")
    ap.add_argument("--query", default=None, help="local 模式：主题查询文本（必填）")
    # token 估算配置
    ap.add_argument("--llm-top-frac", type=float, default=0.10,
                    help="LitScout 本地排序后送 LLM 精判的比例 f（默认 0.10）")
    ap.add_argument("--batch-size", type=int, default=10)
    ap.add_argument("--instr-tokens", type=int, default=400)
    ap.add_argument("--chars-per-token", type=int, default=4)
    return ap


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001 - 老版本/重定向时忽略
        pass
    args = build_parser().parse_args(argv)

    if args.list_reviews:
        print(json.dumps({"default_review_keys": list(DEFAULT_REVIEW_KEYS),
                          "n_default": len(DEFAULT_REVIEW_KEYS)}, indent=2))
        return 0

    if args.dataset == "synergy":
        if args.review_keys:
            args.review_keys = [k.strip() for k in args.review_keys.split(",")
                                if k.strip()]
        if not args.review_keys and not (1 <= args.reviews <= len(DEFAULT_REVIEW_KEYS)):
            raise SystemExit(f"--reviews 需在 1..{len(DEFAULT_REVIEW_KEYS)} 之间")
    else:
        if not args.input:
            raise SystemExit("local 模式需要 --input")
        if not args.query:
            raise SystemExit("local 模式需要 --query")

    cfg = Config(llm_top_frac=args.llm_top_frac, batch_size=args.batch_size,
                 instr_tokens=args.instr_tokens,
                 chars_per_token=args.chars_per_token)
    report = build_report(args, cfg)

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[evaluate] 写出 JSON: {out}")

    if args.markdown_out:
        md = render_markdown(report)
        mdp = Path(args.markdown_out)
        mdp.parent.mkdir(parents=True, exist_ok=True)
        mdp.write_text(md, encoding="utf-8")
        print(f"[evaluate] 写出 Markdown: {mdp}")

    s = report["summary"]
    print(f"[evaluate] 综述 {s['n_reviews_evaluated']} 个，"
          f"95%召回达标 {s['n_reached_95_recall']} / "
          f"not_reached {s['n_not_reached_95_recall']}")
    print(f"[evaluate] macro WSS@95={_fmt(s['macro'].get('wss_at_95'))} "
          f"screened_frac@95={_pct(s['macro'].get('screened_frac_at_95'))}")
    print(f"[evaluate] token 估算比值 "
          f"{_fmt(s['token_estimate'].get('ratio_litscout_over_full_screen'))} "
          f"(估算，非实测)")
    if s["n_reviews_evaluated"] == 0:
        print("[evaluate] 错误：没有任何综述成功评测", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
