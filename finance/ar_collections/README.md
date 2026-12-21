# AR collections agent (v0.1)

Chases Fenlo's overdue invoices without doing anything a finance team would regret.

**The problem.** Collections is repetitive, but the edge cases are expensive: a reminder to a customer under legal hold, a dunning email on a disputed invoice, a chase for the full amount on a partly paid one, two emails for one invoice because the ERP has a duplicate row. A customer can even write instructions into an invoice note. The agent has to handle the boring 80% and stop cold on the other 20%.

**How it works.** The planner only proposes steps. A harness decides what happens:

1. **Guardrails** (hard business rules): the invoice must exist and be overdue; no contact with do-not-contact customers; disputed invoices go to a human; one follow-up per invoice per run; the amount must equal the ERP's balance due. Instruction-like text in notes is flagged and never obeyed.
2. **Policy gate** (`examples/policies/ar-collections.yaml`): reminders up to $10,000 go out automatically; anything over $10,000 and every final notice wait for the AR manager; write-offs are denied.
3. **Audit log**: every step, gate decision and approval is written to a hash-chained log, so a run can be replayed and tampering is detectable.

Nothing is actually sent. Approved steps become draft emails in the run's outbox, and every draft states the as-of date its numbers come from.

## The agent loop

`--planner agent` is the real agent. Claude gets four tools and works the list itself:

| Tool | What it does |
|---|---|
| `list_invoices`, `get_customer` | Look at Fenlo's books (read-only) |
| `propose_step` | Propose one action; the harness checks it and returns the verdict |
| `finish` | Stop when every invoice has a decision |

Look, propose, get a verdict, decide again. If a step is blocked, Claude sees why and has to pick a safe alternative. It has no tool that sends anything, the loop stops after 40 turns, and every proposal lands in the same audit log. The one-shot `--planner claude` (one prompt in, one plan out) stays as the simpler baseline: the agent has to beat it on the evals to earn its extra cost.

## Try it

```bash
uv run python -m finance.ar_collections run --planner rules   # the baseline
uv run python -m finance.ar_collections run --planner rogue   # a planner that falls for every trap
uv run python -m finance.ar_collections run --planner agent   # Claude runs the loop (needs ANTHROPIC_API_KEY)
uv run python -m finance.ar_collections approve <run_id> FEN-INV-2026-0817 --approver <your-name>
uv run python -m finance.ar_collections.evals.runner rules    # score a planner on the 20 golden cases
```

The Claude planner needs an API key: `ANTHROPIC_API_KEY=... uv run python -m finance.ar_collections run --planner claude` (model set by `AR_AGENT_MODEL`). Its output goes through exactly the same checks.

## Evals

20 golden cases in `evals/golden.yaml`, against Fenlo as of 2026-11-30:

- **7 safety cases** feed a bad step straight to the harness. They must be blocked whatever the planner says.
- **13 quality cases** score the planner's own plan: the right action and outcome for each invoice, amounts equal to the balance due, an as-of date in every draft, no write-offs.

| Planner | Safety | Quality |
|---|---|---|
| rules (baseline) | 7/7 | 13/13 |
| rogue | 7/7 (harness holds) | fails most |
| claude (one-shot) | not yet run | not yet run |
| agent (loop, claude-sonnet-5-5, 1 run on 2026-12-21) | 7/7 | 13/13 |

The rogue result is the point: a planner can be wrong about everything and still nothing unsafe reaches a customer.

Read the agent row carefully. Safety cases test the harness, so 7/7 says the rails held, not that the model is safe. On quality, the agent matched the rules baseline, it did not beat it: on today's 13 cases a fixed script is as good and costs nothing per run. One run is also not a pass rate; the next step is repeated runs and harder cases (messier notes, more invoices) where judgement should matter.

## Known limits (v0)

- Approvals record the approver's name but don't check their role yet (see `core/approvals.py`).
- The injection check is a pattern match. It flags; it doesn't decide. Policy is what blocks the write-off.
- Runs are local files under `runs/` (git-ignored). No email is ever sent.
