#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""benchmarks/test_evaluate.py · evaluate.py 的离线单测。

**全部使用合成 fixture**（tmp_path 内构造），只验证代码路径与指标定义，
不产生、也不冒充任何真实评测结果。真实结果见 benchmarks/results/synergy.json。

运行：
    python -m pytest benchmarks/test_evaluate.py -q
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

import evaluate  # noqa: E402


# --------------------------------------------------------------------------
# fixture 构造工具
# --------------------------------------------------------------------------

def _inverted_index(text: str) -> dict:
    idx: dict = {}
    for pos, word in enumerate(text.split()):
        idx.setdefault(word, []).append(pos)
    return idx


def _work(wid: str, title: str, abstract: str | None = None) -> dict:
    work = {"id": f"https://openalex.org/{wid}", "display_name": title,
            "title": title, "publication_year": 2020}
    if abstract:
        work["abstract_inverted_index_cleaned"] = _inverted_index(abstract)
    return work


def _make_review_dir(tmp: Path, *, title: str,
                     labels: dict[str, int],
                     works: list[dict],
                     chunks: int = 1,
                     publication_year: int = 2020) -> Path:
    """在 tmp 下构造一个最小 SYNERGY+ 综述目录（合成数据）。"""
    d = tmp / "review"
    d.mkdir(parents=True, exist_ok=True)
    (d / "metadata_publication.json").write_text(json.dumps({
        "id": "https://openalex.org/W999",
        "display_name": title,
        "publication_year": publication_year,
    }), encoding="utf-8")
    (d / "metadata.json").write_text(json.dumps({"key": "review"}), encoding="utf-8")
    with open(d / "labels.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["openalex_id", "doi", "pmid", "lens_id", "label_included"])
        for wid, lab in labels.items():
            w.writerow([f"https://openalex.org/{wid}", "", "", "", lab])
    per = max(1, math.ceil(len(works) / chunks))
    for c in range(chunks):
        batch = works[c * per:(c + 1) * per]
        with zipfile.ZipFile(d / f"works_{c + 1}.zip", "w") as zf:
            zf.writestr(f"works_{c * per}_{(c + 1) * per}.json",
                        json.dumps(batch))
    return d


def _rd_from_docs(labels: dict[str, int], doc_labels: list[int],
                  chars: int = 100) -> evaluate.ReviewData:
    """手工构造 ReviewData（不读文件），用于指标/公式单测。"""
    rd = evaluate.ReviewData(key="manual", title="query",
                             title_source="test", year=None)
    rd.labeled_records = len(labels)
    rd.labeled_included = sum(labels.values())
    rd.labeled_excluded = rd.labeled_records - rd.labeled_included
    rd.works_in_files = len(labels)
    for i, lab in enumerate(doc_labels):
        rd.docs.append({"id": f"W{i}", "short_id": f"W{i}", "label": lab,
                        "text": "word " * (chars // 5), "chars": chars,
                        "has_abstract": True})
    return rd


# --------------------------------------------------------------------------
# 1. 标签解析 / 文本工具
# --------------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    (1, 1), (0, 0), (True, 1), (False, 0),
    ("1", 1), ("0", 0), ("yes", 1), ("no", 0),
    ("include", 1), ("exclude", 0), ("included", 1), ("Excluded", 0),
    ("", None), (None, None), ("unknown", None), (2, None), (1.5, None),
])
def test_parse_label_variants(raw, expected):
    assert evaluate.parse_label(raw) == expected


def test_reconstruct_abstract_and_document():
    work = _work("W1", "A title", "deep learning for medical imaging")
    assert evaluate.reconstruct_abstract(work) == "deep learning for medical imaging"
    text, has_abs = evaluate.work_document(work)
    assert has_abs is True
    assert text.startswith("A title.")
    # 无摘要时仅用标题，且标记 has_abstract=False
    text2, has_abs2 = evaluate.work_document(_work("W2", "Only a title"))
    assert has_abs2 is False and text2 == "Only a title"


# --------------------------------------------------------------------------
# 2. TF-IDF 排序
# --------------------------------------------------------------------------

def test_tfidf_ranks_query_matches_first():
    docs = [
        {"id": "w3", "text": "protein structure prediction", "chars": 27},
        {"id": "w1", "text": "deep learning for medical image segmentation",
         "chars": 46},
        {"id": "w2", "text": "medical image segmentation with deep learning",
         "chars": 47},
    ]
    order, scores, info = evaluate.rank_by_tfidf(docs, "medical image segmentation")
    # 两条医学影像文档应排在前两位
    assert set(order[:2]) == {1, 2}
    assert info["n_features"] > 0
    assert all(s >= 0 for s in scores)


def test_tfidf_tie_break_is_deterministic_by_id():
    docs = [
        {"id": "w2", "text": "same text here", "chars": 14},
        {"id": "w1", "text": "same text here", "chars": 14},
    ]
    order, _scores, _info = evaluate.rank_by_tfidf(docs, "same text")
    # 得分相同时按 id 升序 -> w1(idx1) 在前
    assert order == [1, 0]


# --------------------------------------------------------------------------
# 3. 指标：Recall@k / screened@95 / WSS@95
# --------------------------------------------------------------------------

def test_metrics_perfect_ranking_exact_numbers():
    # 20 条池，4 条 included 排在最前 (P=4)
    labels = {f"W{i}": (1 if i < 4 else 0) for i in range(20)}
    rd = _rd_from_docs(labels, [1, 1, 1, 1] + [0] * 16)
    m = evaluate.compute_metrics(rd, list(range(20)))
    assert m["pool_included"] == 4 and m["pool_excluded"] == 16
    assert m["target_hits_for_95"] == 4          # ceil(0.95*4)=4
    assert m["screened_at_95"] == 4
    assert m["screened_at_95_frac"] == pytest.approx(0.2)
    assert m["wss_at_95"] == pytest.approx(0.95 - 0.2)   # 0.75
    assert m["status"] == "reached"
    assert m["recall_at"]["recall_at_10pct"]["screened_k"] == 2
    assert m["recall_at"]["recall_at_10pct"]["recall"] == pytest.approx(0.5)
    assert m["recall_at"]["recall_at_20pct"]["recall"] == pytest.approx(1.0)
    assert m["recall_at"]["recall_at_50pct"]["recall"] == pytest.approx(1.0)
    assert m["recall_at_full_pool"] == pytest.approx(1.0)


def test_metrics_all_negatives_none_found():
    labels = {f"W{i}": 0 for i in range(5)}
    rd = _rd_from_docs(labels, [0] * 5)
    m = evaluate.compute_metrics(rd, list(range(5)))
    assert m["status"] == "not_reached"
    assert m["wss_at_95"] is None
    assert "pool_included=0" in m["not_reached_reason"]


def test_metrics_not_reached_when_included_missing_from_rankable_pool():
    # 标签里 3 条 included，但排序池只有 2 条可排序 -> 最大召回 2/3 < 95%
    labels = {"W0": 1, "W1": 1, "W2": 1, "W3": 0, "W4": 0}
    rd = _rd_from_docs(labels, [1, 1, 0, 0])   # 少一条 included 文档
    rd.labeled_without_workfile = 1
    m = evaluate.compute_metrics(rd, list(range(4)))
    assert m["status"] == "not_reached"
    assert m["wss_at_95"] is None
    assert m["screened_at_95"] is None
    assert m["recall_at_full_pool"] == pytest.approx(2 / 3)
    assert "95% 召回不可达" in m["not_reached_reason"]


def test_target_hits_ceil_rounding():
    # P=21 -> ceil(0.95*21)=ceil(19.95)=20
    labels = {f"W{i}": (1 if i < 21 else 0) for i in range(30)}
    rd = _rd_from_docs(labels, [1] * 21 + [0] * 9)
    m = evaluate.compute_metrics(rd, list(range(30)))
    assert m["target_hits_for_95"] == 20
    assert m["screened_at_95"] == 20
    assert m["wss_at_95"] == pytest.approx(0.95 - 20 / 30)


# --------------------------------------------------------------------------
# 4. 硬约束：无标签外部节点排除、不当负例
# --------------------------------------------------------------------------

def test_unlabeled_works_excluded_and_never_counted_as_negatives(tmp_path):
    labels = {"W1": 1, "W2": 0, "W3": 0}
    works = [
        _work("W1", "deep learning medical imaging"),
        _work("W2", "unrelated topic"),
        _work("W3", "another unrelated topic"),
        _work("W4", "EXTERNAL NODE no label"),     # 无标签外部引文节点
        _work("W5", "EXTERNAL NODE no label 2"),   # 无标签外部引文节点
    ]
    d = _make_review_dir(tmp_path, title="Deep learning medical imaging review",
                         labels=labels, works=works)
    rd = evaluate.load_review_dir(d, "review")

    assert rd.works_in_files == 5
    assert rd.works_unlabeled_excluded == 2          # 排除并单独计数
    assert rd.labeled_records == 3                   # 池 = 已标注记录
    assert rd.labeled_included == 1
    assert rd.labeled_excluded == 2                  # 不是 4：外部节点没被当负例
    assert len(rd.docs) == 3


def test_labeled_but_missing_workfile_counted_separately(tmp_path):
    labels = {"W1": 1, "W2": 1, "W3": 0}
    works = [_work("W1", "deep learning medical imaging")]  # W2/W3 无 work 元数据
    d = _make_review_dir(tmp_path, title="Deep learning medical imaging review",
                         labels=labels, works=works)
    rd = evaluate.load_review_dir(d, "review")
    assert rd.labeled_records == 3
    assert rd.labeled_without_workfile == 2
    assert len(rd.docs) == 1
    assert rd.labeled_excluded == 1


# --------------------------------------------------------------------------
# 5. 综述目录端到端（合成）
# --------------------------------------------------------------------------

def test_review_dir_end_to_end_uses_public_title_as_query(tmp_path):
    labels = {"W1": 1, "W2": 1, "W3": 0, "W4": 0, "W5": 0, "W6": 0}
    works = [
        _work("W1", "Deep learning for medical imaging analysis",
              "deep learning medical imaging review methods"),
        _work("W2", "Medical imaging with deep learning methods"),
        _work("W3", "Protein structure prediction with transformers"),
        _work("W4", "Plant ecology field survey"),
        _work("W5", "Ancient history of pottery"),
        _work("W6", "Macroeconomics and inflation"),
    ]
    d = _make_review_dir(
        tmp_path, title="Deep learning for medical imaging: a systematic review",
        labels=labels, works=works, chunks=2)
    rd = evaluate.load_review_dir(d, "review")
    assert rd.works_chunks == 2
    assert rd.labeled_records == 6
    assert rd.labeled_included == 2

    cfg = evaluate.Config()
    res = evaluate.evaluate_review_data(rd, cfg)
    assert res["query_source"] == "metadata_publication.json:display_name"
    assert res["review_title"].startswith("Deep learning for medical imaging")
    assert res["metrics"]["status"] == "reached"
    assert res["metrics"]["screened_at_95"] == 2
    # WSS 的分母是候选池已标注记录数（6），不是可排序数
    assert res["metrics"]["wss_at_95"] == pytest.approx(0.95 - 2 / 6)
    assert res["pool"]["works_unlabeled_excluded"] == 0


def test_review_without_public_title_is_rejected(tmp_path):
    labels = {"W1": 1}
    works = [_work("W1", "some title")]
    d = _make_review_dir(tmp_path, title="", labels=labels, works=works)
    rd = evaluate.load_review_dir(d, "review")
    assert rd.title == ""
    with pytest.raises(ValueError):
        evaluate.evaluate_review_data(rd, evaluate.Config())


# --------------------------------------------------------------------------
# 6. Token 估算公式（估算，非实测）
# --------------------------------------------------------------------------

def test_token_estimate_formula_exact():
    labels = {f"W{i}": (1 if i < 5 else 0) for i in range(25)}
    rd = _rd_from_docs(labels, [1] * 5 + [0] * 20, chars=100)
    order = list(range(25))
    tok = evaluate.estimate_tokens(rd, order, llm_top_frac=0.2,
                                   batch_size=10, instr_tokens=400,
                                   chars_per_token=4)
    # N=25, M=ceil(0.2*25)=5, C_all=2500, C_topM=500
    # full = ceil(25/10)*400 + ceil(2500/4) = 3*400 + 625 = 1825
    # scout = ceil(5/10)*400 + ceil(500/4) = 1*400 + 125 = 525
    assert tok["method"] == "estimate"
    assert tok["n_pool"] == 25
    assert tok["n_llm_screened"] == 5
    assert tok["full_screen_llm_tokens_est"] == 1825
    assert tok["litscout_llm_tokens_est"] == 525
    assert tok["ratio_litscout_over_full_screen"] == pytest.approx(525 / 1825)
    # 前 5 条都是 included -> 该 f 下召回天花板 100%
    assert tok["recall_ceiling_at_llm_frac"] == pytest.approx(1.0)
    # token 模型参数透传
    assert tok["token_model"]["papers_per_batch"] == 10
    assert tok["token_model"]["shared_instruction_tokens"] == 400


def test_token_estimate_marks_estimate_and_formula():
    labels = {"W0": 1, "W1": 0}
    rd = _rd_from_docs(labels, [1, 0], chars=40)
    tok = evaluate.estimate_tokens(rd, [0, 1], 0.5, 10, 400, 4)
    assert tok["method"] == "estimate"
    assert "ceil(N/B)*I" in tok["formula"]
    assert "估算" in tok["note"]


# --------------------------------------------------------------------------
# 7. local JSONL 模式
# --------------------------------------------------------------------------

def _write_jsonl(path: Path, rows: list) -> Path:
    with open(path, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    return path


def test_local_jsonl_missing_or_invalid_labels_excluded(tmp_path):
    p = _write_jsonl(tmp_path / "c.jsonl", [
        {"id": "a", "title": "deep learning medical imaging", "label": 1},
        {"id": "b", "title": "medical imaging deep learning", "label": "yes"},
        {"id": "c", "title": "protein folding", "label": 0},
        {"id": "d", "title": "no label here"},                     # 缺标签
        {"id": "e", "title": "empty label", "label": ""},           # 非法
        {"id": "f", "title": "other", "label": "exclude"},
        {"id": "g", "title": "bad label", "label": 2},              # 非法
        {"id": "", "title": "no id", "label": 1},                   # 缺 id
    ])
    rd, info = evaluate.load_local_jsonl(p, "deep learning medical imaging")
    assert info["lines_read"] == 8
    assert info["records_missing_or_invalid_label_excluded"] == 3
    assert info["records_missing_id_excluded"] == 1
    assert rd.labeled_records == 4                       # a,b,c,f
    assert rd.labeled_included == 2                      # a,b
    assert rd.labeled_excluded == 2                      # c,f（缺标签的没算负例）
    assert len(rd.docs) == 4


def test_local_jsonl_cli_end_to_end(tmp_path):
    inp = _write_jsonl(tmp_path / "c.jsonl", [
        {"id": "a", "title": "deep learning medical imaging", "label": 1},
        {"id": "b", "title": "medical imaging with deep nets", "label": 1},
        {"id": "c", "title": "history of pottery", "label": 0},
        {"id": "d", "title": "protein folding", "label": 0},
        {"id": "e", "title": "unlabeled external node"},
    ])
    out = tmp_path / "out.json"
    rc = evaluate.main(["--dataset", "local", "--input", str(inp),
                        "--query", "deep learning medical imaging",
                        "--out", str(out)])
    assert rc == 0
    rep = json.loads(out.read_text(encoding="utf-8"))
    assert rep["mode"] == "local"
    assert rep["schema"] == evaluate.SCHEMA
    rev = rep["reviews"][0]
    assert rev["metrics"]["status"] == "reached"
    assert rev["metrics"]["pool_excluded"] == 2           # 只有 c,d
    assert rep["summary"]["n_not_reached_95_recall"] == 0
    assert rep["summary"]["token_estimate"]["method"] == "estimate"
    assert "token_estimate" in rev and "estimate" in rev["token_estimate"]["method"]


def test_local_mode_requires_query(tmp_path):
    inp = _write_jsonl(tmp_path / "c.jsonl", [{"id": "a", "title": "x", "label": 1}])
    with pytest.raises(SystemExit):
        evaluate.main(["--dataset", "local", "--input", str(inp),
                       "--out", str(tmp_path / "o.json")])


# --------------------------------------------------------------------------
# 8. SYNERGY 下载辅助（不联网）
# --------------------------------------------------------------------------

def test_ensure_review_no_download_reports_missing(tmp_path):
    listing = {"X_2020": {"labels.csv": 1, "metadata_publication.json": 2,
                          "works_1.zip": 3, "metadata.json": 4}}
    d, missing = evaluate.ensure_synergy_review(tmp_path, "X_2020", listing,
                                                allow_download=False)
    assert d == tmp_path / evaluate.SYNERGY_PLUS_DIR / "X_2020"
    assert set(missing) == {"labels.csv", "metadata_publication.json", "works_1.zip"}


def test_dataset_level_stats_requires_all_labels(tmp_path):
    # 一个综述的标签已缓存，但清单里还有另一个 -> 返回 None（不虚报全量规模）
    listing = {"A": {"labels.csv": 1}, "B": {"labels.csv": 2}}
    d = tmp_path / evaluate.SYNERGY_PLUS_DIR / "A"
    d.mkdir(parents=True)
    with open(d / "labels.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["openalex_id", "label_included"])
        w.writerow(["https://openalex.org/W1", 1])
    assert evaluate.dataset_level_stats(tmp_path, listing) is None


def test_summarize_aggregates_reached_and_not_reached():
    def mk(key, status, wss, frac, recall, n_pool, n_inc):
        return {
            "review_key": key,
            "pool": {"labeled_records": n_pool, "labeled_included": n_inc,
                     "abstract_coverage": 0.5, "works_unlabeled_excluded": 0,
                     "labeled_without_workfile": 0, "unrankable_no_text": 0,
                     "works_in_files": n_pool},
            "metrics": {
                "status": status, "wss_at_95": wss,
                "screened_at_95_frac": frac, "not_reached_reason": None,
                "pool_included": n_inc, "positive_coverage": 1.0,
                "rankable_records": n_pool,
                "recall_at": {"recall_at_10pct": {"recall": recall},
                              "recall_at_20pct": {"recall": recall},
                              "recall_at_50pct": {"recall": recall}},
            },
            "token_estimate": {
                "n_pool": n_pool, "n_llm_screened": 1,
                "full_screen_llm_tokens_est": 1000,
                "litscout_llm_tokens_est": 100,
                "ratio_litscout_over_full_screen": 0.1,
                "recall_ceiling_at_llm_frac": recall,
                "token_model": {"papers_per_batch": 10,
                                "shared_instruction_tokens": 400,
                                "chars_per_token": 4, "llm_top_frac": 0.1},
            },
        }
    results = [
        mk("A", "reached", 0.5, 0.45, 0.4, 100, 10),
        mk("B", "reached", 0.1, 0.85, 0.2, 200, 20),
        mk("C", "not_reached", None, None, 0.3, 50, 5),
    ]
    s = evaluate.summarize(results, [{"review_key": "D", "reason": "missing"}])
    assert s["n_reviews_evaluated"] == 3
    assert s["n_reviews_skipped"] == 1
    assert s["n_reached_95_recall"] == 2
    assert s["n_not_reached_95_recall"] == 1
    assert s["macro"]["wss_at_95"] == pytest.approx(0.3)       # (0.5+0.1)/2
    assert s["macro"]["screened_frac_at_95"] == pytest.approx(0.65)
    # micro: (0.4*10 + 0.2*20 + 0.3*5)/(10+20+5)
    assert s["micro"]["recall_at_10pct"] == pytest.approx(
        (0.4 * 10 + 0.2 * 20 + 0.3 * 5) / 35)
    assert s["token_estimate"]["method"] == "estimate"
    assert s["token_estimate"]["sum_full_screen_llm_tokens_est"] == 3000
    assert s["token_estimate"]["sum_litscout_llm_tokens_est"] == 300
    assert s["pool_records_total"] == 350
