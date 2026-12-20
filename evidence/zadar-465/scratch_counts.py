"""Staging measurement of Ljekarna Zadar for daily.py EXPECTED counts (#465).

Same production crawl path as evidence/pharmacy-geo-464b/scratch_counts.py
(crawl_chain into a fresh daily.Paths staging tree, raw export gated before
anything is reported), with the #464b helper's limitations fixed for this
chain:

  * No date step-back: the Zadar feeds are "latest" (the requested date
    selects nothing; the page's own "Objavljeno" date is the per-branch
    publication provenance), so the run measures the requested date as-is.
  * Per-branch completeness against the publisher's own numbers: each
    branch code and its published "Stavaka" count are extracted from the
    live index (``td.lj-cj-broj``, the count cell of each branch row; the
    code from a link validated by the adapter's own ``_csv_link``, https +
    ljekarna-zadar.hr only), and each branch's raw feed CSV is re-downloaded
    through the adapter and its data-row count compared to that published
    number.
  * The final counts line says ``distinct sifra`` (the literal words
    tests/test_zadar_branch_rows_465.py greps for), never the old helper's
    ``distinct product_id``; products counts distinct sifra_robe since
    ChainWriter dedupes by product_id, and a dedicated gate proves the
    exported products.csv really carries that many DISTINCT product_ids.
  * Explicit store joins: the raw stores.csv store IDs, EVERY prices.csv
    store ID and the nine ``chain_code=zadar`` rows of
    enrichment/stores.csv are joined by ``code`` — exactly one enrichment
    row per code, no unknown or missing price store IDs, no unknown IDs in
    any direction.
  * Referential integrity, both directions: every prices.csv product_id
    must exist in the exported products.csv AND every products.csv
    product_id must be referenced by prices.csv (an unused product with no
    price row fails the join).
  * No raw CSV dump into the evidence tree: only counts.txt, per-branch.tsv
    and join-report.txt are written to --out.

Gates (all fail closed, each failure writes a BLOCKED report under --out):

  1. --scratch is empty or absent (stale raw CSVs are never this run's);
  2. robots.txt was fetched through the adapter and allows the index (an
     unavailable robots.txt fails closed here, unlike the adapter's
     allow-all runtime behaviour);
  3. the live index publishes exactly the codes
     011,019,021,027,035,051,060,078,094 (links validated by the adapter's
     _csv_link), each with a parsable published "Stavaka" count, and no
     code appears on more than one index row — the raw rows are counted
     BEFORE the adapter's first-wins dedup, so a duplicated branch row
     fails closed instead of validating against whichever row's count
     happened to survive;
  4. crawl_chain wrote raw stores/products/prices CSVs (count_rows not
     None) and did not raise;
  5. count_rows equals the crawl_chain CrawlResult counters;
  6. raw stores.csv store IDs equal the nine listed codes;
  7. each branch's raw feed data-row count equals its published Stavaka;
  8. all nine branches account for EVERY raw feed row: kept == raw feed
     rows (no silently dropped/unparsed rows) and positive == kept (no
     zero-price rows); kept > 0 alone never passes;
  9. enrichment/stores.csv carries exactly one zadar row per code; EVERY
     prices.csv store ID is one of the nine codes (none unknown, none
     missing), recorded explicitly in join-report.txt;
 10. every prices.csv product_id exists in products.csv and every
     products.csv product_id is referenced by prices.csv (set equality in
     both directions), and products.csv carries exactly counts.products
     DISTINCT product_ids (one row each), so the "distinct sifra" count is
     genuinely distinct.

The Zadar adapter is used unchanged: ZadarCrawler (robots.txt via
_ensure_robots/_robots_allow before the index and every feed request,
_csv_link for the branch links, REQUEST_DELAY = 1.0 s per-host pacing
through BaseCrawler._with_retry, get_index_page for the index, crawl_chain
for the production export).

Run from the repo root:
    UV_CACHE_DIR=/tmp/uv-cache-465 uv run --frozen python \
        evidence/zadar-465/scratch_counts.py --scratch DIR --out DIR
"""

import argparse
import csv
import datetime
import io
import logging
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from bs4 import BeautifulSoup, Tag  # noqa: E402

from crawler.cli.daily import Paths, count_rows  # noqa: E402
from crawler.crawl import crawl_chain  # noqa: E402
from crawler.store.base import CrawlerBlocked  # noqa: E402
from crawler.store.zadar import ZadarCrawler  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
ENRICHMENT_STORES_CSV = ROOT / "enrichment" / "stores.csv"

# The nine branch codes the live /cjenik page publishes (evidence/zadar-433
# capture and evidence/zadar-465/reconcile.md); leading zeros kept as strings.
CODES: tuple[str, ...] = ("011", "019", "021", "027", "035", "051", "060", "078", "094")

# The published "Stavaka" count cell text: either a Croatian dot-grouped
# count (a 1-3 digit head plus dot-separated groups of exactly three,
# "3.845", "1.234.567") or a plain integer of any size ("10000"). Anything
# else (e.g. "3.84", "12.34.567") is malformed grouping, not guessed.
STAVAKA_RE = re.compile(r"^(?:\d{1,3}(?:\.\d{3})+|\d+)$")

FEED_PATTERN = ZadarCrawler.CSV_LINK_PATH_PATTERN


def parse_stavaka(text: str) -> int | None:
    """The published Stavaka count as an int, or None when unparsable."""
    text = text.strip()
    if not STAVAKA_RE.match(text):
        return None
    return int(text.replace(".", ""))


def index_stavaka(html: str, crawler: ZadarCrawler) -> dict[str, int | None]:
    """
    Branch code -> published Stavaka count, from the live index page.

    Each ``tbody tr`` of ``table.lj-cjenik-tablica``: the branch code from
    its CSV feed link — resolved and validated by the adapter's own
    ``_csv_link`` (https + ljekarna-zadar.hr + the feed pattern; a foreign
    or plain-HTTP link is never accepted) — and the count from its
    ``td.lj-cj-broj`` cell (the "Stavaka" column cell of the row).
    """
    soup = BeautifulSoup(html, "html.parser")
    table = soup.select_one(ZadarCrawler.TABLE_SELECTOR)
    if table is None:
        raise ValueError(f"no {ZadarCrawler.TABLE_SELECTOR} table in the index page")
    out: dict[str, int | None] = {}
    for row in table.select("tbody tr"):
        link_code = row_feed_code(row, crawler)
        if link_code is None:
            continue
        cell = row.find("td", class_="lj-cj-broj")
        if not isinstance(cell, Tag):
            out[link_code] = None
            continue
        out[link_code] = parse_stavaka(cell.get_text(strip=True))
    return out


def row_feed_code(row: Tag, crawler: ZadarCrawler) -> str | None:
    """The branch code of one index row's validated CSV feed link, or None
    when the row carries no adapter-validated feed link."""
    for link in row.select("a[href]"):
        url = crawler._csv_link(str(link["href"]))
        if url is None:
            continue
        match = FEED_PATTERN.match(urlsplit(url).path)
        if match is not None and match.group(1) is not None:
            return match.group(1)
    return None


def index_code_multiplicity(html: str, crawler: ZadarCrawler) -> dict[str, int]:
    """
    Branch code -> how many index rows carry its validated CSV feed link,
    counted BEFORE any deduplication.

    The adapter's get_index_page keeps only the FIRST row per duplicate
    code (first-wins dedup in crawler/store/zadar.py), so a duplicated
    branch row never appears twice in its entries: the crawl uses the
    first row, while index_stavaka's last-wins dict can report the second
    row's published count. Counting the raw rows here lets the duplicate
    fail the run closed (gate 3) instead of silently validating against
    whichever count survived the two different dedups.
    """
    soup = BeautifulSoup(html, "html.parser")
    table = soup.select_one(ZadarCrawler.TABLE_SELECTOR)
    if table is None:
        raise ValueError(f"no {ZadarCrawler.TABLE_SELECTOR} table in the index page")
    counts: dict[str, int] = {}
    for row in table.select("tbody tr"):
        code = row_feed_code(row, crawler)
        if code is None:
            continue
        counts[code] = counts.get(code, 0) + 1
    return counts


def read_csv_rows(path: Path) -> list[dict[str, str]]:
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def raw_feed_row_count(content: str) -> int:
    """
    Data rows of one branch feed CSV (records minus the header).

    The feeds are ";"-delimited with quoted names (the adapter's shape);
    csv.reader counts records, so quoted newlines cannot inflate the count.
    """
    reader = csv.reader(io.StringIO(content), delimiter=";")
    records = list(reader)
    return max(len(records) - 1, 0)


def branch_row_gates(
    code: str,
    published: int | None,
    raw_rows: int,
    kept: int,
    positive: int,
) -> list[str]:
    """
    Gate 7/8 failures for one branch.

    Gate 7: the raw feed data-row count equals the published Stavaka.
    Gate 8: every published row is accounted for — kept == raw_rows (no
    silently dropped or unparsed rows between the feed and the export)
    and positive == kept (no zero-price rows). A branch that keeps fewer
    rows than its feed published fails closed; kept > 0 alone is not
    enough. ``published`` None is already a gate-3 failure elsewhere.
    """
    fails: list[str] = []
    if published is not None and raw_rows != published:
        fails.append(
            f"{code}: raw feed rows {raw_rows} != published Stavaka {published}"
        )
    if kept == 0:
        fails.append(f"{code}: no kept price rows (parse failure?)")
    if kept != raw_rows:
        fails.append(
            f"{code}: kept rows {kept} != raw feed rows {raw_rows} "
            f"({raw_rows - kept} row(s) dropped between feed and export)"
        )
    if positive == 0:
        fails.append(f"{code}: no positive price rows")
    if positive != kept:
        fails.append(f"{code}: positive-price rows {positive} != kept rows {kept}")
    return fails


def product_join_gates(product_ids: set[str], price_product_ids: set[str]) -> list[str]:
    """
    Gate 10 referential-integrity failures, both directions.

    Every prices.csv product_id must exist in products.csv (unknown IDs)
    AND every products.csv product_id must be referenced by prices.csv (an
    unused product with no price row fails even when the crawl/count
    totals agree).
    """
    fails: list[str] = []
    unknown = price_product_ids - product_ids
    if unknown:
        fails.append(f"{len(unknown)} prices.csv product_ids absent from products.csv")
    unused = product_ids - price_product_ids
    if unused:
        fails.append(
            f"{len(unused)} products.csv product_ids never referenced by "
            f"prices.csv: {sorted(unused)[:20]}"
        )
    return fails


def per_branch_price_counts(
    prices_csv: Path, listed: tuple[str, ...]
) -> tuple[dict[str, int], dict[str, int], set[str]]:
    """
    (kept rows per store_id, positive-price rows per store_id, every
    store_id seen in prices.csv — including any unknown to the caller).
    """
    kept: dict[str, int] = {store_id: 0 for store_id in listed}
    positive: dict[str, int] = {store_id: 0 for store_id in listed}
    seen: set[str] = set()
    with open(prices_csv, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            store_id = row["store_id"]
            seen.add(store_id)
            if store_id not in kept:
                continue
            kept[store_id] += 1
            try:
                price = float(row["price"])
            except (ValueError, TypeError):
                continue
            if price > 0:
                positive[store_id] += 1
    return kept, positive, seen


def blocked(out: Path, lines: list[str]) -> int:
    """Write the BLOCKED report under --out and exit 1."""
    out.mkdir(parents=True, exist_ok=True)
    report = (
        "BLOCKED report — #465 zadar staging measurement\n\n"
        + "\n".join(f"- {line}" for line in lines)
        + "\n"
    )
    (out / "BLOCKED.txt").write_text(report, encoding="utf-8")
    for line in lines:
        print(f"GATE FAIL: {line}")
    print(f"BLOCKED: {len(lines)} gate failure(s); see {out / 'BLOCKED.txt'}")
    return 1


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Zadar #465 staging counts")
    parser.add_argument(
        "--date",
        type=datetime.date.fromisoformat,
        default=None,
        help="requested crawl date (default: today; the feeds are 'latest')",
    )
    parser.add_argument("--scratch", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)

    # Gate 1: a stale scratch tree must never be counted as this run's export.
    if args.scratch.exists() and any(args.scratch.iterdir()):
        return blocked(args.out, [f"scratch dir must be empty: {args.scratch}"])

    # INFO fetch/parse logs to stderr, so the run's stderr capture carries
    # the crawl's own logs (the robots/pacing behaviour of the run).
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    logging.getLogger().addHandler(handler)
    logging.getLogger().setLevel(logging.INFO)

    requested = args.date or datetime.date.today()
    crawler = ZadarCrawler()
    failures: list[str] = []

    # Gate 2: robots.txt through the adapter's own gate before any request;
    # an unavailable robots.txt fails closed here (the adapter's allow-all
    # runtime behaviour is not acceptable for a measurement run).
    robots_body: str | None = None
    try:
        crawler._ensure_robots()
    except CrawlerBlocked as exc:
        return blocked(args.out, [f"robots.txt refused: {exc}"])
    if crawler._robots is None:
        return blocked(
            args.out,
            [
                "robots.txt unavailable (fetch failed); staging fails closed "
                "instead of proceeding unchecked"
            ],
        )
    try:
        robots_body = crawler.fetch_text(f"{ZadarCrawler.BASE_URL}/robots.txt")
    except Exception as exc:  # noqa: BLE001 - any fetch failure is a BLOCKED report
        return blocked(args.out, [f"robots.txt refetch failed: {exc!r}"])
    if not crawler._robots_allow(ZadarCrawler.INDEX_URL):
        return blocked(args.out, [f"robots.txt disallows {ZadarCrawler.INDEX_URL}"])

    # The index through the adapter's fetch path, parsed with the adapter's
    # own get_index_page (used unchanged).
    try:
        html = crawler.fetch_text(ZadarCrawler.INDEX_URL, encodings=["utf-8"])
    except Exception as exc:  # noqa: BLE001
        return blocked(args.out, [f"index fetch failed: {exc!r}"])
    try:
        entries = crawler.get_index_page(html, requested)
    except ValueError as exc:
        return blocked(args.out, [f"index page shape: {exc}"])

    # Gate 3: exactly the nine listed codes, each with a parsable Stavaka.
    listed: dict[
        str, tuple[str, str, datetime.date]
    ] = {}  # code -> (url, name, published)
    for url, store, published in entries:
        if store.store_id in listed:
            failures.append(f"duplicate branch code on the index: {store.store_id}")
            continue
        listed[store.store_id] = (url, store.name, published)
    if sorted(listed) != sorted(CODES):
        failures.append(f"index codes {sorted(listed)} != required {sorted(CODES)}")
    # Gate 3 (duplicates counted BEFORE the adapter's first-wins dedup):
    # get_index_page keeps only the first row per duplicate code, so its
    # entries can never show a duplicate and the check above never fires;
    # the raw index rows are counted here instead. Without this, an index
    # row duplicated with a different published Stavaka validated against
    # the last-wins count (index_stavaka) while the crawl used the first
    # row, and the run stayed green.
    multiplicity = index_code_multiplicity(html, crawler)
    duplicated_codes = sorted(code for code, n in multiplicity.items() if n > 1)
    if duplicated_codes:
        failures.append(
            f"duplicate branch codes on the index (counted before dedup): "
            f"{duplicated_codes}"
        )
    stavaka = index_stavaka(html, crawler)
    for code in CODES:
        if code not in stavaka:
            failures.append(f"no Stavaka cell for branch {code} on the index")
        elif stavaka[code] is None:
            failures.append(f"unparsable Stavaka for branch {code}")

    # The production crawl: crawl_chain writes the raw export and returns
    # the CrawlResult counters. An exception here is a BLOCKED report, never
    # a silent continuation.
    paths = Paths(args.scratch, requested, args.scratch / "archive")
    chain_dir = paths.staging / "zadar"
    chain_dir.mkdir(parents=True, exist_ok=True)
    try:
        result = crawl_chain("zadar", requested, chain_dir)
    except Exception as exc:  # noqa: BLE001
        return blocked(args.out, [f"crawl_chain raised: {exc!r}"])

    # Gate 4: the raw export exists.
    counts = count_rows(chain_dir)
    if counts is None:
        failures.append("raw stores/products/prices CSVs missing")

    per_branch_lines: list[str] = []
    join_lines: list[str] = []
    if counts is not None:
        # Gate 5: count_rows equals the CrawlResult counters.
        if (counts.stores, counts.products, counts.prices) != (
            result.n_stores,
            result.n_products,
            result.n_prices,
        ):
            failures.append(
                f"count_rows {counts} != CrawlResult "
                f"({result.n_stores}, {result.n_products}, {result.n_prices})"
            )

        # Gate 6: raw store IDs equal the nine listed codes.
        raw_stores = read_csv_rows(chain_dir / "stores.csv")
        raw_ids = [row["store_id"] for row in raw_stores]
        if sorted(raw_ids) != sorted(CODES):
            failures.append(
                f"raw store-ID set {sorted(raw_ids)} != required {sorted(CODES)}"
            )

        # Gate 7: each branch's raw feed data-row count equals its published
        # Stavaka. The feeds are re-downloaded through the adapter (robots
        # checked per URL, the adapter's own per-request gate); a download
        # failure is a gate failure, never skipped silently.
        kept, positive, price_store_ids = per_branch_price_counts(
            chain_dir / "prices.csv", CODES
        )
        for code in CODES:
            if code not in listed:
                continue
            url, name, published = listed[code]
            if not crawler._robots_allow(url):
                failures.append(f"robots.txt disallows {url}")
                continue
            try:
                content = crawler.fetch_text(url, encodings=["utf-8-sig"])
            except Exception as exc:  # noqa: BLE001
                failures.append(f"{code}: feed download failed: {exc!r}")
                continue
            raw_rows = raw_feed_row_count(content)
            published_count = stavaka.get(code)
            # Gates 7-8: published == raw rows, kept == raw rows (no
            # dropped rows), positive == kept (no zero-price rows).
            failures.extend(
                branch_row_gates(
                    code,
                    published_count,
                    raw_rows,
                    kept.get(code, 0),
                    positive.get(code, 0),
                )
            )
            per_branch_lines.append(
                f"{code}\t{name}\t{published_count}\t{raw_rows}\t"
                f"{kept.get(code, 0)}\t{positive.get(code, 0)}\t"
                f"{published.isoformat()}"
            )

        # Gate 9: enrichment join — exactly one zadar row per code, and
        # EVERY prices.csv store ID is one of the nine codes (none unknown,
        # none missing), recorded explicitly.
        enrichment = [
            row
            for row in read_csv_rows(ENRICHMENT_STORES_CSV)
            if row["chain_code"] == "zadar"
        ]
        by_code: dict[str, list[dict[str, str]]] = {}
        for row in enrichment:
            by_code.setdefault(row["code"], []).append(row)
        for code in CODES:
            rows = by_code.get(code, [])
            if len(rows) != 1:
                failures.append(
                    f"enrichment has {len(rows)} zadar rows for code {code}, "
                    f"exactly one required"
                )
        extra_enrichment = sorted(set(by_code) - set(CODES))
        if extra_enrichment:
            failures.append(
                f"enrichment carries unknown zadar codes: {extra_enrichment}"
            )
        missing_enrichment = sorted(set(CODES) - set(by_code))
        if missing_enrichment:
            failures.append(f"enrichment is missing zadar codes: {missing_enrichment}")
        unknown_price_ids = sorted(price_store_ids - set(CODES))
        if unknown_price_ids:
            failures.append(
                f"prices.csv carries unknown store IDs: {unknown_price_ids}"
            )
        missing_price_ids = sorted(set(CODES) - price_store_ids)
        if missing_price_ids:
            failures.append(f"prices.csv is missing store IDs: {missing_price_ids}")
        join_lines.append(
            f"enrichment join: {len(enrichment)} zadar rows; codes match raw "
            f"stores.csv IDs: {sorted(raw_ids) == sorted(CODES)}"
        )
        join_lines.append(
            f"prices/store join: prices.csv store IDs {sorted(price_store_ids)} "
            f"== the nine codes == enrichment codes; kept per store: "
            + ", ".join(f"{code}={kept.get(code, 0)}" for code in CODES)
        )
        for code in CODES:
            rows = by_code.get(code, [])
            if len(rows) == 1:
                row = rows[0]
                coords = (
                    "blank"
                    if row["lat"] == "" and row["lon"] == ""
                    else f"{row['lat']},{row['lon']}"
                )
                join_lines.append(
                    f"{code}: id={row['id']} address={row['address']!r} "
                    f"city={row['city']!r} coords={coords}"
                )

        # Gate 10: prices.csv product_id references exist in products.csv,
        # and products.csv carries exactly counts.products DISTINCT
        # product_ids (one row each) — the "distinct sifra" count is proven
        # distinct, not merely a line count.
        products_rows = read_csv_rows(chain_dir / "products.csv")
        product_ids = {row["product_id"] for row in products_rows}
        if len(product_ids) != len(products_rows):
            failures.append(
                f"products.csv has duplicate product_id rows: "
                f"{len(products_rows)} rows, {len(product_ids)} distinct"
            )
        if counts.products != len(product_ids):
            failures.append(
                f"counts.products {counts.products} != distinct product_ids "
                f"in products.csv {len(product_ids)}"
            )
        price_product_ids: set[str] = set()
        with open(chain_dir / "prices.csv", newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                price_product_ids.add(row["product_id"])
        unknown_product_ids = price_product_ids - product_ids
        unused_product_ids = product_ids - price_product_ids
        failures.extend(product_join_gates(product_ids, price_product_ids))
        join_lines.append(
            f"products/prices join: {len(product_ids)} distinct product_ids in "
            f"products.csv ({len(products_rows)} rows, one per product_id); "
            f"prices.csv references {len(price_product_ids)} distinct "
            f"product_ids, {len(unknown_product_ids)} unknown, "
            f"{len(unused_product_ids)} unused in products.csv"
        )
        join_lines.append(
            f"count_rows vs CrawlResult: count_rows=({counts.stores}, "
            f"{counts.products}, {counts.prices}) CrawlResult="
            f"({result.n_stores}, {result.n_products}, {result.n_prices})"
        )

    if failures:
        return blocked(args.out, failures)
    assert counts is not None  # a None counts is a gate failure above

    # Evidence files (no raw CSV dump), written only after every gate passed:
    # robots-live.txt, per-branch.tsv, join-report.txt, counts.txt with the
    # exact final counts line.
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "robots-live.txt").write_text(robots_body or "", encoding="utf-8")
    (args.out / "per-branch.tsv").write_text(
        "code\tbranch\tpublished_stavaka\traw_rows\tparsed_kept\tpositive_prices\t"
        "published\n" + "\n".join(per_branch_lines) + "\n",
        encoding="utf-8",
    )
    (args.out / "join-report.txt").write_text(
        "\n".join(join_lines) + "\n", encoding="utf-8"
    )
    final_line = (
        f"n_stores={counts.stores} "
        f"n_products(distinct sifra)={counts.products} "
        f"n_prices(rows kept)={counts.prices}"
    )
    (args.out / "counts.txt").write_text(
        f"#465 Ljekarna Zadar staging measurement, requested date "
        f"{requested.isoformat()} (the feeds are 'latest'; measured on the "
        f"live site, no date step-back).\n"
        f"Per branch: published Stavaka vs raw feed rows vs kept vs positive "
        f"prices (evidence/zadar-465/per-branch.tsv).\n"
        f"{final_line}\n",
        encoding="utf-8",
    )

    for line in per_branch_lines:
        print(line)
    print(final_line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
