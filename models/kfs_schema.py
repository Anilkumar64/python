"""Validation of Salesforce disclosures and ordered repayment rows."""

from datetime import datetime
from decimal import Decimal, InvalidOperation
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from models.schemas import Language

Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.-]{1,100}$")]
Amount = Annotated[
    Decimal, Field(ge=0, max_digits=18, decimal_places=2, allow_inf_nan=False)
]
SignedAmount = Annotated[
    Decimal, Field(max_digits=18, decimal_places=2, allow_inf_nan=False)
]
Rate = Annotated[
    Decimal, Field(ge=0, max_digits=18, decimal_places=10, allow_inf_nan=False)
]


def calendar_date(value):
    for pattern, fmt in (
        (r"[0-9]{2}/[0-9]{2}/[0-9]{4}", "%d/%m/%Y"),
        (r"[0-9]{4}-[0-9]{2}-[0-9]{2}", "%Y-%m-%d"),
        (r"[0-9]{2}-[0-9]{2}-[0-9]{4}", "%d-%m-%Y"),
    ):
        if re.fullmatch(pattern, value):
            return datetime.strptime(value, fmt).date()
    raise ValueError("invalid calendar date")


def money_input(value):
    if isinstance(value, bool):
        raise ValueError("invalid amount")
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError("invalid amount") from None
    if not amount.is_finite() or abs(amount.adjusted()) > 32:
        raise ValueError("invalid decimal magnitude")
    return amount


class RepaymentRow(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    installment_no: int = Field(strict=True, ge=1)
    date: str
    outstanding_principal: Amount
    principal: Amount
    interest: Amount
    total: Amount

    @field_validator(
        "principal", "interest", "total", "outstanding_principal", mode="before"
    )
    @classmethod
    def monetary_value(cls, value):
        return None if value is None else money_input(value)

    @model_validator(mode="after")
    def validate_row(self):
        if self.date is not None:
            calendar_date(self.date)
        return self


class KfsData(BaseModel):
    model_config = ConfigDict(extra="allow", str_max_length=4096)
    borrower_name: str = Field(min_length=1)
    sanctioned_loan_amount: Amount
    date_of_kfs: str | None = None
    schedule_as_of_date: str | None = None
    commencement_of_repayment: str | None = None
    number_of_epis: int | None = Field(None, ge=1)
    interest_rate: Rate | None = None
    annual_percentage_rate: Rate | None = None
    epi_amount: Amount | None = None
    processing_fee: Amount | None = None
    insurance_charges: Amount | None = None
    hdfc_life_insurance: Amount | None = None
    tata_aig_insurance: Amount | None = None
    valuation_fees: Amount | None = None
    stamp_duty: Amount | None = None
    pdd_charges: Amount | None = None
    documentation_charges: Amount | None = None
    cpp_charges: Amount | None = None
    broken_period_interest: SignedAmount | None = None
    other_charges: Amount | None = None
    total_interest_amount: Amount | None = None
    total_fees_payable: Amount | None = None
    fees_payable_to_tcl: Amount | None = None
    fees_payable_to_third_party: Amount | None = None
    total_gst: Amount | None = None
    net_disbursed_amount: Amount | None = None
    total_amount_to_be_paid: Amount | None = None

    @model_validator(mode="before")
    @classmethod
    def check_disclosures(cls, data):
        if not isinstance(data, dict):
            return data
        normalized = {}
        for key, value in data.items():
            if isinstance(value, str) and not value.strip():
                value = None
            if (
                isinstance(value, (dict, list))
                or isinstance(value, str)
                and len(value) > 4096
            ):
                raise ValueError("invalid scalar disclosure")
            if (
                key in cls.model_fields
                and key
                not in (
                    "borrower_name",
                    "date_of_kfs",
                    "schedule_as_of_date",
                    "commencement_of_repayment",
                    "number_of_epis",
                )
                and value is not None
            ):
                value = money_input(value)
                if key != "broken_period_interest" and value < 0:
                    raise ValueError("invalid amount")
            if key == "number_of_epis" and isinstance(value, bool):
                raise ValueError("invalid count")
            if (
                key
                in ("date_of_kfs", "schedule_as_of_date", "commencement_of_repayment")
                and value is not None
            ):
                if not isinstance(value, str):
                    raise ValueError("invalid date")
                calendar_date(value)
            normalized[key] = value
        return normalized


class KfsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    requestId: Identifier
    recordId: Identifier
    sourceSystem: str | None = Field("SALESFORCE", max_length=64)
    formType: Literal["TW_KFS"] = "TW_KFS"
    language: Language
    data: KfsData
    number_of_installments: int = Field(ge=1, strict=True)
    repaymentSchedule: list[RepaymentRow] = Field(min_length=1)

    @field_validator("language", mode="before")
    @classmethod
    def lower_language(cls, value):
        return value.strip().lower() if isinstance(value, str) else value

    @model_validator(mode="after")
    def check_schedule_consistency(self):
        from settings import MAX_KFS_ROWS

        rows = self.repaymentSchedule
        if len(rows) != self.number_of_installments or len(rows) > MAX_KFS_ROWS:
            raise ValueError("invalid schedule length")
        if self.data.number_of_epis is not None and self.data.number_of_epis != len(
            rows
        ):
            raise ValueError("inconsistent disclosure count")
        previous = None
        for seq, row in enumerate(rows, 1):
            if row.installment_no != seq:
                raise ValueError("invalid schedule order")
            if row.date is None:
                continue
            due = calendar_date(row.date)
            if previous is not None and previous >= due:
                raise ValueError("invalid schedule order")
            previous = due
        return self

    def check_balances(self, rule, total_rule, monthly_due_day=None):
        """Both opening and closing balance conventions exist. Select through approval."""
        from services.errors import DocumentError

        if rule not in (
            "opening_principal",
            "closing_principal",
            "no_recurrence",
        ) or total_rule not in ("principal_plus_interest", "supplied_total"):
            raise DocumentError(
                "MAPPING_INVALID", "Unknown approved schedule rule.", 409
            )
        if total_rule == "principal_plus_interest" and any(
            row.total != row.principal + row.interest
            for row in self.repaymentSchedule
            if None not in (row.total, row.principal, row.interest)
        ):
            raise DocumentError(
                "INVALID_REPAYMENT_SCHEDULE", "Repayment total is inconsistent."
            )
        if monthly_due_day is not None:
            cycle_start = None
            for row in self.repaymentSchedule:
                if row.date is None:
                    continue
                due = calendar_date(row.date)
                origin = due.year * 12 + due.month - row.installment_no
                if (
                    due.day != monthly_due_day
                    or cycle_start is not None
                    and origin != cycle_start
                ):
                    raise DocumentError(
                        "INVALID_REPAYMENT_SCHEDULE",
                        "Dates differ from the approved monthly cycle.",
                    )
                cycle_start = origin
        for previous, current in zip(
            self.repaymentSchedule, self.repaymentSchedule[1:]
        ):
            if rule == "no_recurrence":
                return
            principal = (
                previous.principal if rule == "opening_principal" else current.principal
            )
            if None in (
                previous.outstanding_principal,
                current.outstanding_principal,
                principal,
            ):
                continue
            if (
                previous.outstanding_principal - principal
                != current.outstanding_principal
            ):
                raise DocumentError(
                    "INVALID_REPAYMENT_SCHEDULE", "Outstanding balance is inconsistent."
                )


class SalesforceRepaymentRow(RepaymentRow):
    """Salesforce includes the columns even when their values are pending."""

    date: str | None
    outstanding_principal: Amount | None
    principal: Amount | None
    interest: Amount | None
    total: Amount | None


class SalesforceKfsData(KfsData):
    borrower_name: str | None = Field(min_length=1)
    sanctioned_loan_amount: Amount | None


class SalesforceKfsRequest(KfsRequest):
    recordId: Identifier | None
    data: SalesforceKfsData
    repaymentSchedule: list[SalesforceRepaymentRow] = Field(min_length=1)
