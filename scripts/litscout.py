#!/usr/bin/env python3
"""LitScout V0.2 · unified deterministic CLI (DSH-native toolbox).

Design (frozen for V0.2):
  * DSH (the agent) owns scientific semantics/decisions; this CLI owns batch
    execution, the state machine and data validation.
  * One workspace directory holds: topic.json, lit_graph.sqlite (two tables),
    run.json, events.jsonl, batches/, archive/, reads/, reports/, exports/.
  * Only two SQLite tables (papers, edges). Every label/evidence change and
    full-text upgrade is appended to events.jsonl.
  * No new DB/vector store/multi-agent framework. `batch-screen` is an optional
    L1 LLM path for >1000-item backlogs and SYNERGY-style benchmarks only.

Commands:
  add-leads        Persist DSH-native-search leads (DOI/title dedupe, events)
  acq-queue        Export PENDING full-text DOIs (acquisition state decoupled)
  acq-bridge       Ingest PDFs from the existing download skill; mark failures
  fulltext-fetch   queue -> existing download.py -> bridge (thin wrapper)
  expand            One-shot semantic query expansion -> frozen topic.json
  search            Keyword retrieval (PyAlex), skips already-run queries
  expand-citations  Graded citation snowballing from screened papers
  next-batch        Emit the next screening batch for DSH (no hard cutoff)
  apply-screening   Validate + apply DSH screening JSON (schema + quote check)
  batch-screen      Optional LLM batch screening (L1 backlog path)
  fetch             Legacy multi-source fetcher (demoted; fulltext-fetch first)
  read-bundle       R1/R2/R3 reading slices with [Page N] anchors
  save-digest       Validate + save a Paper Card digest (7 fields)
  export            coverage.csv / library.bib / chemex_manifest.jsonl
  status            Workspace state summary

Usage:
  python scripts/litscout.py --workspace ./phobol add-leads --input leads.jsonl
  python scripts/litscout.py --workspace ./phobol fulltext-fetch --limit 40
  python scripts/litscout.py --workspace ./phobol status
"""

from __future__ import annotations

import argparse
import json
import sys
import types
from datetime import datetime, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import db  # noqa: E402


# ==========================================================================
# shared helpers
# ==========================================================================

def workspace_paths(workspace):
    ws = Path(workspace).resolve()
    return {
        "workspace": ws,
        "db": db.db_path(ws),
        "topic": ws / "topic.json",
        "run": ws / "run.json",
        "events": ws / "events.jsonl",
        "batches": ws / "batches",
        "archive": ws / "archive",
        "reads": ws / "reads",
        "reports": ws / "reports",
        "exports": ws / "exports",
    }


def open_workspace(workspace):
    paths = workspace_paths(workspace)
    paths["workspace"].mkdir(parents=True, exist_ok=True)
    conn = db.connect(paths["db"])
    return conn, paths


def print_json(payload):
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def require_file(path, what):
    if not Path(path).exists():
        raise SystemExit(f"{what} not found: {path}")
    return Path(path)


def append_event(workspace, event):
    event = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
             **event}
    with open(Path(workspace) / "events.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, ensure_ascii=False) + "\n")
    return event


# ==========================================================================
# expand
# ==========================================================================

def cmd_expand(args):
    import expand
    return expand.main([
        "--topic", args.topic,
        "--workspace", args.workspace,
        *(["--yes"] if args.yes else []),
        *(["--force"] if args.force else []),
        *(["--max-queries", str(args.max_queries)] if args.max_queries else []),
        *(["--max-depth", str(args.max_depth)] if args.max_depth else []),
        *(["--model", args.model] if args.model else []),
    ])


# ==========================================================================
# search
# ==========================================================================

def _load_topic(workspace):
    import expand
    return expand.load_topic(workspace)


def cmd_search(args):
    """Keyword retrieval into the frozen workspace DB.

    Same query strings are never re-run unless --force is given (V0.1 state in
    run.json is reused); new targeted queries from read-after-search leads are
    allowed and tagged in events.jsonl.
    """
    import search_loop as sl
    import expand

    conn, paths = open_workspace(args.workspace)
    topic = _load_topic(paths["workspace"])
    run = sl.load_run(paths["workspace"]) or sl.new_run(topic)
    sl.rebase_baselines(run)

    if args.query:
        tag = args.tag or "targeted"
        queries = [{"query": q, "qid": f"X{tag}-{i + 1:02d}", "tag": tag}
                   for i, q in enumerate(args.query)]
    else:
        queries = [{"query": q, "qid": f"Q{i + 1:02d}", "tag": "topic"}
                   for i, q in enumerate(topic["queries"])]

    client = sl.PyAlexClient()
    # --max-api-cost is a *segment* budget for this CLI invocation, not the
    # historical total stored in run.json (which may already exceed it).
    segment_base = float(run["api"].get("cost_usd") or 0.0)
    budget = types.SimpleNamespace(
        max_api_cost=segment_base + args.max_api_cost,
        max_llm_tokens=10 ** 12,
        max_candidates=args.max_candidates)
    per_page = 100 if args.smoke else min(200, args.per_query)
    pages_target = 1 if args.smoke else max(1, -(-args.per_query // per_page))
    added_total = 0

    for item in queries:
        qid, query = item["qid"], item["query"]
        if qid in run["completed_queries"] and not args.force:
            print(f"skip  {qid} (already retrieved; --force to repeat): {query}")
            continue
        cursor = run["query_cursors"].get(qid, "*") if args.force else "*"
        pages_done = 0
        inserted_total = merged_total = 0
        while pages_done < pages_target:
            try:
                sl.guard_budget(run, budget, conn)
            except sl.BudgetExceeded as exc:
                print(f"budget: {exc}")
                conn.close()
                return 3
            works, meta = client.search(query, cursor=cursor, per_page=per_page)
            inserted = merged = 0
            inserted_ids = []
            for work in works:
                normalized = sl.normalize_work(work)
                if not normalized:
                    continue
                action = db.upsert_paper(conn, normalized, depth=0)
                if action == "inserted":
                    inserted += 1
                    inserted_ids.append(normalized["id"])
                    db.add_edges(conn, [(normalized["id"], ref)
                                        for ref in normalized["referenced_works"]])
                elif action in ("merged_doi", "exists"):
                    merged += 1
            conn.commit()
            inserted_total += inserted
            merged_total += merged
            pages_done += 1
            cursor = meta.get("next_cursor")
            run["query_pages"][qid] = pages_done
            run["query_cursors"][qid] = cursor
            sl.refresh_counters(run, client=client)
            sl.save_run(paths["workspace"], run)
            sl.append_event(paths["workspace"], {
                "type": "api_search", "wave": run.get("wave", 0),
                "query": query, "qid": qid, "tag": item["tag"],
                "page": pages_done, "returned": len(works),
                "inserted": inserted, "duplicates": merged,
                "inserted_ids": inserted_ids[:200],
                "total_available": meta.get("count"),
                "cost_usd": round(client.stats()["cost_usd"], 6)})
            if not cursor:
                break
        if qid not in run["completed_queries"]:
            run["completed_queries"].append(qid)
        run["duplicates"] = run.get("duplicates", 0) + merged_total
        added_total += inserted_total
        sl.save_run(paths["workspace"], run)
        print(f"done  {qid} {query}: +{inserted_total} new, {merged_total} dup")

    summary = {"inserted": added_total,
               "counts": db.count_by_status(conn),
               "labels": db.count_by_label(conn),
               "api": run["api"]}
    conn.close()
    print_json(summary)
    return 0


# ==========================================================================
# expand-citations
# ==========================================================================

def cmd_expand_citations(args):
    import citations
    import search_loop as sl

    conn, paths = open_workspace(args.workspace)
    client = sl.PyAlexClient()
    report = citations.expand_graded(
        conn, client, workspace=paths["workspace"],
        max_depth=args.max_depth, max_papers=args.max_papers,
        forward_budget=args.forward_budget)
    conn.commit()
    conn.close()
    print_json(report)
    return 0


# ==========================================================================
# V0.3: DSH web leads + decoupled full-text acquisition
# ==========================================================================

def _load_leads(path):
    text = require_file(path, "leads file").read_text(encoding="utf-8").strip()
    if not text:
        return []
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        payload = None
    if payload is not None:
        if isinstance(payload, list):
            return payload
        if isinstance(payload, dict) and isinstance(payload.get("leads"), list):
            return payload["leads"]
        return [payload]
    leads = []
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            leads.append(json.loads(line))
        except json.JSONDecodeError as exc:
            raise SystemExit(
                f"bad JSON on line {number} of {path}: {exc}") from exc
    return leads


def cmd_add_leads(args):
    """Persist leads found with DSH native web search (not the OpenAlex pool)."""
    conn, paths = open_workspace(args.workspace)
    leads = _load_leads(args.input)
    inserted, merged, invalid = [], [], []
    for index, lead in enumerate(leads):
        if not isinstance(lead, dict):
            invalid.append({"index": index, "reason": "not an object"})
            continue
        pid, action = db.upsert_lead(
            conn, lead, source=args.source,
            source_url=args.source_url or lead.get("source_url"))
        if action == "invalid":
            invalid.append({"index": index, "title": lead.get("title")})
        elif action == "inserted":
            inserted.append(pid)
            append_event(paths["workspace"], {
                "type": "lead_added", "paper_id": pid,
                "doi": db.normalize_doi(lead.get("doi")),
                "title": lead.get("title"), "source": args.source,
                "source_url": args.source_url or lead.get("source_url"),
                "round": args.round, "query": args.query})
        elif action == "merged_doi":
            merged.append(pid)
    conn.commit()
    summary = {"provided": len(leads), "inserted": inserted,
               "merged_dois": merged, "invalid": invalid,
               "counts": db.count_by_label(conn)}
    append_event(paths["workspace"], {
        "type": "lead_round", "round": args.round, "query": args.query,
        "source": args.source, "provided": len(leads),
        "inserted": len(inserted), "merged": len(merged),
        "invalid": len(invalid), "inserted_ids": inserted[:200]})
    conn.close()
    print_json(summary)
    return 0


def cmd_acq_queue(args):
    """Export the PENDING full-text queue without touching screening state."""
    import fulltext_bridge as fb
    conn, paths = open_workspace(args.workspace)
    labels = tuple(label for label in args.labels.split(",") if label)
    dois = fb.read_dois_file(args.dois_file) if args.dois_file else None
    rows = fb.queue_rows(conn, labels, limit=args.limit,
                         include_failed=args.include_failed, dois=dois)
    written = fb.write_queue(
        paths["workspace"], rows,
        txt_name=args.out or "exports/fulltext_queue.txt",
        json_name=args.json_out or "exports/fulltext_queue.jsonl")
    preview = [{"paper_id": row["id"], "doi": row["doi"],
                "label": row["label"]} for row in rows[:10]]
    acquisition = db.count_acq(conn)
    conn.close()
    print_json({"queued": len(rows), **written, "preview": preview,
                "acquisition": acquisition})
    return 0


def cmd_acq_bridge(args):
    """Ingest PDFs produced by the existing full-text skill; mark the rest."""
    import fulltext_bridge as fb
    conn, paths = open_workspace(args.workspace)
    rows = []
    if args.queue:
        rows = [json.loads(line) for line in
                require_file(args.queue, "queue JSONL")
                .read_text(encoding="utf-8").splitlines() if line.strip()]
    report = fb.bridge_downloads(
        conn, paths["workspace"], args.downloads, rows,
        source=args.source, mark_failed=not args.no_mark_failed,
        dry_run=args.dry_run)
    conn.commit()
    conn.close()
    print_json(report)
    return 0


def cmd_fulltext_fetch(args):
    """Thin one-shot wrapper: queue -> existing download.py -> bridge."""
    import fulltext_bridge as fb
    conn, paths = open_workspace(args.workspace)
    labels = tuple(label for label in args.labels.split(",") if label)
    dois = fb.read_dois_file(args.dois_file) if args.dois_file else None
    report = fb.fetch_fulltext(
        conn, paths["workspace"], labels=labels, limit=args.limit,
        include_failed=args.include_failed, dois=dois,
        out_dir=args.out_dir, python=args.python, sleep=args.sleep,
        dry_run=args.dry_run)
    conn.commit()
    conn.close()
    print_json(report)
    return 0


# ==========================================================================
# next-batch / apply-screening / batch-screen
# ==========================================================================

def cmd_next_batch(args):
    import screening
    conn, paths = open_workspace(args.workspace)
    batch = screening.next_batch(conn, paths["workspace"], size=args.size,
                                 max_items=args.max_items,
                                 include_title_only=not args.no_title_only,
                                 min_priority=args.min_priority)
    conn.close()
    out = Path(args.out) if args.out else paths["batches"] / f"{batch['batch_id']}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(batch, ensure_ascii=False, indent=2) + "\n",
                   encoding="utf-8")
    print_json({"batch_id": batch["batch_id"], "items": len(batch["items"]),
                "path": str(out), "with_abstract": sum(
                    1 for i in batch["items"] if not i["title_only"])})
    return 0


def cmd_apply_screening(args):
    import screening
    conn, paths = open_workspace(args.workspace)
    payload = json.loads(require_file(args.input, "screening JSON")
                         .read_text(encoding="utf-8"))
    errors = screening.validate_screening(
        payload, conn, archive_root=paths["archive"], strict_quote=not args.lax_quote)
    if errors:
        print_json({"ok": False, "errors": errors})
        conn.close()
        return 2
    if args.dry_run:
        print_json({"ok": True, "dry_run": True, "judgments": len(payload["judgments"])})
        conn.close()
        return 0
    report = screening.apply_screening(
        conn, payload, workspace=paths["workspace"],
        archive_root=paths["archive"], screened_by=args.screened_by)
    conn.commit()
    conn.close()
    print_json(report)
    return 0 if not report.get("errors") else 2


def cmd_batch_screen(args):
    import screening
    conn, paths = open_workspace(args.workspace)
    report = screening.batch_screen(
        paths["workspace"], conn, batch_size=args.batch_size,
        limit=args.limit, model=args.model,
        archive_root=paths["archive"], screened_by=args.screened_by)
    conn.commit()
    conn.close()
    print_json(report)
    return 0


# ==========================================================================
# fetch
# ==========================================================================

def cmd_fetch(args):
    import fetch
    conn, paths = open_workspace(args.workspace)
    only_dois = None
    if args.only_dois:
        only_dois = str(require_file(args.only_dois, "DOI list"))
    report = fetch.fetch_papers(
        conn, paths["workspace"], labels=tuple(args.labels.split(",")),
        limit=args.limit, sleep=args.sleep, dry_run=args.dry_run,
        only_dois=only_dois)
    conn.commit()
    conn.close()
    print_json(report)
    return 0


# ==========================================================================
# Phase 2: read-bundle / save-digest / export
# ==========================================================================

def cmd_read_bundle(args):
    import read_bundle
    bundle = read_bundle.build_bundle(
        args.workspace, args.paper,
        slices=tuple(args.slices.split(",")) if args.slices else ("R1", "R2", "R3"),
        max_pages=args.max_pages)
    print_json({k: v for k, v in bundle.items() if k != "per_page"})
    return 0


def cmd_save_digest(args):
    import digest
    conn, paths = open_workspace(args.workspace)
    payload = json.loads(require_file(args.input, "digest JSON")
                         .read_text(encoding="utf-8"))
    report = digest.save_digest(
        conn, paths["workspace"], args.paper, payload,
        upgrade=args.upgrade, source=args.source)
    conn.commit()
    conn.close()
    print_json(report)
    return 0


def cmd_ingest_pdf(args):
    import ingest_pdf
    conn, paths = open_workspace(args.workspace)
    report = ingest_pdf.ingest_pdf(
        conn, paths["workspace"], args.paper, args.pdf,
        si_paths=args.si or (), meta_path=args.meta,
        source=args.source, force=args.force)
    conn.commit()
    conn.close()
    print_json({"ok": True, **report})
    return 0


def cmd_export(args):
    import export
    conn, paths = open_workspace(args.workspace)
    report = export.export_all(conn, paths["workspace"], out_dir=args.out_dir)
    conn.close()
    print_json(report)
    return 0


# ==========================================================================
# status
# ==========================================================================

def cmd_status(args):
    conn, paths = open_workspace(args.workspace)
    run = {}
    if paths["run"].exists():
        run = json.loads(paths["run"].read_text(encoding="utf-8"))
    archives = 0
    if paths["archive"].exists():
        archives = sum(1 for p in paths["archive"].iterdir()
                       if p.is_dir() and (p / "paper.pdf").exists())
    digests = conn.execute(
        "SELECT COUNT(*) FROM papers WHERE digest_path IS NOT NULL").fetchone()[0]
    full_text = conn.execute(
        "SELECT COUNT(*) FROM papers WHERE full_text = 1").fetchone()[0]
    duplicates = conn.execute(
        "SELECT COUNT(*) FROM (SELECT doi FROM papers WHERE doi IS NOT NULL "
        "GROUP BY doi HAVING COUNT(*) > 1)").fetchone()[0]
    payload = {
        "workspace": str(paths["workspace"]),
        "papers": db.count_by_status(conn),
        "labels": db.count_by_label(conn),
        "evidence": {row[0] or "NONE": row[1] for row in conn.execute(
            "SELECT evidence_level, COUNT(*) FROM papers GROUP BY evidence_level")},
        "edges": conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0],
        "duplicate_dois": duplicates,
        "archive": {"papers_pdf": archives},
        "full_text_papers": full_text,
        "acquisition": db.count_acq(conn),
        "digest_papers": digests,
        "run": {"status": run.get("status"), "wave": run.get("wave"),
                "stop_reason": run.get("stop_reason"),
                "api": run.get("api"), "llm": run.get("llm")},
    }
    conn.close()
    print_json(payload)
    return 0


# ==========================================================================
# argument parser
# ==========================================================================

def build_parser():
    ap = argparse.ArgumentParser(
        description="LitScout V0.2 deterministic CLI (DSH-native toolbox)")
    ap.add_argument("--workspace", default=".", help="workspace directory")
    sub = ap.add_subparsers(dest="command", required=True)

    p = sub.add_parser("expand", help="one-shot semantic query expansion")
    p.add_argument("--topic", required=True)
    p.add_argument("--yes", action="store_true")
    p.add_argument("--force", action="store_true")
    p.add_argument("--max-queries", type=int, default=None)
    p.add_argument("--max-depth", type=int, default=None)
    p.add_argument("--model", default=None)
    p.set_defaults(func=cmd_expand)

    p = sub.add_parser("search", help="keyword retrieval (PyAlex)")
    p.add_argument("--query", action="append", default=None,
                   help="explicit query (repeatable; default: topic.json queries)")
    p.add_argument("--tag", default=None, help="provenance tag for targeted queries")
    p.add_argument("--smoke", action="store_true")
    p.add_argument("--per-query", type=int, default=200)
    p.add_argument("--max-api-cost", type=float, default=0.05)
    p.add_argument("--max-candidates", type=int, default=20000)
    p.add_argument("--force", action="store_true",
                   help="re-run queries already recorded in run.json")
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("expand-citations", help="graded citation snowballing")
    p.add_argument("--max-depth", type=int, default=2)
    p.add_argument("--max-papers", type=int, default=None)
    p.add_argument("--forward-budget", type=int, default=20)
    p.set_defaults(func=cmd_expand_citations)

    p = sub.add_parser("next-batch", help="emit next screening batch for DSH")
    p.add_argument("--size", type=int, default=20)
    p.add_argument("--max-items", type=int, default=None)
    p.add_argument("--min-priority", type=float, default=None)
    p.add_argument("--no-title-only", action="store_true")
    p.add_argument("--out", default=None)
    p.set_defaults(func=cmd_next_batch)

    p = sub.add_parser("apply-screening", help="validate + apply screening JSON")
    p.add_argument("--input", required=True)
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--lax-quote", action="store_true")
    p.add_argument("--screened-by", default="dsh")
    p.set_defaults(func=cmd_apply_screening)

    p = sub.add_parser("batch-screen", help="optional LLM batch screening (L1)")
    p.add_argument("--batch-size", type=int, default=10)
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--model", default=None)
    p.add_argument("--screened-by", default="batch-screen-llm")
    p.set_defaults(func=cmd_batch_screen)

    p = sub.add_parser("fetch", help="legacy fetcher (demoted; prefer fulltext-fetch)")
    p.add_argument("--labels", default="DIRECT,REVIEW")
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--only-dois", default=None)
    p.add_argument("--sleep", type=float, default=1.2)
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_fetch)

    p = sub.add_parser("add-leads",
                       help="persist DSH web-search leads (DOI/title dedupe)")
    p.add_argument("--input", required=True, help="JSON / JSONL leads file")
    p.add_argument("--source", default="dsh_web")
    p.add_argument("--source-url", default=None)
    p.add_argument("--round", type=int, default=None)
    p.add_argument("--query", default=None)
    p.set_defaults(func=cmd_add_leads)

    p = sub.add_parser("acq-queue",
                       help="export PENDING full-text DOIs (acq state only)")
    p.add_argument("--labels", default="DIRECT,REVIEW")
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--include-failed", action="store_true")
    p.add_argument("--dois-file", default=None,
                   help="restrict to DOIs listed in this file")
    p.add_argument("--out", default=None)
    p.add_argument("--json-out", default=None)
    p.set_defaults(func=cmd_acq_queue)

    p = sub.add_parser("acq-bridge",
                       help="ingest PDFs from the existing full-text skill")
    p.add_argument("--downloads", required=True)
    p.add_argument("--queue", default=None)
    p.add_argument("--source", default="fulltext_skill")
    p.add_argument("--no-mark-failed", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_acq_bridge)

    p = sub.add_parser("fulltext-fetch",
                       help="queue -> existing download.py -> bridge")
    p.add_argument("--labels", default="DIRECT,REVIEW")
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--include-failed", action="store_true")
    p.add_argument("--dois-file", default=None)
    p.add_argument("--out-dir", default=None)
    p.add_argument("--python", default=None)
    p.add_argument("--sleep", type=float, default=1.0)
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_fulltext_fetch)

    p = sub.add_parser("ingest-pdf",
                       help="verify + archive a DSH-obtained PDF")
    p.add_argument("--paper", required=True)
    p.add_argument("--pdf", required=True)
    p.add_argument("--meta", default=None)
    p.add_argument("--si", action="append", default=None)
    p.add_argument("--source", default="dsh_manual")
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_ingest_pdf)

    p = sub.add_parser("read-bundle", help="build R1/R2/R3 reading slices")
    p.add_argument("--paper", required=True)
    p.add_argument("--slices", default=None)
    p.add_argument("--max-pages", type=int, default=None)
    p.set_defaults(func=cmd_read_bundle)

    p = sub.add_parser("save-digest", help="validate + save Paper Card digest")
    p.add_argument("--paper", required=True)
    p.add_argument("--input", required=True)
    p.add_argument("--upgrade", action="store_true")
    p.add_argument("--source", default="dsh")
    p.set_defaults(func=cmd_save_digest)

    p = sub.add_parser("export", help="coverage.csv / library.bib / chemex manifest")
    p.add_argument("--out-dir", default=None)
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("status", help="workspace state summary")
    p.set_defaults(func=cmd_status)

    return ap


def main(argv=None):
    # Windows consoles default to GBK; report JSON may contain non-GBK titles.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = build_parser().parse_args(argv)
    return args.func(args) or 0


if __name__ == "__main__":
    sys.exit(main())
