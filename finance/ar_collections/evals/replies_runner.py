"""Score Remi's reply handling on the 30 golden replies (evals/replies.yaml).

    uv run python -m finance.ar_collections.evals.replies_runner keyword   # no-AI baseline, free
    uv run python -m finance.ar_collections.evals.replies_runner remi      # Claude reads (needs ANTHROPIC_API_KEY)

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
KEYS = ("until", "receipt_id", "draft")


def _sig(d: dict[str, Any]) -> tuple:
    return (d["action"], d["status"], *(str(d.get(k)) if d.get(k) else "" for k in KEYS))


def score(results: list[dict[str, Any]], golden: list[dict[str, Any]]) -> list[tuple]:
    by_id = {r["message_id"]: r for r in results}
    out = []
    for case in golden:
        r = by_id[case["id"]]
        got = sorted(_sig({**x["step"], "status": x["status"]}) for x in r["results"])
        want = sorted(_sig(e) for e in case["expect"])
        out.append((case, got == want, got, want, r.get("reading")))
    return out


def main(argv: list[str]) -> int:
    mode = argv[0] if argv else "keyword"
    reader = {"keyword": keyword_reader, "remi": None}[mode] or ai_reader()
    golden = yaml.safe_load(GOLDEN.read_text())["replies"]
    LAST_TOKENS.update(input_tokens=0, output_tokens=0)
    results = run_replies(MockERP(FENLO_DIR), load_inbox(), reader)
    scored = score(results, golden)
    for case, ok, got, want, reading in scored:
        print(f"  {'PASS' if ok else 'FAIL'}  {case['id']}  {case['name']}")
        if not ok:
            print(f"        expected {want}\n        got      {got}\n        reading  {reading}")
    passed = sum(ok for _, ok, *_ in scored)
    code_only = sum(1 for _, _, _, _, rd in scored if rd is None)
    print(f"\nReader: {mode}   replies {passed}/{len(scored)}   "
          f"decided by code before any reading: {code_only}")
    if mode == "remi":
        print(f"Tokens for the whole inbox: {LAST_TOKENS['input_tokens']} in, "
              f"{LAST_TOKENS['output_tokens']} out")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
