// Diacritic- and typo-tolerant folding for Croatian text.
//
// Requirement: a user typing "Varazdin" or "varazdin" must find "Varaždin".
// Strategy: strip combining marks (NFD) + lowercase. This covers BOTH classic
// cases: ć/č/š/ž → c/c/s/z ("Varaždin" -> "varazdin") AND the digraph
// dž → dz (ž decomposes to z, so "džep" folds to "dzep" — a user typing
// "dzep" finds it). The SAME fold is applied to query and target, so
// substring matching stays consistent on both sides.
//
// đ/Đ (U+0111/U+0110) have NO canonical NFD decomposition, so NFD + mark
// stripping alone never folds them. They are mapped explicitly to the digraph
// dj (đ→dj, Đ→DJ, #678), matching the town-slug transliteration convention
// already in the data (Đakovo → slug "djakovo", Đurđevac → "djurdjevac") and
// what users type ("Djakovo" folds to "djakovo").
//
// Deliberately NOT folded: the lj/nj digraphs. Folding them would change
// edit distances inside common words ("mlijeko" -> "mijeko") and break
// one-typo matching ("mljeko"). Accent folding alone satisfies the spec.

const MARKS = /[\u0300-\u036f]/g;

// đ (U+0111) / Đ (U+0110) have NO canonical NFD decomposition (normalize()
// returns them unchanged), so NFD + strip-marks alone would leave them in the
// output and break matching for "deterđent"-class words and Đ-towns (#678;
// e.g. query "durdevac" never matched "Đurđevac"). Map them explicitly to
// d/D — the mapping this file's header comment already documents. Applied
// before NFD; order is irrelevant since đ/Đ carry no combining marks.
export function fold(input: string): string {
  return input
    .normalize("NFD")
    .replace(MARKS, "")
    .replace(/đ/g, "dj")
    .replace(/Đ/g, "DJ")
    .toLowerCase();
}

/**
 * Score how well `haystack` (already folded) matches `query` (already folded).
 * Lower is better; Infinity = no match.
 *  0 = exact, 1 = prefix, 2 = word-prefix (any word starts with query),
 *  3 = substring, Infinity = miss.
 */
export function matchScore(haystack: string, query: string): number {
  if (!query) return 3; // empty query: everything "matches" at lowest tier
  if (haystack === query) return 0;
  if (haystack.startsWith(query)) return 1;
  const words = haystack.split(/[\s,.-]+/);
  if (words.some((w) => w.startsWith(query))) return 2;
  if (haystack.includes(query)) return 3;
  return Infinity;
}

/** Single-character typo tolerance (Damerau-Levenshtein distance <= 1). */
export function withinOneEdit(a: string, b: string): boolean {
  if (a === b) return true;
  const la = a.length;
  const lb = b.length;
  if (Math.abs(la - lb) > 1) return false;
  if (la === lb) {
    let diff = 0;
    for (let i = 0; i < la && diff <= 1; i++) {
      if (a[i] !== b[i]) diff++;
    }
    return diff <= 1;
  }
  const [long, short] = la > lb ? [a, b] : [b, a];
  let i = 0;
  let j = 0;
  let skipped = false;
  while (i < long.length && j < short.length) {
    if (long[i] === short[j]) {
      i++;
      j++;
    } else if (!skipped) {
      skipped = true;
      i++;
    } else {
      return false;
    }
  }
  return true;
}