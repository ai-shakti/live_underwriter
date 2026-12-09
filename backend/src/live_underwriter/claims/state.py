"""Claims workflow state."""

from __future__ import annotations

from pydantic import BaseModel, Field

from live_underwriter.state import AuditEntry, PolicyRecord


class ClaimInfo(BaseModel):
    """Structured first-notice-of-loss data."""

    full_name: str | None = None
    policy_number: str | None = None
    loss_type: str | None = None  # fire | water | theft | storm | auto | medical | other
    loss_date: str | None = None  # YYYY-MM-DD
    claimed_amount: float | None = None


class ClaimsState(BaseModel):
    """Shared state across the claims workflow."""

    transcript: str = ""
    claim: ClaimInfo = Field(default_factory=ClaimInfo)
    policy: PolicyRecord | None = None
    stage: str = "intake"
    flags: list[str] = Field(default_factory=list)
    severity: str = "unknown"  # minor | moderate | major | unknown
    risk_score: float = 0.0
    decision: str | None = None  # fast_track | human_review (None = stopped at the policy gate)
    recommendation: str | None = None  # approve | investigate | deny | verify_policy
    recommended_settlement: float | None = None  # never above policy coverage
    now_utc: str | None = None  # injected clock (ISO 8601); None = real time
    audit_trail: list[AuditEntry] = Field(default_factory=list)
