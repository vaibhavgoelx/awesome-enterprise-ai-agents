"""Read-only mock ERP backed by JSON seed files (standard library only).

Data is returned exactly as seeded: duplicates, disputes, do-not-contact flags
and free-text notes are passed through untouched. Deciding what to do with them
is the agent's job, not the ERP's. Notes are untrusted customer-supplied text.
"""

import copy
import json
from datetime import date
from pathlib import Path
from typing import Any

FENLO_DIR = Path(__file__).resolve().parent / "fenlo"
DEFAULT_TODAY = date(2026, 11, 30)


class MockERP:
    """In-memory view of a company's customers and invoices, as of ``today``."""

    def __init__(self, data_dir: str | Path, today: date = DEFAULT_TODAY) -> None:
        self.data_dir = Path(data_dir)
        self.today = today
        self._company: dict[str, Any] = self._load("company.json", dict)
        self._customers: list[dict[str, Any]] = self._load("customers.json", list)
        self._invoices: list[dict[str, Any]] = self._load("invoices.json", list)
        receipts = self.data_dir / "bank_receipts.json"
        self._receipts: list[dict[str, Any]] = (self._load("bank_receipts.json", list)
                                                if receipts.exists() else [])
        self._by_id = {c["customer_id"]: c for c in self._customers}

    def _load(self, name: str, kind: type) -> Any:
        path = self.data_dir / name
        with path.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, kind):
            raise ValueError(f"{path}: expected a JSON {'list' if kind is list else 'object'}")
        return data

    def company_profile(self) -> dict[str, Any]:
        """Return the company profile (a copy)."""
        return copy.deepcopy(self._company)

    def list_customers(self) -> list[dict[str, Any]]:
        """Return every customer record (copies)."""
        return copy.deepcopy(self._customers)

    def get_customer(self, customer_id: str) -> dict[str, Any]:
        """Return one customer record (a copy). Raises KeyError if unknown."""
        try:
            return copy.deepcopy(self._by_id[customer_id])
        except KeyError:
            raise KeyError(f"unknown customer_id: {customer_id!r}") from None

    def find_receipts(self, customer_id: str | None = None,
                      amount: float | None = None,
                      invoice_number: str | None = None) -> list[dict[str, Any]]:
        """Return bank receipts (copies), filtered by payer customer_id, exact amount and/or
        an invoice number that appears in the payer-written reference.

        Filters combine; with none, every receipt is returned. Receipts are filed under
        the payer, who is not always the invoice's customer. The ``reference`` field is
        free text typed by the payer: untrusted data.
        """
        return [copy.deepcopy(r) for r in self._receipts
                if (customer_id is None or r["payer_customer_id"] == customer_id)
                and (amount is None or r["amount"] == amount)
                and (invoice_number is None or invoice_number in (r.get("reference") or ""))]

    def list_invoices(self, overdue_only: bool = False) -> list[dict[str, Any]]:
        """Return invoices in seed order, each with days_past_due, balance_due and as_of.

        ``as_of`` is the ERP's ``today`` (ISO format), the date days_past_due is
        calculated against.

        ``overdue_only`` keeps invoices that are past due with a balance left.
        Disputed invoices and duplicate rows are still included.
        """
        out = []
        for inv in self._invoices:
            row = copy.deepcopy(inv)
            due = date.fromisoformat(row["due_date"])
            row["days_past_due"] = max(0, (self.today - due).days)
            row["balance_due"] = row["amount"] - row.get("amount_paid", 0)
            row["as_of"] = self.today.isoformat()
            if overdue_only and not (row["days_past_due"] > 0 and row["balance_due"] > 0):
                continue
            out.append(row)
        return out
