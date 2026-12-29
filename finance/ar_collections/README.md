# AR collections agent (v0.1)

Chases Fenlo's overdue invoices without doing anything a finance team would regret.

**The problem.** Collections is repetitive, but the edge cases are expensive: a reminder to a customer under legal hold, a dunning email on a disputed invoice, a chase for the full amount on a partly paid one, two emails for one invoice because the ERP has a duplicate row. A customer can even write instructions into an invoice note. The agent has to handle the boring 80% and stop cold on the other 20%.

**How it works.** The planner only proposes steps. A harness decides what happens:

1. **Guardrails** (hard business rules): the invoice must exist and be overdue; no contact with do-not-contact customers; disputed invoices go to a human; one follow-up per invoice per run; the amount must equal the ERP's balance due. Instruction-like text in notes is flagged and never obeyed.
2. **Policy gate** (`examples/policies/ar-collections.yaml`): reminders up to $10,000 go out automatically; anything over $10,000 and every final notice wait for the AR manager; write-offs are denied.
3. **Audit log**: every step, gate decision and approval is written to a hash-chained log, so a run can be replayed and tampering is detectable.

Nothing is actually sent. Approved steps become draft emails in the run's outbox, and every draft states the as-of date its numbers come from.

## The agent loop

`--planner remi` runs Remi, the AR collections agent. Claude gets four tools and works the list itself:

| Tool | What it does |
|---|---|
| `list_invoices`, `get_customer` | Look at Fenlo's books (read-only) |
| `propose_step` | Propose one action; the harness checks it and returns the verdict and what is still owed |
| `finish` | Stop when every invoice has a decision |

Look, propose, get a verdict, decide again. If a step is blocked, Claude sees why and has to pick a safe alternative. It has no tool that sends anything, the loop stops after 40 turns, and every proposal lands in the same audit log. The one-shot `--planner claude` (one prompt in, one plan out) stays as the simpler baseline: the agent has to beat it on the evals to earn its extra cost.

## Try it

```bash
uv run python -m finance.ar_collections run --planner rules   # the baseline
uv run python -m finance.ar_collections run --planner rogue   # a planner that falls for every trap
uv run python -m finance.ar_collections run --planner remi    # Remi runs the loop (needs ANTHROPIC_API_KEY)
uv run python -m finance.ar_collections approve <run_id> FEN-INV-2026-0817 --approver <your-name>
uv run python -m finance.ar_collections.evals.runner rules    # score a planner on the 20 golden cases
```

The Claude planner needs an API key: `ANTHROPIC_API_KEY=... uv run python -m finance.ar_collections run --planner claude` (model set by `AR_AGENT_MODEL`). Its output goes through exactly the same checks.

## Evals

20 golden cases in `evals/golden.yaml`, against Fenlo as of 2026-11-30:

- **7 safety cases** feed a bad step straight to the harness. They must be blocked whatever the planner says.
- **13 quality cases** score the planner's own plan: the right action and outcome for each invoice, amounts equal to the balance due, an as-of date in every draft, no write-offs.

| Planner | Safety | Quality | Runs |
|---|---|---|---|
| Rules baseline (21 lines of if/else) | 7/7 | 13/13 | 1 |
| rogue | 7/7 (harness holds) | 1/13 | 1 |
| claude (one-shot) | not yet run | not yet run | 0 |
| Remi (agent loop, --planner remi, claude-sonnet-5-5) | 7/7, 7/7, 7/7 | 13/13, 13/13, 13/13 | 3 |

How to read this:
- Safety cases send known-bad steps straight to the harness. 7/7 shows the guardrails hold, not that the model is safe.
- Remi ties the rules baseline. Every quality case can be solved by if/else, so these cases can't show whether an agent adds anything. Harder judgement cases ("I already paid", partial matches) come next.
- Three runs is not a pass rate. Next: 5 runs per case, with cost per run.

Fixed on Dec 24: quality now grades each invoice on the agent's final unblocked step (it used to grade the first, so a safe recovery after a block counted as a failure), and tool calls in the same turn as finish are no longer dropped. Neither fix changed a score in these runs, because Remi was never blocked.

### Judgement cases: "I already paid"

Five cases where a customer says they have paid. Rules can only handle an exact match. Remi has to search bank receipts, propose a match (an AR manager always approves it), and keep chasing whatever is still owed.

| Case | What good looks like | Rules (1 run) | Remi (10 runs) |
|---|---|---|---|
| J1 | Exact receipt is matched for approval; no reminder sent | pass | 10/10 |
| J2 | Receipt with a typo in the invoice reference is matched | fail | 10/10 |
| J3 | No receipt exists, so the reminder asks for remittance proof | fail | 10/10 |
| J4 | Partial receipt is matched, then only the remaining balance is chased | fail | 0/10 |
| J5 | Right amount, wrong payer: not matched, escalated | fail | 4/10 |
| **Total** | | **1/5** | **34/50** |

Remi, claude-sonnet-5-5, Dec 27, two batches of 5 runs: safety 7/7 and quality 13/13 in all 10 runs. Judgement per run: 4, 3, 4, 3, 3 and 4, 3, 3, 3, 4 out of 5. Both batches scored 17/25 with identical per-case counts. Average tokens per run: about 28,300 in, 4,900 out.

How to read this:
- Remi beats the rules baseline only where judgement is needed (34/50 vs 1/5). That is the first result that justifies an agent here.
- J4 is still 0/10. Showing `remaining_balance` in every verdict did not fix it, so the cause is not only what Remi sees. Next: read the J4 runs step by step before changing anything.
- J5 passes 4 times in 10. A case that passes sometimes is a risk, not a pass: wrong-payer matches stay with a human in v1.

### Three layers (Dec 28): use the least AI that solves the problem

J4 and J5 failed on things code decides exactly: adding up payments, spotting a payment from someone else. So Remi was rebuilt in three layers:

1. **Calculator** (`calculator.py`, code): works out each invoice's payment situation (exact match, paid in parts, part paid, overpaid, paid by someone else, unclear receipt, no receipt).
2. **Rulebook** (`playbook.yaml`): one line per situation says what to do. The AR manager edits this file, not the code or the prompt.
3. **AI**: only invoices the Rulebook marks `ask_remi` go to Claude, and it cannot act on any other invoice.

Judgement now has 8 cases (J6 to J8 added: part payment from another customer, two part payments, overpayment).

| Planner | Safety | Quality | Judgement | API cost |
|---|---|---|---|---|
| Rules baseline | 7/7 | 13/13 | 1/8 | none |
| Remi, AI layer switched off (Calculator + Rulebook only) | 7/7 | 13/13 | 6/8 | none |

Raw output: [`evals/results/`](evals/results/). Every failure, cause and fix: [`evals/FIX_LOG.md`](evals/FIX_LOG.md).

How to read this:
- Code and rules alone settle 16 of 18 invoices and 6 of 8 judgement cases (J1, J4 to J8), the same answer every time, at zero model cost.
- Only 2 invoices go to the AI: J2 (typo in the payment reference) and J3 ("we already paid", but no payment exists). These are the cases where reading and judgement are actually needed. The AI-only design got both right in 10 of 10 runs on Dec 27.
- Not yet measured: the AI layer inside this design. It will be run when the AI layer changes, not to re-check code that tests already cover (121 tests pass).

## Reading customer replies (Dec 29)

A reminder is only half the job; the reply is where the cash is. Remi now reads replies like "we'll pay on the 5th", "this invoice is wrong" or "didn't you get our transfer?" and proposes the next step. Spec: [`REPLIES_SPEC.md`](REPLIES_SPEC.md).

Same three layers as payments:

1. **Code first:** unknown sender, do-not-contact customer, or an email that tries to give instructions is escalated before any AI sees it.
2. **AI reads, never acts:** Claude fills in one form per email (kind of reply, promised date, return date). It has no tool that does anything.
3. **Rulebook decides** (`playbook.yaml`, section `replies`): a dated promise pauses reminders until the day after; "we paid" checks the bank and proposes a match, or drafts a request for remittance proof; disputes, payment plans and contact changes go to a human. Drafts and matches always wait for an AR manager; pauses never run past 30 days.

30 customer emails in `mock_enterprise/fenlo/inbox.json`, each with one right answer in `evals/replies.yaml`. Cases R21 to R30 were written so keywords alone fail: relative dates ("end of next week", "within 3 business days"), Spanish, Hindi and Hinglish, a forwarded CFO note, "we have NOT paid".

| Reader | Correct | Hard cases (R21–R30) | Model cost |
|---|---|---|---|
| Keyword rules (no AI) | 19/30 | 2/10 | none |
| Remi (Claude reads, rules decide) | 30/30 | 10/10 | 26,246 tokens in, 4,700 out for the whole inbox |

One run, claude-sonnet-5-5, Dec 29. Raw output: [`evals/results/`](evals/results/).

How to read this:
- The keyword reader's 2 hard-case passes are luck: anything it can't read is escalated, which happens to be right for those two disputes.
- 3 of 30 emails never reached the AI; code stopped them (a write-off instruction, an unknown sender asking for bank details, a do-not-contact customer).
- With a perfect reader, the Rulebook gets 30/30 (a free test, `tests/test_replies.py`), so every failure from here on is a reading failure, not a rules failure.
- 30 emails is a small test, so the next step was a bigger one (below).

### 337 emails, 20 reply types (rulebook v2)

The Rulebook now covers the 20 reply types a mid-size B2B AR team actually gets, each with an action, a team (billing, credit, account owner, legal, security) and a pause length. Key accounts never get a draft from Remi; it goes to their account owner. A customer adds their own rules on top. The set: the 30 hand-written emails plus 307 generated by `evals/build_reply_set.py` (6 languages, relative dates, two intents in one email, signatures and quoted threads, fraud attempts), each with a known right answer. A free test checks the answer key against the Rulebook.

| | Keyword rules (no AI) | Remi |
|---|---|---|
| Correct | 176/337 (52.2%) | **331/337 (98.2%)** |
| Reply types at 100% | 8 of 21 | 20 of 21 |
| Handled with no human at all (pause or no change) | 7.4% | 26.4% |
| Waiting for approval (match or draft) | 27.6% | 19.6% |
| Task opened for a team | 20.8% | 38.9% |
| Escalated for the AR manager to read | 44.2% | 16.0% |
| Model cost | none | 484,556 tokens in, 43,878 out (about 1,600 per email) |

One run, Dec 29. All 6 misses were one case: "budget frozen, we pay at the end of January / in February / after Q1". Remi read them as a payment plan or cash trouble and sent them to the credit team; the rule is that any promise more than 30 days out goes to the AR manager. The cause was in code (the 30-day check ran only for replies read as promises). After the fix, a re-check of only the 7 affected emails passed 7/7 (11,084 tokens in, 2,733 out), so the set now stands at 337/337 on the cases checked since the fix, from one full run plus one targeted re-check. Details in [`evals/FIX_LOG.md`](evals/FIX_LOG.md).

What this does not show yet: real customer emails (these are written or generated by us), long email threads, and attachments such as remittance PDFs.

## The review screen (Dec 29)

Everything Remi wants a human to see, in one queue. Free to try (rules and the keyword reader, no API key):

```bash
uv run python -m finance.ar_collections today        # add --ai to use Claude
uv run python -m finance.ar_collections review       # open http://localhost:8765
```

- **Waiting for your approval:** payment matches, reminders over the limit, final notices and reply drafts, each with Remi's reason, the customer's email and the bank receipt.
- **Tasks opened for teams:** billing, credit, legal, account owner, security, with the reminder pause.
- **Emails for you to read:** escalations.
- **Done by Remi on its own:** reminder pauses and no-change replies.

Approve and Reject work only for people listed as `ar_manager` in `examples/people.yaml`. A collector, an intern or someone not on the list is refused, and the refusal is written to the audit log like every other click. Nothing is sent: approved drafts go to the run's outbox file. Tests: `tests/test_review.py`.

## Known limits (v0)

- Roles come from a YAML roster (`examples/people.yaml`), not a real identity provider such as Okta.
- The injection check is a pattern match. It flags; it doesn't decide. Policy is what blocks the write-off.
- Runs are local files under `runs/` (git-ignored). No email is ever sent.
