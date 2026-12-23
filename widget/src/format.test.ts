import { describe, expect, it } from "vitest";
import { money, quantityLabel, recordedChange, unitPrice, unitPriceLabel } from "./format";

describe("price display", () => {
  it("rounds unit prices to cents and preserves the receipt values", () => {
    const item = { theme_slugs: [], line_total_amount: "5", normalized_unit_price_amount: "7.1456789", normalized_unit: "kg" };
    expect(unitPriceLabel(item, "CAD")).toBe(`${money(7.15, "CAD")} / kg`);
    expect(item.normalized_unit_price_amount).toBe("7.1456789");
    expect(unitPriceLabel({ ...item, unit_price_amount: "1.499", unit: "L" }, "USD")).toBe(`${money(1.50, "USD")} / L`);
    expect(unitPrice("9.994999", "CAD")).toBe(money(9.99, "CAD"));
  });

  it("distinguishes sub-cent prices from free and missing prices", () => {
    expect(unitPrice("0.003421", "CAD")).toBe(`<${money(0.01, "CAD")}`);
    expect(unitPrice(0, "CAD")).toBe(money(0, "CAD"));
    expect(unitPrice(null, "CAD")).toBe("—");
  });

  it("preserves direction for recorded comparisons without arrows", () => {
    expect(recordedChange("-12.3")).toBe("-12.3%");
    expect(recordedChange(12)).toBe("+12.0%");
    expect(recordedChange(0)).toBe("0.0%");
  });
});

describe("quantityLabel", () => {
  it("prefers measured_value/measured_unit when present", () => {
    expect(
      quantityLabel({ measured_value: "700", measured_unit: "g", quantity: "1", unit: "pc" }),
    ).toBe("700 g");
  });

  it("prefers package_value/package_unit over quantity/unit", () => {
    expect(
      quantityLabel({ package_value: "300", package_unit: "g", quantity: "1", unit: "item" }),
    ).toBe("300 g");
  });

  it("falls back to quantity/unit for weighed produce with no separate measured_value", () => {
    // Loose produce priced per kg has no distinct "package size" - the
    // purchased weight IS the size, captured as quantity+unit. Price Watch's
    // history panel used to only check measured_value/package_value and
    // showed "Original size not captured" for these even though the weight
    // was right there in quantity/unit (real bug: FreshCo "Tomato On The
    // Vine", quantity=1.01, unit=kg, measured_value=null).
    expect(quantityLabel({ quantity: "1.01", unit: "kg" })).toBe("1.01 kg");
  });

  it("falls back to a placeholder when nothing at all was captured", () => {
    expect(quantityLabel({})).toBe("—");
  });
});
