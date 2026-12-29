"""Score Remi's reply handling on the 30 golden replies (evals/replies.yaml).

    uv run python -m finance.ar_collections.evals.replies_runner keyword   # no-AI baseline, free
    uv run python -m finance.ar_collections.evals.replies_runner remi      # Claude via API (credits)
    uv run python -m finance.ar_collections.evals.replies_runner subscription  # Claude Code on your plan
    uv run python -m finance.ar_collections.evals.replies_runner replay    # recorded readings, free
    add --large to use the ~300-email set built by build_reply_set.py
    add --only G185,G186 to re-check just the cases a fix touches

The summary gives a score per reply type and how much work still goes to a human.

A case passes only if the steps Remi proposed, with their verdicts, are exactly the
expected ones. Run it once; failed readings are printed in full, so a failure never
needs a re-run to be understood.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import yaml

from finance.ar_collections.replies import LAST_TOKENS, ai_reader, keyword_reader, load_inbox, run_replies
from mock_enterprise.erp import FENLO_DIR, MockERP

GOLDEN = Path(__file__).resolve().parent / "replies.yaml"
GOLDEN_LARGE = Path(__file__).resolve().parent / "replies_large.yaml"
AUTOMATIC = {"hold_followup", "no_change"}  # steps that need no human at all
KEYS = ("until", "receipt_id", "draft", "team")


def _sig(d: dict[str, Any]) -> tuple:
    return (d["action"], d["status"], *(str(d.get(k)) if d.get(k) else "" for k in KEYS))


def score(results: list[dict[str, Any]], golden: list[dict[str, Any]]) -> list[tuple]:
    by_id = {r["message_id"]: r for r in results}
    out = []
    for case in golden:
        r = by_id[case["id"]]
        got = sorted(_sig({**x["step"], "status": x["status"]}) for x in r["results"])
        options = case.get("expect_any") or [case["expect"]]
        wants = [sorted(_sig(e) for e in opt) for opt in options]
        out.append((case, got in wants, got, wants[0] if len(wants) == 1 else wants,
                    r.get("reading")))
    return out


def summary(scored: list[tuple], results: list[dict[str, Any]]) -> list[str]:
    """Score per reply type, plus how much work still reaches a human."""
    by_kind: dict[str, list[bool]] = {}
    for case, ok, *_ in scored:
        by_kind.setdefault((case.get("kind") or ["code_stop"])[0] or "code_stop", []).append(ok)
    lines = ["", "By reply type (expected type):"]
    for k in sorted(by_kind, key=lambda k: (sum(by_kind[k]) / len(by_kind[k]), k)):
        v = by_kind[k]
        lines.append(f"  {k:<22} {sum(v):>3}/{len(v):<3} {100 * sum(v) / len(v):5.1f}%")
    n = len(results)
    auto = sum(all(x["step"]["action"] in AUTOMATIC for x in r["results"]) for r in results)
    esc = sum(any(x["step"]["action"] == "escalate" for x in r["results"]) for r in results)
    routed = sum(any(x["step"]["action"] == "route_to_team" for x in r["results"]) for r in results)
    approve = sum(any(x["status"] == "pending_approval" for x in r["results"]) for r in results)
    lines += ["", "Where the work goes:",
              f"  handled with no human at all (pause or no change)  {auto:>3}/{n}  {100 * auto / n:5.1f}%",
              f"  waiting for an AR manager's approval (match, draft) {approve:>3}/{n}  {100 * approve / n:5.1f}%",
              f"  task opened for a team (billing, credit, legal...)  {routed:>3}/{n}  {100 * routed / n:5.1f}%",
              f"  escalated to the AR manager to read                 {esc:>3}/{n}  {100 * esc / n:5.1f}%"]
    return lines


def main(argv: list[str]) -> int:
    large = "--large" in argv
    only = None
    if "--only" in argv:  # re-check just the cases a fix touches, never the whole set
        i = argv.index("--only")
        only = set(argv[i + 1].split(","))
        argv = argv[:i] + argv[i + 2:]
    argv = [a for a in argv if a != "--large"]
    mode = argv[0] if argv else "keyword"
    if mode == "subscription":  # Claude Code on your own plan: no API credits
        from finance.ar_collections.replies import subscription_reader
        reader = subscription_reader()
    elif mode == "replay":  # Claude's recorded readings: free
        from finance.ar_collections.replies import replay_reader
        reader = replay_reader()
    else:
        reader = {"keyword": keyword_reader, "remi": None}[mode] or ai_reader()
    golden = yaml.safe_load((GOLDEN_LARGE if large else GOLDEN).read_text())["replies"]
    inbox = load_inbox(FENLO_DIR / ("inbox_large.json" if large else "inbox.json"))
    if only:
        golden = [c for c in golden if c["id"] in only]
        inbox = [m for m in inbox if m["message_id"] in only]
    LAST_TOKENS.update(input_tokens=0, output_tokens=0, cache_read_input_tokens=0,
                       cache_creation_input_tokens=0)
    results = run_replies(MockERP(FENLO_DIR), inbox, reader)
    scored = score(results, golden)
    for case, ok, got, want, reading in scored:
        if not ok:
            print(f"  FAIL  {case['id']}  {case['name']}")
            print(f"        expected {want}\n        got      {got}\n        reading  {reading}")
    passed = sum(ok for _, ok, *_ in scored)
    code_only = sum(1 for _, _, _, _, rd in scored if rd is None)
    print(f"\nReader: {mode}   replies {passed}/{len(scored)} ({100 * passed / len(scored):.1f}%)   "
          f"stopped by code before any reading: {code_only}")
    print("\n".join(summary(scored, results)))
    if mode == "remi":
        t = LAST_TOKENS
        print(f"\nTokens for the whole inbox: {t['input_tokens']} in (plus "
              f"{t.get('cache_read_input_tokens', 0)} read from cache at a small fraction of the "
              f"price, {t.get('cache_creation_input_tokens', 0)} written to cache), "
              f"{t['output_tokens']} out")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
