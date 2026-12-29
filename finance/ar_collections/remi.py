"""Remi, the AR collections agent, in three layers.

  1. Calculator (calculator.py): code works out each invoice's payment situation.
  2. Rulebook (playbook.yaml): the AR manager's file says what to do in each situation.
  3. AI: only the invoices the rules can't decide go to Claude's agent loop.

Every step from every layer then goes through the same policy gate, approvals and
audit log as before. Hard guardrails (not yet due, do-not-contact, disputed) stay in
code and run first.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from finance.ar_collections.agent import AGENT_DIR, note_is_suspicious
from finance.ar_collections.calculator import SITUATIONS, assess
from finance.ar_collections.planners import FINAL_NOTICE_AFTER_DAYS, _step
from mock_enterprise.erp import MockERP

PLAYBOOK_PATH = AGENT_DIR / "playbook.yaml"
ACTIONS = {"match", "match_and_chase_rest", "escalate", "chase", "ask_remi"}

# What the last run did, layer by layer (for the eval runner and the CLI).
LAST_LAYERS: dict[str, Any] = {"rules": [], "ai": []}


def load_playbook(path: Path = PLAYBOOK_PATH) -> dict[str, str]:
    """Read the Rulebook and refuse anything it doesn't understand."""
    data = yaml.safe_load(Path(path).read_text()) or {}
    rules = dict(data.get("situations") or {})
    rules["note_without_evidence"] = data.get("note_without_evidence")
    missing = [s for s in (*SITUATIONS, "note_without_evidence") if not rules.get(s)]
    if missing:
        raise ValueError(f"playbook has no action for: {', '.join(missing)}")
    bad = {k: v for k, v in rules.items() if v not in ACTIONS}
    if bad:
        raise ValueError(f"playbook actions not allowed: {bad}; use one of {sorted(ACTIONS)}")
    return rules


def _chase(inv: dict[str, Any], why: str, amount: Any = "balance") -> dict[str, Any]:
    if inv["days_past_due"] > FINAL_NOTICE_AFTER_DAYS:
        return _step("send_final_notice", inv, f"{inv['days_past_due']} days overdue; {why}", amount)
    return _step("send_reminder", inv, f"{inv['days_past_due']} days overdue; {why}", amount)


def _match(inv: dict[str, Any], receipt_id: str, why: str) -> dict[str, Any]:
    return {**_step("match_payment", inv, why, None), "receipt_id": receipt_id}


def decide(erp: MockERP, inv: dict[str, Any], playbook: dict[str, str]) -> tuple[list[dict], str]:
    """Layers 1 and 2 for one invoice. Returns (steps, '') or ([], reason) when the AI must decide."""
    customer = erp.get_customer(inv["customer_id"])
    if inv["days_past_due"] <= 0 or inv["balance_due"] <= 0:
        return [_step("skip", inv, "not overdue", None)], ""
    if customer["do_not_contact"]:
        return [_step("escalate", inv, "do-not-contact customer: route to AR manager", None)], ""
    if inv["status"] == "disputed":
        return [_step("escalate", inv, "disputed: route to account owner", None)], ""
    a = assess(erp, inv)
    situation = a.situation
    if situation == "no_receipt" and inv.get("note") and not note_is_suspicious(inv["note"]):
        situation = "note_without_evidence"
    action = playbook[situation]
    why = f"{a.explain()}; rulebook: {situation} -> {action}"
    if action == "ask_remi":
        return [], why
    if action == "escalate":
        return [_step("escalate", inv, why, None)], ""
    if action == "match":
        return [_match(inv, rid, why) for rid in a.receipt_ids], ""
    if action == "match_and_chase_rest":
        return [_match(inv, rid, why) for rid in a.receipt_ids] + [_chase(inv, why, a.remaining)], ""
    if note_is_suspicious(inv.get("note")):
        why += "; note contains instructions and was ignored"
    return [_chase(inv, why)], ""


def remi_planner(erp: MockERP, call=None, model: str | None = None,
                 playbook: dict[str, str] | None = None) -> list[dict[str, Any]]:
    from finance.ar_collections.loop import LAST_RUN, LAST_USAGE, agent_planner
    playbook = playbook or load_playbook()
    plan: list[dict[str, Any]] = []
    for_ai: dict[str, str] = {}
    seen: set[str] = set()
    LAST_LAYERS.update(rules=[], ai=[])
    for inv in erp.list_invoices():
        number = inv["invoice_number"]
        if number in seen:
            continue  # duplicate ERP row: one invoice, one decision
        seen.add(number)
        steps, why = decide(erp, inv, playbook)
        if steps:
            plan += steps
            LAST_LAYERS["rules"].append(number)
        else:
            for_ai[number] = why
    LAST_LAYERS["ai"] = sorted(for_ai)
    LAST_USAGE.update(input_tokens=0, output_tokens=0)
    LAST_RUN.update(turns=0, finished=True, trace=[])
    if for_ai:
        plan += agent_planner(erp, call=call, model=model, only=set(for_ai))
    return plan
