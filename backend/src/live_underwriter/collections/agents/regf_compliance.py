"""Reg F / SCRA compliance agent for collections.

Every flag is typed:

* **block** — the contact must not happen now. The workflow still computes an
  arrangement, but ``execution`` defers the contact (it never logs a completed
  contact while a block is present).
* **info** — recorded, does not stop contact (e.g. SCRA rate-cap notice).

What is implemented (and what is not):

* Calling hours: 12 CFR 1006.6(b)(1)(i), evaluated in the borrower's local time
  (:mod:`live_underwriter.collections.compliance_time`).
* Phone-frequency presumption: 12 CFR 1006.14(b)(2) — more than 7 calls in 7
  consecutive days is presumed harassing. **Not implemented:** the "no call
  within 7 days after a telephone conversation" prong (needs conversation
  outcomes).
* Per-channel weekly caps below are **house policy** (configurable), not law.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from live_underwriter.audit_helpers import appended, make_entry
from live_underwriter.collections import compliance_time as ct
from live_underwriter.collections.state import CollectionsState
from live_underwriter.logging_conf import get_logger

logger = get_logger(__name__)

# House policy: maximum contacts per channel per rolling 7 days (not regulatory).
HOUSE_MAX_CONTACTS_PER_WEEK = {"phone": 3, "sms": 3, "email": 2, "mail": 1}
# Regulation F presumption of harassment: > 7 phone calls in 7 consecutive days.
REGF_MAX_PHONE_CALLS_PER_7_DAYS = 7

# SCRA interest rate cap (6% during active duty)
_SCRA_RATE_CAP = 6.0
_MILITARY_KEYWORDS = ("military", "army", "navy", "air force", "marines", "coast guard", "national guard")


def _recent_counts(state: CollectionsState, now: datetime) -> dict[str, int]:
    """Count contacts per channel in the 7 days before ``now`` (failed/blocked ones don't count)."""
    cutoff = now - timedelta(days=7)
    counts: dict[str, int] = {}
    for entry in state.contact_history:
        if entry.status not in ("completed", "pending"):
            continue
        try:
            when = ct.parse_now(entry.timestamp)
        except ValueError:
            when = now  # unparseable timestamp: count it (fail conservative)
        if when >= cutoff:
            counts[entry.channel] = counts.get(entry.channel, 0) + 1
    return counts


def regf_compliance_node(state: CollectionsState) -> dict[str, Any]:
    """Run Reg F and SCRA compliance checks."""
    logger.info("collections: running compliance checks")
    now = ct.parse_now(state.now_utc)
    blocks: list[str] = []
    info: list[str] = []

    # 1. Contact frequency (rolling 7 days)
    for channel, count in _recent_counts(state, now).items():
        if channel == "phone" and count >= REGF_MAX_PHONE_CALLS_PER_7_DAYS:
            blocks.append(
                f"Reg F 12 CFR 1006.14(b)(2): {count} phone calls in 7 days "
                f"(presumed harassing above {REGF_MAX_PHONE_CALLS_PER_7_DAYS})"
            )
        limit = HOUSE_MAX_CONTACTS_PER_WEEK.get(channel)
        if limit is not None and count >= limit:
            blocks.append(f"House policy: {channel} contact limit reached ({count}/{limit} per 7 days)")

    # 2. Calling hours in the borrower's LOCAL time (all zones the location spans)
    codes = ct.parse_states(state.borrower.address, state.transcript)
    zones = ct.zones_for_states(codes)
    bad = ct.violating_zones(now, zones)
    location = "/".join(codes) if codes else "unknown location (checked Eastern and Pacific)"
    if bad:
        blocks.append(
            f"Reg F 12 CFR 1006.6(b)(1)(i): outside 8:00-21:00 local time for {location} "
            f"({', '.join(z.split('/')[-1] for z in bad)})"
        )

    # 3. SCRA (simplified — would check the DMDC database in production)
    if state.borrower.occupation and any(kw in state.borrower.occupation.lower() for kw in _MILITARY_KEYWORDS):
        info.append(f"SCRA: rate cap of {_SCRA_RATE_CAP}% applies")
        if state.loan and state.loan.interest_rate > _SCRA_RATE_CAP:
            info.append(f"SCRA: current rate {state.loan.interest_rate}% exceeds {_SCRA_RATE_CAP}% cap")

    flags = [*blocks, *info]
    if flags:
        logger.warning("collections: %d compliance flag(s) (%d blocking)", len(flags), len(blocks))
    detail = "no compliance concerns" if not flags else "; ".join(flags)
    entry = make_entry(
        "regf_compliance",
        detail,
        "warn" if blocks else "ok",
        confidence=0.95,
        snapshot={"location": location, "blocking": len(blocks), "info": len(info), "evaluated_at": now.isoformat()},
    )
    return {
        "compliance_flags": flags,
        "compliance_blocks": blocks,
        "stage": "compliance",
        "audit_trail": appended(state.audit_trail, entry),
    }
