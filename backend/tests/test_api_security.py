"""Security tests for the HTTP API: auth, roles, limits, uploads, headers, logging."""

from __future__ import annotations

import logging

import pytest
from fastapi.testclient import TestClient

from live_underwriter import security
from live_underwriter.api import app
from live_underwriter.db import UnderwritingDB

ANALYST = "analyst-key-0123456789abcdef"
REVIEWER = "reviewer-key-0123456789abcdef"
KEYS = f"ann:analyst:{ANALYST},rita:reviewer:{REVIEWER}"

client = TestClient(app)


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> None:
    security.limiter.reset()
    monkeypatch.setenv("API_KEYS", KEYS)


def hdr(key: str) -> dict[str, str]:
    return {"X-API-Key": key}


# ---- authentication ---------------------------------------------------------


def test_health_is_public_and_minimal() -> None:
    body = client.get("/api/health").json()
    assert set(body) == {"status", "version", "llm_mode", "auth_required"}
    assert body["auth_required"] is True


@pytest.mark.parametrize(
    "method,path",
    [
        ("get", "/api/samples"),
        ("get", "/api/reviews"),
        ("get", "/api/reviews/1"),
        ("get", "/api/policies/POL-1001"),
        ("post", "/api/underwrite"),
        ("post", "/api/reviews/1/resolve"),
        ("post", "/api/documents/upload"),
        ("post", "/api/transcribe"),
    ],
)
def test_every_data_route_requires_a_key(method: str, path: str) -> None:
    resp = getattr(client, method)(path)
    assert resp.status_code == 401
    assert "WWW-Authenticate" in resp.headers


def test_wrong_and_partial_keys_rejected() -> None:
    assert client.get("/api/samples", headers=hdr("nope")).status_code == 401
    assert client.get("/api/samples", headers=hdr(ANALYST[:-1])).status_code == 401
    assert client.get("/api/samples", headers=hdr(ANALYST + "x")).status_code == 401


def test_valid_keys_and_bearer_scheme() -> None:
    assert client.get("/api/samples", headers=hdr(ANALYST)).status_code == 200
    assert client.get("/api/samples", headers={"Authorization": f"Bearer {REVIEWER}"}).status_code == 200


def test_failed_auth_is_throttled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUTH_FAIL_PER_MIN", "3")
    codes = [client.get("/api/samples", headers=hdr("bad")).status_code for _ in range(5)]
    assert codes[:3] == [401, 401, 401]
    assert 429 in codes[3:]


# ---- roles / human-in-the-loop integrity -----------------------------------


def _make_review() -> int:
    db = UnderwritingDB()
    try:
        return db.create_review(
            {
                "applicant_name": "Test Person",
                "policy_number": "POL-1",
                "risk_score": 70.0,
                "risk_level": "high",
                "ai_decision": "review",
                "rationale": "t",
                "flags": "[]",
            }
        )
    finally:
        db.close()


def test_analyst_cannot_resolve_reviews() -> None:
    rid = _make_review()
    resp = client.post(f"/api/reviews/{rid}/resolve", json={"status": "approved"}, headers=hdr(ANALYST))
    assert resp.status_code == 403


def test_reviewer_resolution_records_identity() -> None:
    rid = _make_review()
    resp = client.post(
        f"/api/reviews/{rid}/resolve",
        json={"status": "declined", "reviewer_note": "bad docs\x00"},
        headers=hdr(REVIEWER),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["reviewed_by"] == "rita"
    assert body["reviewer_note"] == "bad docs"
    # Cannot be resolved twice (no silent overwrite of a human decision).
    again = client.post(f"/api/reviews/{rid}/resolve", json={"status": "approved"}, headers=hdr(REVIEWER))
    assert again.status_code == 409


# ---- configuration safety ---------------------------------------------------


def test_weak_or_malformed_keys_are_rejected() -> None:
    with pytest.raises(ValueError):
        security.parse_api_keys("bob:reviewer:short")
    with pytest.raises(ValueError):
        security.parse_api_keys("bob:admin:" + "x" * 20)
    with pytest.raises(ValueError):
        security.parse_api_keys("just-a-key")


def test_startup_fails_closed_without_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("API_KEYS")
    monkeypatch.delenv("ALLOW_UNAUTHENTICATED", raising=False)
    monkeypatch.delenv("LU_BIND_HOST", raising=False)
    security.check_startup_security("127.0.0.1")  # loopback: fine
    with pytest.raises(SystemExit):
        security.check_startup_security("0.0.0.0")
    monkeypatch.setenv("ALLOW_UNAUTHENTICATED", "true")
    security.check_startup_security("0.0.0.0")


# ---- limits -----------------------------------------------------------------


def test_rate_limit_returns_429(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RATE_LIMIT_PER_MIN", "3")
    codes = [client.get("/api/samples", headers=hdr(ANALYST)).status_code for _ in range(5)]
    assert codes[:3] == [200, 200, 200]
    assert codes[3] == 429


def test_oversized_json_body_is_413() -> None:
    resp = client.post(
        "/api/underwrite",
        content=b'{"transcript": "' + b"a" * (security.JSON_BODY_LIMIT + 10) + b'"}',
        headers={**hdr(ANALYST), "Content-Type": "application/json"},
    )
    assert resp.status_code == 413


def test_oversized_transcript_is_422_and_input_not_echoed() -> None:
    secret = "SSN 123-45-6789 " + "x" * 11_000
    resp = client.post("/api/underwrite", json={"transcript": secret}, headers=hdr(ANALYST))
    assert resp.status_code == 422
    assert "123-45-6789" not in resp.text


def test_too_many_documents_rejected() -> None:
    docs = [{"filename": f"d{i}.pdf", "content": "x"} for i in range(6)]
    resp = client.post("/api/underwrite", json={"transcript": "hi", "documents": docs}, headers=hdr(ANALYST))
    assert resp.status_code == 422


# ---- uploads ----------------------------------------------------------------


def test_upload_rejects_non_pdf_extension_and_content() -> None:
    bad_ext = client.post("/api/documents/upload", files={"file": ("a.exe", b"%PDF-1.4", "application/pdf")}, headers=hdr(ANALYST))
    assert bad_ext.status_code == 415
    bad_magic = client.post("/api/documents/upload", files={"file": ("a.pdf", b"MZ\x90\x00 not a pdf", "application/pdf")}, headers=hdr(ANALYST))
    assert bad_magic.status_code == 415


def test_upload_size_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("live_underwriter.api.MAX_PDF_BYTES", 1024)
    resp = client.post("/api/documents/upload", files={"file": ("a.pdf", b"%PDF-" + b"0" * 4096, "application/pdf")}, headers=hdr(ANALYST))
    assert resp.status_code == 413


def test_upload_filename_is_sanitised(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("live_underwriter.tools.pdf.extract_pdf_text", lambda p: "text")
    resp = client.post(
        "/api/documents/upload",
        files={"file": ("../../etc/<script>x.pdf", b"%PDF-1.4 hi", "application/pdf")},
        headers=hdr(ANALYST),
    )
    assert resp.status_code == 200
    name = resp.json()["filename"]
    assert "/" not in name and "<" not in name and ".." not in name


def test_audio_upload_checks_type_and_magic() -> None:
    assert client.post("/api/transcribe", files={"file": ("a.txt", b"RIFFxxxx", "text/plain")}, headers=hdr(ANALYST)).status_code == 415
    assert client.post("/api/transcribe", files={"file": ("a.wav", b"not audio at all", "audio/wav")}, headers=hdr(ANALYST)).status_code == 415


def test_safe_filename() -> None:
    assert security.safe_filename("C:\\Users\\x\\evil.pdf") == "evil.pdf"
    assert security.safe_filename("a\x00b\nc.pdf") == "abc.pdf"
    assert security.safe_filename(None, "d") == "d"
    assert len(security.safe_filename("a" * 500)) <= 120


# ---- headers, CORS, errors --------------------------------------------------


def test_security_headers_present() -> None:
    resp = client.get("/api/health")
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["x-frame-options"] == "DENY"
    assert resp.headers["cache-control"] == "no-store"
    assert "default-src 'none'" in resp.headers["content-security-policy"]
    assert resp.headers["x-request-id"]


def test_cors_blocks_unknown_origins() -> None:
    evil = client.get("/api/health", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in evil.headers
    ok = client.get("/api/health", headers={"Origin": "http://localhost:5173"})
    assert ok.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert "access-control-allow-credentials" not in ok.headers


def test_unhandled_errors_do_not_leak_internals(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a, **k):
        raise RuntimeError("secret-path /Users/x/.env sk-12345")

    monkeypatch.setattr("live_underwriter.api.compile_graph", boom)
    safe_client = TestClient(app, raise_server_exceptions=False)
    resp = safe_client.post("/api/underwrite", json={"transcript": "hi"}, headers=hdr(ANALYST))
    assert resp.status_code == 500
    assert "secret-path" not in resp.text and "sk-12345" not in resp.text
    assert resp.json()["request_id"]


def test_policy_path_is_validated() -> None:
    assert client.get("/api/policies/..%2F..%2Fetc", headers=hdr(ANALYST)).status_code in (404, 422)
    assert client.get("/api/policies/POL-1001'%20OR%201=1", headers=hdr(ANALYST)).status_code == 422


# ---- logging ----------------------------------------------------------------


def test_pii_is_masked_in_logs(caplog: pytest.LogCaptureFixture) -> None:
    assert security.mask_pii("mail jane@example.com ssn 123-45-6789 call +1 (555) 123-4567") == (
        "mail [email] ssn [ssn] call [phone]"
    )
    flt = security.PIIMaskingFilter()
    rec = logging.LogRecord("x", logging.INFO, "f", 1, "email %s", ("jane@example.com",), None)
    flt.filter(rec)
    assert "jane@example.com" not in rec.getMessage()


# ---- real lifespan (regression: bind host must reach the app's own startup check) -----


def _run_lifespan() -> None:
    import asyncio

    from live_underwriter.api import lifespan

    async def _enter() -> None:
        async with lifespan(app):
            pass

    asyncio.run(_enter())


def test_lifespan_refuses_unknown_host_without_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("API_KEYS")
    monkeypatch.delenv("ALLOW_UNAUTHENTICATED", raising=False)
    monkeypatch.delenv("LU_BIND_HOST", raising=False)
    with pytest.raises(SystemExit):
        _run_lifespan()


def test_lifespan_allows_loopback_entrypoint_without_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("API_KEYS")
    monkeypatch.setenv("LU_BIND_HOST", "127.0.0.1")
    with TestClient(app) as c:
        assert c.get("/api/health").json()["auth_required"] is False


def test_lifespan_refuses_loopback_claim_on_public_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("API_KEYS")
    monkeypatch.delenv("ALLOW_UNAUTHENTICATED", raising=False)
    monkeypatch.setenv("LU_BIND_HOST", "0.0.0.0")
    with pytest.raises(SystemExit):
        _run_lifespan()
