#!/usr/bin/env python3
"""LitScout V0.1 · Step 2+3+4 SEARCH LOOP — deterministic recursive search.

What this script does (all control flow is plain Python, no agent loop):

  Wave 0   keyword search over the frozen topic.json queries (PyAlex);
  Wave n>0 focused citation snowballing from CONFIRMED papers only;
  every wave: local TF-IDF ranking -> batched LLM screening (10 papers/call)
              -> status update -> stop-rule check.

Stop states (only these four):
  SATURATED     new confirmed papers < 5 AND growth ratio < 3% in one wave
  DEPTH_LIMIT   citation depth reached topic.json max_depth
  BUDGET_LIMIT  API cost / LLM tokens / candidate cap exhausted
  BLOCKED       data source failed or the task cannot continue

State files (all under --workspace):
  topic.json       frozen search plan (written by expand.py)
  lit_graph.sqlite papers + citation edges (db.py)
  run.json         wave, budgets, pagination cursors, stop reason
  events.jsonl     append-only audit log (API calls, LLM batches, decisions)

Usage:
  python scripts/search_loop.py --workspace ./phobol --smoke
  python scripts/search_loop.py --workspace ./phobol --per-query 400
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import db
from expand import LLMClient, LLMError, TopicError, load_topic

RUN_FILE = "run.json"
EVENTS_FILE = "events.jsonl"

SELECT_FIELDS = ("id,doi,title,abstract_inverted_index,publication_year,"
                 "cited_by_count,type,referenced_works")

# Title keywords of generic software / database / benchmark papers: relevant
# maybe, but never worth citation snowballing (see SKILL.md expansion table).
SOFTWARE_TITLE_RE = re.compile(
    r"\b(software|toolkit|tool|package|library|database|dataset|benchmark|"
    r"web server|webserver|pipeline|platform|workflow|api)\b", re.I)

STOPWORDS = {
    "a", "an", "the", "of", "in", "on", "to", "for", "and", "or", "by",
    "from", "with", "via", "as", "at", "is", "are", "be", "using", "use",
    "new", "novel", "toward", "towards", "into", "under", "between",
}


# ==========================================================================
# small utilities
# ==========================================================================

def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _atomic_write(path, text):
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def load_run(workspace):
    path = Path(workspace) / RUN_FILE
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def save_run(workspace, run):
    run["updated_at"] = now_iso()
    _atomic_write(Path(workspace) / RUN_FILE,
                  json.dumps(run, ensure_ascii=False, indent=2) + "\n")


def append_event(workspace, event):
    event = {"ts": now_iso(), **event}
    with open(Path(workspace) / EVENTS_FILE, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(event, ensure_ascii=False) + "\n")


def topic_sha(topic):
    payload = json.dumps(topic, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def invert_abstract(inverted_index):
    """OpenAlex abstract_inverted_index -> plain text."""
    if not inverted_index:
        return None
    positions = []
    for word, idxs in inverted_index.items():
        for idx in idxs:
            positions.append((idx, word))
    if not positions:
        return None
    positions.sort(key=lambda item: item[0])
    return " ".join(word for _, word in positions)


def _tokens(text):
    return [t for t in re.findall(r"[a-z0-9]+", (text or "").lower())
            if t not in STOPWORDS]


def _chunks(items, size):
    for start in range(0, len(items), size):
        yield items[start:start + size]


# ==========================================================================
# OpenAlex client (PyAlex + request-cost meter)
# ==========================================================================

class ClientError(RuntimeError):
    """OpenAlex request failed after retries (-> BLOCKED, never SATURATED)."""


class BudgetExceeded(RuntimeError):
    """A configured budget was exhausted (-> BUDGET_LIMIT)."""


class TaskBlocked(RuntimeError):
    """The task cannot continue for a non-budget reason (-> BLOCKED)."""


class CostMeter:
    """Counts OpenAlex requests and accumulates the USD cost from headers."""

    def __init__(self):
        self.requests = 0
        self.cost_usd = 0.0
        self.last_remaining_usd = None

    def on_response(self, response, *args, **kwargs):  # requests response hook
        self.requests += 1
        try:
            self.cost_usd += float(
                response.headers.get("X-RateLimit-Cost-USD") or 0.0)
            remaining = response.headers.get("X-RateLimit-Remaining-USD")
            if remaining is not None:
                self.last_remaining_usd = float(remaining)
        except (TypeError, ValueError):
            pass
        return response


class PyAlexClient:
    """Thin, testable wrapper around PyAlex (search / batch fetch / citations)."""

    def __init__(self, meter=None, *, max_retries=2, timeout=60):
        try:
            import pyalex
            import pyalex.api as pyalex_api
        except ImportError as exc:  # pragma: no cover - env dependent
            raise ClientError(
                "pyalex is not installed: pip install pyalex") from exc
        self._pyalex = pyalex
        self._api = pyalex_api
        self.meter = meter or CostMeter()
        self.max_retries = max_retries
        self.timeout = timeout

        email = (os.environ.get("LITSCOUT_OPENALEX_EMAIL")
                 or os.environ.get("OPENALEX_EMAIL"))
        if email:
            pyalex.config.email = email
        api_key = os.environ.get("OPENALEX_API_KEY")
        if api_key:
            pyalex.config.api_key = api_key
        pyalex.config.max_retries = max_retries
        self._install_cost_hook()

    # -- plumbing ----------------------------------------------------------
    def _install_cost_hook(self):
        """Attach the cost meter to every requests session PyAlex creates."""
        api = self._api
        if getattr(api, "_litscout_hooked", False):
            api._litscout_meter = self.meter
            return
        original_factory = api._get_requests_session

        def factory():
            session = original_factory()
            session.hooks["response"].append(
                lambda response, *a, **k: api._litscout_meter.on_response(response))
            return session

        api._get_requests_session = factory
        api._litscout_hooked = True
        api._litscout_meter = self.meter

    def _retry(self, fn):
        last = None
        for attempt in range(self.max_retries + 1):
            try:
                return fn()
            except Exception as exc:  # noqa: BLE001 - translated to ClientError
                name = type(exc).__name__
                if name in ("QueryError",):  # bad query: retrying will not help
                    raise ClientError(str(exc)) from exc
                last = exc
                if attempt < self.max_retries:
                    time.sleep(1.5 * (attempt + 1))
        raise ClientError(f"OpenAlex request failed: {type(last).__name__}: {last}")

    # -- public API --------------------------------------------------------
    def search(self, query, *, cursor="*", per_page=100):
        works = self._pyalex.Works()
        res = self._retry(lambda: works.search(query).select(SELECT_FIELDS)
                          .get(per_page=per_page, cursor=cursor))
        return [dict(work) for work in res], dict(res.meta)

    def citations(self, work_id, *, cursor="*", per_page=200):
        works = self._pyalex.Works()
        res = self._retry(lambda: works.filter(cites=work_id)
                          .select(SELECT_FIELDS)
                          .get(per_page=per_page, cursor=cursor))
        return [dict(work) for work in res], dict(res.meta)

    def by_doi(self, doi):
        """Look up a single work by DOI (used for topic.json seed_dois)."""
        works = self._pyalex.Works()
        res = self._retry(lambda: works.filter(doi=doi)
                          .select(SELECT_FIELDS).get(per_page=1))
        return [dict(work) for work in res]

    def fetch(self, work_ids):
        ids = [db.normalize_id(w) or w for w in work_ids][:100]
        if not ids:
            return []
        res = self._retry(lambda: self._pyalex.Works()[ids])
        return [dict(work) for work in res]

    def stats(self):
        return {
            "requests": self.meter.requests,
            "cost_usd": round(self.meter.cost_usd, 6),
            "remaining_usd": self.meter.last_remaining_usd,
        }


def normalize_work(work):
    """OpenAlex work dict -> the fields LitScout stores."""
    work = dict(work)
    work_id = db.normalize_id(work.get("id"))
    if not work_id:
        return None
    title = (work.get("title") or work.get("display_name") or "").strip()
    abstract = work.get("abstract")
    if abstract is None:
        abstract = invert_abstract(work.get("abstract_inverted_index"))
    work_type = (work.get("type") or "").lower()
    refs = []
    for ref in work.get("referenced_works") or []:
        ref_id = db.normalize_id(ref)
        if ref_id:
            refs.append(ref_id)
    return {
        "id": work_id,
        "doi": work.get("doi"),
        "title": title,
        "abstract": abstract,
        "year": work.get("publication_year"),
        "cited_by_count": work.get("cited_by_count"),
        "is_review": 1 if work_type == "review" else 0,
        "referenced_works": refs,
    }


def is_software_like(title):
    return bool(SOFTWARE_TITLE_RE.search(title or ""))


# ==========================================================================
# local TF-IDF ranking (Step 3.1)
# ==========================================================================

def rank_pending(conn, queries, *, weights=(0.7, 0.2, 0.1)):
    """Score every PENDING paper: 0.7*text + 0.2*citation + 0.1*title.

    Returns {paper_id: score}. Scores are written back to papers.score.
    """
    from sklearn.feature_extraction.text import TfidfVectorizer
    from sklearn.metrics.pairwise import cosine_similarity

    pending = conn.execute(
        "SELECT id, title, abstract FROM papers WHERE status = 'PENDING'"
    ).fetchall()
    if not pending:
        return {}
    corpus_rows = conn.execute("SELECT id, title, abstract FROM papers").fetchall()
    corpus = [(row["title"] or "") + " " + (row["abstract"] or "")
              for row in corpus_rows]
    index = {row["id"]: pos for pos, row in enumerate(corpus_rows)}

    try:
        vectorizer = TfidfVectorizer(
            stop_words="english", ngram_range=(1, 2), sublinear_tf=True,
            min_df=1)
        matrix = vectorizer.fit_transform(corpus)
        query_matrix = vectorizer.transform(list(queries))
        sims = cosine_similarity(matrix, query_matrix)
        text_score = sims.max(axis=1) if sims.shape[1] else [0.0] * len(corpus)
    except ValueError:  # empty vocabulary
        text_score = [0.0] * len(corpus)

    confirmed_ids = [row["id"] for row in conn.execute(
        "SELECT id FROM papers WHERE status = 'CONFIRMED'")]
    links = db.citation_links(conn, confirmed_ids)

    query_terms = [_tokens(query) for query in queries]

    scores = {}
    for row in pending:
        pid = row["id"]
        pos = index[pid]
        text = float(text_score[pos]) if len(text_score) else 0.0
        cite = min(1.0, links.get(pid, 0) / 2.0)
        title_tokens = set(_tokens(row["title"]))
        best_title = 0.0
        for terms in query_terms:
            if not terms:
                continue
            hit = sum(1 for term in set(terms) if term in title_tokens)
            best_title = max(best_title, hit / len(set(terms)))
        score = (weights[0] * text + weights[1] * cite
                 + weights[2] * best_title)
        scores[pid] = round(score, 6)

    conn.executemany("UPDATE papers SET score = ? WHERE id = ?",
                     [(score, pid) for pid, score in scores.items()])
    conn.commit()
    return scores


# ==========================================================================
# batched LLM screening (Step 3.2)
# ==========================================================================

class JudgeError(ValueError):
    """The model's screening reply violates the tiny output contract."""


SCREEN_SYSTEM = (
    "You are a strict literature screening assistant for a systematic review. "
    "For each paper decide whether it satisfies the inclusion criteria and none "
    "of the exclusion criteria. Return ONLY a JSON array, no markdown, no "
    "explanations."
)


def build_screen_messages(topic, papers, *, abstract_chars=900):
    inclusion = "\n".join(f"- {item}" for item in topic["inclusion"])
    exclusion = "\n".join(f"- {item}" for item in topic["exclusion"])
    items = []
    for paper in papers:
        abstract = paper["abstract"] or ""
        if len(abstract) > abstract_chars:
            abstract = abstract[:abstract_chars].rstrip() + " ..."
        items.append({"id": paper["id"], "title": paper["title"],
                      "abstract": abstract})
    user = f"""Research topic: {topic['topic']}

Inclusion criteria:
{inclusion}

Exclusion criteria:
{exclusion}

Judge every paper below. Output a JSON array with exactly one object per
paper (any order):
[{{"id": "<paper id>", "keep": 1, "review": 0}}]
- keep: 1 = relevant; 0 = not relevant; null = cannot decide from the given
  title/abstract.
- review: 1 = a human should double-check this borderline case; 0 = confident.
- Use exactly the given id strings. Do not add, drop or merge papers.

Papers:
{json.dumps(items, ensure_ascii=False)}"""
    return [
        {"role": "system", "content": SCREEN_SYSTEM},
        {"role": "user", "content": user},
    ]


def extract_json_array(text):
    """Pull the first balanced JSON array out of a model reply."""
    if not text:
        raise JudgeError("empty model reply")
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start = text.find("[")
    if start < 0:
        raise JudgeError("model reply contains no JSON array")
    depth = 0
    in_string = False
    escape = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start:index + 1])
                except json.JSONDecodeError as exc:
                    raise JudgeError(f"invalid JSON: {exc}") from exc
    raise JudgeError("unbalanced JSON array in model reply")


def _as_keep(value):
    if value is None:
        return None
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)) and int(value) in (0, 1):
        return int(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes", "keep"):
            return 1
        if lowered in ("0", "false", "no", "drop"):
            return 0
        if lowered in ("null", "none", "unknown", ""):
            return None
    raise JudgeError(f"invalid keep value: {value!r}")


def _as_review(value):
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)) and int(value) in (0, 1):
        return int(value)
    if isinstance(value, str) and value.strip() in ("0", "1"):
        return int(value.strip())
    raise JudgeError(f"invalid review value: {value!r}")


def parse_judgements(text, expected_ids):
    """Validate the tiny JSON contract; returns {id: (keep, review)}."""
    payload = extract_json_array(text)
    if not isinstance(payload, list):
        raise JudgeError("reply is not a JSON array")
    expected = set(expected_ids)
    judgements = {}
    for item in payload:
        if not isinstance(item, dict):
            raise JudgeError("array item is not an object")
        raw_id = item.get("id")
        pid = db.normalize_id(raw_id) or (str(raw_id).strip() if raw_id else "")
        if pid not in expected:
            raise JudgeError(f"unknown paper id: {raw_id!r}")
        if pid in judgements:
            raise JudgeError(f"duplicate paper id: {pid}")
        if "keep" not in item:
            raise JudgeError(f"missing keep for {pid}")
        judgements[pid] = (_as_keep(item["keep"]),
                           _as_review(item.get("review", 0)))
    missing = expected - set(judgements)
    if missing:
        raise JudgeError(f"missing {len(missing)} paper ids: "
                         f"{sorted(missing)[:5]}")
    return judgements


def apply_judgements(conn, judgements):
    """Map (keep, review) to the frozen status vocabulary. Never deletes."""
    counts = {"confirmed": 0, "rejected": 0, "deferred": 0, "flagged": 0}
    for pid, (keep, review) in judgements.items():
        if keep is None:
            db.set_decision(conn, pid, "DEFERRED", reason="LLM_UNKNOWN")
            counts["deferred"] += 1
        elif keep == 1 and review == 1:
            db.set_decision(conn, pid, "CONFIRMED", reason="LLM_REVIEW_FLAG")
            counts["confirmed"] += 1
            counts["flagged"] += 1
        elif keep == 1:
            db.set_decision(conn, pid, "CONFIRMED", reason="LLM")
            counts["confirmed"] += 1
        elif review == 1:
            # borderline reject -> keep the review opportunity instead
            db.set_decision(conn, pid, "DEFERRED", reason="LLM_UNCERTAIN_REVIEW")
            counts["deferred"] += 1
        else:
            db.set_decision(conn, pid, "REJECTED", reason="LLM")
            counts["rejected"] += 1
    conn.commit()
    return counts


def _judge_call(llm, messages, max_tokens, totals, *, run=None, workspace=None,
                n_papers=None):
    reply = llm.chat(messages, max_tokens=max_tokens, temperature=0.0)
    usage = reply["usage"]
    totals["calls"] += 1
    totals["prompt_tokens"] += usage["prompt_tokens"]
    totals["completion_tokens"] += usage["completion_tokens"]
    totals["last_usage"] = usage
    if run is not None and workspace is not None:
        # audit every call (including retries) so events.jsonl matches usage
        run["llm"]["calls"] += 1
        run["llm"]["prompt_tokens"] += usage["prompt_tokens"]
        run["llm"]["completion_tokens"] += usage["completion_tokens"]
        run["llm"]["total_tokens"] = (run["llm"]["prompt_tokens"]
                                      + run["llm"]["completion_tokens"])
        append_event(workspace, {
            "type": "llm_call", "wave": run["wave"],
            "n_papers": n_papers,
            "prompt_tokens": usage["prompt_tokens"],
            "completion_tokens": usage["completion_tokens"],
            "finish_reason": reply.get("finish_reason"),
        })
    return reply


def _judge_batch(llm, topic, batch, *, abstract_chars, totals, run=None,
                 workspace=None):
    """One LLM call + at most one repair/retry; raises JudgeError if unusable."""
    expected = [paper["id"] for paper in batch]
    messages = build_screen_messages(topic, batch,
                                     abstract_chars=abstract_chars)
    max_tokens = len(batch) * 120 + 300
    reply = _judge_call(llm, messages, max_tokens, totals, run=run,
                        workspace=workspace, n_papers=len(batch))
    try:
        return parse_judgements(reply["text"], expected)
    except JudgeError as first_error:
        truncated = reply.get("finish_reason") == "length"
        empty = not (reply["text"] or "").strip()
        if truncated or empty:
            # the model spent its output budget on reasoning; give it more room
            retry_messages = messages
            retry_tokens = max_tokens * 2
        else:
            retry_messages = list(messages) + [
                {"role": "assistant", "content": reply["text"]},
                {"role": "user", "content": (
                    f"That reply was invalid: {first_error}. Return the JSON "
                    "array again with exactly one object per paper id.")},
            ]
            retry_tokens = max_tokens
        reply = _judge_call(llm, retry_messages, retry_tokens, totals,
                            run=run, workspace=workspace,
                            n_papers=len(batch))
        try:
            return parse_judgements(reply["text"], expected)
        except JudgeError as second_error:
            raise JudgeError(
                f"unusable LLM reply for {len(expected)} papers "
                f"(first: {first_error}; second: {second_error})"
            ) from second_error


def screen_papers(conn, llm, topic, papers, *, batch_size=10, abstract_chars=900,
                  run=None, workspace=None, guard=None):
    """Screen papers in batches of 10; returns per-paper judgement counts.

    A batch that still fails validation after one retry is split in halves and
    retried, so one pathological abstract can never lose the whole batch's ids.
    """
    totals = {"confirmed": 0, "rejected": 0, "deferred": 0, "flagged": 0,
              "calls": 0, "prompt_tokens": 0, "completion_tokens": 0}
    queue = [list(batch) for batch in _chunks(papers, batch_size)]
    splits = 0
    while queue:
        batch = queue.pop(0)
        if guard is not None:
            guard()
        try:
            judgements = _judge_batch(llm, topic, batch,
                                      abstract_chars=abstract_chars,
                                      totals=totals, run=run,
                                      workspace=workspace)
        except JudgeError:
            if len(batch) == 1 or splits >= args_split_cap(batch_size):
                raise
            middle = len(batch) // 2
            queue[0:0] = [batch[:middle], batch[middle:]]
            splits += 1
            if workspace is not None and run is not None:
                append_event(workspace, {"type": "llm_split",
                                         "wave": run["wave"],
                                         "batch_ids": [p["id"] for p in batch]})
            continue
        outcome = apply_judgements(conn, judgements)
        for key in ("confirmed", "rejected", "deferred", "flagged"):
            totals[key] += outcome[key]
        if run is not None and workspace is not None:
            usage = totals.get("last_usage") or {}
            append_event(workspace, {
                "type": "llm_batch", "wave": run["wave"],
                "n_papers": len(batch),
                "ids": [paper["id"] for paper in batch],
                "keep": sum(1 for _, (k, _r) in judgements.items() if k == 1),
                "drop": sum(1 for _, (k, _r) in judgements.items() if k == 0),
                "unknown": sum(1 for _, (k, _r) in judgements.items() if k is None),
                "last_prompt_tokens": usage.get("prompt_tokens", 0),
                "last_completion_tokens": usage.get("completion_tokens", 0),
            })
            save_run(workspace, run)
    return totals


def args_split_cap(batch_size):
    return max(4, batch_size)


# ==========================================================================
# run state / budget guards
# ==========================================================================

def new_run(topic):
    return {
        "version": 1,
        "topic_sha": topic_sha(topic),
        "status": "RUNNING",
        "stop_reason": None,
        "wave": 0,
        "started_at": now_iso(),
        "updated_at": now_iso(),
        "api": {"requests": 0, "cost_usd": 0.0, "budget_usd": None},
        "llm": {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                "total_tokens": 0, "budget_tokens": None},
        "counts": {},
        "completed_queries": [],
        "query_cursors": {},
        "query_pages": {},
        "seeds_loaded": False,
        "duplicates": 0,
        "screening_queue": [],
        "waves": [],
        "stop": None,
    }


def rebase_baselines(run):
    """Snapshot persisted totals at the start of a run segment.

    Every fresh LLM/OpenAlex client starts its counters at zero; keeping the
    snapshot lets ``refresh_counters`` add new usage on top instead of
    overwriting the spend of earlier (interrupted) segments.
    """
    run["baselines"] = {
        "api": {"requests": run["api"].get("requests", 0),
                "cost_usd": run["api"].get("cost_usd", 0.0)},
        "llm": {"calls": run["llm"].get("calls", 0),
                "prompt_tokens": run["llm"].get("prompt_tokens", 0),
                "completion_tokens": run["llm"].get("completion_tokens", 0),
                "total_tokens": run["llm"].get("total_tokens", 0),
                "cost_usd": run["llm"].get("cost_usd", 0.0)},
    }
    return run


def refresh_counters(run, client=None, llm=None):
    """Refresh usage counters, preserving totals from previous run segments.

    On resume the in-memory client starts at zero, so the persisted totals are
    kept as ``baselines`` and new usage is added on top instead of overwriting.
    """
    baselines = run.get("baselines") or {}
    if client is not None:
        stats = client.stats()
        base = baselines.get("api") or {}
        run["api"]["requests"] = int(base.get("requests", 0)) + stats["requests"]
        run["api"]["cost_usd"] = round(
            float(base.get("cost_usd", 0.0)) + stats["cost_usd"], 6)
        run["api"]["remaining_usd"] = stats.get("remaining_usd")
    if llm is not None:
        usage = llm.usage()
        base = baselines.get("llm") or {}
        run["llm"].update({
            "calls": int(base.get("calls", 0)) + usage["calls"],
            "prompt_tokens": int(base.get("prompt_tokens", 0))
            + usage["prompt_tokens"],
            "completion_tokens": int(base.get("completion_tokens", 0))
            + usage["completion_tokens"],
            "total_tokens": int(base.get("total_tokens", 0))
            + usage["total_tokens"],
            "cost_usd": round(float(base.get("cost_usd", 0.0))
                              + usage["cost_usd"], 6),
            "model": usage["model"],
        })


def guard_budget(run, args, conn):
    total = conn.execute("SELECT COUNT(*) FROM papers").fetchone()[0]
    if run["api"]["cost_usd"] >= args.max_api_cost:
        raise BudgetExceeded(
            f"OpenAlex cost ${run['api']['cost_usd']:.4f} >= "
            f"--max-api-cost {args.max_api_cost}")
    if run["llm"]["total_tokens"] >= args.max_llm_tokens:
        raise BudgetExceeded(
            f"LLM tokens {run['llm']['total_tokens']} >= "
            f"--max-llm-tokens {args.max_llm_tokens}")
    if total >= args.max_candidates:
        raise BudgetExceeded(
            f"candidate pool {total} >= --max-candidates {args.max_candidates}")


def finalize(run, workspace, status, reason, conn=None):
    run["status"] = status
    run["stop_reason"] = reason
    run["stop"] = {"status": status, "reason": reason, "at": now_iso()}
    if conn is not None:
        run["counts"] = db.count_by_status(conn)
    refresh_counters(run)
    save_run(workspace, run)
    append_event(workspace, {"type": "stop", "wave": run["wave"],
                             "status": status, "reason": reason})


# ==========================================================================
# wave 0: keyword retrieval (+ optional seed DOIs from topic.json)
# ==========================================================================

def load_seed_dois(conn, client, topic, run, args, workspace):
    """Resolve topic.json ``seed_dois`` into candidates (depth 0).

    Without this the seed DOIs written by expand.py would be inert. Missing
    seeds are logged, never fatal. Runs once per workspace (``seeds_loaded``).
    """
    if run.get("seeds_loaded"):
        return 0
    seeds = [db.normalize_doi(seed) for seed in (topic.get("seed_dois") or [])]
    seeds = [seed for seed in seeds if seed]
    inserted = 0
    for doi in seeds:
        guard_budget(run, args, conn)
        inserted_before = inserted
        try:
            works = client.by_doi(doi)
        except ClientError as exc:
            append_event(workspace, {"type": "seed_miss", "doi": doi,
                                     "reason": str(exc)[:200]})
            continue
        found = 0
        for work in works:
            normalized = normalize_work(work)
            if not normalized:
                continue
            action = db.upsert_paper(conn, normalized, depth=0)
            if action == "inserted":
                inserted += 1
                db.add_edges(conn, [(normalized["id"], ref)
                                    for ref in normalized["referenced_works"]])
            found += 1
        conn.commit()
        refresh_counters(run, client=client)
        append_event(workspace, {"type": "api_seed", "wave": 0, "doi": doi,
                                 "returned": found,
                                 "inserted": inserted - inserted_before,
                                 "cost_usd": round(client.stats()["cost_usd"], 6)})
    run["seeds_loaded"] = True
    save_run(workspace, run)
    return inserted


def retrieve_queries(conn, client, topic, run, args, workspace):
    per_page = 100 if args.smoke else min(200, args.per_query)
    if args.smoke:
        pages_target = 1
    else:
        pages_target = max(1, math.ceil(args.per_query / per_page))

    for index, query in enumerate(topic["queries"]):
        qid = f"Q{index + 1:02d}"
        if qid in run["completed_queries"]:
            continue
        cursor = run["query_cursors"].get(qid, "*")
        pages_done = run["query_pages"].get(qid, 0)
        while pages_done < pages_target:
            guard_budget(run, args, conn)
            try:
                works, meta = client.search(query, cursor=cursor,
                                            per_page=per_page)
            except ClientError:
                raise
            inserted = merged = 0
            for work in works:
                normalized = normalize_work(work)
                if not normalized:
                    continue
                action = db.upsert_paper(conn, normalized, depth=0)
                if action == "inserted":
                    inserted += 1
                    db.add_edges(conn, [(normalized["id"], ref)
                                        for ref in normalized["referenced_works"]])
                elif action in ("merged_doi", "exists"):
                    merged += 1
            conn.commit()
            run["duplicates"] += merged
            pages_done += 1
            cursor = meta.get("next_cursor")
            run["query_pages"][qid] = pages_done
            run["query_cursors"][qid] = cursor
            refresh_counters(run, client=client)
            save_run(workspace, run)
            append_event(workspace, {
                "type": "api_search", "wave": 0, "query": query, "qid": qid,
                "page": pages_done, "returned": len(works),
                "inserted": inserted, "duplicates": merged,
                "total_available": meta.get("count"),
                "cost_usd": round(client.stats()["cost_usd"], 6),
            })
            if not cursor:
                break
        if qid not in run["completed_queries"]:
            run["completed_queries"].append(qid)
            save_run(workspace, run)


# ==========================================================================
# wave >0: focused citation snowballing
# ==========================================================================

def expand_citations(conn, client, run, args, workspace):
    candidates = db.unexpanded_confirmed(conn, max_depth=args.max_depth)
    forward_budget = args.forward_limit
    expanded = 0
    for paper in candidates:
        guard_budget(run, args, conn)
        pid = paper["id"]
        depth = int(paper["depth"] or 0) + 1
        title = paper["title"] or ""
        if is_software_like(title):
            db.set_expanded(conn, pid)
            append_event(workspace, {"type": "expand_skip", "wave": run["wave"],
                                     "id": pid, "reason": "SOFTWARE_LIKE"})
            continue

        # ---- backward citations (references) ---------------------------
        ref_ids = db.references_of(conn, pid)
        ref_limit = args.refs_review if paper["is_review"] else args.refs_per_paper
        ref_ids = ref_ids[:ref_limit]
        if ref_ids:
            _add_works_by_id(conn, client, ref_ids, depth=depth,
                             run=run, args=args, workspace=workspace)

        # ---- forward citations (citations), bounded --------------------
        if forward_budget > 0:
            limit = (args.citations_review if paper["is_review"]
                     else args.citations_per_paper)
            try:
                works, _meta = client.citations(
                    pid, per_page=min(200, limit))
            except ClientError:
                raise
            added = 0
            for work in works[:limit]:
                normalized = normalize_work(work)
                if not normalized:
                    continue
                action = db.upsert_paper(conn, normalized, depth=depth)
                db.add_edge(conn, normalized["id"], pid)
                if action == "inserted":
                    added += 1
                    db.add_edges(conn, [(normalized["id"], ref)
                                        for ref in normalized["referenced_works"]])
                elif action in ("merged_doi", "exists"):
                    run["duplicates"] += 1
            conn.commit()
            forward_budget -= 1
            refresh_counters(run, client=client)
            append_event(workspace, {
                "type": "api_citations", "wave": run["wave"], "id": pid,
                "returned": len(works), "inserted": added,
                "cost_usd": round(client.stats()["cost_usd"], 6)})

        db.set_expanded(conn, pid)
        expanded += 1
        refresh_counters(run, client=client)
        save_run(workspace, run)
    return expanded


def _add_works_by_id(conn, client, work_ids, *, depth, run, args, workspace):
    """Fetch metadata for ids missing from the DB, in batches of 50."""
    known = {row["id"] for row in conn.execute("SELECT id FROM papers")}
    missing = [wid for wid in work_ids if wid not in known]
    for batch in _chunks(missing, 50):
        guard_budget(run, args, conn)
        try:
            works = client.fetch(batch)
        except ClientError:
            raise
        inserted = 0
        for work in works:
            normalized = normalize_work(work)
            if not normalized:
                continue
            action = db.upsert_paper(conn, normalized, depth=depth)
            if action == "inserted":
                inserted += 1
                db.add_edges(conn, [(normalized["id"], ref)
                                    for ref in normalized["referenced_works"]])
            elif action in ("merged_doi", "exists"):
                run["duplicates"] += 1
        conn.commit()
        refresh_counters(run, client=client)
        append_event(workspace, {
            "type": "api_fetch", "wave": run["wave"], "requested": len(batch),
            "returned": len(works), "inserted": inserted,
            "cost_usd": round(client.stats()["cost_usd"], 6)})
    return len(missing)


# ==========================================================================
# Step 3: rank + screen the current PENDING pool
# ==========================================================================

def select_for_llm(conn, scores, *, fraction, max_papers):
    """Choose which PENDING papers get an LLM judgement.

    Mandatory: missing abstract (never drop for lack of abstract) and papers
    with a citation link to a confirmed paper (review opportunity).
    Optional: highest local scores up to ``fraction`` of the pending pool.
    """
    pending = conn.execute(
        "SELECT id, title, abstract, score FROM papers WHERE status = 'PENDING'"
    ).fetchall()
    if not pending:
        return [], []
    confirmed_ids = [row["id"] for row in conn.execute(
        "SELECT id FROM papers WHERE status = 'CONFIRMED'")]
    links = db.citation_links(conn, confirmed_ids)

    ranked = sorted(pending, key=lambda row: scores.get(row["id"], 0.0),
                    reverse=True)
    target = max(10, int(round(len(pending) * fraction)))
    mandatory = [row for row in ranked
                 if not (row["abstract"] or "").strip() or links.get(row["id"], 0)]
    selected = list(mandatory)
    selected_ids = {row["id"] for row in selected}
    for row in ranked:
        if len(selected) >= target:
            break
        if row["id"] not in selected_ids:
            selected.append(row)
            selected_ids.add(row["id"])
    selected = sorted(selected, key=lambda row: scores.get(row["id"], 0.0),
                      reverse=True)[:max_papers]
    selected_ids = {row["id"] for row in selected}
    deferred = [row for row in ranked if row["id"] not in selected_ids]
    return selected, deferred


def rank_and_screen(conn, llm, topic, run, args, workspace):
    scores = rank_pending(conn, topic["queries"])
    append_event(workspace, {"type": "rank", "wave": run["wave"],
                             "scored": len(scores)})

    pending_ids = {row["id"] for row in conn.execute(
        "SELECT id FROM papers WHERE status = 'PENDING'")}
    # Resume an interrupted screening wave exactly where it stopped: the
    # selection was persisted, so no candidate is silently downgraded to
    # DEFERRED and no paper is judged twice.
    queued = [pid for pid in (run.get("screening_queue") or [])
              if pid in pending_ids]
    if queued:
        papers = [dict(db.get_paper(conn, pid)) for pid in queued]
        append_event(workspace, {"type": "screen_resume", "wave": run["wave"],
                                 "queued": len(papers)})
    else:
        selected, deferred = select_for_llm(
            conn, scores, fraction=args.llm_fraction,
            max_papers=args.max_llm_papers)
        for row in deferred:
            db.set_decision(conn, row["id"], "DEFERRED", reason="LOW_SCORE")
        conn.commit()
        append_event(workspace, {
            "type": "screen_select", "wave": run["wave"],
            "pending": len(scores), "to_llm": len(selected),
            "deferred_low_score": len(deferred)})
        papers = [dict(row) for row in selected]
        run["screening_queue"] = [paper["id"] for paper in papers]
        save_run(workspace, run)

    if not papers:
        run["screening_queue"] = []
        return {"confirmed": 0, "rejected": 0, "deferred": 0, "flagged": 0,
                "calls": 0}
    if llm is None:
        raise TaskBlocked("LLM disabled (--no-llm): screening cannot continue")
    guard_budget(run, args, conn)
    result = screen_papers(conn, llm, topic, papers, batch_size=args.batch_size,
                           abstract_chars=args.abstract_chars,
                           run=run, workspace=workspace,
                           guard=lambda: guard_budget(run, args, conn))
    run["screening_queue"] = []
    refresh_counters(run, llm=llm)
    save_run(workspace, run)
    return result


# ==========================================================================
# main loop
# ==========================================================================

def run_loop(conn, client, llm, topic, run, args, workspace):
    max_depth = min(int(topic.get("max_depth", 2)), args.max_depth)
    if run["status"] in ("SATURATED", "DEPTH_LIMIT"):
        return run
    run["status"] = "RUNNING"
    run["stop"] = None
    run["stop_reason"] = None
    try:
        _wave_loop(conn, client, llm, topic, run, args, workspace, max_depth)
    except BudgetExceeded as exc:
        finalize(run, workspace, "BUDGET_LIMIT", str(exc), conn=conn)
    except TaskBlocked as exc:
        finalize(run, workspace, "BLOCKED", str(exc), conn=conn)
    except (ClientError, JudgeError) as exc:
        finalize(run, workspace, "BLOCKED", str(exc), conn=conn)
    except LLMError as exc:
        finalize(run, workspace, "BLOCKED", f"LLM: {exc}", conn=conn)
    return run


def _wave_loop(conn, client, llm, topic, run, args, workspace, max_depth):
    while True:
        wave = run["wave"]
        run["counts"] = db.count_by_status(conn)
        save_run(workspace, run)
        if wave == 0:
            load_seed_dois(conn, client, topic, run, args, workspace)
            retrieve_queries(conn, client, topic, run, args, workspace)
        else:
            expand_citations(conn, client, run, args, workspace)

        before = db.count_by_status(conn).get("CONFIRMED", 0)
        rank_and_screen(conn, llm, topic, run, args, workspace)
        counts = db.count_by_status(conn)
        after = counts.get("CONFIRMED", 0)
        new = after - before
        ratio = new / max(1, before)
        run["counts"] = counts
        run["waves"].append({"wave": wave, "new_confirmed": new,
                             "total_confirmed": after,
                             "ratio": round(ratio, 6)})
        refresh_counters(run, client=client, llm=llm)
        save_run(workspace, run)
        append_event(workspace, {"type": "wave", "wave": wave,
                                 "new_confirmed": new, "total_confirmed": after,
                                 "ratio": round(ratio, 6), "counts": counts})

        # ---- stop rules (checked only after a wave fully completes) ----
        if wave >= max_depth:
            finalize(run, workspace, "DEPTH_LIMIT",
                     f"citation depth {wave} reached max_depth {max_depth}",
                     conn=conn)
            break
        if (wave >= args.saturation_from_wave
                and new < args.min_new
                and ratio < args.ratio_threshold):
            finalize(run, workspace, "SATURATED",
                     f"wave {wave}: +{new} confirmed, ratio {ratio:.2%} "
                     f"(< {args.min_new} and < {args.ratio_threshold:.1%})",
                     conn=conn)
            break
        run["wave"] = wave + 1
        save_run(workspace, run)
    return run


def _reset_state(workspace):
    for name in (db.DB_NAME, RUN_FILE, EVENTS_FILE):
        path = Path(workspace) / name
        if path.exists():
            path.unlink()


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="LitScout Step 2-4: recursive search, ranking, screening")
    ap.add_argument("--workspace", required=True)
    ap.add_argument("--smoke", action="store_true",
                    help="Top-100 test mode: one page per query")
    ap.add_argument("--per-query", type=int, default=200,
                    help="candidates per query in formal mode (default 200)")
    ap.add_argument("--max-depth", type=int, default=2)
    ap.add_argument("--max-candidates", type=int, default=3000)
    ap.add_argument("--max-api-cost", type=float, default=0.05,
                    help="OpenAlex USD budget for this run (default 0.05)")
    ap.add_argument("--max-llm-tokens", type=int, default=200000)
    ap.add_argument("--llm-fraction", type=float, default=0.15,
                    help="fraction of PENDING papers sent to the LLM (0-1)")
    ap.add_argument("--max-llm-papers", type=int, default=400)
    ap.add_argument("--batch-size", type=int, default=10)
    ap.add_argument("--abstract-chars", type=int, default=900)
    ap.add_argument("--min-new", type=int, default=5)
    ap.add_argument("--ratio-threshold", type=float, default=0.03)
    ap.add_argument("--saturation-from-wave", type=int, default=1)
    ap.add_argument("--refs-per-paper", type=int, default=200)
    ap.add_argument("--refs-review", type=int, default=2000)
    ap.add_argument("--citations-per-paper", type=int, default=200)
    ap.add_argument("--citations-review", type=int, default=200)
    ap.add_argument("--forward-limit", type=int, default=20,
                    help="max papers per wave that get forward-citation calls")
    ap.add_argument("--llm-model", default=None)
    ap.add_argument("--llm-base-url", default=None)
    ap.add_argument("--no-llm", action="store_true",
                    help="ranking-only plumbing test; stops as BLOCKED")
    ap.add_argument("--reset", action="store_true",
                    help="delete lit_graph.sqlite/run.json/events.jsonl first")
    ap.add_argument("--json", action="store_true", help="print run.json at end")
    args = ap.parse_args(argv)

    workspace = Path(args.workspace)
    workspace.mkdir(parents=True, exist_ok=True)
    if args.reset:
        _reset_state(workspace)
        print(f"reset: removed LitScout state under {workspace}")

    try:
        topic = load_topic(workspace)
    except TopicError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if not topic.get("approved"):
        print("error: topic.json is not approved; run expand.py --yes first",
              file=sys.stderr)
        return 2

    run = load_run(workspace)
    if run and run.get("status") in ("SATURATED", "DEPTH_LIMIT"):
        print(f"run already finished: {run['status']} — {run.get('stop_reason')}")
        print("use --reset to start over")
        return 0
    if run and run.get("status") in ("BLOCKED", "BUDGET_LIMIT"):
        print(f"resuming {run['status']} run: {run.get('stop_reason')}")
    if run and run.get("topic_sha") != topic_sha(topic):
        print("error: topic.json changed after this run started; use --reset",
              file=sys.stderr)
        return 2
    if not run:
        run = new_run(topic)

    # Resume bookkeeping: re-base on the persisted totals at the start of every
    # segment, so usage from earlier segments is never overwritten.
    rebase_baselines(run)
    run["api"]["budget_usd"] = args.max_api_cost
    run["llm"]["budget_tokens"] = args.max_llm_tokens
    run["max_candidates"] = args.max_candidates

    conn = db.connect(db.db_path(workspace))
    client = PyAlexClient()
    llm = None
    if not args.no_llm:
        try:
            llm = LLMClient(model=args.llm_model, base_url=args.llm_base_url)
        except LLMError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    args.max_depth = max(1, min(3, args.max_depth))
    print(f"LitScout run: {topic['topic']}")
    print(f"queries: {len(topic['queries'])} | max_depth: "
          f"{min(topic['max_depth'], args.max_depth)} | "
          f"{'smoke (100/query)' if args.smoke else f'{args.per_query}/query'}")
    try:
        run = run_loop(conn, client, llm, topic, run, args, workspace)
    except BudgetExceeded as exc:
        finalize(run, workspace, "BUDGET_LIMIT", str(exc), conn=conn)
    except TaskBlocked as exc:
        finalize(run, workspace, "BLOCKED", str(exc), conn=conn)
    except (ClientError, JudgeError) as exc:
        finalize(run, workspace, "BLOCKED", str(exc), conn=conn)
    except LLMError as exc:
        finalize(run, workspace, "BLOCKED", f"LLM: {exc}", conn=conn)
    except KeyboardInterrupt:
        run["status"] = "RUNNING"
        refresh_counters(run, client=client, llm=llm)
        save_run(workspace, run)
        print("\ninterrupted; state saved — rerun the same command to resume")
        return 130
    finally:
        conn.close()

    refresh_counters(run, client=client, llm=llm)
    save_run(workspace, run)
    summary = {
        "status": run["status"],
        "stop_reason": run["stop_reason"],
        "waves": run["waves"],
        "papers": run["counts"],
        "duplicates": run["duplicates"],
        "api": run["api"],
        "llm": run["llm"],
        "events": str(workspace / EVENTS_FILE),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if args.json:
        print(json.dumps(run, ensure_ascii=False, indent=2))
    return 0 if run["status"] != "BLOCKED" else 1


if __name__ == "__main__":
    sys.exit(main())
