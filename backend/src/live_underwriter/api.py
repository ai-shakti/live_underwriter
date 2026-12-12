"""FastAPI server exposing the underwriting agent team as a REST API.

Endpoints (all but ``/api/health`` require an API key when ``API_KEYS`` is set):
    GET  /api/health                      — liveness + LLM mode (public, minimal)
    GET  /api/samples                     — curated demo applicants
    POST /api/underwrite                  — run the full underwriting graph
    POST /api/claims                      — first notice of loss -> fast-track or human review
    POST /api/transcribe                  — speech-to-text for voice intake
    POST /api/documents/upload            — PDF -> text for document review
    GET  /api/reviews[/{id}]              — human-review queue
    POST /api/reviews/{id}/resolve        — approve/decline (``reviewer`` role)
    GET  /api/cases/{id}/audit            — persisted, tamper-evident audit trail
    GET  /api/audit/verify                — verify the audit chain (``reviewer`` role)
    GET  /api/policies/{number}           — policy lookup

Security controls live in :mod:`live_underwriter.security`; see ``SECURITY.md``.
"""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi import Path as PathParam
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from live_underwriter import security
from live_underwriter.audit import AuditLedger
from live_underwriter.claims import compile_claims_graph
from live_underwriter.claims.state import ClaimsState
from live_underwriter.db import UnderwritingDB, seed_database
from live_underwriter.graph import compile_graph
from live_underwriter.llm import describe_llm, llm_mode
from live_underwriter.logging_conf import get_logger, setup_logging
from live_underwriter.samples import get_samples
from live_underwriter.security import Principal
from live_underwriter.state import ApplicantInfo, PolicyRecord, RiskAssessment, UnderwritingState

logger = get_logger(__name__)

setup_logging()

VERSION = "0.3.0"
MAX_TRANSCRIPT_CHARS = 10_000
MAX_DOCUMENTS = 5
MAX_DOC_CHARS = 100_000
MAX_PDF_BYTES = 10 * 1024 * 1024
MAX_AUDIO_BYTES = 25 * 1024 * 1024
ALLOWED_AUDIO_EXTS = {".wav", ".mp3", ".m4a", ".webm", ".ogg", ".flac"}
_TRUE = {"1", "true", "yes", "on"}


@asynccontextmanager
async def lifespan(_: FastAPI):  # type: ignore[no-untyped-def]
    security.check_startup_security()
    logger.info("Live Underwriter %s starting | auth=%s | %s", VERSION,
                "api-keys" if security.auth_required() else "open(local)", describe_llm())
    yield


def _docs_enabled() -> bool:
    return os.getenv("ENABLE_DOCS", "").strip().lower() in _TRUE or not security.auth_required()


app = FastAPI(
    title="Live Underwriter API",
    description="AI underwriting analyst agent team — risk assessment, policy verification, decisioning.",
    version=VERSION,
    lifespan=lifespan,
    docs_url="/docs" if _docs_enabled() else None,
    redoc_url=None,
    openapi_url="/openapi.json" if _docs_enabled() else None,
)

# Only the configured front-end origins may call the API from a browser. We
# authenticate with a header (not cookies), so credentials are never shared.
_cors_origins = [
    o.strip()
    for o in os.getenv("CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173").split(",")
    if o.strip() and o.strip() != "*"
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["X-API-Key", "Authorization", "Content-Type"],
    max_age=600,
)
app.add_middleware(security.BodyLimitMiddleware)
app.add_middleware(security.SecurityHeadersMiddleware)


# ---- error handling: never leak internals -----------------------------------


@app.exception_handler(Exception)
async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
    logger.error("api: unhandled %s on %s %s", type(exc).__name__, request.method, request.url.path, exc_info=exc)
    return JSONResponse(status_code=500, content=security.error_payload(request))


@app.exception_handler(RequestValidationError)
async def _validation(request: Request, exc: RequestValidationError) -> JSONResponse:
    # Report where/what, but never echo the submitted values (they may be PII).
    errors = [{"loc": list(e.get("loc", [])), "msg": e.get("msg", "invalid")} for e in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": errors})


# ---- request / response models ----------------------------------------------


class DocumentIn(BaseModel):
    """A document supplied inline with an underwrite request."""

    model_config = ConfigDict(extra="ignore")

    filename: str = Field(default="document", max_length=255)
    content: str = Field(default="", max_length=MAX_DOC_CHARS)


class UnderwriteRequest(BaseModel):
    """Request body for the underwrite endpoint."""

    model_config = ConfigDict(extra="ignore")

    transcript: str = Field(max_length=MAX_TRANSCRIPT_CHARS)
    documents: list[DocumentIn] = Field(default_factory=list, max_length=MAX_DOCUMENTS)


class UnderwriteResponse(BaseModel):
    """Response body for the underwrite endpoint."""

    case_id: str = ""
    stage: str
    decision: str | None
    risk_score: float
    risk_level: str
    rationale: str
    flags: list[str]
    applicant: dict[str, Any]
    policy: dict[str, Any] | None
    audit_trail: list[dict[str, Any]]


class ClaimRequest(BaseModel):
    """Request body for the claims endpoint."""

    model_config = ConfigDict(extra="ignore")

    transcript: str = Field(max_length=MAX_TRANSCRIPT_CHARS)


class ClaimResponse(BaseModel):
    """Result of running a first notice of loss through the claims workflow."""

    case_id: str = ""
    stage: str
    decision: str | None  # fast_track | human_review | None (stopped at the policy gate)
    recommendation: str | None  # approve | investigate | deny | verify_policy
    severity: str
    risk_score: float
    recommended_settlement: float | None
    flags: list[str]
    claim: dict[str, Any]
    policy: dict[str, Any] | None
    audit_trail: list[dict[str, Any]]


class TranscribeResponse(BaseModel):
    """Response body for the transcribe endpoint."""

    transcript: str


class DocumentUploadResponse(BaseModel):
    """Response body for a document upload."""

    filename: str
    doc_type: str
    content: str
    char_count: int


class ReviewResponse(BaseModel):
    """Response body for a review record."""

    id: int
    applicant_name: str
    policy_number: str | None
    risk_score: float
    risk_level: str
    ai_decision: str
    rationale: str
    flags: list[str]
    status: str
    reviewer_note: str | None
    reviewed_by: str | None = None
    kind: str = "underwriting"  # underwriting | claims
    created_at: str
    reviewed_at: str | None


class ResolveReviewRequest(BaseModel):
    """Request body to approve/decline a review."""

    model_config = ConfigDict(extra="ignore")

    status: Literal["approved", "declined"]
    reviewer_note: str | None = Field(default=None, max_length=2000)


# ---- helpers ----------------------------------------------------------------

Authed = Annotated[Principal, Depends(security.authenticate)]
_LIGHT = [Depends(security.authenticate), Depends(security.rate_limit_default)]
_HEAVY = [Depends(security.authenticate), Depends(security.rate_limit_heavy)]


def _ensure_seeded() -> None:
    """Seed the DB if needed so policy lookups work."""
    db = UnderwritingDB()
    seed_database(db)
    db.close()


def _to_review_response(row: dict[str, Any]) -> ReviewResponse:
    """Convert a DB review row to a ReviewResponse."""
    flags = json.loads(row.get("flags") or "[]")
    return ReviewResponse(
        id=row["id"],
        applicant_name=row["applicant_name"],
        policy_number=row.get("policy_number"),
        risk_score=row["risk_score"],
        risk_level=row["risk_level"],
        ai_decision=row["ai_decision"],
        rationale=row["rationale"],
        flags=flags,
        status=row["status"],
        reviewer_note=row.get("reviewer_note"),
        reviewed_by=row.get("reviewed_by"),
        kind=row.get("kind") or "underwriting",
        created_at=row["created_at"],
        reviewed_at=row.get("reviewed_at"),
    )


def _read_limited(upload: UploadFile, limit: int) -> bytes:
    """Read an upload fully but refuse (413) as soon as it exceeds ``limit`` bytes."""
    data = bytearray()
    while chunk := upload.file.read(64 * 1024):
        data.extend(chunk)
        if len(data) > limit:
            raise HTTPException(status_code=413, detail=f"File too large (max {limit // (1024 * 1024)} MB)")
    return bytes(data)


def _looks_like_audio(head: bytes) -> bool:
    return (
        head.startswith((b"RIFF", b"OggS", b"fLaC", b"ID3", b"\x1a\x45\xdf\xa3"))
        or head[4:8] == b"ftyp"
        or (len(head) > 1 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0)  # raw MPEG audio
    )


def _write_temp(data: bytes, suffix: str) -> str:
    """Write ``data`` to a private temp file with a server-chosen name."""
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:  # mode 0600
        tmp.write(data)
        return tmp.name


# ---- routes -----------------------------------------------------------------


@app.get("/api/health")
def health() -> dict[str, Any]:
    """Liveness probe. Public and deliberately minimal (no secrets, no hosts)."""
    return {"status": "ok", "version": VERSION, "llm_mode": llm_mode(), "auth_required": security.auth_required()}


@app.get("/api/samples", dependencies=_LIGHT)
def samples() -> list[dict[str, Any]]:
    """Return curated sample applicants for testing the workflow."""
    return get_samples()


@app.post("/api/transcribe", response_model=TranscribeResponse, dependencies=_HEAVY)
def transcribe_audio(file: UploadFile = File(...)) -> TranscribeResponse:  # noqa: B008 - FastAPI injects the upload
    """Transcribe an uploaded audio file (live voice intake)."""
    suffix = Path(security.safe_filename(file.filename, "audio.wav")).suffix.lower()
    if suffix not in ALLOWED_AUDIO_EXTS:
        raise HTTPException(status_code=415, detail="Unsupported audio type")
    data = _read_limited(file, MAX_AUDIO_BYTES)
    if not _looks_like_audio(data[:16]):
        raise HTTPException(status_code=415, detail="File content is not recognised audio")
    logger.info("api: transcribe request (%d bytes)", len(data))
    try:
        from live_underwriter.tools.stt import transcribe
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    tmp_path = _write_temp(data, suffix)
    try:
        text = transcribe(tmp_path)
    except RuntimeError as exc:
        # Missing optional voice dependency (faster-whisper not installed).
        logger.error("api: transcription unavailable: %s", exc)
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        logger.error("api: transcription failed: %s", type(exc).__name__, exc_info=exc)
        raise HTTPException(status_code=500, detail="Transcription failed") from exc
    finally:
        Path(tmp_path).unlink(missing_ok=True)

    return TranscribeResponse(transcript=text[:MAX_TRANSCRIPT_CHARS])


@app.post("/api/documents/upload", response_model=DocumentUploadResponse, dependencies=_HEAVY)
def upload_document(file: UploadFile = File(...)) -> DocumentUploadResponse:  # noqa: B008 - FastAPI injects the upload
    """Upload a document (PDF) and extract its text for review."""
    filename = security.safe_filename(file.filename, "document.pdf")
    if Path(filename).suffix.lower() != ".pdf":
        raise HTTPException(status_code=415, detail="Only PDF documents are accepted")
    data = _read_limited(file, MAX_PDF_BYTES)
    if not data.startswith(b"%PDF-"):
        raise HTTPException(status_code=415, detail="File content is not a PDF")
    logger.info("api: document upload received (%d bytes)", len(data))

    tmp_path = _write_temp(data, ".pdf")
    try:
        from live_underwriter.tools.pdf import PDFTooLargeError, extract_pdf_text

        content = extract_pdf_text(tmp_path)
    except PDFTooLargeError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        logger.error("api: document extraction failed: %s", type(exc).__name__)
        raise HTTPException(status_code=422, detail="Could not read this PDF") from exc
    finally:
        Path(tmp_path).unlink(missing_ok=True)

    if not content.strip():
        raise HTTPException(status_code=422, detail="No text could be extracted from the document")

    return DocumentUploadResponse(
        filename=filename,
        doc_type="uploaded",
        content=content,
        char_count=len(content),
    )


@app.post("/api/underwrite", response_model=UnderwriteResponse, dependencies=_HEAVY)
def underwrite(req: UnderwriteRequest) -> UnderwriteResponse:
    """Run the underwriting graph on a transcript and return the result."""
    logger.info("api: underwrite request received (%d chars)", len(req.transcript))
    _ensure_seeded()

    # Build the state with any uploaded documents.
    from live_underwriter.state import UploadedDocument

    uploaded = [
        UploadedDocument(filename=security.safe_filename(d.filename, "document"), content=d.content)
        for d in req.documents
    ]
    app_graph = compile_graph()
    result = app_graph.invoke(
        UnderwritingState(transcript=req.transcript, uploaded_documents=uploaded)
    )

    risk = result.get("risk")
    applicant = result.get("applicant")
    policy = result.get("policy")

    # Human-in-the-loop: if the case is flagged or needs review, create a review.
    needs_review = (
        risk is not None
        and (risk.risk_level == "high" or risk.decision == "review" or len(risk.flags) > 0)
    )
    if needs_review:
        _create_review_for_result(applicant, policy, risk)

    # Persist the decision trail to the tamper-evident ledger.
    case_id = uuid.uuid4().hex
    trail = [e.model_dump() for e in result.get("audit_trail", [])]
    _persist_audit(case_id, trail)

    return UnderwriteResponse(
        case_id=case_id,
        stage=result.get("stage", "intake"),
        decision=result.get("decision"),
        risk_score=risk.risk_score if risk else 0.0,
        risk_level=risk.risk_level if risk else "low",
        rationale=risk.rationale if risk else "",
        flags=risk.flags if risk else [],
        applicant=applicant.model_dump() if applicant else {},
        policy=policy.model_dump() if policy else None,
        audit_trail=trail,
    )


@app.post("/api/claims", response_model=ClaimResponse, dependencies=_HEAVY)
def process_claim(req: ClaimRequest) -> ClaimResponse:
    """Run a first notice of loss through the claims workflow.

    Small, clean, covered claims are fast-tracked; everything else (including every
    recommended denial) goes to the human review queue. A claim is never auto-denied.
    """
    logger.info("api: claim received (%d chars)", len(req.transcript))
    _ensure_seeded()
    # LangGraph returns only the fields a node wrote (an early stop leaves some out),
    # so validate into the model to get its defaults back.
    result = ClaimsState.model_validate(compile_claims_graph().invoke(ClaimsState(transcript=req.transcript)))
    claim, policy = result.claim, result.policy
    trail = [e.model_dump() for e in result.audit_trail]
    case_id = uuid.uuid4().hex
    _persist_audit(case_id, trail)

    if result.decision == "human_review":
        db = UnderwritingDB()
        try:
            amount = f"${claim.claimed_amount:,.0f}" if claim.claimed_amount is not None else "unknown amount"
            score = result.risk_score
            db.create_review(
                {
                    "kind": "claims",
                    "applicant_name": claim.full_name or "Unknown",
                    "policy_number": policy.policy_number if policy else None,
                    "risk_score": score,
                    "risk_level": "high" if score >= 60 else "medium" if score >= 35 else "low",
                    "ai_decision": "review",
                    "rationale": f"Claim ({claim.loss_type}, {amount}): recommend {result.recommendation}",
                    "flags": json.dumps(result.flags),
                }
            )
        finally:
            db.close()

    return ClaimResponse(
        case_id=case_id,
        stage=result.stage,
        decision=result.decision,
        recommendation=result.recommendation,
        severity=result.severity,
        risk_score=result.risk_score,
        recommended_settlement=result.recommended_settlement,
        flags=result.flags,
        claim=claim.model_dump(),
        policy=policy.model_dump() if policy else None,
        audit_trail=trail,
    )


def _persist_audit(case_id: str, entries: list[dict[str, Any]]) -> None:
    ledger = AuditLedger()
    try:
        ledger.append(case_id, entries)
    finally:
        ledger.close()


def _create_review_for_result(
    applicant: ApplicantInfo | None,
    policy: PolicyRecord | None,
    risk: RiskAssessment | None,
) -> None:
    """Create a review record for a flagged/high-risk case."""
    if risk is None:
        logger.warning("api: cannot create review without a risk assessment")
        return

    db = UnderwritingDB()
    try:
        review_id = db.create_review(
            {
                "applicant_name": applicant.full_name if applicant and applicant.full_name else "Unknown",
                "policy_number": policy.policy_number if policy else None,
                "risk_score": risk.risk_score,
                "risk_level": risk.risk_level,
                "ai_decision": risk.decision,
                "rationale": risk.rationale,
                "flags": json.dumps(risk.flags),
            }
        )
        logger.info("api: created review #%s", review_id)
    finally:
        db.close()


@app.get("/api/reviews", response_model=list[ReviewResponse], dependencies=_LIGHT)
def list_reviews(
    pending_only: bool = False,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[ReviewResponse]:
    """List reviews, optionally only pending ones."""
    _ensure_seeded()
    db = UnderwritingDB()
    try:
        rows = db.get_pending_reviews() if pending_only else db.get_all_reviews()
        return [_to_review_response(r) for r in rows[:limit]]
    finally:
        db.close()


@app.get("/api/reviews/{review_id}", response_model=ReviewResponse, dependencies=_LIGHT)
def get_review(review_id: Annotated[int, PathParam(ge=1)]) -> ReviewResponse:
    """Get a single review by id."""
    _ensure_seeded()
    db = UnderwritingDB()
    try:
        row = db.get_review(review_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"Review {review_id} not found")
        return _to_review_response(row)
    finally:
        db.close()


@app.post("/api/reviews/{review_id}/resolve", response_model=ReviewResponse, dependencies=[Depends(security.rate_limit_default)])
def resolve_review(
    review_id: Annotated[int, PathParam(ge=1)],
    req: ResolveReviewRequest,
    principal: Annotated[Principal, Depends(security.require_reviewer)],
) -> ReviewResponse:
    """Approve or decline a pending review (human decision, reviewer role only)."""
    note = "".join(ch for ch in (req.reviewer_note or "") if ch == "\n" or ch >= " ").strip() or None
    _ensure_seeded()
    db = UnderwritingDB()
    try:
        updated = db.resolve_review(review_id, req.status, note, principal.name)
        if not updated:
            row = db.get_review(review_id)
            if row is None:
                raise HTTPException(status_code=404, detail=f"Review {review_id} not found")
            raise HTTPException(status_code=409, detail="Review already resolved")
        logger.info("api: review #%s %s by %s", review_id, req.status, principal.name)
        _persist_audit(
            f"review-{review_id}",
            [{"stage": "human_review", "detail": f"{req.status} by {principal.name}", "outcome": "ok",
              "note": note or ""}],
        )
        row = db.get_review(review_id)
        if row is None:
            raise HTTPException(status_code=500, detail="Review disappeared after resolve")
        return _to_review_response(row)
    finally:
        db.close()


@app.get("/api/cases/{case_id}/audit", dependencies=_LIGHT)
def case_audit(case_id: Annotated[str, PathParam(pattern=r"^[A-Za-z0-9-]{1,64}$")]) -> list[dict[str, Any]]:
    """Return the persisted, MAC-chained audit trail for one case."""
    ledger = AuditLedger()
    try:
        trail = ledger.trail(case_id)
    finally:
        ledger.close()
    if not trail:
        raise HTTPException(status_code=404, detail="Case not found")
    return trail


@app.get("/api/audit/verify", dependencies=[Depends(security.require_reviewer), Depends(security.rate_limit_default)])
def verify_audit() -> dict[str, Any]:
    """Recompute the whole audit chain; reports the first tampered row, if any."""
    ledger = AuditLedger()
    try:
        return ledger.verify()
    finally:
        ledger.close()


@app.get("/api/policies/{policy_number}", dependencies=_LIGHT)
def get_policy(
    policy_number: Annotated[str, PathParam(pattern=r"^[A-Za-z0-9-]{1,20}$")],
) -> dict[str, Any]:
    """Look up a policy record by number."""
    _ensure_seeded()
    db = UnderwritingDB()
    row = db.get_policy(policy_number)
    db.close()
    if row is None:
        raise HTTPException(status_code=404, detail="Policy not found")
    return row
