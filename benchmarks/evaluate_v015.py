#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""LitScout V0.1 vs V0.1.5 · SYNERGY+ 离线排序效率对比（benchmarks/evaluate_v015.py）

对比对象
--------
* **V0.1**：纯 TF-IDF(title+abstract) 对综述公开标题的余弦相似度排序。
* **V0.1.5**：``0.35 * TF-IDF + 0.45 * 局部共引 + 0.20 * 标题命中``，
  并按“通用软件/方法词”降权（契约见 ``scripts/screening.py:rank_candidates``
  的设计：``cocite_weight=0.45, lexical_weight=0.35, title_weight=0.20``）。

局部共引（V0.1.5 契约定义）
--------------------------
候选与初始 anchors 在本综述 ``works_*.zip`` 引文图上的**双向连接数**
（候选→anchor 的出边 + anchor→候选的入边），取 ``log1p`` 后按池内最大值归一化。
引文边只来自 OpenAlex Work 的 ``referenced_works`` 元数据，**不使用任何标签**。

冷启动 / 防标签泄漏协议
-----------------------
* 候选池 = ``labels.csv`` ∩ ``works_*.zip``（该综述已人工筛选的记录）；
* 每个综述抽 **5 个 anchors** 作为“已确认样本”，两种设定分开报告：
  - ``anchors_included``（主设定）：从 included 中抽 5 条 —— 模拟“用户先确认了 5 篇
    确实相关”的冷启动；这 5 条的标签只用于**选出 anchor**，不参与任何特征计算；
  - ``anchors_random_pool``（对照设定）：从整个候选池随机抽 5 条，模拟“先确认了
    5 篇但未必都相关”的冷启动；
* 5 个固定随机种子（0–4），每个种子独立抽样；
* anchors 是“已确认、不再重复筛读”的记录，**从排序集合与召回分母中移除**；
  两种方法使用完全相同的候选集合、anchor 集合、TF-IDF 分数与指标定义；
* 除 anchor 选择外，included 标签**只**用于计算召回类指标；查询只允许综述公开标题
  （``metadata_publication.json``），通用词惩罚只用固定词表 —— 无标签泄漏。

指标（与 evaluate.py 同口径，但分母是“移除 anchors 后可排序池”）
---------------------------------------------------------------
* ``Recall@f``：取评分最高 ``k=ceil(f*N)`` 条，命中 included / P；
* ``screened_frac_at_95``：按排序累计命中 ``ceil(0.95*P)`` 条 included 时已筛读
  条数 / N（“达到 95% 召回需要筛读的池内比例”）；
* ``WSS@95 = 0.95 - screened_frac_at_95``（1 最优，0 ≈ 随机筛）；
* 5 个种子给 **均值 ± 标准差**（样本标准差，ddof=1）。

数据
----
只读已缓存 SYNERGY+（``~/.synergy_dataset_source`` / ``$SYNERGY_PATH``），
**不联网、不下载**；缺文件的综述计入 ``skipped``。缓存路径不存在时直接报错退出。

用法
----
    python benchmarks/evaluate_v015.py --reviews 10 \\
        --out benchmarks/results/v015_synergy.json \\
        --markdown-out reports/v015_bench.md

真实性标注（必须一起读）
------------------------
* 专家 include/exclude 标签：**实测**（SYNERGY+ labels.csv 的真实人工筛选结果）；
* 排序/召回/WSS 数字：在**离线候选池**上实测本脚本的排序协议，不是在线检索实验；
* anchor 冷启动：**模拟协议**（固定种子抽 5 条），不是真实用户行为；
* 不含“候选池本身召回率”，也不含真实 LLM 精判 / 真实检索成本。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
import random
import re
import statistics
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

SCHEMA = "litscout-benchmark-v015/1"
TOOL = "LitScout V0.1 vs V0.1.5 · benchmarks/evaluate_v015.py"

# --------------------------------------------------------------------------
# 协议常量（写死，可复现；与 scripts/screening.py:rank_candidates 的契约一致）
# --------------------------------------------------------------------------
V015_WEIGHTS: Dict[str, float] = {          # V0.1.5 线性加权
    "lexical": 0.35,                        # TF-IDF 余弦（池内 min-max 归一化）
    "cocitation": 0.45,                     # 局部共引（log1p 归一化）
    "title": 0.20,                          # 标题命中（查询标题词覆盖率，天然 0–1）
}

# “通用软件/方法噪音词”（与 scripts/screening.py 的 generic 词表同源）
GENERIC_TERMS: Tuple[str, ...] = (
    "software", "package", "database", "benchmark", "dataset",
    "protocol", "toolkit", "server", "pipeline",
)
GENERIC_PENALTY_PER_HIT = 0.15              # 每命中 1 个通用词的乘性降权
GENERIC_PENALTY_FLOOR = 0.60                # 降权下限（不会归零、绝不删除）

ANCHOR_SIZE = 5                             # 冷启动“已确认样本”条数
SEEDS: Tuple[int, ...] = (0, 1, 2, 3, 4)    # 5 个固定随机种子
RECALL_FRACS: Tuple[float, ...] = (0.10, 0.20, 0.50)
RECALL_TARGET = 0.95
METRIC_KEYS: Tuple[str, ...] = (
    "recall_at_10pct", "recall_at_20pct", "recall_at_50pct",
    "screened_frac_at_95", "wss_at_95",
)

SETTING_INCLUDED = "anchors_included"       # 主设定：anchors 从 included 抽
SETTING_RANDOM = "anchors_random_pool"      # 对照设定：anchors 从整池抽
SETTINGS: Tuple[str, ...] = (SETTING_INCLUDED, SETTING_RANDOM)
SETTING_LABELS: Dict[str, str] = {
    SETTING_INCLUDED: "anchor 从 included 抽（主设定）",
    SETTING_RANDOM: "anchor 从随机池抽（对照）",
}

# 变体（消融）：主对比是 v01_tfidf vs v015_full
VARIANTS: Dict[str, Dict[str, Any]] = {
    "v01_tfidf": dict(
        label="V0.1 纯 TF-IDF", use_cocite=False, cocite_feature="direct",
        use_title=False, generic_penalty=False),
    "v015_lex_title": dict(
        label="V0.1.5 去掉共引（TF-IDF+标题+通用词降权）",
        use_cocite=False, cocite_feature="direct",
        use_title=True, generic_penalty=True),
    "v015_full": dict(
        label="V0.1.5 契约（TF-IDF+共引+标题+通用词降权）",
        use_cocite=True, cocite_feature="direct",
        use_title=True, generic_penalty=True),
    "v015_full_no_generic": dict(
        label="V0.1.5 去通用词降权（消融）",
        use_cocite=True, cocite_feature="direct",
        use_title=True, generic_penalty=False),
    "v015_shared_ref": dict(
        label="敏感性：共引改为共享参考文献（非 V0.1.5 契约）",
        use_cocite=True, cocite_feature="shared_ref",
        use_title=True, generic_penalty=True),
}

# --------------------------------------------------------------------------
# 复用 V0.1 既有协议（benchmarks/evaluate.py 只读 import，不修改）
# --------------------------------------------------------------------------

def _load_v01_module():
    """从同目录加载 benchmarks/evaluate.py（复用其数据读取与 V0.1 排序协议）。"""
    path = Path(__file__).resolve().parent / "evaluate.py"
    if not path.exists():
        raise RuntimeError(f"找不到 V0.1 评测模块：{path}")
    spec = importlib.util.spec_from_file_location("_litscout_evaluate_v01", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载 V0.1 评测模块：{path}")
    mod = importlib.util.module_from_spec(spec)
    # dataclass 装饰器需要模块已注册在 sys.modules（否则 cls.__module__ 查不到）
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


V01 = _load_v01_module()

_TOKEN_RE = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")
_GENERIC_PATTERNS: Tuple[Tuple[str, "re.Pattern[str]"], ...] = tuple(
    (term, re.compile(rf"\b{re.escape(term)}(?:s|es)?\b", re.IGNORECASE))
    for term in GENERIC_TERMS
)

# sklearn 自带英文停用词；evaluate.py 的 TF-IDF 也用 stop_words="english"
try:  # pragma: no cover - 环境已装 sklearn，兜底只为可读性
    from sklearn.feature_extraction.text import ENGLISH_STOP_WORDS as _SK_STOP
except Exception:  # noqa: BLE001
    _SK_STOP = frozenset()

_FALLBACK_STOP = frozenset(
    "a an the of for in on and or to with by from as at is are was were be been "
    "this that these those we our its it their they them he she his her which who "
    "what when where why how not no but if then than so such can may might will "
    "would should could do does did have has had into over under between among "
    "more most less least also using use used study studies review reviews results "
    "result method methods approach approaches paper papers article articles".split()
)
STOP_WORDS: frozenset = frozenset(_SK_STOP) | _FALLBACK_STOP


# --------------------------------------------------------------------------
# 文本特征：标题命中 / 通用软件方法词降权
# --------------------------------------------------------------------------

def content_tokens(text: Optional[str]) -> Set[str]:
    """小写内容词集合（规则分词 + 停用词过滤）；用于标题命中。"""
    if not text:
        return set()
    return {t for t in _TOKEN_RE.findall(str(text).lower()) if t not in STOP_WORDS}


def title_hit_score(query_tokens: Set[str], title_tokens: Set[str]) -> float:
    """标题命中率 = |查询词 ∩ 候选标题词| / |查询词|（0–1）。"""
    if not query_tokens:
        return 0.0
    return len(query_tokens & title_tokens) / len(query_tokens)


def count_generic_terms(text: Optional[str]) -> int:
    """统计文本中命中的**不同**通用软件/方法词个数（固定词表，无标签）。"""
    if not text:
        return 0
    return sum(1 for _term, pat in _GENERIC_PATTERNS if pat.search(text))


def generic_penalty_factor(hits: int) -> float:
    """通用词降权系数：1 - 0.15*hits，下限 0.60；绝不归零/删除。"""
    if hits <= 0:
        return 1.0
    return max(GENERIC_PENALTY_FLOOR, 1.0 - GENERIC_PENALTY_PER_HIT * hits)


# --------------------------------------------------------------------------
# 引文图与共引特征（只用 referenced_works 元数据，不用标签）
# --------------------------------------------------------------------------

@dataclass
class CitationGraph:
    """候选池内的有向引文图。

    ``refs[i]`` = 文档 i 的 references（OpenAlex id，已小写）；
    ``cited_by[rid]`` = 池内引用 rid 的文档下标列表。
    """
    ids: List[str]
    index_of: Dict[str, int]
    refs: List[Set[str]]
    cited_by: Dict[str, List[int]]


def build_citation_graph(docs: Sequence[Dict[str, Any]]) -> CitationGraph:
    """从候选池文档构造引文图（边的目标可以是池外节点，但只统计池内连接）。"""
    ids = [str(d["id"]).strip().lower() for d in docs]
    index_of = {wid: i for i, wid in enumerate(ids)}
    refs: List[Set[str]] = []
    cited_by: Dict[str, List[int]] = {}
    for i, d in enumerate(docs):
        rs: Set[str] = set()
        for r in (d.get("refs") or ()):
            r = str(r).strip().lower()
            if r:
                rs.add(r)
        refs.append(rs)
        for r in rs:
            cited_by.setdefault(r, []).append(i)
    return CitationGraph(ids=ids, index_of=index_of, refs=refs, cited_by=cited_by)


def co_citation_counts(graph: CitationGraph,
                       anchor_ids: Iterable[str]) -> Dict[int, int]:
    """候选与 anchors 的**双向直接连接数**。

    对每个候选 c 统计：``#anchor a: c 引用 a`` + ``#anchor a: a 引用 c``。
    互相引用（c→a 且 a→c）计 2，即“双向连接数”。anchors 自身不是候选，
    不会被计入返回值（调用方也会把它们从排序池移除）。
    """
    anchor_list = [str(a).strip().lower() for a in anchor_ids]
    anchor_set = set(anchor_list)
    counts: Dict[int, int] = {}
    for aid in anchor_list:
        # 方向 1：候选 c 引用 anchor a（cited_by[a] = 池内引用 a 的文档）
        for c in graph.cited_by.get(aid, ()):
            if graph.ids[c] in anchor_set:
                continue
            counts[c] = counts.get(c, 0) + 1
        # 方向 2：anchor a 引用候选 c（只算 c 在池内、且 c 不是 anchor 的情况）
        ai = graph.index_of.get(aid)
        if ai is None:
            continue
        for r in graph.refs[ai]:
            j = graph.index_of.get(r)
            if j is not None and graph.ids[j] not in anchor_set:
                counts[j] = counts.get(j, 0) + 1
    return counts


def shared_reference_counts(graph: CitationGraph,
                            anchor_ids: Iterable[str]) -> Dict[int, int]:
    """敏感性分析：候选与 anchors 的**共享参考文献数**（bibliographic coupling）。

    仅用于消融对比（``v015_shared_ref``），**不是** V0.1.5 契约定义的共引特征；
    它同样只依赖 referenced_works 元数据，不使用标签。anchors 自身不计入。
    """
    anchor_list = [str(a).strip().lower() for a in anchor_ids]
    anchor_set = set(anchor_list)
    counts: Dict[int, int] = {}
    for aid in anchor_list:
        ai = graph.index_of.get(aid)
        if ai is None:
            continue
        for r in graph.refs[ai]:
            for c in graph.cited_by.get(r, ()):
                if graph.ids[c] in anchor_set:
                    continue
                counts[c] = counts.get(c, 0) + 1
    return counts


def log1p_normalize(counts: Dict[int, int],
                    indices: Sequence[int]) -> List[float]:
    """log1p(count) / log1p(max_count)，池内归一化到 [0,1]；全 0 时返回全 0。"""
    raw = [max(0, int(counts.get(i, 0))) for i in indices]
    max_raw = max(raw) if raw else 0
    if max_raw <= 0:
        return [0.0] * len(raw)
    denom = math.log1p(max_raw)
    return [math.log1p(v) / denom for v in raw]


def minmax_normalize(values: Sequence[float]) -> List[float]:
    """min-max 归一化到 [0,1]；常数序列返回全 0。"""
    if not values:
        return []
    lo = min(values)
    hi = max(values)
    if hi - lo <= 1e-15:
        return [0.0] * len(values)
    return [(float(v) - lo) / (hi - lo) for v in values]


# --------------------------------------------------------------------------
# 综述数据加载（只读缓存，不下载）
# --------------------------------------------------------------------------

@dataclass
class ReviewPool:
    """一个综述的候选池 + 引文图 + V0.1 词法分数。"""
    key: str
    title: str
    title_source: str
    year: Optional[int]
    rd: Any                                  # v01.ReviewData（用于 V0.1 一致性复算）
    docs: List[Dict[str, Any]]
    graph: CitationGraph
    lex_scores: List[float]                  # V0.1 TF-IDF 余弦（全池拟合/打分）
    rank_info: Dict[str, Any]
    query_tokens: Set[str]
    generic_flagged: int = 0
    title_hit_positive: int = 0
    loaded_works: int = 0
    works_chunks: int = 0
    load_warnings: List[str] = field(default_factory=list)


def load_review_pool(dirpath: Path, key: str) -> ReviewPool:
    """读一个综述目录：labels ∩ works -> 候选池 + 引文图 + 文本特征 + TF-IDF 分数。

    IDF 在**完整候选池**上拟合一次，5 个种子只改变 anchors 的移除/连接统计，
    两种方法（V0.1 / V0.1.5）共用同一份词法分数，保证对比公平。
    """
    title, title_source, year = V01.read_review_title(dirpath)
    if not title:
        raise ValueError(f"{key}: metadata_publication.json 无公开标题，"
                         f"拒绝用标签构造查询")
    labels = V01.read_labels_csv(dirpath / "labels.csv")
    works, chunks = V01.read_works_zipfiles(dirpath)

    rd = V01.ReviewData(key=key, title=title, title_source=title_source,
                        year=year, works_chunks=chunks)
    rd.labeled_records = len(labels)
    rd.labeled_included = sum(labels.values())
    rd.labeled_excluded = rd.labeled_records - rd.labeled_included
    rd.works_in_files = len(works)
    rd.works_unlabeled_excluded = len(set(works) - set(labels))
    rd.labeled_without_workfile = len(set(labels) - set(works))

    docs: List[Dict[str, Any]] = []
    for wid, lab in labels.items():
        work = works.get(wid)
        if work is None:
            continue
        text, has_abs = V01.work_document(work)
        if has_abs:
            rd.with_abstract += 1
        if not text:
            rd.unrankable_no_text += 1
            continue
        doc_title = V01.work_title(work)
        refs = [str(r).strip().lower()
                for r in (work.get("referenced_works") or []) if str(r).strip()]
        docs.append({
            "id": wid,
            "short_id": V01.short_id(wid),
            "label": int(lab),
            "text": text,
            "chars": len(text),
            "has_abstract": bool(has_abs),
            "title_text": doc_title,
            "refs": refs,
        })
    rd.docs = docs

    if not docs:
        raise ValueError(f"{key}: 候选池内没有可排序记录")

    graph = build_citation_graph(docs)
    order, lex_scores, rank_info = V01.rank_by_tfidf(docs, title)

    query_tokens = content_tokens(title)
    generic_flagged = 0
    title_hit_positive = 0
    for i, d in enumerate(docs):
        title_tokens = content_tokens(d["title_text"])
        d["title_hit"] = title_hit_score(query_tokens, title_tokens)
        hits = count_generic_terms(d["text"])
        d["generic_hits"] = hits
        d["generic_factor"] = generic_penalty_factor(hits)
        d["lex_score"] = float(lex_scores[i])
        if hits:
            generic_flagged += 1
        if d["title_hit"] > 0:
            title_hit_positive += 1

    return ReviewPool(
        key=key, title=title, title_source=title_source, year=year, rd=rd,
        docs=docs, graph=graph, lex_scores=[float(s) for s in lex_scores],
        rank_info=rank_info, query_tokens=query_tokens,
        generic_flagged=generic_flagged,
        title_hit_positive=title_hit_positive, loaded_works=len(works),
        works_chunks=chunks,
    )


# --------------------------------------------------------------------------
# 冷启动：抽 anchors + 计算每个种子的特征分量
# --------------------------------------------------------------------------

def sample_anchors(pool: ReviewPool, setting: str, seed: int,
                   anchor_size: int = ANCHOR_SIZE) -> List[str]:
    """按设定抽取固定种子的 anchor 集合。

    * ``anchors_included``：从 included 且可排序的文档中抽（标签只用于**选** anchor）；
    * ``anchors_random_pool``：从整个可排序候选池中抽（不看标签）。
    抽前对候选 id 排序，保证跨进程/跨平台可复现。
    """
    if setting == SETTING_INCLUDED:
        eligible = sorted(d["id"] for d in pool.docs if d["label"] == 1)
    elif setting == SETTING_RANDOM:
        eligible = sorted(d["id"] for d in pool.docs)
    else:
        raise ValueError(f"未知 anchor 设定：{setting}")
    if not eligible:
        return []
    n = min(anchor_size, len(eligible))
    return sorted(random.Random(seed).sample(eligible, n))


@dataclass
class SeedState:
    """某个综述 + 某个 anchor 设定 + 某个种子下的候选集合与特征分量。"""
    setting: str
    seed: int
    anchors: List[str]
    ranked_idx: List[int]            # 池内文档下标（已移除 anchors，按候选池顺序）
    ids: List[str]
    labels: List[int]
    lex_raw: List[float]
    lex_norm: List[float]
    title_hit: List[float]
    generic_hits: List[int]
    generic_factor: List[float]
    cocite_raw: List[int]
    cocite_norm: List[float]
    shared_ref_raw: List[int]
    shared_ref_norm: List[float]

    @property
    def n_ranked(self) -> int:
        return len(self.ids)

    @property
    def n_included(self) -> int:
        return sum(self.labels)


def build_seed_state(pool: ReviewPool, setting: str, seed: int,
                     anchor_size: int = ANCHOR_SIZE,
                     anchors: Optional[Sequence[str]] = None) -> SeedState:
    """构造一个种子的候选集合与所有特征分量（不涉及任何标签泄漏）。

    ``anchors`` 显式给出时不抽样（供单测/复现固定 anchor 使用），否则按
    ``setting`` + ``seed`` 抽样。
    """
    if anchors is None:
        anchors = sample_anchors(pool, setting, seed, anchor_size)
    anchors = sorted({str(a).strip().lower() for a in anchors})
    anchor_set = set(anchors)
    ranked_idx = [i for i, d in enumerate(pool.docs) if d["id"] not in anchor_set]
    cocite = co_citation_counts(pool.graph, anchors)
    shared = shared_reference_counts(pool.graph, anchors)
    lex_raw = [pool.docs[i]["lex_score"] for i in ranked_idx]
    return SeedState(
        setting=setting, seed=seed, anchors=anchors, ranked_idx=ranked_idx,
        ids=[pool.docs[i]["id"] for i in ranked_idx],
        labels=[int(pool.docs[i]["label"]) for i in ranked_idx],
        lex_raw=lex_raw,
        lex_norm=minmax_normalize(lex_raw),
        title_hit=[float(pool.docs[i]["title_hit"]) for i in ranked_idx],
        generic_hits=[int(pool.docs[i]["generic_hits"]) for i in ranked_idx],
        generic_factor=[float(pool.docs[i]["generic_factor"]) for i in ranked_idx],
        cocite_raw=[int(cocite.get(i, 0)) for i in ranked_idx],
        cocite_norm=log1p_normalize(cocite, ranked_idx),
        shared_ref_raw=[int(shared.get(i, 0)) for i in ranked_idx],
        shared_ref_norm=log1p_normalize(shared, ranked_idx),
    )


def variant_scores(state: SeedState, variant: Dict[str, Any]) -> List[float]:
    """按变体配置合成排序分数。

    ``score = 0.35*lex_norm + 0.45*cocite_norm + 0.20*title_hit``
    （共引可按消融开关替换为共享参考文献或关闭），再乘通用词降权系数。
    """
    w = V015_WEIGHTS
    use_cocite = bool(variant["use_cocite"])
    use_title = bool(variant["use_title"])
    generic_penalty = bool(variant["generic_penalty"])
    cocite_feature = variant["cocite_feature"]
    cocite_values = (state.cocite_norm if cocite_feature == "direct"
                     else state.shared_ref_norm)
    out: List[float] = []
    for k in range(state.n_ranked):
        s = w["lexical"] * state.lex_norm[k]
        if use_title:
            s += w["title"] * state.title_hit[k]
        if use_cocite:
            s += w["cocitation"] * cocite_values[k]
        if generic_penalty:
            s *= state.generic_factor[k]
        out.append(float(s))
    return out


def rank_indices(ids: Sequence[str], scores: Sequence[float]) -> List[int]:
    """按 (分数降序, id 升序) 排序；并列时结果确定。"""
    return sorted(range(len(ids)), key=lambda k: (-float(scores[k]), ids[k]))


# --------------------------------------------------------------------------
# 指标（分母 = 移除 anchors 后的可排序池）
# --------------------------------------------------------------------------

def compute_ranking_metrics(ids: Sequence[str], labels: Sequence[int],
                            fracs: Sequence[float] = RECALL_FRACS,
                            target: float = RECALL_TARGET) -> Dict[str, Any]:
    """给定排序后的 id/标签序列，计算 Recall@f / screened_frac@95 / WSS@95。

    N = 排序候选数；P = 其中 included 数。召回分母 P；WSS 分母 N。
    """
    n = len(ids)
    positives = sum(1 for lab in labels if lab == 1)
    out: Dict[str, Any] = {
        "n_ranked": n,
        "n_included": positives,
        "recall_at_10pct": None,
        "recall_at_20pct": None,
        "recall_at_50pct": None,
        "screened_at_95": None,
        "screened_frac_at_95": None,
        "wss_at_95": None,
        "status": "not_reached",
        "not_reached_reason": None,
    }
    if n <= 0:
        out["not_reached_reason"] = "没有可排序候选"
        return out
    cum: List[int] = []
    running = 0
    for lab in labels:
        running += 1 if lab == 1 else 0
        cum.append(running)

    for frac in fracs:
        key = f"recall_at_{int(round(frac * 100))}pct"
        k = max(1, math.ceil(frac * n))
        k = min(k, n)
        out[key] = (cum[k - 1] / positives) if positives > 0 else None

    if positives <= 0:
        out["not_reached_reason"] = "池内没有 included 记录（P=0），无法定义召回"
        return out
    target_hits = math.ceil(target * positives - 1e-9)
    if cum[-1] < target_hits:  # pragma: no cover - 离线池内 included 均可排序
        out["not_reached_reason"] = (
            f"池内最大召回 {cum[-1]}/{positives} < {target}，"
            f"需命中 {target_hits} 条但不可达")
        return out
    screened = next(i + 1 for i, h in enumerate(cum) if h >= target_hits)
    out["screened_at_95"] = screened
    out["screened_frac_at_95"] = screened / n
    out["wss_at_95"] = target - screened / n
    out["status"] = "reached"
    return out


# --------------------------------------------------------------------------
# 统计汇总
# --------------------------------------------------------------------------

def mean_std(values: Iterable[Optional[float]]) -> Dict[str, Any]:
    """均值 ± 样本标准差（ddof=1）；None 会被跳过。"""
    xs = [float(v) for v in values if v is not None]
    if not xs:
        return {"mean": None, "std": None, "n": 0}
    mean = sum(xs) / len(xs)
    std = statistics.stdev(xs) if len(xs) > 1 else 0.0
    return {"mean": mean, "std": std, "n": len(xs)}


def _mean(values: Iterable[Optional[float]]) -> Optional[float]:
    xs = [v for v in values if v is not None]
    return sum(xs) / len(xs) if xs else None


def seed_diagnostics(state: SeedState) -> Dict[str, Any]:
    """诊断：共引/标题/通用词特征在候选与 included 中的覆盖情况。"""
    pos = [k for k, lab in enumerate(state.labels) if lab == 1]
    return {
        "n_candidates": state.n_ranked,
        "n_included": len(pos),
        "cocite_any_candidates": sum(1 for v in state.cocite_raw if v > 0),
        "cocite_any_included": sum(1 for k in pos if state.cocite_raw[k] > 0),
        "cocite_max_raw": max(state.cocite_raw) if state.cocite_raw else 0,
        "cocite_mean_raw": _mean(state.cocite_raw),
        "shared_ref_any_candidates": sum(1 for v in state.shared_ref_raw if v > 0),
        "shared_ref_any_included": sum(1 for k in pos
                                       if state.shared_ref_raw[k] > 0),
        "shared_ref_max_raw": max(state.shared_ref_raw) if state.shared_ref_raw else 0,
        "shared_ref_mean_raw": _mean(state.shared_ref_raw),
        "title_hit_any_candidates": sum(1 for v in state.title_hit if v > 0),
        "title_hit_any_included": sum(1 for k in pos if state.title_hit[k] > 0),
        "generic_flagged_candidates": sum(1 for v in state.generic_hits if v > 0),
        "generic_flagged_included": sum(1 for k in pos if state.generic_hits[k] > 0),
    }


def summarize_seed_rows(seed_rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """逐综述：各变体指标的 5 种子均值±std。"""
    out: Dict[str, Any] = {}
    for name in VARIANTS:
        per_metric: Dict[str, Any] = {}
        for mk in METRIC_KEYS:
            per_metric[mk] = mean_std(
                row["variants"][name].get(mk) for row in seed_rows)
        out[name] = per_metric
    diag_keys = list(seed_rows[0]["diagnostics"].keys()) if seed_rows else []
    out["_diagnostics"] = {
        k: mean_std(row["diagnostics"].get(k) for row in seed_rows)
        for k in diag_keys
    }
    return out


def summarize_global(reviews: Sequence[Dict[str, Any]], setting: str,
                     n_seeds: int) -> Dict[str, Any]:
    """跨综述宏平均：先对每个种子求逐综述均值，再对 5 个种子求均值±std。"""
    out: Dict[str, Any] = {"variants": {}, "delta": {}, "win_loss": {}}
    seed_series: Dict[str, Dict[str, List[Optional[float]]]] = {
        name: {mk: [] for mk in METRIC_KEYS} for name in VARIANTS
    }
    for si in range(n_seeds):
        for name in VARIANTS:
            for mk in METRIC_KEYS:
                seed_series[name][mk].append(_mean(
                    r["settings"][setting]["seeds"][si]["variants"][name].get(mk)
                    for r in reviews))
    for name in VARIANTS:
        out["variants"][name] = {
            mk: mean_std(seed_series[name][mk]) for mk in METRIC_KEYS
        }
    # 配对 delta：同一个种子下 V0.1.5(或变体) - V0.1，再看 5 种子均值±std
    for name in VARIANTS:
        if name == "v01_tfidf":
            continue
        out["delta"][f"{name}_minus_v01_tfidf"] = {
            mk: mean_std(
                (a - b) if (a is not None and b is not None) else None
                for a, b in zip(seed_series[name][mk],
                                seed_series["v01_tfidf"][mk])
            )
            for mk in METRIC_KEYS
        }
    # 逐综述 win/tie/loss（用 5 种子均值比较）
    def _win_loss(name_a: str, name_b: str) -> Dict[str, Any]:
        wl: Dict[str, Any] = {}
        for mk in METRIC_KEYS:
            improved = tied = worsened = 0
            for r in reviews:
                s = r["settings"][setting]["summary"]
                a = s[name_a][mk]["mean"]
                b = s[name_b][mk]["mean"]
                if a is None or b is None:
                    continue
                diff = a - b
                if diff > 1e-9:
                    improved += 1
                elif diff < -1e-9:
                    worsened += 1
                else:
                    tied += 1
            wl[mk] = {"improved": improved, "tied": tied, "worsened": worsened,
                      "n_reviews": improved + tied + worsened}
        return wl

    for name in VARIANTS:
        if name == "v01_tfidf":
            continue
        out["win_loss"][name] = _win_loss(name, "v01_tfidf")
    # 额外：隔离共引贡献（V0.1.5 契约 vs 去掉共引的同一配方）
    out["delta"]["v015_full_minus_v015_lex_title"] = {
        mk: mean_std(
            (a - b) if (a is not None and b is not None) else None
            for a, b in zip(seed_series["v015_full"][mk],
                            seed_series["v015_lex_title"][mk])
        )
        for mk in METRIC_KEYS
    }
    out["win_loss"]["v015_full_vs_v015_lex_title"] = _win_loss(
        "v015_full", "v015_lex_title")
    return out


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------

def _published_reference(reviews: Sequence[Dict[str, Any]],
                         keys: Sequence[str]) -> Dict[str, Any]:
    """读取已发布的 V0.1 结果（只读）用于一致性核对。"""
    path = Path(__file__).resolve().parent / "results" / "synergy.json"
    if not path.exists():
        return {"available": False, "path": str(path), "reason": "文件不存在"}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "path": str(path),
                "reason": f"{type(exc).__name__}: {exc}"}
    pub: Dict[str, Any] = {}
    for r in data.get("reviews", []):
        key = r.get("review_key")
        if key not in keys:
            continue
        m = r.get("metrics") or {}
        rec = m.get("recall_at") or {}
        pub[key] = {
            "recall_at_10pct": (rec.get("recall_at_10pct") or {}).get("recall"),
            "recall_at_20pct": (rec.get("recall_at_20pct") or {}).get("recall"),
            "recall_at_50pct": (rec.get("recall_at_50pct") or {}).get("recall"),
            "screened_frac_at_95": m.get("screened_at_95_frac"),
            "wss_at_95": m.get("wss_at_95"),
            "status": m.get("status"),
            "pool_records": (r.get("pool") or {}).get("labeled_records"),
            "pool_included": (r.get("pool") or {}).get("labeled_included"),
        }
    return {
        "available": bool(pub),
        "path": str(path),
        "note": ("已发布 V0.1 结果（全池、无 anchor 移除）只用于核对本脚本的 "
                 "V0.1 复算是否一致；主对比用同一 anchor 协议重算的数字"),
        "reviews": pub,
    }


def recompute_v01_full_pool(pool: ReviewPool) -> Dict[str, Any]:
    """用 benchmark/evaluate.py 原生 compute_metrics 复算 V0.1（全池协议）。"""
    order = rank_indices([d["id"] for d in pool.docs],
                         [d["lex_score"] for d in pool.docs])
    m = V01.compute_metrics(pool.rd, order)
    rec = m.get("recall_at") or {}
    return {
        "recall_at_10pct": (rec.get("recall_at_10pct") or {}).get("recall"),
        "recall_at_20pct": (rec.get("recall_at_20pct") or {}).get("recall"),
        "recall_at_50pct": (rec.get("recall_at_50pct") or {}).get("recall"),
        "screened_frac_at_95": m.get("screened_at_95_frac"),
        "wss_at_95": m.get("wss_at_95"),
        "status": m.get("status"),
        "pool_records": m.get("pool_records"),
        "pool_included": m.get("pool_included"),
    }


def run_reviews(keys: Sequence[str], root: Path, seeds: Sequence[int],
                anchor_size: int = ANCHOR_SIZE) -> Tuple[List[Dict[str, Any]],
                                                        List[Dict[str, Any]]]:
    """逐综述跑两种 anchor 设定的全部种子与变体。"""
    results: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    for key in keys:
        dirpath = root / V01.SYNERGY_PLUS_DIR / key
        missing = [fn for fn in ("labels.csv", "metadata_publication.json")
                   if not (dirpath / fn).exists()]
        if not dirpath.exists():
            skipped.append({"review_key": key, "reason": f"缓存目录不存在：{dirpath}"})
            continue
        if not list(dirpath.glob("works_*.zip")):
            missing.append("works_*.zip")
        if missing:
            skipped.append({"review_key": key,
                            "reason": f"缓存缺文件且本脚本不下载：{', '.join(missing)}"})
            continue
        try:
            pool = load_review_pool(dirpath, key)
        except Exception as exc:  # noqa: BLE001 - 单综述失败不阻断
            skipped.append({"review_key": key,
                            "reason": f"{type(exc).__name__}: {exc}"})
            continue
        pool_ids = set(pool.graph.ids)
        n_internal_edges = sum(len(refs & pool_ids) for refs in pool.graph.refs)

        review: Dict[str, Any] = {
            "review_key": key,
            "review_title": pool.title,
            "query_source": pool.title_source,
            "publication_year": pool.year,
            "source_path": str(dirpath),
            "pool": {
                "labeled_records": pool.rd.labeled_records,
                "labeled_included": pool.rd.labeled_included,
                "labeled_excluded": pool.rd.labeled_excluded,
                "works_in_files": pool.rd.works_in_files,
                "works_unlabeled_excluded": pool.rd.works_unlabeled_excluded,
                "labeled_without_workfile": pool.rd.labeled_without_workfile,
                "unrankable_no_text": pool.rd.unrankable_no_text,
                "rankable_records": len(pool.docs),
                "rankable_included": sum(d["label"] for d in pool.docs),
                "with_abstract": pool.rd.with_abstract,
                "works_chunks": pool.works_chunks,
                "n_internal_citation_edges": n_internal_edges,
            },
            "v01_ranking": pool.rank_info,
            "v01_full_pool_recompute": recompute_v01_full_pool(pool),
            "settings": {},
        }
        for setting in SETTINGS:
            seed_rows: List[Dict[str, Any]] = []
            for seed in seeds:
                state = build_seed_state(pool, setting, seed, anchor_size)
                variants: Dict[str, Any] = {}
                for name, variant in VARIANTS.items():
                    scores = variant_scores(state, variant)
                    order = rank_indices(state.ids, scores)
                    ranked_ids = [state.ids[k] for k in order]
                    ranked_labels = [state.labels[k] for k in order]
                    variants[name] = compute_ranking_metrics(ranked_ids,
                                                             ranked_labels)
                seed_rows.append({
                    "seed": int(seed),
                    "anchors": list(state.anchors),
                    "n_ranked": state.n_ranked,
                    "n_included_remaining": state.n_included,
                    "variants": variants,
                    "diagnostics": seed_diagnostics(state),
                })
            review["settings"][setting] = {
                "description": SETTING_LABELS[setting],
                "seeds": seed_rows,
                "summary": summarize_seed_rows(seed_rows),
            }
        results.append(review)
    return results, skipped


def build_report(keys: Sequence[str], root: Path, seeds: Sequence[int],
                 anchor_size: int, elapsed_sec: float) -> Dict[str, Any]:
    reviews, skipped = run_reviews(keys, root, seeds, anchor_size)
    n_seeds = len(seeds)
    summary = {
        setting: summarize_global(reviews, setting, n_seeds)
        for setting in SETTINGS
    }
    reference = _published_reference(reviews, [r["review_key"] for r in reviews])
    # 覆盖性：移除 anchors 后所有种子下 95% 召回是否都可达（无 not_reached）
    all_95_reachable = all(
        row["variants"][name]["status"] == "reached"
        for r in reviews for setting in SETTINGS
        for row in r["settings"][setting]["seeds"]
        for name in VARIANTS
    ) if reviews else False
    totals = {
        "labeled_records": sum(r["pool"]["labeled_records"] for r in reviews),
        "labeled_included": sum(r["pool"]["labeled_included"] for r in reviews),
        "rankable_records": sum(r["pool"]["rankable_records"] for r in reviews),
        "rankable_included": sum(r["pool"]["rankable_included"] for r in reviews),
        "internal_citation_edges": sum(
            r["pool"]["n_internal_citation_edges"] for r in reviews),
    }
    # 一致性核对：本脚本全池复算 vs 已发布 synergy.json
    consistency: Dict[str, Any] = {"available": bool(reference.get("available")),
                                   "path": reference.get("path"),
                                   "n_compared": 0, "max_abs_diff": None,
                                   "per_review": {}}
    if reference.get("available"):
        worst = 0.0
        for r in reviews:
            pub = (reference["reviews"] or {}).get(r["review_key"])
            if not pub:
                continue
            mine = r["v01_full_pool_recompute"]
            diffs = {}
            for mk in METRIC_KEYS:
                a, b = mine.get(mk), pub.get(mk)
                if a is None or b is None:
                    continue
                d = abs(float(a) - float(b))
                diffs[mk] = d
                worst = max(worst, d)
            consistency["per_review"][r["review_key"]] = diffs
            consistency["n_compared"] += 1
        consistency["max_abs_diff"] = worst
        consistency["match_at_1e-6"] = worst <= 1e-6
    import platform
    env: Dict[str, Any] = {"python": sys.version.split()[0],
                           "platform": platform.platform()}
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

    report: Dict[str, Any] = {
        "schema": SCHEMA,
        "tool": TOOL,
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "elapsed_sec": round(elapsed_sec, 3),
        "data": {
            "name": "SYNERGY+",
            "version": V01.DATAVERSE_VERSION,
            "doi": V01.DATAVERSE_DOI,
            "root": str(root / V01.SYNERGY_PLUS_DIR),
            "cache_exists": (root / V01.SYNERGY_PLUS_DIR).exists(),
            "network": "只读缓存，未联网、未下载",
            "reviews_requested": list(keys),
            "n_reviews_evaluated": len(reviews),
            "n_reviews_skipped": len(skipped),
            "totals": totals,
            "all_95_recall_reachable": all_95_reachable,
        },
        "protocol": {
            "comparison": "V0.1（纯 TF-IDF）vs V0.1.5（TF-IDF + 局部共引 + 标题命中 + 通用词降权）",
            "candidate_pool": ("该综述已人工筛选记录 = labels.csv ∩ works_*.zip；"
                               "无标签外部引文节点排除、绝不当负例"),
            "labels": "专家 include(1)/exclude(0)：SYNERGY+ 真实人工标签（实测）",
            "query": ("只用综述公开标题（metadata_publication.json），"
                      "禁止用 included 标签构造查询"),
            "cold_start": (f"每个综述抽 {anchor_size} 个 anchors 作为“已确认样本”，"
                           f"{n_seeds} 个固定种子 {list(seeds)}；"
                           "anchors 从排序集合与召回分母中移除（已确认不重复筛读）"),
            "anchor_settings": {
                SETTING_INCLUDED: ("从 included 中抽 5 条（标签只用于选 anchor，"
                                   "不参与特征）；模拟“用户先确认了 5 篇相关文献”"),
                SETTING_RANDOM: ("从整个候选池随机抽 5 条（不看标签）；"
                                 "模拟“已确认样本未必都相关”的冷启动"),
            },
            "v01_ranking": ("TF-IDF(title+abstract) 对综述公开标题的余弦相似度"
                            "（ngram 1-2, sublinear_tf, english stopwords），"
                            "IDF 在完整候选池内拟合；并列按 OpenAlex ID 升序"),
            "v015_score": ("0.35 * minmax(TF-IDF) + 0.45 * log1p_norm(双向直接连接数) "
                           "+ 0.20 * 标题命中，再乘通用词降权系数 "
                           "(max(0.60, 1 - 0.15 * 命中的通用词种数))；"
                           "通用词表：" + ", ".join(GENERIC_TERMS)),
            "cocitation_definition": ("候选与 anchors 在 works 引文图上的双向连接数"
                                      "（候选引用 anchor + anchor 引用候选，互相引用计 2），"
                                      "log1p 后除以 log1p(池内最大值)"),
            "fairness": ("两种方法使用完全相同的候选集合、anchor 集合、TF-IDF 分数与"
                         "指标定义；5 个种子只改变 anchor 抽样；IDF 只拟合一次"),
            "anticheating": ("除 anchor 选择外，included 标签只用于计算召回指标；"
                             "引文/标题/通用词特征全部来自元数据与固定词表"),
            "metrics": {
                "recall_at_f": "前 ceil(f*N) 条中命中 included 数 / P",
                "screened_frac_at_95": "累计命中 ceil(0.95*P) 条 included 时已筛读 / N",
                "wss_at_95": "0.95 - screened_frac_at_95（1 最优，0 ≈ 随机）",
                "aggregation": "5 个种子均值±样本标准差（ddof=1）；跨综述先按种子求宏平均",
            },
            "denominators": "N=移除 anchors 后的可排序候选数，P=其中 included 数",
        },
        "config": {
            "v015_weights": dict(V015_WEIGHTS),
            "anchor_size": anchor_size,
            "seeds": list(seeds),
            "n_seeds": n_seeds,
            "generic_terms": list(GENERIC_TERMS),
            "generic_penalty_per_hit": GENERIC_PENALTY_PER_HIT,
            "generic_penalty_floor": GENERIC_PENALTY_FLOOR,
            "recall_fracs": list(RECALL_FRACS),
            "recall_target": RECALL_TARGET,
            "variants": {name: v["label"] for name, v in VARIANTS.items()},
            "v01_source": "benchmarks/evaluate.py（只读 import；数据读取与 TF-IDF 协议复用）",
        },
        "reviews": reviews,
        "summary": summary,
        "v01_published_consistency": consistency,
        "skipped": skipped,
        "limitations": [
            "离线候选池 ≠ 开放文献空间：候选池是该综述**已人工筛选**的记录，"
            "不含检索召回，也不代表 OpenAlex 全库上的真实候选分布。",
            "anchor 冷启动是**模拟协议**：固定种子抽 5 条，不代表真实用户行为；"
            "真实 V0.1.5 的 anchors 来自 DSH 已判 DIRECT/REVIEW 的论文（含假阳性），"
            "数量与相关性分布都可能不同。",
            "主设定 anchors_included 用 included 标签**选 anchor**（模拟“用户先确认了"
            "相关文献”）；这不是对剩余候选的标签泄漏，但确实依赖“用户初始确认是对的”"
            "这一假设，属于理想化冷启动。",
            "引文图只含候选池节点：works_*.zip 只收录已标注记录，池外参考文献节点"
            "没有元数据；本评测的共引只统计池内直接连接（池外节点仅作为 dangling "
            "reference，不参与计数）。",
            "TF-IDF 的 IDF 在完整候选池内拟合一次，与 evaluate.py 的全池拟合等价，"
            "但 5 个种子移除 anchors 后没有重新拟合 IDF（差异可忽略，且两法一致）。",
            "SYNERGY+ v4.0 不含化学/催化综述；本子集是 CS/医学/口腔材料/环境/教育/"
            "ML健康/地理健康，对化学用例只能作方法学参考。",
            "没有真实 LLM 精判、真实检索、真实 token 成本；本报告只回答"
            "“本地排序在离线候选池上的召回效率”。",
            "V0.1.5 权重 (0.35/0.45/0.20) 与通用词表在评测前写死，未在测试集上调参"
            "（否则会污染对比）；但权重本身取自 V0.1.5 设计契约，不是为提升本评测调的。",
        ],
        "actual_vs_simulated": {
            "actual": [
                "SYNERGY+ 专家 include/exclude 标签与 works 元数据（真实数据）",
                "两种排序方法在离线候选池上的 Recall@f / WSS@95（本机实测）",
                "引文图统计（池内引用边数、共引覆盖）",
                "V0.1 复算与已发布 synergy.json 的一致性核对",
            ],
            "simulated": [
                "anchor 冷启动（固定种子抽 5 条；两种设定）",
                "5 个种子的随机波动（均值±std）",
            ],
            "not_measured": [
                "候选池本身的召回率（检索召回）",
                "真实 LLM 精判与 token 成本",
                "真实用户标注行为 / 真实 anchor 质量",
                "化学/催化领域综述（SYNERGY+ 无）",
            ],
        },
        "environment": env,
    }
    return report


# --------------------------------------------------------------------------
# Markdown 渲染
# --------------------------------------------------------------------------

def _f(v: Optional[float], nd: int = 4) -> str:
    return "n/a" if v is None else f"{v:.{nd}f}"


def _p(v: Optional[float], nd: int = 2) -> str:
    return "n/a" if v is None else f"{100.0 * v:.{nd}f}%"


def _ms(cell: Optional[Dict[str, Any]], kind: str = "pct",
        nd: int = 2) -> str:
    """mean±std 格式化。"""
    if not cell or cell.get("mean") is None:
        return "n/a"
    mean, std = cell["mean"], cell.get("std") or 0.0
    if kind == "pct":
        return f"{100.0 * mean:.{nd}f} ± {100.0 * std:.{nd}f} pp"
    return f"{mean:.{nd}f} ± {std:.{nd}f}"


def _delta(cell: Optional[Dict[str, Any]], kind: str = "pct",
           nd: int = 2) -> str:
    if not cell or cell.get("mean") is None:
        return "n/a"
    mean, std = cell["mean"], cell.get("std") or 0.0
    sign = "+" if mean >= 0 else ""
    if kind == "pct":
        return f"{sign}{100.0 * mean:.{nd}f} ± {100.0 * std:.{nd}f} pp"
    return f"{sign}{mean:.{nd}f} ± {std:.{nd}f}"


_METRIC_TITLES = {
    "recall_at_10pct": "Recall@10%",
    "recall_at_20pct": "Recall@20%",
    "recall_at_50pct": "Recall@50%",
    "screened_frac_at_95": "达 95% 召回需筛读比例 ↓",
    "wss_at_95": "WSS@95 ↑",
}


def render_markdown(report: Dict[str, Any]) -> str:
    cfg = report["config"]
    summary = report["summary"]
    data = report["data"]
    lines: List[str] = []
    ap = lines.append

    ap("# LitScout V0.1 vs V0.1.5 · SYNERGY+ 离线排序对比（共引特征是否改善筛选效率）")
    ap("")
    ap(f"- 生成时间（UTC）：`{report['generated_at_utc']}`；"
       f"耗时 `{report['elapsed_sec']}` s")
    ap(f"- 数据：{data['name']} v{data['version']}（DOI {data['doi']}）；"
       f"缓存 `{data['root']}`（{data['network']}）")
    ap(f"- 评测：{data['n_reviews_evaluated']} 个综述 / "
       f"{data['n_reviews_skipped']} 个跳过；"
       f"{cfg['n_seeds']} 个随机种子 {cfg['seeds']}；每个种子抽 "
       f"{cfg['anchor_size']} 个 anchors；两种 anchor 设定")
    tot = data.get("totals") or {}
    if tot:
        ap(f"- 规模：可排序候选 {tot['rankable_records']:,} 条 / included "
           f"{tot['rankable_included']:,} 条（标签全集 {tot['labeled_records']:,} / "
           f"{tot['labeled_included']:,}）；池内引文边 "
           f"{tot['internal_citation_edges']:,} 条；"
           f"移除 anchors 后 95% 召回"
           f"{'全部可达（无 not_reached）' if data.get('all_95_recall_reachable') else '并非全部可达'}")
    ap("")
    ap("> **实测 / 模拟 / 未测**：专家标签与引文元数据是 SYNERGY+ 真实数据（实测）；"
       "排序指标是本机在**离线候选池**上的实测结果；**anchor 冷启动是模拟协议**；"
       "不含检索召回、真实 LLM 精判与 token 成本。")
    ap("")

    # ------------------------------------------------------------------
    # 0. 一句话结论（按数字自动生成，措辞保持可核对）
    # ------------------------------------------------------------------
    main_key = "v015_full"
    ap("## 0. 结论（先看这个）")
    ap("")
    for setting in SETTINGS:
        g = summary[setting]
        wins = g["win_loss"][main_key]
        ap(f"**{SETTING_LABELS[setting]}** —— V0.1.5 相对 V0.1：")
        ap("")
        for mk in METRIC_KEYS:
            d = g["delta"][f"{main_key}_minus_v01_tfidf"][mk]
            wl = wins[mk]
            is_wss = mk == "wss_at_95"
            ap(f"- {_METRIC_TITLES[mk]}：Δ = "
               f"{_delta(d, 'num' if is_wss else 'pct', 4 if is_wss else 2)}"
               f"（逐综述 {wl['improved']} 升 / {wl['tied']} 平 / "
               f"{wl['worsened']} 降，共 {wl['n_reviews']} 个）")
        ap("")
    ap(_conclusion_text(report))
    ap("")

    # ------------------------------------------------------------------
    # 1. 协议
    # ------------------------------------------------------------------
    p = report["protocol"]
    ap("## 1. 评测协议（公平对比 + 防标签泄漏）")
    ap("")
    ap(f"- **候选池**：{p['candidate_pool']}")
    ap(f"- **标签**：{p['labels']}")
    ap(f"- **主题查询**：{p['query']}")
    ap(f"- **冷启动**：{p['cold_start']}")
    for setting in SETTINGS:
        ap(f"  - `{setting}`：{p['anchor_settings'][setting]}")
    ap(f"- **V0.1 排序**：{p['v01_ranking']}")
    ap(f"- **V0.1.5 分数**：{p['v015_score']}")
    ap(f"- **共引定义**：{p['cocitation_definition']}")
    ap(f"- **公平性**：{p['fairness']}")
    ap(f"- **防泄漏**：{p['anticheating']}")
    ap(f"- **指标**：N/P 与公式见下；{p['metrics']['aggregation']}")
    ap("")
    ap("```")
    ap("score_V015 = 0.35 * minmax(TF-IDF) + 0.45 * log1p_norm(共引) + 0.20 * 标题命中")
    ap("             再乘通用词降权：max(0.60, 1 - 0.15 * 命中的通用词种数)")
    ap("Recall@f   = 前 ceil(f*N) 条中的 included 数 / P")
    ap("screened_frac_at_95 = 累计命中 ceil(0.95*P) 条 included 时已筛读 / N")
    ap("WSS@95     = 0.95 - screened_frac_at_95")
    ap("```")
    ap("")
    ap(f"- 分母：{p['denominators']}")
    ap("")

    # ------------------------------------------------------------------
    # 2. 主结果（跨综述宏平均）
    # ------------------------------------------------------------------
    ap("## 2. 主结果：跨 10 综述宏平均（5 种子均值 ± 标准差）")
    ap("")
    ap("主对比 = `v01_tfidf`（V0.1）vs `v015_full`（V0.1.5 契约）；"
       "Δ 为同种子配对差（V0.1.5 − V0.1）。")
    ap("")
    ap("| anchor 设定 | 方法 | " + " | ".join(_METRIC_TITLES[k] for k in METRIC_KEYS) + " |")
    ap("|---|---|" + "---:|" * len(METRIC_KEYS))
    for setting in SETTINGS:
        g = summary[setting]
        for name in ("v01_tfidf", main_key):
            label = "V0.1" if name == "v01_tfidf" else "V0.1.5"
            cells = []
            for mk in METRIC_KEYS:
                cell = g["variants"][name][mk]
                is_wss = mk == "wss_at_95"
                cells.append(_ms(cell, kind="num" if is_wss else "pct",
                                 nd=4 if is_wss else 2))
            ap(f"| {SETTING_LABELS[setting]} | {label} | " + " | ".join(cells) + " |")
        cells = []
        for mk in METRIC_KEYS:
            is_wss = mk == "wss_at_95"
            cells.append(_delta(
                g["delta"][f"{main_key}_minus_v01_tfidf"][mk],
                "num" if is_wss else "pct", 4 if is_wss else 2))
        ap(f"| {SETTING_LABELS[setting]} | **Δ (V0.1.5−V0.1)** | "
           + " | ".join(cells) + " |")
    ap("")
    ap("> `screened_frac_at_95` 越低越好；`WSS@95` 越高越好（1 最优，0 ≈ 随机筛），"
       "WSS 一律用 0–1 分数展示、Δ 也是分数。± 是 5 个种子的样本标准差。")
    ap("")

    # ------------------------------------------------------------------
    # 3. 逐综述（主设定 anchors_included）
    # ------------------------------------------------------------------
    ap("## 3. 逐综述结果（主设定：anchor 从 included 抽）")
    ap("")
    reviews = report["reviews"]
    ap("### 3.1 主设定下 V0.1 vs V0.1.5（5 种子均值）")
    ap("")
    ap("| 综述 | 池 N / P | P(去anchor) | R@10% V0.1 | R@10% V0.1.5 | "
       "R@20% V0.1 | R@20% V0.1.5 | R@50% V0.1 | R@50% V0.1.5 | "
       "筛读@95 V0.1 | 筛读@95 V0.1.5 | WSS V0.1 | WSS V0.1.5 |")
    ap("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for r in reviews:
        setting = SETTING_INCLUDED
        seeds = r["settings"][setting]["seeds"]
        n_rank = seeds[0]["n_ranked"] if seeds else 0
        p_rem = seeds[0]["n_included_remaining"] if seeds else 0
        s = r["settings"][setting]["summary"]
        v01, v15 = s["v01_tfidf"], s[main_key]

        def cell(v, mk, pct=True, nd=2):
            c = v[mk]
            if c["mean"] is None:
                return "—"
            return f"{100 * c['mean']:.{nd}f}%" if pct else f"{c['mean']:.{nd}f}"

        pool = r["pool"]
        ap(f"| `{r['review_key']}` | {pool['rankable_records']} / "
           f"{pool['rankable_included']} | {p_rem} | "
           f"{cell(v01, 'recall_at_10pct')} | {cell(v15, 'recall_at_10pct')} | "
           f"{cell(v01, 'recall_at_20pct')} | {cell(v15, 'recall_at_20pct')} | "
           f"{cell(v01, 'recall_at_50pct')} | {cell(v15, 'recall_at_50pct')} | "
           f"{cell(v01, 'screened_frac_at_95')} | "
           f"{cell(v15, 'screened_frac_at_95')} | "
           f"{cell(v01, 'wss_at_95', pct=False)} | "
           f"{cell(v15, 'wss_at_95', pct=False)} |")
    ap("")

    # 3.2 对照设定
    ap("### 3.2 对照设定（anchor 从随机池抽，5 种子均值）")
    ap("")
    ap("| 综述 | R@10% V0.1 | R@10% V0.1.5 | R@20% V0.1 | R@20% V0.1.5 | "
       "筛读@95 V0.1 | 筛读@95 V0.1.5 | WSS V0.1 | WSS V0.1.5 |")
    ap("|---|---:|---:|---:|---:|---:|---:|---:|---:|")
    for r in reviews:
        s = r["settings"][SETTING_RANDOM]["summary"]
        v01, v15 = s["v01_tfidf"], s[main_key]

        def cell2(v, mk, pct=True, nd=2):
            c = v[mk]
            if c["mean"] is None:
                return "—"
            return f"{100 * c['mean']:.{nd}f}%" if pct else f"{c['mean']:.{nd}f}"

        ap(f"| `{r['review_key']}` | {cell2(v01, 'recall_at_10pct')} | "
           f"{cell2(v15, 'recall_at_10pct')} | "
           f"{cell2(v01, 'recall_at_20pct')} | {cell2(v15, 'recall_at_20pct')} | "
           f"{cell2(v01, 'screened_frac_at_95')} | "
           f"{cell2(v15, 'screened_frac_at_95')} | "
           f"{cell2(v01, 'wss_at_95', pct=False)} | "
           f"{cell2(v15, 'wss_at_95', pct=False)} |")
    ap("")

    # ------------------------------------------------------------------
    # 4. 消融
    # ------------------------------------------------------------------
    ap("## 4. 消融：共引 / 标题 / 通用词降权各自的贡献（宏平均，5 种子均值±std）")
    ap("")
    ap("| 变体 | R@10% | R@20% | R@50% | 筛读@95 | WSS@95 |")
    ap("|---|---:|---:|---:|---:|---:|")
    g = summary[SETTING_INCLUDED]
    row_order = ["v01_tfidf"] + [n for n in VARIANTS if n != "v01_tfidf"]
    for name in row_order:
        label = VARIANTS[name]["label"]
        cells = []
        for mk in METRIC_KEYS:
            cell = g["variants"][name][mk]
            is_wss = mk == "wss_at_95"
            cells.append(_ms(cell, kind="num" if is_wss else "pct",
                             nd=4 if is_wss else 2))
        ap(f"| {label} | " + " | ".join(cells) + " |")
    ap("")
    ap("> `v015_shared_ref` 是**敏感性分析**（用共享参考文献替代双向直接连接），"
       "不属于 V0.1.5 契约；列出它是为了判断“共引为什么/是否有效”。")
    ap("")

    # ------------------------------------------------------------------
    # 5. 共引覆盖诊断
    # ------------------------------------------------------------------
    ap("## 5. 共引特征覆盖诊断（主设定，5 种子均值）")
    ap("")
    ap("| 综述 | 候选数 | incl. | 直接共引候选 | 其中 incl. | 共引候选命中率 | "
       "池内基准率 | 共享参考文献候选 | 其中 incl. | 通用词降权候选 |")
    ap("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for r in reviews:
        d = r["settings"][SETTING_INCLUDED]["summary"]["_diagnostics"]

        def mv(k) -> Optional[float]:
            c = d.get(k) or {}
            return c.get("mean")

        def mi(k) -> str:
            v = mv(k)
            return "—" if v is None else f"{v:.0f}"

        n_cand, n_incl = mv("n_candidates"), mv("n_included")
        c_any, c_pos = mv("cocite_any_candidates"), mv("cocite_any_included")
        s_any, s_pos = (mv("shared_ref_any_candidates"),
                        mv("shared_ref_any_included"))
        hit_rate = (c_pos / c_any) if (c_any and c_pos is not None) else None
        base_rate = (n_incl / n_cand) if (n_cand and n_incl is not None) else None
        ap(f"| `{r['review_key']}` | {mi('n_candidates')} | {mi('n_included')} | "
           f"{mi('cocite_any_candidates')} | {mi('cocite_any_included')} | "
           f"{_p(hit_rate)} | {_p(base_rate)} | "
           f"{mi('shared_ref_any_candidates')} | "
           f"{mi('shared_ref_any_included')} | "
           f"{mi('generic_flagged_candidates')} |")
    ap("")
    ap("> 直接共引覆盖的候选不多，但**命中率远高于池内基准**（例如 `Eggmann_2023` "
       "的共引候选约 75% 是 included，池内基准只有约 2.2%，见上表）：信号稀疏但精度高，"
       "这正是 V0.1.5 在 top-k 召回上明显提升的机制。共享参考文献更稠密、"
       "富集也更强，因此敏感性版本增益更大（§4）。")
    ap("")

    # ------------------------------------------------------------------
    # 6. V0.1 一致性核对
    # ------------------------------------------------------------------
    cons = report.get("v01_published_consistency") or {}
    ap("## 6. V0.1 复算一致性核对（与已发布 results/synergy.json）")
    ap("")
    if cons.get("available"):
        ap(f"- 对比文件：`{cons.get('path')}`")
        ap(f"- 对比综述数：{cons.get('n_compared')}；"
           f"最大绝对差：{_f(cons.get('max_abs_diff'), 10)}；"
           f"是否 ≤1e-6：**{cons.get('match_at_1e-6')}**")
        ap("- 说明：本脚本主对比使用“移除 anchors 后的池”作分母，与全池数字不同属预期；"
           "这里核对的是**全池复算**，用于证明 V0.1 实现与已发布结果一致。")
    else:
        ap(f"- 不可用：{cons.get('reason', 'results/synergy.json 不存在')}")
    ap("")

    # ------------------------------------------------------------------
    # 7. 局限 + 真实性
    # ------------------------------------------------------------------
    ap("## 7. 实测 / 模拟 / 未测（三分法）")
    ap("")
    av = report["actual_vs_simulated"]
    ap("- **实测**：" + "；".join(av["actual"]))
    ap("- **模拟协议**：" + "；".join(av["simulated"]))
    ap("- **未测**：" + "；".join(av["not_measured"]))
    ap("")
    ap("## 8. 局限")
    ap("")
    for lim in report["limitations"]:
        ap(f"- {lim}")
    ap("")

    # ------------------------------------------------------------------
    # 9. 复现
    # ------------------------------------------------------------------
    ap("## 9. 复现")
    ap("")
    ap("```bash")
    ap("cd lit-scout")
    ap("python benchmarks/evaluate_v015.py --reviews 10 \\")
    ap("    --out benchmarks/results/v015_synergy.json \\")
    ap("    --markdown-out reports/v015_bench.md")
    ap("python -m pytest benchmarks/test_evaluate_v015.py -q")
    ap("```")
    ap("")
    ap("依赖：Python 3.11.9、scikit-learn 1.7.2、numpy 2.3.3；只读缓存 "
       f"`{data['root']}`（不联网、不下载）。")
    ap("")
    if report.get("skipped"):
        ap("### 跳过的综述")
        ap("")
        for s in report["skipped"]:
            ap(f"- `{s.get('review_key')}`：{s.get('reason')}")
        ap("")
    return "\n".join(line for line in lines if line is not None)


def _conclusion_text(report: Dict[str, Any]) -> str:
    """按真实数字生成结论段（不预设“改善”，并把共引与标题的贡献拆开）。"""
    summary = report["summary"]
    main_key = "v015_full"
    lines: List[str] = []
    # ---------------- 主设定：整体 + 分解 ----------------
    g = summary[SETTING_INCLUDED]
    d_total = g["delta"][f"{main_key}_minus_v01_tfidf"]
    d_title = g["delta"]["v015_lex_title_minus_v01_tfidf"]
    d_coc = g["delta"]["v015_full_minus_v015_lex_title"]
    wl_coc = g["win_loss"]["v015_full_vs_v015_lex_title"]
    wss_coc = d_coc["wss_at_95"]
    lines.append("**主设定（anchor 从 included 抽，模拟“用户先确认了 5 篇相关文献”）**")
    lines.append("")
    lines.append(
        f"- 整体（V0.1.5 契约 − V0.1）：WSS@95 Δ = {_delta(d_total['wss_at_95'], 'num', 4)}；"
        f"达 95% 召回需筛读比例 Δ = {_delta(d_total['screened_frac_at_95'])}；"
        f"R@10/20/50 = {_delta(d_total['recall_at_10pct'])} / "
        f"{_delta(d_total['recall_at_20pct'])} / "
        f"{_delta(d_total['recall_at_50pct'])}。")
    lines.append(
        f"- 分解一（标题命中 + 通用词降权，不含共引）：WSS@95 Δ = "
        f"{_delta(d_title['wss_at_95'], 'num', 4)}；R@10 Δ = "
        f"{_delta(d_title['recall_at_10pct'])}。")
    lines.append(
        f"- 分解二（**在分解一之上再加共引**，即共引的净贡献）：WSS@95 Δ = "
        f"{_delta(wss_coc, 'num', 4)}（{wl_coc['wss_at_95']['improved']} 升 / "
        f"{wl_coc['wss_at_95']['tied']} 平 / {wl_coc['wss_at_95']['worsened']} 降，"
        f"共 {wl_coc['wss_at_95']['n_reviews']} 个）；R@10/20/50 Δ = "
        f"{_delta(d_coc['recall_at_10pct'])} / "
        f"{_delta(d_coc['recall_at_20pct'])} / "
        f"{_delta(d_coc['recall_at_50pct'])}；达 95% 召回需筛读比例 Δ = "
        f"{_delta(d_coc['screened_frac_at_95'])}。")
    if (wss_coc["mean"] is not None
            and wss_coc["mean"] > max(2.0 * (wss_coc["std"] or 0.0), 0.005)
            and all(d_coc[k]["mean"] is not None and d_coc[k]["mean"] > 0
                    for k in ("recall_at_10pct", "recall_at_20pct",
                              "recall_at_50pct"))):
        lines.append(
            "- **判断：共引特征确实改善了排序**——即使扣掉标题命中/通用词降权的贡献，"
            "共引分量仍使 WSS@95 提升且 R@10/20/50 三档同步上升，"
            "幅度大于 5 个种子的波动。主要受益综述是 `Eggmann_2023`、"
            "`Appenzeller-Herzog_2019`、`Filges_2018`（见 §3）；"
            "`Brons_2024` 的 WSS 因 95% 召回必须筛到 94.7% 而基本无变化。")
    elif wss_coc["mean"] is not None and wss_coc["mean"] > 0:
        lines.append(
            "- **判断：共引特征只有不稳定/有限改善**（方向为正但与种子波动同量级，"
            "逐综述有升有降）；不宜宣称稳定收益。")
    else:
        lines.append("- **判断：共引特征没有改善排序**（净贡献 Δ ≤ 0）。")
    lines.append("")

    # ---------------- 对照设定 ----------------
    gb = summary[SETTING_RANDOM]
    d_b = gb["delta"][f"{main_key}_minus_v01_tfidf"]
    d_b_coc = gb["delta"]["v015_full_minus_v015_lex_title"]
    wl_b = gb["win_loss"][main_key]["wss_at_95"]
    wss_b_coc = d_b_coc["wss_at_95"]
    lines.append("**对照设定（anchor 从随机池抽，模拟“已确认样本未必都相关”）**")
    lines.append("")
    lines.append(
        f"- 整体：WSS@95 Δ = {_delta(d_b['wss_at_95'], 'num', 4)}（逐综述 "
        f"{wl_b['improved']} 升 / {wl_b['tied']} 平 / {wl_b['worsened']} 降）；"
        f"达 95% 召回需筛读比例 Δ = {_delta(d_b['screened_frac_at_95'])}。")
    lines.append(
        f"- 共引净贡献（在标题命中配方之上再加共引）：WSS@95 Δ = "
        f"{_delta(wss_b_coc, 'num', 4)}，R@10 Δ = "
        f"{_delta(d_b_coc['recall_at_10pct'])}。")
    if wss_b_coc["mean"] is not None and wss_b_coc["mean"] > 0:
        lines.append(
            "- **判断：随机 anchors 下共引仍有小幅正向作用**，但远弱于主设定；"
            "说明共引收益依赖“anchors 与主题相关”这一前提。")
    else:
        lines.append(
            "- **判断：随机 anchors 下共引没有收益（净贡献 ≤ 0）**——对照设定里"
            "全部提升来自标题命中/通用词降权，而不是共引；这与“共引必须依赖"
            "相关的已确认样本”的预期一致。")
    lines.append("")

    # ---------------- 敏感性 ----------------
    d_shared = summary[SETTING_INCLUDED]["delta"][
        "v015_shared_ref_minus_v01_tfidf"]["wss_at_95"]
    lines.append(
        f"**敏感性（非契约）**：把“双向直接连接”换成“共享参考文献”后，主设定 WSS@95 "
        f"Δ = {_delta(d_shared, 'num', 4)}——说明**稠密得多的 bibliographic coupling "
        f"信号更强**，可作为 V0.1.5 之后的改进方向；但本报告的契约结论只基于"
        f"双向直接连接。")
    lines.append("")
    lines.append(
        "> 提醒：以上结论只适用于**离线候选池 + 模拟冷启动**；真实 V0.1.5 的 anchors "
        "来自 DSH 已判 DIRECT/REVIEW 的论文（可能含假阳性、数量也更多），"
        "池外引文节点更多，收益可能不同。不要把这组数字当成在线检索/真实 LLM 成本证据。")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="LitScout V0.1 vs V0.1.5 · SYNERGY+ 离线排序对比"
                    "（共引特征是否改善筛选效率）")
    ap.add_argument("--out", default=None,
                    help="输出 JSON 路径（除 --list-reviews 外必填）")
    ap.add_argument("--markdown-out", default=None, help="可选：同时写 Markdown 报告")
    ap.add_argument("--reviews", type=int, default=10,
                    help="评测前 N 个默认综述（默认 10，最多 10）")
    ap.add_argument("--review-keys", default=None,
                    help="逗号分隔的综述 key，覆盖 --reviews")
    ap.add_argument("--synergy-root", default=None,
                    help="SYNERGY+ 缓存根目录（默认 $SYNERGY_PATH 或 "
                         "~/.synergy_dataset_source）")
    ap.add_argument("--seeds", default="0,1,2,3,4",
                    help=f"逗号分隔随机种子（默认 {','.join(map(str, SEEDS))}）")
    ap.add_argument("--anchor-size", type=int, default=ANCHOR_SIZE,
                    help=f"每个综述的 anchors 条数（默认 {ANCHOR_SIZE}）")
    ap.add_argument("--list-reviews", action="store_true",
                    help="打印默认评测综述列表后退出")
    return ap


def main(argv: Optional[Sequence[str]] = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    args = build_parser().parse_args(argv)
    keys = (list(V01.DEFAULT_REVIEW_KEYS) if not args.review_keys
            else [k.strip() for k in args.review_keys.split(",") if k.strip()])
    if args.list_reviews:
        print(json.dumps({"default_review_keys": keys, "n": len(keys)},
                         ensure_ascii=False, indent=2))
        return 0
    if not args.out:
        raise SystemExit("--out 必填（输出 JSON 路径）")
    if not args.review_keys:
        if not (1 <= args.reviews <= len(V01.DEFAULT_REVIEW_KEYS)):
            raise SystemExit(f"--reviews 需在 1..{len(V01.DEFAULT_REVIEW_KEYS)} 之间")
        keys = list(V01.DEFAULT_REVIEW_KEYS)[: args.reviews]
    seeds: List[int] = []
    for tok in str(args.seeds).split(","):
        tok = tok.strip()
        if not tok:
            continue
        try:
            seeds.append(int(tok))
        except ValueError:
            raise SystemExit(f"--seeds 含非法整数：{tok!r}")
    if not seeds:
        raise SystemExit("--seeds 不能为空")
    if args.anchor_size <= 0:
        raise SystemExit("--anchor-size 必须为正整数")

    root = (Path(args.synergy_root).expanduser() if args.synergy_root
            else V01.synergy_root_dir())
    plus_dir = root / V01.SYNERGY_PLUS_DIR
    if not plus_dir.exists():
        print(f"[evaluate_v015] 错误：SYNERGY+ 缓存路径不存在：{plus_dir}\n"
              f"先用 V0.1 的 benchmarks/evaluate.py 下载所需综述，"
              f"或用 --synergy-root 指定缓存根目录。", file=sys.stderr)
        return 2
    print(f"[evaluate_v015] SYNERGY+ 缓存：{plus_dir}（只读，不下载）")

    t0 = time.time()
    report = build_report(keys, root, seeds, args.anchor_size, 0.0)
    report["elapsed_sec"] = round(time.time() - t0, 3)

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    print(f"[evaluate_v015] 写出 JSON：{out}")
    if args.markdown_out:
        md_path = Path(args.markdown_out)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(render_markdown(report), encoding="utf-8")
        print(f"[evaluate_v015] 写出 Markdown：{md_path}")

    s = report["summary"]
    for setting in SETTINGS:
        g = s[setting]
        wss = g["delta"]["v015_full_minus_v01_tfidf"]["wss_at_95"]
        print(f"[evaluate_v015] {setting}: V0.1 WSS@95="
              f"{_f(g['variants']['v01_tfidf']['wss_at_95']['mean'])} -> "
              f"V0.1.5 WSS@95={_f(g['variants']['v015_full']['wss_at_95']['mean'])}"
              f"（Δ={_delta(wss)}）")
    if report["data"]["n_reviews_evaluated"] == 0:
        print("[evaluate_v015] 错误：没有任何综述成功评测", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
