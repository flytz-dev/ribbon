"""Local REST API and static front end for RIBBON.

A worker thread runs blocking OCR and publishes page events to a bounded queue.
The SSE endpoint consumes those events. Start with uvicorn api.main:app --reload."""

import io
import json
import queue
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from datetime import datetime
import traceback

import pandas as pd
from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from api import auth
from api import bi
from core import storage, engine, profiles, reports

app = FastAPI(
    title="RIBBON API",
    version="1.1.0",
    description=(
        "RIBBON (Reconhecimento Inteligente de Boletos Baseado em OCR Numérico) verifies "
        "financial payment slips by comparing OCR registration codes and amounts against "
        "a reference PDF."
    ),
)

# The front end is served from this same origin, so no CORS policy is configured:
# a permissive one would let other sites use a signed-in user's session cookie.
app.include_router(auth.router)
app.include_router(bi.router)

storage.create_schema()

# Live audits are held in memory; older reports are read from SQLite.
AUDITS: dict[str, dict] = {}

_SENTINEL = object()

# Bound queues and retained audits to release large image payloads after use.
MAX_QUEUE_SIZE = 8           # events awaiting browser consumption
CONSUMER_TIMEOUT_SECONDS = 60         # full queue timeout before abandoning the audit
AUDIT_TTL_SECONDS = 60 * 60  # expire finished audits after one hour
MAX_AUDITS = 20               # maximum retained audits, excluding running jobs
PAUSE_LIMIT_SECONDS = 30 * 60  # a paused audit left alone this long is abandoned

# Annotated slip images of the latest audits, held only in this process's memory so that
# reopening an audit or reloading the page still shows them. They are never written to the
# database or to disk and are lost when the server stops. Oldest audits are dropped first.
MAX_IMAGE_AUDITS = 3
MAX_IMAGE_PAGES = 300
SLIP_IMAGES: OrderedDict = OrderedDict()  # job_id -> {"owner", "pages": {page: live-only fields}}
_IMAGES_LOCK = threading.Lock()


class AuditCreated(BaseModel):
    job_id: str
    message: str


class AuditHistoryEntry(BaseModel):
    job_id: str
    created_at: str
    status: str
    total_pages: int | None
    processed_pages: int
    matched: int
    mismatched: int
    dpi: int | None = None
    duration_seconds: float | None = None
    profile: str | None = None
    payment_slips_file: str | None = None


class AuditSummary(BaseModel):
    job_id: str
    status: str
    processed_pages: int
    total_pages: int | None
    matched: int
    mismatched: int
    created_at: str
    dpi: int | None = None
    duration_seconds: float | None = None
    profile: str | None = None
    payment_slips_file: str | None = None


class ReviewRequest(BaseModel):
    verdict: str | None


class CorrectionRequest(BaseModel):
    code: str | None = None
    amount: str | None = None


class MissingSlip(BaseModel):
    line: int
    code: str | None
    amount: str | None


class ResolutionMetrics(BaseModel):
    dpi: int | None
    audits: int
    pages: int
    timed_pages: int
    avg_render_ms: float | None
    avg_ocr_ms: float | None
    wall_seconds_per_page: float | None
    consensus_pages: int
    matched: int
    flagged: int
    document_discrepancies: int
    ocr_errors: int
    pending_review: int
    avg_code_confidence: float | None
    avg_amount_confidence: float | None


def _persist(operation, *args) -> None:
    """Log SQLite failures without interrupting live verification or CSV export."""
    try:
        operation(*args)
    except sqlite3.Error as e:
        print(f"[history] failed in {operation.__name__}: {e}")


def _drain_queue(event_queue: queue.Queue) -> None:
    """Release pending events and their annotated images."""
    while True:
        try:
            event_queue.get_nowait()
        except queue.Empty:
            return


def _publish_shutdown(event_queue: queue.Queue, item) -> None:
    """Publish a shutdown marker without blocking when the queue is full."""
    try:
        event_queue.put_nowait(item)
    except queue.Full:
        _drain_queue(event_queue)
        event_queue.put_nowait(item)


def _purge_old_audits() -> None:
    """Expire completed audits by age or count, preserving all running audits."""
    now = time.monotonic()
    finished_audits = sorted(
        (data["started_at"], job_id)
        for job_id, data in AUDITS.items()
        if data["status"] != "processing"
    )

    excess = max(0, len(AUDITS) - MAX_AUDITS)
    discard = {job_id for _started_at, job_id in finished_audits[:excess]}
    discard.update(job_id for start, job_id in finished_audits if now - start > AUDIT_TTL_SECONDS)

    for job_id in discard:
        AUDITS.pop(job_id, None)


def _running_event() -> threading.Event:
    """Set while the audit may read pages; cleared while it is paused."""
    event = threading.Event()
    event.set()
    return event


def _remember_image(job_id: str, owner, event: dict) -> None:
    """Keep a page's annotated image in memory, within the audit and page limits."""
    if not event.get("image"):
        return
    with _IMAGES_LOCK:
        entry = SLIP_IMAGES.setdefault(job_id, {"owner": owner, "pages": {}})
        entry["pages"][event["page"]] = {
            key: event.get(key) for key in ("image", "strategy", "code_found", "amount_found")
        }
        while len(SLIP_IMAGES) > 1 and (
            len(SLIP_IMAGES) > MAX_IMAGE_AUDITS
            or sum(len(item["pages"]) for item in SLIP_IMAGES.values()) > MAX_IMAGE_PAGES
        ):
            oldest = next(iter(SLIP_IMAGES))
            if oldest == job_id:
                break
            del SLIP_IMAGES[oldest]


def _execute_audit(job_id: str, payment_slips_path: str, reference_path: str, dpi: int, temp_directory: str,
                   profile=None):
    """Run verification in a worker thread and publish per-page events."""
    audit = AUDITS[job_id]
    audit.setdefault("resume", _running_event())
    audit.setdefault("paused_seconds", 0.0)
    event_queue = audit["event_queue"]
    try:
        for event in engine.stream_audit(payment_slips_path, reference_path, dpi=dpi, profile=profile):
            if event["type"] == "page":
                audit["report"].append(event["row"])
                if event["row"]["Overall Status"] == "OK":
                    audit["matched"] += 1
                elif event["row"]["Overall Status"] == "ERROR":
                    audit["mismatched"] += 1

                _persist(storage.save_page, job_id, event["row"])
                _remember_image(job_id, audit.get("owner"), event)
            elif event["type"] == "start":
                audit["total_pages"] = event["total_pages"]
                _persist(storage.update_status, job_id, "processing", event["total_pages"])
            elif event["type"] == "end":
                audit["missing"] = event.get("missing", [])
                # Time spent paused is not reading time.
                if event.get("elapsed_seconds") is not None:
                    event["elapsed_seconds"] = round(max(0.0, event["elapsed_seconds"] - audit["paused_seconds"]), 2)
                audit["duration_seconds"] = event.get("elapsed_seconds")
                _persist(storage.finish_audit, job_id, audit["duration_seconds"], audit["missing"])
                # Publish the final event before closing the stream.
                audit["status"] = "completed"
                _publish_shutdown(event_queue, event)
                break # the final event has already been published

            try:
                # Publish start and page events with a consumer timeout.
                if event["type"] != "end":
                    event_queue.put(event, timeout=CONSUMER_TIMEOUT_SECONDS)
            except queue.Full:
                audit["status"] = "abandoned"
                _drain_queue(event_queue)
                return

            # A paused audit stops asking for pages; the pages already being read finish first.
            if not audit["resume"].is_set():
                paused_at = time.monotonic()
                if not audit["resume"].wait(PAUSE_LIMIT_SECONDS):
                    audit["status"] = "abandoned"
                    _drain_queue(event_queue)
                    return
                audit["paused_seconds"] += time.monotonic() - paused_at

        # Mark normal generator completion as completed.
        audit["status"] = "completed"
    except Exception as e:
        audit["status"] = "error"
        print("Critical error during audit execution:")
        traceback.print_exc()
        _publish_shutdown(event_queue, {"type": "error", "message": f"{type(e).__name__}: {e}"})
    finally:
        # Persist the final state and release the queue consumer and temporary files.
        _persist(storage.update_status, job_id, audit["status"])
        _publish_shutdown(event_queue, _SENTINEL)
        shutil.rmtree(temp_directory, ignore_errors=True)


def _live_audit(job_id: str, username: str) -> dict | None:
    """Return the in-memory audit when it belongs to this user."""
    audit = AUDITS.get(job_id)
    if audit and audit.get("owner") in (None, username):
        return audit
    return None


def _stored_summary(job_id: str, username: str) -> dict:
    """Return the stored audit summary, hiding other users' audits as not found."""
    record = storage.load_summary(job_id)
    if not record or record.get("owner") not in (None, username):
        raise HTTPException(status_code=404, detail="Audit not found.")
    return record


def _require_audit(job_id: str, username: str) -> dict | None:
    """Return the live audit, or None after confirming that a stored one is accessible."""
    audit = _live_audit(job_id, username)
    if audit is None:
        if job_id in AUDITS:
            raise HTTPException(status_code=404, detail="Audit not found.")
        _stored_summary(job_id, username)
    return audit


@app.post("/api/v1/audits", response_model=AuditCreated, tags=["Audit"])
async def create_audit(
    payment_slips: UploadFile = File(..., description="PDF containing scanned payment slips."),
    reference: UploadFile = File(..., description="Reference PDF containing the master list."),
    dpi: int = Query(500, ge=100, le=600, description="Rendering resolution in dots per inch."),
    profile: str = Query(profiles.DEFAULT_PROFILE_ID, description="Document profile id (see /api/v1/profiles)."),
    username: str = Depends(auth.current_user),
):
    """Upload both PDFs and start a background audit.

    Returns a job ID immediately. Reference and page counts arrive in the first
    stream event, avoiding a redundant reference-PDF read in this request."""
    for file in (payment_slips, reference):
        if not (file.filename or "").lower().endswith(".pdf"):
            raise HTTPException(status_code=400, detail=f"'{file.filename}' is not a PDF.")
    try:
        document_profile = profiles.get_profile(profile)
    except KeyError:
        raise HTTPException(status_code=400, detail="Unknown document profile.")

    temp_directory = tempfile.mkdtemp(prefix="ribbon_")
    payment_slips_path = f"{temp_directory}/payment_slips.pdf"
    reference_path = f"{temp_directory}/reference.pdf"

    for file, destination in ((payment_slips, payment_slips_path), (reference, reference_path)):
        with open(destination, "wb") as output:
            shutil.copyfileobj(file.file, output)

    _purge_old_audits()

    job_id = uuid.uuid4().hex[:12]
    AUDITS[job_id] = {
        "event_queue": queue.Queue(maxsize=MAX_QUEUE_SIZE),
        "report": [],
        "missing": [],
        "status": "processing",
        "total_pages": None,
        "matched": 0,
        "mismatched": 0,
        "dpi": dpi,
        "profile": document_profile.id,
        "payment_slips_file": payment_slips.filename,
        "duration_seconds": None,
        "owner": username,
        "resume": _running_event(),
        "paused_seconds": 0.0,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        # Use a monotonic clock for age calculations.
        "started_at": time.monotonic(),
    }
    _persist(
        storage.register_audit,
        job_id, AUDITS[job_id]["created_at"], dpi, payment_slips.filename, reference.filename, username,
        document_profile.id,
    )

    threading.Thread(
        target=_execute_audit,
        args=(job_id, payment_slips_path, reference_path, dpi, temp_directory, document_profile),
        daemon=True,
    ).start()

    return AuditCreated(job_id=job_id, message="Audit started. Follow the events endpoint.")


@app.get("/api/v1/profiles", tags=["Profiles"])
def list_profiles(username: str = Depends(auth.current_user)):
    """Document profiles: how the code and amount are found on each model of slip and master list."""
    return [profile.summary() for profile in profiles.load_profiles().values()]


class SuggestionRequest(BaseModel):
    name: str = ""
    code_example: str


def _build(definition):
    """Validate a profile definition sent by the setup assistant."""
    try:
        return profiles.build_profile(definition)
    except profiles.ProfileError as e:
        raise HTTPException(status_code=400, detail=str(e))


def _definition_form(raw: str):
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="The profile definition is not valid JSON.")


def _save_upload(upload: UploadFile, directory: str, name: str) -> str:
    if not (upload.filename or "").lower().endswith(".pdf"):
        raise HTTPException(status_code=400, detail=f"'{upload.filename}' is not a PDF.")
    path = f"{directory}/{name}"
    with open(path, "wb") as output:
        shutil.copyfileobj(upload.file, output)
    return path


@app.post("/api/v1/profiles/suggest", tags=["Profiles"])
def suggest_profile(body: SuggestionRequest, username: str = Depends(auth.current_user)):
    """Build a starting profile definition from one code as printed in the master list."""
    try:
        return profiles.suggest_definition(body.name, body.code_example)
    except profiles.ProfileError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/v1/profiles/reference-preview", tags=["Profiles"])
def preview_reference(
    reference: UploadFile = File(..., description="A master-list PDF."),
    definition: str = Form(..., description="Profile definition as JSON."),
    username: str = Depends(auth.current_user),
):
    """Read a master list with a draft profile and return what it finds."""
    profile = _build(_definition_form(definition))
    directory = tempfile.mkdtemp(prefix="ribbon_profile_")
    try:
        path = _save_upload(reference, directory, "reference.pdf")
        # A scanned PDF (such as the slips) has no extractable text: say so instead of "nothing found".
        try:
            pages = engine.pypdf.PdfReader(path).pages
            text_pages = sum(bool((page.extract_text() or "").strip()) for page in pages)
            page_count = len(pages)
        except Exception:
            raise HTTPException(status_code=400, detail="Could not read the PDF.")
        entries = engine.extract_reference_list(path, profile)
    finally:
        shutil.rmtree(directory, ignore_errors=True)
    complete = [entry for entry in entries if entry["amount"] != "N/A" and entry["code"] != "N/A"]
    return {"count": len(entries), "complete": len(complete), "entries": entries[:200],
            "pages": page_count, "text_pages": text_pages}


@app.post("/api/v1/profiles/slip-preview", tags=["Profiles"])
def preview_slip(
    payment_slips: UploadFile = File(..., description="A PDF with at least one slip of this model."),
    definition: str = Form(..., description="Profile definition as JSON."),
    page: int = Form(1, ge=1),
    dpi: int = Form(200, ge=100, le=600),
    username: str = Depends(auth.current_user),
):
    """Render one slip page and read it with a draft profile, running all eight strategies."""
    profile = _build(_definition_form(definition))
    directory = tempfile.mkdtemp(prefix="ribbon_profile_")
    try:
        path = _save_upload(payment_slips, directory, "payment_slips.pdf")
        try:
            pages = engine.pdf2image.convert_from_path(
                path, dpi=dpi, first_page=page, last_page=page, **engine._poppler_kwargs()
            )
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Could not render the PDF: {e}")
        if not pages:
            raise HTTPException(status_code=400, detail="Page not found.")
        image = pages[0].convert("L")
        reading = engine.read_page(image, lambda _code, _amount: False, profile)
        plain = engine.generate_annotated_image(image, {})["image"]
        annotated = engine.generate_annotated_image(image, reading)
    finally:
        shutil.rmtree(directory, ignore_errors=True)
    return {
        "page_image": plain,
        "annotated_image": annotated["image"],
        "code": reading.get("code"),
        "amount": reading.get("amount"),
        "code_votes": reading.get("code_votes"),
        "amount_votes": reading.get("amount_votes"),
        "strategies_run": reading.get("strategies_run"),
        "code_confidence": reading.get("code_conf"),
        "amount_confidence": reading.get("amount_conf"),
    }


@app.get("/api/v1/profiles/{profile_id}", tags=["Profiles"])
def get_profile_definition(profile_id: str, username: str = Depends(auth.current_user)):
    try:
        return profiles.load_definition(profile_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Unknown document profile.")


@app.post("/api/v1/profiles", status_code=201, tags=["Profiles"])
def save_profile(definition: dict, username: str = Depends(auth.current_user)):
    """Save a profile definition as profiles/<id>.json, replacing one with the same id."""
    try:
        return profiles.save_profile(definition).summary()
    except profiles.ProfileError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.delete("/api/v1/profiles/{profile_id}", status_code=204, tags=["Profiles"])
def delete_profile(profile_id: str, username: str = Depends(auth.current_user)):
    try:
        profiles.delete_profile(profile_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Unknown document profile.")
    except profiles.ProfileError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/v1/audits", response_model=list[AuditHistoryEntry], tags=["Audit"])
def list_audits(limit: int = 50, username: str = Depends(auth.current_user)):
    """List the user's stored audits from newest to oldest, plus unowned legacy audits."""
    return [AuditHistoryEntry(**record) for record in storage.list_audits(limit, owner=username)]


@app.get("/api/v1/audits/{job_id}/events", tags=["Audit"])
def stream_audit_events(job_id: str, username: str = Depends(auth.current_user)):
    """Stream JSON events with type start, page, error, or end over SSE."""
    audit = _live_audit(job_id, username)
    if not audit:
        raise HTTPException(status_code=404, detail="Audit not found.")

    def generate_events():
        while True:
            event = audit["event_queue"].get()
            if event is _SENTINEL:
                break
            yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        generate_events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/v1/audits/{job_id}", response_model=AuditSummary, tags=["Audit"])
def get_audit(job_id: str, username: str = Depends(auth.current_user)):
    """Return live progress, falling back to persisted history after expiration."""
    audit = _require_audit(job_id, username)
    if audit:
        return AuditSummary(
            job_id=job_id,
            status=audit["status"],
            processed_pages=len(audit["report"]),
            total_pages=audit["total_pages"],
            matched=audit["matched"],
            mismatched=audit["mismatched"],
            created_at=audit["created_at"],
            dpi=audit.get("dpi"),
            duration_seconds=audit.get("duration_seconds"),
            profile=audit.get("profile"),
            payment_slips_file=audit.get("payment_slips_file"),
        )
    return AuditSummary(**_stored_summary(job_id, username))


@app.get("/api/v1/audits/{job_id}/pages", tags=["Audit"])
def list_pages(job_id: str, username: str = Depends(auth.current_user)):
    """Return report rows for live or historical audits. Images are not persisted."""
    audit = _require_audit(job_id, username)
    return audit["report"] if audit else storage.load_report(job_id)


@app.post("/api/v1/audits/{job_id}/pause", tags=["Audit"])
def pause_audit(job_id: str, username: str = Depends(auth.current_user)):
    """Pause a running audit; the pages already being read finish first."""
    return _set_running(job_id, username, False)


@app.post("/api/v1/audits/{job_id}/resume", tags=["Audit"])
def resume_audit(job_id: str, username: str = Depends(auth.current_user)):
    """Resume a paused audit from the next page."""
    return _set_running(job_id, username, True)


def _set_running(job_id: str, username: str, running: bool) -> dict:
    audit = _live_audit(job_id, username)
    if not audit:
        raise HTTPException(status_code=404, detail="Audit not found.")
    if audit["status"] != "processing":
        raise HTTPException(status_code=409, detail="The audit is not running.")
    resume = audit.setdefault("resume", _running_event())
    resume.set() if running else resume.clear()
    return {"job_id": job_id, "paused": not running}


@app.get("/api/v1/audits/{job_id}/images", tags=["Audit"])
def list_images(job_id: str, username: str = Depends(auth.current_user)):
    """Annotated slip images still held in server memory for this audit, keyed by page."""
    _require_audit(job_id, username)
    with _IMAGES_LOCK:
        entry = SLIP_IMAGES.get(job_id)
        if not entry or entry["owner"] not in (None, username):
            return {}
        return {str(page): fields for page, fields in entry["pages"].items()}


@app.get("/api/v1/audits/{job_id}/missing", response_model=list[MissingSlip], tags=["Audit"])
def list_missing(job_id: str, username: str = Depends(auth.current_user)):
    """Return reference entries that no slip was paired with (available once the audit ends)."""
    audit = _require_audit(job_id, username)
    return audit.get("missing", []) if audit else storage.load_missing(job_id)


@app.put("/api/v1/audits/{job_id}/pages/{page}/review", tags=["Review"])
def review_page(job_id: str, page: int, body: ReviewRequest, username: str = Depends(auth.current_user)):
    """Record whether a flagged page is a real document discrepancy or an OCR misread.

    verdict is DOCUMENT, OCR, or null to clear the review. Verdicts feed the metrics."""
    if body.verdict not in storage.REVIEW_VERDICTS + (None,):
        raise HTTPException(status_code=400, detail="verdict must be DOCUMENT, OCR, or null.")

    audit = _require_audit(job_id, username)
    row = None
    if audit:
        row = next((item for item in audit["report"] if item["Page"] == page), None)
        if row is None:
            raise HTTPException(status_code=404, detail="Page not processed yet.")
        row["Review"] = body.verdict or ""

    saved = False
    try:
        saved = storage.set_review(job_id, page, body.verdict, username, datetime.now().isoformat(timespec="seconds"))
    except sqlite3.Error as e:
        print(f"[history] failed to save review: {e}")
    if row is None:
        if not saved:
            raise HTTPException(status_code=404, detail="Page not found.")
        row = next(item for item in storage.load_report(job_id) if item["Page"] == page)
    return row


_TYPED_AMOUNT = re.compile(r"\d{1,3}(?:\.\d{3})*,\d{2}|\d+,\d{2}")


def _corrected_amount(text):
    """A typed or chosen amount in the report format, 1.234,56."""
    cleaned = re.sub(r"(?i)r\$|\s", "", text or "")
    if not _TYPED_AMOUNT.fullmatch(cleaned):
        return None
    integer, cents = cleaned.replace(".", "").split(",")
    return f"{int(integer):,}".replace(",", ".") + "," + cents


def _corrected_code(text, profile):
    """A typed or chosen code in its canonical form, as the OCR would report it."""
    cleaned = (text or "").strip()
    if not cleaned or len(cleaned) > 40:
        return None
    return profile.code_from_text(cleaned, profile.reference_code) or cleaned


def _audit_profile(job_id):
    summary = storage.load_summary(job_id) or {}
    try:
        return profiles.get_profile(summary.get("profile"))
    except KeyError:
        return profiles.get_profile(None)


@app.put("/api/v1/audits/{job_id}/pages/{page}/correction", tags=["Review"])
def correct_page(job_id: str, page: int, body: CorrectionRequest, username: str = Depends(auth.current_user)):
    """Record the code and amount the reviewer reads on a flagged slip.

    The reviewer may pick a reading from any strategy or type one. A field left null keeps
    the OCR reading; both null clears the correction. The correction implies the verdict:
    when the corrected slip matches its line in the list, the OCR was wrong (OCR);
    otherwise the document really differs (DOCUMENT). The OCR reading itself is kept."""
    audit = _require_audit(job_id, username)
    rows = audit["report"] if audit else storage.load_report(job_id)
    row = next((item for item in rows if item["Page"] == page), None)
    if row is None:
        raise HTTPException(status_code=404, detail="Page not found.")
    if row["Overall Status"] != "ERROR":
        raise HTTPException(status_code=400, detail="Only flagged pages can be corrected.")

    profile = _audit_profile(job_id)
    code = amount = verdict = None
    if body.code is not None:
        code = _corrected_code(body.code, profile)
        if code is None:
            raise HTTPException(status_code=400, detail="Invalid code.")
    if body.amount is not None:
        amount = _corrected_amount(body.amount)
        if amount is None:
            raise HTTPException(status_code=400, detail="Amount must look like 1.234,56.")

    now = datetime.now().isoformat(timespec="seconds")
    if code is not None or amount is not None:
        effective_code = code if code is not None else row["Code (OCR Slips)"]
        effective_amount = amount if amount is not None else row["Amount (OCR Slips)"]
        matches = (
            row["Reference Line"] is not None
            and engine.code_status(effective_code, row["Code (Reference PDF)"], profile) == "OK"
            and effective_amount == row["Amount (Reference PDF)"]
        )
        verdict = storage.REVIEW_OCR if matches else storage.REVIEW_DOCUMENT

    try:
        storage.set_correction(job_id, page, code, amount, username, now, verdict)
    except sqlite3.Error as e:
        print(f"[history] failed to save correction: {e}")

    cleared = code is None and amount is None
    row.update({
        "Corrected Code": code or "",
        "Corrected Amount": amount or "",
        "Corrected By": "" if cleared else username,
        "Corrected At": "" if cleared else now,
    })
    if not cleared:
        row["Review"] = verdict
    return row


@app.get("/api/v1/metrics", response_model=list[ResolutionMetrics], tags=["Metrics"])
def get_metrics(username: str = Depends(auth.current_user)):
    """Compare resolutions: processing time, discrepancies found, and reviewed OCR errors.

    Metrics describe the system across all users; they contain counts, not document data."""
    return [ResolutionMetrics(**row) for row in storage.metrics_by_dpi()]


@app.get("/api/v1/audits/{job_id}/report.csv", tags=["Audit"])
def download_report(job_id: str, username: str = Depends(auth.current_user)):
    """Download CSV rows from memory or stored history, followed by missing slips."""
    audit = _require_audit(job_id, username)
    if audit:
        report, missing = audit["report"], audit.get("missing", [])
    else:
        report, missing = storage.load_report(job_id), storage.load_missing(job_id)

    if not report:
        raise HTTPException(status_code=409, detail="No pages processed yet.")

    buffer = io.StringIO()
    rows = list(report) + engine.missing_report_rows(missing)
    pd.DataFrame(rows, columns=engine.REPORT_COLUMNS).to_csv(buffer, index=False, sep=";")
    return StreamingResponse(
        iter([buffer.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="Report_{job_id}.csv"'},
    )


def _profile_names() -> dict[str, str]:
    return {profile_id: profile.name for profile_id, profile in profiles.load_profiles().items()}


@app.get("/api/v1/audits/{job_id}/report.html", response_class=HTMLResponse, tags=["Audit"])
def printable_report(job_id: str, username: str = Depends(auth.current_user)):
    """The audit as an A4 page with the discrepancies, verdicts and missing slips; the browser prints it as PDF."""
    _require_audit(job_id, username)
    summary = _stored_summary(job_id, username)
    if summary["status"] == "processing":
        raise HTTPException(status_code=409, detail="Audit still running.")
    profile_id = summary.get("profile") or profiles.DEFAULT_PROFILE_ID
    page = reports.render_audit_report(
        summary,
        storage.load_page_rows(job_id),
        storage.load_missing(job_id),
        _profile_names().get(profile_id, profile_id),
        datetime.now(),
    )
    return HTMLResponse(page)


@app.get("/api/v1/export.zip", tags=["Metrics"])
def export_data(username: str = Depends(auth.current_user)):
    """The user's audits, pages and missing slips as Portuguese CSV files for Power BI or Excel."""
    archive = reports.export_zip(storage.export_tables(username), _profile_names())
    name = f"ribbon-dados-{datetime.now():%Y-%m-%d}.zip"
    return Response(
        archive,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


class RevalidatedStaticFiles(StaticFiles):
    """Require static-file revalidation so browser code follows local edits.

    The no-cache directive allows storage but requires revalidation before reuse."""

    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache"
        return response


# Serve static assets directly with FastAPI; no build step is required.
app.mount("/", RevalidatedStaticFiles(directory=f"{engine.BASE_DIR}/static", html=True), name="static")
