#!/usr/bin/env python3
"""LitScout V0.1 · Step 1 EXPAND — one-shot semantic query expansion.

Input: a natural-language research topic.
Output: ``<workspace>/topic.json`` — a frozen search plan with inclusion /
exclusion criteria, 5–8 precise query clusters and an optional depth.

Design rules (frozen for V0.1):
  * Exactly ONE LLM call. The plan is frozen after user approval; the search
    loop never expands queries on its own (no semantic drift).
  * The LLM is reached through the existing OpenAI-compatible provider route
    (default: the OpenCode Go gateway used by this machine). No new model SDK.
  * Without approval the plan is written with ``"approved": false`` and the
    search loop refuses to run — a human/agent must freeze it explicitly.

Usage:
  python scripts/expand.py --topic "1,3-dipolar cycloaddition reactions" \\
      --workspace ./phobol --yes
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

TOPIC_FILE = "topic.json"

DEFAULT_BASE_URL = "https://opencode.ai/zen/go/v1"
DEFAULT_MODEL = "deepseek-v4.1-flash"

MIN_QUERIES = 5
MAX_QUERIES = 8

API_KEY_ENVS = (
    "LITSCOUT_LLM_API_KEY",
    "OPENCODE_GO_API_KEY",
    "OPENCODE_API_KEY",
    "DEEPSEEK_API_KEY",
    "OPENAI_API_KEY",
)

TOPIC_KEYS = (
    "topic",
    "inclusion",
    "exclusion",
    "queries",
    "seed_dois",
    "max_depth",
    "approved",
)


class LLMError(RuntimeError):
    """The model could not be reached or returned an unusable answer."""


class TopicError(ValueError):
    """The generated search plan violates the frozen topic.json contract."""


# --------------------------------------------------------------------------
# credential resolution
# --------------------------------------------------------------------------

def _dsh_credential(name):
    """Best-effort read of a DSH credential-store ref (optional convenience).

    The DSH store keeps provider keys in ``~/.dsh/.credentials.yaml`` under
    ``refs:``. We parse only that flat mapping with a regex so the script does
    not depend on PyYAML. Missing/unreadable store is not an error.
    """
    path = Path(os.environ.get("DSH_HOME", Path.home() / ".dsh")) / ".credentials.yaml"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    in_refs = False
    for line in text.splitlines():
        if re.match(r"^refs:\s*$", line):
            in_refs = True
            continue
        if in_refs:
            if line and not line.startswith((" ", "\t")):
                break
            m = re.match(r"^\s+" + re.escape(name) + r":\s*[\"']?([^\s\"']+)", line)
            if m:
                return m.group(1)
    return None


def resolve_api_key(explicit=None):
    """Explicit argument → environment → DSH credential store → None."""
    if explicit:
        return explicit
    for env in API_KEY_ENVS:
        value = os.environ.get(env)
        if value:
            return value.strip()
    for env in API_KEY_ENVS:
        value = _dsh_credential(env)
        if value:
            return value.strip()
    return None


# --------------------------------------------------------------------------
# minimal OpenAI-compatible client
# --------------------------------------------------------------------------

class LLMClient:
    """OpenAI-compatible ``/chat/completions`` client with usage accounting.

    Works with the OpenCode Go gateway (which additionally requires a stable
    ``x-opencode-session`` header) and with any plain OpenAI-compatible
    endpoint via ``LITSCOUT_LLM_BASE_URL`` / ``LITSCOUT_LLM_MODEL``.
    """

    def __init__(self, *, base_url=None, api_key=None, model=None,
                 timeout=180, max_retries=2, session_id=None,
                 thinking=None):
        self.base_url = (base_url or os.environ.get("LITSCOUT_LLM_BASE_URL")
                         or DEFAULT_BASE_URL).rstrip("/")
        self.model = model or os.environ.get("LITSCOUT_LLM_MODEL") or DEFAULT_MODEL
        self.api_key = resolve_api_key(api_key)
        if not self.api_key:
            raise LLMError(
                "no LLM API key: set LITSCOUT_LLM_API_KEY (or OPENCODE_GO_API_KEY "
                "/ OPENCODE_API_KEY / DEEPSEEK_API_KEY / OPENAI_API_KEY)"
            )
        self.timeout = timeout
        self.max_retries = max_retries
        self.session_id = session_id or os.environ.get(
            "LITSCOUT_LLM_SESSION") or str(uuid.uuid4())
        # "default" keeps the provider's native reasoning; "disabled" / "low"
        # trade a little accuracy for cheaper calls (screening is run with the
        # default; the knob exists for batch experiments).
        self.thinking = (thinking or os.environ.get("LITSCOUT_LLM_THINKING")
                         or "default").lower()
        self.calls = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.cost_usd = 0.0

    # -- internals ---------------------------------------------------------
    def _headers(self):
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "User-Agent": "lit-organizer-litscout/0.1",
        }
        if "opencode.ai" in self.base_url:
            # Go gateway requirement: stable per-conversation session id.
            headers["x-opencode-session"] = self.session_id
        return headers

    def _body(self, messages, max_tokens, temperature):
        body = {
            "model": self.model,
            "messages": messages,
            "max_tokens": max_tokens,
        }
        if temperature is not None:
            body["temperature"] = temperature
        if self.thinking == "disabled":
            body["thinking"] = {"type": "disabled"}
        elif self.thinking == "low":
            body["reasoning_effort"] = "low"
        return body

    def _post(self, body):
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            self.base_url + "/chat/completions", data=data,
            headers=self._headers(), method="POST")
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    # -- public ------------------------------------------------------------
    def chat(self, messages, *, max_tokens=2000, temperature=None):
        """Return ``{"text", "usage", "raw"}``; retries transient failures."""
        body = self._body(messages, max_tokens, temperature)
        last_error = None
        for attempt in range(self.max_retries + 1):
            try:
                raw = self._post(body)
                choice = (raw.get("choices") or [{}])[0]
                text = (choice.get("message", {}).get("content") or "")
                finish_reason = choice.get("finish_reason")
                usage = raw.get("usage") or {}
                detail = usage.get("opencode") or {}
                cost = float(detail.get("list_cost") or usage.get("cost") or 0.0)
                prompt = int(usage.get("prompt_tokens") or 0)
                completion = int(usage.get("completion_tokens") or 0)
                self.calls += 1
                self.prompt_tokens += prompt
                self.completion_tokens += completion
                self.cost_usd += cost
                return {
                    "text": text,
                    "finish_reason": finish_reason,
                    "usage": {
                        "prompt_tokens": prompt,
                        "completion_tokens": completion,
                        "total_tokens": int(usage.get("total_tokens") or
                                            prompt + completion),
                        "cost_usd": cost,
                        "model": raw.get("model") or self.model,
                    },
                    "raw": raw,
                }
            except urllib.error.HTTPError as exc:
                detail = ""
                try:
                    detail = exc.read().decode("utf-8", "replace")[:400]
                except Exception:  # noqa: BLE001 - best-effort error body
                    pass
                last_error = f"HTTP {exc.code}: {detail}"
                if exc.code in (400, 401, 403, 404):
                    raise LLMError(last_error) from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
            if attempt < self.max_retries:
                time.sleep(1.5 * (attempt + 1))
        raise LLMError(f"LLM request failed after retries: {last_error}")

    def usage(self):
        return {
            "calls": self.calls,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.prompt_tokens + self.completion_tokens,
            "cost_usd": round(self.cost_usd, 6),
            "model": self.model,
        }


# --------------------------------------------------------------------------
# prompt + plan validation
# --------------------------------------------------------------------------

def build_expand_messages(topic, seeds=(), max_queries=MAX_QUERIES):
    """Build the single expansion prompt (kept short on purpose)."""
    system = (
        "You are a research librarian who designs literature search plans. "
        "Return ONLY one JSON object, no markdown, no commentary."
    )
    seed_text = ", ".join(seeds) if seeds else "(none)"
    user = f"""Research topic: {topic}
Seed DOIs: {seed_text}

Design a frozen literature-search plan for this topic. Return strict JSON:
{{
  "topic": "short canonical topic name",
  "inclusion": ["3-6 short criteria that make a paper relevant"],
  "exclusion": ["2-5 short criteria that make a paper irrelevant"],
  "queries": ["5-8 precise search clusters"],
  "seed_dois": [],
  "max_depth": 2,
  "approved": false
}}

Rules for "queries":
- 5 to {max_queries} precise clusters, each a short phrase of 2-5 words that
  can be used directly as an OpenAlex search string.
- One concept per cluster: never concatenate many synonyms into one query.
- Cover parent reaction classes, named reactions, mechanistically distinct
  subclasses, and historical names that a relevant paper might actually use.
- A subclass is NOT a synonym: include it as its own cluster.
- Do not use lone generic words (e.g. "chemistry", "reaction").
- English only, no boolean operators, no quotes.

"exclusion" is advisory context for screening; it must NOT be used as a
global database NOT filter."""
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


def extract_json_object(text):
    """Pull the first balanced JSON object out of a model reply."""
    if not text:
        raise TopicError("empty model reply")
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    if start < 0:
        raise TopicError("model reply contains no JSON object")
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
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[start:index + 1])
                except json.JSONDecodeError as exc:
                    raise TopicError(f"invalid JSON: {exc}") from exc
    raise TopicError("unbalanced JSON object in model reply")


def _clean_strings(values, *, field, max_len=240):
    cleaned = []
    seen = set()
    for value in values or []:
        if not isinstance(value, str):
            continue
        item = re.sub(r"\s+", " ", value).strip().strip('"').strip()
        if not item or len(item) > max_len:
            continue
        key = item.lower()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(item)
    if not cleaned:
        raise TopicError(f"'{field}' must contain at least one non-empty string")
    return cleaned


def validate_plan(plan, *, max_queries=MAX_QUERIES, max_depth=2):
    """Validate/normalize an LLM plan against the frozen topic.json contract."""
    if not isinstance(plan, dict):
        raise TopicError("plan must be a JSON object")
    topic = plan.get("topic")
    if not isinstance(topic, str) or not topic.strip():
        raise TopicError("'topic' must be a non-empty string")

    inclusion = _clean_strings(plan.get("inclusion"), field="inclusion")
    exclusion = _clean_strings(plan.get("exclusion"), field="exclusion")
    queries = _clean_strings(plan.get("queries"), field="queries")

    if len(queries) < MIN_QUERIES:
        raise TopicError(
            f"only {len(queries)} usable queries; need {MIN_QUERIES}-{max_queries}. "
            "Re-run expand.py or edit topic.json manually.")
    if len(queries) > max_queries:
        queries = queries[:max_queries]

    seeds = []
    for value in plan.get("seed_dois") or []:
        if isinstance(value, str) and value.strip():
            seeds.append(value.strip())

    try:
        depth = int(plan.get("max_depth", max_depth))
    except (TypeError, ValueError):
        depth = max_depth
    depth = max(1, min(3, depth))

    return {
        "topic": re.sub(r"\s+", " ", topic).strip(),
        "inclusion": inclusion,
        "exclusion": exclusion,
        "queries": queries,
        "seed_dois": seeds,
        "max_depth": depth,
        "approved": bool(plan.get("approved", False)),
    }


# --------------------------------------------------------------------------
# topic.json persistence
# --------------------------------------------------------------------------

def topic_path(workspace):
    return Path(workspace) / TOPIC_FILE


def load_topic(workspace):
    path = topic_path(workspace)
    if not path.exists():
        raise TopicError(f"no {TOPIC_FILE} in {workspace}; run expand.py first")
    return json.loads(path.read_text(encoding="utf-8"))


def save_topic(workspace, plan, *, approved=False):
    plan = dict(plan)
    plan["approved"] = bool(approved)
    ordered = {key: plan[key] for key in TOPIC_KEYS if key in plan}
    path = topic_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(ordered, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")
    return path


def expand_topic(topic, *, client, seeds=(), max_queries=MAX_QUERIES,
                 max_depth=2):
    """One LLM call → validated plan. Returns ``(plan, usage)``."""
    messages = build_expand_messages(topic, seeds=seeds, max_queries=max_queries)
    reply = client.chat(messages, max_tokens=1600, temperature=0.2)
    plan = validate_plan(extract_json_object(reply["text"]),
                         max_queries=max_queries, max_depth=max_depth)
    return plan, reply["usage"]


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def _print_plan(plan):
    print(f"\ntopic   : {plan['topic']}")
    print(f"depth   : {plan['max_depth']}")
    print("include :")
    for item in plan["inclusion"]:
        print(f"  + {item}")
    print("exclude :")
    for item in plan["exclusion"]:
        print(f"  - {item}")
    print(f"queries : {len(plan['queries'])} clusters")
    for index, query in enumerate(plan["queries"], 1):
        print(f"  Q{index:02d} - {query}")
    if plan["seed_dois"]:
        print(f"seeds   : {', '.join(plan['seed_dois'])}")


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="LitScout Step 1: one-shot semantic query expansion")
    ap.add_argument("--topic", required=True, help="natural-language research topic")
    ap.add_argument("--workspace", default=".", help="workspace directory")
    ap.add_argument("--seed-doi", action="append", default=[],
                    help="optional seed DOI (repeatable)")
    ap.add_argument("--max-queries", type=int, default=MAX_QUERIES)
    ap.add_argument("--max-depth", type=int, default=2)
    ap.add_argument("--model", default=None, help="override LITSCOUT_LLM_MODEL")
    ap.add_argument("--base-url", default=None, help="override LLM base URL")
    ap.add_argument("--yes", action="store_true",
                    help="approve and freeze immediately (non-interactive)")
    ap.add_argument("--force", action="store_true",
                    help="overwrite an already approved topic.json")
    args = ap.parse_args(argv)

    if args.max_queries < MIN_QUERIES or args.max_queries > MAX_QUERIES:
        ap.error(f"--max-queries must be between {MIN_QUERIES} and {MAX_QUERIES}")

    workspace = Path(args.workspace)
    existing_path = topic_path(workspace)
    if existing_path.exists():
        try:
            existing = load_topic(workspace)
        except (json.JSONDecodeError, TopicError) as exc:
            print(f"warning: existing {TOPIC_FILE} unreadable ({exc}); overwriting")
            existing = None
        if existing and existing.get("approved") and not args.force:
            print(f"{existing_path} is already approved and frozen; "
                  "pass --force to replace it", file=sys.stderr)
            return 3

    try:
        client = LLMClient(model=args.model, base_url=args.base_url)
        plan, usage = expand_topic(
            args.topic, client=client, seeds=args.seed_doi,
            max_queries=args.max_queries, max_depth=args.max_depth)
    except (LLMError, TopicError) as exc:
        print(f"expand failed: {exc}", file=sys.stderr)
        return 1

    _print_plan(plan)
    print(f"\nllm: {usage['total_tokens']} tokens "
          f"({usage['prompt_tokens']} in / {usage['completion_tokens']} out), "
          f"model {usage['model']}")

    approved = args.yes
    if not approved:
        if sys.stdin.isatty():
            answer = input("\nApprove and freeze this plan? [y/N] ").strip().lower()
            approved = answer in ("y", "yes")
        else:
            print("\nnot a TTY: plan saved as a draft (approved=false). "
                  "Re-run with --yes to freeze.", file=sys.stderr)

    path = save_topic(workspace, plan, approved=approved)
    print(f"{'frozen' if approved else 'draft'}: {path}")
    if not approved:
        print("search_loop.py refuses to run until topic.json has approved=true")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
