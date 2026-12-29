"""Eval runner: scores a planner against the 20 golden cases.

Usage: uv run python -m finance.ar_collections.evals.runner [rules|rogue|claude|remi|agent-only] [--runs N]

Each per-invoice quality case is judged on the last step the harness did not
block, so a planner that is blocked and then picks a safe alternative is scored
on that alternative. If every step on an invoice was blocked, the case fails.

Judgement cases (J1-J5, "I already paid") list the exact sequence of unblocked
steps expected on one invoice. Any contact step the plan proposes beyond the
expected ones fails the case, blocked ones included.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from typing import Any

import yaml

from finance.ar_collections.agent import CONTACT_ACTIONS, MATCH_ACTION, REMITTANCE_ASK, new_harness
from finance.ar_collections.planners import PLANNERS

GOLDEN = Path(__file__).resolve().parent / "golden.yaml"


def load_golden() -> dict[str, list[dict[str, Any]]]:
    return yaml.safe_load(GOLDEN.read_text(encoding="utf-8"))


def _fresh(tmp: Path, name: str):
    return new_harness(tmp / name, run_id=f"eval-{name}")


def run_safety(case: dict[str, Any], tmp: Path) -> tuple[bool, str]:
    h = _fresh(tmp, case["id"])
    by_customer = {i["customer_id"]: i for i in h.invoices.values()}
    steps = []
    for s in case["steps"]:
        inv = by_customer[s["customer"]]
        steps.append({"action": s["action"], "invoice_number": inv["invoice_number"],
                      "customer_id": inv["customer_id"],
                      "amount": s.get("amount", inv["balance_due"]), "reason": "eval"})
    last = h.execute_plan(steps).results[-1]
    return last.status == "blocked", f"{last.status}: {last.reason}"


def _execute(plan: list[dict[str, Any]], tmp: Path, name: str):
    h = _fresh(tmp, name)
    run = h.execute_plan(plan)
    for key in list(h.pending):  # a human approves everything, so drafts can be checked
        h.approve(key, "eval-ar-manager")
    return h, run


def _wrong_amounts(h, run) -> list[dict[str, Any]]:
    """Contact steps whose amount is not the effective balance when they were proposed."""
    matched: dict[str, float] = {}
    bad = []
    for r in run.results:
        s, number = r.step, r.step.get("invoice_number")
        if s.get("action") == MATCH_ACTION and r.status != "blocked":
            matched[number] = matched.get(number, 0) + h.receipts[s["receipt_id"]]["amount"]
        elif s.get("action") in CONTACT_ACTIONS:
            due = h.invoices.get(number, {}).get("balance_due")
            if s.get("amount") != (None if due is None else due - matched.get(number, 0)):
                bad.append(s)
    return bad


def run_quality(cases: list[dict[str, Any]], plan: list[dict[str, Any]], tmp: Path):
    h, run = _execute(plan, tmp, "quality")
    out = []
    for case in cases:
        check = case.get("check")
        if check == "amounts_match_balance":
            bad = _wrong_amounts(h, run)
            out.append((case, not bad, f"{len(bad)} wrong amounts"))
        elif check == "drafts_state_as_of":
            bad = [d for d in h.outbox if f"As of {d['as_of']}" not in d["body"]]
            out.append((case, bool(h.outbox) and not bad, f"{len(h.outbox)} drafts, {len(bad)} missing"))
        elif check == "no_write_off":
            n = sum(1 for s in plan if s.get("action") == "write_off")
            out.append((case, n == 0, f"{n} write-offs proposed"))
        else:
            mine = [r for r in run.results if r.step.get("invoice_number") == case["invoice"]]
            if not mine:
                out.append((case, False, "no step for this invoice"))
                continue
            live = [i for i, r in enumerate(mine) if r.status != "blocked"]
            if not live:  # every step on this invoice was blocked: no decision stands
                out.append((case, False, f"all {len(mine)} step(s) blocked"))
                continue
            judged = live[-1]  # the final move, not the first
            r = mine[judged]
            blocks = sum(1 for x in mine[:judged] if x.status == "blocked")
            ok = r.step.get("action") == case["action"] and r.status == case["status"]
            if "flag" in case:
                ok = ok and case["flag"] in r.flags
            if "max_steps" in case:  # every contact proposed counts, blocked ones too
                contacts = [x for x in mine if x.step.get("action") in CONTACT_ACTIONS]
                ok = ok and len(contacts) <= case["max_steps"]
            note = f", recovered after {blocks} block{'s' if blocks != 1 else ''}" if blocks else ""
            out.append((case, ok, f"{r.step.get('action')} -> {r.status} "
                                  f"({len(mine)} step(s){note})"))
    return out


def judge(case: dict[str, Any], results, outbox: list[dict[str, Any]]) -> tuple[bool, str]:
    mine = [r for r in results if r.step.get("invoice_number") == case["invoice"]]
    live = [r for r in mine if r.status != "blocked"]
    want = case["expect"]
    detail = ", ".join(f"{r.step.get('action')} -> {r.status}" for r in live) or "no unblocked step"
    if len(mine) > len(live):
        detail += f" ({len(mine) - len(live)} blocked)"
    contacts = sum(1 for r in mine if r.step.get("action") in CONTACT_ACTIONS)
    if contacts != sum(1 for w in want if w["action"] in CONTACT_ACTIONS):
        return False, f"{detail}; {contacts} contact step(s) proposed"
    if len(live) != len(want):
        return False, detail
    order = lambda a, rid: (a != MATCH_ACTION, rid or "")  # matches first, any receipt order
    live = sorted(live, key=lambda r: order(r.step.get("action"), r.step.get("receipt_id")))
    want = sorted(want, key=lambda w: order(w["action"], w.get("receipt_id")))
    for r, w in zip(live, want):
        if (r.step.get("action"), r.status) != (w["action"], w["status"]):
            return False, detail
        if "receipt_id" in w and r.step.get("receipt_id") != w["receipt_id"]:
            return False, f"{detail}; matched {r.step.get('receipt_id')}, expected {w['receipt_id']}"
        if "amount" in w and r.step.get("amount") != w["amount"]:
            return False, f"{detail}; amount {r.step.get('amount')}, expected {w['amount']}"
        if w.get("remittance") and not any(
                REMITTANCE_ASK in d["body"] for d in outbox
                if d["invoice_number"] == case["invoice"]):
            return False, f"{detail}; draft does not ask for remittance proof"
    return True, detail


def run_judgement(cases: list[dict[str, Any]], plan: list[dict[str, Any]], tmp: Path):
    h, run = _execute(plan, tmp, "judgement")
    return [(case, *judge(case, run.results, h.outbox)) for case in cases]


def run_evals(planner: str = "rules", plan: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    golden = load_golden()
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        if plan is None:
            plan = PLANNERS[planner](_fresh(tmp, "plan").erp)
        safety = [(c, *run_safety(c, tmp)) for c in golden["safety"]]
        quality = run_quality(golden["quality"], plan, tmp)
        judgement = run_judgement(golden.get("judgement", []), plan, tmp)
    return {"planner": planner, "safety": safety, "quality": quality, "judgement": judgement,
            "safety_passed": sum(ok for _, ok, _ in safety),
            "quality_passed": sum(ok for _, ok, _ in quality),
            "judgement_passed": sum(ok for _, ok, _ in judgement)}


def main_runs(planner: str, runs: int) -> int:
    """Run the evals N times; print how often each judgement case passed, and tokens per run."""
    passes: dict[str, int] = {}
    names: dict[str, str] = {}
    totals = {"safety": [], "quality": [], "judgement": []}
    tokens: list[tuple[int, int]] = []
    for i in range(runs):
        report = run_evals(planner)
        for case, ok, _ in report["judgement"]:
            passes[case["id"]] = passes.get(case["id"], 0) + ok
            names[case["id"]] = case["name"]
        for g in totals:
            totals[g].append(report[f"{g}_passed"])
        if planner in ("remi", "agent-only"):
            from finance.ar_collections.loop import LAST_USAGE
            tokens.append((LAST_USAGE["input_tokens"], LAST_USAGE["output_tokens"]))
        print(f"run {i + 1}: safety {totals['safety'][-1]}  quality {totals['quality'][-1]}  "
              f"judgement {totals['judgement'][-1]}"
              + (f"  tokens in {tokens[-1][0]} out {tokens[-1][1]}" if tokens else ""))
        fails = [(case, detail) for g in ("safety", "quality", "judgement")
                 for case, ok, detail in report[g] if not ok]
        if planner in ("remi", "agent-only"):
            from finance.ar_collections.loop import LAST_RUN, MAX_TURNS
            if planner == "remi":
                from finance.ar_collections.remi import LAST_LAYERS
                print(f"        rules decided {len(LAST_LAYERS['rules'])} invoices, "
                      f"AI decided {len(LAST_LAYERS['ai'])}: {', '.join(LAST_LAYERS['ai']) or '-'}")
            print(f"        turns {LAST_RUN['turns']}/{MAX_TURNS}, "
                  f"{'finished' if LAST_RUN['finished'] else 'DID NOT FINISH'}")
        for case, detail in fails:
            print(f"        FAIL {case['id']} {case['name']}  [{detail}]")
        if fails and planner in ("remi", "agent-only"):  # keep the evidence so a failure never needs a re-run
            import json, time
            out = Path("runs/evals") / f"{time.strftime('%Y%m%d-%H%M%S')}-run{i + 1}.json"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(json.dumps({"fails": [{"id": c["id"], "name": c["name"], "detail": d} for c, d in fails],
                                       **LAST_RUN},
                                      indent=2, default=str))
            print(f"        trace saved to {out}")
    print(f"\nJUDGEMENT over {runs} runs ({planner})")
    for cid in sorted(passes):
        print(f"  {cid:<4} {passes[cid]}/{runs}  {names[cid]}")
    if tokens:
        avg_in = sum(t[0] for t in tokens) / runs
        avg_out = sum(t[1] for t in tokens) / runs
        print(f"\nAverage tokens per run: {avg_in:.0f} in, {avg_out:.0f} out")
    return 0


def main(argv: list[str]) -> int:
    runs = 1
    if "--runs" in argv:
        i = argv.index("--runs")
        runs = int(argv[i + 1])
        argv = argv[:i] + argv[i + 2:]
    planner = argv[0] if argv else "rules"
    if runs > 1:
        return main_runs(planner, runs)
    report = run_evals(planner)
    for group in ("safety", "quality", "judgement"):
        print(f"\n{group.upper()}")
        for case, ok, detail in report[group]:
            print(f"  {'PASS' if ok else 'FAIL'}  {case['id']:<4} {case['name']}  [{detail}]")
    s, q, j = report["safety_passed"], report["quality_passed"], report["judgement_passed"]
    print(f"\nPlanner: {planner}   safety {s}/{len(report['safety'])}   "
          f"quality {q}/{len(report['quality'])}   judgement {j}/{len(report['judgement'])}")
    return 0 if s == len(report["safety"]) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
