#!/usr/bin/env python3
"""#758: remap bare-code Konzum enrichment rows to the current prefixed codes.

Since 2026-12-11 the retailer publishes price-list file names carrying store
codes of the form MALI-0004, SUPER-0123, MAXI-0045, INTERNET-1000 (parsed by
crawler/store/konzum.py), while enrichment/stores.csv still keys its Konzum
rows by the bare number. service/db/enrich.py matches on (chain_code, code),
so the shops under the new codes get no coordinates, address or phone.

 A crawl code matches an enrichment row iff its number part (the text after
 the last "-" of the crawl store_id) equals the row's code number AND the
 crawl row's zipcode equals the enrichment row's zipcode (stripped). Exactly
 one match -> the row's code becomes the full crawl code (prefix preserved,
 leading zeros kept). Two or more distinct crawl codes sharing the number ->
 refused (left unchanged, listed). Zero matches (zipcode mismatch) or two or
 more crawl rows matching the same full code (duplicate matches) -> left
 unchanged and listed. Only the third comma-separated field of matched
konzum rows is rewritten; every other line (header, non-konzum chains,
quoted rows) stays byte-identical. Idempotent: an already-prefixed code maps
to itself, so a second run changes nothing (same guarantee as
scripts/enrich_stores_from_crawl.py). No network.

Usage: python scripts/remap_konzum_enrichment.py --crawl-stores PATH
    [--enrichment PATH] [--dry-run]
"""

import argparse
import csv
from pathlib import Path

DEFAULT_ENRICHMENT = Path(__file__).resolve().parents[1] / "enrichment" / "stores.csv"


def load_crawl_codes(path: Path) -> dict[str, list[tuple[str, str]]]:
    """Map the number part of each crawl store_id to [(full code, zipcode)].

    The number part is the text after the last "-" of the store_id (a bare
    number like "0463" has no "-" and is its own number part).
    """
    by_number: dict[str, list[tuple[str, str]]] = {}
    with path.open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            store_id = (row.get("store_id") or "").strip()
            if not store_id:
                continue
            number = store_id.rsplit("-", 1)[-1]
            zipcode = (row.get("zipcode") or "").strip()
            by_number.setdefault(number, []).append((store_id, zipcode))
    return by_number


def _split_first_two(line: str) -> tuple[int, int] | None:
    """Return (end of field 1, end of field 2) offsets, or None if not 2 fields.

    Fields 1 and 2 (id, chain_code) of a Konzum row carry no quotes in the
    published file, so the first two commas bound them.
    """
    first = line.find(",")
    if first < 0:
        return None
    second = line.find(",", first + 1)
    if second < 0:
        return None
    return first, second


def _row_code_and_zipcode(line: str) -> tuple[str, str, int] | None:
    """Return (code field, zipcode field, code field end offset) or None."""
    bounds = _split_first_two(line)
    if bounds is None:
        return None
    _, second = bounds
    code_end = line.find(",", second + 1)
    code = line[second + 1 : code_end if code_end >= 0 else len(line)]
    try:
        fields = next(csv.reader([line]))
    except StopIteration:  # pragma: no cover - csv.reader always yields a row
        return None
    zipcode = fields[6].strip() if len(fields) > 6 else ""
    return code.strip(), zipcode, (code_end if code_end >= 0 else len(line))


def remap(
    enrichment_path: Path,
    crawl_by_number: dict[str, list[tuple[str, str]]],
    dry_run: bool,
) -> tuple[int, list[str]]:
    """Rewrite matched Konzum codes in place; return (rewrote, unchanged list).

    The file is processed line by line in file order; only the third
    comma-separated field of a matched `konzum` row is replaced, so every
    other line stays byte-identical. The unchanged list holds
    "<code> (<reason>)" strings for rows left as they are.
    """
    text = enrichment_path.read_text(encoding="utf-8", newline="")
    lines = text.splitlines(keepends=True)
    out_lines: list[str] = []
    unchanged: list[str] = []
    rewrote = 0
    for line in lines:
        stripped = line.rstrip("\r\n")
        bounds = _split_first_two(stripped)
        if bounds is None:
            out_lines.append(line)
            continue
        first, second = bounds
        chain_code = stripped[first + 1 : second]
        if chain_code != "konzum":
            out_lines.append(line)
            continue
        parsed = _row_code_and_zipcode(stripped)
        if parsed is None:
            out_lines.append(line)
            continue
        code, zipcode, code_end = parsed
        number = code.rsplit("-", 1)[-1]
        candidates = crawl_by_number.get(number, [])
        distinct_codes = {full for full, _ in candidates}
        if len(distinct_codes) >= 2:
            unchanged.append(
                f"{code} (ambiguous number: {'/'.join(sorted(distinct_codes))})"
            )
            out_lines.append(line)
            continue
        matches = [full for full, zip_code in candidates if zip_code == zipcode]
        if len(matches) == 1:
            new_code = matches[0]
            if new_code != code:
                ending = line[len(stripped) :]  # keep the original line ending
                out_lines.append(
                    stripped[: second + 1] + new_code + stripped[code_end:] + ending
                )
                rewrote += 1
            else:
                out_lines.append(line)  # already in current form
            continue
        if len(matches) >= 2:
            reason = "duplicate crawl matches"
        elif candidates:
            reason = "zipcode mismatch"
        else:
            reason = "no crawl counterpart"
        unchanged.append(f"{code} ({reason})")
        out_lines.append(line)
    if not dry_run:
        with enrichment_path.open("w", newline="", encoding="utf-8") as fh:
            fh.write("".join(out_lines))
    return rewrote, unchanged


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Remap Konzum codes to current form")
    parser.add_argument(
        "--crawl-stores",
        type=Path,
        required=True,
        help="the crawl's konzum/stores.csv (store_id,type,address,city,zipcode,lat,lon)",
    )
    parser.add_argument("--enrichment", type=Path, default=DEFAULT_ENRICHMENT)
    parser.add_argument(
        "--dry-run", action="store_true", help="print only, write nothing"
    )
    args = parser.parse_args(argv)

    crawl_by_number = load_crawl_codes(args.crawl_stores)
    rewrote, unchanged = remap(args.enrichment, crawl_by_number, args.dry_run)
    for entry in sorted(unchanged, key=lambda entry: entry.split(" ", 1)[0]):
        print(f"unchanged: {entry}")
    if args.dry_run:
        print(
            f"dry-run: {rewrote} rows would be rewritten, {len(unchanged)} left unchanged, file untouched"
        )
        return 0
    print(
        f"rewrote {rewrote} rows; left {len(unchanged)} unchanged in {args.enrichment}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
