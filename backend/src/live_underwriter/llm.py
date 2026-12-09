"""LLM wiring — any OpenAI-compatible endpoint, local-first and consent-gated.

Design goals (see ``SECURITY.md``):

* **Local by default.** With no configuration the app talks to a local Ollama
  server, so applicant data never leaves the machine.
* **Remote is opt-in.** Pointing ``LLM_BASE_URL`` at a hosted provider sends
  applicant transcripts (personal data) to a third party, so it is refused
  unless ``LLM_ALLOW_REMOTE=true`` is set explicitly. Without that consent the
  app degrades to *demo mode* (a deterministic rule-based engine) instead of
  silently leaking data.
* **Visible mode.** :func:`llm_mode` reports ``local`` | ``remote`` | ``demo``
  and is surfaced through ``GET /api/health`` and the startup log.

Environment variables (see ``backend/.env.example``). The legacy ``OLLAMA_*``
names are still honoured as a fallback so existing setups keep working:

    LLM_MODE          auto (default) | demo   — ``demo`` forces rule-based mode
    LLM_BASE_URL      default http://localhost:11434/v1   (fallback OLLAMA_BASE_URL)
    LLM_API_KEY       default "ollama"                    (fallback OLLAMA_API_KEY)
    LLM_MODEL         default qwen2.5                     (fallback OLLAMA_MODEL)
    LLM_ALLOW_REMOTE  must be "true" to use a non-local endpoint
    LLM_TIMEOUT       request timeout in seconds, default 30
"""

from __future__ import annotations

import ipaddress
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from dotenv import load_dotenv
from langchain_openai import ChatOpenAI
from pydantic import SecretStr

from live_underwriter import pii
from live_underwriter.logging_conf import get_logger

logger = get_logger(__name__)

# Load .env from the backend directory (project root of the Python package).
# ``LIVE_UNDERWRITER_ENV_FILE`` lets tests/containers point somewhere else
# (or at /dev/null) so a developer's real secrets are never picked up.
_BACKEND_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(os.getenv("LIVE_UNDERWRITER_ENV_FILE") or (_BACKEND_ROOT / ".env"))

DEFAULT_BASE_URL = "http://localhost:11434/v1"
DEFAULT_API_KEY = "ollama"
DEFAULT_MODEL = "qwen2.5"
DEFAULT_TIMEOUT = 30.0

_TRUE = {"1", "true", "yes", "on"}


class LLMUnavailableError(RuntimeError):
    """Raised when no LLM may (or can) be used — callers fall back to rules."""


def _env(*names: str, default: str = "") -> str:
    """Return the first non-empty environment variable among ``names``."""
    for name in names:
        value = os.getenv(name)
        if value:
            return value
    return default


def llm_settings() -> dict[str, str]:
    """Resolve LLM settings from the environment (with defaults)."""
    settings = {
        "base_url": _env("LLM_BASE_URL", "OLLAMA_BASE_URL", default=DEFAULT_BASE_URL),
        "api_key": _env("LLM_API_KEY", "OLLAMA_API_KEY", default=DEFAULT_API_KEY),
        "model": _env("LLM_MODEL", "OLLAMA_MODEL", default=DEFAULT_MODEL),
    }
    # Never log the API key.
    logger.debug("LLM settings resolved: model=%s", settings["model"])
    return settings


def is_local_endpoint(base_url: str) -> bool:
    """True when ``base_url`` points at this machine or a private network.

    Loopback, RFC1918/link-local addresses, ``*.local``, ``host.docker.internal``
    and single-label hostnames (a docker-compose service such as ``ollama``)
    count as local. Anything else is treated as a third-party service.
    """
    host = (urlparse(base_url).hostname or "").lower()
    if not host:
        return False
    if host in {"localhost", "host.docker.internal"} or host.endswith(".local"):
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return "." not in host  # single-label name -> internal service
    return addr.is_loopback or addr.is_private or addr.is_link_local


def remote_allowed() -> bool:
    """Whether the operator explicitly consented to sending data off-machine."""
    return os.getenv("LLM_ALLOW_REMOTE", "").strip().lower() in _TRUE


def _forced_demo() -> bool:
    return os.getenv("LLM_MODE", "auto").strip().lower() == "demo"


def llm_mode() -> str:
    """Return the active mode: ``local``, ``remote`` or ``demo``.

    ``demo`` means no LLM will be called: either forced with ``LLM_MODE=demo``
    or because a remote endpoint is configured without ``LLM_ALLOW_REMOTE``.
    """
    if _forced_demo():
        return "demo"
    if is_local_endpoint(llm_settings()["base_url"]):
        return "local"
    return "remote" if remote_allowed() else "demo"


def describe_llm() -> str:
    """One-line, secret-free description of the active LLM configuration."""
    mode = llm_mode()
    model = llm_settings()["model"]
    if mode == "remote":
        return (
            f"REMOTE LLM ENABLED (model={model}): applicant transcripts are sent to a "
            "third-party service because LLM_ALLOW_REMOTE=true"
        )
    if mode == "demo":
        why = (
            "LLM_MODE=demo"
            if _forced_demo()
            else "a remote endpoint is configured but LLM_ALLOW_REMOTE is not 'true'"
        )
        return f"DEMO MODE: deterministic rule-based engine, no LLM calls ({why})"
    return f"local LLM (model={model}); no data leaves this machine"


class PIIBlockedError(RuntimeError):
    """A remote LLM call was refused because the text still contained raw PII."""


class _GuardedLLM:
    """Wraps the real client. In ``remote`` mode it refuses to send raw PII.

    This is the single choke point for every remote call: callers are expected to
    pseudonymize first (``redact.protect``); if one forgets, an email, phone or SSN
    pattern still cannot leave the machine.
    """

    def __init__(self, inner: ChatOpenAI) -> None:
        self._inner = inner

    def invoke(self, messages: Any, *args: Any, **kwargs: Any) -> Any:
        if llm_mode() == "remote":
            for message in messages:
                kinds = pii.find_pii(str(getattr(message, "content", message)))
                if kinds:
                    logger.error("llm: remote call blocked, outgoing text still contained %s", kinds)
                    raise PIIBlockedError(f"refusing to send raw PII ({', '.join(kinds)}) to a remote LLM")
        return self._inner.invoke(messages, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        # Deliberately NOT delegating: stream/batch/ainvoke/with_structured_output would
        # reach the model without the PII check. Add a guarded method here if one is needed.
        raise AttributeError(
            f"{name!r} is not available on the guarded LLM client; only invoke() is guarded and exposed"
        )


def get_llm(**overrides: str) -> Any:
    """Build a guarded client, or raise :class:`LLMUnavailableError` in demo mode."""
    mode = llm_mode()
    if mode == "demo":
        raise LLMUnavailableError(describe_llm())
    settings = llm_settings()
    settings.update(overrides)
    timeout = float(os.getenv("LLM_TIMEOUT", str(DEFAULT_TIMEOUT)))
    llm = ChatOpenAI(
        base_url=settings["base_url"],
        api_key=SecretStr(settings["api_key"]),
        model=settings["model"],
        temperature=0.0,  # deterministic output for structured extraction
        timeout=timeout,
        max_retries=1,
    )
    logger.info("LLM ready: model=%s mode=%s", settings["model"], mode)
    return _GuardedLLM(llm)
