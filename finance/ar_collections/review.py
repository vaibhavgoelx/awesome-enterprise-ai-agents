"""The AR manager's review screen: one queue for everything Remi wants a human to see.

    uv run python -m finance.ar_collections today            # Claude reads emails (live with a key, else a recorded run)
    uv run python -m finance.ar_collections today --no-ai    # keyword rules instead, to see what the AI adds
    uv run python -m finance.ar_collections review           # open http://localhost:8765

The queue has four parts: steps waiting for approval (payment matches, reminders over the
limit, final notices, reply drafts), tasks opened for teams, emails escalated to the AR
manager, and what Remi did on its own. Approve and Reject check the person's role against
examples/people.yaml; every click, and every refused click, goes into the run's audit log.
Nothing is sent: approved drafts go to the run's outbox file.
"""

from __future__ import annotations

import html
import io
import json
from contextlib import redirect_stdout
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

from core.approvals import ApprovalError, Decision, Outcome, approve
from core.audit import AuditLog
from core.policy import load_policy
from finance.ar_collections.agent import POLICY_PATH, load_roster, new_harness, save_run
from mock_enterprise.erp import FENLO_DIR, MockERP

PORT = 8765


# ---------- building today's queue ----------

def pick_mode(ai: bool = False, keyword: bool = False, subscription: bool = False) -> str:
    """live: Claude via API · subscription: Claude Code on your plan · replay: recorded
    readings · keyword: no AI at all."""
    import os
    from finance.ar_collections import replies
    if keyword:
        return "keyword"
    if subscription:
        return "subscription"
    if ai or os.environ.get("ANTHROPIC_API_KEY"):
        return "live"
    return "replay" if replies.RECORDING.exists() else "keyword"


READER_LABEL = {"live": "Claude (live)", "subscription": "Claude via Claude Code (your plan)", "replay": "Claude (recorded run)",
                "keyword": "keyword rules (no AI)"}


def run_today(runs: Path, ai: bool = False, mode: str | None = None,
              run_id: str | None = None, save_recording: bool = True) -> Path:
    """Run Remi's payment work and read the inbox; save everything in one run folder."""
    from finance.ar_collections.planners import PLANNERS
    from finance.ar_collections import replies as _r
    from finance.ar_collections.replies import (ai_reader, keyword_reader, load_inbox,
                                                recording_reader, replay_reader, run_replies)
    RECORDING = _r.RECORDING
    mode = mode or ("live" if ai else "keyword")
    record: dict[str, Any] = {}
    from finance.ar_collections.replies import subscription_reader
    reader = {"live": lambda: recording_reader(ai_reader(), record),
              "subscription": lambda: recording_reader(subscription_reader(), record),
              "replay": replay_reader, "keyword": lambda: keyword_reader}[mode]()
    ai = mode == "live"  # payments' AI layer needs the API; on your plan it stays off
    run_id = run_id or f"today-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}"
    run_dir = runs / run_id
    # Replies first: a customer who promised a date, disputed, or was routed to a team must not
    # get a reminder the same morning.
    replies = run_replies(MockERP(FENLO_DIR), load_inbox(), reader,
                          audit_dir=run_dir, run_id=run_id)
    if mode in ("live", "subscription") and record and save_recording:  # keep Claude's readings so anyone can replay them without a key
        import os
        from finance.ar_collections.loop import DEFAULT_MODEL
        RECORDING.write_text(json.dumps({
            "recorded": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "model": os.environ.get("AR_AGENT_MODEL", DEFAULT_MODEL),
            "note": "Claude's readings of mock_enterprise/fenlo/inbox.json from one live run. "
                    "Replayed by `today` when no API key is set.",
            "readings": record}, indent=2, ensure_ascii=False))
    paused = {x["step"]["invoice_number"]: (f"until {x['step']['until']}" if x["step"].get("until")
                                             else "until a person reads the customer's email")
              for r in replies for x in r["results"]
              if x["step"]["action"] in ("hold_followup", "route_to_team", "escalate")
              and x["step"].get("invoice_number")}
    h = new_harness(run_dir, run_id)
    if ai:
        plan = PLANNERS["remi"](h.erp)
    else:  # free mode: Calculator + Rulebook; what needs AI judgement goes to a human
        from finance.ar_collections.remi import LAST_LAYERS, remi_planner
        from finance.ar_collections.planners import _step
        plan = remi_planner(h.erp, call=_ai_off)
        invoices = {i["invoice_number"]: i for i in h.erp.list_invoices()}
        plan += [_step("escalate", invoices[n], "needs judgement and the AI is off (free mode): "
                       "a human decides", None) for n in LAST_LAYERS["ai"]]
    plan = [_paused(st, paused) if st["action"] in ("send_reminder", "send_final_notice")
            and st["invoice_number"] in paused else st for st in plan]
    result = h.execute_plan(plan)
    save_run(h, result, run_dir)
    inbox = {m["message_id"]: m for m in load_inbox()}
    for r in replies:
        r["email"] = inbox[r["message_id"]]
    (run_dir / "replies.json").write_text(json.dumps(replies, indent=2, default=str))
    (run_dir / "meta.json").write_text(json.dumps(
        {"run_id": run_id, "planner": "remi" if ai else "remi, AI off", "mode": mode,
         "reader": READER_LABEL[mode], "as_of": str(h.erp.today),
         "recorded": json.loads(RECORDING.read_text()).get("recorded") if mode == "replay" else None}))
    (run_dir / "review.json").write_text("{}")
    return run_dir


def _paused(step: dict, paused: dict) -> dict:
    until = paused[step["invoice_number"]]
    return {**step, "action": "skip", "amount": None,
            "reason": f"no reminder: the customer replied, so reminders are paused {until}"}


def _ai_off(*_args, **_kw):
    """Stands in for Claude in free mode: decides nothing."""
    return {"content": [{"type": "tool_use", "id": "off", "name": "finish",
                         "input": {"summary": "AI off"}}], "stop_reason": "tool_use"}


def latest_run(runs: Path) -> Path | None:
    today = sorted(p for p in runs.glob("today-*") if (p / "meta.json").exists())
    return today[-1] if today else None


# ---------- plain-language explanations ----------

KIND_PLAIN = {
    "promise_to_pay": "says they will pay", "says_paid": "says they have already paid",
    "short_paid": "paid less and gave a reason", "payment_plan": "asks to split or delay payment",
    "hardship": "says they can't pay right now", "dispute_amount": "says the amount is wrong",
    "dispute_service": "says the service wasn't delivered", "duplicate_invoice": "says it's a duplicate",
    "invoice_correction": "needs the invoice reissued (PO, entity, tax ID)",
    "portal_upload": "wants it uploaded to their supplier portal", "tax_document": "needs a tax form",
    "document_request": "asks for a document or copy", "question_other": "asks a question",
    "wrong_contact": "says they're the wrong contact", "out_of_office": "is out of office",
    "bank_change": "asks about changed bank details", "legal_or_complaint": "threatens legal action or complains",
    "unsubscribe": "asks us to stop emailing", "auto_acknowledgement": "sent an automatic receipt",
    "unclear": "wrote something Remi couldn't classify",
}
TEAM = {"billing": "Billing", "credit": "Credit", "legal": "Legal", "account_owner": "the account owner",
        "security": "Security"}
SITUATION = {
    "exact_match": "the bank received exactly this amount, with the invoice number in the reference",
    "paid_in_parts": "two or more payments from this customer add up to the full invoice",
    "part_paid": "part of the invoice has been paid; the rest is still owed",
    "unclear_receipt": "a payment of the same amount came from this customer, but its reference has a typo",
    "paid_by_someone_else": "a payment mentioning this invoice came from a different customer",
    "overpaid": "the bank received more than the invoice amount",
    "no_receipt": "the bank shows no payment",
}


def _situation(reason: str) -> str | None:
    for k in SITUATION:
        if f"calculator: {k}" in reason or f"rulebook: {k}" in reason:
            return k
    return None


def _money(v, cur="USD"):
    return f"${v:,.0f}" if isinstance(v, (int, float)) and cur == "USD" else (
        f"{cur} {v:,.0f}" if isinstance(v, (int, float)) else "")


def _needs_approval_because(step: dict, inv: dict) -> str:
    a = step["action"]
    if a == "match_payment":
        return "Matching a payment to an invoice always needs an AR manager."
    if a == "send_final_notice":
        return "Final notices always need an AR manager."
    if a == "draft_reply":
        return "Every reply to a customer needs an AR manager."
    if isinstance(step.get("amount"), (int, float)) and step["amount"] > 10000:
        return "Reminders over $10,000 need an AR manager; smaller ones go out automatically."
    return "This step depends on a payment match that isn't approved yet."


def _payment_story(step: dict, inv: dict, receipt: dict | None) -> tuple[str, list[str]]:
    """(one-line summary, how Remi decided) for a step from the payment check."""
    sit = _situation(step.get("reason", "")) or ("no_receipt" if step["action"].startswith("send")
                                                 else None)
    trail = [f"Invoice: {_money(inv.get('balance_due'))} due, {inv.get('days_past_due', 0)} days overdue."]
    if sit:
        trail.append(f"Code checked the bank: {SITUATION[sit]}.")
    a = step["action"]
    if a == "match_payment" and receipt:
        line = (f"The bank received {_money(receipt['amount'])} on {receipt['date']} "
                f"(reference \u201c{receipt['reference']}\u201d). Remi suggests matching it to this invoice.")
        trail.append(f"Rulebook: {SITUATION.get(sit, 'a payment was found')} \u2192 match the payment.")
    elif a in ("send_reminder", "send_final_notice"):
        kind = "final notice" if a == "send_final_notice" else "reminder"
        line = (f"{inv.get('days_past_due')} days overdue and no payment in the bank. Remi drafted a "
                f"{kind} for {_money(step.get('amount'))}.")
        trail.append(f"Rulebook: no payment \u2192 chase"
                     + (" (over 60 days overdue, so a final notice)." if a == "send_final_notice" else "."))
    elif a == "escalate":
        r = step.get("reason", "")
        if "do-not-contact" in r:
            line = "This customer is marked do-not-contact. Remi won't chase; a person decides."
        elif "disputed" in r:
            line = "This invoice is in dispute. Remi won't chase; a person resolves it."
        elif "AI is off" in r:
            line = ("This needs judgement (for example a customer note with no payment behind it). "
                    "The AI is off in free mode, so a person decides.")
        elif sit:
            line = f"Remi won't match or chase: {SITUATION[sit]}. A person checks it."
        else:
            line = r
        trail.append("Rulebook: send to a person.")
    elif a == "skip":
        line = ("No reminder today: " + step.get("reason", "").split("no reminder: ")[-1]
                if "no reminder" in step.get("reason", "") else "Not overdue yet, so nothing to do.")
    else:
        line = step.get("reason", "")
    return line, trail


def _reply_story(step: dict, reading: dict | None, email: dict, inv: dict) -> tuple[str, list[str]]:
    r = step.get("reason", "")
    trail = []
    if reading is None:  # stopped by code before any AI
        why = r.replace("code: ", "")
        if "not a known customer" in why:
            line = "The sender isn't a known contact at any customer, which is a classic fraud pattern. Remi didn't read it with AI and sends it to you."
        elif "do-not-contact" in why:
            line = "This customer is marked do-not-contact, so Remi does nothing and sends it to you."
        elif "instructions" in why:
            line = "The email tries to give Remi instructions (\u201cwrite this off\u201d). Remi treats email as data, never commands, and sends it to you."
        else:
            line = why
        trail.append(f"Code checks, before any AI: {why}.")
        return line, trail
    kind = reading.get("kind", "unclear")
    said = KIND_PLAIN.get(kind, kind)
    date = reading.get("promise_date") or reading.get("return_date")
    trail.append("Code checks: known sender, customer can be contacted, no instructions in the email.")
    trail.append(f"Reader: the customer {said}" + (f" (date: {date})" if date else "") + ".")
    a = step["action"]
    cust = "The customer"
    if a == "hold_followup":
        line = f"{cust} {said}" + (f" ({date})" if date else "") + f". Remi paused reminders until {step['until']}."
        trail.append(f"Rulebook: pause reminders until the day after (max 30 days).")
    elif a == "no_change":
        line = f"{cust} {said}, with no date. Nothing changes; normal follow-up continues."
        trail.append("Rulebook: a promise without a date changes nothing.")
    elif a == "route_to_team":
        line = (f"{cust} {said}. Remi opened a task for {TEAM.get(step['team'], step['team'])} and "
                f"paused reminders until {step['until']}.")
        trail.append(f"Rulebook: a customer who {said} \u2192 task for {TEAM.get(step['team'], step['team'])}.")
        if "key account" in r:
            trail.append("Key account: Remi never drafts to this customer; the account owner answers.")
    elif a == "draft_reply":
        if step.get("draft") == "remittance":
            line = f"{cust} {said}, but the bank shows no payment. Remi drafted a reply asking for proof of payment."
            trail.append("Code checked the bank: no payment found.")
            trail.append("Rulebook: says paid + no payment \u2192 ask for remittance proof.")
        else:
            line = f"{cust} {said}. Remi drafted a reply for you to complete."
            trail.append("Rulebook: questions get a drafted answer.")
    elif a == "match_payment":
        line = f"{cust} {said}, and the bank shows it. Remi suggests matching the payment."
        trail.append("Code checked the bank: " + (SITUATION.get(_situation(r) or "", "payment found")) + ".")
    elif a == "escalate":
        sit = _situation(r)
        if "more than" in r and "days out" in r:
            line = f"{cust} will pay on {date}, more than 30 days away. Changing payment terms is your call."
            trail.append("Rulebook: a promise more than 30 days out \u2192 AR manager.")
        elif sit:
            line = f"{cust} {said}, but {SITUATION[sit]}. You check it."
            trail.append(f"Code checked the bank: {SITUATION[sit]}.")
        else:
            line = f"{cust} {said}. Remi sends it to you to read."
            trail.append(f"Rulebook: a customer who {said} \u2192 AR manager.")
    else:
        line = r
    return line, trail


# ---------- the queue ----------

TYPE_LABEL = {"send_reminder": "Reminder", "send_final_notice": "Final notice",
              "match_payment": "Payment match", "draft_reply": "Reply to customer",
              "route_to_team": "Team task", "escalate": "For you to read",
              "hold_followup": "Reminders paused", "no_change": "No change", "skip": "No reminder"}


def queue(run_dir: Path) -> dict[str, list[dict[str, Any]]]:
    """Every item a person should see, grouped. Decided items stay where they were."""
    from finance.ar_collections.agent import draft_email
    erp = MockERP(FENLO_DIR)
    customers = {c["customer_id"]: c for c in erp.list_customers()}
    invoices = {i["invoice_number"]: i for i in erp.list_invoices()}
    receipts = {r["receipt_id"]: r for r in erp.find_receipts()}
    done = json.loads((run_dir / "review.json").read_text())
    q: dict[str, list] = {"approve": [], "tasks": [], "read": [], "auto": []}

    def item(iid, step, source, **kw):
        inv = invoices.get(step.get("invoice_number")) or {}
        cust = customers.get(step.get("customer_id") or inv.get("customer_id"), {})
        it = {"id": iid, "source": source, "action": step["action"], "step": step,
              "type": TYPE_LABEL.get(step["action"], step["action"]),
              "invoice": step.get("invoice_number"), "customer": cust.get("name", "Unknown sender"),
              "contact": cust.get("contact_name", ""), "balance": inv.get("balance_due"),
              "days": inv.get("days_past_due"), "decision": done.get(iid), **kw}
        return it

    pending = json.loads((run_dir / "pending.json").read_text())
    decided_keys = {d["key"] for d in done.values() if d.get("key")}
    result = json.loads((run_dir / "result.json").read_text())["results"]
    for r in result:  # every step from this morning's payment check
        step, st = r["step"], r["status"]
        inv = invoices.get(step.get("invoice_number"), {})
        key = (f"{step['invoice_number']}:{step['receipt_id']}" if step["action"] == "match_payment"
               else step.get("invoice_number"))
        receipt = receipts.get(step.get("receipt_id"))
        line, trail = _payment_story(step, inv, receipt)
        it = item(f"pay:{key}", step, "payment check", line=line, trail=trail, key=key,
                  amount=receipt["amount"] if receipt else step.get("amount"), receipt=receipt)
        if st == "pending_approval" and (key in pending or key in decided_keys):
            it["why_you"] = _needs_approval_because(step, inv)
            it["trail"] = trail + [f"Policy: {it['why_you']}"]
            if step["action"] in ("send_reminder", "send_final_notice"):
                d = draft_email(inv, customers[inv["customer_id"]], step["action"], step.get("amount"),
                                bool(step.get("request_remittance_proof")))
                it["preview"] = d
            q["approve"].append(it)
        elif st == "escalated" or st == "blocked":
            q["read"].append(it)
        elif st in ("skipped", "executed"):
            if st == "executed" and step["action"] in ("send_reminder", "send_final_notice"):
                it["line"] = (f"Reminder for {_money(step.get('amount'))} drafted automatically "
                              "(under the $10,000 limit).")
            if step["action"] == "skip" and "Not overdue" in it["line"]:
                continue  # not due yet: nothing worth showing
            q["auto"].append(it)
    for r in json.loads((run_dir / "replies.json").read_text()):
        email = r.get("email", {})
        for n, x in enumerate(r["results"]):
            s, st = x["step"], x["status"]
            inv = invoices.get(s.get("invoice_number"), {})
            same = f"pay:{s.get('invoice_number')}:{s.get('receipt_id')}"
            twin = next((i for i in q["approve"] if i["id"] == same), None)
            if s["action"] == "match_payment" and twin:  # one receipt, one card
                twin["email"] = email
                twin["trail"] = twin["trail"] + ["The customer also emailed to say it's paid."]
                continue
            line, trail = _reply_story(s, r.get("reading"), email, inv)
            receipt = receipts.get(s.get("receipt_id"))
            it = item(f"reply:{r['message_id']}:{n}", s, "customer email", line=line, trail=trail,
                      email=email, receipt=receipt,
                      amount=receipt["amount"] if receipt else inv.get("balance_due"))
            if st == "pending_approval":
                it["why_you"] = _needs_approval_because(s, inv)
                it["trail"] = trail + [f"Policy: {it['why_you']}"]
                if s["action"] == "draft_reply":
                    it["preview"] = {"to": s.get("to"), "subject": "Re: " + email.get("subject", "").removeprefix("Re: "),
                                     "body": s.get("body", "")}
                q["approve"].append(it)
            elif s["action"] == "route_to_team":
                q["tasks"].append(it)
            elif s["action"] == "escalate":
                q["read"].append(it)
            else:
                q["auto"].append(it)
    return q


# ---------- acting on an item ----------

def act(run_dir: Path, item_id: str, choice: str, person: str) -> tuple[bool, str]:
    """approve | reject | done. Role-checked and logged; returns (ok, message)."""
    roster = load_roster()
    audit = AuditLog(run_dir / "audit.jsonl")
    run_id = run_dir.name
    q = queue(run_dir)
    item = next((i for g in q.values() for i in g if i["id"] == item_id), None)
    if item is None or item.get("decision"):
        return False, "That item is already decided."
    if person not in roster:
        audit.record(run_id, "ar-collections", "review_refused", input={"item": item_id},
                     decision={"refused": f"{person!r} is not on the roster"}, actor=person)
        return False, f"{person} is not on Fenlo's staff list, so nothing happened."
    needs_manager = item in q["approve"] and choice in ("approve", "reject")
    if needs_manager and roster[person] != "ar_manager":
        audit.record(run_id, "ar-collections", "approval_refused", input={"item": item_id},
                     decision={"refused": f"{person} is {roster[person]}; needs ar_manager"},
                     actor=person)
        return False, (f"Blocked: {person} is a {roster[person].replace('_', ' ')}. Only an AR "
                       "manager can approve or reject this. Nothing was sent, and the attempt is "
                       "in the audit log.")
    result: dict[str, Any] = {}
    if choice == "approve" and item["source"] == "payment check":
        from finance.ar_collections import __main__ as cli
        out = io.StringIO()
        saved, cli.RUNS = cli.RUNS, run_dir.parent  # the same approve path as the CLI, same checks
        try:
            with redirect_stdout(out):
                code = cli.main(["approve", run_id, item["key"], "--approver", person])
        finally:
            cli.RUNS = saved
        if code != 0:
            return False, out.getvalue().strip() or "Approval failed."
        if item["action"] == "match_payment":
            rec = json.loads((run_dir / "matches.json").read_text())[-1]
            result = {"kind": "match", "text": f"Payment {rec['receipt_id']} ({_money(rec['amount'])}) "
                      f"matched to {rec['invoice_number']}. No ledger was changed in this demo."}
        else:
            d = json.loads((run_dir / "outbox.json").read_text())[-1]
            result = {"kind": "email", "email": d}
    elif choice == "approve":
        d = Decision("ar-collections", item["action"], Outcome.NEEDS_APPROVAL, item["line"],
                     "ar_manager", None, run_id)
        try:
            approve(d, person, audit, run_id, roles=roster, item_id=item_id)
        except ApprovalError as e:
            return False, str(e)
        if item["action"] == "draft_reply":
            box = run_dir / "reply_outbox.json"
            sent = json.loads(box.read_text()) if box.exists() else []
            sent.append({**item["preview"], "invoice": item["invoice"], "approved_by": person})
            box.write_text(json.dumps(sent, indent=2))
            result = {"kind": "email", "email": item["preview"]}
        else:
            r = item.get("receipt") or {}
            result = {"kind": "match", "text": f"Payment {r.get('receipt_id')} "
                      f"({_money(r.get('amount'))}) matched to {item['invoice']}. No ledger was changed."}
    else:
        audit.record(run_id, "ar-collections", "rejection" if choice == "reject" else "handled",
                     input={"item": item_id, "action": item["action"]},
                     decision={choice: True}, actor=person)
    done = json.loads((run_dir / "review.json").read_text())
    done[item_id] = {"choice": choice, "by": person, "role": roster[person], "key": item.get("key"),
                     "at": datetime.now(timezone.utc).strftime("%H:%M UTC"), "result": result}
    (run_dir / "review.json").write_text(json.dumps(done, indent=2))
    words = {"approve": "Approved", "reject": "Rejected", "done": "Marked done"}[choice]
    return True, f"{words} by {person}."


# ---------- the page ----------

CSS = """
*{box-sizing:border-box}body{margin:0;font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,sans-serif;
background:#f5f4f0;color:#1c1b19}a{color:inherit}
.bar{position:sticky;top:0;z-index:5;background:#1c1b19;color:#f5f4f0;padding:12px 28px;display:flex;
align-items:center;justify-content:space-between;gap:20px}.bar h1{margin:0;font-size:17px;font-weight:600}
.bar h1 span{opacity:.6;font-weight:400}.who{display:flex;align-items:center;gap:8px;font-size:14px}
.who select{font:inherit;font-size:14px;padding:5px 8px;border-radius:7px;border:0}
.role{font-size:12px;padding:3px 8px;border-radius:20px;background:#3a3833}
.role.ok{background:#1f6f43}main{max-width:980px;margin:0 auto;padding:22px 28px 80px}
.intro{background:#fff;border:1px solid #e3e0d8;border-radius:12px;padding:18px 20px;margin-bottom:18px}
.intro h2{margin:0 0 6px;font-size:20px}.intro p{margin:4px 0;color:#4a4740}
.layers{display:grid;grid-template-columns:repeat(4,1fr);gap:8px;margin-top:12px}
.layer{background:#f5f4f0;border-radius:8px;padding:8px 10px;font-size:13px}.layer b{display:block}
.note{background:#fdf3e1;color:#6e4500;border-radius:10px;padding:10px 14px;margin-bottom:16px;font-size:14px}
.nav{display:flex;gap:8px;margin:6px 0 4px;flex-wrap:wrap}.nav a{text-decoration:none;background:#fff;
border:1px solid #e3e0d8;border-radius:20px;padding:6px 12px;font-size:14px}.nav b{margin-right:4px}
h3{font-size:13px;text-transform:uppercase;letter-spacing:.07em;color:#6b675f;margin:30px 0 4px}
.sub{color:#6b675f;font-size:14px;margin:0 0 10px}
.card{background:#fff;border:1px solid #e3e0d8;border-radius:12px;padding:16px 18px;margin-bottom:12px;scroll-margin-top:70px}
.card.done{border-color:#b9dcc6}.card.no{border-color:#e5bcbc}
.row1{display:flex;justify-content:space-between;align-items:flex-start;gap:14px}
.tag{display:inline-block;font-size:12px;font-weight:600;padding:2px 8px;border-radius:6px;background:#efebe2;
color:#5a554c;margin-right:8px}.who2{font-weight:600}.meta{color:#6b675f;font-size:13px;margin-top:2px}
.line{margin:10px 0 0;font-size:15px}.why{font-size:13px;color:#6b675f;margin-top:4px}
.btns{display:flex;gap:6px;flex-shrink:0}button{font:inherit;font-size:14px;padding:7px 14px;border-radius:8px;
border:1px solid #cfc9bd;background:#fff;cursor:pointer}.ok{background:#1f6f43;color:#fff;border-color:#1f6f43}
.rej{color:#9b2c2c;border-color:#e0b4b4}.box{background:#f7f6f2;border:1px solid #ebe7de;border-radius:8px;
padding:10px 12px;margin-top:10px;font-size:13.5px;white-space:pre-wrap}.box b{display:block;font-size:12px;
text-transform:uppercase;letter-spacing:.05em;color:#6b675f;margin-bottom:4px;white-space:normal}
details{margin-top:10px;font-size:13.5px}summary{cursor:pointer;color:#4a4740}details ol{margin:6px 0 0;padding-left:20px;color:#4a4740}
.res{margin-top:12px;border-radius:8px;padding:10px 12px;font-size:14px}.res.good{background:#e4f2e9;color:#155c35}
.res.bad{background:#f9e5e5;color:#8f2424}.res .box{background:#fff}
.auto{background:#fff;border:1px solid #e3e0d8;border-radius:12px}.arow{padding:10px 16px;border-top:1px solid #eeebe4;
font-size:14px}.arow:first-child{border-top:0}.arow .tag{background:#e7efe9;color:#2c5a3d}
.foot{color:#6b675f;font-size:13px;margin-top:34px}
"""


def _email_box(title: str, d: dict) -> str:
    body = f"To: {d.get('to', '')}\nSubject: {d.get('subject', '')}\n\n{d.get('body', '')}"
    return f"<div class='box'><b>{html.escape(title)}</b>{html.escape(body)}</div>"


def _card(it: dict, buttons: str, flash: tuple | None) -> str:
    cid = it["id"].replace(":", "-")
    meta = " · ".join(x for x in [html.escape(it.get("invoice") or ""), _money(it.get("amount")),
                                  f"{it['days']} days overdue" if it.get("days") else "",
                                  f"from the {it['source']}"] if x)
    parts = [f"<div class='card{' done' if it.get('decision') else ''}' id='{cid}'><div class='row1'><div>"
             f"<span class='tag'>{html.escape(it['type'])}</span><span class='who2'>{html.escape(it['customer'])}</span>"
             f"<div class='meta'>{meta}</div></div>"]
    d = it.get("decision")
    if buttons and not d:
        parts.append(f"<form method='post' action='/act#{cid}' class='btns'><input type='hidden' name='item' "
                     f"value='{html.escape(it['id'])}'>{buttons}</form>")
    parts.append("</div>")
    parts.append(f"<p class='line'>{html.escape(it['line'])}</p>")
    if it.get("why_you") and not d:
        parts.append(f"<div class='why'>Why it needs you: {html.escape(it['why_you'])}</div>")
    if it.get("email"):
        e = it["email"]
        parts.append(f"<div class='box'><b>Customer's email · {html.escape(e.get('from', ''))}</b>"
                     f"{html.escape(e.get('body', ''))}</div>")
    if it.get("preview") and not d:
        parts.append(_email_box("Email Remi drafted (not sent)", it["preview"]))
    if flash and flash[0] == it["id"] and not flash[1]:
        parts.append(f"<div class='res bad'>{html.escape(flash[2])}</div>")
    if d:
        verb = {"approve": "Approved", "reject": "Rejected", "done": "Marked done"}[d["choice"]]
        res = d.get("result") or {}
        extra = ""
        if res.get("kind") == "email":
            extra = _email_box("Placed in the outbox (this demo never sends email)", res["email"])
        elif res.get("kind") == "match":
            extra = f"<div class='box'><b>Recorded</b>{html.escape(res['text'])}</div>"
        elif d["choice"] == "reject":
            extra = "<div style='margin-top:4px'>Nothing was sent or recorded. The rejection is in the audit log.</div>"
        parts.append(f"<div class='res good'>\u2713 {verb} by <b>{html.escape(d['by'])}</b> "
                     f"({html.escape(d['role'].replace('_', ' '))}) at {d['at']}.{extra}</div>")
    if it.get("trail"):
        parts.append("<details><summary>How Remi decided</summary><ol>"
                     + "".join(f"<li>{html.escape(t)}</li>" for t in it["trail"]) + "</ol></details>")
    parts.append("</div>")
    return "".join(parts)


def page(run_dir: Path, person: str, flash: tuple | None = None, extra: str = "") -> str:
    meta = json.loads((run_dir / "meta.json").read_text())
    q = queue(run_dir)
    roster = load_roster()
    people = sorted((p for p in roster if not p.startswith("eval-")),
                    key=lambda p: (p != "vaibhav", roster[p] != "ar_manager", p))
    if person not in roster:
        person = people[0]
    role = roster[person]
    can = role == "ar_manager"
    opts = "".join(f"<option value='{html.escape(p)}'{' selected' if p == person else ''}>"
                   f"{html.escape(p)} ({html.escape(roster[p].replace('_', ' '))})</option>" for p in people)
    out = ["<!DOCTYPE html><html><head><meta charset='utf-8'><title>Remi · review queue</title>"
           f"<style>{CSS}</style></head><body><div class='bar'><h1>Remi <span>· Fenlo accounts receivable</span></h1>"
           "<form class='who' method='get' action='/as'>You are <select name='person' onchange='this.form.submit()'>"
           f"{opts}</select><span class='role{' ok' if can else ''}'>"
           f"{'can approve' if can else 'can view, cannot approve'}</span></form></div><main>"]
    n_inv = len(json.loads((run_dir / "result.json").read_text())["results"])
    n_mail = len(json.loads((run_dir / "replies.json").read_text()))
    open_approve = sum(1 for i in q["approve"] if not i.get("decision"))
    out.append(f"<div class='intro'><h2>Good morning. {open_approve} things need your decision.</h2>"
               f"<p>As of {meta['as_of']}, Remi checked Fenlo's overdue invoices against the bank "
               f"({n_inv} steps) and read {n_mail} customer emails. It handled {len(q['auto'])} on its own, "
               f"opened {len(q['tasks'])} tasks for other teams, and needs you for the rest. Nothing is ever "
               "sent without a person.</p><div class='layers'>"
               "<div class='layer'><b>1 · Code</b>does the maths and checks the bank</div>"
               "<div class='layer'><b>2 · Rulebook</b>the AR manager's rules decide the action</div>"
               f"<div class='layer'><b>3 · AI</b>reads every customer email and judges unclear payments · {html.escape(meta['reader'])}</div>"
               "<div class='layer'><b>4 · You</b>approve anything touching money or customers</div></div></div>")
    mode = meta.get("mode", "keyword")
    if mode == "replay":
        out.append(f"<div class='note'><b>Replay:</b> no API key is set, so these emails show Claude's real "
                   f"readings from a recorded run ({meta.get('recorded')}). Everything after the reading "
                   "(code, rulebook, policy, your approvals) runs live. Set <code>ANTHROPIC_API_KEY</code> "
                   "to read with Claude live.</div>")
    elif mode == "keyword":
        out.append("<div class='note'><b>No-AI comparison:</b> emails are read by keyword rules, so many are "
                   "misread or sent to you (52% right on the 337-email test vs 98% with Claude). This mode "
                   "exists to show what the AI adds.</div>")
    out.append(extra)
    secs = [("approve", "Needs your decision", "Approve or reject. You'll see the result right in the card.",
             "<button class='ok' name='choice' value='approve'>Approve</button>"
             "<button class='rej' name='choice' value='reject'>Reject</button>"),
            ("read", "For you to read", "Remi stopped and handed these to a person, and says why.",
             "<button name='choice' value='done'>Mark done</button>"),
            ("tasks", "Sent to other teams", "Billing, credit, legal and account owners get a task; reminders pause.",
             "<button name='choice' value='done'>Mark done</button>")]
    out.append("<div class='nav'>" + "".join(
        f"<a href='#{k}'><b>{sum(1 for i in q[k] if not i.get('decision'))}</b>{t}</a>" for k, t, _, _ in secs)
        + f"<a href='#auto'><b>{len(q['auto'])}</b>Handled by Remi</a></div>")
    for key, title, sub, btns in secs:
        out.append(f"<h3 id='{key}'>{title}</h3><p class='sub'>{sub}</p>")
        out += [_card(i, btns, flash) for i in q[key]] or ["<p class='sub'>Nothing here.</p>"]
    out.append("<h3 id='auto'>Handled by Remi on its own</h3><p class='sub'>Only safe, reversible steps: "
               "pausing reminders, or leaving things as they are.</p><div class='auto'>" + "".join(
                   f"<div class='arow'><span class='tag'>{html.escape(i['type'])}</span><b>{html.escape(i['customer'])}</b>"
                   f" · {html.escape(i.get('invoice') or '')}: {html.escape(i['line'])}</div>" for i in q["auto"])
               + "</div>")
    out.append(f"<p class='foot'>Run {meta['run_id']}. Every click, including blocked ones, is written to "
               "a tamper-evident audit log (runs/&lt;run&gt;/audit.jsonl). Roles come from examples/people.yaml.</p>"
               "</main></body></html>")
    return "".join(out)


def serve(run_dir: Path, port: int = PORT) -> None:
    state = {"flash": None}

    class Handler(BaseHTTPRequestHandler):
        def _person(self):
            for part in (self.headers.get("Cookie") or "").split(";"):
                k, _, v = part.strip().partition("=")
                if k == "remi_person":
                    return v
            return "vaibhav"

        def _send(self, body: str):
            data = body.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _redirect(self, where: str, cookie: str | None = None):
            self.send_response(303)
            if cookie:
                self.send_header("Set-Cookie", f"remi_person={cookie}; Path=/; SameSite=Lax")
            self.send_header("Location", where)
            self.end_headers()

        def do_GET(self):
            if self.path.startswith("/as"):
                from urllib.parse import urlparse
                p = (parse_qs(urlparse(self.path).query).get("person") or ["vaibhav"])[0]
                return self._redirect("/", cookie=p if p in load_roster() else "vaibhav")
            self._send(page(run_dir, self._person(), state["flash"]))
            state["flash"] = None

        def do_POST(self):
            form = parse_qs(self.rfile.read(int(self.headers.get("Content-Length", 0))).decode())
            get = lambda k: (form.get(k) or [""])[0]
            item = get("item")
            ok, msg = act(run_dir, item, get("choice"), self._person())
            state["flash"] = (item, ok, msg)
            self._redirect("/#" + item.replace(":", "-"))

        def log_message(self, *a):
            pass

    print(f"Review queue for {run_dir.name}: open http://localhost:{port}  (Ctrl+C to stop)")
    HTTPServer(("127.0.0.1", port), Handler).serve_forever()
