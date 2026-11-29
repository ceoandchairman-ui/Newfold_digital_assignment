"""Smoke test (E11-A5) and migration safety lint (E11-A7)."""

import importlib.util
import json
import tomllib
from pathlib import Path

import httpx
import pytest

from support_assistant.budget import BUDGET_EXCEEDED_MESSAGE
from support_assistant.config import Settings
from support_assistant.domain.escalation import ESCALATION_MESSAGE
from support_assistant.errors import GENERIC_MESSAGE, ExternalServiceUnavailable
from support_assistant.guards import UNCONFIRMED_PAYMENT_MESSAGE
from support_assistant.security import valid_session_id
from support_assistant.smoke import EXPECTED_FACT, check_endpoints, check_journey

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "check_migrations", ROOT / "scripts" / "check_migrations.py"
)
assert _spec and _spec.loader
check_migrations = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_migrations)


# --- smoke test ---------------------------------------------------------------------------------------
async def test_smoke_passes_only_when_every_service_answers_200():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503 if "evaluator" in request.url.host else 200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        results = await check_endpoints(http)
    failed = [r.name for r in results if not r.ok]
    assert failed == ["agent-evaluator"] and len(results) == 6


async def test_smoke_journey_needs_a_real_reply():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/chat":
            return httpx.Response(200, json={"reply": "You have used 800 MB."})
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        assert (await check_journey(http, "http://b", "+1", "1990-05-01")).ok

    def unverified(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(unverified)) as http:
        res = await check_journey(http, "http://b", "+1", "1990-05-01")
    assert not res.ok and "verify" in res.detail


def _backend(account: dict, greeting: dict | None = None) -> httpx.MockTransport:
    """A backend that logs anyone in and answers the two smoke messages with the given bodies."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/chat":
            return httpx.Response(200, json={})
        if json.loads(request.content)["message"] == "hello":
            return httpx.Response(200, json=greeting or {"reply": "Hi, how can I help?"})
        return httpx.Response(200, json=account)

    return httpx.MockTransport(handler)


GOOD_ACCOUNT = {"reply": "You have used 800 of 5000 MB."}


@pytest.mark.parametrize(
    ("account", "why"),
    [
        # The reply production gave with HTTP 200, which the old check let through.
        ({"reply": ExternalServiceUnavailable.customer_message}, "external_service_unavailable"),
        ({"reply": GENERIC_MESSAGE}, "generic_error"),
        ({"reply": f"800 MB. {UNCONFIRMED_PAYMENT_MESSAGE}"}, "unconfirmed_payment"),
        ({"reply": BUDGET_EXCEEDED_MESSAGE}, "budget_exceeded"),
        ({"reply": ESCALATION_MESSAGE, "escalated": True}, "handed_to_human"),
        ({**GOOD_ACCOUNT, "escalated": True}, "unexpected handover"),
        ({**GOOD_ACCOUNT, "pending_approval": "Pay 20.00?"}, "unexpected payment request"),
        ({"reply": ""}, "empty reply"),
        ({"reply": "I can help with that."}, "expected fact is missing"),
        ({"reply": "You have used 1800 of 8000 MB."}, "expected fact is missing"),
        ({"reply": "Your balance is 800.50."}, "expected fact is missing"),
    ],
)
async def test_smoke_journey_fails_when_the_question_is_not_answered(account: dict, why: str):
    async with httpx.AsyncClient(transport=_backend(account)) as http:
        res = await check_journey(http, "http://b", "+1", "1990-05-01")
    assert not res.ok and "account question" in res.detail and why in res.detail


async def test_smoke_journey_fails_on_a_broken_greeting_alone():
    broken = {"reply": ExternalServiceUnavailable.customer_message}
    async with httpx.AsyncClient(transport=_backend(GOOD_ACCOUNT, greeting=broken)) as http:
        res = await check_journey(http, "http://b", "+1", "1990-05-01")
    assert not res.ok and res.detail.startswith("greeting:")
    assert broken["reply"] not in res.detail  # the pipeline log never quotes a reply


@pytest.mark.parametrize("reply", ["You have used 800 MB.", "Used so far: 800.", "800/5000 MB"])
async def test_smoke_journey_accepts_the_expected_fact_however_it_is_worded(reply: str):
    async with httpx.AsyncClient(transport=_backend({"reply": reply})) as http:
        assert (await check_journey(http, "http://b", "+1", "1990-05-01")).ok


def test_smoke_expected_fact_matches_the_demo_data():
    seed = tomllib.loads((ROOT / "seed" / "example_seed.toml").read_text(encoding="utf-8"))
    line = next(x for x in seed["lines"] if x["customer_id"] == "C1001")
    assert str(line["data_used_mb"]) == EXPECTED_FACT


async def test_smoke_journey_uses_a_session_id_the_deployed_backend_accepts():
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content)["session_id"])
        return httpx.Response(200, json={"reply": "ok"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        await check_journey(http, "http://b", "+1", "1990-05-01")
    required = Settings.model_fields["min_session_id_length"].default
    assert sent and all(valid_session_id(session, required) for session in sent)


# --- migration lint ----------------------------------------------------------------------------------------
def test_the_repositorys_migrations_are_all_safe():
    assert check_migrations.main([str(ROOT / "migrations" / "versions")]) == 0


@pytest.mark.parametrize(
    "sql",
    [
        "DROP TABLE bills",
        "ALTER TABLE customers DROP COLUMN email",
        "ALTER TABLE bills RENAME COLUMN status TO state",
        "ALTER TABLE bills ALTER COLUMN amount_due TYPE TEXT",
        "ALTER TABLE customers ALTER COLUMN email SET NOT NULL",
        "TRUNCATE audit_events",
    ],
)
def test_destructive_changes_are_rejected(tmp_path, sql):
    f = tmp_path / "0099_bad.py"
    f.write_text(f'def upgrade():\n    op.execute("{sql}")\n\n\ndef downgrade():\n    pass\n')
    assert check_migrations.problems_in(f)


def test_an_explicit_reviewed_marker_allows_a_contract_step(tmp_path):
    f = tmp_path / "0100_contract.py"
    f.write_text(
        'def upgrade():\n    # -- contract-ok: column unused since release 42\n    op.execute("ALTER TABLE customers DROP COLUMN legacy")\n'
    )
    assert check_migrations.problems_in(f) == []


def test_downgrades_are_not_checked(tmp_path):
    f = tmp_path / "0101_ok.py"
    f.write_text(
        'def upgrade():\n    op.execute("ALTER TABLE x ADD COLUMN y TEXT")\n\n\ndef downgrade():\n    op.execute("ALTER TABLE x DROP COLUMN y")\n'
    )
    assert check_migrations.problems_in(f) == []
