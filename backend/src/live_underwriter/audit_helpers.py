"""Workflow-agnostic audit helpers (collections and claims use these).

The underwriting agents use ``agents._helpers.append_audit`` which is tied to
the underwriting state; this module builds the same :class:`AuditEntry` for any
state so every workflow records *why* something happened.
"""

from __future__ import annotations

from typing import Any

from live_underwriter.state import AuditEntry


def make_entry(
    stage: str,
    detail: str,
    outcome: str = "ok",
    confidence: float = 0.0,
    snapshot: dict[str, Any] | None = None,
) -> AuditEntry:
    """Create an audit entry. Keep ``snapshot`` free of direct identifiers."""
    return AuditEntry(
        stage=stage,
        detail=detail,
        outcome=outcome,
        confidence=confidence,
        input_snapshot=snapshot or {"stage": stage},
    )


def appended(trail: list[Any], entry: AuditEntry) -> list[Any]:
    """Return a new trail with ``entry`` appended (LangGraph merges by replacement)."""
    return [*trail, entry]
