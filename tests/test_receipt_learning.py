from typing import Any

import pytest

from app.receipt_learning import identifier, key, resolve, scope


def milk(**updates: Any) -> dict[str, Any]:
    row: dict[str, Any] = dict(
        id="1",
        raw_name="SOY",
        normalized_name="Unsweetened Soy",
        product_type_key="soy",
        brand="Farm",
        package_value=1890,
        package_unit="ml",
        field_provenance={"package_size": {"source": "observed_receipt"}},
    )
    return {**row, **updates}


def test_memory_is_explicit_and_collision_suspends() -> None:
    a = milk(product_identity_key="farm-soy", decision="remember")
    assert resolve(milk(), [a])["state"] == "strong"
    assert resolve(milk(), [{**a, "decision": "once"}])["state"] == "suggested"
    b = {**a, "id": "2", "package_value": 946}
    assert resolve(milk(package_value=None), [a, b])["state"] == "ambiguous"
    assert resolve(milk(), [a, b])["proposed"]["anchor_id"] == "1"
    assert resolve(milk(field_provenance={}), [a])["state"] == "suggested"
    assert resolve(milk(package_value=1.89, package_unit="l"), [a])["state"] == "strong"


@pytest.mark.parametrize(
    "left,right",
    [
        ("vanilla", "unsweetened"),
        ("regular", "protein"),
        ("regular", "lactose free"),
        ("dahi", "Greek"),
        ("2%", "3.25%"),
        ("white sandwich", "multigrain"),
        ("apple", "pear"),
        ("fairtrade", "plain"),
        ("jumbo", "standard"),
        ("loose", "bagged"),
        ("medium pomegranate", "other fruit"),
        ("87", "91"),
        ("2 x 945 ml", "1.89 l"),
        ("cleaner", "detergent"),
    ],
)
def test_variant_disagreement(left: str, right: str) -> None:
    a = milk(normalized_name=left, decision="remember", product_identity_key="fixture")
    assert resolve(milk(normalized_name=right), [a])["proposed"] is None


def test_identifier_scope_and_reuse() -> None:
    def coded(value: str) -> dict[str, Any]:
        return milk(field_provenance={"identity": {"source": "observed_receipt", "source_ref": value}})

    assert identifier(coded("gtin:4006381333931"))
    assert not identifier(coded("gtin:4006381333932"))
    assert not identifier(coded("plu:4011"))
    a = milk(**coded("sku:012"))
    a.update(decision="remember", product_identity_key="abc", package_value=None)
    assert resolve({**a, "raw_name": "NEW"}, [a])["state"] == "strong"
    assert resolve(coded("sku:012"), [a, {**a, "product_identity_key": "def"}])["state"] == "ambiguous"
    assert scope({"merchant_name_raw": "A"}) != scope({"merchant_name_raw": "A", "purchase_channel": "delivery"})
    assert key("2.0% +") != key("20")
    assert resolve(milk(unit="kg"), [{**a, "unit": "each"}])["state"] == "conflicting"
    assert resolve({"id": "service"}, [])["state"] == "unknown"


@pytest.mark.parametrize("raw", ["PROTEIN", "2 x 945 mL", "Vanilla", "Fairtrade", "3.25%"])
def test_reused_identifier_does_not_override_receipt_markers(raw: str) -> None:
    source = {"source": "observed_receipt", "source_ref": "sku:ABC"}
    anchor = milk(
        product_identity_key="farm", decision="remember", package_value=None, field_provenance={"identity": source}
    )
    incoming = {**anchor, "raw_name": raw, "product_identity_key": None}
    assert resolve(incoming, [anchor])["state"] == "conflicting"


def test_provenance_fixed_pack_and_catch_weight() -> None:
    a = milk(product_identity_key="farm", decision="remember")
    guessed = milk()
    guessed["field_provenance"].update(
        {f: {"source": "historical_inference"} for f in ("brand", "identity", "product_type")}
    )
    assert resolve(guessed, [a])["state"] != "strong"
    assert resolve(milk(measured_value=946, measured_unit="ml"), [a])["state"] == "conflicting"
    assert resolve(milk(brand=None, normalized_name=None, product_type_key=None), [a])["state"] == "strong"
    loose = milk(package_value=None, measured_value=350, measured_unit="g")
    assert resolve(loose, [{**loose, "measured_value": 380, "product_identity_key": "loose"}])["state"] == "suggested"
