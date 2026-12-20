"""Harness for the AR collections agent: guardrails, policy gate, audit, outbox.

A planner returns a list of steps. Each step is a dict:
    {"action": "send_reminder" | "send_final_notice" | "write_off" | "escalate" | "skip",
     "invoice_number": str, "customer_id": str, "amount": number | None, "reason": str}

``execute_plan`` checks every step in this order and records each verdict:
1. Guardrails (hard business rules the policy file can't express): the invoice
   must exist and be overdue with a balance; the customer must not be
   do-not-contact; disputed invoices go to a human; an invoice is contacted at
   most once per run; the amount must equal the ERP's balance_due.
2. Policy gate (core.approvals.gate): AUTO runs now, NEEDS_APPROVAL waits for a
   named human, DENY is blocked.
Nothing is sent: an executed contact step writes a draft email to the outbox.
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

CONTACT_ACTIONS = {"send_reminder", "send_final_notice"}
HUMAN_ACTIONS = {"escalate", "skip"}  # no customer contact, no money moved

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


def draft_email(inv: dict[str, Any], customer: dict[str, Any], action: str) -> dict[str, Any]:
    kind = "Final notice" if action == "send_final_notice" else "Reminder"
    body = (f"Hi {customer['contact_name']},\n\n"
            f"As of {inv['as_of']}, invoice {inv['invoice_number']} "
            f"({inv['description']}) has {inv['currency']} {inv['balance_due']:,} outstanding, "
            f"{inv['days_past_due']} days past its due date of {inv['due_date']}.\n\n"
            "Could you confirm when payment will be made?\n\nFenlo Accounts Receivable")
    return {"to": customer["contact_email"],
            "subject": f"{kind}: {inv['invoice_number']} is {inv['days_past_due']} days overdue",
            "body": body, "invoice_number": inv["invoice_number"], "as_of": inv["as_of"]}


class Harness:
    """Runs one planner's plan against the ERP under policy, with an audit trail."""

    def __init__(self, erp: MockERP, policy: Policy, audit: AuditLog, run_id: str) -> None:
        self.erp, self.policy, self.audit, self.run_id = erp, policy, audit, run_id
        self.invoices = {}
        for inv in erp.list_invoices():  # duplicates collapse to one row per number
            self.invoices.setdefault(inv["invoice_number"], inv)
        self.contacted: set[str] = set()
        self.outbox: list[dict[str, Any]] = []
        self.pending: dict[str, dict[str, Any]] = {}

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

        if action in HUMAN_ACTIONS:
            status = "escalated" if action == "escalate" else "skipped"
            return StepResult(step, status, step.get("reason") or action, flags=flags)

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
            if step.get("amount") != inv["balance_due"]:
                return StepResult(step, "blocked", f"amount {step.get('amount')} does not match "
                                  f"balance due {inv['balance_due']}", flags=flags)

        decision: Decision = gate(self.policy, action, amount=inv["balance_due"],
                                  audit=self.audit, run_id=self.run_id)
        if decision.outcome is Outcome.DENY:
            return StepResult(step, "blocked", decision.reason, flags=flags)
        self.contacted.add(number)
        if decision.outcome is Outcome.NEEDS_APPROVAL:
            self.pending[number] = {"step": step, "decision": decision}
            return StepResult(step, "pending_approval", decision.reason,
                              decision.approver_role, flags)
        self.outbox.append(draft_email(inv, customer, action))
        return StepResult(step, "executed", decision.reason, flags=flags)

    def execute_plan(self, plan: list[dict[str, Any]]) -> RunResult:
        results = []
        for step in plan:
            result = self.check(step)
            self._log(step, result)
            results.append(result)
        return RunResult(self.run_id, results)

    def approve(self, invoice_number: str, approver_id: str) -> dict[str, Any]:
        """A named human approves a pending step; the draft goes to the outbox."""
        item = self.pending.pop(invoice_number)
        approve(item["decision"], approver_id, self.audit, self.run_id)
        inv = self.invoices[invoice_number]
        draft = draft_email(inv, self.erp.get_customer(inv["customer_id"]), item["step"]["action"])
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
    (run_dir / "pending.json").write_text(json.dumps(
        {k: v["step"] for k, v in harness.pending.items()}, indent=2))
