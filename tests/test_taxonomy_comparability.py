from pathlib import Path

from app.price_watch import canonical_price_watch_identity
from scripts.compile_taxonomy import load_catalog

ROOT = Path(__file__).resolve().parents[1]


def test_named_fruits_and_yogurt_types_are_distinct_comparison_groups() -> None:
    catalog = load_catalog(ROOT / "taxonomy/v2/taxonomy.yaml")
    nodes = {node.stable_key: node for node in catalog.nodes}
    suffixes = (
        "produce.vegetables.nightshades.green_bell_peppers",
        "produce.fruit.tropical.kiwis",
        "produce.fruit.tropical.lychees",
        "produce.fruit.tropical.rambutans",
        "produce.fruit.tropical.dragon_fruit",
        "produce.fruit.tropical.passion_fruit",
        "produce.fruit.tropical.pomegranates",
        "dairy_eggs.yogurt_fermented.greek_yogurt.plain",
        "dairy_eggs.yogurt_fermented.greek_yogurt.flavoured",
        "dairy_eggs.yogurt_fermented.regular_yogurt.plain",
        "dairy_eggs.yogurt_fermented.regular_yogurt.flavoured",
        "dairy_eggs.yogurt_fermented.dahi",
        "dairy_eggs.yogurt_fermented.skyr",
    )
    identities = set()
    for suffix in suffixes:
        node = nodes[f"food_dining.groceries.{suffix}"]
        assert node.is_assignable
        result = canonical_price_watch_identity("receipt text", node.stable_key, node.name, "kg")
        assert result is not None
        identities.add(result.key)
    assert len(identities) == len(suffixes)


def test_unknown_and_legacy_buckets_never_become_comparison_products() -> None:
    for suffix in (
        "produce.fruit.tropical.tropical_other",
        "dairy_eggs.yogurt_fermented.yogurt",
        "dairy_eggs.yogurt_fermented.greek_yogurt",
        "dairy_eggs.yogurt_fermented.greek_yogurt.unspecified",
        "dairy_eggs.yogurt_fermented.regular_yogurt",
    ):
        assert canonical_price_watch_identity(
            "tempting specific name", f"food_dining.groceries.{suffix}", "Generic bucket", "kg"
        ) is None


def test_upgrade_seeds_the_same_catalog_as_clean_install() -> None:
    migration = (ROOT / "supabase/migrations/0030_specific_fruit_and_yogurt.sql").read_text()
    migration += (ROOT / "supabase/migrations/0034_specific_grains_and_frozen_produce.sql").read_text()
    migration += (ROOT / "supabase/migrations/0041_pomegranates.sql").read_text()
    catalog = load_catalog(ROOT / "taxonomy/v2/taxonomy.yaml")
    migration += (ROOT / "supabase/migrations/0044_green_bell_peppers.sql").read_text()
    migration += (ROOT / "supabase/migrations/0046_grocery_reporting_leaves.sql").read_text()
    assert catalog.content_hash in migration
    verification = (ROOT / "scripts/verify_p4_rollout.sql").read_text(encoding="utf-8")
    assert f"content_hash='{catalog.content_hash}'" in verification
    for node in catalog.nodes:
        fruit = node.stable_key.endswith((".tropical.kiwis", ".tropical.pomegranates"))
        if fruit or ".yogurt_fermented." in node.stable_key:
            assert str(node.id) in migration


def test_mixed_pepper_and_frozen_produce_buckets_are_not_comparable() -> None:
    cases = (
        ("Thai chilli", "produce.vegetables.nightshades.peppers", "Peppers"),
        ("Green bell pepper", "produce.vegetables.nightshades.peppers", "Peppers"),
        ("Mixed berries", "frozen_food.frozen_produce", "Frozen Produce"),
        ("Green peas", "frozen_food.frozen_produce", "Frozen Produce"),
        ("Shredded coconut", "frozen_food.frozen_produce", "Frozen Produce"),
    )
    for name, suffix, label in cases:
        assert canonical_price_watch_identity(
            name, f"food_dining.groceries.{suffix}", label, "kg"
        ) is None


def test_new_reporting_leaves_do_not_merge_different_products() -> None:
    catalog = load_catalog(ROOT / "taxonomy/v2/taxonomy.yaml")
    nodes = {node.stable_key: node for node in catalog.nodes}
    for suffix in ("pantry_cooking.seasoning_blends", "pantry_cooking.chilli_powder",
                   "snacks_confectionery.sandwich_cookies", "pantry_cooking.sauces_condiments.pickles"):
        key = "food_dining.groceries." + suffix
        assert nodes[key].is_assignable
        assert canonical_price_watch_identity("same store", key, nodes[key].name, "kg") is None
    peppers = "food_dining.groceries.produce.vegetables.nightshades."
    types = ["thai_chilies", "cubanelle_peppers", "red_bell_peppers", "green_bell_peppers"]
    assert len({nodes[peppers + key].id for key in types}) == len(types)
