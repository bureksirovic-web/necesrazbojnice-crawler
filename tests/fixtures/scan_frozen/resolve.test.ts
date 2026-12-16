import { readFileSync } from "node:fs";
import { expect, test, vi } from "vitest";
import { GET } from "@/app/scan/resolve/route";
import inputs from "./inputs.json";

vi.mock("next/server", () => ({ NextResponse: Response }));

const lines = readFileSync(new URL("./djakovo.jsonl", import.meta.url), "utf8");
const records = new Map(lines.trim().split("\n").map(line => {
  const record = JSON.parse(line);
  return [record.request, record] as const;
}));

// Run the actual resolver and API mapper offline. Only town metadata is synthetic.
test.each([
  ["03810806", "0038000001086", [
    { chainCode: "lidl", price: 2.49, date: "2026-12-15" },
  ]],
  ["11234511", "0112100003451", [
    { storeId: "lidl:211", price: 3.29, date: "2026-12-15" },
    { storeId: "boso:ĐAKOVO-PAŠENICA", price: 3.49, date: "2026-12-15" },
    { storeId: "boso:ĐAKOVO-ZVIJEZDA", price: 3.79, date: "2026-12-14" },
  ]],
] as const)("UPC-E %s resolves to its priced UPC-A", async (scan, ean, rows) => {
  expect(inputs.upc_e).toContain(scan);
  vi.stubEnv("CJENA_API_BASE", "http://scan.test");
  const requests: string[] = [];
  vi.stubGlobal("fetch", async (url: string) => {
    const { pathname, search } = new URL(url);
    if (pathname === "/v2/towns/djakovo/stores/") {
      return Response.json({ stores: [
        { imported: true, chain_code: "lidl", store_code: "211" },
        { imported: true, chain_code: "boso", store_code: "ĐAKOVO-PAŠENICA" },
        { imported: true, chain_code: "boso", store_code: "ĐAKOVO-ZVIJEZDA" },
      ] });
    }
    const key = pathname + search;
    requests.push(key);
    const record = records.get(key);
    if (!record) return Response.json({}, { status: 404 });
    return Response.json(record.response, { status: record.status });
  });

  const response = await GET(new Request(
    `http://scan.test/scan/resolve?ean=${scan}&format=upc_e&town=djakovo`,
  ));
  expect(requests).toEqual([
    `/v2/products/${ean}/?town=djakovo`,
    `/v2/basket/?town=djakovo&eans=${ean}`,
  ]);
  expect(await response.json()).toMatchObject({ found: true, ean, offers: { rows } });
});

test.each([false, true])("alias_ean isolates same-chain promotions (fallback=%s)", async (fallback) => {
  const snapshot = readFileSync(new URL("./web/alias.jsonl", import.meta.url), "utf8");
  const [detail, basket] = snapshot.trim().split("\n").map(line => JSON.parse(line));
  if (fallback) basket.response.stores = [];
  vi.stubEnv("CJENA_API_BASE", "http://scan.test");
  vi.stubGlobal("fetch", async (url: string) => {
    const { pathname, search } = new URL(url);
    if (pathname === "/v2/towns/djakovo/stores/") return Response.json({ stores: [] });
    const record = [detail, basket].find(r => r.request === pathname + search);
    if (!record) throw new Error(`unrecorded request ${url}`);
    return Response.json(record.response, { status: record.status });
  });
  const result = await GET(new Request(
    "http://scan.test/scan/resolve?ean=03810806&format=upc_e&town=djakovo",
  ));
  expect(result.status).toBe(200);
  const { offers, ean } = await result.json();
  expect(ean).toBe("0038000001086");
  const rows = offers.rows.filter((row: { chainCode: string }) => row.chainCode === "boso");
  if (!fallback) {
    const third = rows.pop();
    expect(third).toMatchObject({
      storeId: "boso:scan-third", alias_ean: "3850000000015", price: 4, unitPrice: 13.33,
    });
    expect(third).not.toHaveProperty("publishedLow");
  }
  expect(rows).toMatchObject([
    { price: 2.4, unitPrice: 8, publishedLow: 2.7 },
    { price: 3, unitPrice: 10, publishedLow: 3.3, alias_ean: "3850000000015" },
  ]);
  expect(rows[0]).not.toHaveProperty("alias_ean");
  expect(rows[0].id).not.toEqual(rows[1].id);
  if (!fallback) {
    expect(rows.map((row: {storeId: string}) => row.storeId)).toEqual([
      "boso:ĐAKOVO-PAŠENICA", "boso:ĐAKOVO-ZVIJEZDA",
    ]);
  }
});
