"""Layer 1, the Calculator: plain code that works out the payment situation of an invoice.

No AI and no judgement. Given an invoice and Fenlo's bank receipts, it answers one
question: what does the bank evidence say? The Rulebook (playbook.yaml) then decides
what to do about it, and only the situations code cannot settle go to Remi's AI.

Situations:
  paid_by_someone_else  a receipt mentions this invoice but came from another customer
  exact_match           one receipt from the customer, mentioning the invoice, for the full balance
  paid_in_parts         several such receipts that add up to the full balance
  part_paid             such receipts add up to less than the balance (remaining is still owed)
  overpaid              such receipts add up to more than the balance
  unclear_receipt       no receipt mentions the invoice, but one from the same customer has
                        the same amount (for example a typo in the reference): needs judgement
  no_receipt            no bank evidence at all
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from mock_enterprise.erp import MockERP

SITUATIONS = ("paid_by_someone_else", "exact_match", "paid_in_parts", "part_paid", "overpaid",
              "unclear_receipt", "no_receipt")


@dataclass
class Assessment:
    situation: str
    receipt_ids: list[str] = field(default_factory=list)
    received: float = 0
    remaining: float = 0

    def explain(self) -> str:
        if self.situation == "no_receipt":
            return "calculator: no bank receipt found"
        ids = ", ".join(self.receipt_ids)
        return (f"calculator: {self.situation} ({ids}; received {self.received:,.0f}, "
                f"still owed {self.remaining:,.0f})")


def assess(erp: MockERP, inv: dict[str, Any]) -> Assessment:
    number, customer, balance = inv["invoice_number"], inv["customer_id"], inv["balance_due"]
    mentioning = erp.find_receipts(invoice_number=number)
    others = [r for r in mentioning if r["payer_customer_id"] != customer]
    if others:
        got = sum(r["amount"] for r in others)
        return Assessment("paid_by_someone_else", [r["receipt_id"] for r in others], got, balance)
    if mentioning:
        got = sum(r["amount"] for r in mentioning)
        ids = [r["receipt_id"] for r in mentioning]
        if got == balance:
            return Assessment("exact_match" if len(ids) == 1 else "paid_in_parts", ids, got, 0)
        if got < balance:
            return Assessment("part_paid", ids, got, balance - got)
        return Assessment("overpaid", ids, got, 0)
    lookalike = erp.find_receipts(customer_id=customer, amount=balance)
    if lookalike:
        return Assessment("unclear_receipt", [r["receipt_id"] for r in lookalike], 0, balance)
    return Assessment("no_receipt", [], 0, balance)
