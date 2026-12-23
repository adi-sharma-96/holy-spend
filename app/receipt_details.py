"""Collect unresolved receipt details before writing a new purchase or original."""

from app.errors import ValidationReferenceError
from app.measurements import normalize_unit
from app.plugin_models import ExpenseDraftInput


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
    problems: list[str] = []
    if not (draft.merchant_name_raw or draft.merchant_name_normalized or "").strip():
        problems.append("merchant")
    if "currency" not in draft.model_fields_set:
        problems.append("currency")
    if not draft.items:
        problems.append("purchased items or a bill or service line")
    for index, item in enumerate(draft.items, 1):
        missing = []
        name = item.normalized_name
        if not (item.raw_name or name or item.interpreted_name or "").strip():
            missing.append("line description")
        if item.unit and not normalize_unit(item.unit):
            missing.append("valid unit")
        if item.package_value is not None:
            if not normalize_unit(item.package_unit):
                missing.append("package unit")
            if item.quantity is not None and (item.quantity <= 0 or item.quantity % 1):
                missing.append("number of packages")
        if item.measured_value is not None and not normalize_unit(item.measured_unit):
            missing.append("valid measured unit")
        if item.unit_price_basis_value is not None:
            basis = normalize_unit(item.unit_price_basis_unit)
            if not basis:
                missing.append("valid unit price basis")
        if missing:
            problems.append(f"Line {index} ({name or item.raw_name or 'unnamed'}): " + ", ".join(missing))
    if problems:
        raise MissingReceiptDetails(problems)
