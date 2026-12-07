"""One synchronous generation per Gunicorn worker, with admission before body reads."""

import asyncio
import math
import signal
import threading
import base64
from threading import Lock, Timer
from anyio import from_thread
from datetime import datetime, UTC
from contextlib import asynccontextmanager
from decimal import Decimal

import hmac
import json
import os
import re
import time
import uuid


from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from pydantic import ValidationError
from models.kfs_schema import KfsRequest, SalesforceKfsRequest
from models.salesforce_payload import normalize
from models.schemas import GeneratePdfBase64Response, GeneratePdfRequest
from services.timing import timed_generation
from services.document_router import route_and_generate, uses_applicant_only
from services.errors import DocumentError
from services.template_manager import TemplateManager, TYPES, LANGUAGES
from services.audit import configured_sink, signature
from services.health import Health, health_log, log
from settings import MAX_REQUEST_BYTES, MAX_DATA_KEYS, MAX_KFS_ROWS, TIMEOUT

VERSION = "3.0"

generation_lock = Lock()


@asynccontextmanager
async def lifespan(app):
    state = app.state
    state.release = (
        os.getenv("PDF_SERVICE_RELEASE") or os.getenv("RENDER_GIT_COMMIT") or VERSION
    )
    try:
        env = os.getenv("APP_ENV", "production")
        key = os.getenv("PDF_API_KEY", "")
        if env not in ("development", "production") or (
            not key
            and not (
                env == "development" and os.getenv("ALLOW_UNAUTHENTICATED_DEV") == "1"
            )
        ):
            raise ValueError("PDF_API_KEY")
        if key and (not key.isascii() or not key.isprintable() or key.strip() != key):
            raise ValueError("PDF_API_KEY")
        state.key = key.encode()
        audit_mode = os.getenv("PDF_AUDIT_ENABLED", "0")
        if audit_mode not in {"0", "1"}:
            raise ValueError("PDF_AUDIT_ENABLED")
        state.sink = state.audit_key_id = state.audit_secret = None
        if audit_mode == "1":
            secret = os.getenv("PDF_AUDIT_HMAC_KEY", "").encode()
            if env == "production" and (
                len(secret) < 32 or hmac.compare_digest(secret, state.key)
            ):
                raise ValueError("PDF_AUDIT_HMAC_KEY")
            state.audit_secret = secret or os.urandom(32)
            state.audit_key_id = os.getenv("PDF_AUDIT_KEY_ID", "v1")
            if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", state.audit_key_id):
                raise ValueError("PDF_AUDIT_KEY_ID")
            state.sink = configured_sink(env == "production")
        interval = float(os.getenv("HEALTH_REFRESH_SECONDS", "5"))
        if not math.isfinite(interval) or not 0.1 <= interval <= 60:
            raise ValueError("HEALTH_REFRESH_SECONDS")
        state.templates = TemplateManager()
        state.templates.preload()
        state.health = Health(state.templates, state.sink, state.release, interval)
        state.health.refresh()
    except Exception as exc:
        reason = (
            "CONFIG_INVALID"
            if isinstance(exc, (ValueError, RuntimeError))
            else "AUDIT_STORE_UNWRITABLE"
        )
        health_log(state.release, [reason], [type(exc).__name__])
        raise RuntimeError("Worker startup configuration failed.") from None

    stopped = asyncio.Event()

    async def refresh():
        loop = asyncio.get_running_loop()
        due = loop.time() + (
            interval / 2 if state.health.snapshot["reasons"] else interval
        )
        while not stopped.is_set():
            try:
                async with asyncio.timeout_at(due):
                    await stopped.wait()
            except TimeoutError:
                due = loop.time() + interval
                await asyncio.to_thread(state.health.refresh)

    monitor = asyncio.create_task(refresh(), name="health-refresher")
    state.health.refresher_alive = lambda: not monitor.done() or state.health.stopping
    loop = asyncio.get_running_loop()
    previous = signal.getsignal(signal.SIGTERM)
    install = threading.current_thread() is threading.main_thread() and callable(
        previous
    )

    def drain(signum, frame):
        if not state.health.stopping:
            state.health.stopping = True
            loop.call_soon_threadsafe(lambda: state.health.snapshot)
            loop.call_later(min(interval, 1), previous, signum, frame)

    if install:
        signal.signal(signal.SIGTERM, drain)
    try:
        yield
    finally:
        if install:
            signal.signal(signal.SIGTERM, previous)
        stopped.set()
        try:
            await monitor
        except asyncio.CancelledError:
            pass
        state.health.stopping = True
        state.health.refresh()


app = FastAPI(
    title="TCL PDF Generator",
    version=VERSION,
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
)


@app.get("/health")
async def health():
    try:
        snapshot = app.state.health.snapshot
        return JSONResponse(
            snapshot, status_code=200 if snapshot["status"] == "UP" else 503
        )
    except Exception as exc:
        health_log(VERSION, ["CONFIG_INVALID"], [type(exc).__name__])
        return JSONResponse(
            dict(status="DOWN", reasons=["CONFIG_INVALID"]), status_code=503
        )


def authorized(request):
    return not app.state.key or hmac.compare_digest(
        app.state.key, request.headers.get("x-api-key", "").encode()
    )


@app.get("/ready")
async def ready(request: Request):
    if not app.state.key or not authorized(request):
        return JSONResponse({"errorCode": "AUTHENTICATION_FAILED"}, status_code=401)
    health = app.state.health
    return JSONResponse(
        {**health.snapshot, "documentTypes": health.registry},
        status_code=200 if health.snapshot["status"] == "UP" else 503,
    )


def reject_constant(_):
    raise ValueError("invalid number")


def unique_keys(pairs):
    result = dict(pairs)
    if len(pairs) != len(result):
        raise ValueError("duplicate JSON key")
    return result


async def read_body(request):
    declared = request.headers.get("content-length")
    if declared is not None and (
        not declared.isdecimal()
        or len(declared) > 12
        or int(declared) > MAX_REQUEST_BYTES
    ):
        raise DocumentError("REQUEST_TOO_LARGE", "Request exceeds body limit.", 413)
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_REQUEST_BYTES:
            raise DocumentError("REQUEST_TOO_LARGE", "Request exceeds body limit.", 413)
        raw.extend(chunk)
    return raw


def parse_json(raw):
    try:
        return json.loads(
            raw,
            parse_float=Decimal,
            parse_constant=reject_constant,
            object_pairs_hook=unique_keys,
        )
    except (ValueError, RecursionError, ArithmeticError):
        raise DocumentError("INVALID_REQUEST", "Invalid JSON.") from None


def validate(body, request):
    salesforce_kfs = isinstance(body, dict) and "metadata" in body
    body = normalize(body, request.query_params.get("language"), request.state.trace_id)
    if not isinstance(body, dict) or not isinstance(body.get("data"), dict):
        raise DocumentError("INVALID_REQUEST", "Expected an object with a data object.")
    correlation = body.get("requestId")
    if isinstance(correlation, str) and re.fullmatch(
        r"[a-zA-Z0-9_.-]{1,100}", correlation
    ):
        request.state.correlation = correlation
    kind = body.get("formType", "TW_APPLICATION_FORM")
    if not isinstance(kind, str) or kind.upper() not in TYPES:
        raise DocumentError("UNSUPPORTED_DOCUMENT_TYPE", "Unsupported document type.")
    body["formType"] = kind.upper()
    lang = body.get("language")
    if not isinstance(lang, str) or lang.strip().lower() not in LANGUAGES:
        raise DocumentError("UNSUPPORTED_LANGUAGE", "Unsupported language.")
    if len(body["data"]) > MAX_DATA_KEYS or len(body) > 16:
        raise DocumentError("REQUEST_TOO_LARGE", "Too many request fields.", 413)
    if any(
        len(k) > 128
        or isinstance(v, str)
        and len(v)
        > (
            MAX_REQUEST_BYTES
            if k in ("applicant_photo", "co_applicant_photo")
            and body["formType"] == "TW_APPLICATION_FORM"
            else 4096
        )
        for k, v in body["data"].items()
    ):
        raise DocumentError("REQUEST_TOO_LARGE", "Field exceeds size limit.", 413)
    if any(
        isinstance(v, Decimal) and abs(v.adjusted()) > 32 for v in body["data"].values()
    ):
        raise DocumentError("INVALID_REQUEST", "Invalid decimal magnitude.")
    if (
        isinstance(body.get("repaymentSchedule"), list)
        and len(body["repaymentSchedule"]) > MAX_KFS_ROWS
    ):
        raise DocumentError("INVALID_REPAYMENT_SCHEDULE", "Too many instalments.")
    for key in ("requestId", "recordId"):
        value = body.get(key)
        if value is not None and (
            not isinstance(value, str)
            or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}", value)
        ):
            raise DocumentError("INVALID_REQUEST", "Invalid identifier.")
    try:
        model = KfsRequest if body["formType"] == "TW_KFS" else GeneratePdfRequest
        if salesforce_kfs:
            model = SalesforceKfsRequest
        return model.model_validate(body)
    except ValidationError as exc:
        code = "INVALID_REQUEST"
        if body["formType"] == "TW_KFS":
            errors = exc.errors(
                include_input=False, include_context=False, include_url=False
            )
            loc = errors[0]["loc"]
            if not loc or loc[0] in ("number_of_installments", "repaymentSchedule"):
                code = "INVALID_REPAYMENT_SCHEDULE"
            elif loc[0] == "data":
                code = (
                    "REQUIRED_FIELD_MISSING"
                    if errors[0]["type"] == "missing"
                    else "INVALID_FINANCIAL_DATA"
                )
        raise DocumentError(code, "Request failed document validation.") from None


def pipeline(request, as_json):
    state = app.state
    started = time.monotonic()
    trace = request.state.trace_id = uuid.uuid4().hex
    request_id = trace
    event = dict(
        trace_id=trace,
        release=state.release,
        form_type=None,
        language=None,
        template_sha256=None,
        mapping_sha256=None,
        approval_sha256=None,
        audit_key_id=state.audit_key_id,
        durations={},
        error_code=None,
    )

    def audit(status, code=None):
        if state.sink is None:
            return
        event.update(
            timestamp=datetime.now(UTC).isoformat(),
            http_status=status,
            outcome="SUCCESS" if status == 200 else "ERROR",
            error_code=code,
        )
        event["durations"]["totalMs"] = round((time.monotonic() - started) * 1000, 2)
        state.sink.write({**event, "event_hmac": signature(state.audit_secret, event)})

    held = False
    timer = None
    armed = True
    timer_guard = Lock()

    def terminate():
        with timer_guard:
            if armed:
                log.critical(
                    json.dumps(
                        dict(
                            event="worker_timeout",
                            reason="generation_deadline",
                            trace_id=trace,
                        )
                    )
                )
                os._exit(124)

    headers = {"Cache-Control": "no-store", "X-Trace-Id": trace}
    try:
        if not authorized(request):
            raise DocumentError("AUTHENTICATION_FAILED", "Authentication failed.", 401)
        held = generation_lock.acquire(blocking=False)
        if not held:
            raise DocumentError("SERVICE_BUSY", "Generation capacity reached.", 503)
        timer = Timer(TIMEOUT, terminate)
        timer.daemon = True
        timer.start()
        caller_id = request.headers.get("X-Request-Id")
        if caller_id is not None and not re.fullmatch(
            r"[a-zA-Z0-9_.-]{1,100}", caller_id
        ):
            raise DocumentError("INVALID_REQUEST", "Invalid request ID header.")
        if caller_id and state.sink is not None:
            event["request_hmac"] = signature(
                state.audit_secret, {"requestId": caller_id}
            )
        req = validate(parse_json(from_thread.run(read_body, request)), request)
        request_id = req.requestId or trace
        event.update(form_type=req.formType, language=req.language)
        if state.sink is not None and not caller_id:
            event["request_hmac"] = signature(
                state.audit_secret, {"requestId": request_id}
            )
        event["durations"]["requestValidationMs"] = round(
            (time.monotonic() - started) * 1000, 2
        )
        try:
            manager = state.templates.current(
                req.formType, req.language, uses_applicant_only(req)
            )
            (pdf, count, unmapped), stages = timed_generation(
                route_and_generate, req, manager
            )
        except Exception as exc:
            if not isinstance(exc, DocumentError) or exc.status >= 500:
                state.health.failed_at = state.health.elapsed()
            raise
        event.update(
            page_count=count,
            size_bytes=len(pdf),
            unmapped_fields_count=len(unmapped or ()),
        )
        event["durations"].update(stages)
        event["template_sha256"], event["mapping_sha256"], event["approval_sha256"] = (
            manager.versions[req.formType, req.language, uses_applicant_only(req)]
        )
        filename = f"{request_id}-{req.formType}-{req.language}.pdf"
        if as_json:
            result = GeneratePdfBase64Response(
                requestId=request_id,
                language=req.language,
                fileName=filename,
                pageCount=count,
                processingMs=int((time.monotonic() - started) * 1000),
                sizeBytes=len(pdf),
                unmappedFields=unmapped,
                pdfBase64=base64.b64encode(pdf).decode("ascii"),
            )
            response = JSONResponse(result.model_dump(), headers=headers)
        else:
            response = Response(
                pdf,
                media_type="application/pdf",
                headers={
                    **headers,
                    "Content-Disposition": f'attachment; filename="{filename}"',
                },
            )
        try:
            audit(200)
        except Exception:
            raise DocumentError(
                "AUDIT_WRITE_FAILED", "Audit write failed.", 500
            ) from None
        return response
    except Exception as exc:
        if not isinstance(exc, DocumentError):
            exc = DocumentError(
                "PDF_GENERATION_FAILED", "Document generation failed.", 500
            )
        try:
            audit(exc.status, exc.code)
        except Exception as failure:
            log.error(
                json.dumps(
                    dict(
                        event="audit_write_failed",
                        trace_id=trace,
                        error=type(failure).__name__,
                    )
                )
            )
        if exc.code == "SERVICE_BUSY":
            headers["Retry-After"] = "1"
        return JSONResponse(
            dict(
                status="ERROR",
                requestId=getattr(request.state, "correlation", request_id),
                errorCode=exc.code,
                message=str(exc),
            ),
            status_code=exc.status,
            headers=headers,
        )
    finally:
        with timer_guard:
            armed = False
            if timer:
                timer.cancel()
        if held:
            generation_lock.release()


@app.post("/generate-pdf")
def generate_pdf(request: Request):
    return pipeline(request, False)


@app.post("/generate-pdf-base64")
def generate_pdf_base64(request: Request):
    return pipeline(request, True)
