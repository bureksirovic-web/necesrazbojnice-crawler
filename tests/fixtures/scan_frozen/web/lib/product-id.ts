const CHAIN_CODES: ReadonlySet<string> = new Set([
  "bipa",
  "boso",
  "branka",
  "brodokomerc",
  "bure",
  "djelo_vodice",
  "dm",
  "dukat",
  "eurospin",
  "gavranovic",
  "ina",
  "inovine",
  "jadranka_trgovina",
  "kaufland",
  "konzum",
  "ktc",
  "lidl",
  "lorenco",
  "metro",
  "mueller",
  "ntl",
  "petcentar",
  "petrol",
  "pivac",
  "plodine",
  "ribola",
  "roto",
  "spar",
  "stanic",
  "stridon",
  "studenac",
  "tisak",
  "tommy",
  "trgocentar",
  "trgovina-krk",
  "vrutak",
  "zabac",
  "zoocity",])

/** Registry membership — the SAME contract as lib/api.ts's isKnownChainCode
 *  (pinned against it by chain-name.test.ts, PR #1007 merge resolution). */
export function isKnownChainCode(code: string): boolean {
  return CHAIN_CODES.has(code);
}

export function isValidGtin(code: string): boolean {
  // Canonical GTIN lengths only (cjena_etl/checks.py GTIN_LENGTHS) — a
  // 6/7/9/10/11-digit code is NOT a GTIN whatever its arithmetic says.
  if (code.length !== 8 && code.length !== 12 && code.length !== 13 && code.length !== 14) return false;
  if (!/^\d+$/.test(code)) return false;
  const payload = code.slice(0, -1);
  // Weight of the LEFTMOST payload digit, derived from the length: the
  // digit left of the check digit always carries 3, weights alternate
  // leftward — so odd payloads start at 3, even payloads at 1.
  const leftWeight = payload.length % 2 === 1 ? 3 : 1;
  let total = 0;
  for (let i = 0, w = leftWeight; i < payload.length; i++, w = w === 3 ? 1 : 3) {
    total += Number(payload[i]) * w;
  }
  return (10 - (total % 10)) % 10 === Number(code[code.length - 1]);
}
