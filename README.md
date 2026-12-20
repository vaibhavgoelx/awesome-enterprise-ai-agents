# awesome-enterprise-ai-agents

Production-grade, open-source AI agents for **enterprise operations** — the HR, Finance and IT workflows where mistakes cost money and trust.

Most agent demos stop at "it works on my laptop." These are built to the bar an enterprise would actually deploy: every agent is evaluated, audited, governed by policy, and pauses for human approval before anything irreversible.

## Status
- `core/audit.py`: hash-chained audit log.
- `core/policy.py` and `core/approvals.py`: deny-by-default rules and risk-tiered approval gate.
- `mock_enterprise/`: Fenlo, a fictional 650-person SaaS company, with a mock ERP (10 deliberately messy collections cases) exposed as a read-only MCP server.
- `finance/ar_collections/`: **AR collections agent v0**: guardrails, policy gate, human approvals, audit log and 20 golden evals (7 safety, 13 quality). [Read more](finance/ar_collections/README.md).
- All tests passing.

**Next:** run the evals with Claude as the planner.

## Try it
```bash
# Run the tests
uv run pytest

# Run the AR collections agent, then a planner that falls for every trap
uv run python -m finance.ar_collections run --planner rules
uv run python -m finance.ar_collections run --planner rogue

# Connect Claude Code to Fenlo's ERP (run from the repo root)
claude mcp add fenlo-erp -- uv run python -m mock_enterprise.erp_server
```
Then ask Claude Code: *"Which Fenlo invoices are overdue, and which customers must not be contacted?"*

## What every agent ships with
- **LLM evaluation** — golden test cases and an eval runner, so quality is measured, not claimed
- **Human-in-the-loop approvals** — a gate before any payment, access grant or employee-record change
- **Guardrails and policy rules** — what the agent may and may not do, defined in config
- **Audit log** — every decision and tool call traceable
- **MCP integrations** — mock ERP and HRIS systems exposed as MCP servers, seeded with a synthetic company

## Planned agents
| Domain | Agent | Workflow automated |
|---|---|---|
| Finance | AR collections | Prioritise overdue invoices, draft follow-ups, escalate |
| Finance | AP 3-way match | Match PO, receipt and invoice; flag exceptions |
| HR / Finance | Payroll reconciler | Reconcile payroll runs against invoices, GL entries and payouts; flag mismatches |
| HR | Contractor classification screener | Flag misclassification risk before onboarding |
| IT | Access requests | Triage and route access requests by policy |

## License
Apache-2.0

Built by Vaibhav, Senior Product Manager building agentic AI for enterprise operations · [LinkedIn](https://www.linkedin.com/in/vaibhavgoelproduct/)
