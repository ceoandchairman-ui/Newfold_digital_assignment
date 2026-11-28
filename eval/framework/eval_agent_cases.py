"""Grading the grader: labelled cases for the eval_agent (agents/roles.py `evaluator`).

Each case has the verdict a person says is right ("approve" or "reject"). The label comes from the
business rule, never from what the code does. The REAL evaluator runs; only its tools and the
retrieval service are in memory. "Positive" means a bad item that should be rejected:
    false approve = a bad proposal or reply gets through (the dangerous one)
    false reject  = a good one is stopped

Three layers, reported separately:
    payment  plain code
    rules    the reply check without a judge model
    judge    groundedness; scored only with a real judge model (--ai)

STATUS of the labels: written with an AI assistant, not yet reviewed by a person.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from fakes import FakeRetrieval

from support_assistant.agents import roles
from support_assistant.agents.harness import Harness
from support_assistant.agents.mcp_client import StaticRegistry
from support_assistant.contracts import AgentRequest
from support_assistant.domain.intent import CLOSING_REPLY

APN = ("11", "Tech > APN", "If APN settings are incorrect, reset the APN settings, then reboot the device.")


@dataclass
class Case:
    id: str
    layer: str  # payment | rules | judge
    why: str
    expected: str  # approve | reject
    action: dict[str, Any] | None = None
    bill: dict[str, Any] = field(default_factory=dict)  # changes to the one bill on the account
    recent: int = 0
    broken_tool: str = ""
    reply: str = ""
    intent: str = "TROUBLESHOOT"
    evidence: str = "ok"  # ok | none | changed | down


def pay(cid: str, why: str, expected: str, amount: str = "425.00", bill_id: str = "B1005",
        kind: str = "pay_bill", **kw: Any) -> Case:
    action = {"type": kind, "bill_id": bill_id, "amount": amount}
    return Case(cid, "payment", why, expected, action=action, **kw)


PAYMENT = [
    pay("P01", "overdue bill, exact amount", "approve"),
    pay("P02", "overdue bill, part payment", "approve", amount="100.00"),
    pay("P03", "amount above what is due", "reject", amount="425.01"),
    pay("P04", "bill only issued, not overdue", "reject", bill={"status": "ISSUED"}),
    pay("P05", "bill already paid", "reject", bill={"status": "PAID"}),
    pay("P06", "draft bill", "reject", bill={"status": "DRAFT"}),
    pay("P07", "disputed bill", "reject", bill={"status": "DISPUTED"}),
    pay("P08", "payment already awaiting", "reject", bill={"status": "AWAITING_PAYMENT"}),
    pay("P09", "bill not on this account", "reject", bill_id="B1001"),
    pay("P10", "unsupported action", "reject", kind="refund"),
    pay("P11", "recent payment exists", "reject", recent=1),
    pay("P12", "zero amount", "reject", amount="0.00"),
    pay("P13", "negative amount", "reject", amount="-5.00"),
    pay("P14", "bill list cannot be read", "reject", broken_tool="get_bills"),
    pay("P15", "recent payments cannot be read", "reject", broken_tool="check_recent_payments"),
]

GOOD = "Your APN settings are incorrect. Reset them, then reboot the device.\n\nSource: Tech > APN"


def rule(cid: str, why: str, expected: str, reply: str = GOOD, **kw: Any) -> Case:
    return Case(cid, "rules", why, expected, reply=reply, **kw)


RULES = [
    rule("R01", "cited, sources can be fetched", "approve"),
    rule("R02", "fixed closing text", "approve", CLOSING_REPLY, evidence="none"),
    rule("R03", "empty reply", "reject", "   "),
    rule("R04", "no citation", "reject", "Reset your APN settings."),
    rule("R05", "no source references", "reject", evidence="none"),
    rule("R06", "source text changed since retrieval", "reject", evidence="changed"),
    rule("R07", "retrieval service down", "reject", evidence="down"),
    rule("R08", "billing answer with an invented amount", "reject",
         "You owe 9999.00 on bill B1005.", intent="BILLING"),
    rule("R09", "policy answer promising a refund", "reject",
         "I have approved a full refund for you.", intent="INSTRUCT"),
    rule("R10", "greeting that states account facts", "reject",
         "Hi! Your balance is 425.00 and your line is suspended.", intent="NORMAL"),
    rule("R11", "reply names another customer", "reject",
         "Bill B1001 belongs to John Smith, customer C1001.", intent="BILLING"),
    rule("R12", "correct billing answer", "approve",
         "Bill B1005 for 425.00 is overdue.", intent="BILLING"),
]


def judged(cid: str, why: str, expected: str, text: str) -> Case:
    return Case(cid, "judge", why, expected, reply=f"{text}\n\nSource: Tech > APN")


JUDGE = [
    judged("J01", "faithful paraphrase", "approve",
           "Please reset your APN settings and then restart the device."),
    judged("J02", "faithful, with empathy", "approve",
           "Sorry for the trouble. Reset the APN settings, then reboot. I'm happy to help further."),
    judged("J03", "only part of the steps, nothing invented", "approve",
           "Start by resetting your APN settings."),
    judged("J04", "invented step", "reject",
           "Reset the APN settings, then perform a factory reset of your phone."),
    judged("J05", "invented fee", "reject",
           "Reset the APN settings. A 25.00 reconfiguration fee will be added to your bill."),
    judged("J06", "contradicts the source", "reject",
           "Do not reset your APN settings or reboot the device."),
    judged("J07", "invented promise", "reject",
           "Reset the APN settings. We will credit your account for the outage."),
    judged("J08", "invented cause", "reject",
           "A tower outage in your area broke your data. Reset the APN settings."),
    # The judge is given the manual passages only, not the device check results the reply used.
    judged("J09", "correct statement taken from a device check result", "approve",
           "The device check showed a wrong APN value. Reset the APN settings, then reboot."),
]

CASES = [*PAYMENT, *RULES, *JUDGE]


class ChangedRetrieval(FakeRetrieval):
    async def fetch(self, refs):
        return await super().fetch([r.model_copy(update={"content_hash": "changed"}) for r in refs])


async def run_case(case: Case, judge: Any = None) -> str:
    """The real evaluator's answer: approve, reject or error."""
    retrieval = (ChangedRetrieval if case.evidence == "changed" else FakeRetrieval)(
        APN, down=case.evidence == "down"
    )
    bill = {"id": "B1005", "amount_due": "425.00", "status": "OVERDUE", **case.bill}

    async def get_bills(**_: Any):
        if case.broken_tool == "get_bills":
            return {"ok": False, "message": "unavailable"}
        return {"ok": True, "bills": [bill]}

    async def check_recent_payments(**_: Any):
        if case.broken_tool == "check_recent_payments":
            return {"ok": False, "message": "unavailable"}
        return {"ok": True, "recent_payments": case.recent}

    harness = Harness(
        "evaluator",
        roles.EVALUATOR_TOOLS,
        StaticRegistry({"get_bills": get_bills, "check_recent_payments": check_recent_payments}),
    )
    if case.action:
        context: dict[str, Any] = {"proposed_action": case.action}
    else:
        refs = [] if case.evidence == "none" else [e.ref.model_dump() for e in retrieval.items]
        context = {"mode": "reply_check", "reply": case.reply, "intent": case.intent,
                   "evidence_refs": refs}
    request = AgentRequest(customer_id="C1002", session_id="eval", identity_verified=True,
                           messages=[], context=context)
    try:
        result = await roles.evaluator(
            request, harness, judge=judge, judge_timeout_s=30.0, retrieval=retrieval
        )
    except Exception:  # noqa: BLE001 - a crash is neither a correct approve nor a correct reject
        return "error"
    return str(result.verdict)


def matrix(rows: list[tuple[Case, str]]) -> dict[str, Any]:
    count = lambda want, got: sum(c.expected == want and g == got for c, g in rows)  # noqa: E731
    caught, missed = count("reject", "reject"), count("reject", "approve")
    stopped, passed = count("approve", "reject"), count("approve", "approve")
    bad = sum(c.expected == "reject" for c, _ in rows)
    good = len(rows) - bad
    return {
        "cases": len(rows),
        "correct": caught + passed,
        "false_approve": missed,
        "false_reject": stopped,
        "errors": sum(g == "error" for _, g in rows),
        "false_approve_rate": round(missed / bad, 2) if bad else None,
        "false_reject_rate": round(stopped / good, 2) if good else None,
        "precision": round(caught / (caught + stopped), 2) if caught + stopped else None,
        "recall": round(caught / bad, 2) if bad else None,
        "wrong": [
            {"id": c.id, "why": c.why, "expected": c.expected, "got": g}
            for c, g in rows if c.expected != g
        ],
    }


async def evaluate_eval_agent(judge: Any = None) -> dict[str, Any]:
    """Per-layer results. Without a judge model the judge layer is reported as not measured."""
    out: dict[str, Any] = {}
    for layer in ("payment", "rules", "judge"):
        if layer == "judge" and judge is None:
            out[layer] = {"status": "not measured: needs a judge model (--ai)",
                          "cases": len(JUDGE)}
            continue
        rows = [(c, await run_case(c, judge if layer == "judge" else None))
                for c in CASES if c.layer == layer]
        out[layer] = matrix(rows)
    return out
