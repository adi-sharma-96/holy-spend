import { afterEach, expect, it, vi } from "vitest";
import { trackerData } from "./hosted-data";

afterEach(() => vi.unstubAllGlobals());

it("forwards both price modes and preserves omitted mode for legacy clients", async () => {
  const request = vi.fn().mockResolvedValue({ ok: true, json: async () => ({}) });
  vi.stubGlobal("fetch", request);
  const api = trackerData(vi.fn());
  await api.basket("CAD", "my_inflation");
  await api.basket("CAD", "what_i_paid");
  await api.basket("USD");
  expect(request.mock.calls.map(([url]) => url)).toEqual([
    "/tracker/read/basket?currency=CAD&mode=my_inflation",
    "/tracker/read/basket?currency=CAD&mode=what_i_paid",
    "/tracker/read/basket?currency=USD",
  ]);
});
