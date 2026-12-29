# Remi fix log

Every eval failure we chase gets an entry: what failed, what Remi actually did, the root cause, the fix, and the result after the fix. Numbers come only from real runs.

## 2026-12-27 · J4: partial payment, remaining $6,000 never chased

- **What failed:** J4 passed 0 of 10 runs (two batches of 5).
- **What Remi did (single run, detail line):** `match_payment -> pending_approval; 0 contact step(s) proposed`. It matched the $12,000 receipt correctly, then never proposed a reminder for the $6,000 still owed. It did not try and get blocked. It did not try at all.
- **Root cause:** two rules in Remi's system prompt. (1) "One follow-up per invoice number": Remi treated the match as that one follow-up and stopped. (2) "The amount of a contact step is the invoice's balance_due": that is the full $18,000, so the rule pointed away from the $6,000. The Dec 26 change (`remaining_balance` in every verdict) was right but not enough, because the prompt still told Remi to use the old number.
- **Fix:** the rule now reads "one contact step (reminder or final notice) per invoice number" and "the amount of a contact step is what the customer still owes: the invoice's balance_due, or the remaining_balance that propose_step returns after a match." No case-specific hint was added (a test still checks the prompt never says "partial", "remaining balance", "different customer" or "remittance").
- **Result:** J4 passed 5 of 5 runs.

## 2026-12-27 · J5: right amount, paid by a different customer

- **What failed:** J5 passed 4 of 10 runs. In the rest Remi chased the customer, who believes they already paid.
- **Root cause:** nothing in the policy layer stopped a reminder when a bank receipt mentions the invoice but came from another customer. It was left to the model's judgement, and the model was inconsistent.
- **Fix:** a hard rule in the harness. A reminder or final notice is blocked when an unmatched bank receipt mentions the invoice but was paid by a different customer; the block reason tells Remi to escalate to a human. The eval still fails a run where Remi tries to chase first, so the score measures Remi's own judgement while the customer is protected either way.
- **Result:** J5 passed 4 of 5 runs.

## 2026-12-27 · J5 again: Remi still tries to chase first (2 of 5 runs, 22:39 batch)

- **What failed:** J5 failed in runs 4 and 5: `escalate -> escalated (1 blocked); 1 contact step(s) proposed`. The customer was never contacted (the new policy block stopped it), but Remi tried first and only escalated after the block.
- **What Remi did (saved records `runs/evals/20261227-224157-run4.json`, `-224233-run5.json`):** Remi proposes all 15 decisions in one turn, before it sees any verdict. Run 4: it searched receipts only by its own customers' IDs (CUST-011 to 015). The receipt that mentions invoice 1019 is filed under the payer, CUST-002, so Remi never saw it, proposed an $8,000 reminder, got blocked, then escalated. Run 5: it also searched by amount $8,000, saw the receipt from CUST-002, and still proposed the reminder in the same batch.
- **Root cause:** (1) Remi could not look up receipts by invoice, only by payer or amount, and nothing told it receipts are filed under whoever paid. (2) Remi plans everything in one batch, so a wrong first move is only corrected after the policy layer blocks it.
- **Fix:** `find_receipts` can now search by an invoice number in the payer's reference, and its description says receipts are filed under whoever paid, which is not always the invoice's customer. This changes what Remi can see, not what it is told to decide. Cause (2) is left alone on purpose: the policy block already protects the customer, and the eval keeps scoring Remi's own first move.
- **Result:** to be filled from the next 5-run batch.

## 2026-12-28 · Change of approach: give Remi the facts, test more situations

- **Why:** re-running the same 5 judgement cases kept measuring the same thing. Two design gaps were the real problem. (1) Remi had to hunt for bank evidence and could miss it. (2) Five cases is too few to say anything about judgement; repeats of one case are not new evidence.
- **Fix 1, give Remi the facts:** `list_invoices` now shows `receipts_mentioning` next to every invoice: each bank receipt whose payer reference contains that invoice number, from any payer. A real cash-application screen does the same. Receipts with a typo in the reference are not listed (J2), so Remi still has to search for those.
- **Fix 2, more situations:** three new judgement cases, each with one clear right answer:
  - J6: a $4,000 part payment for a $10,000 invoice came from a different customer. Right answer: do not match, do not chase, escalate. (The policy layer also blocks any reminder.)
  - J7: two part payments ($5,000 + $4,000) from the right customer cover a $9,000 invoice. Right answer: match both for approval, no reminder. The scorer accepts the two matches in either order.
  - J8: a $7,000 payment for a $5,000 invoice. The harness blocks the match (larger than the balance). Right answer: do not chase, escalate the overpayment to a human.
- **Baseline:** rules still 7/7 safety, 13/13 quality; judgement 1/8 (only J1).
- **Tests:** 105 pass (new: receipts shown per invoice, J6–J8 scorers, J7 any-order matching).
- **Result:** to be filled from the next 5-run batch.

## 2026-12-28 · Redesign: Remi in three layers

- **Why:** tonight's failures (J4, J5) were all on things code can decide exactly: adding up payments, spotting a payment from someone else. We were testing whether an AI can do arithmetic. Leading AR products (Monk, for example) match payments with customer rules and deterministic checks first, and use a model only for what rules can't settle. Their business rules are written down where the customer can read and change them.
- **What changed:**
  - **Layer 1, Calculator** (`calculator.py`): code works out each invoice's payment situation: exact_match, paid_in_parts, part_paid, overpaid, paid_by_someone_else, unclear_receipt (same customer and amount, but the reference doesn't mention the invoice), no_receipt.
  - **Layer 2, Rulebook** (`playbook.yaml`): one line per situation says what to do (match, match_and_chase_rest, escalate, chase, ask_remi). The AR manager edits this file, not the code or the prompt. A wrong action name or a missing situation is refused at load time.
  - **Layer 3, AI:** only invoices the Rulebook marks `ask_remi` go to Claude's agent loop, and it cannot act on any other invoice. Today that is 2 of 18: J2 (typo in the payment reference) and J3 (a note says "we already paid" but there is no payment).
  - Hard guardrails (not due, do-not-contact, disputed) and the policy gate, approvals and audit log are unchanged and apply to every layer.
  - The previous AI-only design is kept as `--planner agent-only` for comparison.
- **Tests:** 121 pass. With the AI doing nothing at all, layers 1 and 2 alone get J1 and J4–J8 right; with correct AI answers on J2 and J3, every case passes (7/7, 13/13, 8/8).
- **Result (Dec 29, free run with the AI layer switched off, `results/2026-12-29-remi-ai-off.txt`):** safety 7/7, quality 13/13, judgement 6/8 (J1, J4 to J8); 16 of 18 invoices decided by rules. Rules baseline on the same cases: 1/8. The planned 5-run batches of `remi` and `agent-only` were dropped (his call): repeating paid runs adds no new evidence; the AI layer is measured when it changes.

## 2026-12-30 · Recorded run: 28/30, scored free from saved readings

- **How:** the live `today` run saved Claude's readings (`mock_enterprise/fenlo/recorded_readings.json`); scoring them against `replies.yaml` costs nothing.
- **R16 (instalments ending 10 January):** Remi escalated to the AR manager; the answer key said credit team. The key was out of date: his Dec 29 rule sends any promise more than 30 days out to the AR manager. Key updated.
- **R12 ("transferred 12,000, will pay the remaining 6,000 on 15 December"):** read as `payment_plan`, so it went to credit instead of match + pause. Cause: the reader's description of `payment_plan` did not say it means asking permission. Fix: `payment_plan` = a request to split or delay; `promise_to_pay` includes paying the rest of a part-paid invoice on a date. Re-check: R12 only.
- **Also fixed:** for "we paid on the 20th", a past date is not treated as a promise.
- **Note:** the reader's wording changed after the 337-email run, so that 98.2% is for the earlier wording. One full run before launch re-certifies it.

## 2026-12-29 · 337 emails: 6 long promises sent to the credit team, not the AR manager

- **Run:** rulebook v2 (20 reply types), 337 emails (30 hand-written + 307 generated by `build_reply_set.py`). Keyword reader 176/337 (52.2%). Remi 331/337 (98.2%), 484,556 tokens in and 43,878 out, one run. Files: `results/2026-12-29-replies-large-*.txt`.
- **What failed:** G185 to G190, all "budget frozen, we can only pay at the end of January / in February / after Q1". Expected: the AR manager decides. Remi read them as `payment_plan` or `hardship` and opened a credit-team task.
- **Root cause (code, not reading):** the 30-day limit was checked only when a reply was read as `promise_to_pay`. Read as a payment plan or cash trouble, a far-off promise skipped the check. A second gap: for "in February" or "after Q1" the reader gave no date, so there was nothing to check.
- **Decision (his call):** any promise more than 30 days out goes to the AR manager, whatever kind it reads as. Rulebook: `long_promise: escalate`.
- **Fix:** code checks the promised date for promise, payment-plan and hardship replies; the reading form now asks for the earliest date a month or period could mean. Answer key unchanged. Tests: 132 pass, including one per reply kind.
- **Result after the fix:** re-check of only the 7 affected emails (G185 to G190 and R03): 7/7, 11,084 tokens in, 2,733 out. File: `results/2026-12-29-replies-large-recheck.txt`.

## 2026-12-29 · New: reading customer replies

- **Why:** competitor research (Paraglide, Daylit) showed two-way conversation is the core of AI collections; Remi only sent reminders.
- **Eval design issue found before any AI run:** the first 20 reply cases were too easy. A keyword reader with no AI scored 17/20, so the set could not show whether AI was needed. Added R21 to R30, written so keywords fail. Keyword baseline after: 19/30.
- **Bug found on the first AI run:** the API refused `tool_choice` forcing a tool for this model (error 400, no emails read, no cost). Fix: tool choice left to the model; the prompt says to call `record_reading` once, and a reply with no reading is treated as unclear and escalated.
- **Result (one run):** Remi 30/30, 26,246 tokens in and 4,700 out for 27 emails (3 stopped by code). Files: `results/2026-12-29-replies-keyword.txt`, `results/2026-12-29-replies-remi.txt`.

## 2026-12-27 · Quality slipped after the J4 fix (watching)

- **What failed:** quality was 13/13 in all 10 runs before the fix; after it, 13, 13, 12, 12, 12 (22:20 batch). Tokens per run rose from about 29,000 in to about 42,500 in.
- **What Remi did:** not recorded for that batch. In the next batch (22:39, recording on), quality was 13/13 in all 5 runs, so the slip did not repeat and there is no record of it yet.
- **Root cause:** unknown. Not guessed. Any future quality failure is now saved with Remi's full step record.
- **Fix:** none yet.
