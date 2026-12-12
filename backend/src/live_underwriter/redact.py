"""Best-effort pseudonymization of personal data before text reaches a REMOTE LLM.

Only active when the LLM mode is ``remote`` (see :mod:`live_underwriter.llm`);
with a local model or in demo mode nothing leaves the machine, so text is passed
through unchanged.

How it works
------------
1. Identifying values are found with patterns (SSN, email, phone, date of birth,
   street addresses, policy/loan numbers) plus names learned from the rule-based
   extractor and relationship phrases ("my wife Sarah", "Mr. Lee").
2. Each distinct value is replaced by an opaque, **random-per-request** token
   (``PII_1a2b3c4d``). Random tokens mean text in the transcript can never collide
   with a placeholder and corrupt the mapping back.
3. The model's JSON answer is mapped back by exact token only; anything the model
   invents stays unmapped and is then dropped by the grounding check.

Limits (documented in SECURITY.md): this is **best-effort, not a guarantee**.
A name the rules cannot recognise can still leak. As a safety net, the single LLM
choke point (``llm.get_llm``) refuses any remote call whose text still contains an
email, phone or SSN pattern.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Iterable
from typing import Any

from pydantic import BaseModel

from live_underwriter import llm as _llm
from live_underwriter.extractor import _DOB_RE  # reuse the DOB pattern

PROTECTION_NOTE = (
    "Personal values in the transcript were replaced by opaque tokens such as PII_1a2b3c4d. "
    "If a token is the value of a field, copy it verbatim. Never alter, split or guess tokens."
)

_TOKEN_RE = re.compile(r"PII_[0-9a-f]{8}")
_EMAIL_RE = re.compile(r"\b[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){1,4}\b")
_SSN_RE = re.compile(r"\b\d{3}[- ]\d{2}[- ]\d{4}\b")
_PHONE_RE = re.compile(r"(?<![\w-])\+?\d[\d\s().-]{7,18}\d(?![\w-])")
_STREET_RE = re.compile(
    r"\b\d{1,6}\s+(?:[A-Za-z0-9.'-]{1,25}\s+){1,4}"
    r"(?:St|Street|Ave|Avenue|Rd|Road|Blvd|Boulevard|Ln|Lane|Dr|Drive|Ct|Court|Way|Pl|Place|Pkwy|Hwy)\b\.?"
    r"(?:,?\s+[A-Za-z .]{2,30},?\s+[A-Z]{2}\s+\d{5}(?:-\d{4})?)?"
)
_CITY_STATE_ZIP_RE = re.compile(r"\b[A-Z][A-Za-z.]{1,20}(?:\s+[A-Z][A-Za-z.]{1,20}){0,2},\s*[A-Z]{2}\s+\d{5}(?:-\d{4})?\b")
_ID_RE = re.compile(r"\b[A-Za-z]{2,5}-\d{3,10}\b")
_RELATIVE_RE = re.compile(
    r"(?i:\b(?:my\s+)?(?:wife|husband|spouse|partner|son|daughter|mother|father|mom|dad|brother|sister|friend|"
    r"neighbou?r|boss|manager))\s+([A-Z][a-z]{1,24}(?:\s+[A-Z][a-z]{1,24})?)"
)
_TITLED_RE = re.compile(r"\b(?:Mr|Mrs|Ms|Miss|Dr|Prof)\.?\s+([A-Z][a-z]{1,24}(?:\s+[A-Z][a-z]{1,24})?)")


class Protected:
    """Outgoing text plus the mapping needed to restore the model's answer."""

    def __init__(self, text: str, mapping: dict[str, str], active: bool) -> None:
        self.text = text
        self.active = active
        self._token_to_value = mapping

    @property
    def system_note(self) -> str:
        """Extra instruction to append to the system prompt when tokens are in use."""
        return ("\n" + PROTECTION_NOTE) if self.active and self._token_to_value else ""

    def restore_text(self, value: str) -> str:
        if not self._token_to_value:
            return value
        return _TOKEN_RE.sub(lambda m: self._token_to_value.get(m.group(0), m.group(0)), value)

    def restore_value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.restore_text(value)
        if isinstance(value, list):
            return [self.restore_value(v) for v in value]
        if isinstance(value, dict):
            return {k: self.restore_value(v) for k, v in value.items()}
        return value

    def restore_model(self, model: BaseModel) -> None:
        """Restore tokens in every string field of ``model`` (in place)."""
        for name in type(model).model_fields:
            current = getattr(model, name)
            if isinstance(current, str):
                setattr(model, name, self.restore_text(current))


def _spans(pattern: re.Pattern[str], text: str, group: int = 0) -> list[tuple[int, int]]:
    return [m.span(group) for m in pattern.finditer(text) if m.group(group)]


def protect(text: str, names: Iterable[str | None] = (), identifiers: Iterable[str | None] = ()) -> Protected:
    """Pseudonymize ``text`` if (and only if) a remote LLM will see it."""
    if _llm.llm_mode() != "remote":
        return Protected(text, {}, active=False)

    spans: list[tuple[int, int]] = []
    for pattern in (_SSN_RE, _EMAIL_RE, _PHONE_RE, _STREET_RE, _CITY_STATE_ZIP_RE, _ID_RE):
        spans += _spans(pattern, text)
    spans += _spans(_DOB_RE, text, group=1)
    spans += _spans(_RELATIVE_RE, text, group=1)
    spans += _spans(_TITLED_RE, text, group=1)

    # Known names (full name and each name part) and identifiers, matched case-insensitively.
    literals: set[str] = set()
    for name in names:
        if name:
            literals.add(name)
            literals.update(part for part in re.findall(r"[A-Za-z'’-]{2,}", name))
    literals.update(i for i in identifiers if i)
    for literal in literals:
        for m in re.finditer(rf"(?<![\w]){re.escape(literal)}(?![\w])", text, re.IGNORECASE):
            spans.append(m.span())

    # Merge overlapping spans (longest wins) so one value never gets two tokens.
    spans.sort(key=lambda s: (s[0], -(s[1] - s[0])))
    merged: list[tuple[int, int]] = []
    for start, end in spans:
        if merged and start < merged[-1][1]:
            if end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
            continue
        merged.append((start, end))

    value_to_token: dict[str, str] = {}
    token_to_value: dict[str, str] = {}
    out: list[str] = []
    cursor = 0
    for start, end in merged:
        original = text[start:end]
        key = original.lower()
        token = value_to_token.get(key)
        if token is None:
            token = f"PII_{secrets.token_hex(4)}"
            while token in text or token in token_to_value:  # never collide with transcript text
                token = f"PII_{secrets.token_hex(4)}"
            value_to_token[key] = token
            token_to_value[token] = original
        out.append(text[cursor:start])
        out.append(token)
        cursor = end
    out.append(text[cursor:])
    return Protected("".join(out), token_to_value, active=True)
