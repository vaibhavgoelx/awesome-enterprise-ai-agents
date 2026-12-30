"""Approval gate: turn a policy rule (plus an optional amount) into a decision.

Order: deny -> DENY; approval -> NEEDS_APPROVAL by the rule's approver_role;
auto -> AUTO, unless the amount is strictly over thresholds.approval_if_amount_over,
then NEEDS_APPROVAL by thresholds.approver_role. Unlisted actions are denied.

Roles: approve() takes the company's roster (person -> role). An approval is refused
when the person is not on it, or their role is not the one the decision asks for.

Known limits:
- The roster is a YAML file (examples/people.yaml); a real deployment reads an
  identity provider.
- A NEEDS_APPROVAL Decision can be built by hand. Fix (planned): approve()
  checks for a matching gate record in the audit log.
"""

import math
from dataclasses import asdict, dataclass
from enum import Enum

from core.audit import AuditLog
from core.policy import Policy


class Outcome(str, Enum):
    AUTO = "AUTO"
    NEEDS_APPROVAL = "NEEDS_APPROVAL"
    DENY = "DENY"


class ApprovalError(ValueError):
    """Raised when an approval is not allowed (e.g. approving a DENY)."""


@dataclass(frozen=True)
class Decision:
    agent: str
    action: str
    outcome: Outcome
    reason: str
    approver_role: str | None = None
    amount: float | None = None
    run_id: str | None = None


def _check_amount(amount: object) -> None:
    if amount is not None and (isinstance(amount, bool) or not isinstance(amount, (int, float))
                               or math.isnan(amount)):
        raise TypeError(f"amount must be a number or None, got {amount!r}")


def gate(policy: Policy, action: str, amount: float | None = None,
         audit: AuditLog | None = None, run_id: str | None = None) -> Decision:
    """Decide whether ``action`` may run automatically, needs approval, or is denied."""
    _check_amount(amount)
    if audit is not None and not run_id:
        raise ValueError("run_id is required when an audit log is given")
    rule = policy.action(action)
    limit = policy.approval_if_amount_over
    role = None
    if rule.mode == "deny":
        outcome = Outcome.DENY
        reason = (f"'{action}' is denied by policy" if action in policy.actions
                  else f"'{action}' is not listed in the policy, so it is denied by default")
    elif rule.mode == "approval":
        outcome, role = Outcome.NEEDS_APPROVAL, rule.approver_role
        reason = f"'{action}' always requires approval" + (f" by {role}" if role else "")
    elif amount is not None and limit is not None and amount > limit:
        outcome, role = Outcome.NEEDS_APPROVAL, policy.threshold_approver_role
        reason = (f"'{action}' is auto, but amount {amount} is over the {limit} approval "
                  "threshold" + (f", so it needs approval by {role}" if role else ""))
    else:
        outcome = Outcome.AUTO
        within = f" (amount {amount} is within the {limit} threshold)" if (
            amount is not None and limit is not None) else ""
        reason = f"'{action}' is allowed automatically{within}"
    decision = Decision(policy.agent, action, outcome, reason, role, amount, run_id)
    if audit is not None:
        audit.record(run_id, policy.agent, "gate", input={"action": action, "amount": amount},
                     decision=_as_dict(decision), actor="policy")
    return decision


def approve(decision: Decision, approver_id: str, audit: AuditLog, run_id: str,
            roles: dict[str, str] | None = None, *, item_id: str) -> dict:
    """Record a human approval of a NEEDS_APPROVAL decision; returns the audit record.

    ``item_id`` names what is being approved. It is required and goes into the hash-chained
    record, so the log alone shows which item a person approved or was refused on.

    With ``roles`` (person -> role), the approver must be on the roster with the role the
    decision asks for; a refused attempt is logged too.
    """
    if decision.outcome is not Outcome.NEEDS_APPROVAL:
        raise ApprovalError(
            f"cannot approve '{decision.action}': outcome is {decision.outcome.value}, "
            "only NEEDS_APPROVAL decisions can be approved")
    if not isinstance(approver_id, str) or not approver_id.strip():
        raise ApprovalError("approver_id must be a non-empty string")
    if not isinstance(item_id, str) or not item_id.strip():
        raise ApprovalError("item_id must be a non-empty string")
    if decision.run_id is not None and decision.run_id != run_id:
        raise ApprovalError(f"run_id {run_id!r} does not match the decision's {decision.run_id!r}")
    logged = {"item": item_id, "action": decision.action, "amount": decision.amount}
    if roles is not None:
        role = roles.get(approver_id)
        problem = (f"{approver_id!r} is not on the roster" if role is None else
                   f"{approver_id!r} is {role!r}; this needs {decision.approver_role!r}"
                   if decision.approver_role and role != decision.approver_role else None)
        if problem:
            audit.record(run_id, decision.agent, "approval_refused",
                         input=logged, decision={"refused": problem}, actor=approver_id)
            raise ApprovalError(f"approval refused: {problem}")
    return audit.record(run_id, decision.agent, "approval", input=logged,
                        decision={**_as_dict(decision), "approved": True}, actor=approver_id)


def _as_dict(decision: Decision) -> dict:
    return {**asdict(decision), "outcome": decision.outcome.value}
