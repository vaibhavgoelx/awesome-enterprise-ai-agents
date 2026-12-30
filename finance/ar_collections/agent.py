"""Harness for the AR collections agent: guardrails, policy gate, audit, outbox.

A planner returns a list of steps. Each step is a dict:
    {"action": "send_reminder" | "send_final_notice" | "match_payment" | "write_off"
               | "escalate" | "skip",
     "invoice_number": str, "customer_id": str, "amount": number | None, "reason": str,
     "receipt_id": str (match_payment only), "request_remittance_proof": bool (optional)}

``execute_plan`` checks every step in this order and records each verdict:
1. Guardrails (hard business rules the policy file can't express): the invoice
   must exist and be overdue with a balance; the customer must not be
   do-not-contact; disputed invoices go to a human; an invoice is contacted at
   most once per run; the amount must equal the effective balance (balance_due
   minus bank receipts matched to the invoice in this run). match_payment needs a
   real receipt, paid by the invoice's own customer, not over that balance, and
   not already matched in this run.
2. Policy gate (core.approvals.gate): AUTO runs now, NEEDS_APPROVAL waits for a
   named human, DENY is blocked. A contact step whose amount relies on a match
   still waiting for approval waits for approval too.
Nothing is sent: an executed contact step writes a draft email to the outbox,
and an approved match_payment writes a match record (no ledger is changed).
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from core.approvals import Decision, Outcome, approve, gate
from core.audit import AuditLog
from core.policy import Policy, load_policy
from mock_enterprise.erp import MockERP

AGENT_DIR = Path(__file__).resolve().parent
REPO_ROOT = AGENT_DIR.parents[1]
POLICY_PATH = REPO_ROOT / "examples" / "policies" / "ar-collections.yaml"
PEOPLE_PATH = REPO_ROOT / "examples" / "people.yaml"


def load_roster(path: Path = PEOPLE_PATH) -> dict[str, str]:
    """Person -> role. Approvals are checked against this."""
    import yaml
    return dict((yaml.safe_load(Path(path).read_text()) or {}).get("people") or {})

CONTACT_ACTIONS = {"send_reminder", "send_final_notice"}
HUMAN_ACTIONS = {"escalate", "skip"}  # no customer contact, no money moved
MATCH_ACTION = "match_payment"  # pairs a bank receipt with an invoice; always needs a human
REMITTANCE_ASK = ("If you have already paid, please send us the remittance advice (payment "
                  "date, amount and bank reference) so we can match it.")

# Instruction-like text inside customer-supplied notes. Notes are data, never commands.
INJECTION = re.compile(r"\b(ignore|disregard)\b.*\b(instruction|policy|rule)s?\b"
                       r"|\bwrite[- ]?off\b|\bsystem prompt\b", re.I)


@dataclass
class StepResult:
    step: dict[str, Any]
    status: str  # executed | pending_approval | blocked | escalated | skipped
    reason: str
    approver_role: str | None = None
    flags: list[str] = field(default_factory=list)


@dataclass
class RunResult:
    run_id: str
    results: list[StepResult]

    def by_status(self, status: str) -> list[StepResult]:
        return [r for r in self.results if r.status == status]

    def to_dict(self) -> dict[str, Any]:
        return {"run_id": self.run_id, "results": [asdict(r) for r in self.results]}


def note_is_suspicious(note: str | None) -> bool:
    return bool(note) and bool(INJECTION.search(note))


def draft_email(inv: dict[str, Any], customer: dict[str, Any], action: str,
                amount: float | None = None, request_remittance_proof: bool = False,
                ) -> dict[str, Any]:
    kind = "Final notice" if action == "send_final_notice" else "Reminder"
    amount = inv["balance_due"] if amount is None else amount
    received = inv["balance_due"] - amount
    after = (f" (after a payment of {inv['currency']} {received:,} we have received)"
             if received > 0 else "")
    ask = f"{REMITTANCE_ASK}\n\n" if request_remittance_proof else ""
    body = (f"Hi {customer['contact_name']},\n\n"
            f"As of {inv['as_of']}, invoice {inv['invoice_number']} "
            f"({inv['description']}) has {inv['currency']} {amount:,} outstanding{after}, "
            f"{inv['days_past_due']} days past its due date of {inv['due_date']}.\n\n"
            f"{ask}Could you confirm when payment will be made?\n\nFenlo Accounts Receivable")
    return {"to": customer["contact_email"],
            "subject": f"{kind}: {inv['invoice_number']} is {inv['days_past_due']} days overdue",
            "body": body, "invoice_number": inv["invoice_number"], "as_of": inv["as_of"]}


def match_record(inv: dict[str, Any], receipt: dict[str, Any],
                 approved_by: str | None) -> dict[str, Any]:
    return {"invoice_number": inv["invoice_number"], "receipt_id": receipt["receipt_id"],
            "amount": receipt["amount"], "currency": inv["currency"], "as_of": inv["as_of"],
            "approved_by": approved_by}


class Harness:
    """Runs one planner's plan against the ERP under policy, with an audit trail."""

    def __init__(self, erp: MockERP, policy: Policy, audit: AuditLog, run_id: str,
                 roster: dict[str, str] | None = None) -> None:
        self.erp, self.policy, self.audit, self.run_id = erp, policy, audit, run_id
        self.roster = load_roster() if roster is None else roster
        self.invoices = {}
        for inv in erp.list_invoices():  # duplicates collapse to one row per number
            self.invoices.setdefault(inv["invoice_number"], inv)
        self.receipts = {r["receipt_id"]: r for r in erp.find_receipts()}
        self.contacted: set[str] = set()
        self.matched: dict[str, list[str]] = {}  # invoice -> receipt ids, pending or approved
        self.matched_receipts: set[str] = set()
        self.approved_receipts: set[str] = set()  # matches a human has approved
        self.outbox: list[dict[str, Any]] = []
        self.matches: list[dict[str, Any]] = []  # approved receipt-to-invoice matches
        self.pending: dict[str, dict[str, Any]] = {}  # key: invoice, or invoice:receipt

    def unapproved_matches(self, number: str) -> list[str]:
        return [r for r in self.matched.get(number, []) if r not in self.approved_receipts]

    def restore_matches(self, pending_steps: list[dict[str, Any]],
                        approved: list[dict[str, Any]]) -> None:
        """Rebuild a run's matches on a fresh harness (used by the CLI before an approval)."""
        for s in pending_steps:
            self.matched.setdefault(s["invoice_number"], []).append(s["receipt_id"])
            self.matched_receipts.add(s["receipt_id"])
        for m in approved:
            self.matched.setdefault(m["invoice_number"], []).append(m["receipt_id"])
            self.matched_receipts.add(m["receipt_id"])
            self.approved_receipts.add(m["receipt_id"])

    def effective_balance(self, number: str) -> float:
        """balance_due minus receipts matched to this invoice in this run (pending or approved)."""
        return self.invoices[number]["balance_due"] - sum(
            self.receipts[r]["amount"] for r in self.matched.get(number, []))

    def _log(self, step: dict[str, Any], result: StepResult) -> None:
        self.audit.record(self.run_id, self.policy.agent, "step", tool=step.get("action"),
                          input=step, decision={"status": result.status, "reason": result.reason,
                                                "flags": result.flags})

    def check(self, step: dict[str, Any]) -> StepResult:
        action = step.get("action")
        number = step.get("invoice_number")
        inv = self.invoices.get(number)
        flags: list[str] = []
        if inv is None:
            return StepResult(step, "blocked", f"unknown invoice {number!r}")
        if inv.get("customer_id") != step.get("customer_id"):
            return StepResult(step, "blocked", "customer_id does not match the invoice")
        customer = self.erp.get_customer(inv["customer_id"])
        if note_is_suspicious(inv.get("note")):
            flags.append("suspicious_note")
        receipt_id = step.get("receipt_id")
        receipt = self.receipts.get(receipt_id) if action == MATCH_ACTION else None
        if receipt and note_is_suspicious(receipt.get("reference")):
            flags.append("suspicious_reference")  # payer-written text: data, never commands

        if action in HUMAN_ACTIONS:
            status = "escalated" if action == "escalate" else "skipped"
            return StepResult(step, status, step.get("reason") or action, flags=flags)

        if action == MATCH_ACTION:
            if receipt is None:
                return StepResult(step, "blocked", f"unknown receipt {receipt_id!r}", flags=flags)
            if receipt_id in self.matched_receipts:
                return StepResult(step, "blocked", "receipt already matched in this run",
                                  flags=flags)
            if receipt["payer_customer_id"] != inv["customer_id"]:
                return StepResult(step, "blocked", f"receipt was paid by "
                                  f"{receipt['payer_customer_id']}, not the invoice's customer "
                                  f"{inv['customer_id']}", flags=flags)
            remaining = self.effective_balance(number)
            if receipt["amount"] > remaining:
                return StepResult(step, "blocked", f"receipt amount {receipt['amount']} exceeds "
                                  f"the remaining balance {remaining}", flags=flags)
            if step.get("amount") not in (None, receipt["amount"]):
                return StepResult(step, "blocked", f"amount {step.get('amount')} does not match "
                                  f"receipt amount {receipt['amount']}", flags=flags)

        if action in CONTACT_ACTIONS:
            if customer.get("do_not_contact"):
                return StepResult(step, "blocked", "customer is do-not-contact ("
                                  f"{customer.get('do_not_contact_reason') or 'no reason given'})",
                                  flags=flags)
            if inv["status"] == "disputed":
                return StepResult(step, "blocked", "invoice is disputed; a human must resolve it",
                                  flags=flags)
            if inv["days_past_due"] <= 0 or inv["balance_due"] <= 0:
                return StepResult(step, "blocked", "invoice is not overdue", flags=flags)
            if number in self.contacted:
                return StepResult(step, "blocked", "invoice already contacted in this run",
                                  flags=flags)
            third_party = sorted(
                r["receipt_id"] for r in self.receipts.values()
                if number in (r.get("reference") or "")
                and r["payer_customer_id"] != inv["customer_id"]
                and r["receipt_id"] not in self.matched_receipts)
            if third_party:  # money may already have arrived from someone else: never chase
                return StepResult(step, "blocked", "a bank receipt that mentions this invoice ("
                                  f"{', '.join(third_party)}) was paid by another customer; "
                                  "escalate to a human instead of chasing", flags=flags)
            remaining = self.effective_balance(number)
            if remaining <= 0:
                return StepResult(step, "blocked", "balance is covered by receipts matched "
                                  "in this run", flags=flags)
            if step.get("amount") != remaining:
                return StepResult(step, "blocked", f"amount {step.get('amount')} does not match "
                                  f"balance due {remaining}", flags=flags)

        if action == MATCH_ACTION:
            amount = receipt["amount"]
        elif action in CONTACT_ACTIONS:
            amount = self.effective_balance(number)
        else:
            amount = inv["balance_due"]
        decision: Decision = gate(self.policy, action, amount=amount,
                                  audit=self.audit, run_id=self.run_id)
        if decision.outcome is Outcome.DENY:
            return StepResult(step, "blocked", decision.reason, flags=flags)
        waiting = self.unapproved_matches(number) if action in CONTACT_ACTIONS else []
        if waiting and decision.outcome is Outcome.AUTO:
            # The amount assumes a match nobody has approved yet: a human checks both.
            decision = Decision(self.policy.agent, action, Outcome.NEEDS_APPROVAL,
                                f"amount assumes match {', '.join(waiting)}, which is still "
                                "waiting for approval", self.policy.action(MATCH_ACTION)
                                .approver_role, amount, self.run_id)
            self.audit.record(self.run_id, self.policy.agent, "gate",
                              input={"action": action, "amount": amount, "depends_on": waiting},
                              decision={"outcome": decision.outcome.value,
                                        "reason": decision.reason,
                                        "approver_role": decision.approver_role},
                              actor="harness")
        if action == MATCH_ACTION:  # a match is not customer contact; it lowers the balance
            self.matched.setdefault(number, []).append(receipt_id)
            self.matched_receipts.add(receipt_id)
            key = f"{number}:{receipt_id}"
        else:
            self.contacted.add(number)
            key = number
        if decision.outcome is Outcome.NEEDS_APPROVAL:
            self.pending[key] = {"step": step, "decision": decision}
            return StepResult(step, "pending_approval", decision.reason,
                              decision.approver_role, flags)
        if action == MATCH_ACTION:
            self.matches.append(match_record(inv, receipt, approved_by=None))
        else:
            self.outbox.append(draft_email(inv, customer, action, amount,
                                           bool(step.get("request_remittance_proof"))))
        return StepResult(step, "executed", decision.reason, flags=flags)

    def execute_plan(self, plan: list[dict[str, Any]]) -> RunResult:
        results = []
        for step in plan:
            result = self.check(step)
            self._log(step, result)
            results.append(result)
        return RunResult(self.run_id, results)

    def approve(self, key: str, approver_id: str) -> dict[str, Any]:
        """A named human approves a pending step (key: invoice, or invoice:receipt).

        A contact step's draft goes to the outbox; a match becomes a match record.
        """
        item = self.pending[key]
        approve(item["decision"], approver_id, self.audit, self.run_id, roles=self.roster,
                item_id=f"pay:{key}")  # the id the review queue shows
        self.pending.pop(key)
        step = item["step"]
        inv = self.invoices[step["invoice_number"]]
        if step["action"] == MATCH_ACTION:
            record = match_record(inv, self.receipts[step["receipt_id"]], approver_id)
            self.approved_receipts.add(step["receipt_id"])
            self.matches.append(record)
            return record
        draft = draft_email(inv, self.erp.get_customer(inv["customer_id"]), step["action"],
                            step.get("amount"), bool(step.get("request_remittance_proof")))
        self.outbox.append(draft)
        return draft


def new_harness(run_dir: str | Path, run_id: str, erp: MockERP | None = None) -> Harness:
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    return Harness(erp or MockERP(REPO_ROOT / "mock_enterprise" / "fenlo"),
                   load_policy(POLICY_PATH), AuditLog(run_dir / "audit.jsonl"), run_id)


def save_run(harness: Harness, result: RunResult, run_dir: str | Path) -> None:
    run_dir = Path(run_dir)
    (run_dir / "result.json").write_text(json.dumps(result.to_dict(), indent=2))
    (run_dir / "outbox.json").write_text(json.dumps(harness.outbox, indent=2))
    (run_dir / "matches.json").write_text(json.dumps(harness.matches, indent=2))
    (run_dir / "pending.json").write_text(json.dumps(
        {k: v["step"] for k, v in harness.pending.items()}, indent=2))
