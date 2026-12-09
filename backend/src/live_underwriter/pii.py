"""Shared PII patterns (used for log masking, the remote-LLM guard and redaction)."""

from __future__ import annotations

import re

PII_PATTERNS: list[tuple[str, re.Pattern[str], str]] = [
    ("email", re.compile(r"\b[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){1,4}\b"), "[email]"),
    ("ssn", re.compile(r"\b\d{3}[- ]\d{2}[- ]\d{4}\b"), "[ssn]"),
    ("phone", re.compile(r"(?<![\w-])\+?\d[\d\s().-]{7,18}\d(?![\w-])"), "[phone]"),
]


def mask_pii(text: str) -> str:
    """Mask emails, SSN-shaped and phone-shaped values in ``text``."""
    for _, pattern, repl in PII_PATTERNS:
        text = pattern.sub(repl, text)
    return text


def find_pii(text: str) -> list[str]:
    """Kinds of PII (``email``/``ssn``/``phone``) detected in ``text``."""
    return [kind for kind, pattern, _ in PII_PATTERNS if pattern.search(text)]
