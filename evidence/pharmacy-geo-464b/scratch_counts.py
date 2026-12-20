"""Staging measurement of one pharmacy chain for daily.py EXPECTED counts.

Merge of both #464b lane variants (qwen-crawler-464: talan/skupnjak and
qwen-crawler-464b: lepes/dvorzak): same production crawl_chain path into a
fresh daily.Paths staging tree, then the raw export is gated before
anything is copied to --out:

  * the raw stores/products/prices CSVs exist (count_rows is not None);
  * count_rows equals the crawl_chain CrawlResult counters;
  * the raw stores.csv store-ID set equals the IDs get_index listed,
    derived generically from entry[1] (a Store object or a plain string);
  * every listed store has at least one positive price row.

A non-empty --scratch fails closed before anything is fetched, so stale
raw CSVs from an earlier run cannot be accepted as this run's export. INFO
fetch/parse logs go to stderr, so a run's stderr capture (the evidence
<chain>/stderr.log) carries the crawl's own logs.

Completeness is proven by those raw-export gates only — never is_complete
and never a log substring. The date steps back one day at a time (up to 30)
while get_index raises ValueError for a date that published no lists — the
adapters' "No <chain> goods price list/file found ..." (talan, skupnjak),
"No price list found for <date> (...)" (dvorzak) and "<Chain>: no
price-list links for <date> in <index>" (lepes) shapes. That is the only
exception class allowed to trigger a step-back; a parse-failure ValueError
(e.g. "parse failure", qwen-crawler-464 review round 3 finding 5)
propagates instead of being swallowed as an empty date. When the adapters
report dropped bad-date links (Astra #695 — a file for the date exists but
its stamp is unreadable), the run fails closed instead of stepping back
onto another day's data, and no broad fallback swallows anything else.
Mirrors the salus/vzz/zadar scratch_counts pattern (evidence/salus-436).
The robots.txt gate is active (the adapters' fetch_polite path) and each
host is throttled at the crawler's REQUEST_DELAY. No chain-specific
adapter imports: the chain is resolved through crawler.crawl.CRAWLERS and
the entry shape is handled generically, so lepes (string store ids) and
dvorzak (Store objects) both work.

Run from the repo root:
    uv run python -B evidence/pharmacy-geo-464b/scratch_counts.py <chain> \
        --date YYYY-MM-DD --scratch DIR --out DIR
"""

import argparse
import csv
import datetime
import logging
import re
import shutil
import sys
from typing import Any, cast
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from crawler.cli.daily import Counts, Paths, count_rows  # noqa: E402
from crawler.crawl import CRAWLERS, crawl_chain  # noqa: E402


_BAD_DATE_LINKS_RE = re.compile(r"bad-date links: (\d+)")

# The adapters' "this date published no price lists" ValueError messages:
# talan/skupnjak ("No <chain> goods price list/file found ..."), dvorzak
# ("No price list found for <date> (...)"), lepes ("<Chain>: no
# price-list links for <date> in <index>"). Any other ValueError (a parse
# failure, say) propagates instead of stepping the date back.
NO_GOODS_FILES = re.compile(
    r"^(?:No .+ goods (?:price list|file) found"
    r"|No price list found for "
    r"|(?:\w+: )?no price-list links for )"
)


def _published_no_lists(exc: ValueError) -> bool:
    """Whether the ValueError says the date truly published no lists.

    The adapters append "bad-date links: N" when links whose file-name
    stamp is not a real calendar date were dropped (Astra #695): the
    date's file may exist with an unreadable stamp, so stepping back
    would measure a different day's data and report success on it.
    """
    m = _BAD_DATE_LINKS_RE.search(str(exc))
    return m is None or m.group(1) == "0"


def listed_store_ids(entries: list[Any]) -> list[str]:
    """The store IDs get_index listed, derived generically from entry[1].

    lepes entries carry the store id as a string; dvorzak entries carry a
    Store object. Both reduce to the same identifier.
    """
    return [str(getattr(entry[1], "store_id", entry[1])) for entry in entries]


def read_store_ids(stores_csv: Path) -> list[str]:
    with open(stores_csv, newline="", encoding="utf-8") as f:
        return [row["store_id"] for row in csv.DictReader(f)]


def positive_price_counts(prices_csv: Path, listed: list[str]) -> dict[str, int]:
    """Kept price rows with a positive price, per listed store id."""
    counts = {store_id: 0 for store_id in listed}
    with open(prices_csv, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if row["store_id"] not in counts:
                continue
            try:
                price = float(row["price"])
            except ValueError:
                continue
            if price > 0:
                counts[row["store_id"]] += 1
    return counts


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Pharmacy staging counts")
    parser.add_argument("chain")
    parser.add_argument("--date", type=datetime.date.fromisoformat, default=None)
    parser.add_argument("--scratch", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)

    if args.chain not in CRAWLERS:
        parser.error(f"Unknown chain: {args.chain}")
    # Fail closed on a stale scratch tree: leftover raw CSVs from an
    # earlier run must not be counted as this run's export.
    if args.scratch.exists() and any(args.scratch.iterdir()):
        print(f"scratch dir must be empty: {args.scratch}")
        return 1
    # INFO fetch/parse logs to stderr, so a run's stderr capture (the
    # evidence <chain>/stderr.log) carries the crawl's own logs instead of
    # being empty.
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    logging.getLogger().addHandler(handler)
    logging.getLogger().setLevel(logging.INFO)
    # The CRAWLERS values are a union of every chain's adapter; only the
    # selected one runs, and get_index/entry shapes vary per chain, so the
    # instance is typed as Any and the entry handling stays generic.
    crawler = cast(Any, CRAWLERS[args.chain]())

    requested = args.date or datetime.date.today()
    day = requested
    entries: list[Any] | None = None
    for _ in range(30):
        try:
            entries = crawler.get_index(day)
            break
        except ValueError as exc:
            if not _published_no_lists(exc):
                # Astra #695: the date's file(s) exist but carry an
                # unreadable stamp; stepping back would measure another
                # day's data and report success on it. Fail closed.
                print(
                    f"{args.chain}: price-list link(s) for {day} rejected "
                    f"for bad-date stamp; not stepping back"
                )
                return 1
            if not NO_GOODS_FILES.match(str(exc)):
                # A parse failure (or any non-"no lists" ValueError)
                # propagates instead of being swallowed as an empty date.
                raise
            print(f"{day}: no goods files ({exc}); stepping back")
            day -= datetime.timedelta(days=1)
    if entries is None:
        print(f"No {args.chain} price lists in the 30 days before {requested}")
        return 1
    print(f"measured date: {day}")

    listed = listed_store_ids(entries)

    paths = Paths(args.scratch, day, args.scratch / "archive")
    chain_dir = paths.staging / args.chain
    chain_dir.mkdir(parents=True, exist_ok=True)
    result = crawl_chain(args.chain, day, chain_dir)

    counts = count_rows(chain_dir)
    failures: list[str] = []
    price_counts: dict[str, int] = {}
    if counts is None:
        failures.append("raw stores/products/prices CSVs missing")
    else:
        if (counts.stores, counts.products, counts.prices) != (
            result.n_stores,
            result.n_products,
            result.n_prices,
        ):
            failures.append(
                f"count_rows {counts} != CrawlResult "
                f"({result.n_stores}, {result.n_products}, {result.n_prices})"
            )
        raw_ids = read_store_ids(chain_dir / "stores.csv")
        if sorted(raw_ids) != sorted(set(listed)):
            failures.append(
                f"raw store-ID set {sorted(raw_ids)} != listed {sorted(set(listed))}"
            )
        price_counts = positive_price_counts(chain_dir / "prices.csv", listed)
        for store_id in listed:
            if price_counts.get(store_id, 0) == 0:
                failures.append(f"{store_id}: no positive price rows")

    if failures:
        for failure in failures:
            print(f"GATE FAIL: {failure}")
        return 1
    assert counts is not None  # a None counts is a gate failure above

    args.out.mkdir(parents=True, exist_ok=True)
    for name in Counts._fields:
        shutil.copy2(chain_dir / f"{name}.csv", args.out / f"{name}.csv")

    for store_id in listed:
        print(f"{store_id}: positive price rows={price_counts[store_id]}")
    print(
        f"n_stores={counts.stores} "
        f"n_products(distinct product_id)={counts.products} "
        f"n_prices(rows kept)={counts.prices}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
