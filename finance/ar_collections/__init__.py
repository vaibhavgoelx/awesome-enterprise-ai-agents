"""AR collections agent v0: plans follow-ups on Fenlo's overdue invoices.

The planner (rules, rogue or Claude) only proposes steps. The harness in
``agent.py`` decides what actually happens: business guardrails first, then the
policy gate, and every decision goes to the hash-chained audit log.
"""
