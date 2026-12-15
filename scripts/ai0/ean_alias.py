"""#637. Build one chain's reviewed EAN aliases from an extracted crawl day.

See docs/ean-alias.md. No database access until explicit --publish.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import json
import re
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from decimal import Decimal
from pathlib import Path

import asyncpg

from common.barcodes import MIN_ALIAS_CONFIDENCE, is_degenerate_ean, normalize_barcode
from scripts.ai0 import enrich_batch
from service.listing_queries import fold_name
from service.pack_size import canonicalise_pack
from service.product_info import canonical_ean

DDL = (
    Path(__file__).resolve().parents[2]
    / "service/db/migrations/2026-12-15_ean_alias.sql"
)
PREFIXES = ("385888", "385889", "385989")
PACKAGE = re.compile(r"\b(tetra\s*pak|tb|pet|staklo|limenka)\b")
SIZE = re.compile(r"(?<![\d.])\d+(?:\.\d+)?\s*(?:kg|g|ml|cl|dl|l)\b")
METHOD = "pack-v1+qwen+human"


@dataclass(frozen=True)
class Listing:
    chain: str
    ean: str
    brand: str
    name: str
    quantity: str
    unit: str

    def identity(self) -> tuple | None:
        """Only explicit single packs. Keep variant tokens including percentages."""
        brand = fold_name(self.brand).strip()
        if brand in {"", "-", "no brand", "nema brend", "bez brenda"}:
            return None
        name = re.sub(r"(?<=\d),(?=\d)", ".", fold_name(self.name))
        packages = PACKAGE.findall(name)
        if len(packages) != 1 or len(SIZE.findall(name)) != 1:
            return None
        package = packages[0]
        if package == "tb" or package.startswith("tetra"):
            package = "tetrapak"
        # Kaufland records KOM as the sales unit. A bare number must
        # describe one piece or agree with the measured pack in base units.
        if self.unit.lower() in {"kom", "ko"} and re.fullmatch(
            r"\d+(?:[.,]\d+)?", self.quantity
        ):
            pack = canonicalise_pack(name, None, None)
            if Decimal(self.quantity.replace(",", ".")) not in (1, pack.size):
                return None
        else:
            pack = canonicalise_pack(name, self.quantity, self.unit)
        if (
            not pack.trusted
            or pack.unit_base not in {"l", "kg"}
            or pack.disagreement
            or pack.pack_count != 1
            or pack.wholesale_case
        ):
            return None
        name = SIZE.sub(" ", PACKAGE.sub(" ", name))
        name = re.sub(r"%\s*m\.?m\b", "%", name)
        name = re.sub(rf"\b{re.escape(brand)}\b", " ", name)
        tokens = sorted(re.findall(r"\d+(?:\.\d+)?|[^\W\d]+|[%+]", name))
        if not tokens or not any(token.isalpha() for token in tokens):
            return None
        return brand, tuple(tokens), pack.unit_base, pack.size, package


@dataclass(frozen=True)
class Pair:
    retailer: Listing
    canonical: Listing

    @property
    def key(self) -> str:
        data = json.dumps(asdict(self), sort_keys=True)
        return hashlib.sha256((METHOD + data).encode()).hexdigest()


def listings(path: Path) -> Iterator[Listing]:
    with path.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            yield Listing(
                path.parent.name,
                row["barcode"].strip(),
                row["brand"].strip(),
                row["name"].strip(),
                row["quantity"].strip(),
                row["unit"].strip(),
            )


def candidates(day: Path, chain: str) -> tuple[list[Pair], Counter[str]]:
    """One-to-one matches only. Prefix counts measure exposure, never equivalence."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]*", chain):
        raise ValueError("invalid chain")
    target = day / chain / "products.csv"
    counts: Counter[str] = Counter()
    present = set()
    own: dict[tuple, dict[str, Listing]] = defaultdict(dict)
    identities: dict[str, set[tuple]] = defaultdict(set)
    for item in listings(target):
        counts["rows"] += 1
        present.add(normalize_barcode(item.ean))
        if item.ean.startswith(PREFIXES):
            counts[item.ean[:6]] += 1
        if chain == "kaufland" and not item.ean.startswith(PREFIXES):
            continue
        if (
            not is_degenerate_ean(item.ean)
            and (ean := canonical_ean(item.ean))
            and (key := item.identity())
        ):
            own[key][ean] = item
            identities[ean].add(key)

    brands = {key[0] for key in own}
    matches: dict[tuple, dict[str, Listing]] = defaultdict(dict)
    for path in sorted(day.glob("*/products.csv")):
        if path == target:
            continue
        for item in listings(path):
            if fold_name(item.brand) not in brands or is_degenerate_ean(item.ean):
                continue
            ean = canonical_ean(item.ean)
            if not ean or ean in present:
                continue
            key = item.identity()
            if key is not None:
                identities[ean].add(key)
                if key in own:
                    matches[key].setdefault(ean, item)
    # Even a single matching row is unsafe if the same barcode has a
    # different explicit identity elsewhere in this crawl.
    unique = []
    for key, others in matches.items():
        if len(own[key]) != 1 or len(others) != 1:
            continue
        ((retailer_ean, retailer),) = own[key].items()
        ((other_ean, other),) = others.items()
        if len(identities[retailer_ean]) == len(identities[other_ean]) == 1:
            unique.append(Pair(retailer, other))
    counts["candidates"] = len(unique)
    return sorted(unique, key=lambda p: p.key), counts


async def propose(pairs: list[Pair]) -> dict[str, float]:
    """Only numeric confidence scores. Never ask for a replacement barcode or prose."""
    votes = {}
    for pair in pairs:
        if not enrich_batch.offpeak_ok():
            raise RuntimeError("local Qwen off-peak/load gate closed")
        response = await enrich_batch._post_completion(
            asdict(pair),
            "ean_alias",
            enrich_batch.DEFAULT_BASE_URL,
            enrich_batch.DEFAULT_REQUEST_TIMEOUT,
        )
        vote = json.loads(response)
        if (
            not isinstance(vote, dict)
            or set(vote) != {"confidence"}
            or not valid_score(vote["confidence"])
        ):
            raise ValueError("invalid alias proposal")
        votes[pair.key] = vote["confidence"]
    return votes


def valid_score(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and 0 <= value <= 1
    )


def packet(pairs: list[Pair], votes: dict[str, float]) -> dict:
    """Blind, reproducible sample of positive proposals, all for small batches."""
    if set(votes) != {p.key for p in pairs} or not all(
        map(valid_score, votes.values())
    ):
        raise ValueError("proposals do not match this archive")
    positives = sorted(
        (p for p in pairs if votes[p.key] >= MIN_ALIAS_CONFIDENCE), key=lambda p: p.key
    )
    held_out = positives[: max(50, (len(positives) + 9) // 10)]
    return {
        "batch": hashlib.sha256(json.dumps(votes, sort_keys=True).encode()).hexdigest(),
        "review": [{"key": p.key, **asdict(p), "approved": None} for p in held_out],
    }


async def publish(
    database: str, chain: str, pairs: list[Pair], votes: dict[str, float], review: dict
) -> None:
    if not re.fullmatch(r"cjena_stage_[a-z0-9_]+", database):
        raise ValueError("staging database required")
    if not pairs or any(p.retailer.chain != chain for p in pairs):
        raise ValueError("expected a non-empty single-chain batch")
    for pair in pairs:
        key = pair.retailer.identity()
        if pair.canonical.chain == chain or not key or pair.canonical.identity() != key:
            raise ValueError("unsafe alias pair")
    expected = packet(pairs, votes)
    for row in expected["review"]:
        row["approved"] = True
    if (
        not expected["review"]
        or review != expected
        or any(row["approved"] is not True for row in review["review"])
    ):
        raise ValueError("missing, changed or failed human review")
    accepted = [p for p in pairs if votes[p.key] >= MIN_ALIAS_CONFIDENCE]
    conn = await asyncpg.connect(database=database, host="/run/postgresql", port=5432)
    try:
        async with conn.transaction():
            if await conn.fetchval("SELECT current_database()") != database:
                raise ValueError("unexpected staging database")
            await conn.execute(DDL.read_text())
            await conn.execute("LOCK TABLE cjena.ean_alias IN SHARE ROW EXCLUSIVE MODE")
            await conn.execute(
                "DELETE FROM cjena.ean_alias WHERE chain = $1 AND method = $2",
                chain,
                METHOD,
            )
            await conn.executemany(
                """INSERT INTO cjena.ean_alias
                   (chain, chain_ean, canonical_ean, method, confidence)
                   VALUES ($1, $2, $3, $4, $5)""",
                [
                    (
                        chain,
                        normalize_barcode(p.retailer.ean),
                        normalize_barcode(p.canonical.ean),
                        METHOD,
                        Decimal(str(votes[p.key])),
                    )
                    for p in accepted
                ],
            )
    finally:
        await conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("day", type=Path, help="crawl-root/data/YYYY-MM-DD")
    parser.add_argument("--chain", default="kaufland")
    parser.add_argument("--database", default="cjena_stage_grocery")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--propose", type=Path, metavar="BATCH_DIR")
    action.add_argument("--publish", type=Path, metavar="BATCH_DIR")
    args = parser.parse_args()
    pairs, counts = candidates(args.day, args.chain)
    print(json.dumps(counts, sort_keys=True))
    if args.propose:
        votes = asyncio.run(propose(pairs))
        review = packet(pairs, votes)
        args.propose.mkdir()
        (args.propose / "votes.json").write_text(json.dumps(votes))
        (args.propose / "review.json").write_text(
            json.dumps(review, ensure_ascii=False, indent=2)
        )
    if args.publish:
        votes = json.loads((args.publish / "votes.json").read_text())
        review = json.loads((args.publish / "review.json").read_text())
        asyncio.run(publish(args.database, args.chain, pairs, votes, review))
        print(
            f"Published {sum(v >= MIN_ALIAS_CONFIDENCE for v in votes.values())} aliases"
        )


if __name__ == "__main__":
    main()
