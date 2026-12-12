"""Deterministic applicant-data extractor (demo mode / LLM fallback).

This is the rule-based twin of the LLM normalizer. It lets the whole pipeline
run with **no LLM, no API key and no network** — the zero-setup path for
first-time visitors, CI, and the safe fallback when a model is unreachable or
remote use has not been consented to.

It also provides :func:`ungrounded_fields`, a hallucination / prompt-injection
check applied to *every* extraction (LLM or rules): a value that does not
literally appear in the transcript cannot have come from the applicant.

All patterns are linear-time (no nested quantifiers) so hostile input cannot
trigger catastrophic backtracking.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from live_underwriter.state import ApplicantInfo

if TYPE_CHECKING:  # imported lazily at runtime: the collections package imports this module
    from live_underwriter.claims.state import ClaimInfo
    from live_underwriter.collections.state import BorrowerInfo

_NAME_WORD = r"[A-Z][A-Za-z'’-]{1,24}"
_NAME = rf"{_NAME_WORD}(?:\s+{_NAME_WORD}){{0,3}}"

_NAME_INTRO_RE = re.compile(rf"(?i:my name is|name is|this is|i am|i'm)\s+({_NAME})")
_NAME_BEFORE_POLICY_RE = re.compile(rf"({_NAME_WORD}(?:\s+{_NAME_WORD}){{1,3}})\s*,\s*(?i:policy)")
_POLICY_RE = re.compile(r"\b([A-Za-z]{2,5}-\d{3,8})\b")
_POLICY_LOOSE_RE = re.compile(r"(?i)\bpolicy\s*(?:number|no\.?|#)?\s*:?\s*(\d{3,8})\b")
_EMAIL_RE = re.compile(r"\b[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63}){1,4}\b")
_PHONE_RE = re.compile(r"(?<![\w-])\+?\d[\d\s().-]{7,18}\d(?![\w-])")
_DOB_RE = re.compile(
    r"(?i)(?:born|dob|date of birth)(?:\s+on|\s+is|:)?\s+"
    r"(\d{4}-\d{2}-\d{2}|\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|[A-Za-z]{3,9}\.?\s+\d{1,2},?\s+\d{4}|\d{1,2}\s+[A-Za-z]{3,9}\.?,?\s+\d{4})"
)
_OCCUPATION_RE = re.compile(
    r"(?i)(?:i work as|i'm an?|i am an?|work as an?|occupation is)\s+([a-z][a-z -]{2,40}?)(?=[,.;]|\s+(?:and|with|policy|born)\b|$)"
)

_MONEY = r"\$?\s*(\d[\d,]*(?:\.\d+)?)\s*(k|m|million|thousand)?\b"
_COVERAGE_RE = re.compile(rf"(?i)\bcoverage(?:\s+amount)?(?:\s+of|\s+is)?\s*:?\s*{_MONEY}")
_INCOME_RE = re.compile(rf"(?i)\b(?:annual\s+)?income(?:\s+of|\s+is)?\s*:?\s*{_MONEY}")

_LOAN_RE = re.compile(r"\b((?:LN|LOAN|ACC|AC)-\d{3,10})\b", re.IGNORECASE)
_LOAN_LOOSE_RE = re.compile(r"(?i)\bloan\s*(?:number|no\.?|#)?\s*:?\s*(\d{3,10})\b")
_BALANCE_RE = re.compile(rf"(?i)\b(?:outstanding\s+)?balance(?:\s+of|\s+is)?\s*:?\s*{_MONEY}")
_OWE_RE = re.compile(rf"(?i)\bowe\s+{_MONEY}")
_PAYMENT_RE = re.compile(rf"(?i)\b(?:monthly\s+)?payment(?:\s+of|\s+is)?\s*:?\s*{_MONEY}")

_DATE = r"(\d{4}-\d{2}-\d{2}|\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|[A-Za-z]{3,9}\.?\s+\d{1,2},?\s+\d{4}|\d{1,2}\s+[A-Za-z]{3,9}\.?,?\s+\d{4})"
_LOSS_DATE_RE = re.compile(rf"(?i)(?:date of loss|loss date|happened|occurred|took place)(?:\s+on|\s+is|:)?\s+{_DATE}")
_ON_DATE_RE = re.compile(rf"(?i)\bon\s+{_DATE}")
_CLAIM_AMT_RE = re.compile(
    rf"(?i)\b(?:claim(?:ing|ed)?(?:\s+amount)?|damages?|repairs?|loss|cost|estimate[d]?)"
    rf"(?:\s+(?:of|is|are|at|for|estimated at|to be|about|around))*\s*:?\s*{_MONEY}"
)
_LOSS_TYPES: list[tuple[str, tuple[str, ...]]] = [
    ("fire", ("fire", "burn", "smoke damage")),
    ("water", ("flood", "water damage", "burst pipe", "pipe burst", "pipe", "leak")),
    ("theft", ("stolen", "theft", "burglar", "robbery", "break-in", "break in")),
    ("storm", ("hail", "hurricane", "tornado", "storm", "wind damage")),
    ("auto", ("car ", "vehicle", "collision", "crash", "accident", "auto ")),
    ("medical", ("injur", "hospital", "medical")),
]

_MULTIPLIERS = {"k": 1_000.0, "thousand": 1_000.0, "m": 1_000_000.0, "million": 1_000_000.0}


def _money(match: re.Match[str] | None) -> float | None:
    if not match:
        return None
    try:
        value = float(match.group(1).replace(",", ""))
    except ValueError:
        return None
    value *= _MULTIPLIERS.get((match.group(2) or "").lower(), 1.0)
    return value if 0 < value < 1e12 else None


def extract_applicant(transcript: str) -> ApplicantInfo:
    """Extract applicant fields from ``transcript`` using patterns only."""
    text = transcript or ""

    name_match = _NAME_INTRO_RE.search(text) or _NAME_BEFORE_POLICY_RE.search(text)
    policy_match = _POLICY_RE.search(text)
    policy = policy_match.group(1).upper() if policy_match else None
    if policy is None:
        loose = _POLICY_LOOSE_RE.search(text)
        policy = loose.group(1) if loose else None

    email_match = _EMAIL_RE.search(text)
    phone_match = _PHONE_RE.search(text)
    dob_match = _DOB_RE.search(text)
    job_match = _OCCUPATION_RE.search(text)

    applicant = ApplicantInfo(
        full_name=name_match.group(1).strip() if name_match else None,
        date_of_birth=dob_match.group(1) if dob_match else None,
        email=email_match.group(0) if email_match else None,
        phone=phone_match.group(0).strip() if phone_match else None,
        policy_number=policy,
        coverage_amount=_money(_COVERAGE_RE.search(text)),
        annual_income=_money(_INCOME_RE.search(text)),
        occupation=job_match.group(1).strip() if job_match else None,
    )
    return applicant


def extract_borrower(transcript: str) -> BorrowerInfo:
    """Extract borrower fields (collections intake) using patterns only."""
    from live_underwriter.collections.state import BorrowerInfo

    base = extract_applicant(transcript)
    text = transcript or ""
    loan_match = _LOAN_RE.search(text)
    loan = loan_match.group(1).upper() if loan_match else None
    if loan is None:
        loose = _LOAN_LOOSE_RE.search(text)
        loan = loose.group(1) if loose else None
    balance = _money(_BALANCE_RE.search(text)) or _money(_OWE_RE.search(text))
    return BorrowerInfo(
        full_name=base.full_name,
        date_of_birth=base.date_of_birth,
        email=base.email,
        phone=base.phone,
        loan_number=loan,
        outstanding_balance=balance,
        monthly_payment=_money(_PAYMENT_RE.search(text)),
        occupation=base.occupation,
        annual_income=base.annual_income,
    )


def extract_claim(transcript: str) -> ClaimInfo:
    """Extract a first notice of loss using patterns only."""
    from live_underwriter.claims.state import ClaimInfo

    base = extract_applicant(transcript)
    text = transcript or ""
    lowered = text.lower() + " "
    loss_type = next((name for name, words in _LOSS_TYPES if any(w in lowered for w in words)), None)
    date_match = _LOSS_DATE_RE.search(text)
    loss_date = date_match.group(1) if date_match else None
    if loss_date is None:  # plain "on <date>", but never a date of birth ("born on ...")
        for m in _ON_DATE_RE.finditer(text):
            before = text[max(0, m.start() - 16) : m.start()].lower()
            if "born" not in before and "dob" not in before and "birth" not in before:
                loss_date = m.group(1)
                break
    return ClaimInfo(
        full_name=base.full_name,
        policy_number=base.policy_number,
        loss_type=loss_type or ("other" if text.strip() else None),
        loss_date=loss_date,
        claimed_amount=_money(_CLAIM_AMT_RE.search(text)),
    )


def ungrounded_claim_fields(claim: ClaimInfo, transcript: str) -> list[str]:
    """Grounding for claims: names, policy numbers, amounts and the loss year must be in the transcript."""
    shim = ApplicantInfo(full_name=claim.full_name, policy_number=claim.policy_number)
    bad = ungrounded_fields(shim, transcript)
    if claim.claimed_amount is not None and not any(abs(claim.claimed_amount - n) < 0.5 for n in _numbers_in(transcript)):
        bad.append("claimed_amount")
    if claim.loss_date and claim.loss_date[:4] not in transcript and claim.loss_date[-4:] not in transcript:
        bad.append("loss_date")
    return bad


def ungrounded_borrower_fields(borrower: BorrowerInfo, transcript: str) -> list[str]:
    """Same grounding rule as :func:`ungrounded_fields`, for the collections borrower."""
    shim = ApplicantInfo(
        full_name=borrower.full_name,
        email=borrower.email,
        phone=borrower.phone,
        occupation=borrower.occupation,
        annual_income=borrower.annual_income,
    )
    bad = ungrounded_fields(shim, transcript)
    lowered = transcript.lower()
    if borrower.loan_number and "".join(c for c in str(borrower.loan_number).lower() if c.isalnum()) not in "".join(
        c for c in lowered if c.isalnum()
    ):
        bad.append("loan_number")
    mentioned = _numbers_in(transcript)
    for field in ("outstanding_balance", "monthly_payment"):
        value = getattr(borrower, field)
        if value is not None and not any(abs(value - n) < 0.5 for n in mentioned):
            bad.append(field)
    return bad


def _digits(value: str) -> str:
    return re.sub(r"\D", "", value)


def _numbers_in(text: str) -> set[float]:
    """All numeric values mentioned in ``text`` (handles 1,000 / 500k / 1.2 million)."""
    found: set[float] = set()
    for m in re.finditer(r"(\d[\d,]*(?:\.\d+)?)\s*(k|m|million|thousand)?\b", text, re.IGNORECASE):
        try:
            value = float(m.group(1).replace(",", ""))
        except ValueError:
            continue
        found.add(value * _MULTIPLIERS.get((m.group(2) or "").lower(), 1.0))
    return found


def ungrounded_fields(applicant: ApplicantInfo, transcript: str) -> list[str]:
    """Return applicant fields whose value is not supported by ``transcript``.

    * names: every word must appear in the transcript (case-insensitive)
    * policy / email / occupation: must appear as a substring
    * phone: digit sequence must appear
    * money: the number must be mentioned (any common spelling)

    Date of birth is not checked here because it is reformatted to ISO by the
    DOB normalizer before this runs.
    """
    lowered = transcript.lower()
    bad: list[str] = []

    if applicant.full_name:
        words = re.findall(r"[a-z'’-]+", applicant.full_name.lower())
        if any(w not in lowered for w in words):
            bad.append("full_name")
    for field in ("policy_number", "email", "occupation"):
        value = getattr(applicant, field)
        if value and str(value).lower() not in lowered:
            bad.append(field)
    if applicant.phone and _digits(applicant.phone) not in _digits(transcript):
        bad.append("phone")

    mentioned = _numbers_in(transcript)
    for field in ("coverage_amount", "annual_income"):
        value = getattr(applicant, field)
        if value is not None and not any(abs(value - n) < 0.5 for n in mentioned):
            bad.append(field)
    return bad
