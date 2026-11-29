"""Post-deploy smoke test (E11-A5): run inside the cluster right after a Helm upgrade.

    python -m support_assistant.smoke

1. Every service is healthy and every agent is READY (its MCP tools are really served).
2. Optionally, one real journey: verify a seeded test customer, send a greeting and ask an
   account question (set SMOKE_PHONE and SMOKE_DOB, e.g. the seeded C1001). A failure can
   arrive as a polite reply with HTTP 200, so neither answer may be an error or fallback reply,
   hand over or ask for a payment, and the account answer must contain SMOKE_EXPECT (default:
   the data C1001 has used in seed/example_seed.toml).
Exits non-zero on any failure, which fails the pipeline and blocks promotion.
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
import uuid
from dataclasses import dataclass
from typing import Any

import httpx

from support_assistant import errors
from support_assistant.backend.app import ATTACK_REPLY
from support_assistant.budget import BUDGET_EXCEEDED_MESSAGE
from support_assistant.domain.escalation import ESCALATION_MESSAGE
from support_assistant.guards import UNCONFIRMED_PAYMENT_MESSAGE

EXPECTED_FACT = "800"  # MB used by the seeded C1001
GREETING = "hello"
ACCOUNT_QUESTION = "how much data have I used?"

# Replies that mean the question was not answered, each with a name that is safe to print. The
# texts come from the code that sends them, so rewording a message does not hide it from this test.
FAILURE_REPLIES: dict[str, str] = {
    **{
        cls.customer_message: cls.code
        for cls in vars(errors).values()
        if isinstance(cls, type)
        and issubclass(cls, errors.SupportError)
        and "customer_message" in vars(cls)
    },
    errors.GENERIC_MESSAGE: "generic_error",
    UNCONFIRMED_PAYMENT_MESSAGE: "unconfirmed_payment",
    BUDGET_EXCEEDED_MESSAGE: "budget_exceeded",
    ATTACK_REPLY: "blocked_as_attack",
    ESCALATION_MESSAGE: "handed_to_human",
}

CHECKS: tuple[tuple[str, str], ...] = (
    ("fat-backend", "http://fat-backend:8000/healthz"),
    ("orchestrator", "http://orchestrator:8000/healthz"),
    ("retrieval", "http://retrieval:8000/readyz"),
    ("agent-director", "http://agent-director:8000/readyz"),
    ("agent-troubleshooter", "http://agent-troubleshooter:8000/readyz"),
    ("agent-evaluator", "http://agent-evaluator:8000/readyz"),
)


@dataclass(frozen=True)
class Result:
    name: str
    ok: bool
    detail: str


async def check_endpoints(
    http: httpx.AsyncClient, checks: tuple[tuple[str, str], ...] = CHECKS
) -> list[Result]:
    async def one(name: str, url: str) -> Result:
        try:
            r = await http.get(url)
            return Result(name, r.status_code == 200, f"HTTP {r.status_code}")
        except httpx.HTTPError as exc:
            return Result(name, False, type(exc).__name__)

    return list(await asyncio.gather(*(one(n, u) for n, u in checks)))


def reply_problem(body: Any, expect: str = "") -> str:
    """Why a /chat answer is not a real one, or "" if it is. Never quotes the reply."""
    if not isinstance(body, dict):
        return "unreadable answer"
    reply = str(body.get("reply") or "").strip()
    for text, name in FAILURE_REPLIES.items():
        if text in reply:
            return f"failure reply ({name})"
    if body.get("escalated"):
        return "unexpected handover"
    if body.get("pending_approval"):
        return "unexpected payment request"
    if not reply:
        return "empty reply"
    # A whole number: "800" must not be found inside "1800", "8000" or "800.50".
    if expect and not re.search(rf"(?<![\d.,]){re.escape(expect)}(?!\d|[.,]\d)", reply):
        return "expected fact is missing"
    return ""


async def check_journey(
    http: httpx.AsyncClient, backend: str, phone: str, dob: str, expect: str = EXPECTED_FACT
) -> Result:
    # Full length: the backend refuses a short, guessable session id (min_session_id_length).
    session = f"smoke-{uuid.uuid4().hex}"
    try:
        v = await http.post(
            f"{backend}/verify", json={"session_id": session, "phone": phone, "date_of_birth": dob}
        )
        if v.status_code != 200:
            return Result("journey", False, f"verify HTTP {v.status_code}")
        problems: list[str] = []
        for label, message, fact in (
            ("greeting", GREETING, ""),
            ("account question", ACCOUNT_QUESTION, expect),
        ):
            c = await http.post(f"{backend}/chat", json={"session_id": session, "message": message})
            if c.status_code != 200:
                problem = f"HTTP {c.status_code}"
            else:
                try:
                    problem = reply_problem(c.json(), fact)
                except ValueError:
                    problem = "unreadable answer"
            if problem:
                problems.append(f"{label}: {problem}")
        await http.post(f"{backend}/end", json={"session_id": session, "outcome": "resolved"})
        return Result("journey", not problems, "; ".join(problems) or "both answered")
    except httpx.HTTPError as exc:
        return Result("journey", False, type(exc).__name__)


async def run() -> int:
    async with httpx.AsyncClient(timeout=30.0) as http:
        results = await check_endpoints(http)
        phone, dob = os.environ.get("SMOKE_PHONE"), os.environ.get("SMOKE_DOB")
        if phone and dob:
            expect = os.environ.get("SMOKE_EXPECT") or EXPECTED_FACT
            results.append(await check_journey(http, "http://fat-backend:8000", phone, dob, expect))
    for r in results:
        print(f"{'PASS' if r.ok else 'FAIL'}  {r.name:22} {r.detail}")
    return 0 if all(r.ok for r in results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
