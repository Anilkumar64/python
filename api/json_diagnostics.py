"""Describe a malformed member without including customer-supplied values."""

import json
import re

from adapters.salesforce_application import APPLICATION
from core.kfs_product import PRODUCT

# The decoder has already checked the prefix. Tokenize only that prefix so
# punctuation or escaped quotes inside completed strings cannot look like keys.
TOKEN = re.compile(r'"(?:[^"\\]++|\\.)*"|[{}\[\],:]|[^\s"{}\[\],:]++')
BOOLEAN = {"panAvailable", "hasCoApplicant", "personWithDisability",
           "form60OrForm97Applicable", "accepted", "mandatory", "submitted",
           "sameAsCurrentAddress"}
TEXT = {"panNumber", "alternateIdNumber", "alternateIdType", "firstName",
        "middleName", "lastName", "fullName", "requestId", "language"}
NUMBER = {"interestRate", "loanAmount", "vehicleCost", "monthlyIncome",
          "totalInstallments", "installmentNumber", "principalAmount",
          "interestAmount", "installmentAmount", "openingPrincipal"}
KNOWN = BOOLEAN | TEXT | NUMBER | {
    "coApplicant", "identityDetails", "disabilityDetails", "requestMetadata",
    "repaymentSchedule", "installments", "references", "assets", "documents",
    *PRODUCT.repayment_fields.values(),
}
for path in (*APPLICATION.values(), *PRODUCT.fields.values()):
    KNOWN.update(path.split("."))


def value_path(error):
    stack = []
    for token in TOKEN.finditer(error.doc, 0, error.pos):
        part = token[0]
        if part in ("{", "["):
            stack.append([part, None if part == "{" else 0, False])
        elif part in ("}", "]"):
            stack.pop()
        elif stack:
            frame = stack[-1]
            if part == ",":
                frame[1] = frame[1] + 1 if frame[0] == "[" else None
                frame[2] = False
            elif part == ":":
                frame[2] = True
            elif frame[0] == "{" and frame[1] is None and part.startswith('"'):
                key = json.loads(part)
                frame[1] = key if key in KNOWN else "?"
    if not stack or (stack[-1][0] == "{" and not stack[-1][2]):
        return None, None
    path = ""
    for _, key, _ in stack:
        if isinstance(key, int):
            path += f"[{key}]"
        elif key is None or key == "?":
            return None, None
        else:
            path += ("." if path else "") + key
    return path, stack[-1][1]


def syntax_message(error):
    location = f"line {error.lineno}, column {error.colno}"
    if error.msg == "Expecting value":
        path, key = value_path(error)
        if path:
            expected = "a JSON value"
            if key in BOOLEAN:
                expected = "true or false"
            elif key in TEXT:
                expected = "a quoted string or null"
            elif key in NUMBER:
                expected = "a number"
            token = error.doc[error.pos:error.pos + 1]
            received = "no value supplied" if token in ("", ",", "}", "]") else "an invalid JSON token"
            if received == "an invalid JSON token":
                # These common Python literals are safe to quote exactly.
                literal = re.compile(r"(True|False|None)(?=[,}\]\s]|$)").match(error.doc, error.pos)
                if literal:
                    received = f"{literal[0]} (invalid JSON token)"
            return f"{path} expected {expected}, got {received} ({location})."
    return f"Invalid JSON at {location}. {error.msg}."
