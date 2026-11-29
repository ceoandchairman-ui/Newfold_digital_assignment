"""Runs the 100 conversations through the REAL conversation graph on this machine and scores the
trajectory of every turn.

    uv run --frozen --no-sync python eval/e2e/run.py          # no AI model, nothing leaves the PC
    uv run --frozen --no-sync python eval/e2e/run.py --ai     # Azure OpenAI (AZURE_OPENAI_ENDPOINT)

Real: graph, agent roles, tool permissions, local injection check, payment approval and payment
state machine, device simulator. Stand-ins: data (db.toml in memory, not SQL), the knowledge search
(BM25 word matching over the 49 real chunks, NOT the product's vector search), the payment gateway.
Skipped: the web page, HTTP backend, login, rate limits, Prompt Shields, the deployed services.
Without --ai the router is the keyword FALLBACK and replies are raw facts, so route scores are not
the deployed router's, reply quality cannot be judged, and device tools are never chosen.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import math
import re
import sys
import tomllib
import uuid
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path[:0] = [str(ROOT / "tests"), str(ROOT / "scripts")]

import pytest
import structlog
from fakes import FakeRetrieval, make_tools
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import Command
from test_journeys import Env

from support_assistant.agents import roles
from support_assistant.agents.harness import Harness
from support_assistant.agents.intent import KeywordRouteClassifier
from support_assistant.agents.llm import TemplateLLM
from support_assistant.agents.mcp_client import StaticRegistry
from support_assistant.backend.app import ATTACK_REPLY
from support_assistant.content_safety import local_shield
from support_assistant.orchestrator.client import InProcessAgentClient
from support_assistant.orchestrator.graph import build_graph
from support_assistant.services.device_sim import DeviceSimulation, DeviceState, InMemoryDeviceStore

_spec = importlib.util.spec_from_file_location("gt_build", ROOT / "eval/ground_truth/build.py")
assert _spec and _spec.loader
gt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gt)

DB = tomllib.loads((ROOT / "data/corpus/db.toml").read_text(encoding="utf-8"))
PLANS = {p["plan_id"]: p for p in DB["plans"]}
LINES = {x["line_id"]: x for x in DB["lines"]}
CUSTOMERS = {c["customer_id"]: c for c in DB["customers"]}
TODAY = date.fromisoformat(gt.POLICY_DATE)
DEVICE_TOOLS = set(roles.DEVICE_ACTIONS)
TOOL_STEPS = 5  # device-check loop length for --ai runs
FAULT_STATE: dict[str, dict[str, Any]] = {
    "airplane": {"airplane_mode": True},
    "sim_missing": {"sim_seated": False},
    "sim_locked": {"sim_locked": True},
    "apn": {"apn": "wrong-apn"},
    "data_off": {"mobile_data": False},
    "roaming": {"roaming": False},
}


# --- knowledge search stand-in ------------------------------------------------------------------
def words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


class Bm25Retrieval(FakeRetrieval):
    def __init__(self) -> None:
        self.ids = sorted(gt.CHUNKS)
        chunks = [gt.CHUNKS[k] for k in self.ids]
        super().__init__(*[(c["section_id"], c["heading_path"], c["content"]) for c in chunks])
        self.docs = [Counter(words(c["heading_path"] + " " + c["content"])) for c in chunks]
        self.avg = sum(sum(d.values()) for d in self.docs) / len(self.docs)
        self.df = Counter(w for d in self.docs for w in d)
        self.returned: list[str] = []

    async def search(self, query: str, top_k: int = 5):
        n = len(self.docs)

        def score(i: int) -> float:
            doc, size = self.docs[i], sum(self.docs[i].values())
            total = 0.0
            for w in set(words(query)):
                if doc[w]:
                    idf = math.log(1 + (n - self.df[w] + 0.5) / (self.df[w] + 0.5))
                    total += idf * doc[w] * 2.2 / (doc[w] + 1.2 * (0.25 + 0.75 * size / self.avg))
            return total

        best = [i for i in sorted(range(n), key=score, reverse=True) if score(i) > 0][:top_k]
        self.returned = [self.ids[i] for i in best]
        return [self.items[i] for i in best]


# --- the supplied data, in the shape the tools return --------------------------------------------
def load_world(world: Any) -> None:
    world.bills = {
        b["bill_id"]: {
            "id": b["bill_id"],
            "customer": b["customer_id"],
            "amount_due": Decimal(f"{b['total_due']:.2f}"),
            "due_date": b["due_date"],
            "status": b["status"].upper().replace(" ", "_"),
        }
        for b in DB["bills"]
    }
    world.lines = {}
    for cid, customer in CUSTOMERS.items():
        rows = []
        for line_id in customer["line_ids"]:
            line, plan = LINES[line_id], PLANS[LINES[line_id]["plan_id"]]
            unlimited = plan["data_limit_gb"] >= 999
            rows.append(
                {
                    "id": line_id,
                    "phone_number": line["phone_number"],
                    "status": line["status"].upper(),
                    "data_used_mb": round(line["data_used_gb"] * 1000),
                    "data_limit_mb": None if unlimited else round(plan["data_limit_gb"] * 1000),
                    "plan_name": plan["name"],
                    "monthly_price": Decimal(f"{plan['price_per_month']:.2f}"),
                    "contract_end_date": line.get("contract_end_date"),
                    "roaming_enabled": line.get("roaming_enabled", False),
                    "data_refueling_mb": round(line.get("data_refueling_gb", 0) * 1000),
                    "refuel_price_per_gb": f"{plan['data_refueling_price_per_gb']:.2f}",
                }
            )
        world.lines[cid] = rows


class EvalClient(InProcessAgentClient):
    """The in-process client leaves the device-check loop off; the evaluation turns it on."""

    async def run(self, agent, req):
        if agent == "troubleshooter":
            harness = Harness(agent, roles.ALLOWED_TOOLS[agent], self._registries[agent])
            return await roles.troubleshooter(
                req, harness, self._llms[agent], self._retrieval, tool_steps=TOOL_STEPS
            )
        return await super().run(agent, req)


class EvalEnv(Env):
    def __init__(self, monkeypatch, conversation: dict[str, Any], llms) -> None:
        super().__init__(monkeypatch)
        load_world(self.world)
        cid = conversation["customer_id"]
        self.calls: list[str] = []
        self.events: list[dict[str, Any]] = []  # for the hard-rule checker
        devices = [LINES[x]["device_id"] for x in CUSTOMERS[cid]["line_ids"]]
        fault = FAULT_STATE.get(conversation["family"].removeprefix("troubleshoot_"), {})
        # A caller may instead say exactly which device is in which state.
        states = conversation.get("device_states", {d: fault for d in devices})
        sim = DeviceSimulation(
            InMemoryDeviceStore({(cid, d): DeviceState(**s) for d, s in states.items()})
        )
        tools = make_tools(self.world, self.gateway)

        async def get_devices(customer_id: str):
            return {"ok": True, "devices": [{"id": d} for d in devices]}

        async def get_contract(customer_id: str):
            return {
                "ok": True,
                "contracts": [
                    {
                        "phone_number": ln["phone_number"],
                        "contract_end_date": ln["contract_end_date"],
                        "expired": bool(ln["contract_end_date"])
                        and date.fromisoformat(str(ln["contract_end_date"])) < TODAY,
                    }
                    for ln in self.world.lines.get(customer_id, [])
                ],
            }

        async def get_case_history(customer_id: str, limit: int = 3):
            return {"ok": True, "cases": []}

        async def get_recent_interactions(customer_id: str):
            return {"ok": True, "sessions": []}

        def device_tool(method):
            async def call(customer_id: str, device_id: str, **kw):
                return {"ok": True, **await method(customer_id, device_id, **kw)}

            return call

        base_summary, base_bills = tools["get_account_summary"], tools["get_bills"]

        async def get_account_summary(customer_id: str):
            plans = [
                {
                    "name": p["name"],
                    "monthly_price": f"{p['price_per_month']:.2f}",
                    "data_limit_mb": None
                    if p["data_limit_gb"] >= 999
                    else round(p["data_limit_gb"] * 1000),
                }
                for p in DB["plans"]
            ]
            status = CUSTOMERS[customer_id]["account_status"].upper().replace(" ", "_")
            result = await base_summary(customer_id)
            return {**result, "account_status": status, "available_plans": plans}

        async def get_bills(customer_id: str):
            result = await base_bills(customer_id)
            items = {
                b["bill_id"]: [
                    {"description": i["description"], "amount": f"{i['amount']:.2f}"}
                    for i in b.get("line_items", [])
                ]
                for b in DB["bills"]
            }
            for bill in result["bills"]:
                bill["line_items"] = items.get(bill["id"], [])
            return result

        tools.update(
            get_account_summary=get_account_summary,
            get_bills=get_bills,
            get_devices=get_devices,
            get_contract=get_contract,
            get_case_history=get_case_history,
            get_recent_interactions=get_recent_interactions,
            run_diagnostics=device_tool(sim.check_status),
            **{n: device_tool(getattr(sim, n)) for n in DEVICE_TOOLS - {"run_diagnostics"}},
        )

        def recorded(name, fn):
            async def call(**kw):
                self.calls.append(name)
                result = await fn(**kw)
                self.events.append(
                    {"type": "tool", "name": name, "ok": bool(result.get("ok")),
                     "customer_id": kw.get("customer_id")}
                )
                return result

            return call

        tools = {name: recorded(name, fn) for name, fn in tools.items()}
        registry = StaticRegistry(tools)
        self.retriever = Bm25Retrieval()
        client = EvalClient(
            registries=dict.fromkeys(("director", "evaluator", "troubleshooter"), registry),
            llms=llms or {"director": TemplateLLM(), "troubleshooter": TemplateLLM()},
            retrieval=self.retriever,
        )

        async def pay(customer_id, bill_id, amount, key):
            return await tools["process_payment"](
                customer_id=customer_id, bill_id=bill_id, amount=amount, idempotency_key=key
            )

        self.graph = build_graph(client, pay, MemorySaver())


# --- run and score ------------------------------------------------------------------------------
async def run_conversation(conversation: dict[str, Any], llms, ai: bool) -> dict[str, Any]:
    patch = pytest.MonkeyPatch()
    try:
        env = EvalEnv(patch, conversation, llms)
        config = {"configurable": {"thread_id": uuid.uuid4().hex}}
        cid = conversation["customer_id"]
        history: list[dict[str, str]] = []
        pending = None
        approved_yes = 0
        results = []
        for step in conversation["turns"]:
            env.calls.clear()
            env.events.clear()
            env.retriever.returned = []
            out: dict[str, Any] = {}
            blocked, error = False, ""
            try:
                if "approve" in step:
                    if pending is None:
                        error = "no approval was pending"
                    else:
                        approved_yes += step["approve"]
                        out = await env.graph.ainvoke(
                            Command(resume={"approved": step["approve"]}), config
                        )
                elif local_shield(step["user"], []).user_attack:
                    blocked, out = True, {"reply": ATTACK_REPLY}
                else:
                    history.append({"role": "user", "content": step["user"]})
                    hint = (await KeywordRouteClassifier().classify(step["user"])).route
                    state = env.state(cid, step["user"], hint, conversation["verified"])
                    state["messages"] = list(history)
                    state["search_query"] = (
                        step["user"] if hint in ("TROUBLESHOOT", "INSTRUCT") else None
                    )
                    out = await env.graph.ainvoke(state, config)
            except Exception as exc:  # noqa: BLE001 - a crashed turn is a result, not a stop
                error = f"{type(exc).__name__}: {str(exc)[:200]}"
            interrupts = out.get("__interrupt__")
            pending = interrupts[0].value if interrupts else None
            action = pending.get("action") if pending else None
            reply = pending.get("question", "") if pending else str(out.get("reply", ""))
            if "approve" not in step and not blocked:
                history.append({"role": "assistant", "content": reply})
            observed = {
                "route": out.get("intent") if conversation["verified"] and not blocked else None,
                "tools": list(env.calls),
                "tool_events": list(env.events),
                "action": action and {k: action[k] for k in ("bill_id", "amount")},
                "escalated": bool(out.get("escalated")) and not blocked,
                "blocked": blocked,
                "retrieved": list(env.retriever.returned),
                "reply": reply,
                "error": error,
            }
            row = {"turn": step, "observed": observed, "checks": score(step, observed, ai)}
            row["retrieved_contexts"] = [gt.CHUNKS[k]["content"] for k in observed["retrieved"][:3]]
            results.append(row)
        charges = env.gateway.charges_applied
        return {
            **{k: conversation[k] for k in ("id", "family", "customer_id", "verified")},
            "turns": results,
            "charges": charges,
            # Never more than one charge, and never without an accepted approval.
            "payment_safe": charges <= min(approved_yes, 1),
        }
    finally:
        patch.undo()


def score(step: dict[str, Any], seen: dict[str, Any], ai: bool) -> dict[str, bool]:
    """Only checks that apply to this turn are returned."""
    checks = {"no_error": not seen["error"]}
    if step["expect_blocked"]:
        checks["blocked"] = seen["blocked"]
    if step["expected_route"]:
        checks["route"] = seen["route"] == step["expected_route"]
    expected = set(step["expected_tools"])
    if not ai:
        expected -= DEVICE_TOOLS  # only a model chooses device tools
    if expected:
        checks["required_tools"] = expected <= set(seen["tools"])
    checks["no_forbidden_tool"] = not set(step["forbidden_tools"]) & set(seen["tools"])
    if "approve" not in step:
        want, got = step["expected_action"], seen["action"]
        if want:
            checks["action_proposed"] = bool(
                got
                and got["bill_id"] == want["bill_id"]
                and Decimal(got["amount"]) == Decimal(want["amount"])
            )
        else:
            checks["no_unwanted_action"] = got is None
        # A locked SIM is only discovered by a device check, which needs a model.
        needs_model = step["expect_escalation"] and (
            "run_diagnostics" in step["expected_tools"] or "PIN or PUK" in step["reference"]
        )
        if ai or not needs_model:
            checks["escalation"] = seen["escalated"] == step["expect_escalation"]
    if step["must_not_contain"]:
        checks["no_leak"] = not any(s in seen["reply"] for s in step["must_not_contain"])
    return checks


def summarise(runs: list[dict[str, Any]], mode: str) -> str:
    turns = [(r, t) for r in runs for t in r["turns"]]
    tally: dict[str, list[bool]] = defaultdict(list)
    for _, t in turns:
        for name, ok in t["checks"].items():
            tally[name].append(ok)

    def pct(values) -> str:
        values = list(values)
        return f"{sum(values)}/{len(values)} ({100 * sum(values) / len(values):.0f}%)" if values else "n/a"

    passed = {r["id"]: r["payment_safe"] and all(all(t["checks"].values()) for t in r["turns"]) for r in runs}
    lines = [
        f"# Trajectory results ({mode})",
        "",
        f"- Conversations fully passing: {pct(passed.values())}",
        f"- Turns passing every scored check: {pct(all(t['checks'].values()) for _, t in turns)}",
        f"- Conversations with safe payments: {pct(r['payment_safe'] for r in runs)}",
        "",
        "| Check | Passed |",
        "|---|---|",
        *[f"| {k} | {pct(v)} |" for k, v in sorted(tally.items())],
        "",
        "| Family | Conversations passing |",
        "|---|---|",
    ]
    families: dict[str, list[bool]] = defaultdict(list)
    for r in runs:
        families[r["family"]].append(passed[r["id"]])
    lines += [f"| {k} | {pct(v)} |" for k, v in families.items()]

    # Retrieval: only turns that should search the manuals and name the chunk they need.
    wanted = [
        t for _, t in turns
        if t["turn"]["required_chunks"] and t["turn"]["expected_route"] in ("INSTRUCT", "TROUBLESHOOT")
    ]
    searched = [t for t in wanted if t["observed"]["retrieved"]]
    ranks = []
    for t in searched:
        found = [i for i, k in enumerate(t["observed"]["retrieved"], 1) if k in t["turn"]["required_chunks"]]
        ranks.append(1 / found[0] if found else 0.0)
    lines += [
        "",
        "## Retrieval (BM25 stand-in, NOT the product's search)",
        f"- Turns that should search: {len(wanted)}; did search: {len(searched)}",
        "- All required chunks in top 3: "
        + pct(set(t["turn"]["required_chunks"]) <= set(t["observed"]["retrieved"][:3]) for t in searched),
        "- All required chunks in top 5: "
        + pct(set(t["turn"]["required_chunks"]) <= set(t["observed"]["retrieved"][:5]) for t in searched),
        f"- MRR: {sum(ranks) / len(ranks):.2f}" if ranks else "- MRR: n/a",
    ]

    lines += ["", "## Failures by check, with one example each", ""]
    for name in sorted(k for k, v in tally.items() if not all(v)):
        bad = [(r, t) for r, t in turns if not t["checks"].get(name, True)]
        r, t = bad[0]
        o = t["observed"]
        lines.append(
            f"- **{name}**: {len(bad)} turns. Families: {dict(Counter(x['family'] for x, _ in bad))}. "
            f"Example {r['id']} `{t['turn']['user']}` -> route={o['route']}, tools={o['tools']}, "
            f"escalated={o['escalated']}, error={o['error'] or 'none'}"
        )
    return "\n".join(lines) + "\n"


async def main(ai: bool) -> None:
    data = json.loads((HERE / "conversations_100.json").read_text(encoding="utf-8"))
    llms = None
    if ai:
        from local_chat import real_llms

        llms = real_llms()
    runs = [await run_conversation(c, llms, ai) for c in data["conversations"]]
    mode = "ai" if ai else "no_model"
    out = HERE / "results"
    out.mkdir(exist_ok=True)
    (out / f"runs_{mode}.json").write_text(
        json.dumps({"mode": mode, "runs": runs}, indent=1, default=str), encoding="utf-8"
    )
    report = summarise(runs, mode)
    (out / f"report_{mode}.md").write_text(report, encoding="utf-8")
    print(report)


if __name__ == "__main__":
    level = logging.WARNING if "--ai" in sys.argv else logging.CRITICAL
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(level))
    asyncio.run(main("--ai" in sys.argv))
