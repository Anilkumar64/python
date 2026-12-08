"""Read bounded request bodies and validate Salesforce document payloads."""

from decimal import Decimal
import json
import re

from pydantic import ValidationError

from models.kfs_schema import KfsRequest, SalesforceKfsRequest
from adapters.salesforce_payload import normalize
from models.schemas import GeneratePdfRequest
from services.errors import DocumentError
from services.template_manager import TYPES, document_languages
from settings import MAX_DATA_KEYS, MAX_KFS_ROWS, MAX_REQUEST_BYTES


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
    if not isinstance(lang, str) or lang.strip().lower() not in document_languages(body["formType"]):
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
