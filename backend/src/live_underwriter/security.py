"""Security controls for the HTTP API.

Everything security-relevant that is not business logic lives here so it can be
reviewed in one place (see ``SECURITY.md`` for the threat model):

* **Authentication & roles** — API keys (``API_KEYS``) mapped to a named
  principal with a role: ``analyst`` (run underwriting, read) or ``reviewer``
  (everything an analyst can do, plus approve/decline flagged cases). Keys are
  compared in constant time and never logged.
* **Fail closed** — with no keys configured the server only starts when bound to
  loopback, or when ``ALLOW_UNAUTHENTICATED=true`` is set explicitly.
* **Rate limiting** — per-principal / per-IP sliding window.
* **Body-size limits** — enforced while streaming, so a client cannot exhaust
  memory by lying about (or omitting) ``Content-Length``.
* **Security headers**, **request IDs**, **sanitised errors**.
* **PII-masking log filter**.
"""

from __future__ import annotations

import hmac
import logging
import os
import re
import secrets
import threading
import time
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Any

from fastapi import HTTPException, Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger(__name__)

ROLES = ("analyst", "reviewer")
MIN_KEY_LENGTH = 16
_TRUE = {"1", "true", "yes", "on"}


# --------------------------------------------------------------------------
# Authentication
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Principal:
    """The authenticated caller."""

    name: str
    role: str

    @property
    def can_review(self) -> bool:
        return self.role == "reviewer"


LOCAL_DEV = Principal(name="local-dev", role="reviewer")


def parse_api_keys(raw: str) -> list[tuple[str, str, str]]:
    """Parse ``API_KEYS="name:role:key,name2:role2:key2"`` into tuples.

    Raises ``ValueError`` for malformed entries, unknown roles or weak keys so a
    typo can never silently downgrade security.
    """
    entries: list[tuple[str, str, str]] = []
    for item in filter(None, (part.strip() for part in raw.split(","))):
        parts = item.split(":", 2)
        if len(parts) != 3:
            raise ValueError("API_KEYS entries must look like name:role:key")
        name, role, key = (p.strip() for p in parts)
        if not re.fullmatch(r"[A-Za-z0-9_.@-]{1,64}", name):
            raise ValueError("API key principal names may only use letters, digits and _.@-")
        if role not in ROLES:
            raise ValueError(f"unknown role {role!r}; expected one of {ROLES}")
        if len(key) < MIN_KEY_LENGTH:
            raise ValueError(f"API key for {name!r} is shorter than {MIN_KEY_LENGTH} characters")
        entries.append((name, role, key))
    return entries


def configured_keys() -> list[tuple[str, str, str]]:
    return parse_api_keys(os.getenv("API_KEYS", ""))


def auth_required() -> bool:
    """True when API keys are configured (so every request must carry one)."""
    return bool(configured_keys())


def allow_unauthenticated() -> bool:
    return os.getenv("ALLOW_UNAUTHENTICATED", "").strip().lower() in _TRUE


def check_startup_security(host: str | None = None) -> None:
    """Refuse to run insecurely. Called by the server entry point and app lifespan.

    ``host`` is the interface the server binds to. The supported entry point
    (``live-underwriter-api``) records it in ``LU_BIND_HOST`` so the app's own
    lifespan check can see it; a server started any other way (e.g. a bare
    ``uvicorn --host 0.0.0.0``) has no recorded host and therefore fails closed.
    With no API keys, loopback binding or ``ALLOW_UNAUTHENTICATED=true`` is required.
    """
    configured_keys()  # validates format/strength, raises ValueError if bad
    if auth_required():
        return
    host = host or os.getenv("LU_BIND_HOST")
    loopback = host in {"127.0.0.1", "localhost", "::1"}
    if loopback:
        logger.warning("No API_KEYS set: open mode, reachable from this machine only.")
        return
    if allow_unauthenticated():
        logger.warning(
            "SECURITY WARNING: running WITHOUT authentication (ALLOW_UNAUTHENTICATED=true). "
            "Anyone who can reach this port can read and approve cases."
        )
        return
    raise SystemExit(
        "Refusing to start: no API_KEYS configured and the server is not bound to loopback. "
        "Set API_KEYS (name:role:key,...) or, for an isolated demo only, ALLOW_UNAUTHENTICATED=true."
    )


def _extract_key(request: Request) -> str | None:
    header = request.headers.get("x-api-key")
    if header:
        return header.strip()
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return None


def authenticate(request: Request) -> Principal:
    """FastAPI dependency: resolve the caller or raise 401."""
    keys = configured_keys()
    if not keys:
        request.state.principal = LOCAL_DEV
        return LOCAL_DEV

    supplied = _extract_key(request) or ""
    match: Principal | None = None
    # Compare against EVERY key (no early exit) so timing doesn't reveal which
    # keys exist or how much of a key matched.
    for name, role, key in keys:
        if hmac.compare_digest(supplied.encode(), key.encode()):
            match = Principal(name=name, role=role)
    if match is None:
        logger.warning("auth: rejected request to %s", request.url.path)
        ip = request.client.host if request.client else "unknown"
        wait = limiter.check(f"authfail:{ip}", _int_env("AUTH_FAIL_PER_MIN", 10))
        if wait is not None:  # brute-force throttle
            raise HTTPException(
                status_code=429, detail="Too many failed attempts", headers={"Retry-After": str(wait)}
            )
        raise HTTPException(
            status_code=401,
            detail="Missing or invalid API key",
            headers={"WWW-Authenticate": 'ApiKey realm="live-underwriter"'},
        )
    request.state.principal = match
    return match


def require_reviewer(request: Request) -> Principal:
    """FastAPI dependency: caller must hold the ``reviewer`` role."""
    principal = authenticate(request)
    if not principal.can_review:
        raise HTTPException(status_code=403, detail="Reviewer role required")
    return principal


def generate_api_key() -> str:
    """Create a strong random key (used by ``scripts/gen_api_key.py`` and docs)."""
    return secrets.token_urlsafe(32)


# --------------------------------------------------------------------------
# Rate limiting
# --------------------------------------------------------------------------


class RateLimiter:
    """Thread-safe in-memory sliding-window limiter."""

    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, bucket: str, limit: int, window: float = 60.0) -> int | None:
        """Record a hit. Returns ``None`` if allowed, else seconds to wait."""
        now = time.monotonic()
        with self._lock:
            hits = self._hits[bucket]
            while hits and now - hits[0] > window:
                hits.popleft()
            if len(hits) >= limit:
                return max(1, int(window - (now - hits[0])) + 1)
            hits.append(now)
            if len(self._hits) > 10_000:  # bound memory under key/IP churn
                for key in [k for k, v in self._hits.items() if not v][:5_000]:
                    self._hits.pop(key, None)
        return None

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


limiter = RateLimiter()


def _int_env(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, str(default))))
    except ValueError:
        return default


def rate_limit(request: Request, cost_class: str = "default") -> None:
    """Dependency helper enforcing per-caller limits (raises 429)."""
    principal = getattr(request.state, "principal", None)
    who = principal.name if principal and auth_required() else (request.client.host if request.client else "unknown")
    limit = _int_env("RATE_LIMIT_HEAVY_PER_MIN", 20) if cost_class == "heavy" else _int_env("RATE_LIMIT_PER_MIN", 120)
    wait = limiter.check(f"{cost_class}:{who}", limit)
    if wait is not None:
        raise HTTPException(
            status_code=429, detail="Rate limit exceeded", headers={"Retry-After": str(wait)}
        )


def rate_limit_default(request: Request) -> None:
    rate_limit(request, "default")


def rate_limit_heavy(request: Request) -> None:
    rate_limit(request, "heavy")


# --------------------------------------------------------------------------
# ASGI middleware
# --------------------------------------------------------------------------

JSON_BODY_LIMIT = 1024 * 1024
UPLOAD_BODY_LIMIT = 26 * 1024 * 1024  # audio uploads; PDFs are capped lower in the handler
_UPLOAD_PATHS = ("/api/documents/upload", "/api/transcribe")


class BodyLimitMiddleware:
    """Reject oversized request bodies while streaming (413)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = UPLOAD_BODY_LIMIT if scope["path"] in _UPLOAD_PATHS else JSON_BODY_LIMIT
        declared = dict(scope["headers"]).get(b"content-length")
        if declared and declared.isdigit() and int(declared) > limit:
            await self._reject(send)
            return

        received = 0
        too_big = False

        async def limited_receive() -> Message:
            nonlocal received, too_big
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    too_big = True
                    return {"type": "http.request", "body": b"", "more_body": False}
            return message

        responded = False

        async def guarded_send(message: Message) -> None:
            nonlocal responded
            if too_big and not responded:
                responded = True
                await self._reject(send)
                return
            if not responded:
                await send(message)

        await self.app(scope, limited_receive, guarded_send)

    @staticmethod
    async def _reject(send: Send) -> None:
        body = b'{"detail":"Request body too large"}'
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
            }
        )
        await send({"type": "http.response.body", "body": body})


class SecurityHeadersMiddleware:
    """Attach security headers and a request id to every response."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        request_id = uuid.uuid4().hex[:16]
        scope.setdefault("state", {})["request_id"] = request_id
        path = scope.get("path", "")
        is_docs = path.startswith(("/docs", "/redoc", "/openapi"))

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                extra = {
                    b"x-request-id": request_id.encode(),
                    b"x-content-type-options": b"nosniff",
                    b"x-frame-options": b"DENY",
                    b"referrer-policy": b"no-referrer",
                    b"permissions-policy": b"camera=(), geolocation=(), payment=()",
                    b"cross-origin-resource-policy": b"same-site",
                }
                if not is_docs:
                    extra[b"content-security-policy"] = b"default-src 'none'; frame-ancestors 'none'"
                    extra[b"cache-control"] = b"no-store"
                present = {k.lower() for k, _ in headers}
                headers.extend((k, v) for k, v in extra.items() if k not in present)
                message["headers"] = headers
            await send(message)

        await self.app(scope, receive, send_with_headers)


# --------------------------------------------------------------------------
# Input hygiene
# --------------------------------------------------------------------------

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


def safe_filename(name: str | None, default: str = "upload") -> str:
    """Return a display-safe base name (no paths, control chars; length-capped)."""
    base = (name or default).replace("\\", "/").rsplit("/", 1)[-1]
    base = _CTRL_RE.sub("", base).strip().strip(".")
    base = re.sub(r"[^\w.\- ()]", "_", base)
    return (base or default)[:120]


# --------------------------------------------------------------------------
# PII-masking log filter
# --------------------------------------------------------------------------

_PII_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\b[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){1,4}\b"), "[email]"),
    (re.compile(r"\b\d{3}-\d{2}-\d{4}\b"), "[ssn]"),
    (re.compile(r"(?<![\w-])\+?\d[\d\s().-]{7,18}\d(?![\w-])"), "[phone]"),
]


def mask_pii(text: str) -> str:
    """Mask emails, SSN-shaped and phone-shaped values in ``text``."""
    for pattern, repl in _PII_PATTERNS:
        text = pattern.sub(repl, text)
    return text


class PIIMaskingFilter(logging.Filter):
    """Logging filter that masks personal data before it reaches any handler."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            record.msg = mask_pii(record.getMessage())
            record.args = None
        except Exception:  # noqa: BLE001, S110 - never let logging crash the app
            pass
        return True


def error_payload(request: Request, detail: str = "Internal server error") -> dict[str, Any]:
    return {"detail": detail, "request_id": getattr(request.state, "request_id", None)}
