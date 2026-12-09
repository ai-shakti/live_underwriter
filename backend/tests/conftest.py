"""Hermetic test configuration.

Tests must never read a developer's real ``.env`` (which may hold a live API
key) or call a real LLM. Demo mode (deterministic rule engine) is the default;
tests that need an LLM monkeypatch ``get_llm`` explicitly.
"""

from __future__ import annotations

import os
import tempfile

os.environ["LIVE_UNDERWRITER_ENV_FILE"] = os.devnull
os.environ["LLM_MODE"] = "demo"
for _var in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL", "LLM_ALLOW_REMOTE",
             "OLLAMA_BASE_URL", "OLLAMA_API_KEY", "OLLAMA_MODEL"):
    os.environ.pop(_var, None)
os.environ.setdefault("AUDIT_HMAC_KEY", "test-only-audit-key-0123456789abcdef0123")
os.environ["UNDERWRITING_DB_PATH"] = os.path.join(tempfile.mkdtemp(prefix="lu-tests-"), "underwriting.db")
