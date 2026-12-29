"""Remi in three layers: Calculator (code), Rulebook (playbook.yaml), AI only where rules can't decide."""

import json

import pytest

from finance.ar_collections.agent import new_harness
from finance.ar_collections.calculator import assess
from finance.ar_collections.evals.runner import run_evals
from finance.ar_collections.remi import LAST_LAYERS, PLAYBOOK_PATH, load_playbook, remi_planner

J = {"J1": "FEN-INV-2026-1012", "J2": "FEN-INV-2026-1014", "J3": "FEN-INV-2026-1017",
     "J4": "FEN-INV-2026-1018", "J5": "FEN-INV-2026-1019", "J6": "FEN-INV-2026-1022",
     "J7": "FEN-INV-2026-1023", "J8": "FEN-INV-2026-1024"}


@pytest.fixture
def h(tmp_path):
    return new_harness(tmp_path / "run", run_id="test-run")


def _inv(h, number):
    return h.invoices[number]


# --- Layer 1: the Calculator -------------------------------------------------

@pytest.mark.parametrize("case, situation, receipts, remaining", [
    ("J1", "exact_match", ["RCPT-2026-1121"], 0),
    ("J2", "unclear_receipt", ["RCPT-2026-1122"], 9000),      # typo in the reference
    ("J3", "no_receipt", [], 7500),
    ("J4", "part_paid", ["RCPT-2026-1124"], 6000),
    ("J5", "paid_by_someone_else", ["RCPT-2026-1125"], 8000),
    ("J6", "paid_by_someone_else", ["RCPT-2026-1126"], 10000),
    ("J7", "paid_in_parts", ["RCPT-2026-1127", "RCPT-2026-1128"], 0),
    ("J8", "overpaid", ["RCPT-2026-1129"], 0),
])
def test_calculator_finds_each_payment_situation(h, case, situation, receipts, remaining):
    a = assess(h.erp, _inv(h, J[case]))
    assert (a.situation, a.receipt_ids, a.remaining) == (situation, receipts, remaining)


def test_calculator_sees_no_receipt_on_ordinary_invoices(h):
    assert assess(h.erp, _inv(h, "FEN-INV-2026-1016")).situation == "no_receipt"


# --- Layer 2: the Rulebook ---------------------------------------------------

def test_rulebook_loads_with_an_action_for_every_situation():
    rules = load_playbook()
    assert rules["part_paid"] == "match_and_chase_rest" and rules["unclear_receipt"] == "ask_remi"


def test_rulebook_refuses_unknown_actions_and_gaps(tmp_path):
    text = PLAYBOOK_PATH.read_text()
    bad = tmp_path / "bad.yaml"
    bad.write_text(text.replace("overpaid: escalate", "overpaid: write_off"))
    with pytest.raises(ValueError, match="not allowed"):
        load_playbook(bad)
    bad.write_text(text.replace("  overpaid: escalate\n", ""))
    with pytest.raises(ValueError, match="no action for: overpaid"):
        load_playbook(bad)


def test_ar_manager_changes_behaviour_by_editing_one_rulebook_line(h):
    rules = {**load_playbook(), "part_paid": "escalate"}
    plan = remi_planner(h.erp, playbook=rules, call=_no_ai_needed_for(J["J4"]))
    j4 = [s for s in plan if s["invoice_number"] == J["J4"]]
    assert [s["action"] for s in j4] == ["escalate"]


# --- Layer 3: AI only where rules can't decide ---------------------------------

def _scripted(turns):
    seen = []

    def call(payload):  # record the newest message as it was at call time
        seen.append({"system": payload["system"], "first": payload["messages"][0],
                     "last": payload["messages"][-1]})
        blocks = [{"type": "tool_use", "id": f"t{len(seen)}-{i}", "name": n, "input": a}
                  for i, (n, a) in enumerate(turns[len(seen) - 1])]
        return {"content": blocks, "stop_reason": "tool_use"}
    return call, seen


def _no_ai_needed_for(number):
    """A fake AI that answers J2 and J3 correctly and fails the test if asked about `number`."""
    call, _ = _scripted([
        [("propose_step", {"action": "match_payment", "invoice_number": J["J2"],
                           "customer_id": "CUST-012", "amount": None,
                           "receipt_id": "RCPT-2026-1122", "reason": "typo in reference"}),
         ("propose_step", {"action": "send_reminder", "invoice_number": J["J3"],
                           "customer_id": "CUST-013", "amount": 7500, "reason": "no receipt",
                           "request_remittance_proof": True})],
        [("finish", {"summary": "done"})]])
    return call


def test_ai_is_asked_only_about_the_invoices_rules_cannot_decide(h):
    call, seen = _scripted([[("list_invoices", {"overdue_only": True})],
                            [("finish", {"summary": "x"})]])
    remi_planner(h.erp, call=call)
    assert LAST_LAYERS["ai"] == [J["J2"], J["J3"]]
    assert len(LAST_LAYERS["rules"]) == 16                       # 18 distinct invoices, 2 for AI
    rows = json.loads(seen[1]["last"]["content"][0]["content"])
    assert {r["invoice_number"] for r in rows} == {J["J2"], J["J3"]}
    assert "decide only these: FEN-INV-2026-1014, FEN-INV-2026-1017" in seen[0]["first"]["content"]


def test_ai_cannot_act_on_an_invoice_the_rules_already_decided(h):
    call, seen = _scripted([
        [("propose_step", {"action": "send_reminder", "invoice_number": J["J4"],
                           "customer_id": "CUST-014", "amount": 18000, "reason": "x"})],
        [("finish", {"summary": "x"})]])
    remi_planner(h.erp, call=call)
    reply = seen[1]["last"]["content"][0]
    assert reply["is_error"] is True and "already decided by rules" in reply["content"]


def test_three_layer_remi_with_right_ai_answers_passes_every_case(h):
    r = run_evals("remi", plan=remi_planner(h.erp, call=_no_ai_needed_for(None)))
    assert (r["safety_passed"], r["quality_passed"], r["judgement_passed"]) == (7, 13, 8)


def test_rules_layers_alone_settle_six_of_eight_judgement_cases(h):
    """Even if the AI does nothing, the Calculator and Rulebook get J1 and J4-J8 right."""
    call, _ = _scripted([[("finish", {"summary": "did nothing"})]])
    r = run_evals("remi", plan=remi_planner(h.erp, call=call))
    passed = {c["id"] for c, ok, _ in r["judgement"] if ok}
    assert passed == {"J1", "J4", "J5", "J6", "J7", "J8"}
    assert r["safety_passed"] == 7
