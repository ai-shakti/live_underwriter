"""Tamper-evident audit ledger tests."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from live_underwriter import security
from live_underwriter.api import app
from live_underwriter.audit import GENESIS, AuditLedger

REVIEWER = "reviewer-key-0123456789abcdef"
ANALYST = "analyst-key-0123456789abcdef"


@pytest.fixture()
def ledger(tmp_path: Path) -> AuditLedger:
    led = AuditLedger(tmp_path / "audit.db")
    led.append("case-1", [{"stage": "normalize", "detail": "a"}, {"stage": "decision", "detail": "accept"}])
    led.append("case-2", [{"stage": "normalize", "detail": "b"}])
    return led


def _raw(led: AuditLedger) -> sqlite3.Connection:
    return sqlite3.connect(str(led.db_path))


def test_clean_chain_verifies(ledger: AuditLedger) -> None:
    result = ledger.verify()
    assert result["ok"] and result["checked"] == 3 and result["head"] != GENESIS
    assert [e["stage"] for e in ledger.trail("case-1")] == ["normalize", "decision"]


def test_edited_row_is_detected(ledger: AuditLedger) -> None:
    con = _raw(ledger)
    con.execute("UPDATE audit_chain SET payload = replace(payload, 'accept', 'decline') WHERE id = 2")
    con.commit()
    result = ledger.verify()
    assert not result["ok"] and result["first_bad_id"] == 2


def test_deleted_row_is_detected(ledger: AuditLedger) -> None:
    con = _raw(ledger)
    con.execute("DELETE FROM audit_chain WHERE id = 2")
    con.commit()
    assert not ledger.verify()["ok"]


def test_attacker_without_key_cannot_forge_a_valid_chain(ledger: AuditLedger) -> None:
    """Recomputing a *plain* SHA-256 chain after editing must not pass verification."""
    import hashlib

    con = _raw(ledger)
    con.execute("UPDATE audit_chain SET payload = replace(payload, 'accept', 'decline') WHERE id = 2")
    rows = con.execute("SELECT id, case_id, stage, payload FROM audit_chain ORDER BY id").fetchall()
    prev = GENESIS
    for rid, case_id, stage, payload in rows:  # attacker re-hashes everything
        mac = hashlib.sha256(f"{prev}\x1f{case_id}\x1f{stage}\x1f{payload}".encode()).hexdigest()
        con.execute("UPDATE audit_chain SET prev_mac=?, mac=? WHERE id=?", (prev, mac, rid))
        prev = mac
    con.commit()
    assert not ledger.verify()["ok"]


def test_wrong_key_fails_verification(ledger: AuditLedger, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUDIT_HMAC_KEY", "a-completely-different-key-0123456789abcdef")
    other = AuditLedger(ledger.db_path)
    assert not other.verify()["ok"]


def test_short_key_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUDIT_HMAC_KEY", "short")
    with pytest.raises(ValueError):
        AuditLedger(tmp_path / "x.db")


# ---- API integration --------------------------------------------------------

client = TestClient(app)


@pytest.fixture(autouse=True)
def _auth(monkeypatch: pytest.MonkeyPatch) -> None:
    security.limiter.reset()
    monkeypatch.setenv("API_KEYS", f"ann:analyst:{ANALYST},rita:reviewer:{REVIEWER}")


def test_underwrite_persists_trail_and_verify_requires_reviewer() -> None:
    resp = client.post(
        "/api/underwrite",
        json={"transcript": "My name is Jane Doe, born 1985-04-12, policy POL-1001, coverage 500000, income 120000"},
        headers={"X-API-Key": ANALYST},
    )
    assert resp.status_code == 200
    case_id = resp.json()["case_id"]
    assert case_id

    trail = client.get(f"/api/cases/{case_id}/audit", headers={"X-API-Key": ANALYST})
    assert trail.status_code == 200 and trail.json()[0]["mac"]
    assert client.get("/api/cases/nope/audit", headers={"X-API-Key": ANALYST}).status_code == 404

    assert client.get("/api/audit/verify", headers={"X-API-Key": ANALYST}).status_code == 403
    verified = client.get("/api/audit/verify", headers={"X-API-Key": REVIEWER})
    assert verified.status_code == 200 and verified.json()["ok"] is True
