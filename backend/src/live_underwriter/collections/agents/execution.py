"""Execution agent — execute the contact plan via dialer/SMS/email."""

from __future__ import annotations

from typing import Any

from live_underwriter.audit_helpers import appended, make_entry
from live_underwriter.collections.state import CollectionsState, ContactLogEntry
from live_underwriter.logging_conf import get_logger

logger = get_logger(__name__)


def execution_node(state: CollectionsState) -> dict[str, Any]:
    """Execute the contact plan and log the outcome (or defer it under a compliance block)."""
    logger.info("collections: executing contact plan")
    arrangement = state.arrangement

    if state.compliance_blocks:
        # Invariant: no completed contact is ever logged while a block is present.
        entry = ContactLogEntry(
            channel="system",
            status="blocked",
            notes="Contact deferred: " + "; ".join(state.compliance_blocks),
        )
        audit = make_entry(
            "execution",
            f"contact deferred ({len(state.compliance_blocks)} compliance block(s))",
            "warn",
            confidence=0.95,
        )
        logger.warning("collections: contact deferred by compliance")
        return {
            "decision": "contact_deferred",
            "contact_history": [*state.contact_history, entry],
            "stage": "execution",
            "audit_trail": appended(state.audit_trail, audit),
        }

    entry = ContactLogEntry(
        channel="system",
        status="completed",
        notes=f"Arrangement proposed: {arrangement.arrangement_type if arrangement else 'standard'}",
    )
    decision = "arrangement_proposed" if arrangement else "standard_outreach"
    logger.info("collections: decision=%s", decision)
    audit = make_entry("execution", f"decision={decision}", "ok", confidence=0.9)
    return {
        "decision": decision,
        "contact_history": [*state.contact_history, entry],
        "stage": "execution",
        "audit_trail": appended(state.audit_trail, audit),
    }
