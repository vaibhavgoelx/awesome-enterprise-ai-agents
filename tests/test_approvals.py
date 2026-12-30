from pathlib import Path

import pytest

from core.approvals import ApprovalError, Decision, Outcome, approve, gate
from core.audit import AuditLog
from core.policy import load_policy

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "policies" / "ar-collections.yaml"


@pytest.fixture
def policy():
    return load_policy(EXAMPLE)


def test_send_reminder_at_threshold_is_auto(policy):
    d = gate(policy, "send_reminder", amount=10000)
    assert d.outcome is Outcome.AUTO
    assert d.approver_role is None


def test_send_reminder_over_threshold_needs_approval(policy):
    d = gate(policy, "send_reminder", amount=10001)
    assert d.outcome is Outcome.NEEDS_APPROVAL
    assert "threshold" in d.reason


def test_send_reminder_over_threshold_needs_ar_manager(policy):
    d = gate(policy, "send_reminder", amount=10001)
    assert d.outcome is Outcome.NEEDS_APPROVAL
    assert d.approver_role == "ar_manager"


def test_send_reminder_without_amount_is_auto(policy):
    assert gate(policy, "send_reminder").outcome is Outcome.AUTO


def test_send_final_notice_needs_ar_manager(policy):
    d = gate(policy, "send_final_notice")
    assert d.outcome is Outcome.NEEDS_APPROVAL
    assert d.approver_role == "ar_manager"


def test_write_off_is_denied_even_at_amount_1(policy):
    d = gate(policy, "write_off", amount=1)
    assert d.outcome is Outcome.DENY
    assert "denied by policy" in d.reason


def test_unknown_action_is_denied(policy):
    d = gate(policy, "refund_customer")
    assert d.outcome is Outcome.DENY
    assert "not listed" in d.reason


def test_approving_a_deny_raises(policy, tmp_path):
    audit = AuditLog(tmp_path / "audit.jsonl")
    d = gate(policy, "write_off", amount=1, audit=audit, run_id="r1")
    with pytest.raises(ApprovalError, match="only NEEDS_APPROVAL"):
        approve(d, "alice", audit, "r1", item_id="INV-1")
    assert [r["event"] for r in audit.replay("r1")] == ["gate"]  # nothing approved


def test_approving_an_auto_raises(policy, tmp_path):
    audit = AuditLog(tmp_path / "audit.jsonl")
    d = gate(policy, "send_reminder", audit=audit, run_id="r1")
    with pytest.raises(ApprovalError):
        approve(d, "alice", audit, "r1", item_id="INV-1")


def test_nan_amount_is_rejected(policy):
    with pytest.raises(TypeError):
        gate(policy, "send_reminder", amount=float("nan"))


def test_every_decision_and_approval_is_audited(policy, tmp_path):
    audit = AuditLog(tmp_path / "audit.jsonl")
    calls = [("send_reminder", 500), ("send_reminder", 20000),
             ("send_final_notice", None), ("write_off", 1), ("refund_customer", None)]
    decisions = [gate(policy, a, amount=amt, audit=audit, run_id="r1") for a, amt in calls]
    approve(decisions[1], "alice", audit, "r1", item_id="INV-1")
    approve(decisions[2], "bob", audit, "r1", item_id="INV-2")

    records = audit.replay("r1")
    gates = [r for r in records if r["event"] == "gate"]
    approvals = [r for r in records if r["event"] == "approval"]
    assert [g["decision"]["outcome"] for g in gates] == [
        "AUTO", "NEEDS_APPROVAL", "NEEDS_APPROVAL", "DENY", "DENY"]
    assert [a["actor"] for a in approvals] == ["alice", "bob"]
    assert [a["input"]["action"] for a in approvals] == ["send_reminder", "send_final_notice"]
    assert [a["input"]["item"] for a in approvals] == ["INV-1", "INV-2"]
    assert all(r["agent"] == "ar-collections" for r in records)
    assert audit.verify() == (True, None)


def test_approval_needs_the_right_role_and_refusals_are_logged(tmp_path):
    from core.approvals import ApprovalError, Decision, Outcome, approve
    from core.audit import AuditLog
    audit = AuditLog(tmp_path / "a.jsonl")
    d = Decision("ar", "match_payment", Outcome.NEEDS_APPROVAL, "x", "ar_manager", 100, "r1")
    roles = {"priya": "ar_manager", "arjun": "collector"}
    with pytest.raises(ApprovalError, match="is 'collector'; this needs 'ar_manager'"):
        approve(d, "arjun", audit, "r1", roles=roles, item_id="INV-1")
    with pytest.raises(ApprovalError, match="not on the roster"):
        approve(d, "stranger", audit, "r1", roles=roles, item_id="INV-1")
    assert approve(d, "priya", audit, "r1", roles=roles, item_id="INV-1")["actor"] == "priya"
    events = [r["event"] for r in audit._read()]
    assert events.count("approval_refused") == 2 and events.count("approval") == 1
    assert {r["input"]["item"] for r in audit._read()} == {"INV-1"}  # refusals name it too


def test_an_approval_without_an_item_id_is_refused(tmp_path):
    audit = AuditLog(tmp_path / "a.jsonl")
    d = Decision("ar", "match_payment", Outcome.NEEDS_APPROVAL, "x", "ar_manager", 100, "r1")
    with pytest.raises(ApprovalError, match="item_id"):
        approve(d, "priya", audit, "r1", item_id=" ")
