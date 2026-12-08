#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""benchmarks/test_evaluate_v015.py · evaluate_v015.py 的离线单测。

**全部使用合成 fixture**（tmp_path 内构造引文图/标签/works zip），
只验证代码路径、特征公式与指标定义，**不读真实 SYNERGY+ 数据集**，
也不产生、不冒充任何真实评测结果。真实结果见
``benchmarks/results/v015_synergy.json`` 与 ``reports/v015_bench.md``。

运行：
    python -m pytest benchmarks/test_evaluate_v015.py -q
"""
from __future__ import annotations

import csv
import json
import math
import sys
import zipfile
from pathlib import Path

import pytest

BENCH_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BENCH_DIR))

import evaluate_v015 as ev  # noqa: E402


# --------------------------------------------------------------------------
# fixture 构造工具（合成数据，与真实数据集无关）
# --------------------------------------------------------------------------

def _inverted_index(text: str) -> dict:
    idx: dict = {}
    for pos, word in enumerate(text.split()):
        idx.setdefault(word, []).append(pos)
    return idx


def _work(wid: str, title: str, abstract: str | None = None,
          refs: list[str] | tuple[str, ...] = ()) -> dict:
    work = {
        "id": f"https://openalex.org/{wid}",
        "display_name": title,
        "title": title,
        "publication_year": 2020,
        "referenced_works": [f"https://openalex.org/{r}" for r in refs],
    }
    if abstract:
        work["abstract_inverted_index_cleaned"] = _inverted_index(abstract)
    return work


def _make_review_dir(base: Path, *, key: str = "review", title: str,
                     labels: dict[str, int], works: list[dict],
                     chunks: int = 1) -> Path:
    """在 base 下构造 ``synergy-dataset-plus/<key>/`` 最小综述目录（合成）。"""
    d = base / ev.V01.SYNERGY_PLUS_DIR / key
    d.mkdir(parents=True, exist_ok=True)
    if title:
        (d / "metadata_publication.json").write_text(json.dumps({
            "id": "https://openalex.org/W999",
            "display_name": title,
            "publication_year": 2020,
        }), encoding="utf-8")
    with open(d / "labels.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["openalex_id", "doi", "pmid", "lens_id", "label_included"])
        for wid, lab in labels.items():
            w.writerow([f"https://openalex.org/{wid}", "", "", "", lab])
    per = max(1, math.ceil(len(works) / chunks)) if works else 1
    for c in range(chunks):
        batch = works[c * per:(c + 1) * per]
        if not batch:
            continue
        with zipfile.ZipFile(d / f"works_{c + 1}.zip", "w") as zf:
            zf.writestr(f"works_{c * per}_{(c + 1) * per}.json",
                        json.dumps(batch))
    return d


def _base_docs(labels: dict[str, int]) -> list[dict]:
    """最小合成候选池：读起来像“某医学影像综述”的候选。"""
    works = [
        _work("W1", "Deep learning for medical imaging: a review",
              "deep learning medical imaging review"),
        _work("W2", "Medical image segmentation with deep learning",
              "medical imaging segmentation deep learning methods"),
        _work("W3", "Protein structure prediction with transformers",
              "protein folding structure prediction"),
        _work("W4", "Plant ecology field survey methods",
              "plant ecology biodiversity field survey"),
        _work("W5", "Ancient history of pottery",
              "pottery ancient history archaeology"),
        _work("W6", "Macroeconomics and inflation",
              "macroeconomics inflation monetary policy"),
        _work("W7", "Clinical validation of imaging biomarkers",
              "imaging biomarkers clinical validation"),
        _work("W8", "A survey of deep learning in radiology",
              "radiology deep learning survey imaging"),
    ]
    return works


# --------------------------------------------------------------------------
# 1. 文本特征：标题命中 / 通用词降权
# --------------------------------------------------------------------------

def test_content_tokens_filters_stopwords_and_numbers():
    toks = ev.content_tokens("Deep learning for medical imaging, 2020!")
    assert toks == {"deep", "learning", "medical", "imaging"}
    assert ev.content_tokens(None) == set()
    # 以数字开头/纯数字不算内容词；带连字符的复合词保留
    assert "2019" not in ev.content_tokens("2019 study multi-center trial")


def test_title_hit_score_partial_and_empty():
    q = {"deep", "learning", "imaging"}
    assert ev.title_hit_score(q, {"deep", "learning", "imaging"}) == 1.0
    assert ev.title_hit_score(q, {"deep", "imaging"}) == pytest.approx(2 / 3)
    assert ev.title_hit_score(q, {"ecology"}) == 0.0
    assert ev.title_hit_score(set(), {"deep"}) == 0.0


def test_count_generic_terms_singular_plural_and_boundaries():
    assert ev.count_generic_terms("a software package") == 2
    assert ev.count_generic_terms("we built datasets and benchmarks") == 2
    assert ev.count_generic_terms("softwareish nonsense") == 0  # 词边界，不是子串
    assert ev.count_generic_terms(None) == 0
    assert ev.count_generic_terms("clinical imaging cohort") == 0


def test_generic_penalty_factor_floor():
    assert ev.generic_penalty_factor(0) == 1.0
    assert ev.generic_penalty_factor(1) == pytest.approx(0.85)
    assert ev.generic_penalty_factor(2) == pytest.approx(0.70)
    assert ev.generic_penalty_factor(3) == pytest.approx(0.60)
    assert ev.generic_penalty_factor(9) == ev.GENERIC_PENALTY_FLOOR
    assert ev.GENERIC_PENALTY_FLOOR > 0.0  # 绝不归零/删除


# --------------------------------------------------------------------------
# 2. 引文图与共引特征
# --------------------------------------------------------------------------

def _graph_docs(ids: list[str], refs: dict[str, list[str]]) -> list[dict]:
    return [{"id": wid, "refs": refs.get(wid, [])} for wid in ids]


def test_build_citation_graph_lowercases_and_indexes():
    docs = [{"id": "w1", "refs": ["W2", "W9"]}, {"id": "w2", "refs": []}]
    g = ev.build_citation_graph(docs)
    assert g.ids == ["w1", "w2"]
    assert g.index_of == {"w1": 0, "w2": 1}
    assert g.refs[0] == {"w2", "w9"}
    assert g.cited_by["w2"] == [0]
    assert g.cited_by["w9"] == [0]           # 池外节点也保留在 inverted index
    assert "w9" not in g.index_of           # 但不算池内节点


def test_co_citation_counts_both_directions_and_mutual_double_count():
    # w1 -> w2（w1 引用 w2）；w2 -> w1, w3（w2 同时引用 w1 与 w3）
    g = ev.build_citation_graph(_graph_docs(
        ["w1", "w2", "w3"], {"w1": ["w2"], "w2": ["w1", "w3"], "w3": []}))
    # anchor = w1：w2 同时被 w1 引用、且 w2 引用 w1 -> 双向各 1，计 2
    assert ev.co_citation_counts(g, ["w1"]) == {1: 2}
    # anchor = w3：w2 引用 w3 -> 1；w3 无出边 -> 无反向
    assert ev.co_citation_counts(g, ["w3"]) == {1: 1}
    # 两个 anchors：w2 得到 2（w3 方向）+ 2（w1 双向）= ... 见下：
    # cited_by[w1]=[w2] -> w2 +1；refs[w1]={w2} -> w2 +1；
    # cited_by[w3]=[w2] -> w2 +1；refs[w3] 空 -> 共 3
    assert ev.co_citation_counts(g, ["w1", "w3"]) == {1: 3}


def test_co_citation_counts_external_anchor_direction1_only():
    # 池外节点 wx：候选引用它时方向 1 仍可计数；但它没有池内出边，方向 2 缺失。
    g = ev.build_citation_graph(_graph_docs(["w1", "w2"], {"w1": ["WX"]}))
    assert ev.co_citation_counts(g, ["wx"]) == {0: 1}
    # 完全不存在于任何引文关系里的 anchor -> 空
    assert ev.co_citation_counts(g, ["w_absent"]) == {}


def test_shared_reference_counts_bibliographic_coupling():
    # w1/w2 共享 w5、w6；w3 只共享 w5
    g = ev.build_citation_graph(_graph_docs(
        ["w1", "w2", "w3", "w5", "w6"],
        {"w1": ["w5", "w6"], "w2": ["w5", "w6", "w9"],
         "w3": ["w5"], "w5": [], "w6": []}))
    counts = ev.shared_reference_counts(g, ["w1"])
    assert counts[1] == 2                     # w2 共享 2 篇参考文献
    assert counts[2] == 1                     # w3 共享 1 篇
    assert counts.get(0) is None              # anchor 自身不计


def test_log1p_normalize_monotone_and_zero_safe():
    counts = {0: 0, 1: 1, 2: 3}
    vals = ev.log1p_normalize(counts, [0, 1, 2])
    assert vals[0] == 0.0
    assert vals[2] == pytest.approx(1.0)
    assert vals[1] == pytest.approx(math.log1p(1) / math.log1p(3))
    assert vals[0] < vals[1] < vals[2]
    assert ev.log1p_normalize({}, [0, 1]) == [0.0, 0.0]


def test_minmax_normalize_range():
    assert ev.minmax_normalize([2.0, 4.0, 6.0]) == pytest.approx([0.0, 0.5, 1.0])
    assert ev.minmax_normalize([3.0, 3.0, 3.0]) == [0.0, 0.0, 0.0]
    assert ev.minmax_normalize([]) == []


# --------------------------------------------------------------------------
# 3. 排序 / 指标
# --------------------------------------------------------------------------

def test_rank_indices_tie_break_by_id_ascending():
    ids = ["w2", "w1", "w3"]
    scores = [0.5, 0.5, 0.9]
    assert ev.rank_indices(ids, scores) == [2, 1, 0]


def test_contract_constants_frozen():
    assert pytest.approx(1.0) == sum(ev.V015_WEIGHTS.values())
    assert ev.V015_WEIGHTS == {"lexical": 0.35, "cocitation": 0.45, "title": 0.20}
    assert ev.ANCHOR_SIZE == 5
    assert len(ev.SEEDS) == 5
    assert ev.RECALL_TARGET == 0.95
    # 任务书要求的 9 个通用词全部在词表中
    for term in ("software", "package", "database", "benchmark", "dataset",
                 "protocol", "toolkit", "server", "pipeline"):
        assert term in ev.GENERIC_TERMS
    assert ev.GENERIC_PENALTY_FLOOR > 0


def test_compute_ranking_metrics_perfect_ranking_exact_numbers():
    # 20 条候选，4 条 included 全部排在最前
    ids = [f"w{i:02d}" for i in range(20)]
    labels = [1, 1, 1, 1] + [0] * 16
    m = ev.compute_ranking_metrics(ids, labels)
    assert m["n_ranked"] == 20 and m["n_included"] == 4
    assert m["recall_at_10pct"] == pytest.approx(0.5)     # k=2，命中 2/4
    assert m["recall_at_20pct"] == pytest.approx(1.0)     # k=4
    assert m["recall_at_50pct"] == pytest.approx(1.0)
    assert m["screened_at_95"] == 4                        # ceil(0.95*4)=4
    assert m["screened_frac_at_95"] == pytest.approx(0.2)
    assert m["wss_at_95"] == pytest.approx(0.75)
    assert m["status"] == "reached"


def test_compute_ranking_metrics_mid_ranking():
    ids = [f"w{i}" for i in range(10)]
    labels = [0, 1, 0, 1, 0, 0, 1, 0, 1, 0]               # P=4，位置 2/4/7/9
    m = ev.compute_ranking_metrics(ids, labels)
    assert m["recall_at_10pct"] == pytest.approx(0.0)      # k=1
    assert m["recall_at_20pct"] == pytest.approx(0.25)     # k=2 命中 1
    assert m["recall_at_50pct"] == pytest.approx(0.5)      # k=5 命中 2
    assert m["screened_at_95"] == 9                        # 第 9 条才凑满 4 个
    assert m["screened_frac_at_95"] == pytest.approx(0.9)
    assert m["wss_at_95"] == pytest.approx(0.05)


def test_compute_ranking_metrics_no_positives_and_empty():
    m = ev.compute_ranking_metrics(["w1", "w2"], [0, 0])
    assert m["status"] == "not_reached"
    assert m["wss_at_95"] is None and m["screened_at_95"] is None
    assert "P=0" in m["not_reached_reason"]
    m0 = ev.compute_ranking_metrics([], [])
    assert m0["status"] == "not_reached" and m0["n_ranked"] == 0


# --------------------------------------------------------------------------
# 4. V0.1.5 合成打分公式（权重、共引、标题、通用词降权）
# --------------------------------------------------------------------------

def _manual_state() -> ev.SeedState:
    return ev.SeedState(
        setting=ev.SETTING_INCLUDED, seed=0, anchors=["wa"],
        ranked_idx=[0, 1, 2],
        ids=["w1", "w2", "w3"], labels=[1, 0, 0],
        lex_raw=[0.0, 0.5, 0.25],
        lex_norm=[0.0, 1.0, 0.5],
        title_hit=[1.0, 0.0, 0.2],
        generic_hits=[0, 0, 2],
        generic_factor=[1.0, 1.0, 0.7],
        cocite_raw=[0, 0, 1],
        cocite_norm=[0.0, 0.0, 1.0],
        shared_ref_raw=[1, 0, 0],
        shared_ref_norm=[1.0, 0.0, 0.0],
    )


def test_variant_scores_formula_exact():
    st = _manual_state()
    v01 = ev.variant_scores(st, ev.VARIANTS["v01_tfidf"])
    assert v01 == pytest.approx([0.0, 0.35, 0.175])

    lex_title = ev.variant_scores(st, ev.VARIANTS["v015_lex_title"])
    # (0.35*lex + 0.20*title) * generic_factor
    assert lex_title == pytest.approx([
        (0.0 + 0.20 * 1.0) * 1.0,
        (0.35 + 0.0) * 1.0,
        (0.175 + 0.20 * 0.2) * 0.7,
    ])

    full = ev.variant_scores(st, ev.VARIANTS["v015_full"])
    assert full == pytest.approx([
        (0.0 + 0.20 * 1.0 + 0.0) * 1.0,
        (0.35 + 0.0 + 0.0) * 1.0,
        (0.175 + 0.20 * 0.2 + 0.45 * 1.0) * 0.7,
    ])
    # 共引分量确实抬高了第三条候选
    assert full[2] > ev.variant_scores(
        st, ev.VARIANTS["v015_lex_title"])[2]

    no_generic = ev.variant_scores(st, ev.VARIANTS["v015_full_no_generic"])
    assert no_generic[2] == pytest.approx(0.175 + 0.04 + 0.45)

    shared = ev.variant_scores(st, ev.VARIANTS["v015_shared_ref"])
    assert shared == pytest.approx([
        (0.0 + 0.20 + 0.45 * 1.0) * 1.0,
        0.35,
        (0.175 + 0.04 + 0.0) * 0.7,
    ])


# --------------------------------------------------------------------------
# 5. 综述池加载 / anchor 抽样 / 防泄漏
# --------------------------------------------------------------------------

def _image_review_fixture(base: Path, *, labels_override=None) -> Path:
    """8 条候选的合成综述（其中 3 条 included，2 条有引用关系）。"""
    labels = {"W1": 1, "W2": 1, "W3": 0, "W4": 0,
              "W5": 0, "W6": 0, "W7": 1, "W8": 0}
    if labels_override:
        labels.update(labels_override)
    works = _base_docs(labels)
    # W2 引用 W1；W8 引用 W1（共引信号只来自 metadata，不需要标签）
    works[1]["referenced_works"] = ["https://openalex.org/W1"]
    works[7]["referenced_works"] = ["https://openalex.org/W1",
                                    "https://openalex.org/W3"]
    return _make_review_dir(
        base, key="img_review",
        title="Deep learning for medical imaging: a systematic review",
        labels=labels, works=works)


def test_load_review_pool_basic_and_pool_stats(tmp_path):
    d = _image_review_fixture(tmp_path)
    pool = ev.load_review_pool(d, "img_review")
    assert pool.title.startswith("Deep learning for medical imaging")
    assert len(pool.docs) == 8
    assert sum(doc["label"] for doc in pool.docs) == 3
    assert pool.graph.index_of["https://openalex.org/w1"] == 0
    # 引文图：w2 -> w1，w8 -> w1/w3
    assert pool.graph.refs[1] == {"https://openalex.org/w1"}
    assert sorted(pool.graph.cited_by["https://openalex.org/w1"]) == [1, 7]
    # V0.1 词法分数与标题命中已计算
    assert len(pool.lex_scores) == 8
    assert all(0.0 <= doc["title_hit"] <= 1.0 for doc in pool.docs)


def test_load_review_pool_excludes_unlabeled_and_counts_missing_works(tmp_path):
    labels = {"W1": 1, "W2": 0, "W3": 0, "W_MISSING": 1}
    works = [
        _work("W1", "deep learning medical imaging review"),
        _work("W2", "unrelated topic one"),
        _work("W3", "unrelated topic two"),
        _work("W_EXTERNAL", "EXTERNAL unlabeled node"),   # 无标签 -> 排除、不当负例
    ]
    d = _make_review_dir(tmp_path, key="rv", title="Deep learning review",
                         labels=labels, works=works)
    pool = ev.load_review_pool(d, "rv")
    assert pool.rd.works_unlabeled_excluded == 1     # 外部节点被排除
    assert pool.rd.labeled_without_workfile == 1     # 有标签缺 work：无法排序
    assert pool.rd.labeled_records == 4
    assert len(pool.docs) == 3                        # 池 = labels ∩ works
    assert sum(doc["label"] for doc in pool.docs) == 1


def test_load_review_pool_rejects_missing_public_title(tmp_path):
    d = _make_review_dir(tmp_path, key="rv", title="", labels={"W1": 1},
                         works=[_work("W1", "some title")])
    with pytest.raises(ValueError):
        ev.load_review_pool(d, "rv")


def test_sample_anchors_deterministic_and_setting_semantics(tmp_path):
    d = _image_review_fixture(tmp_path)
    pool = ev.load_review_pool(d, "img_review")
    a0 = ev.sample_anchors(pool, ev.SETTING_INCLUDED, 0, anchor_size=2)
    a0b = ev.sample_anchors(pool, ev.SETTING_INCLUDED, 0, anchor_size=2)
    assert a0 == a0b and len(a0) == 2
    included_ids = {doc["id"] for doc in pool.docs if doc["label"] == 1}
    assert set(a0) <= included_ids                 # 主设定 anchor 只来自 included
    all_ids = {doc["id"] for doc in pool.docs}
    r0 = ev.sample_anchors(pool, ev.SETTING_RANDOM, 0, anchor_size=3)
    assert len(r0) == 3 and set(r0) <= all_ids
    # 随机池设定不要求 anchor 是 included
    assert ev.sample_anchors(pool, ev.SETTING_RANDOM, 0, anchor_size=3) == r0
    # included 少于 anchor_size 时返回全部 included
    assert len(ev.sample_anchors(pool, ev.SETTING_INCLUDED, 0, anchor_size=99)) == 3


def test_build_seed_state_removes_anchors_and_normalizes(tmp_path):
    d = _image_review_fixture(tmp_path)
    pool = ev.load_review_pool(d, "img_review")
    anchors = ["https://openalex.org/w1", "https://openalex.org/w7"]
    st = ev.build_seed_state(pool, ev.SETTING_INCLUDED, 0, anchors=anchors)
    assert set(anchors).isdisjoint(st.ids)        # anchors 已从排序集合移除
    assert st.n_ranked == len(pool.docs) - 2
    assert st.n_included == 3 - 2                  # 两个 anchor 都是 included
    assert all(0.0 <= v <= 1.0 for v in st.lex_norm)
    assert all(0.0 <= v <= 1.0 for v in st.cocite_norm)
    # w2 引用 w1（anchor）-> 双向共引计数至少 1
    w2_idx = st.ids.index("https://openalex.org/w2")
    assert st.cocite_raw[w2_idx] >= 1


def test_labels_do_not_affect_features_antileak(tmp_path):
    """防泄漏核心断言：把非 anchor 的标签全部翻转，特征分量必须完全不变。"""
    root_a = tmp_path / "a"
    root_b = tmp_path / "b"
    labels_a = {"W1": 1, "W2": 1, "W3": 0, "W4": 0,
                "W5": 0, "W6": 0, "W7": 1, "W8": 0}
    labels_b = {k: 1 - v for k, v in labels_a.items()}
    works = _base_docs(labels_a)
    works[1]["referenced_works"] = ["https://openalex.org/W1"]
    works[7]["referenced_works"] = ["https://openalex.org/W1"]
    da = _make_review_dir(root_a, key="rv", title="Deep learning review",
                          labels=labels_a, works=works)
    db = _make_review_dir(root_b, key="rv", title="Deep learning review",
                          labels=labels_b, works=works)
    pa = ev.load_review_pool(da, "rv")
    pb = ev.load_review_pool(db, "rv")
    # 随机池设定的 anchor 抽样不看标签 -> 种子相同则 anchors 相同
    sa = ev.build_seed_state(pa, ev.SETTING_RANDOM, 3, anchor_size=2)
    sb = ev.build_seed_state(pb, ev.SETTING_RANDOM, 3, anchor_size=2)
    assert sa.anchors == sb.anchors
    assert sa.ids == sb.ids
    assert sa.cocite_raw == sb.cocite_raw
    assert sa.shared_ref_raw == sb.shared_ref_raw
    assert sa.title_hit == pytest.approx(sb.title_hit)
    assert sa.lex_norm == pytest.approx(sb.lex_norm)
    assert sa.generic_factor == sb.generic_factor
    # 但标签确实变了（否则这个测试没意义）
    assert sa.labels != sb.labels


def test_v015_boosts_cocited_positive_over_high_lexical_negative(tmp_path):
    """合成 fixture：共引正例词法弱，纯 TF-IDF 排不到第一，V0.1.5 应把它顶上来。"""
    labels = {"WA": 1, "WC": 1, "WH": 0,
              "WF1": 0, "WF2": 0, "WF3": 0, "WF4": 0, "WF5": 0}
    works = [
        _work("WA", "foundational imaging paper", "imaging protocol basics"),
        _work("WC", "a follow-up clinical study", "clinical follow-up cohort"),
        # 高词法、但标题与综述标题无重合 -> 标题命中为 0
        _work("WH", "unrelated topic", "deep learning for medical imaging "
              "deep learning medical imaging deep learning for medical imaging"),
        _work("WF1", "plant ecology survey", "biodiversity field methods"),
        _work("WF2", "ancient pottery", "archaeology history"),
        _work("WF3", "inflation dynamics", "monetary policy macroeconomics"),
        _work("WF4", "protein folding", "structure prediction transformers"),
        _work("WF5", "coral reef ecology", "marine biodiversity survey"),
    ]
    works[1]["referenced_works"] = ["https://openalex.org/WA"]     # WC 引用 anchor
    d = _make_review_dir(
        tmp_path, key="rv",
        title="Deep learning for medical imaging: a systematic review",
        labels=labels, works=works)
    pool = ev.load_review_pool(d, "rv")
    st = ev.build_seed_state(
        pool, ev.SETTING_INCLUDED, 0,
        anchors=["https://openalex.org/WA"])
    assert "https://openalex.org/wa" not in st.ids
    assert st.n_included == 1                     # WC（WA 已被移除）

    order_v01 = ev.rank_indices(
        st.ids, ev.variant_scores(st, ev.VARIANTS["v01_tfidf"]))
    order_v015 = ev.rank_indices(
        st.ids, ev.variant_scores(st, ev.VARIANTS["v015_full"]))
    top_v01 = st.ids[order_v01[0]]
    top_v015 = st.ids[order_v015[0]]
    assert top_v01 == "https://openalex.org/wh"   # V0.1 被高词法负例占据第一
    assert top_v015 == "https://openalex.org/wc"  # V0.1.5 把共引正例顶到第一
    assert st.labels[order_v015[0]] == 1


# --------------------------------------------------------------------------
# 6. 端到端：run_reviews 只跑合成目录，不读真实数据集
# --------------------------------------------------------------------------

def test_run_reviews_structure_and_determinism(tmp_path):
    _image_review_fixture(tmp_path)
    root = tmp_path
    r1, skipped1 = ev.run_reviews(["img_review"], root, seeds=(0, 1),
                                  anchor_size=2)
    assert skipped1 == [] and len(r1) == 1
    review = r1[0]
    assert review["review_key"] == "img_review"
    assert set(review["settings"].keys()) == set(ev.SETTINGS)
    for setting in ev.SETTINGS:
        block = review["settings"][setting]
        assert len(block["seeds"]) == 2
        for row in block["seeds"]:
            assert set(row["variants"].keys()) == set(ev.VARIANTS.keys())
            assert row["n_ranked"] > 0
            m = row["variants"]["v015_full"]
            assert m["n_ranked"] == row["n_ranked"]
            assert "recall_at_10pct" in m and "wss_at_95" in m
        summary = block["summary"]
        assert set(summary.keys()) >= set(ev.VARIANTS.keys())
        assert summary["v015_full"]["wss_at_95"]["n"] == 2
    # 确定性：同参数再跑一遍，结果 JSON 完全一致
    r2, _ = ev.run_reviews(["img_review"], root, seeds=(0, 1), anchor_size=2)
    assert json.dumps(r1, sort_keys=True, ensure_ascii=False) == \
        json.dumps(r2, sort_keys=True, ensure_ascii=False)


def test_run_reviews_skips_missing_cache_dir(tmp_path):
    results, skipped = ev.run_reviews(["not_cached_review"], tmp_path,
                                      seeds=(0,), anchor_size=1)
    assert results == []
    assert len(skipped) == 1
    assert "缓存目录不存在" in skipped[0]["reason"]


def test_run_reviews_does_not_write_into_dataset_dir(tmp_path):
    d = _image_review_fixture(tmp_path)
    before = sorted(p.name for p in d.iterdir())
    ev.run_reviews(["img_review"], tmp_path, seeds=(0,), anchor_size=1)
    after = sorted(p.name for p in d.iterdir())
    assert before == after      # 只读，不落盘
