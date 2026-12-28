"""Single original purchase facts. Classification is resolved after replay detection."""
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.errors import ValidationReferenceError
from app.models import AliasResolveItem, PurchaseChannel, TaxonomyClassificationSource
from app.normalization import normalize_lookup_text
from app.plugin_models import ExpenseDraftInput
from app.product_evidence import TRUSTED_MEASUREMENTS, ItemEvidence
from app.product_types import matches_label, taxonomy_type
from app.repositories import TaxonomyRepository, TransactionRepository

UNKNOWN = "unclassified.needs_review"


class ReceiptLine(BaseModel):
    model_config = ConfigDict(extra="forbid")

    raw_name: str = Field(min_length=1)
    line_total_amount: Decimal
    normalized_name: str | None = None
    product_type: str | None = Field(default=None, description="Specific product type, e.g. Apples, if known")
    brand: str | None = None
    quantity: Decimal | None = None
    unit: str | None = None
    measured_value: Decimal | None = None
    measured_unit: str | None = None
    package_value: Decimal | None = None
    package_unit: str | None = None
    unit_price_amount: Decimal | None = None
    unit_price_basis_value: Decimal | None = None
    unit_price_basis_unit: str | None = None
    line_subtotal_amount: Decimal | None = None
    line_discount_amount: Decimal | None = None
    line_tax_amount: Decimal | None = None
    line_fee_amount: Decimal | None = None
    field_provenance: ItemEvidence = Field(default_factory=ItemEvidence)


class RoutineReceipt(BaseModel):
    draft_only: bool = False
    model_config = ConfigDict(extra="forbid")

    merchant_name_raw: str = Field(min_length=1)
    transaction_date: date
    currency: str
    total_amount: Decimal = Field(gt=0)
    items: list[ReceiptLine] = Field(min_length=1)
    purchase_channel: PurchaseChannel = PurchaseChannel.UNKNOWN
    provider_key: str | None = None
    receipt_number: str | None = None
    subtotal_amount: Decimal | None = None
    tax_amount: Decimal | None = None
    fee_amount: Decimal | None = None
    discount_amount: Decimal | None = None
    tip_amount: Decimal | None = None
    deposit_amount: Decimal | None = None
    rounding_amount: Decimal | None = None

    def draft(self) -> ExpenseDraftInput:
        return ExpenseDraftInput.model_validate({
            **self.model_dump(exclude={"items", "receipt_number", "draft_only"}),
            "source_type": "receipt", "ingestion_method": "receipt",
            "merchant_name_normalized": normalize_lookup_text(self.merchant_name_raw),
            "receipt": {"receipt_number": self.receipt_number},
            "items": [{
                **line.model_dump(exclude={"product_type"}),
                "interpreted_name": line.product_type, "taxonomy_node_key": UNKNOWN,
            } for line in self.items],
        })


def classify(conn: Any, owner: UUID, draft: ExpenseDraftInput) -> ExpenseDraftInput:
    """Use only current assignable leaves. An alias never supplies a product identity."""
    result = draft.model_copy(deep=True)
    aliases = TransactionRepository(conn, owner).resolve_aliases(
        normalize_lookup_text(draft.merchant_name_raw or ""),
        [AliasResolveItem(raw_name=line.raw_name or "") for line in draft.items],
    )
    taxonomy = TaxonomyRepository(conn)
    for line, alias in zip(result.items, aliases, strict=True):
        query = (line.interpreted_name or line.normalized_name or line.raw_name or "").strip()
        matches = {
            node.stable_key for node in taxonomy.search(query).results
            if matches_label(node.name, query)
            and draft.transaction_type in node.allowed_transaction_types
        } if query else set()
        # A unique owner alias for an exact raw label can supply a category
        # when extraction supplied no competing product interpretation.
        if alias.taxonomy_node_key and not matches and not line.interpreted_name and not line.normalized_name:
            try:
                taxonomy.resolve_assignable_node_id(alias.taxonomy_node_key, draft.transaction_type.value)
            except ValidationReferenceError:
                continue
            matches.add(alias.taxonomy_node_key)
        if len(matches) == 1 and (not alias.taxonomy_node_key or alias.taxonomy_node_key in matches):
            line.taxonomy_node_key = next(iter(matches))
            canonical = taxonomy_type(line.taxonomy_node_key)
            if (line.interpreted_name and len(canonical) <= 200
                    and line.field_provenance.product_type.source in TRUSTED_MEASUREMENTS):
                line.product_type_key = canonical
            if alias.taxonomy_node_key:
                line.classification_source = TaxonomyClassificationSource.ALIAS
    return result
