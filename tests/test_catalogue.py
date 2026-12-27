from typing import Any

import pytest

from app.catalogue import compare, merchant, resolve
from scripts.catalogue_audit import digest, index, scan
from scripts.catalogue_replay import observations
from scripts.catalogue_sandbox import Sandbox

Row = dict[str, Any]


def fixture(n: int) -> Row:
    name = "Meadow Unsweetened Soy 1.89 L"
    evidence = {
        k: {"source": "user_confirmed", "source_text": name}
        for k in ("identity", "brand", "product_type", "package_size", "package_count")
    }
    return dict(
        id=str(n),
        transaction_id=f"purchase-{n}",
        user_id="owner",
        evidence_revision=1,
        item_role="purchase",
        status="confirmed",
        transaction_type="expense",
        currency="CAD",
        normalized_name=name,
        raw_name="SOY" if n % 2 else "MDW SOY",
        product_identity_key=None,
        product_type_key="soy",
        variant_id=None,
        concept_id=None,
        normalized_unit="L",
        price="2",
        brand="Meadow",
        package_value="1.89",
        package_unit="L",
        taxonomy_key="food_dining.groceries.dairy_alternatives.soy",
        field_provenance=evidence,
        classification_review_status="reviewed",
        merchant="Shop",
        supporting_evidence_available=True,
        alias_targets=0,
        review_decision=None,
    )


def test_display() -> None:
    assert (
        resolve({"brand": "Lee's", "normalized_name": "Lee’s Lee's Crème + 2x500ml"}).label == "Lee's Crème + 2x500 mL"
    )
    assert resolve({"brand": "Peak", "normalized_name": "Peaky Tea"}).label == "Peak Peaky Tea"
    assert resolve({"brand": "Pure Nutrition", "normalized_name": "Pure Whey"}).label == "Pure Nutrition Pure Whey"
    assert compare("Café  3.25% 1.00kg") == compare("Café 3.25% 1 kg")
    assert merchant("One Shop", "One Shopp")[1]
    assert merchant("Lee’s  Market", "Lee's Market") == ("Lee's Market", False)
    r = {**fixture(1), "product_identity_key": "meadow-2pct", "normalized_name": "Plain 3%", "raw_name": "Plain 2.0%"}
    old = digest(r)
    p = resolve(r)
    assert "2%" in p.label and p.conflicts and digest(r) == old
    assert resolve({**r, "normalized_name": "New"}).reference == p.reference
    assert resolve({**r, "user_id": "other"}).reference != p.reference
    assert "3%" in resolve({**r, "raw_name": "Plain 3.25%"}).label
    assert "3%" in resolve({**r, "raw_name": "Plain"}).label


@pytest.mark.parametrize(
    "left,right",
    [
        ("Banana", "Fairtrade Banana"),
        ("Organic", "Conventional"),
        ("Vine Tomatoes", "Tomatoes"),
        ("Broccoli Crowns", "Broccoli"),
        ("Jumbo", "Standard"),
        ("Loose", "Bagged"),
        ("Kiwi each", "Kiwi kg"),
        ("Okra", "Bhindi"),
        ("Peeled Garlic", "Garlic"),
        ("Walnuts 175g", "Walnuts 500g"),
        ("Bread White", "Bread Rye"),
        ("Greek", "Dahi"),
        ("Lactose Free", "Protein"),
        ("Brown A", "White B"),
        ("Iron 28mg", "Iron 30mg"),
        ("Regular Fuel", "Premium Fuel"),
        ("Soap", "Soap +"),
    ],
)
def test_distinctions(left: str, right: str) -> None:
    assert compare(left) != compare(right)


def test_reviewed_link_and_reversal() -> None:
    rows = [fixture(i) for i in range(4)]
    rows[2]["package_value"] = "0.946"
    rows[3]["field_provenance"]["package_size"]["source"] = "historical_inference"
    _, changes, _ = scan(rows, {"series_candidates": {}})
    assert [c["item"] for c in changes] == ["0", "1"]
    sandbox = Sandbox("owner", rows)
    keys = [c["change_id"] for c in changes]
    with pytest.raises(ValueError, match="approval"):
        sandbox.rehearse(changes, keys, commit=True, approvals=frozenset(digest((c, False)) for c in changes))
    approved = [{**c, "approval": "approved"} for c in changes]

    def execute(selected: list[str], *, reverse: bool = False, commit: bool = True) -> int:
        return sandbox.rehearse(
            approved,
            selected,
            reverse=reverse,
            commit=commit,
            approvals=frozenset(digest((c, reverse)) for c in approved if c["change_id"] in selected),
        )

    with pytest.raises(ValueError):
        sandbox.rehearse(approved, keys, commit=True)
    assert execute(keys, commit=False) == 2
    assert sandbox.db.execute("select count(*) from events").fetchone() == (0,)
    with pytest.raises(ValueError):
        execute([])
    approved[1]["owner"] = "foreign"
    with pytest.raises(ValueError):
        execute(keys)
    approved[1]["owner"] = "owner"
    assert execute(keys[:1]) == 1
    assert execute(keys[:1]) == 0
    assert execute(keys[:1], reverse=True) == 1
    assert sandbox.db.execute("select product from records where id='0'").fetchone() == (None,)
    execute(keys[1:])
    sandbox.db.execute("update records set revision=revision+1 where id='1'")
    sandbox.db.commit()
    with pytest.raises(ValueError):
        execute(keys[1:], reverse=True)
    for field, value in [
        ("currency", "USD"),
        ("transaction_type", "refund"),
        ("transaction_id", "purchase-0"),
        ("review_decision", "deferred"),
        ("alias_targets", 2),
        ("normalized_unit", "kg"),
        ("user_id", "other"),
    ]:
        assert not any(
            c["action"] == "proposed link"
            for c in scan([rows[0], {**rows[1], field: value}], {"series_candidates": {}})[1]
        )


def test_page_drift() -> None:
    page = {"total": 2, "limit": 1, "offset": 0, "transactions": [{"id": "a"}]}
    for pages in ([page], [page, page], [page, {**page, "offset": 1}], [page, {**page, "total": 3, "offset": 1}]):
        with pytest.raises(ValueError):
            index(pages)


def test_registry_survives_membership_and_label_changes() -> None:
    registry: Row = {}

    def links(rows: list[Row]) -> set[str]:
        return {
            c["proposed"] for c in scan(rows, {"series_candidates": {}}, registry)[1] if c["action"] == "proposed link"
        }

    rows = [fixture(i) for i in range(3)]
    original = links(rows[:2])
    assert len(original) == 1
    assert links(rows) == original
    assert links(rows[1:]) == original
    rows[0].update(normalized_name="Updated display", raw_name="NEW SPELLING")
    assert links(rows[:1]) == original
    rows[0]["product_identity_key"] = next(iter(original))
    assert links(rows) == original
    assert not links(rows[:1])
    assert links([{**r, "user_id": "other"} for r in rows[1:]]).isdisjoint(original)
    assert links([{**r, "package_value": "0.946"} for r in rows[1:]]).isdisjoint(original)


def test_unknown_is_not_an_owner_question() -> None:
    row = {**fixture(0), "field_provenance": {}}
    diff, _, questions = scan([row], {"series_candidates": {"0": "existing"}})
    assert not questions and diff[0]["old_series"] == "existing"


def test_multipack_totals_are_not_conflicts() -> None:
    from app.catalogue import matches_pack

    assert matches_pack("270 g, 6 ct", "270", "g")
    assert matches_pack("454 g (1 lb)", "1", "lb")
    assert not matches_pack("270 g, 6 ct, 300 g", "270", "g")
    assert not matches_pack("1 L / 2 kg", "1", "L")
    row = {**fixture(1), "normalized_name": "Beverage 6 x 946 mL", "package_value": "5.676"}
    assert not resolve(row).conflicts
    assert resolve({**row, "package_value": "0.946"}).conflicts
    assert resolve({**row, "package_unit": "kg"}).conflicts


@pytest.mark.parametrize("marker", [True, False, None])
def test_empty_storage_marker_preserves_explicit_unknowns(marker: bool | None) -> None:
    unknown = {"identity": {"source": "unknown"}}
    row = {
        **fixture(0),
        "field_provenance": unknown,
        "stored_evidence_empty": marker,
        "taxonomy_node_key": "grocery",
        "normalized_unit_price_amount": "1",
    }
    tx = {
        "id": "t",
        "items": [row],
        "transaction_date": "2025-01-01",
        "created_at": "2025-01-01",
        "merchant_name_normalized": "Shop",
        "status": "confirmed",
        "transaction_type": "expense",
        "currency": "CAD",
        "adjustments": [],
    }
    details = [{"transaction": tx}]
    assert observations(details, "owner")[0]["field_provenance"] == ({} if marker else unknown)
    assert row["field_provenance"] == unknown
    if marker:
        row["field_provenance"] = {"identity": {"source": "user_confirmed"}}
        with pytest.raises(ValueError, match="contradictory"):
            observations(details, "owner")


def test_conflicting_targets_and_prior_decisions_block_new_links() -> None:
    a, b, c = [fixture(i) for i in range(3)]
    for decision in ("rejected", "deferred", "reversed"):
        _, changes, _ = scan([a, {**b, "review_decision": decision}], {"series_candidates": {}})
        assert not any(change["action"] == "proposed link" for change in changes)
    _, changes, _ = scan(
        [{**a, "product_identity_key": "one"}, {**b, "product_identity_key": "two"}, c], {"series_candidates": {}}
    )
    assert not any(change["action"] == "proposed link" for change in changes)


@pytest.mark.parametrize(
    "field,value",
    [
        ("raw_name", "SWEETENED SOY"),
        ("normalized_name", "Meadow Sweetened Soy 1.89 L"),
        ("variant_name", "Sweetened Soy"),
        ("raw_name", "Soy 946 mL"),
        ("raw_name", "Soy 946 mL 1.89 L"),
        ("raw_name", "Soy 2 x 945 mL"),
        ("raw_name", "Soy 3×630mL"),
        ("normalized_name", "Meadow Unsweetened Vanilla Soy 1.89 L"),
        ("normalized_name", "Meadow Unsweetened Pistachio Soy 1.89 L"),
        ("normalized_name", "Meadow Unsweetened Lychee Soy 1.89 L"),
        ("raw_name", "SOY VANILLA"),
        ("package_value", "0.946"),
        ("variant_id", "other"),
        ("alias_targets", 2),
    ],
)
def test_registry_never_outvotes_contradiction(field: str, value: Any) -> None:
    reg: Row = {}
    rows = [fixture(0), fixture(1)]

    def links() -> dict[str, str]:
        return {
            r["item"]: r["proposed"]
            for r in scan(rows, {"series_candidates": {}}, reg)[1]
            if r["action"] == "proposed link"
        }

    original = links()
    assert len(original) == 2
    rows.append({**fixture(2), field: value})
    assert links() == original
    rows[0]["product_identity_key"] = original["0"]
    assert links() == {"1": original["1"]}


def test_pack_structure_and_flavour_require_explicit_support() -> None:
    rows = [fixture(0), fixture(1)]
    baseline: Row = {"series_candidates": {}}
    for row in rows:
        row["normalized_name"] = "Meadow Unsweetened Vanilla Soy 2 x 945 mL"
    assert not any(c["action"] == "proposed link" for c in scan(rows, baseline)[1])
    for row in rows:
        row["field_provenance"]["identity"]["source_text"] = row["normalized_name"]
    registry: Row = {}
    assert len([c for c in scan(rows, baseline, registry)[1] if c["action"] == "proposed link"]) == 2
    for name in ("Meadow Unsweetened Soy 2 x 945 mL", "Meadow Unsweetened Vanilla Soy 1.89 L",
                 "Meadow Unsweetened Vanilla Soy 3 x 630 mL"):
        changed = {**rows[0], "normalized_name": name}
        assert not any(c["action"] == "proposed link" for c in scan([changed], baseline, registry)[1])


def test_missing_support_is_not_zero() -> None:
    rows = [fixture(0), fixture(1)]
    rows[1]["supporting_evidence_available"] = False
    rows[1].pop("alias_targets")
    assert not scan(rows, {"series_candidates": {}})[1]
    assert len(scan(rows, {"series_candidates": {}}, hypothetical=True)[1]) == 2


def test_percentage_must_be_resolved_and_rendered() -> None:
    row = {
        **fixture(0),
        "raw_name": "Brand 2.0%",
        "normalized_name": "Brand 3% 1.89 L",
        "product_identity_key": "plain-325pct",
    }
    diff = scan([row], {"series_candidates": {}})[0][0]
    assert diff["action"] == "manual review" and "3%" in diff["after"]
    row["product_identity_key"] = "plain-2pct"
    diff = scan([row], {"series_candidates": {}})[0][0]
    assert diff["action"] == "display-only fix" and "2%" in diff["after"]


def test_imperial_label_rounding() -> None:
    row = {**fixture(0), "normalized_name": "Apples 3 lb", "package_value": "1361", "package_unit": "g"}
    assert resolve(row).label.endswith("3 lb") and not resolve(row).conflicts
    assert resolve({**row, "package_value": "1360"}).conflicts
    assert not resolve({**row, "normalized_name": "Apples 3 x 1 lb"}).conflicts


def test_listing_past_two_hundred() -> None:
    from scripts.catalogue_audit import listing

    pages = [
        {"total": 405, "offset": n, "limit": 200, "transactions": [{"id": str(i)} for i in range(n, min(n + 200, 405))]}
        for n in (0, 200, 400)
    ]
    assert len(listing({"pages": pages})) == 405
    with pytest.raises(ValueError):
        listing([pages[0], pages[2]])


def test_projection_is_complete_and_revision_bound() -> None:
    from uuid import uuid4

    item_id = str(uuid4())
    line = {**fixture(0), "id": item_id, "taxonomy_node_key": "grocery", "normalized_unit_price_amount": "1"}
    line.pop("alias_targets")
    tx = {
        "id": "t",
        "items": [line],
        "transaction_date": "2025-01-01",
        "created_at": "2025-01-01",
        "merchant_name_normalized": "Shop",
        "status": "confirmed",
        "transaction_type": "expense",
        "currency": "CAD",
        "adjustments": [],
    }
    proof = {"id": item_id, "alias_targets": 0, "review_decision": None, "evidence_revision": 1}
    assert "alias_targets" not in observations([{"transaction": tx}], "owner")[0]
    check = observations([{"transaction": tx, "catalogue_evidence": [proof]}], "owner")[0]
    assert check["supporting_evidence_available"] and check["alias_targets"] == 0
    for records in ([], [proof, proof], [{**proof, "id": str(uuid4())}], [{**proof, "evidence_revision": 2}]):
        with pytest.raises(ValueError):
            observations([{"transaction": tx, "catalogue_evidence": records}], "owner")


def test_frozen_dashboard_preserves_alias_and_decision_vetoes() -> None:
    from datetime import date

    from scripts.catalogue_replay import replay

    rows = [
        {
            **fixture(n),
            "raw_name": "Soy",
            "transaction_date": date(2025, 1, n + 1),
            "item_role": "purchase",
            "line_total_amount": "3",
            "quantity": "1",
            "unit": "each",
            "measured_value": None,
            "measured_unit": None,
            "unit_price_amount": None,
            "unit_price_basis_value": None,
            "normalized_price_is_estimated": False,
        }
        for n in range(2)
    ]

    def products() -> int:
        return int(replay(rows, date(2025, 1, 3))["basket"]["CAD"]["product_count"])

    assert products() == 1
    rows[0]["alias_targets"] = 2
    assert products() == 0
    rows[0].update(alias_targets=0, review_decision="rejected")
    assert products() == 0


def test_incompatible_registry_target_is_not_reused() -> None:
    registry: Row = {}
    rows = [fixture(0), fixture(1)]
    scan(rows, {"series_candidates": {}}, registry)
    fingerprint = next(iter(registry))
    registry[fingerprint] = "meadow-sweetened-soy"
    assert not scan(rows, {"series_candidates": {}}, registry)[1]
    registry[fingerprint] = "prior-key"
    different = {**fixture(3), "variant_id": "other", "product_identity_key": "prior-key"}
    assert not scan([*rows, different], {"series_candidates": {}}, registry)[1]
