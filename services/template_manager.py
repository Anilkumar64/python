"""Offline approvals bind the exact mapping and template. Restart after deployment."""

from services.timing import phase
from copy import deepcopy
from hashlib import sha256
import json
import math
from pathlib import Path
from typing import get_args

import pymupdf as fitz

from models.schemas import Language
from services.errors import DocumentError

BASE_DIR = Path(__file__).resolve().parents[1]
TEMPLATE_DIR = BASE_DIR / "templates"
CONFIG_DIR = BASE_DIR / "config"
APP_FORM_TYPE = "TW_APPLICATION_FORM"
KFS_FORM_TYPE = "TW_KFS"
TYPES = (APP_FORM_TYPE, KFS_FORM_TYPE)
LANGUAGES = get_args(Language)
COLUMNS = (
    "installment_no",
    "date",
    "outstanding_principal",
    "principal",
    "interest",
    "total",
)
FONTS = {"helv", "hebo", "cour", "tiro"}


class TemplateNotFound(DocumentError):
    pass


def require(condition):
    if not condition:
        raise ValueError("invalid mapping geometry or policy")


def number(value):
    require(type(value) in (int, float) and math.isfinite(value))
    return value


def rectangle(values, bounds):
    require(isinstance(values, list) and len(values) == 4)
    rect = fitz.Rect([number(v) for v in values])
    require(not rect.is_empty and bounds.contains(rect))
    return rect


def validate_mapping(mapping, document, kind, language):
    require(kind in TYPES and language in LANGUAGES)
    require(
        mapping["schema_version"] == 2
        and mapping["document_type"] == kind
        and mapping["language"] == language
        and isinstance(mapping["mapping_version"], str)
        and mapping["mapping_version"].strip()
    )
    fields = mapping["fields"]
    require(isinstance(fields, dict) and bool(fields))
    required = mapping["required_fields"]
    require(isinstance(required, list) and set(required) <= fields.keys())
    require(
        set(required) == {k for k, v in fields.items() if v.get("required") is True}
    )
    for key, field in fields.items():
        spec = {**mapping.get("defaults", {}), **field}
        require(
            isinstance(key, str) and key.strip() and type(field["required"]) is bool
        )
        require(
            isinstance(spec.get("source", key), str) and spec.get("source", key).strip()
        )
        require(spec.get("format", "text") in ("text", "currency"))
        if spec.get("format") == "currency":
            require(kind == KFS_FORM_TYPE)
        source_key = spec.get("source", key)
        if (
            kind == KFS_FORM_TYPE
            or "address" in key.lower()
            or "address" in source_key.lower()
        ):
            require(spec["overflow_policy"] == "error")
        require(type(spec["page"]) is int and 1 <= spec["page"] <= len(document))
        page = document[spec["page"] - 1]
        require(page.rotation == 0)
        size = number(spec["font_size"])
        require(0 < number(spec["minimum_font_size"]) <= size <= 72)
        font = spec["font_name"]
        require(font in FONTS)
        require(spec["alignment"] in ("left", "center", "right"))
        require(
            spec["overflow_policy"] in ("error", "skip")
            and (not field["required"] or spec["overflow_policy"] == "error")
        )
        require(
            spec["null_policy"] in ("blank", "na", "error")
            and (not field["required"] or spec["null_policy"] != "blank")
        )
        if "color" in spec:
            require(
                len(spec["color"]) == 3
                and all(0 <= number(c) <= 1 for c in spec["color"])
            )
        typ = spec["type"]
        if "placeholder_rect" in spec or "placeholder" in spec:
            require(
                kind == KFS_FORM_TYPE
                and typ == "textbox"
                and spec.get("placeholder") == "<IRR %>"
            )
            target = rectangle(spec["placeholder_rect"], fitz.Rect(spec["rect"]))
            require(any(hit == target for hit in page.search_for(spec["placeholder"])))
        if typ == "textbox":
            rectangle(spec["rect"], page.rect)
        else:
            require(typ in ("checkbox", "text"))
            points = spec["options"] if typ == "checkbox" else {key: spec}
            require(bool(points))
            face = fitz.Font(font)
            for opt, pos in points.items():
                x, y = number(pos["x"]), number(pos["y"])
                width = (
                    face.text_length(spec.get("mark", "X"), fontsize=size)
                    if typ == "checkbox"
                    else number(spec["max_width"])
                )
                rectangle(
                    [x, y - size * face.ascender, x + width, y - size * face.descender],
                    page.rect,
                )
                if typ == "checkbox":
                    require(opt == opt.strip().lower() and opt)
    if kind == KFS_FORM_TYPE:
        require({"borrower_name", "sanctioned_loan_amount"} <= set(required))
        if "monthly_due_day" in mapping:
            require(
                type(mapping["monthly_due_day"]) is int
                and 1 <= mapping["monthly_due_day"] <= 31
            )
        require(mapping["total_rule"] in ("principal_plus_interest", "supplied_total"))
        require(
            mapping["balance_rule"]
            in ("opening_principal", "closing_principal", "no_recurrence")
        )
        table = mapping["repayment_table"]
        require(
            type(table["source_page"]) is int
            and 1 <= table["source_page"] <= len(document)
        )
        page = document[table["source_page"] - 1]
        require(page.rotation == 0)
        header, body, notes, footer = [
            rectangle(table[k], page.rect)
            for k in ("header_rect", "body_rect", "notes_rect", "footer_rect")
        ]
        if "masthead_rect" in table:
            require(
                rectangle(table["masthead_rect"], page.rect).y1
                <= table["continuation_header_y"]
            )
        require(header.y1 <= body.y0 < body.y1 <= notes.y0 < notes.y1 <= footer.y0)
        require([c["key"] for c in table["columns"]] == list(COLUMNS))
        widths = [number(c["width"]) for c in table["columns"]]
        require(all(w > 6 for w in widths) and abs(sum(widths) - body.width) < 0.02)
        require(
            all(c["alignment"] in ("LEFT", "RIGHT", "CENTER") for c in table["columns"])
        )
        require(
            abs(header.x0 - body.x0) < 0.02 and abs(header.width - body.width) < 0.02
        )
        require(0 < number(table["font_size"]) <= 36)
        require(number(table["row_height"]) >= 1.5 * table["font_size"] + 2)
        require(
            0 <= number(table["continuation_header_y"])
            and number(table["notes_gap"]) >= 0
        )
        require(body.height >= table["row_height"])
        require(
            table["continuation_header_y"]
            + header.height
            + table["row_height"]
            + table["notes_gap"]
            + notes.height
            <= footer.y0
        )
        # Static values must survive replacement and relocation of these regions.
        for f in fields.values():
            spec = {**mapping.get("defaults", {}), **f}
            if spec.get("location") == "notes":
                require(
                    spec["page"] == table["source_page"] and spec["type"] == "textbox"
                )
                rectangle(spec["rect"], notes)
                if "replace_rect" in spec:
                    rectangle(spec["replace_rect"], fitz.Rect(spec["rect"]))
                continue
            require("location" not in spec and "replace_rect" not in spec)
            if spec["page"] == table["source_page"]:
                # A field inside a replaced or relocated region would be lost.
                require(spec["type"] == "textbox")
                location = fitz.Rect(spec["rect"])
                corridor = fitz.Rect(
                    min(body.x0, notes.x0), body.y0, max(body.x1, notes.x1), notes.y1
                )
                require(
                    not location.intersects(corridor)
                    and not location.intersects(header)
                )


class TemplateManager:
    def __init__(self, root=BASE_DIR):
        self.root = Path(root)
        self._cache = {}
        self._details = {}

    def paths(self, kind, language):
        if kind not in TYPES:
            raise DocumentError(
                "UNSUPPORTED_DOCUMENT_TYPE", "Unsupported document type."
            )
        if language not in LANGUAGES:
            raise DocumentError("UNSUPPORTED_LANGUAGE", "Unsupported language.")
        sub = Path("kfs") if kind == KFS_FORM_TYPE else Path()
        return (
            self.root / "templates" / sub / f"{language}.pdf",
            self.root / "config" / sub / f"fields.{language}.json",
            self.root / "config" / sub / f"approval.{language}.json",
        )

    def _inspect(self, kind, language):
        pdf, config, approval = self.paths(kind, language)
        details = dict(
            templatePresent=pdf.is_file(),
            mappingPresent=config.is_file(),
            approvalPresent=approval.is_file(),
            templateReadable=None,
            mappingSchemaValid=None,
            approvalMatches=False,
        )
        self._details[kind, language] = details
        if not details["templatePresent"]:
            raise TemplateNotFound(
                "TEMPLATE_NOT_FOUND", f"Provide original {kind} {pdf.name}.", 404
            )
        if not details["mappingPresent"]:
            raise TemplateNotFound(
                "MAPPING_NOT_FOUND", f"Provide verified {kind} {config.name}.", 404
            )
        try:
            data = pdf.read_bytes()
            raw = config.read_bytes()
            try:
                mapping = json.loads(raw)
            except (UnicodeError, ValueError):
                raise DocumentError(
                    "MAPPING_INVALID", f"Invalid {kind} {config.name}.", 409
                ) from None
            details["templateReadable"] = False
            try:
                source = fitz.open(stream=data, filetype="pdf")
            except Exception:
                raise DocumentError(
                    "TEMPLATE_INVALID",
                    f"Provide a readable original {kind} {pdf.name}.",
                    409,
                ) from None
            with source as doc:
                if not doc.is_pdf or doc.is_repaired or doc.needs_pass or not len(doc):
                    raise DocumentError(
                        "TEMPLATE_INVALID",
                        f"Provide a readable original {kind} {pdf.name}.",
                        409,
                    )
                details["templateReadable"] = True
                details["mappingSchemaValid"] = False
                if mapping.get("schema_version") == 2:
                    validate_mapping(mapping, doc, kind, language)
                    require(mapping["template_sha256"] == sha256(data).hexdigest())
                    details["mappingSchemaValid"] = True
                if not approval.is_file():
                    raise DocumentError(
                        "MAPPING_NOT_VERIFIED",
                        f"Calibration approval required for {kind} {config.name}.",
                        409,
                    )
                record = json.loads(approval.read_bytes())
                if (
                    not isinstance(record.get("reviewer"), str)
                    or not record["reviewer"].strip()
                    or record.get("mapping_sha256") != sha256(raw).hexdigest()
                    or record.get("template_sha256") != sha256(data).hexdigest()
                ):
                    raise DocumentError(
                        "MAPPING_NOT_VERIFIED",
                        f"Review {kind} {config.name} against its original.",
                        409,
                    )
                require(mapping["template_sha256"] == record["template_sha256"])
                require(details["mappingSchemaValid"])
                details["approvalMatches"] = True
            return data, mapping
        except DocumentError:
            raise
        except Exception:
            raise DocumentError(
                "MAPPING_INVALID", f"Validate {kind} {pdf.name} and {config.name}.", 409
            ) from None

    @phase("templateResolutionMs")
    def resolve(self, kind, language):
        key = kind, language
        self.paths(*key)
        if key not in self._cache:
            try:
                self._cache[key] = self._inspect(*key)
            except DocumentError as exc:
                self._cache[key] = (exc.code, str(exc), exc.status)
        value = self._cache[key]
        if len(value) == 3:
            raise DocumentError(*value)
        return value[0], deepcopy(value[1])

    def template_path(self, kind, language):
        self.resolve(kind, language)
        return self.paths(kind, language)[0]

    def mapping(self, kind, language):
        return self.resolve(kind, language)[1]

    def available_document_types(self):
        result = {}
        for kind in TYPES:
            states = {}
            resources = {}
            for lang in LANGUAGES:
                try:
                    self.resolve(kind, lang)
                    states[lang] = "READY"
                except DocumentError as exc:
                    states[lang] = exc.code
                resources[lang] = dict(self._details[kind, lang])
            langs = sorted(k for k, v in states.items() if v == "READY")
            result[kind] = dict(
                status="READY" if langs else "UNAVAILABLE",
                languages=langs,
                availability=states,
                resources=resources,
            )
        return result

    def available_languages(self, document_type=APP_FORM_TYPE):
        return self.available_document_types()[document_type]["languages"]
