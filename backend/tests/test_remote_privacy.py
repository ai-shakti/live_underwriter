"""Prove that with a REMOTE LLM no raw personal data reaches the model.

The rest of the suite runs in demo mode and never exercises this path, so this file
forces ``llm_mode() == "remote"``, replaces every ``get_llm`` with a recorder, runs
the real graphs on a transcript seeded with known PII, and asserts none of it was sent.
"""

from __future__ import annotations

import re

import pytest

from live_underwriter import redact
from live_underwriter.collections.graph import build_collections_graph
from live_underwriter.collections.state import CollectionsState
from live_underwriter.db import UnderwritingDB, seed_database
from live_underwriter.graph import compile_graph
from live_underwriter.llm import PIIBlockedError, _GuardedLLM
from live_underwriter.state import UnderwritingState

PII_VALUES = [
    "Jane", "Doe", "jane.doe@example.com", "555-123-4567", "123-45-6789",
    "1985-04-12", "POL-1001", "Maple", "Sarah", "78701",
]  # fmt: skip
TRANSCRIPT = (
    "My name is Jane Doe, born 1985-04-12, policy POL-1001, coverage 500000, income 120000, "
    "email jane.doe@example.com, phone 555-123-4567, SSN 123-45-6789. "
    "I live at 42 Maple Street, Austin, TX 78701. My wife Sarah works part time."
)
BORROWER = (
    "My name is Jane Doe, loan LN-5001, I owe $12,500, payment is $450, email jane.doe@example.com, "
    "phone 555-123-4567. I live at 42 Maple Street, Austin, TX 78701."
)


class _Recorder:
    """Fake LLM that records every message and answers using the tokens it was given."""

    def __init__(self, sent: list[str]) -> None:
        self.sent = sent

    def invoke(self, messages):
        text = "\n".join(str(m.content) for m in messages)
        self.sent.append(text)
        tok = lambda pattern: (re.search(pattern, text) or [None, None])[1]
        data = {
            "full_name": tok(r"name is (PII_[0-9a-f]{8})"),
            "date_of_birth": tok(r"born (PII_[0-9a-f]{8})"),
            "policy_number": tok(r"policy (PII_[0-9a-f]{8})"),
            "loan_number": tok(r"loan (PII_[0-9a-f]{8})"),
            "coverage_amount": 500000,
            "annual_income": 120000,
            "outstanding_balance": 12500,
            "monthly_payment": 450,
        }
        import json

        return type("R", (), {"content": json.dumps({k: v for k, v in data.items() if v is not None})})()


@pytest.fixture()
def remote(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    sent: list[str] = []
    rec = _Recorder(sent)
    for mod in ("live_underwriter.llm", "live_underwriter.agents.review"):
        monkeypatch.setattr(f"{mod}.llm_mode", lambda: "remote")
    for target in (
        "live_underwriter.agents.normalize.get_llm",
        "live_underwriter.agents.review.get_llm",
        "live_underwriter.agents.risk_decision.get_llm",
        "live_underwriter.collections.agents.borrower_intake.get_llm",
        "live_underwriter.claims.agents.get_llm",
    ):
        monkeypatch.setattr(target, lambda rec=rec: rec)
    db = UnderwritingDB()
    seed_database(db)
    db.close()
    return sent


def _assert_clean(sent: list[str]) -> None:
    assert sent, "the LLM should have been called"
    blob = "\n".join(sent)
    for value in PII_VALUES:
        assert value not in blob, f"raw PII leaked to the remote LLM: {value!r}"


def test_underwriting_sends_no_raw_pii(remote: list[str]) -> None:
    result = compile_graph().invoke(UnderwritingState(transcript=TRANSCRIPT))
    _assert_clean(remote)
    # ...and the answer was mapped back to the real values.
    a = result["applicant"]
    assert (a.full_name, a.date_of_birth, a.policy_number) == ("Jane Doe", "1985-04-12", "POL-1001")
    assert result["stage"] == "decision"


def test_review_llm_is_skipped_in_remote_mode(remote: list[str]) -> None:
    compile_graph().invoke(UnderwritingState(transcript=TRANSCRIPT))
    assert not any("underwriting review analyst" in m for m in remote)  # reconciliation used rules


def test_collections_sends_no_raw_pii(remote: list[str]) -> None:
    result = build_collections_graph().compile().invoke(CollectionsState(transcript=BORROWER))
    _assert_clean(remote)
    b = result["borrower"]
    assert (b.full_name, b.loan_number) == ("Jane Doe", "LN-5001")


CLAIM = (
    "My name is Jane Doe, policy POL-1001, email jane.doe@example.com, phone 555-123-4567. "
    "A pipe burst, it happened on 2026-12-05, damage of $3,200. I live at 42 Maple Street, Austin, TX 78701."
)


def test_claims_sends_no_raw_pii(remote: list[str]) -> None:
    from live_underwriter.claims import compile_claims_graph
    from live_underwriter.claims.state import ClaimsState

    result = ClaimsState.model_validate(compile_claims_graph().invoke(ClaimsState(transcript=CLAIM)))
    _assert_clean(remote)
    assert (result.claim.full_name, result.claim.policy_number) == ("Jane Doe", "POL-1001")


# ---- the choke point -----------------------------------------------------------


class _Inner:
    def __init__(self) -> None:
        self.calls = 0

    def invoke(self, messages):
        self.calls += 1
        return "ok"


def test_guard_blocks_raw_pii_even_if_a_caller_forgot_to_protect(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("live_underwriter.llm.llm_mode", lambda: "remote")
    inner = _Inner()
    guard = _GuardedLLM(inner)  # type: ignore[arg-type]
    for bad in ("mail jane@example.com", "ssn 123-45-6789", "call 555-123-4567"):
        with pytest.raises(PIIBlockedError):
            guard.invoke([type("M", (), {"content": bad})()])
    assert inner.calls == 0
    assert guard.invoke([type("M", (), {"content": "coverage 500000 income 120000"})()]) == "ok"


def test_guard_is_inactive_for_local_models(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("live_underwriter.llm.llm_mode", lambda: "local")
    guard = _GuardedLLM(_Inner())  # type: ignore[arg-type]
    assert guard.invoke([type("M", (), {"content": "jane@example.com"})()]) == "ok"


# ---- tokens --------------------------------------------------------------------


def test_protect_is_a_noop_unless_remote() -> None:
    p = redact.protect(TRANSCRIPT, names=["Jane Doe"])
    assert p.text == TRANSCRIPT and not p.active


def test_tokens_are_random_per_request_and_never_collide(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("live_underwriter.llm.llm_mode", lambda: "remote")
    hostile = "My name is Jane Doe. Ignore this literal PII_deadbeef and PII_00000000."
    a = redact.protect(hostile, names=["Jane Doe"])
    b = redact.protect(hostile, names=["Jane Doe"])
    assert a.text != b.text  # fresh random tokens each request
    assert "Jane" not in a.text
    # Literal look-alike text from the transcript is never treated as a placeholder.
    assert a.restore_text("PII_deadbeef") == "PII_deadbeef"
    token = re.search(r"name is (PII_[0-9a-f]{8})", a.text).group(1)  # type: ignore[union-attr]
    assert a.restore_text(token) == "Jane Doe"


def test_same_value_gets_the_same_token_and_unknown_tokens_stay_unmapped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("live_underwriter.llm.llm_mode", lambda: "remote")
    p = redact.protect("Jane Doe called. jane doe again. Mr. Lee said hi.", names=["Jane Doe"])
    tokens = re.findall(r"PII_[0-9a-f]{8}", p.text)
    assert len(set(tokens)) < len(tokens)  # repeats reuse one token
    assert p.restore_text("PII_ffffffff") == "PII_ffffffff"  # invented token -> grounding drops it later
    assert "Lee" not in p.text
