"""One serial PDF executor per Uvicorn process, bounded admission before body reads."""

import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from decimal import Decimal
import hashlib
import hmac
import json
import logging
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
from services.document_router import route_and_generate
from services.errors import DocumentError
from services.template_manager import TemplateManager, TYPES, LANGUAGES
from settings import MAX_REQUEST_BYTES, MAX_DATA_KEYS, MAX_KFS_ROWS, MAX_QUEUE, TIMEOUT

VERSION = "3.0"
log = logging.getLogger("uvicorn.error")
templates = TemplateManager()


@asynccontextmanager
async def lifespan(app):
    env = os.environ.get("APP_ENV", "production")
    key = os.environ.get("PDF_API_KEY", "")
    if (
        env not in ("production", "development")
        or not key.strip()
        and not (
            env == "development" and os.environ.get("ALLOW_UNAUTHENTICATED_DEV") == "1"
        )
    ):
        raise RuntimeError("Configure PDF authentication before startup.")
    if key and (key != key.strip() or not key.isascii() or not key.isprintable()):
        raise RuntimeError("Configure a printable API key.")
    app.state.key = key.encode()
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pdf")
    app.state.executor = executor
    app.state.pending = 0
    try:
        app.state.registry = await asyncio.get_running_loop().run_in_executor(
            executor, templates.available_document_types
        )
        yield
    finally:
        executor.shutdown(wait=True, cancel_futures=True)


app = FastAPI(
    title="TCL PDF Generator",
    version=VERSION,
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
)


@app.get("/health")
async def health():
    registry = app.state.registry
    languages = sorted({v for d in registry.values() for v in d["languages"]})
    return dict(
        status="UP",
        ready=bool(languages),
        version=VERSION,
        languages=languages,
        documentTypes=registry,
        authEnabled=bool(app.state.key),
    )


def reject_constant(_):
    raise ValueError("invalid number")


def unique_keys(pairs):
    result = dict(pairs)
    if len(pairs) != len(result):
        raise ValueError("duplicate JSON key")
    return result


async def parse(request):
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
    try:
        body = json.loads(
            raw,
            parse_float=Decimal,
            parse_constant=reject_constant,
            object_pairs_hook=unique_keys,
        )
    except (ValueError, RecursionError, ArithmeticError):
        raise DocumentError("INVALID_REQUEST", "Invalid JSON.") from None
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
        len(k) > 128 or isinstance(v, str) and len(v) > 4096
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


async def pipeline(request, as_json):
    started = time.monotonic()
    state = app.state
    held = False
    request_id = uuid.uuid4().hex
    request.state.trace_id = request_id
    meta = dict(worker=os.getpid(), traceId=request_id)
    try:
        if state.key and not hmac.compare_digest(
            state.key, request.headers.get("x-api-key", "").encode()
        ):
            raise DocumentError("AUTHENTICATION_FAILED", "Authentication failed.", 401)
        if state.pending >= MAX_QUEUE + 1:
            raise DocumentError("SERVICE_BUSY", "Generation capacity reached.", 503)
        state.pending += 1
        held = True
        req = await asyncio.wait_for(parse(request), TIMEOUT)
        meta["requestValidationMs"] = round(1000 * (time.monotonic() - started), 1)
        request_id = req.requestId or request_id
        meta.update(
            formType=req.formType,
            language=req.language,
            correlation=hashlib.sha256(request_id.encode()).hexdigest()[:16],
        )
        future = state.executor.submit(
            timed_generation, route_and_generate, req, templates
        )
        loop = asyncio.get_running_loop()

        def release():
            state.pending -= 1

        future.add_done_callback(lambda _: loop.call_soon_threadsafe(release))
        held = False
        wrapped = asyncio.wrap_future(future)
        try:
            (pdf, count, unmapped), stages = await asyncio.wait_for(
                wrapped, max(0, TIMEOUT - (time.monotonic() - started))
            )
        except (asyncio.TimeoutError, asyncio.CancelledError):
            future.cancel()
            raise
        meta.update(stages)
        filename = f"{req.formType}_{req.language}"
        elapsed = int(1000 * (time.monotonic() - started))
        meta.update(validation="passed", pageCount=count, sizeBytes=len(pdf))
        if as_json:
            result = GeneratePdfBase64Response(
                requestId=request_id,
                language=req.language,
                fileName=f"{filename}_{req.recordId or request_id}.pdf",
                pageCount=count,
                processingMs=elapsed,
                sizeBytes=len(pdf),
                unmappedFields=unmapped,
                pdfBase64=base64.b64encode(pdf).decode("ascii"),
            )
            response = JSONResponse(
                result.model_dump(), headers={"Cache-Control": "no-store"}
            )
            meta["responseEncodingMs"] = round(
                1000 * (time.monotonic() - started) - elapsed, 1
            )
            return response
        return Response(
            pdf,
            media_type="application/pdf",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}.pdf"',
                "Cache-Control": "no-store",
            },
        )
    except Exception as exc:
        if isinstance(exc, asyncio.TimeoutError):
            exc = DocumentError(
                "GENERATION_TIMEOUT", "Generation deadline exceeded.", 504
            )
        elif not isinstance(exc, DocumentError):
            exc = DocumentError(
                "PDF_GENERATION_FAILED", "Document generation failed.", 500
            )
        request_id = getattr(request.state, "correlation", request_id)
        meta.update(errorCode=exc.code, validation="failed")
        return JSONResponse(
            dict(
                status="ERROR",
                requestId=request_id,
                errorCode=exc.code,
                message=str(exc),
            ),
            status_code=exc.status,
            headers={"Cache-Control": "no-store"},
        )
    finally:
        if held:
            state.pending -= 1
        meta["processingMs"] = int(1000 * (time.monotonic() - started))
        log.info(json.dumps(meta))


@app.post("/generate-pdf")
async def generate_pdf(request: Request):
    return await pipeline(request, False)


@app.post("/generate-pdf-base64")
async def generate_pdf_base64(request: Request):
    return await pipeline(request, True)
