"""Collections workflow + Reg F: borrower-local calling hours, typed blocks, deferral."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from live_underwriter.collections import compliance_time as ct
from live_underwriter.collections.graph import build_collections_graph
from live_underwriter.collections.state import CollectionsState, ContactLogEntry
from live_underwriter.extractor import extract_borrower

TX = "My name is Tom Reyes, loan LN-5001, I owe $12,500, payment is $450. I live at 9 Elm Street, Austin, TX 78701."
NY = "My name is Tom Reyes, loan LN-5001, I owe $12,500, payment is $450. I live at 9 Elm Street, Albany, NY 12207."
UNKNOWN = "My name is Tom Reyes, loan LN-5001, I owe $12,500, payment is $450."


def utc(hour: int, minute: int = 0, day: int = 9) -> str:
    """A winter (standard-time) instant so offsets are fixed: ET=-5, CT=-6, MT=-7, PT=-8."""
    return datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc).isoformat()


def run(transcript: str, now: str, **extra) -> dict:
    graph = build_collections_graph().compile()
    return graph.invoke(CollectionsState(transcript=transcript, now_utc=now, **extra))


# ---- state parsing ----------------------------------------------------------


@pytest.mark.parametrize(
    "text,expected",
    [
        ("9 Elm Street, Austin, TX 78701", "TX"),
        ("Albany, NY 12207-1234", "NY"),
        ("I was born IN Texas and work OR live ME OK", None),  # bare 2-letter words are NOT states
        ("Austin, XX 78701", None),  # unknown code
        ("", None),
    ],
)
def test_parse_state_only_trusts_state_plus_zip(text: str, expected: str | None) -> None:
    assert ct.parse_state(text) == expected


def test_multi_zone_states_check_every_zone() -> None:
    assert set(ct.zones_for("TX")) == {"America/Chicago", "America/Denver"}  # El Paso
    assert "America/Phoenix" in ct.zones_for("AZ") and "America/Denver" in ct.zones_for("AZ")
    assert ct.zones_for(None) == ct.UNKNOWN_LOCATION_ZONES == ("America/New_York", "America/Los_Angeles")


# ---- calling hours in the borrower's LOCAL time ------------------------------


@pytest.mark.parametrize(
    "transcript,hour_utc,blocked",
    [
        (NY, 12, True),  # 07:00 ET
        (NY, 13, False),  # 08:00 ET
        (NY, 1, False),  # 01:00 UTC = 20:00 ET (previous evening): inside the window
        (TX, 14, True),  # 08:00 CT but 07:00 in El Paso (MT) -> blocked
        (TX, 15, False),  # 09:00 CT / 08:00 MT
        (UNKNOWN, 15, True),  # 10:00 ET but 07:00 PT
        (UNKNOWN, 17, False),  # 12:00 ET / 09:00 PT
        (UNKNOWN, 3, True),  # night everywhere
    ],
)
def test_calling_hours_are_local_not_server_time(transcript: str, hour_utc: int, blocked: bool) -> None:
    result = run(transcript, utc(hour_utc))
    assert bool(result["compliance_blocks"]) is blocked, result["compliance_flags"]


def test_9pm_boundary() -> None:
    assert run(NY, utc(1, 59, day=10))["compliance_blocks"] == []  # 20:59 ET
    assert run(NY, utc(2, 0, day=10))["compliance_blocks"] != []  # 21:00 ET


def test_result_does_not_depend_on_the_real_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    # Same injected instant -> same answer regardless of when CI happens to run.
    a = run(NY, utc(13))["compliance_blocks"]
    b = run(NY, utc(13))["compliance_blocks"]
    assert a == b == []


# ---- a block defers the contact; it never ends in a completed contact ---------


def test_blocked_contact_is_deferred_not_completed() -> None:
    result = run(NY, utc(12))
    assert result["decision"] == "contact_deferred"
    assert result["contact_history"][-1].status == "blocked"
    assert not any(c.status == "completed" for c in result["contact_history"])
    assert any("Reg F" in b for b in result["compliance_blocks"])


def test_allowed_contact_proceeds() -> None:
    result = run(NY, utc(15))
    assert result["decision"] in ("standard_outreach", "arrangement_proposed")
    assert result["contact_history"][-1].status == "completed"


@pytest.mark.parametrize("transcript", [NY, TX, UNKNOWN])
def test_invariant_no_completed_contact_under_a_block_at_any_hour(transcript: str) -> None:
    for hour in range(24):
        result = run(transcript, utc(hour))
        if result["compliance_blocks"]:
            assert not any(c.status == "completed" for c in result["contact_history"]), (transcript, hour)
            assert result["decision"] == "contact_deferred"


def test_scra_is_informational_and_does_not_block() -> None:
    result = run(NY + " I work as an army sergeant.", utc(15))
    assert any("SCRA" in f for f in result["compliance_flags"])
    assert result["compliance_blocks"] == []
    assert result["decision"] != "contact_deferred"


# ---- frequency limits (rolling 7 days) ----------------------------------------


def _contacts(channel: str, n: int, days_ago: float, status: str = "completed") -> list[ContactLogEntry]:
    when = (datetime(2026, 12, 9, 15, tzinfo=timezone.utc) - timedelta(days=days_ago)).isoformat()
    return [ContactLogEntry(channel=channel, status=status, timestamp=when) for _ in range(n)]


def test_recent_contacts_over_the_cap_block() -> None:
    result = run(NY, utc(15), contact_history=_contacts("phone", 3, days_ago=2))
    assert any("House policy" in b for b in result["compliance_blocks"])


def test_old_contacts_do_not_count() -> None:
    result = run(NY, utc(15), contact_history=_contacts("phone", 5, days_ago=8))
    assert result["compliance_blocks"] == []


def test_failed_contacts_do_not_count() -> None:
    result = run(NY, utc(15), contact_history=_contacts("phone", 5, days_ago=1, status="failed"))
    assert result["compliance_blocks"] == []


def test_regf_phone_presumption_is_cited() -> None:
    from live_underwriter.collections.agents import regf_compliance as rc

    state = CollectionsState(transcript=NY, now_utc=utc(15), contact_history=_contacts("phone", 7, days_ago=1))
    out = rc.regf_compliance_node(state)
    assert any("1006.14(b)(2)" in b for b in out["compliance_blocks"])


# ---- intake works with no LLM + audit trail ------------------------------------


def test_borrower_intake_in_demo_mode_and_audit_trail() -> None:
    result = run(NY, utc(15))
    b = result["borrower"]
    assert (b.full_name, b.loan_number, b.outstanding_balance, b.monthly_payment) == ("Tom Reyes", "LN-5001", 12500.0, 450.0)
    stages = [e.stage for e in result["audit_trail"]]
    assert stages[0] == "borrower_intake" and "regf_compliance" in stages and stages[-1] == "execution"


def test_intake_drops_values_the_model_invented(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Liar:
        def invoke(self, messages):
            return type("R", (), {"content": '{"full_name":"Tom Reyes","loan_number":"LN-9999","outstanding_balance":1}'})()

    monkeypatch.setattr("live_underwriter.collections.agents.borrower_intake.get_llm", lambda: _Liar())
    result = run(NY, utc(15))
    assert result["borrower"].loan_number is None and result["borrower"].outstanding_balance is None
    assert any("ungrounded" in e.detail for e in result["audit_trail"])


def test_borrower_extractor_phrasings() -> None:
    b = extract_borrower("Balance of 8000 on loan number 77123")
    assert (b.loan_number, b.outstanding_balance) == ("77123", 8000.0)


# ---- daylight saving time and multiple addresses ------------------------------------


def test_daylight_saving_time_is_applied() -> None:
    july = lambda h: datetime(2026, 7, 9, h, tzinfo=timezone.utc).isoformat()
    assert run(NY, july(12))["compliance_blocks"] == []  # 08:00 EDT: allowed in summer ...
    assert run(NY, utc(12))["compliance_blocks"] != []  # ... the same UTC hour is 07:00 EST in winter
    assert run(NY, july(11))["compliance_blocks"] != []  # 07:00 EDT


def test_every_state_in_the_text_must_be_inside_the_window() -> None:
    moved = "Tom Reyes, loan LN-5001, owe $9,000. I moved from Seattle, WA 98101 to Albany, NY 12207."
    assert ct.parse_states(moved) == ["WA", "NY"]
    # 16:00 UTC = 08:00 PST (ok) and 11:00 EST (ok); 14:00 UTC = 06:00 PST -> blocked even though 09:00 ET is fine.
    assert run(moved, utc(16))["compliance_blocks"] == []
    assert run(moved, utc(14))["compliance_blocks"] != []
