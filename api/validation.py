"""Read bounded request bodies and validate Salesforce document payloads."""

from decimal import Decimal
import json
import re

from pydantic import ValidationError

from api.json_diagnostics import syntax_message
from adapters.salesforce_common import json_type
from core.kfs_product import PRODUCT
from adapters.salesforce_application import APPLICATION
from models.kfs_schema import KfsData, KfsRequest, RepaymentRow, SalesforceKfsRequest
from adapters.salesforce_payload import normalize
from models.schemas import GeneratePdfRequest
from services.errors import DocumentError
from services.template_manager import TYPES, document_languages
from settings import MAX_DATA_KEYS, MAX_KFS_ROWS, MAX_REQUEST_BYTES


class JsonPolicyError(ValueError):
    """A fixed, safe explanation for non-standard JSON."""


def reject_constant(_):
    raise JsonPolicyError("Non-finite numbers are not valid JSON.")


def unique_keys(pairs):
    result = dict(pairs)
    if len(pairs) != len(result):
        raise JsonPolicyError("JSON object contains a duplicate key.")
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
    except json.JSONDecodeError as exc:
        raise DocumentError(
            "INVALID_REQUEST", syntax_message(exc)
        ) from None
    except JsonPolicyError as exc:
        raise DocumentError("INVALID_REQUEST", str(exc)) from None
    except UnicodeDecodeError:
        raise DocumentError("INVALID_REQUEST", "Invalid JSON text encoding.") from None
    except RecursionError:
        raise DocumentError("INVALID_REQUEST", "JSON nesting is too deep.") from None
    except (ValueError, ArithmeticError):
        raise DocumentError("INVALID_REQUEST", "Invalid JSON.") from None


def validation_message(error, model, envelope):
    # Report only server-defined names. Pydantic locations can contain arbitrary
    # client keys and union branch names, neither of which belongs in a response.
    loc = error["loc"]
    field = loc[0] if loc and loc[0] in model.model_fields else None
    if field == "data" and len(loc) > 1:
        key = loc[1]
        if envelope == "metadata" and key in PRODUCT.fields:
            field = PRODUCT.fields[key]
        elif envelope == "requestMetadata" and key in APPLICATION:
            field = APPLICATION[key]
        elif key in KfsData.model_fields or key in APPLICATION:
            field = f"data.{key}"
    elif field == "repaymentSchedule":
        if envelope:
            field += ".installments"
        if len(loc) > 1 and isinstance(loc[1], int):
            field += f"[{loc[1]}]"
            if len(loc) > 2 and loc[2] in RepaymentRow.model_fields:
                field += "." + (PRODUCT.repayment_fields[loc[2]] if envelope else loc[2])
    elif envelope and field == "sourceSystem":
        field = f"{envelope}.sourceSystem"
    elif envelope == "metadata" and field == "number_of_installments":
        field = "repaymentSchedule.totalInstallments"
    elif not loc and issubclass(model, KfsRequest):
        field = "repaymentSchedule"
    reason = {
        "missing": "is required", "string_type": "must be text",
        "bool_type": "must be a JSON boolean", "int_type": "must be an integer",
        "list_type": "must be an array", "extra_forbidden": "contains an unexpected field",
    }.get(error["type"], "failed document validation")
    if model is GeneratePdfRequest and loc[:1] == ("data",) and len(loc) > 1:
        reason = "requires a scalar value or null"
    if error["type"] == "value_error":
        reason = {
            "Value error, invalid amount": "must be a finite number",
            "Value error, invalid decimal magnitude": "exceeds the allowed numeric range",
            "Value error, invalid calendar date": "must be a valid calendar date",
        }.get(error["msg"], reason)
    received = "no value supplied" if error["type"] == "missing" else json_type(error.get("input"))
    return f"{field or 'Request'} {reason}. Received {received}."


def validate(body, request):
    salesforce_kfs = isinstance(body, dict) and "metadata" in body
    envelope = "metadata" if salesforce_kfs else None
    if isinstance(body, dict) and "requestMetadata" in body:
        envelope = "requestMetadata"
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
            raise DocumentError("INVALID_REQUEST", f"{key} must be a valid identifier.")
    try:
        model = KfsRequest if body["formType"] == "TW_KFS" else GeneratePdfRequest
        if salesforce_kfs:
            model = SalesforceKfsRequest
        return model.model_validate(body)
    except ValidationError as exc:
        code = "INVALID_REQUEST"
        error = exc.errors(include_input=True, include_context=False, include_url=False)[0]
        if body["formType"] == "TW_KFS":
            loc = error["loc"]
            if not loc or loc[0] in ("number_of_installments", "repaymentSchedule"):
                code = "INVALID_REPAYMENT_SCHEDULE"
            elif loc[0] == "data":
                code = (
                    "REQUIRED_FIELD_MISSING"
                    if error["type"] == "missing"
                    else "INVALID_FINANCIAL_DATA"
                )
        raise DocumentError(code, validation_message(error, model, envelope)) from None
