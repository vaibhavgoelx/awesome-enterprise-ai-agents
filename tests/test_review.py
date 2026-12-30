"""The AR manager's review screen (no API calls, no browser)."""

import json

import pytest

from core.audit import AuditLog
from finance.ar_collections import review


@pytest.fixture
def run(tmp_path):
    return review.run_today(tmp_path)


def _open(run, group="approve"):
    return [i for i in review.queue(run)[group] if not i.get("decision")]


def test_today_puts_payments_and_replies_in_one_queue(run):
    q = review.queue(run)
    assert {i["source"] for i in q["approve"]} == {"payment check", "customer email"}
    assert q["tasks"] and q["read"] and q["auto"]


def test_every_item_explains_itself_in_plain_words(run):
    for group in review.queue(run).values():
        for i in group:
            assert i["line"] and "->" not in i["line"] and "rulebook:" not in i["line"]


def test_only_an_ar_manager_can_approve_and_refusals_are_logged(run):
    item = _open(run)[0]
    ok, msg = review.act(run, item["id"], "approve", "arjun-collector")
    assert not ok and "Only an AR manager" in msg
    ok, msg = review.act(run, item["id"], "approve", "stranger")
    assert not ok and "staff list" in msg
    assert item["id"] in {i["id"] for i in _open(run)}  # still open
    events = [r["event"] for r in AuditLog(run / "audit.jsonl")._read()]
    assert "approval_refused" in events and "review_refused" in events


def test_every_approval_in_the_log_names_its_item(run):
    ids = [i["id"] for i in _open(run)]
    assert {i.split(":")[0] for i in ids} == {"pay", "reply"}  # both approval paths
    for item_id in ids:
        assert review.act(run, item_id, "approve", "vaibhav")[0]
    audit = AuditLog(run / "audit.jsonl")
    assert [r["input"]["item"] for r in audit._read() if r["event"] == "approval"] == ids
    assert audit.verify() == (True, None)


def test_approving_a_reminder_shows_the_email_in_the_same_card(run):
    item = next(i for i in _open(run) if i["action"] in ("send_reminder", "send_final_notice"))
    assert item["preview"]["subject"]
    assert review.act(run, item["id"], "approve", "vaibhav")[0]
    after = next(i for i in review.queue(run)["approve"] if i["id"] == item["id"])  # same place
    assert after["decision"]["result"]["kind"] == "email"
    assert after["decision"]["result"]["email"]["subject"] == item["preview"]["subject"]


def test_approving_a_payment_match_records_it(run):
    item = next(i for i in _open(run) if i["action"] == "match_payment"
                and i["source"] == "payment check")
    assert review.act(run, item["id"], "approve", "priya-ar-manager")[0]
    assert json.loads((run / "matches.json").read_text())[-1]["approved_by"] == "priya-ar-manager"


def test_an_approved_reply_draft_goes_to_the_outbox_and_nothing_is_sent(run):
    item = next(i for i in _open(run) if i["action"] == "draft_reply")
    assert review.act(run, item["id"], "approve", "vaibhav")[0]
    sent = json.loads((run / "reply_outbox.json").read_text())
    assert sent[-1]["approved_by"] == "vaibhav" and sent[-1]["body"].startswith("Hi ")


def test_a_team_member_can_close_a_task_but_not_reject_a_step(run):
    task = _open(run, "tasks")[0]
    assert review.act(run, task["id"], "done", "neha-billing")[0]
    assert not review.act(run, _open(run)[0]["id"], "reject", "neha-billing")[0]


def test_a_decided_item_cannot_be_decided_twice(run):
    item = _open(run)[0]
    assert review.act(run, item["id"], "approve", "vaibhav")[0]
    assert not review.act(run, item["id"], "reject", "vaibhav")[0]


def test_the_audit_chain_stays_intact_after_review(run):
    review.act(run, _open(run)[0]["id"], "approve", "vaibhav")
    review.act(run, _open(run, "read")[0]["id"], "done", "vaibhav")
    assert AuditLog(run / "audit.jsonl").verify() == (True, None)


def test_the_page_renders_and_escapes_customer_text(run):
    html = review.page(run, "vaibhav")
    assert "need your decision" in html and "<script" not in html.lower()


def test_a_receipt_appears_on_one_card_only(run):
    receipts = [i["receipt"]["receipt_id"] for i in review.queue(run)["approve"] if i.get("receipt")]
    assert len(receipts) == len(set(receipts))


def test_free_mode_never_chases_the_full_amount_when_part_has_arrived(run):
    orchid = [i for i in review.queue(run)["approve"] if i["invoice"] == "FEN-INV-2026-1018"
              and i["action"] == "send_reminder"]
    assert all(i["amount"] == 6000 for i in orchid)


def test_a_customer_whose_reply_paused_follow_up_gets_no_reminder_the_same_day(run):
    replies = json.loads((run / "replies.json").read_text())
    paused = {x["step"]["invoice_number"] for r in replies for x in r["results"]
              if x["step"]["action"] in ("hold_followup", "route_to_team", "escalate")}
    reminders = {i["invoice"] for i in review.queue(run)["approve"]
                 if i["action"] in ("send_reminder", "send_final_notice")}
    assert paused and not (paused & reminders)


def test_replay_shows_recorded_claude_readings_without_a_key(tmp_path, monkeypatch):
    from finance.ar_collections import replies
    rec = tmp_path / "rec.json"
    rec.write_text(json.dumps({"recorded": "2026-12-29", "readings": {
        "R01": {"kind": "promise_to_pay", "promise_date": "2026-12-05", "summary": "pays 5 Dec"}}}))
    monkeypatch.setattr(replies, "RECORDING", rec)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert review.pick_mode() == "replay"
    run = review.run_today(tmp_path / "runs", mode="replay")
    auto = [i for i in review.queue(run)["auto"] if i["source"] == "customer email"]
    assert any(i["step"].get("until") == "2026-12-06" for i in auto)
    assert "recorded run" in review.page(run, "vaibhav")
