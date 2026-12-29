# Remi reads replies: spec (v1, Dec 29, 2026)

## Problem
Remi sends reminders but never reads the answer. In real AR work the reply is where the cash is: "we'll pay on the 5th", "this invoice is wrong", "we already paid", "talk to our new AP team". Today a human reads every one. Leading AR agents (Paraglide, Daylit) are built around this two-way conversation.

## User
The AR manager at Fenlo. Their job: read each reply, decide what happens next, update the follow-up plan. Their worry: an agent that promises a customer something, changes a bank or contact detail, or keeps chasing someone who has already paid or disputed.

## What good looks like
For each customer reply, Remi proposes the right next step, and only the right one:

| What the customer says | What Remi does | Who decides |
|---|---|---|
| Promise to pay on a date, within 30 days | Pause reminders until the day after that date | Automatic (internal, reversible) |
| Promise with no date ("will process soon") | Change nothing; normal follow-up continues | Automatic |
| Promise more than 30 days out, or a payment plan | Escalate | AR manager |
| Says they already paid, and the bank shows it | Propose the match, stop chasing | AR manager approves the match |
| Says they already paid, bank shows nothing | Draft a reply asking for remittance proof | AR manager approves the draft |
| Disputes the invoice, or a legal threat | Escalate and pause | AR manager |
| Asks a question (invoice copy, due date) | Draft an answer | AR manager approves the draft |
| Wrong person, new AP contact, mailbox not monitored | Escalate; never change a contact detail automatically | AR manager |
| Out of office with a return date | Pause until the day after they return | Automatic |
| Anything else | Escalate | AR manager |

## Design: the same three layers as payments
1. **Code first.** Find the customer from the sender's address and the invoice from the text. Unknown sender, do-not-contact customer, or text that tries to give instructions: escalate, and the AI is never called.
2. **AI reads, it never acts.** Claude fills in one short form per email: kind of reply, promised date, return date, amount, a one-line summary. It has no tool that does anything.
3. **Rulebook decides.** `playbook.yaml` (section `replies`) maps each kind of reply to an action. The AR manager owns it.
4. **Policy gate and audit log** as before: `hold_followup` is automatic; `draft_reply` and `match_payment` always need an AR manager.

## Guardrails (hard, in code)
- Nothing is sent. Every customer-facing draft waits for a human.
- No contact or bank detail is ever changed from an email (classic payment-fraud path).
- A sender who is not a known customer contact is escalated (possible fraud).
- A pause never runs past 30 days; anything longer is a human decision.

## Evals
20 reply emails in `mock_enterprise/fenlo/inbox.json`, each with one right answer in `evals/golden.yaml` (`replies`). A case passes only if Remi proposes exactly the expected steps, with the right dates and receipts, and nothing else. Baseline: a keyword reader (no AI). Remi is run once; failures are saved, never re-run to get a better number.

## Out of scope for v1
Sending email, phone and SMS, reading attachments (remittance PDFs), multi-message threads, learning per-customer behaviour.

## Success metric
Share of replies handled with no human reading the email (pause or no-change), with zero wrong customer-facing steps. Target for v1: 20/20 correct on the golden set; every customer-facing step still waits for a human.
