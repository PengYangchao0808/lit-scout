#!/usr/bin/env python3
"""LitScout V0.1 offline test suite.

All tests here are deterministic and network-free: fake OpenAlex and fake LLM
clients stand in for the real services. Real-service behaviour is covered by
the manual smoke test documented in SKILL.md / README.

Run:
  python -m pytest tests/test_pipeline.py -q
"""

import argparse
import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import db  # noqa: E402
import expand  # noqa: E402
import search_loop as sl  # noqa: E402


# ==========================================================================
# fixtures / fakes
# ==========================================================================

def make_work(wid, title, abstract="", doi=None, year=2020, refs=(),
              wtype="article", cited=10):
    return {
        "id": f"https://openalex.org/{wid}",
        "doi": doi,
        "title": title,
        "abstract": abstract,
        "publication_year": year,
        "cited_by_count": cited,
        "type": wtype,
        "referenced_works": [f"https://openalex.org/{r}" for r in refs],
    }


class FakeOpenAlex:
    """Deterministic stand-in for PyAlexClient."""

    def __init__(self, works, queries=None, citations=None):
        self.works = {wid: work for wid, work in works.items()}
        self.queries = queries or {}
        self.citations_map = citations or {}
        self.meter = sl.CostMeter()
        self.search_calls = []
        self.fetch_calls = []
        self.citation_calls = []

    def _charge(self, amount=0.001):
        self.meter.requests += 1
        self.meter.cost_usd += amount

    def search(self, query, *, cursor="*", per_page=100):
        self.search_calls.append((query, cursor))
        self._charge()
        ids = self.queries.get(query, [])
        start = 0 if cursor == "*" else int(cursor)
        page = ids[start:start + per_page]
        next_cursor = str(start + per_page) if start + per_page < len(ids) else None
        return [self.works[i] for i in page], {
            "count": len(ids), "next_cursor": next_cursor}

    def citations(self, work_id, *, cursor="*", per_page=200):
        self.citation_calls.append(work_id)
        self._charge(0.0001)
        ids = self.citations_map.get(work_id, [])
        return [self.works[i] for i in ids[:per_page]], {
            "count": len(ids), "next_cursor": None}

    def fetch(self, work_ids):
        self.fetch_calls.append(list(work_ids))
        self._charge(0.0001)
        found = []
        for wid in work_ids:
            if wid in self.works:
                found.append(self.works[wid])
        return found

    def by_doi(self, doi):
        self._charge(0.0001)
        wanted = db.normalize_doi(doi)
        for work in self.works.values():
            if wanted and db.normalize_doi(work.get("doi")) == wanted:
                return [work]
        return []

    def stats(self):
        return {"requests": self.meter.requests,
                "cost_usd": round(self.meter.cost_usd, 6),
                "remaining_usd": 0.0}


class FakeLLM:
    """Returns valid JSON judgements; can be told to fail once."""

    def __init__(self, judgements=None, fail_first=False, default=(0, 0),
                 empty_first=False, fail_when=None):
        self.judgements = judgements or {}
        self.default = default
        self.fail_first = fail_first
        self.empty_first = empty_first
        self.fail_when = fail_when
        self.calls = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0

    def _judge(self, papers):
        rows = []
        for paper in papers:
            keep, review = self.judgements.get(paper["id"], self.default)
            rows.append({"id": paper["id"], "keep": keep, "review": review})
        return rows

    def _usage(self, payload):
        return {"prompt_tokens": 100 + 20 * len(payload),
                "completion_tokens": 20 * len(payload),
                "total_tokens": 100 + 40 * len(payload),
                "cost_usd": 0.0, "model": "fake"}

    def chat(self, messages, *, max_tokens=2000, temperature=None):
        self.calls += 1
        user = messages[-1]["content"]
        if "Papers:\n" in user:
            payload = json.loads(user.split("Papers:\n", 1)[1])
            self.last_payload = payload
        else:  # repair turn: reuse the batch from the previous message
            payload = getattr(self, "last_payload", [])
        if self.empty_first and self.calls == 1:
            return {"text": "", "finish_reason": "length",
                    "usage": self._usage(payload)}
        if self.fail_first and self.calls == 1:
            text = json.dumps([{"id": payload[0]["id"], "keep": "maybe"}])
        elif self.fail_when and self.fail_when(payload):
            text = json.dumps([{"id": paper["id"], "keep": "maybe"}
                               for paper in payload])
        else:
            text = json.dumps(self._judge(payload))
        self.prompt_tokens += 100 + 20 * len(payload)
        self.completion_tokens += 20 * len(payload)
        return {"text": text, "finish_reason": "stop",
                "usage": self._usage(payload)}

    def usage(self):
        return {"calls": self.calls, "prompt_tokens": self.prompt_tokens,
                "completion_tokens": self.completion_tokens,
                "total_tokens": self.prompt_tokens + self.completion_tokens,
                "cost_usd": 0.0, "model": "fake"}


TOPIC = {
    "topic": "nitrone cycloaddition",
    "inclusion": ["reports a nitrone cycloaddition"],
    "exclusion": ["unrelated reaction"],
    "queries": ["nitrone cycloaddition", "azomethine ylide cycloaddition"],
    "seed_dois": [],
    "max_depth": 2,
    "approved": True,
}

# expand.validate_plan enforces the frozen 5-8 query contract.
VALID_PLAN = dict(TOPIC)
VALID_PLAN["queries"] = [
    "nitrone cycloaddition",
    "azomethine ylide cycloaddition",
    "nitrile oxide cycloaddition",
    "carbonyl ylide cycloaddition",
    "diazo compound cycloaddition",
]


def make_args(**overrides):
    defaults = dict(
        smoke=False, per_query=200, max_depth=2, max_candidates=3000,
        max_api_cost=0.05, max_llm_tokens=200000, llm_fraction=0.15,
        max_llm_papers=400, batch_size=10, abstract_chars=900, min_new=5,
        ratio_threshold=0.03, saturation_from_wave=1, refs_per_paper=200,
        refs_review=2000, citations_per_paper=200, citations_review=200,
        forward_limit=20, llm_model=None, llm_base_url=None, no_llm=False,
    )
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


def setup_workspace(tmp_path, topic=None):
    workspace = Path(tmp_path)
    expand.save_topic(workspace, topic or TOPIC, approved=True)
    conn = db.connect(db.db_path(workspace))
    return workspace, conn


def corpus_for_loop():
    """Two keyword-relevant works, one irrelevant, plus citation neighbours."""
    works = {
        "W1": make_work("W1", "Nitrone cycloaddition to alkenes",
                        "nitrone cycloaddition gives isoxazolidines",
                        doi="https://doi.org/10.1000/a", refs=("W3",)),
        "W2": make_work("W2", "Azomethine ylide cycloaddition",
                        "azomethine ylide cycloaddition makes pyrrolidines",
                        doi="https://doi.org/10.1000/b", refs=("W3", "W4")),
        "W3": make_work("W3", "Unrelated Diels-Alder study",
                        "diels alder reaction of dienes"),
        "W4": make_work("W4", "Nitrone cycloaddition review",
                        "a review of nitrone cycloaddition", wtype="review"),
        "W5": make_work("W5", "Nitrone cycloaddition catalyst",
                        "new catalyst for nitrone cycloaddition"),
        "W6": make_work("W6", "Nitrone cycloaddition natural product",
                        "nitrone cycloaddition in total synthesis"),
        "W7": make_work("W7", "Nitrone cycloaddition mechanism",
                        "mechanistic study of nitrone cycloaddition"),
        "W8": make_work("W8", "Nitrone cycloaddition asymmetric",
                        "asymmetric nitrone cycloaddition"),
        "W9": make_work("W9", "Nitrone cycloaddition flow",
                        "flow nitrone cycloaddition"),
        "W10": make_work("W10", "Nitrone cycloaddition solvent",
                         "solvent effects in nitrone cycloaddition"),
        "W11": make_work("W11", "Nitrone cycloaddition scale-up",
                         "scale up of nitrone cycloaddition"),
    }
    queries = {"nitrone cycloaddition": ["W1", "W2", "W3"]}
    citations = {"W1": ["W5", "W6"], "W2": ["W7", "W8"],
                 "W4": ["W9", "W10", "W11"]}
    judgements = {f"W{i}": (1, 0) for i in range(1, 12)}
    judgements["W3"] = (0, 0)
    return works, queries, citations, judgements


# ==========================================================================
# db.py
# ==========================================================================

class TestDb:
    def test_normalize_doi(self):
        assert db.normalize_doi("https://doi.org/10.1021/JA00527A032") == \
            "10.1021/ja00527a032"
        assert db.normalize_doi("doi:10.1000/ABC") == "10.1000/abc"
        assert db.normalize_doi("  10.1000/x  ") == "10.1000/x"
        assert db.normalize_doi("not-a-doi") is None
        assert db.normalize_doi("") is None
        assert db.normalize_doi(None) is None

    def test_normalize_id(self):
        assert db.normalize_id("https://openalex.org/W123") == "W123"
        assert db.normalize_id("w123") == "W123"
        assert db.normalize_id("W123") == "W123"
        assert db.normalize_id("nope") is None

    def test_upsert_dedupes_by_id_and_doi(self, tmp_path):
        conn = db.connect(tmp_path / "t.sqlite")
        work = make_work("W1", "A", doi="https://doi.org/10.1000/x")
        assert db.upsert_paper(conn, work) == "inserted"
        assert db.upsert_paper(conn, work) == "exists"
        # same DOI under a different OpenAlex id must merge, not duplicate
        other = make_work("W2", "A (duplicate record)",
                          doi="https://doi.org/10.1000/X")
        assert db.upsert_paper(conn, other) == "merged_doi"
        assert conn.execute("SELECT COUNT(*) FROM papers").fetchone()[0] == 1
        conn.close()

    def test_upsert_fills_missing_metadata(self, tmp_path):
        conn = db.connect(tmp_path / "t.sqlite")
        db.upsert_paper(conn, make_work("W1", "A"))
        db.upsert_paper(conn, make_work("W1", "A", abstract="filled later",
                                        doi="https://doi.org/10.1000/x"))
        row = db.get_paper(conn, "W1")
        assert row["abstract"] == "filled later"
        assert row["doi"] == "10.1000/x"
        conn.close()

    def test_edges_and_citation_links(self, tmp_path):
        conn = db.connect(tmp_path / "t.sqlite")
        for wid in ("W1", "W2", "W3"):
            db.upsert_paper(conn, make_work(wid, wid))
        db.add_edges(conn, [("W1", "W2"), ("W2", "W3")])
        db.add_edges(conn, [("W1", "W2")])  # duplicate ignored
        assert db.references_of(conn, "W1") == ["W2"]
        assert db.citations_of(conn, "W2") == ["W1"]
        links = db.citation_links(conn, ["W1"])
        assert links["W2"] == 1
        conn.close()

    def test_decisions_never_delete(self, tmp_path):
        conn = db.connect(tmp_path / "t.sqlite")
        db.upsert_paper(conn, make_work("W1", "A"))
        db.set_decision(conn, "W1", "DEFERRED", score=0.1, reason="LOW_SCORE")
        row = db.get_paper(conn, "W1")
        assert row["status"] == "DEFERRED" and row["score"] == 0.1
        counts = db.count_by_status(conn)
        assert counts["DEFERRED"] == 1 and counts["TOTAL"] == 1
        conn.close()


# ==========================================================================
# expand.py
# ==========================================================================

class TestExpand:
    def test_validate_plan_accepts_contract(self):
        result = expand.validate_plan(VALID_PLAN)
        assert result["approved"] is True
        assert len(result["queries"]) == 5

    def test_validate_plan_needs_five_queries(self):
        plan = dict(VALID_PLAN)
        plan["queries"] = ["a", "b", "c", "d"]
        with pytest.raises(expand.TopicError):
            expand.validate_plan(plan)

    def test_validate_plan_dedupes_and_clamps(self):
        plan = dict(VALID_PLAN)
        plan["queries"] = ["A reaction", "a reaction", "b reaction", "c reaction",
                           "d reaction", "e reaction", "f reaction", "g reaction",
                           "h reaction"]
        plan["max_depth"] = 99
        result = expand.validate_plan(plan, max_queries=8)
        assert result["queries"][0] == "A reaction"
        assert len(result["queries"]) == 8
        assert result["max_depth"] == 3

    def test_extract_json_object_with_fence_and_prose(self):
        text = 'Sure!\n```json\n{"topic": "x", "queries": []}\n```\n'
        assert expand.extract_json_object(text)["topic"] == "x"
        with pytest.raises(expand.TopicError):
            expand.extract_json_object("no json here")

    def test_save_load_topic_freeze(self, tmp_path):
        path = expand.save_topic(tmp_path, TOPIC, approved=False)
        assert path.name == "topic.json"
        assert expand.load_topic(tmp_path)["approved"] is False
        expand.save_topic(tmp_path, TOPIC, approved=True)
        assert expand.load_topic(tmp_path)["approved"] is True
        keys = json.loads(path.read_text(encoding="utf-8")).keys()
        assert set(keys) == set(expand.TOPIC_KEYS)

    def test_build_expand_messages_mentions_rules(self):
        messages = expand.build_expand_messages("topic x")
        joined = " ".join(m["content"] for m in messages)
        assert "5 to 8" in joined and "subclass" in joined.lower()

    def test_expand_topic_uses_one_llm_call(self, monkeypatch):
        class OneShot:
            def __init__(self):
                self.calls = 0

            def chat(self, messages, **kwargs):
                self.calls += 1
                plan = dict(VALID_PLAN)
                plan["approved"] = False
                return {"text": json.dumps(plan),
                        "usage": {"prompt_tokens": 10, "completion_tokens": 20,
                                  "total_tokens": 30, "cost_usd": 0.0,
                                  "model": "fake"}}

        client = OneShot()
        plan, usage = expand.expand_topic("nitrone", client=client)
        assert client.calls == 1
        assert usage["total_tokens"] == 30
        assert plan["topic"] == VALID_PLAN["topic"]


# ==========================================================================
# local ranking + LLM contract
# ==========================================================================

class TestRanking:
    def test_relevant_titles_rank_first(self, tmp_path):
        conn = db.connect(tmp_path / "t.sqlite")
        relevant = make_work("W1", "Nitrone cycloaddition of alkenes",
                             "nitrone cycloaddition isoxazolidine")
        irrelevant = make_work("W2", "Diels Alder reaction of dienes",
                               "diels alder cycloaddition diene")
        db.upsert_paper(conn, relevant)
        db.upsert_paper(conn, irrelevant)
        scores = sl.rank_pending(conn, ["nitrone cycloaddition"])
        assert scores["W1"] > scores["W2"]
        conn.close()

    def test_citation_link_lifts_score(self, tmp_path):
        conn = db.connect(tmp_path / "t.sqlite")
        for wid in ("W1", "W2"):
            db.upsert_paper(conn, make_work(wid, "nitrone cycloaddition"))
        db.set_decision(conn, "W1", "CONFIRMED")
        db.add_edge(conn, "W2", "W1")
        scores = sl.rank_pending(conn, ["nitrone cycloaddition"])
        assert scores["W2"] > 0.2  # citation component is 0.2 * 1.0
        conn.close()

    def test_missing_abstract_and_linked_are_selected(self, tmp_path):
        conn = db.connect(tmp_path / "t.sqlite")
        for index in range(20):
            db.upsert_paper(conn, make_work(
                f"W{index}", f"unrelated paper {index}", "text about enzymes"))
        db.upsert_paper(conn, make_work("W90", "no abstract paper", ""))
        db.set_decision(conn, "W0", "CONFIRMED")
        db.add_edge(conn, "W90", "W0")
        scores = sl.rank_pending(conn, ["nitrone cycloaddition"])
        selected, deferred = sl.select_for_llm(conn, scores, fraction=0.1,
                                               max_papers=400)
        selected_ids = {row["id"] for row in selected}
        assert "W90" in selected_ids  # missing abstract -> mandatory review
        assert len(deferred) > 0
        conn.close()


class TestJudgeContract:
    def test_parse_valid(self):
        text = json.dumps([{"id": "W1", "keep": 1, "review": 0},
                           {"id": "W2", "keep": None, "review": 1}])
        out = sl.parse_judgements(text, ["W1", "W2"])
        assert out["W1"] == (1, 0)
        assert out["W2"] == (None, 1)

    def test_parse_accepts_string_and_bool_values(self):
        text = json.dumps([{"id": "W1", "keep": "1", "review": False}])
        assert sl.parse_judgements(text, ["W1"])["W1"] == (1, 0)

    @pytest.mark.parametrize("payload", [
        [{"id": "W1", "keep": 1, "review": 0}],                      # missing id
        [{"id": "W1", "keep": 1, "review": 0},
         {"id": "W1", "keep": 0, "review": 0}],                      # duplicate
        [{"id": "W9", "keep": 1, "review": 0}],                      # unknown
        [{"id": "W1", "keep": 7, "review": 0}],                      # bad keep
        [{"id": "W1", "review": 0}],                                 # no keep
    ])
    def test_parse_rejects_bad_payloads(self, payload):
        with pytest.raises(sl.JudgeError):
            sl.parse_judgements(json.dumps(payload), ["W1", "W2"])

    def test_apply_judgements_mapping(self, tmp_path):
        conn = db.connect(tmp_path / "t.sqlite")
        for wid in ("W1", "W2", "W3", "W4", "W5"):
            db.upsert_paper(conn, make_work(wid, wid))
        counts = sl.apply_judgements(conn, {
            "W1": (1, 0), "W2": (1, 1), "W3": (0, 0),
            "W4": (0, 1), "W5": (None, 0)})
        assert db.get_paper(conn, "W1")["status"] == "CONFIRMED"
        assert db.get_paper(conn, "W2")["reason"] == "LLM_REVIEW_FLAG"
        assert db.get_paper(conn, "W3")["status"] == "REJECTED"
        assert db.get_paper(conn, "W4")["status"] == "DEFERRED"
        assert db.get_paper(conn, "W5")["status"] == "DEFERRED"
        assert counts == {"confirmed": 2, "rejected": 1, "deferred": 2,
                          "flagged": 1}
        conn.close()

    def test_batch_size_and_repair_retry(self, tmp_path):
        conn = db.connect(tmp_path / "t.sqlite")
        papers = []
        for index in range(25):
            wid = f"W{index}"
            db.upsert_paper(conn, make_work(wid, f"nitrone cycloaddition {index}"))
            papers.append(dict(db.get_paper(conn, wid)))
        llm = FakeLLM(fail_first=True)
        totals = sl.screen_papers(conn, llm, TOPIC, papers, batch_size=10)
        assert llm.calls == 4  # 3 batches + 1 repair retry
        assert totals["confirmed"] == 0 and totals["rejected"] == 25
        conn.close()

    def test_empty_reply_retries_with_more_output_budget(self, tmp_path):
        conn = db.connect(tmp_path / "t.sqlite")
        papers = []
        for index in range(3):
            wid = f"W{index}"
            db.upsert_paper(conn, make_work(wid, f"nitrone cycloaddition {index}"))
            papers.append(dict(db.get_paper(conn, wid)))
        llm = FakeLLM(empty_first=True, judgements={f"W{i}": (1, 0)
                                                    for i in range(3)})
        totals = sl.screen_papers(conn, llm, TOPIC, papers, batch_size=10)
        assert llm.calls == 2  # one empty reply + one successful retry
        assert totals["confirmed"] == 3
        conn.close()

    def test_persistent_failure_splits_batch_until_ids_are_not_lost(self, tmp_path):
        conn = db.connect(tmp_path / "t.sqlite")
        papers = []
        for index in range(4):
            wid = f"W{index}"
            db.upsert_paper(conn, make_work(wid, f"nitrone cycloaddition {index}"))
            papers.append(dict(db.get_paper(conn, wid)))
        # the model only handles single-paper batches in this scenario
        llm = FakeLLM(fail_when=lambda payload: len(payload) > 1,
                      judgements={f"W{i}": (1, 0) for i in range(4)})
        totals = sl.screen_papers(conn, llm, TOPIC, papers, batch_size=4)
        assert totals["confirmed"] == 4
        assert conn.execute(
            "SELECT COUNT(*) FROM papers WHERE status='CONFIRMED'").fetchone()[0] == 4
        conn.close()

    def test_screening_queue_resumes_without_reselecting(self, tmp_path):
        conn = db.connect(tmp_path / "t.sqlite")
        for index in range(20):
            db.upsert_paper(conn, make_work(f"W{index}",
                                            f"nitrone cycloaddition {index}"))
        run = sl.new_run(TOPIC)
        # a previous wave had already persisted a selection of two papers
        run["screening_queue"] = ["W3", "W7"]
        args = make_args()
        llm = FakeLLM({f"W{i}": (1, 0) for i in range(20)})
        sl.rank_and_screen(conn, llm, TOPIC, run, args, Path(tmp_path))
        assert {row["id"] for row in conn.execute(
            "SELECT id FROM papers WHERE status='CONFIRMED'")} == {"W3", "W7"}
        # every other candidate is still PENDING (no silent LOW_SCORE deferral)
        assert conn.execute(
            "SELECT COUNT(*) FROM papers WHERE status='PENDING'").fetchone()[0] == 18
        assert run["screening_queue"] == []
        conn.close()


# ==========================================================================
# full deterministic loop
# ==========================================================================

class TestRunLoop:
    def _run(self, tmp_path, **arg_overrides):
        workspace, conn = setup_workspace(tmp_path)
        works, queries, citations, judgements = corpus_for_loop()
        client = FakeOpenAlex(works, queries, citations)
        llm = FakeLLM(judgements)
        args = make_args(**arg_overrides)
        run = sl.new_run(TOPIC)
        result = sl.run_loop(conn, client, llm, TOPIC, run, args, workspace)
        return workspace, conn, client, llm, result

    def test_depth_limit(self, tmp_path):
        workspace, conn, client, llm, run = self._run(tmp_path, max_depth=2)
        assert run["status"] == "DEPTH_LIMIT"
        assert run["wave"] == 2
        assert run["counts"]["CONFIRMED"] >= 2
        # every confirmed paper below max_depth was expanded exactly once;
        # papers discovered at the depth limit legitimately stay unexpanded
        assert conn.execute(
            "SELECT COUNT(*) FROM papers WHERE status='CONFIRMED' "
            "AND expanded=0 AND depth < 2"
        ).fetchone()[0] == 0
        # run.json + events.jsonl written
        assert (workspace / "run.json").exists()
        assert (workspace / "events.jsonl").read_text(encoding="utf-8").strip()
        conn.close()

    def test_saturation(self, tmp_path):
        workspace, conn = setup_workspace(tmp_path)
        # wave 0 confirms exactly 2, wave 1 adds 0 new confirmed
        works = {
            "W1": make_work("W1", "nitrone cycloaddition A", refs=("W3",)),
            "W2": make_work("W2", "nitrone cycloaddition B", refs=("W3",)),
            "W3": make_work("W3", "unrelated chemistry"),
        }
        client = FakeOpenAlex(
            works, {"nitrone cycloaddition": ["W1", "W2"]},
            {"W1": [], "W2": []})
        llm = FakeLLM({"W1": (1, 0), "W2": (1, 0), "W3": (0, 0)})
        run = sl.run_loop(conn, client, llm, TOPIC, sl.new_run(TOPIC),
                          make_args(), Path(tmp_path))
        assert run["status"] == "SATURATED"
        assert run["waves"][-1]["new_confirmed"] == 0
        conn.close()

    def test_budget_limit_saves_state(self, tmp_path):
        workspace, conn = setup_workspace(tmp_path)
        works, queries, citations, judgements = corpus_for_loop()
        client = FakeOpenAlex(works, queries, citations)
        llm = FakeLLM(judgements)
        run = sl.run_loop(conn, client, llm, TOPIC, sl.new_run(TOPIC),
                          make_args(max_api_cost=0.0015), Path(tmp_path))
        assert run["status"] == "BUDGET_LIMIT"
        saved = json.loads((workspace / "run.json").read_text(encoding="utf-8"))
        assert saved["status"] == "BUDGET_LIMIT"
        assert saved["counts"]["TOTAL"] > 0
        conn.close()

    def test_resume_does_not_refetch_completed_queries(self, tmp_path):
        workspace, conn = setup_workspace(tmp_path)
        works, queries, citations, judgements = corpus_for_loop()
        client = FakeOpenAlex(works, queries, citations)
        llm = FakeLLM(judgements)
        # first run stops on the API budget after wave 0
        run = sl.run_loop(conn, client, llm, TOPIC, sl.new_run(TOPIC),
                          make_args(max_api_cost=0.0015), Path(tmp_path))
        assert run["status"] == "BUDGET_LIMIT"
        calls_before = len(client.search_calls)
        assert calls_before >= 1

        # resume with a larger budget: completed queries must not be refetched
        resumed = json.loads((workspace / "run.json").read_text(encoding="utf-8"))
        resumed["status"] = "RUNNING"
        client2 = FakeOpenAlex(works, queries, citations)
        llm2 = FakeLLM(judgements)
        result = sl.run_loop(conn, client2, llm2, TOPIC, resumed,
                             make_args(max_api_cost=1.0), Path(tmp_path))
        assert result["status"] == "DEPTH_LIMIT"
        assert client2.search_calls == []  # all queries already completed
        total = conn.execute("SELECT COUNT(*) FROM papers").fetchone()[0]
        assert total == len(works)
        conn.close()

    def test_software_like_papers_not_expanded(self, tmp_path):
        workspace, conn = setup_workspace(tmp_path)
        works = {
            "W1": make_work("W1", "Open-source software toolkit for chemistry",
                            "a software package", refs=("W2",)),
            "W2": make_work("W2", "nitrone cycloaddition"),
        }
        client = FakeOpenAlex(works, {"nitrone cycloaddition": ["W1"]})
        llm = FakeLLM({"W1": (1, 0)})
        run = sl.run_loop(conn, client, llm, TOPIC, sl.new_run(TOPIC),
                          make_args(), Path(tmp_path))
        assert client.citation_calls == []  # software paper not snowballed
        assert run["status"] in ("SATURATED", "DEPTH_LIMIT")
        conn.close()

    def test_blocked_run_can_resume(self, tmp_path):
        workspace, conn = setup_workspace(tmp_path)
        works, queries, citations, judgements = corpus_for_loop()
        client = FakeOpenAlex(works, queries, citations)
        llm = FakeLLM(judgements)
        run = sl.new_run(TOPIC)
        run["status"] = "BLOCKED"
        run["stop_reason"] = "LLM screening failed twice"
        result = sl.run_loop(conn, client, llm, TOPIC, run, make_args(),
                             Path(tmp_path))
        assert result["status"] == "DEPTH_LIMIT"
        assert result["stop_reason"].startswith("citation depth")
        conn.close()

    def test_seed_dois_are_resolved_into_candidates(self, tmp_path):
        workspace, conn = setup_workspace(tmp_path)
        works = {
            "W20": make_work("W20", "nitrone cycloaddition seed paper",
                             doi="https://doi.org/10.1000/seed"),
            "W21": make_work("W21", "nitrone cycloaddition other"),
        }
        topic = dict(TOPIC)
        topic["seed_dois"] = ["10.1000/seed"]
        client = FakeOpenAlex(works, {"nitrone cycloaddition": ["W21"]})
        llm = FakeLLM({"W20": (1, 0), "W21": (1, 0)})
        run = sl.run_loop(conn, client, llm, topic, sl.new_run(topic),
                          make_args(), Path(tmp_path))
        assert run["seeds_loaded"] is True
        assert db.get_paper(conn, "W20") is not None
        assert db.get_paper(conn, "W20")["depth"] == 0
        events = [json.loads(line) for line in
                  (Path(tmp_path) / "events.jsonl").read_text(
                      encoding="utf-8").splitlines()]
        assert any(event["type"] == "api_seed" for event in events)
        assert run["status"] in ("SATURATED", "DEPTH_LIMIT")
        conn.close()

    def test_llm_call_events_cover_every_call(self, tmp_path):
        workspace, conn = setup_workspace(tmp_path)
        papers = []
        for index in range(5):
            wid = f"W{index}"
            db.upsert_paper(conn, make_work(wid, f"nitrone cycloaddition {index}"))
            papers.append(dict(db.get_paper(conn, wid)))
        run = sl.new_run(TOPIC)
        llm = FakeLLM(fail_first=True)
        sl.screen_papers(conn, llm, TOPIC, papers, batch_size=5,
                         run=run, workspace=workspace)
        events = [json.loads(line) for line in
                  (workspace / "events.jsonl").read_text(
                      encoding="utf-8").splitlines()]
        calls = [event for event in events if event["type"] == "llm_call"]
        assert len(calls) == llm.calls == 2  # 1 failed + 1 repaired call
        assert sum(event["prompt_tokens"] for event in calls) == \
            llm.prompt_tokens
        conn.close()


class TestUsageAccounting:
    def test_resume_rebases_and_accumulates_budgets(self):
        run = sl.new_run(TOPIC)
        run["api"].update({"requests": 5, "cost_usd": 0.005})
        run["llm"].update({"calls": 3, "prompt_tokens": 100,
                           "completion_tokens": 50, "total_tokens": 150,
                           "cost_usd": 0.01})
        sl.rebase_baselines(run)

        client = FakeOpenAlex({}, {})
        client.meter.requests = 2
        client.meter.cost_usd = 0.002
        llm = FakeLLM()
        llm.calls = 1
        llm.prompt_tokens = 20
        llm.completion_tokens = 10
        sl.refresh_counters(run, client=client, llm=llm)

        assert run["api"]["requests"] == 7
        assert abs(run["api"]["cost_usd"] - 0.007) < 1e-9
        assert run["llm"]["calls"] == 4
        assert run["llm"]["total_tokens"] == 180
        assert abs(run["llm"]["cost_usd"] - 0.01) < 1e-9


class TestTopicFreezeGate:
    def test_search_loop_refuses_unapproved_topic(self, tmp_path):
        expand.save_topic(tmp_path, TOPIC, approved=False)
        code = sl.main(["--workspace", str(tmp_path), "--no-llm"])
        assert code == 2

    def test_search_loop_refuses_changed_topic(self, tmp_path):
        workspace, conn = setup_workspace(tmp_path)
        conn.close()
        run = sl.new_run(TOPIC)
        run["topic_sha"] = "deadbeefdeadbeef"
        sl.save_run(workspace, run)
        code = sl.main(["--workspace", str(workspace), "--no-llm"])
        assert code == 2
