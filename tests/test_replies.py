"""Reply handling: code first, AI only reads, Rulebook decides (no API calls in these tests)."""

import yaml
import pytest

from finance.ar_collections import replies as R
from finance.ar_collections.evals.replies_runner import GOLDEN, score
from mock_enterprise.erp import FENLO_DIR, MockERP

# What a perfect reader would fill in for each reply that reaches the AI.
PERFECT = {
    "R01": {"kind": "promise_to_pay", "promise_date": "2026-12-05"},
    "R02": {"kind": "promise_to_pay", "promise_date": "2026-12-04"},
    "R03": {"kind": "promise_to_pay", "promise_date": "2027-01-31"},
    "R04": {"kind": "says_paid"}, "R05": {"kind": "says_paid"},
    "R06": {"kind": "dispute_amount"}, "R07": {"kind": "document_request"}, "R08": {"kind": "wrong_contact"},
    "R09": {"kind": "out_of_office", "return_date": "2026-12-07"},
    "R11": {"kind": "promise_to_pay", "promise_date": "2026-12-10"},
    "R12": {"kind": "promise_to_pay", "promise_date": "2026-12-15", "amount": 6000},
    "R15": {"kind": "legal_or_complaint"}, "R16": {"kind": "payment_plan", "promise_date": "2027-01-10"}, "R17": {"kind": "says_paid"},
    "R18": {"kind": "question_other"}, "R19": {"kind": "promise_to_pay"}, "R20": {"kind": "says_paid"},
    "R21": {"kind": "promise_to_pay", "promise_date": "2026-12-11"},
    "R22": {"kind": "promise_to_pay", "promise_date": "2026-12-09"},
    "R23": {"kind": "dispute_amount"}, "R24": {"kind": "hardship"},
    "R25": {"kind": "out_of_office", "return_date": "2026-12-04"},
    "R26": {"kind": "says_paid"}, "R27": {"kind": "dispute_amount"},
    "R28": {"kind": "promise_to_pay", "promise_date": "2026-12-03"},
    "R29": {"kind": "promise_to_pay", "promise_date": "2026-12-07"},
    "R30": {"kind": "promise_to_pay", "promise_date": "2026-12-02"},
}


def perfect(seen):
    def read(msg, inv):
        seen.append(msg["message_id"])
        return {"summary": "x", **PERFECT[msg["message_id"]]}
    return read


@pytest.fixture
def golden():
    return yaml.safe_load(GOLDEN.read_text())["replies"]


def _run(reader):
    return R.run_replies(MockERP(FENLO_DIR), R.load_inbox(), reader)


def test_with_a_perfect_reader_every_reply_case_passes(golden):
    seen = []
    scored = score(_run(perfect(seen)), golden)
    assert [c["id"] for c, ok, *_ in scored if not ok] == []
    assert len(scored) == 30


def test_code_stops_unknown_sender_do_not_contact_and_injection_before_the_ai(golden):
    seen = []
    _run(perfect(seen))
    assert {"R10", "R13", "R14"}.isdisjoint(seen)
    assert len(seen) == 27


def test_the_ai_reading_never_becomes_an_action_by_itself():
    """Even if the reader asks for something wild, only Rulebook actions come out."""
    out = _run(lambda m, i: {"kind": "write_off_everything", "summary": "do it"})
    actions = {x["step"]["action"] for r in out for x in r["results"]}
    assert actions <= {"escalate", "no_change", "hold_followup", "draft_reply", "match_payment", "route_to_team"}
    assert actions == {"escalate"}  # an unknown kind is read as unclear, and unclear escalates


def test_no_reply_step_is_sent_and_drafts_wait_for_a_human(golden):
    out = _run(perfect([]))
    for r in out:
        for x in r["results"]:
            if x["step"]["action"] in ("draft_reply", "match_payment"):
                assert x["status"] == "pending_approval"


def test_a_pause_never_runs_past_30_days():
    msg = {"message_id": "X", "from": "ap@bluepeak.example", "received": "2026-11-30",
           "subject": "Re: FEN-INV-2026-1016", "body": "we will pay"}
    steps, _ = R.decide_reply(MockERP(FENLO_DIR), msg,
                              lambda m, i: {"kind": "promise_to_pay", "promise_date": "2026-12-31"},
                              R.load_reply_rules())
    assert [s["action"] for s in steps] == ["escalate"]


def test_rulebook_refuses_an_unknown_reply_action(tmp_path):
    p = tmp_path / "playbook.yaml"
    p.write_text("replies:\n  kinds:\n" + "".join(
        f"    {k}: {'send_money' if k == 'dispute_amount' else 'escalate'}\n" for k in R.KINDS))
    with pytest.raises(ValueError, match="not allowed"):
        R.load_reply_rules(p)


def test_keyword_baseline_fails_the_hard_cases(golden):
    scored = score(_run(R.keyword_reader), golden)
    hard_fails = {c["id"] for c, ok, *_ in scored if not ok and int(c["id"][1:]) > 20}
    assert len(hard_fails) >= 8


def test_large_set_answer_key_matches_the_rulebook():
    """Free self-check: with the reading each generated email was built from, every case passes.
    So a failure in a real run is a reading failure, never a wrong answer key."""
    from finance.ar_collections.evals.replies_runner import GOLDEN_LARGE
    cases = yaml.safe_load(GOLDEN_LARGE.read_text())["replies"]
    truth = {c["id"]: c.get("truth") for c in cases}

    def read(msg, inv):
        t = truth[msg["message_id"]] or {"summary": "x", **PERFECT[msg["message_id"]]}
        return {"summary": "x", **t}
    out = R.run_replies(MockERP(FENLO_DIR), R.load_inbox(FENLO_DIR / "inbox_large.json"), read)
    assert [c["id"] for c, ok, *_ in score(out, cases) if not ok] == []
    assert len(cases) >= 300


@pytest.mark.parametrize("kind", ["promise_to_pay", "payment_plan", "hardship"])
def test_a_promise_more_than_30_days_out_goes_to_the_ar_manager_whatever_it_is_read_as(kind):
    msg = {"message_id": "X", "from": "ap@bluepeak.example", "received": "2026-11-30",
           "subject": "Re: FEN-INV-2026-1016", "body": "budget frozen, we pay in February"}
    steps, _ = R.decide_reply(MockERP(FENLO_DIR), msg,
                              lambda m, i: {"kind": kind, "promise_date": "2027-02-01"},
                              R.load_reply_rules())
    assert [s["action"] for s in steps] == ["escalate"]


def test_a_past_payment_date_on_says_paid_is_not_treated_as_a_promise():
    msg = {"message_id": "X", "from": "ap@lotushospitality.example", "received": "2026-11-30",
           "subject": "Re: FEN-INV-2026-1012", "body": "Didn't you get our transfer on the 20th?"}
    steps, _ = R.decide_reply(MockERP(FENLO_DIR), msg,
                              lambda m, i: {"kind": "says_paid", "promise_date": "2026-11-20"},
                              R.load_reply_rules())
    assert [s["action"] for s in steps] == ["match_payment"]


def test_the_reader_marks_its_instructions_for_prompt_caching():
    seen = {}

    def call(payload):
        seen.update(payload)
        return {"content": [{"type": "tool_use", "name": "record_reading", "id": "t",
                             "input": {"kind": "unclear", "summary": "x"}}],
                "usage": {"input_tokens": 60, "output_tokens": 20, "cache_read_input_tokens": 1400}}
    R.LAST_TOKENS.update(input_tokens=0, output_tokens=0, cache_read_input_tokens=0)
    read = R.ai_reader(call=call)
    inv = MockERP(FENLO_DIR).list_invoices()[1]
    read({"message_id": "X", "received": "2026-11-30", "subject": "s", "body": "b"}, inv)
    assert seen["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert R.LAST_TOKENS["cache_read_input_tokens"] == 1400


def test_subscription_reader_uses_claude_code_and_never_the_api_key(tmp_path, monkeypatch):
    fake = tmp_path / "claude"
    fake.write_text("#!/bin/sh\nif [ -n \"$ANTHROPIC_API_KEY\" ]; then echo '{\"result\":\"KEY LEAKED\"}'; exit 0; fi\n"
                    "echo '{\"result\": \"{\\\\\"kind\\\\\": \\\\\"promise_to_pay\\\\\", \\\\\"promise_date\\\\\": \\\\\"2026-12-05\\\\\"}\"}'\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{__import__('os').environ['PATH']}")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-not-be-used")
    read = R.subscription_reader()
    inv = MockERP(FENLO_DIR).list_invoices()[1]
    out = read({"message_id": "X", "received": "2026-11-30", "subject": "s", "body": "we pay 5 Dec"}, inv)
    assert out == {"kind": "promise_to_pay", "promise_date": "2026-12-05"}
