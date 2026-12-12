"""Calling-hours logic for Regulation F, evaluated in the *borrower's* local time.

12 CFR 1006.6(b)(1)(i): a collector may not communicate at a time that is
inconvenient to the consumer — presumed to be before 8:00 a.m. or after
9:00 p.m. **local time at the consumer's location**.

Design notes (conservative by construction):

* A state is mapped to **every** IANA zone it contains and the contact is only
  allowed when it falls inside the window in *all* of them (TX, FL, IN, KY, TN,
  ND, SD, NE, KS, OR, ID, MI, ... span two zones; AZ has no DST but the Navajo
  Nation observes it, so both Phoenix and Denver are checked).
* The state is only trusted when it appears as ``, XX 12345`` (state code
  followed by a ZIP). Bare two-letter matches ("IN", "OR", "ME", "OK") are
  ordinary English words and are ignored.
* Unknown location → both Eastern and Pacific must be inside the window (the
  conservative intersection of the continental US). Alaska and Hawaii are
  **not** covered by that fallback; supply a ZIP-anchored address for them.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

CALLING_HOURS_START = 8  # inclusive, local hour
CALLING_HOURS_END = 21  # exclusive, local hour (9 p.m.)

_ET, _CT, _MT, _PT = "America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles"

STATE_ZONES: dict[str, tuple[str, ...]] = {
    "AL": (_CT,), "AK": ("America/Anchorage", "America/Adak"), "AZ": ("America/Phoenix", _MT),
    "AR": (_CT,), "CA": (_PT,), "CO": (_MT,), "CT": (_ET,), "DE": (_ET,), "DC": (_ET,),
    "FL": (_ET, _CT), "GA": (_ET,), "HI": ("Pacific/Honolulu",), "ID": (_MT, _PT), "IL": (_CT,),
    "IN": (_ET, _CT), "IA": (_CT,), "KS": (_CT, _MT), "KY": (_ET, _CT), "LA": (_CT,),
    "ME": (_ET,), "MD": (_ET,), "MA": (_ET,), "MI": (_ET, _CT), "MN": (_CT,), "MS": (_CT,),
    "MO": (_CT,), "MT": (_MT,), "NE": (_CT, _MT), "NV": (_PT, _MT), "NH": (_ET,), "NJ": (_ET,),
    "NM": (_MT,), "NY": (_ET,), "NC": (_ET,), "ND": (_CT, _MT), "OH": (_ET,), "OK": (_CT,),
    "OR": (_PT, _MT), "PA": (_ET,), "RI": (_ET,), "SC": (_ET,), "SD": (_CT, _MT), "TN": (_ET, _CT),
    "TX": (_CT, _MT), "UT": (_MT,), "VT": (_ET,), "VA": (_ET,), "WA": (_PT,), "WV": (_ET,),
    "WI": (_CT,), "WY": (_MT,),
}  # fmt: skip

UNKNOWN_LOCATION_ZONES: tuple[str, ...] = (_ET, _PT)

_STATE_ZIP_RE = re.compile(r",\s*([A-Z]{2})\s+\d{5}(?:-\d{4})?\b")


def parse_state(*texts: str | None) -> str | None:
    """Return a US state code found as ``, XX 12345`` in any of ``texts``, else ``None``."""
    for text in texts:
        for match in _STATE_ZIP_RE.finditer(text or ""):
            if match.group(1) in STATE_ZONES:
                return match.group(1)
    return None


def parse_states(*texts: str | None) -> list[str]:
    """Every distinct state code found as ``, XX 12345`` (a borrower may mention a move)."""
    found: list[str] = []
    for text in texts:
        for match in _STATE_ZIP_RE.finditer(text or ""):
            code = match.group(1)
            if code in STATE_ZONES and code not in found:
                found.append(code)
    return found


def zones_for(state_code: str | None) -> tuple[str, ...]:
    return STATE_ZONES.get(state_code or "", UNKNOWN_LOCATION_ZONES)


def zones_for_states(codes: list[str]) -> tuple[str, ...]:
    """Union of the zones of every state mentioned (all must be inside the window); unknown -> ET+PT."""
    if not codes:
        return UNKNOWN_LOCATION_ZONES
    zones: list[str] = []
    for code in codes:
        for zone in STATE_ZONES[code]:
            if zone not in zones:
                zones.append(zone)
    return tuple(zones)


def parse_now(value: str | None) -> datetime:
    """Parse an injected ISO timestamp (UTC if naive), or return the real current time."""
    if not value:
        return datetime.now(timezone.utc)
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def violating_zones(now_utc: datetime, zones: tuple[str, ...]) -> list[str]:
    """Zones in which ``now_utc`` falls outside the 8 a.m.–9 p.m. window."""
    bad = []
    for zone in zones:
        hour = now_utc.astimezone(ZoneInfo(zone)).hour
        if not CALLING_HOURS_START <= hour < CALLING_HOURS_END:
            bad.append(zone)
    return bad
