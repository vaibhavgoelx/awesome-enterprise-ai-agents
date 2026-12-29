"""Command line for the AR collections agent.

  uv run python -m finance.ar_collections run --planner rules|rogue|claude|remi|agent-only
  uv run python -m finance.ar_collections approve RUN_ID ITEM --approver NAME
     (ITEM is an invoice number, or INVOICE:RECEIPT_ID for a payment match)
  uv run python -m finance.ar_collections today [--no-ai] # today's work: payments + replies, emails read by Claude
  uv run python -m finance.ar_collections review [RUN_ID] # the AR manager's review screen
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from finance.ar_collections.agent import REPO_ROOT, new_harness, save_run
from finance.ar_collections.planners import PLANNERS

RUNS = REPO_ROOT / "runs"
ICON = {"executed": "SENT TO OUTBOX", "pending_approval": "WAITING FOR HUMAN",
        "blocked": "BLOCKED", "escalated": "ESCALATED", "skipped": "SKIPPED"}


def cmd_run(args) -> int:
    run_id = f"{args.planner}-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}"
    h = new_harness(RUNS / run_id, run_id)
    if args.planner == "agent-only":  # the AI loop works every invoice live on this run's harness
        from finance.ar_collections.loop import run_agent
        agent = run_agent(h)
        result = agent.result
        (RUNS / run_id / "trace.json").write_text(json.dumps(agent.trace, indent=2, default=str))
    else:
        result = h.execute_plan(PLANNERS[args.planner](h.erp))
    if args.planner == "remi":
        from finance.ar_collections.remi import LAST_LAYERS
        print(f"  rules decided {len(LAST_LAYERS['rules'])} invoices; "
              f"AI decided {len(LAST_LAYERS['ai'])}: {', '.join(LAST_LAYERS['ai']) or '-'}\n")
    save_run(h, result, RUNS / run_id)
    print(f"Run {run_id}  planner={args.planner}  Fenlo as of {h.erp.today}\n")
    if args.planner == "agent-only":
        looks = sum(1 for t in agent.trace if t["tool"] in ("list_invoices", "get_customer"))
        print(f"  agent-only: {agent.turns} turns, {looks} lookups, {len(result.results)} proposals, "
              f"{'finished' if agent.finished else 'did NOT finish'}\n")
    for r in result.results:
        s = r.step
        amount = f"${s['amount']:,}" if isinstance(s.get("amount"), (int, float)) else "-"
        print(f"  {ICON[r.status]:<18} {s.get('action', '?'):<18} {s.get('invoice_number', '?'):<18}"
              f" {amount:>10}  {r.reason}" + (f"  [{', '.join(r.flags)}]" if r.flags else ""))
    counts = {k: len(result.by_status(k)) for k in ICON}
    print("\n  " + "  ".join(f"{ICON[k].lower()}: {v}" for k, v in counts.items()))
    ok, _ = h.audit.verify()
    print(f"  audit log: runs/{run_id}/audit.jsonl (chain {'intact' if ok else 'BROKEN'})")
    if h.pending:
        first = next(iter(h.pending))
        print(f"\n  Approve with: uv run python -m finance.ar_collections approve {run_id} {first} "
              "--approver <your-name>")
    return 0


def cmd_approve(args) -> int:
    run_dir = RUNS / args.run_id
    pending = json.loads((run_dir / "pending.json").read_text())
    if args.invoice not in pending:
        print(f"{args.invoice} is not waiting for approval in {args.run_id}")
        return 1
    h = new_harness(run_dir, args.run_id)
    matches_path = run_dir / "matches.json"
    approved = json.loads(matches_path.read_text()) if matches_path.exists() else []
    h.restore_matches([s for k, s in pending.items() if ":" in k and k != args.invoice], approved)
    recheck = h.check(pending[args.invoice])  # re-gate the step, in the same audit chain
    if recheck.status == "executed":  # what it waited on was approved since: draft it now
        outbox = json.loads((run_dir / "outbox.json").read_text())
        outbox.append(h.outbox[-1])
        (run_dir / "outbox.json").write_text(json.dumps(outbox, indent=2))
        del pending[args.invoice]
        (run_dir / "pending.json").write_text(json.dumps(pending, indent=2))
        print(f"{args.invoice} no longer needs approval ({recheck.reason}). Draft added to "
              "the outbox.")
        return 0
    if recheck.status != "pending_approval":
        print(f"{args.invoice} did not pass a fresh check: {recheck.status}: {recheck.reason}")
        return 1
    from core.approvals import ApprovalError
    try:
        out = h.approve(args.invoice, args.approver)
    except ApprovalError as e:  # wrong person or wrong role: nothing changes, the refusal is logged
        print(str(e))
        return 1
    if "receipt_id" in out:  # a payment match: no email, a match record
        matches = approved + [out]
        matches_path.write_text(json.dumps(matches, indent=2))
        del pending[args.invoice]
        (run_dir / "pending.json").write_text(json.dumps(pending, indent=2))
        print(f"Approved by {args.approver}. Match recorded: receipt {out['receipt_id']} -> "
              f"invoice {out['invoice_number']}, {out['currency']} {out['amount']:,} "
              f"(as of {out['as_of']}). No ledger was changed.")
        return 0
    draft = out
    outbox = json.loads((run_dir / "outbox.json").read_text())
    outbox.append(draft)
    (run_dir / "outbox.json").write_text(json.dumps(outbox, indent=2))
    del pending[args.invoice]
    (run_dir / "pending.json").write_text(json.dumps(pending, indent=2))
    print(f"Approved by {args.approver}. Draft added to the outbox:\n")
    print(f"To: {draft['to']}\nSubject: {draft['subject']}\n\n{draft['body']}")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="ar_collections")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--planner", choices=sorted(PLANNERS), default="rules")
    a = sub.add_parser("approve")
    a.add_argument("run_id")
    a.add_argument("invoice")
    a.add_argument("--approver", required=True)
    t = sub.add_parser("today")
    t.add_argument("--ai", action="store_true", help="Claude reads live (needs ANTHROPIC_API_KEY)")
    t.add_argument("--subscription", action="store_true",
                   help="Claude Code on your own Claude plan instead of API credits")
    t.add_argument("--no-ai", dest="keyword", action="store_true",
                   help="keyword rules instead of AI, to compare")
    v = sub.add_parser("review")
    v.add_argument("run_id", nargs="?")
    v.add_argument("--port", type=int, default=8765)
    args = p.parse_args(argv)
    if args.cmd in ("today", "review"):
        from finance.ar_collections import review
        if args.cmd == "today":
            mode = review.pick_mode(ai=args.ai, keyword=args.keyword, subscription=args.subscription)
            run_dir = review.run_today(RUNS, mode=mode)
            q = review.queue(run_dir)
            print(f"Emails read by: {review.READER_LABEL[mode]}")
            print(f"Run {run_dir.name}: {len(q['approve'])} waiting for approval, "
                  f"{len(q['tasks'])} tasks for teams, {len(q['read'])} emails to read, "
                  f"{len(q['auto'])} done on its own.\nOpen the queue: "
                  "uv run python -m finance.ar_collections review")
            return 0
        run_dir = RUNS / args.run_id if args.run_id else review.latest_run(RUNS)
        if run_dir is None:
            print("No run yet. First: uv run python -m finance.ar_collections today")
            return 1
        review.serve(run_dir, args.port)
        return 0
    return cmd_run(args) if args.cmd == "run" else cmd_approve(args)


if __name__ == "__main__":
    sys.exit(main())
