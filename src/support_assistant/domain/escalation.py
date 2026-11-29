"""Deterministic escalation triggers and the fixed transfer message (E3-7)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

ESCALATION_MESSAGE = "YOU ARE BEING TRANSFERRED TO A HUMAN AGENT. PLEASE HOLD ON."


class EscalationReason(StrEnum):
    SIM_LOCKED = "SIM_LOCKED"
    TROUBLESHOOT_LOOP = "TROUBLESHOOT_LOOP"
    SUSPENSION_NOT_LIFTABLE = "SUSPENSION_NOT_LIFTABLE"
    OUT_OF_SCOPE = "OUT_OF_SCOPE"
    UNKNOWN_BILL_STATUS = "UNKNOWN_BILL_STATUS"
    EVAL_RETRIES_EXHAUSTED = "EVAL_RETRIES_EXHAUSTED"
    INVARIANT_VIOLATION = "INVARIANT_VIOLATION"
    GUIDANCE_UNAVAILABLE = "GUIDANCE_UNAVAILABLE"  # the retrieval service could not be reached
    CUSTOMER_REQUEST = "CUSTOMER_REQUEST"  # the customer asked for a person


@dataclass(frozen=True)
class Escalation:
    reason: EscalationReason
    message: str = ESCALATION_MESSAGE


def escalate(reason: EscalationReason) -> Escalation:
    return Escalation(reason=reason)


# Deliberately narrow: only a clear REQUEST. "What is your refund policy?" is a question.
_PERSON = (
    r"(?:(?:a|an|the|your) )?(?:(?:real|live|actual) )?"
    r"(?:human|person|agent|representative|supervisor|manager)\b(?!')"
)
_WANTS_PERSON = re.compile(
    rf"\b(?:talk|speak|chat) (?:to|with) {_PERSON}"
    rf"|\b(?:transfer|connect|escalate)(?: me)? (?:to|with) {_PERSON}"
    r"|\bi (?:want|need) (?:a|an) (?:(?:real|live|actual) )?(?:human|representative)\b",
    re.IGNORECASE,
)
_WANTS_MONEY_BACK = re.compile(
    r"\b(?:i want|i need|i'?d like|i would like|i demand|give me|can i (?:get|have)|please issue)\b"
    r"[^.?!]{0,40}?\b(?:refund(?:ed)?|a credit(?! card)|credit (?:on|to) my (?:account|bill))\b",
    re.IGNORECASE,
)


# No tool resumes a line, so a request to do it goes to a person. A "how do I" question does not.
_WANTS_LINE_RESUMED = re.compile(
    r"\b(?:can you|could you|will you|please|so (?:that )?you can|i want you to|i need you to)\b"
    r"[^.?!]{0,40}?\b(?:unsuspend|reactivate|resume my (?:line|service)|lift (?:the |my )?suspension)\b",
    re.IGNORECASE,
)


def requested_handover(text: str) -> EscalationReason | None:
    """Why this message must go to a person, decided by code and not by a model, or None.
    Refunds and credits are outside the tasks the policy lets the assistant do."""
    if _WANTS_PERSON.search(text):
        return EscalationReason.CUSTOMER_REQUEST
    if _WANTS_MONEY_BACK.search(text):
        return EscalationReason.OUT_OF_SCOPE
    if _WANTS_LINE_RESUMED.search(text):
        return EscalationReason.SUSPENSION_NOT_LIFTABLE
    return None


def troubleshoot_loop_exceeded(turns_taken: int, max_turns: int) -> bool:
    return turns_taken >= max_turns
