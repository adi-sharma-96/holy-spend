from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from app.measurements import normalize_unit
from app.product_evidence import TRUSTED_MEASUREMENTS, ItemEvidence


def _finite(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def purchase_measurement(
    row: Mapping[str, Any], evidence: ItemEvidence, *, containers: bool = False,
) -> tuple[Decimal | None, str | None, str | None]:
    value = row.get("measured_value")
    unit = row.get("measured_unit")
    if value is not None:
        if evidence.measured_value.source not in TRUSTED_MEASUREMENTS:
            return None, None, "unverified_measurement"
    elif row.get("package_value") is not None:
        if evidence.package_size.source not in TRUSTED_MEASUREMENTS:
            return None, None, "unverified_package_size"
        count = _finite(row.get("quantity"))
        count_unit = normalize_unit(row.get("unit"))
        if containers and str(row.get("unit")).strip().casefold() in {"package", "carton", "pack", "tub"}:
            count_unit = normalize_unit("each")
        if containers and row.get("unit") and count_unit is None:
            return None, None, "unknown_package_unit"
        if (count is None or count <= 0 or count != count.to_integral_value()
                or evidence.package_count.source not in TRUSTED_MEASUREMENTS
                or (row.get("unit") is not None and (count_unit is None or count_unit.normalized_unit != "each"))):
            return None, None, "unverified_package_count"
        value = (_finite(row["package_value"]) or Decimal(0)) * count
        unit = row.get("package_unit")
    elif evidence.quantity.source in TRUSTED_MEASUREMENTS:
        value = row.get("quantity")
        unit = row.get("unit")
    measurement = _finite(value)
    definition = normalize_unit(unit)
    if measurement is None or measurement <= 0 or definition is None:
        return None, None, "missing_physical_quantity"
    total = measurement * definition.factor
    dimension = definition.normalized_unit
    if dimension == "each" and total != total.to_integral_value():
        return None, None, "invalid_count"
    # A second description must agree. Never multiply a measured total again.
    if row.get("measured_value") is not None and row.get("package_value") is not None:
        packed, packed_unit, error = purchase_measurement(
            {**row, "measured_value": None}, evidence, containers=containers
        )
        if error or (packed, packed_unit) != (total, dimension):
            return None, None, "conflicting_measurements"
    elif row.get("measured_value") is not None and row.get("quantity") is not None:
        other = normalize_unit(row.get("unit"))
        count = _finite(row["quantity"])
        if not count or count <= 0:
            return None, None, "invalid_count"
        if (other and (other.normalized_unit != "each" or dimension == "each")
                and (other.normalized_unit, count * other.factor) != (dimension, total)):
            return None, None, "conflicting_measurements"
    return total, dimension, None
