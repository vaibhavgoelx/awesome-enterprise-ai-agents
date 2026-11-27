from pathlib import Path

import pytest

from core.policy import PolicyError, load_policy

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "policies" / "ar-collections.yaml"


def _write(tmp_path, text):
    path = tmp_path / "policy.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_example_policy_loads():
    p = load_policy(EXAMPLE)
    assert p.agent == "ar-collections"
    assert p.allowed_tools == {"erp.list_invoices", "erp.get_customer", "email.draft"}
    assert p.action("send_reminder").mode == "auto"
    assert p.action("send_final_notice").mode == "approval"
    assert p.action("send_final_notice").approver_role == "ar_manager"
    assert p.action("write_off").mode == "deny"
    assert p.approval_if_amount_over == 10000
    assert p.threshold_approver_role == "ar_manager"


def test_non_string_threshold_approver_role_raises(tmp_path):
    path = _write(tmp_path, "agent: x\nthresholds:\n  approver_role: [a, b]\n")
    with pytest.raises(PolicyError, match="thresholds.approver_role"):
        load_policy(path)


def test_unknown_mode_raises(tmp_path):
    path = _write(tmp_path, "agent: x\nactions:\n  pay:\n    mode: yolo\n")
    with pytest.raises(PolicyError, match="unknown mode 'yolo'"):
        load_policy(path)


def test_missing_agent_raises(tmp_path):
    path = _write(tmp_path, "tools:\n  allow: [erp.get_customer]\n")
    with pytest.raises(PolicyError, match="'agent' is required"):
        load_policy(path)


def test_tool_allowed():
    p = load_policy(EXAMPLE)
    assert p.tool_allowed("erp.list_invoices") is True
    assert p.tool_allowed("erp.delete_invoice") is False


def test_unknown_action_is_denied():
    p = load_policy(EXAMPLE)
    rule = p.action("refund_customer")
    assert rule.mode == "deny"
    assert rule.approver_role is None
