"""Staging measurement of a chain's raw export for daily.py EXPECTED (#464b).

Crawls one chain through the production crawler.crawl.crawl_chain path into
a fresh daily.Paths staging layout, gates the raw export, and copies
stores.csv/products.csv/prices.csv to --out only after every gate passes.
Offline-testable: main(argv) takes explicit --scratch and --out paths, so
tests run it against tmp_path without touching the repo evidence.

The listed store IDs are enumerated from the adapter's own get_index
entries (entry[1] is a Store object or a plain string, depending on the
adapter) — no chain-specific imports here. Date stepping back is allowed
only for the adapter get_index ValueError meaning "no goods files for
that date"; a DNS, robots or parse error fails the run loudly.

Run from the repo root:
    uv run python evidence/pharmacy-geo-464b/scratch_counts.py <chain> \
        [--date YYYY-MM-DD] [--scratch DIR] [--out DIR]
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

from crawler.cli.daily import Paths, count_rows  # noqa: E402
from crawler.crawl import CRAWLERS, crawl_chain  # noqa: E402
from crawler.store.models import Store  # noqa: E402

EVIDENCE_DIR = Path(__file__).resolve().parent
CSV_NAMES = ("stores.csv", "products.csv", "prices.csv")
MAX_STEP_BACK = 30
# The adapters' "no goods files for this date" ValueError, recognised by
# its message shape (Talan: "No Talan goods price list found on the
# index page for <date>"; Skupnjak: "No Ljekarne Skupnjak goods file
# found on the index page"). Any other ValueError (a parse failure, say)
# propagates instead of stepping the date back.
NO_GOODS_FILES = re.compile(r"^No .+ goods (?:price list|file) found")


def listed_store_ids(entries) -> list[str]:
    """Store IDs of the selected get_index entries, derived generically:
    entry[1] is a Store object or a plain string, per adapter."""
    ids = []
    for entry in entries:
        item = entry[1]
        ids.append(item.store_id if isinstance(item, Store) else str(item))
    return ids


def raw_store_ids(chain_dir: Path) -> list[str]:
    with open(chain_dir / "stores.csv", newline="", encoding="utf-8") as f:
        return [row["store_id"] for row in csv.DictReader(f)]


def price_row_counts(chain_dir: Path) -> dict[str, int]:
    counts: dict[str, int] = {}
    with open(chain_dir / "prices.csv", newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            counts[row["store_id"]] = counts.get(row["store_id"], 0) + 1
    return counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("chain", choices=sorted(CRAWLERS))
    parser.add_argument(
        "--date",
        type=datetime.date.fromisoformat,
        default=None,
        help="requested date (default: today); steps back on empty days",
    )
    parser.add_argument(
        "--scratch",
        type=Path,
        default=EVIDENCE_DIR / "scratch",
        help="fresh daily.Paths staging root (default: evidence-local)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="destination of the three raw CSVs (default: evidence-local)",
    )
    args = parser.parse_args(argv)
    out = args.out if args.out is not None else EVIDENCE_DIR / args.chain

    # INFO logging so a redirected stderr (evidence/<chain>/stderr.log)
    # records the crawl's fetch/parse outcomes, not an empty file.
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s:%(name)s:%(levelname)s:%(message)s",
        stream=sys.stderr,
        force=True,
    )

    # A fresh scratch directory: stale CSVs from an earlier run must not
    # pass the gates, so a nonempty scratch fails closed.
    if args.scratch.exists() and any(args.scratch.iterdir()):
        print(f"FAIL: scratch {args.scratch} already exists and is not empty")
        return 1

    # The registry is deliberately generic across all chains (get_index
    # signatures differ per adapter), so the instance is Any-typed here.
    crawler = cast(Any, CRAWLERS[args.chain])()
    requested = args.date or datetime.date.today()

    # Step the date back only on the adapter's "no goods files for this
    # date" ValueError (message shape NO_GOODS_FILES above); every other
    # failure (DNS, robots, parse) propagates.
    date = requested
    entries = None
    for _ in range(MAX_STEP_BACK):
        try:
            entries = crawler.get_index(date)
            break
        except ValueError as e:
            if not NO_GOODS_FILES.match(str(e)):
                raise
            print(f"{date}: no goods files ({e}); stepping back")
            date -= datetime.timedelta(days=1)
    if entries is None:
        print(
            f"No {args.chain} price lists in the {MAX_STEP_BACK} days before {requested}"
        )
        return 1

    listed_ids = listed_store_ids(entries)
    print(f"listed stores for {date}: {', '.join(listed_ids)}")

    # The production crawl path into a fresh staging layout. crawl_chain
    # builds its own crawler instance (main's signature takes no crawler),
    # so the enumeration crawler above and the crawl each carry their own
    # pacing clock; sharing one instance across the phases is deferred to
    # #701.
    paths = Paths(root=args.scratch, day=date, archive_dir=args.scratch / "archive")
    chain_dir = paths.staging / args.chain
    result = crawl_chain(args.chain, date, chain_dir)

    # Gate 1: all three raw CSVs exist (a crawl that wrote nothing fails here).
    missing = [name for name in CSV_NAMES if not (chain_dir / name).is_file()]
    if missing:
        print(f"FAIL: missing raw CSVs in {chain_dir}: {', '.join(missing)}")
        return 1

    # Gate 2: count_rows on the raw export equals the CrawlResult counters.
    counts = count_rows(chain_dir)
    measured = (result.n_stores, result.n_products, result.n_prices)
    if counts is None or tuple(counts) != measured:
        print(f"FAIL: count_rows {counts} != CrawlResult {measured}")
        return 1
    assert counts is not None  # narrowed for the counts line below

    # Gate 3: the raw store IDs exactly equal the listed IDs.
    store_ids = raw_store_ids(chain_dir)
    if sorted(store_ids) != sorted(listed_ids) or len(set(store_ids)) != len(store_ids):
        print(f"FAIL: raw store IDs {sorted(store_ids)} != listed {sorted(listed_ids)}")
        return 1

    # Gate 4: every listed store has a positive price-row count.
    per_store = price_row_counts(chain_dir)
    empty = [sid for sid in listed_ids if per_store.get(sid, 0) <= 0]
    if empty:
        print(f"FAIL: stores with no price rows: {', '.join(empty)}")
        return 1

    # All gates passed: copy the raw export to --out.
    out.mkdir(parents=True, exist_ok=True)
    for name in CSV_NAMES:
        shutil.copy2(chain_dir / name, out / name)

    print(f"measured date: {date}")
    for sid in store_ids:
        print(f"{sid}: price rows={per_store[sid]}")
    print(
        f"n_stores={counts.stores} n_products(distinct product_id)={counts.products} "
        f"n_prices(rows kept)={counts.prices}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
