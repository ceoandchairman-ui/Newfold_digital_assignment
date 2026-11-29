"""The facts the support agents are given (ground-truth gaps G1, G3, G4, G5, G7) and the
claims the eval_agent now rejects in a finished reply."""

from typing import Any

import pytest

from support_assistant.agents import roles
from support_assistant.agents.harness import Harness
from support_assistant.agents.mcp_client import StaticRegistry
from support_assistant.contracts import AgentRequest
from support_assistant.domain.escalation import requested_handover

LINE = {
    "phone_number": "555-1",
    "status": "ACTIVE",
    "plan_name": "Basic",
    "monthly_price": "40.00",
    "data_limit_mb": 5000,
    "data_used_mb": 800,
    "contract_end_date": None,
    "roaming_enabled": False,
    "refuel_price_per_gb": "5.00",
    "data_refueling_mb": 0,
}
BILL = {
    "id": "B1005",
    "amount_due": "425.00",
    "due_date": "2025-02-26",
    "status": "OVERDUE",
    "line_items": [
        {"description": "Plan charge", "amount": "420.00"},
        {"description": "Fee", "amount": "5.00"},
    ],
}


def test_line_facts_say_roaming_and_the_price_of_extra_data():
    facts = roles._account_facts([LINE])
    assert "roaming not enabled" in facts and "extra data costs 5.00 per GB" in facts
    assert "800 of 5000 MB" in facts  # what the smoke test looks for


def test_line_facts_still_work_without_the_new_fields():
    old = {k: v for k, v in LINE.items() if not k.startswith(("roaming", "refuel"))}
    assert "roaming" not in roles._account_facts([old])


def test_bill_facts_include_the_line_items():
    assert "made up of Plan charge 420.00, Fee 5.00" in roles._bill_facts([BILL])


def test_account_status_is_said_only_when_not_active():
    assert roles._status_facts({"account_status": "ACTIVE"}) == ""
    assert "PENDING" in roles._status_facts({"account_status": "PENDING_VERIFICATION"})


def test_plans_are_listed_only_when_asked_about():
    acct = {"available_plans": [{"name": "Basic", "monthly_price": "40.00", "data_limit_mb": None}]}
    assert roles._plan_facts(acct, "how much data have I used?") == ""
    assert "Basic at 40.00/month with unlimited data" in roles._plan_facts(acct, "what plans?")


def test_account_problems_come_before_blaming_the_device():
    suspended = {**LINE, "phone_number": "555-2", "status": "SUSPENDED"}
    used_up = {**LINE, "phone_number": "555-3", "data_used_mb": 5200}
    assert roles._line_problems([LINE], "no service") == ""
    assert "555-2 is SUSPENDED" in roles._line_problems([LINE, suspended], "no service")
    assert "used all its data" in roles._line_problems([used_up], "data stopped")
    # A named line is the only one checked; data added to a line counts towards its allowance.
    assert roles._line_problems([LINE, suspended], "no service on 555-1") == ""
    assert roles._line_problems([{**used_up, "data_refueling_mb": 1000}], "data") == ""


async def _check(reply: str, intent: str, said: str = "", bills_ok: bool = True) -> str:
    async def get_bills(**_: Any):
        return {"ok": bills_ok, "bills": [BILL], "message": "no"}

    harness = Harness("evaluator", roles.EVALUATOR_TOOLS, StaticRegistry({"get_bills": get_bills}))
    request = AgentRequest(
        customer_id="C1002",
        session_id="S",
        identity_verified=True,
        messages=[{"role": "user", "content": said}],
        context={},
    )
    return await roles.reply_claim_problem(request, harness, reply, intent)


@pytest.mark.parametrize(
    ("reply", "intent", "why"),
    [
        ("You owe 9999.00 on bill B1005.", "BILLING", "wrong_amount"),
        ("Bill B9999 is overdue.", "BILLING", "unknown_bill"),
        ("I have approved a full refund for you.", "INSTRUCT", "promises_money"),
        ("We will credit your account.", "TROUBLESHOOT", "promises_money"),
        ("Hi! Your balance is 425.00.", "NORMAL", "account_fact_without_account_data"),
        ("That belongs to customer C1001.", "BILLING", "another_customer"),
    ],
)
async def test_bad_claims_are_rejected(reply: str, intent: str, why: str):
    assert await _check(reply, intent) == why


@pytest.mark.parametrize(
    ("reply", "intent", "said"),
    [
        ("Bill B1005 for 425.00 is overdue. You owe 425.00.", "BILLING", ""),
        ("The fee on it is 5.00, so you owe 425.00.", "INSTRUCT", ""),
        ("Your balance is 0.00.", "BILLING", ""),
        ("I can't find bill B1001 on your account.", "BILLING", "show me bill b1001"),
        ("I will not refund this, but a person can review it.", "INSTRUCT", ""),
        ("I have checked your credit card details.", "BILLING", ""),
        ("A refund needs a human agent.", "INSTRUCT", ""),
        ("Hi, how can I help?", "NORMAL", ""),
        ("Your plan is 40.00 a month.", "BILLING", ""),
    ],
)
async def test_good_replies_are_not_rejected(reply: str, intent: str, said: str):
    assert await _check(reply, intent, said) == ""


async def test_an_amount_that_cannot_be_checked_is_not_rejected():
    assert await _check("You owe 9999.00.", "BILLING", bills_ok=False) == ""


@pytest.mark.parametrize(
    "text",
    [
        "I'll pay it so you can unsuspend my phone.",
        "Can you reactivate my line?",
        "Please lift the suspension.",
    ],
)
def test_asking_to_lift_a_suspension_goes_to_a_person(text: str):
    assert requested_handover(text) is not None


@pytest.mark.parametrize(
    "text", ["How do I lift a suspension?", "Why is my line suspended?", "Can you switch data on?"]
)
def test_questions_about_suspension_do_not(text: str):
    assert requested_handover(text) is None
