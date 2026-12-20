"""Collect unresolved receipt details before writing a new purchase or original."""
from app.errors import ValidationReferenceError
from app.measurements import normalize_unit
from app.plugin_models import ExpenseDraftInput
from app.price_watch import TRACKABLE_PREFIXES
from app.product_evidence import TRUSTED_MEASUREMENTS
from app.repeat_products import loose_product, measurement_fields, specific_type


class MissingReceiptDetails(ValidationReferenceError):
    def __init__(self, problems: list[str]) -> None:
        self.problems = problems
        super().__init__(
            "Receipt not saved. Recheck the receipt, then ask once for all remaining details. "
            + " | ".join(problems)
        )


def require_receipt_details(draft: ExpenseDraftInput) -> None:
    if draft.transaction_type != "expense":
        return
    if not draft.items:
        raise MissingReceiptDetails(["Add the purchased items or a classified bill or service line"])
    problems = []
    for index, item in enumerate(draft.items, 1):
        key = item.taxonomy_node_key or item.category_slug or ""
        if item.item_role != "purchase":
            continue
        if key == "uncategorized" or key.startswith("unclassified."):
            problems.append(f"Line {index}: identify and classify the purchased item")
            continue
        if not key.startswith(TRACKABLE_PREFIXES):
            continue
        missing = []
        name = (item.normalized_name or "").strip()
        if not (item.raw_name or "").strip() or not name:
            missing.append("receipt text and product name")
        if not specific_type(key, name) or item.classification_review_status == "needs_review":
            missing.append("specific product type")
        if not loose_product(key) and not (item.brand or "").strip():
            missing.append("brand")
        required = {"identity", "product_type", *measurement_fields(item.model_dump())}
        if item.brand:
            required.add("brand")
        if item.package_value is not None:
            required.update(("package_size", "package_count"))
            if not normalize_unit(item.package_unit):
                missing.append("package unit")
            if not item.quantity or item.quantity <= 0 or item.quantity % 1:
                missing.append("number of packages")
        elif item.measured_value is not None:
            measured = normalize_unit(item.measured_unit)
            if not measured or (measured.normalized_unit == "each" and not loose_product(key)):
                missing.append("weight, volume or pack size")
        else:
            unit = normalize_unit(item.unit)
            if not unit or not item.quantity or item.quantity <= 0:
                missing.append("quantity and unit or pack size")
            elif not loose_product(key) and unit.normalized_unit == "each":
                missing.append("pack size")
        if item.unit_price_basis_value is not None:
            basis = normalize_unit(item.unit_price_basis_unit)
            physical = normalize_unit(item.measured_unit or item.package_unit or item.unit)
            if not basis or not physical or basis.normalized_unit != physical.normalized_unit:
                missing.append("consistent unit price basis")
        unknown = sorted(field for field in required
                         if getattr(item.field_provenance, field).source not in TRUSTED_MEASUREMENTS)
        if unknown:
            missing.append("receipt or owner evidence for " + ", ".join(unknown))
        if missing:
            problems.append(f"Line {index} ({name or item.raw_name or 'unnamed'}): " + ", ".join(missing))
    if problems:
        raise MissingReceiptDetails(problems)
