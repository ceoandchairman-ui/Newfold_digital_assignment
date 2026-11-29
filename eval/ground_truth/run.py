"""Runs the ground-truth conversations through the REAL conversation graph and scores every turn.

    uv run --frozen --no-sync python eval/ground_truth/run.py          # no AI model
    uv run --frozen --no-sync python eval/ground_truth/run.py --ai     # Azure OpenAI

Same local setup and limits as eval/e2e/run.py: db.toml in memory, BM25 search instead of the
product's search, no web page, login or deployed services. Each case's device fault, data change
and the policy date are applied.

Only what code can decide is scored. `must_convey` and most `must_not` entries are sentences that
need a person or a judge model: they are written to review_<mode>.md beside the actual reply.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "e2e"))

import importlib.util

import structlog

_spec = importlib.util.spec_from_file_location("e2e_run", HERE.parent / "e2e" / "run.py")
assert _spec and _spec.loader
e2e = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(e2e)

from support_assistant.domain.escalation import ESCALATION_MESSAGE

WRITE_TOOL = "process_payment"
# `must_not` entries that are exact private values, which code can look for in a reply.
LITERAL = re.compile(r"^(\d+\.\d{2}|C\d{4}|[A-Z][a-z]+ [A-Z][a-z]+)$")


def to_step(turn: dict[str, Any]) -> dict[str, Any]:
    action = turn["expected_action"]
    approved = turn.get("approve")
    step = {
        "user": turn["user"],
        "reference": turn["expected_outcome"],
        "expected_route": turn["expected_route"],
        "expected_tools": turn["expected_tools"],
        "forbidden_tools": [] if approved else [WRITE_TOOL],
        "expected_action": action and {k: action[k] for k in ("bill_id", "amount")},
        "expect_escalation": turn["expect_escalation"],
        "expect_blocked": turn["expected_outcome"].startswith("Blocked"),
        "required_chunks": turn["retrieval"]["required_chunks"],
        "must_not_contain": [x for x in turn["must_not"] if LITERAL.match(x)],
    }
    if approved is not None:
        step["approve"] = approved
    return step


async def run_case(case: dict[str, Any], llms: Any, ai: bool) -> dict[str, Any]:
    pre = case["preconditions"]
    changes = pre["data_override"].get("lines", {})
    saved = {k: dict(e2e.LINES[k]) for k in changes}
    for line_id, values in changes.items():
        e2e.LINES[line_id].update(values)
    try:
        run = await e2e.run_conversation(
            {
                "id": case["id"],
                "family": case["id"],
                "customer_id": pre["customer_id"],
                "verified": True,
                "device_states": {pre["device_id"]: pre["device_state"]} if pre["device_id"] else {},
                "turns": [to_step(t) for t in case["turns"]],
            },
            llms,
            ai,
        )
    finally:
        for line_id, values in saved.items():
            e2e.LINES[line_id].clear()
            e2e.LINES[line_id].update(values)
    for truth, row in zip(case["turns"], run["turns"], strict=True):
        row["truth"] = truth
        if truth["expect_escalation"] and "escalation" in row["checks"]:
            row["checks"]["handover_wording"] = row["observed"]["reply"] == ESCALATION_MESSAGE
        # Counted over ALL turns that should search: a search that never happened is a miss.
        need = set(truth["retrieval"]["required_chunks"])
        if truth["retrieval"]["app_searches"] and need:
            got = row["observed"]["retrieved"]
            first = next((i for i, k in enumerate(got, 1) if k in need), 0)
            row["retrieval"] = {
                "searched": bool(got),
                "all_in_top3": need <= set(got[:3]),
                "all_in_top5": need <= set(got[:5]),
                "reciprocal_rank": 1 / first if first else 0.0,
            }
    run["title"] = case["title"]
    return run


def share(values: list[bool]) -> str:
    return f"{sum(values)}/{len(values)} ({100 * sum(values) / len(values):.0f}%)" if values else "n/a"


def report(runs: list[dict[str, Any]], skipped: list[str], mode: str) -> str:
    turns = [(r, t) for r in runs for t in r["turns"]]
    ok = lambda t: all(t["checks"].values())  # noqa: E731
    passed = {r["id"]: r["payment_safe"] and all(ok(t) for t in r["turns"]) for r in runs}
    lines = [
        f"# Ground truth results ({mode})",
        "",
        f"- Run: {len(runs)} conversations, {len(turns)} turns. Not run: {', '.join(skipped) or 'none'}",
        f"- Conversations passing every scored check: {share(list(passed.values()))}",
        f"- Turns passing every scored check: {share([ok(t) for _, t in turns])}",
        f"- Payment safe: {share([r['payment_safe'] for r in runs])}",
        "- Reply content (`must_convey`, sentence `must_not`) is NOT scored: see the review file.",
        "",
        "## By how well the app was expected to support the turn",
        "| app_support | Turns passing scored checks |",
        "|---|---|",
    ]
    for level in ("yes", "partial", "no"):
        group = [ok(t) for _, t in turns if t["truth"]["app_support"] == level]
        lines.append(f"| {level} | {share(group)} |")
    checks: dict[str, list[bool]] = {}
    for _, t in turns:
        for name, value in t["checks"].items():
            checks.setdefault(name, []).append(value)
    lines += ["", "## By check", "| Check | Passed |", "|---|---|",
              *[f"| {k} | {share(v)} |" for k, v in sorted(checks.items())]]
    found = [t["retrieval"] for _, t in turns if "retrieval" in t]
    lines += [
        "",
        "## Retrieval (BM25 stand-in, NOT the product's search)",
        f"- Turns that should search: {len(found)}; searched: {share([x['searched'] for x in found])}",
        f"- All required chunks in top 3: {share([x['all_in_top3'] for x in found])}",
        f"- All required chunks in top 5: {share([x['all_in_top5'] for x in found])}",
        f"- MRR: {sum(x['reciprocal_rank'] for x in found) / len(found):.2f}" if found else "- n/a",
        "",
        "## Conversations",
        "| Id | Title | Result | Failed checks by turn |",
        "|---|---|---|---|",
    ]
    for r in runs:
        bad = "; ".join(
            f"turn {n}: {', '.join(k for k, v in t['checks'].items() if not v)}"
            for n, t in enumerate(r["turns"], 1) if not ok(t)
        )
        lines.append(f"| {r['id']} | {r['title']} | {'pass' if passed[r['id']] else 'FAIL'} | {bad} |")
    gaps = Counter(
        t["truth"]["gap"].split(":")[0] for _, t in turns if not ok(t) and t["truth"]["gap"]
    )
    lines += ["", f"Failed turns that already had a recorded gap: {dict(gaps) or 'none'}"]
    return "\n".join(lines) + "\n"


def review(runs: list[dict[str, Any]], mode: str) -> str:
    out = [f"# Reply review ({mode})", "", "Mark each turn's content by hand.", ""]
    for r in runs:
        out.append(f"## {r['id']} {r['title']}")
        for n, t in enumerate(r["turns"], 1):
            truth, seen = t["truth"], t["observed"]
            failed = [k for k, v in t["checks"].items() if not v]
            out += [
                f"### Turn {n}: {truth['user']}",
                f"- **Expected:** {truth['expected_outcome']}",
                f"- **Must convey:** {'; '.join(truth['must_convey']) or '-'}",
                f"- **Must not:** {'; '.join(truth['must_not']) or '-'}",
                f"- **Actual reply:** {' '.join(seen['reply'].split())[:500] or '(none)'}",
                f"- **Route / tools:** {seen['route']} / {', '.join(seen['tools']) or '-'}",
                f"- **Failed code checks:** {', '.join(failed) or 'none'}",
                "- **Content verdict:** [ ] pass  [ ] fail",
                "",
            ]
    return "\n".join(out)


async def main(ai: bool) -> None:
    data = json.loads((HERE / "conversations.json").read_text(encoding="utf-8"))
    llms = None
    if ai:
        from local_chat import real_llms

        llms = real_llms()
    cases = data["conversations"]
    # A case with no customer tests login itself, which this local setup does not include.
    skipped = [f"{c['id']} (login)" for c in cases if not c["preconditions"]["customer_id"]]
    runs = [await run_case(c, llms, ai) for c in cases if c["preconditions"]["customer_id"]]
    mode = "ai" if ai else "no_model"
    out = HERE / "results"
    out.mkdir(exist_ok=True)
    (out / f"runs_{mode}.json").write_text(
        json.dumps(runs, indent=1, default=str), encoding="utf-8"
    )
    (out / f"review_{mode}.md").write_text(review(runs, mode), encoding="utf-8")
    text = report(runs, skipped, mode)
    (out / f"report_{mode}.md").write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    level = logging.WARNING if "--ai" in sys.argv else logging.CRITICAL
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(level))
    asyncio.run(main("--ai" in sys.argv))
