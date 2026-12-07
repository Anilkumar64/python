"""Shared Salesforce and rendering rules for the two-wheeler KFS."""

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field


class ProductTerms(BaseModel):
    currency: str
    frequency: str
    rate_type: str
    monthly_due_day: int = Field(strict=True, ge=1, le=31)


class Product(BaseModel):
    version: Literal[1]
    terms: ProductTerms
    fields: dict[str, str]
    repayment_fields: dict[str, str]
    additional_processing_fee_label: str


PRODUCT = Product.model_validate_json(
    (Path(__file__).resolve().parents[1] / "config/kfs_product.json").read_bytes()
)
