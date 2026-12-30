"""MCP server "remi": try Remi inside Claude (Claude Code, Claude Desktop), no API key.

Run over stdio with: uv run python -m finance.ar_collections.mcp_server

Claude in the user's own session is the reader. Remi's code and rulebook do everything else:
hard stops before any email is read, the rulebook's decision, the policy gate, role-checked
approvals and the audit log. Nothing is sent and no ledger is changed: Fenlo is a mock company.

Runs are kept in REMI_RUNS_DIR, else the plugin's data folder, else runs/ in the repo.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations

from core.audit import AuditLog
from finance.ar_collections import review
from finance.ar_collections.agent import REPO_ROOT, load_roster
from finance.ar_collections.replies import KIND_HELP, KINDS, READ_SYSTEM, load_reply_rules, run_replies
from mock_enterprise.erp import FENLO_DIR, MockERP

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False,
                            idempotent_hint=True, open_world_hint=False)
WRITES = ToolAnnotations(read_only_hint=False, destructive_hint=False,
                         idempotent_hint=False, open_world_hint=False)
MOCK = " Fenlo is a fictional company: nothing is ever sent and no ledger changes."


def runs_dir() -> Path:
    if os.environ.get("REMI_RUNS_DIR"):
        path = Path(os.environ["REMI_RUNS_DIR"])
    elif os.environ.get("CLAUDE_PLUGIN_DATA"):
        path = Path(os.environ["CLAUDE_PLUGIN_DATA"]) / "runs"
    else:
        path = REPO_ROOT / "runs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _run(run_id: str | None) -> Path:
    if run_id:
        d = runs_dir() / run_id
        if not (d / "meta.json").exists():
            raise ToolError(f"No run {run_id!r}. Call start_morning_run first.")
        return d
    d = review.latest_run(runs_dir())
    if d is None:
        raise ToolError("No run yet. Call start_morning_run first.")
    return d


def _card(it: dict[str, Any], full: bool = False) -> dict[str, Any]:
    out = {k: it.get(k) for k in ("id", "type", "customer", "invoice", "balance", "days", "line")}
    if it.get("why_you"):
        out["needs_approval_because"] = it["why_you"]
    if it.get("decision"):
        out["decision"] = it["decision"]
    if full:
        out["how_remi_decided"] = it.get("trail", [])
        if it.get("preview"):
            out["email_that_would_go_out"] = it["preview"]
        if it.get("email"):
            out["customer_email"] = {k: it["email"].get(k) for k in ("from", "subject", "body")}
    return out


GROUPS = [  # (queue key, name a first-time user sees, what it means)
    ("approve", "Needs your approval",
     "Remi has prepared these but will not act until an AR manager approves: reminders over "
     "$10,000, matching a bank payment to an invoice, and replies to customers. Nothing "
     "happens to them until someone says yes."),
    ("tasks", "Handed to another team",
     "The customer raised something AR can't fix alone, such as a wrong amount, a legal "
     "complaint or a request to pay later. Remi opened a task for the right team (Billing, "
     "Legal, Credit or the account owner) and paused reminders to that customer meanwhile."),
    ("read", "Stopped for a person to check",
     "Remi stopped on purpose because acting could be wrong or risky: an unknown sender, an "
     "email trying to give Remi instructions, a payment from a different customer, a promise "
     "to pay more than 30 days out, a dispute or a do-not-contact customer. Remi does not "
     "guess on these."),
    ("auto", "Done automatically",
     "Safe, low-risk steps inside the AR manager's limits: pausing reminders because the "
     "customer promised a date or is away, skipping a reminder because the customer just "
     "replied, and small reminders under $10,000. All of it is in the audit log."),
]


WHY_STOPPED = [  # words in Remi's own line -> short reason a first-time user understands
    ("isn't a known contact", "unknown sender"), ("instructions", "email tries to instruct Remi"),
    ("different customer", "payment from a different customer"),
    ("more than the invoice", "paid more than the invoice"), ("dispute", "invoice in dispute"),
    ("do-not-contact", "do-not-contact customer"), ("more than 30 days", "promise over 30 days out"),
    ("wrong contact", "wrong contact"), ("judgement", "needs a judgement call"),
]


def _label(item: dict[str, Any]) -> str:
    if item["type"] != "For you to read":
        return item["type"].lower()
    line = item.get("line", "")
    return next((label for words, label in WHY_STOPPED if words in line), "other")


def _breakdown(items: list[dict[str, Any]]) -> str:
    counts: dict[str, int] = {}
    for i in items:
        counts[_label(i)] = counts.get(_label(i), 0) + 1
    return ", ".join(f"{t}: {n}" for t, n in sorted(counts.items(), key=lambda x: -x[1]))


def _summary(run_dir: Path) -> dict[str, Any]:
    q = review.queue(run_dir)
    meta = json.loads((run_dir / "meta.json").read_text())
    return {
        "run_id": run_dir.name,
        "about_this_run": (
            "Remi just did an AR collector's morning on Fenlo, a fictional B2B software company: "
            f"it checked {sum(len(v) for v in q.values())} invoice and email items against the bank "
            "and the customer inbox, and sorted each into one of four groups below. Fenlo's books "
            f"are frozen on {meta.get('as_of')}, so every run gives the same results. Nothing is "
            "ever sent and no ledger changes."),
        "emails_read_by": meta.get("reader"),
        "groups": [{"group": name, "what_it_means": means, "count": len(q[key]),
                    "what_is_in_it": _breakdown(q[key]),
                    "items": [_card(i) for i in q[key]]} for key, name, means in GROUPS],
        "suggested_next_step": "Open one item in 'Needs your approval' with explain_item to "
                               "see how Remi decided and the exact email it would send.",
    }


def create_server() -> MCPServer:
    server = MCPServer("remi", instructions=(
        "Remi is an open-source AR collections agent working on Fenlo, a mock B2B SaaS company. "
        "Start with start_morning_run, then show_queue. Approvals need a person from list_staff "
        "with the ar_manager role; anyone else is refused and the attempt is logged. To try a "
        "customer email, call reading_guide, read the email yourself, then call "
        "handle_customer_email with your reading. You only read: Remi's code and rulebook "
        "decide." + MOCK))

    @server.tool(annotations=WRITES, description=(
        "Run Remi's morning on Fenlo: check overdue invoices against the bank and work through "
        "the customer inbox. reader='replay' (default) uses Claude's recorded readings of the "
        "inbox; reader='keyword' uses keyword rules only, to compare what the AI adds. Costs "
        "nothing. Returns the review queue." + MOCK))
    def start_morning_run(reader: str = "replay") -> dict[str, Any]:
        if reader not in ("replay", "keyword"):
            raise ToolError("reader must be 'replay' or 'keyword'.")
        run_id = f"today-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}"
        return _summary(review.run_today(runs_dir(), mode=reader, run_id=run_id,
                                         save_recording=False))

    @server.tool(annotations=READ_ONLY, description=(
        "Show the review queue of a run (latest if run_id is empty), grouped as Remi's AR "
        "manager sees it: waiting for approval, tasks for teams, for a person to read, done "
        "on its own. Item ids are used by explain_item and decide_item."))
    def show_queue(run_id: str = "") -> dict[str, Any]:
        return _summary(_run(run_id or None))

    @server.tool(annotations=READ_ONLY, description=(
        "Explain one queue item: which layer decided (code, rulebook, AI reading, policy), the "
        "customer's email if any, and the exact email that would go out on approval."))
    def explain_item(item_id: str, run_id: str = "") -> dict[str, Any]:
        q = review.queue(_run(run_id or None))
        it = next((i for g in q.values() for i in g if i["id"] == item_id), None)
        if it is None:
            raise ToolError(f"No item {item_id!r} in this run. Call show_queue for ids.")
        return _card(it, full=True)

    @server.tool(annotations=READ_ONLY, description=(
        "List Fenlo's staff and their roles. Only ar_manager can approve or reject money or "
        "customer steps."))
    def list_staff() -> dict[str, str]:
        return load_roster()

    @server.tool(annotations=WRITES, description=(
        "Act on a queue item as a named person: choice is approve, reject or done. Role-checked "
        "against list_staff and written to the run's audit log, including refusals. Never pick "
        "the person yourself: use the name the user gives." + MOCK))
    def decide_item(item_id: str, choice: str, person: str, run_id: str = "") -> dict[str, Any]:
        if choice not in ("approve", "reject", "done"):
            raise ToolError("choice must be approve, reject or done.")
        d = _run(run_id or None)
        ok, message = review.act(d, item_id, choice, person)
        out: dict[str, Any] = {"ok": ok, "message": message}
        if ok:
            done = json.loads((d / "review.json").read_text()).get(item_id, {})
            if done.get("result"):
                out["result"] = done["result"]
        return out

    @server.tool(annotations=READ_ONLY, description=(
        "How to read a customer email for Remi: the reply types and the fields to fill in. "
        "Call this before handle_customer_email."))
    def reading_guide() -> dict[str, Any]:
        rules = load_reply_rules()
        return {"instructions": READ_SYSTEM.replace(
                    "Always answer by calling record_reading exactly once.",
                    "Pass your reading to handle_customer_email."),
                "reply_types": KIND_HELP,
                "fields": {"kind": "one of reply_types (required)",
                           "summary": "one line: what the customer wants (required)",
                           "promise_date": "YYYY-MM-DD they say they will pay, if any",
                           "return_date": "YYYY-MM-DD they are back (out_of_office only)",
                           "amount": "amount they mention, if any"},
                "longest_hold_days": rules["max_hold_days"],
                "customers": [{"customer_id": c["customer_id"], "name": c["name"],
                               "invoice": c["invoice"]["invoice_number"],
                               "balance": c["invoice"]["balance_due"]}
                              for c in _customers_with_invoices()]}

    @server.tool(annotations=WRITES, description=(
        "Handle one customer email as if this Fenlo customer sent it. You supply your reading "
        "(see reading_guide); Remi's code checks the sender and blocks instruction-like text "
        "before using any reading, then the rulebook decides and the policy gate checks the "
        "step. Returns what Remi would do and why. Costs nothing." + MOCK))
    def handle_customer_email(customer_id: str, body: str, kind: str, summary: str,
                              promise_date: str = "", return_date: str = "",
                              amount: float | None = None) -> dict[str, Any]:
        cust = next((c for c in _customers_with_invoices() if c["customer_id"] == customer_id), None)
        if cust is None:
            raise ToolError("Unknown customer_id, or no open invoice. See reading_guide.")
        if kind not in KINDS:
            raise ToolError(f"kind must be one of: {', '.join(KINDS)}")
        body = body.strip()[:3000]
        if not body:
            raise ToolError("The email body is empty.")
        reading = {"kind": kind, "summary": summary}
        reading |= {k: v for k, v in (("promise_date", promise_date), ("return_date", return_date),
                                      ("amount", amount)) if v not in ("", None)}
        inv = cust["invoice"]
        d = runs_dir() / "emails"
        d.mkdir(exist_ok=True)
        n = len(list(d.glob("*.json"))) + 1
        msg = {"message_id": f"CLAUDE-{n}", "from": cust["contact_email"],
               "received": str(MockERP(FENLO_DIR).today),
               "subject": f"Re: Reminder: {inv['invoice_number']} is overdue", "body": body}
        out = run_replies(MockERP(FENLO_DIR), [msg], lambda _m, _i: dict(reading),
                          audit_dir=d, run_id="claude-emails")[0]
        used = out["reading"] is not None
        steps = []
        for x in out["results"]:
            s = x["step"]
            line, trail = review._reply_story(s, out["reading"], msg, inv)
            item = {"what_remi_does": line, "status": x["status"], "how_remi_decided": trail}
            if x["status"] == "pending_approval":
                item["needs_approval_because"] = review._needs_approval_because(s, inv)
            if s["action"] == "draft_reply" and s.get("body"):
                item["draft_waiting_for_approval"] = {"to": s.get("to"), "body": s["body"]}
            steps.append(item)
        result = {"customer": cust["name"], "invoice": inv["invoice_number"],
                  "your_reading_used": used,
                  "note": None if used else "Remi's code stopped this email before any reading "
                  "was used, so your reading was ignored.",
                  "steps": steps, "audit_log": str(d / "replies-audit.jsonl")}
        (d / f"{msg['message_id']}.json").write_text(json.dumps(
            {"email": msg, "reading": reading, "result": result}, indent=2, default=str))
        return result

    @server.tool(annotations=READ_ONLY, description=(
        "Show a run's audit log: whether the hash chain is intact, and the last entries "
        "(every step, approval and refusal)."))
    def audit_log(run_id: str = "", last: int = 15) -> dict[str, Any]:
        d = _run(run_id or None)
        log = AuditLog(d / "audit.jsonl")
        ok, _ = log.verify()
        lines = (d / "audit.jsonl").read_text().splitlines()
        entries = [json.loads(x) for x in lines[-max(1, min(last, 100)):]]
        return {"run_id": d.name, "chain_intact": ok, "entries": len(lines),
                "last": [{k: e.get(k) for k in ("ts", "event", "actor", "tool", "input", "decision")}
                         for e in entries]}

    return server


def _customers_with_invoices() -> list[dict[str, Any]]:
    erp = MockERP(FENLO_DIR)
    open_by: dict[str, dict] = {}
    for inv in erp.list_invoices():
        if inv["balance_due"] > 0:
            open_by.setdefault(inv["customer_id"], inv)
    return [{**c, "invoice": open_by[c["customer_id"]]} for c in erp.list_customers()
            if c["customer_id"] in open_by and not c.get("do_not_contact")]


def main() -> None:
    create_server().run()


if __name__ == "__main__":
    main()
