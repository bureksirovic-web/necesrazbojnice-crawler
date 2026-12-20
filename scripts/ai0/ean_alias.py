"""#637. Build one chain's reviewed EAN aliases from an extracted crawl day.

See docs/ean-alias.md. No database access until explicit --publish.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import json
import logging
import re
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

import asyncpg

from common.barcodes import MIN_ALIAS_CONFIDENCE, is_degenerate_ean, normalize_barcode
from crawler.cli import daily
from scripts.ai0 import enrich_batch
from service.listing_queries import fold_name
from service.pack_size import canonicalise_pack
from service.product_info import canonical_ean
from service.search_groups import _normalize_brand

DDL = (
    Path(__file__).resolve().parents[2]
    / "service/db/migrations/2026-12-15_ean_alias.sql"
)
PREFIXES = ("385888", "385889", "385989")
PACKAGE = re.compile(
    r"\b(tetra[\s-]*pak|tb|brik|karton|pet|staklo|limenka|lim|tuba|vrecica|staklenka)\b"
)
SIZE = re.compile(r"(?<![\d.])\d+(?:\.\d+)?\s*(?:kg|gr?|ml|cl|dl|l)\b")
METHOD = "pack-v1+qwen+human"


GTIN_LENGTHS = (8, 12, 13, 14)
PERCENT = re.compile(r"(\d+(?:\.\d+)?)\s*%")


def strict_ean(raw: str) -> str | None:
    """Canonical key of a real GTIN as published, else None.

    `is_valid_ean` accepts any 8-14 digit string, so a 9, 10, 11 digit or
    padded-to-15 code can carry a coincidental check digit. Only the four GTIN
    lengths are accepted for alias evidence (#637).
    """
    raw = raw.strip()
    if len(raw) not in GTIN_LENGTHS or not raw.isdigit():
        return None
    return canonical_ean(raw)


@lru_cache(maxsize=16384)
def brand_key(raw: str) -> str:
    return re.sub(r"[\W_]+", " ", _normalize_brand(raw) or "").strip()


def _variant_differs(ours: tuple, theirs: tuple) -> bool:
    """Both titles carry a distinct word the other lacks (jagoda vs vanilija).

    Extra words on one side only (lot numbers, "pure", a repeated brand) and
    truncated spellings ("mlij." for "mlijeko") are feed noise, not evidence.
    """

    def unmatched(a: tuple, b: tuple) -> bool:
        return any(
            len(x) >= 4
            and x.isalpha()
            and not any(len(y) >= 3 and (x.startswith(y) or y.startswith(x)) for y in b)
            for x in a
        )

    return unmatched(ours, theirs) and unmatched(theirs, ours)


@dataclass(frozen=True)
class Listing:
    chain: str
    ean: str
    brand: str
    name: str
    quantity: str
    unit: str
    product_id: str

    def fingerprint(self) -> str:
        # Match the importer's NULL convention and the reader's jsonb_build_array.
        return json.dumps(
            [self.name, self.brand or None, self.quantity or None, self.unit or None]
        )

    def identity(self, *, expected_brand: str = "") -> tuple | None:
        """Only explicit single packs. Keep variant tokens including percentages."""
        brand = brand_key(self.brand)
        if not self.brand and expected_brand:
            # Secondary evidence only. Both reviewed listings need a real brand.
            if f" {expected_brand} " in f" {brand_key(self.name)} ":
                brand = expected_brand
        if brand in {"", "nema brend", "bez brenda"}:
            return None
        name = re.sub(r"(?<=\d),(?=\d)", ".", fold_name(self.name))
        packages = PACKAGE.findall(name)
        if len(packages) > 1 or len(SIZE.findall(name)) > 1:
            return None
        package = packages[0] if packages else ""
        if package in {"tb", "brik", "karton"} or package.startswith("tetra"):
            package = "tetrapak"
        elif package == "lim":
            package = "limenka"
        # Kaufland records KOM as the sales unit. A bare number must
        # describe one piece or agree with the measured pack in base units.
        if self.unit.lower() in {"kom", "ko"} and re.fullmatch(
            r"\d+(?:[.,]\d+)?", self.quantity
        ):
            pack = canonicalise_pack(name, None, None)
            if Decimal(self.quantity.replace(",", ".")) not in (1, pack.size):
                return None
        else:
            unit = None if self.unit.lower() in {"kom", "ko"} else self.unit
            pack = canonicalise_pack(name, self.quantity, unit)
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
        brand_pattern = r"[\W_]+".join(map(re.escape, brand.split()))
        name, removed = re.subn(rf"\b{brand_pattern}\b", " ", name)
        # Some feeds repeat just the surname of a multiword brand at the
        # end of the title ("Riso Gallo" / "riža arborio ... Gallo").
        if not removed and " " in brand:
            last = brand.split()[-1]
            if len(last) >= 4 and last.isalpha():
                name = re.sub(rf"\b{last}\s*$", "", name)
        tokens = sorted(re.findall(r"\d+(?:\.\d+)?|[^\W\d]+|[%+]", name))
        if not tokens or not any(token.isalpha() for token in tokens):
            return None
        return brand, tuple(tokens), pack.unit_base, pack.size, package

    def conflicts(self, key: tuple) -> bool:
        """Whether this occurrence of a pair's barcode contradicts its identity.

        The two listings that form a pair must match `identity()` exactly. Every
        OTHER chain that sells the same barcode is only checked for evidence of
        a different product (brand, measured pack, packaging, fat percentage);
        a title that cannot be parsed, or names no brand, proves nothing.
        """
        if strict_ean(self.ean) is None:
            return True
        brand, tokens, unit_base, size, package = key
        found = self.identity(expected_brand=brand)
        if found == key:
            return False
        own_brand = brand_key(self.brand)
        if found:
            own_brand = found[0]
        if own_brand and own_brand not in {"nema brend", "bez brenda"}:
            first, second = own_brand.split(), brand.split()
            if first[: len(second)] != second and second[: len(first)] != first:
                return True
        if found:
            _, _, other_base, other_size, other_package = found
            if (other_base, other_size) != (unit_base, size):
                return True
            if package and other_package and package != other_package:
                return True
            # Same brand and pack but different remaining words (flavour,
            # variant): a different product sold under the same barcode.
            if _variant_differs(tokens, found[1]):
                return True
        else:
            name = re.sub(r"(?<=\d),(?=\d)", ".", fold_name(self.name))
            if self.unit.lower() in {"kom", "ko"} and re.fullmatch(
                r"\d+(?:[.,]\d+)?", self.quantity
            ):
                pack = canonicalise_pack(name, None, None)
            else:
                unit = None if self.unit.lower() in {"kom", "ko"} else self.unit
                pack = canonicalise_pack(name, self.quantity, unit)
            if (
                pack.trusted
                and pack.unit_base in {"l", "kg"}
                and not pack.disagreement
                and pack.pack_count == 1
                and not pack.wholesale_case
                and (pack.unit_base, pack.size) != (unit_base, size)
            ):
                return True
            if (
                pack.trusted
                and (pack.unit_base, pack.size) == (unit_base, size)
                and not pack.disagreement
                and pack.pack_count == 1
                and not pack.wholesale_case
            ):
                rest = SIZE.sub(" ", PACKAGE.sub(" ", name))
                rest = re.sub(r"%\s*m\.?m\b", "%", rest)
                for word in brand.split():
                    rest = re.sub(rf"\b{re.escape(word)}\b", " ", rest)
                other = sorted(re.findall(r"\d+(?:\.\d+)?|[^\W\d]+|[%+]", rest))
                if _variant_differs(tokens, tuple(other)):
                    return True
            packages = PACKAGE.findall(name)
            if (
                package
                and packages
                and {
                    "tetrapak"
                    if p in {"tb", "brik", "karton"} or p.startswith("tetra")
                    else p
                    for p in packages
                }
                - {package}
            ):
                return True
        percents = set(
            PERCENT.findall(re.sub(r"(?<=\d),(?=\d)", ".", fold_name(self.name)))
        )
        wanted = {t for t in tokens if t.replace(".", "").isdigit() and "%" in tokens}
        if percents and wanted and not percents & wanted:
            return True
        return False


@dataclass(frozen=True)
class Pair:
    retailer: Listing
    canonical: Listing

    @property
    def band(self) -> str:
        return "high" if PACKAGE.search(fold_name(self.retailer.name)) else "medium"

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
                row["product_id"].strip(),
            )


def candidates(
    day: Path, chain: str, *, blocked: list[Pair] | None = None
) -> tuple[list[Pair], Counter[str]]:
    """One-to-one matches. Prefixes measure exposure, never equivalence."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]*", chain):
        raise ValueError("invalid chain")
    target = day / chain / "products.csv"
    paths = sorted(day.glob("*/products.csv"))
    counts: Counter[str] = Counter(
        high=0, medium=0, blocked=0, high_pairs=0, medium_pairs=0
    )
    present: Counter = Counter()
    own: dict[tuple, dict[str, Listing]] = defaultdict(dict)
    for item in listings(target):
        counts["rows"] += 1
        present[normalize_barcode(item.ean)] += 1
        if item.ean.startswith(PREFIXES):
            counts[item.ean[:6]] += 1
        if (
            not is_degenerate_ean(item.ean)
            and (ean := strict_ean(item.ean))
            and (key := item.identity())
        ):
            own[key][ean] = item

    brands = {key[0] for key in own}
    unmatched = present.copy()
    matches: dict[tuple, dict[str, Listing]] = defaultdict(dict)
    for path in paths:
        if path == target:
            continue
        for item in listings(path):
            ean = normalize_barcode(item.ean)
            if ean in present:
                unmatched.pop(ean, None)
                continue
            if brand_key(item.brand) not in brands or is_degenerate_ean(item.ean):
                continue
            if (ean := strict_ean(item.ean)) and (key := item.identity()) in own:
                matches[key].setdefault(ean, item)
    counts["no_exact_ean"] = unmatched.total()
    counts["chains"] = len(paths)

    # Revisit EVERY occurrence of the candidate barcodes on both sides,
    # including other brands, padded codes, unparseable packs and target
    # barcodes seen outside the target. Only the small set of possible matches
    # needs this pass. Titles of other chains vary freely ("PURE", "LOT:...",
    # "1/1"), so an occurrence blocks only on evidence of a DIFFERENT product.
    possible = {k for k in matches if len(own[k]) == len(matches[k]) == 1}
    relevant = {ean: k for k in possible for ean in (*own[k], *matches[k])}
    conflicted: set[str] = set()
    if relevant:
        for path in paths:
            for item in listings(path):
                if (ean := normalize_barcode(item.ean)) in relevant and (
                    item.conflicts(relevant[ean])
                ):
                    conflicted.add(ean)

    # One retailer code maps to one canonical barcode and no barcode is on
    # both sides: conflicting or chained pairs are all dropped, never picked.
    uses: Counter = Counter()
    for key in possible:
        uses.update(normalize_barcode(e) for e in (*own[key], *matches[key]))

    unique = []
    for key in sorted(possible, key=repr):
        ((retailer_ean, retailer),) = own[key].items()
        ((other_ean, other),) = matches[key].items()
        pair = Pair(retailer, other)
        counts[f"{pair.band}_pairs"] += 1
        if (
            retailer_ean in conflicted
            or other_ean in conflicted
            or uses[retailer_ean] != 1
            or uses[other_ean] != 1
        ):
            counts["blocked"] += 1
            if blocked is not None:
                blocked.append(pair)
            continue
        counts[pair.band] += 1
        unique.append(pair)
    if blocked is not None:
        blocked.sort(
            key=lambda p: (
                normalize_barcode(p.retailer.ean) not in unmatched,
                p.band,
                p.key,
            )
        )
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


def snapshot(day: Path) -> dict[str, str]:
    """Use the crawler's independent roster and completeness thresholds."""
    version = date.fromisoformat(day.name)
    if version.isoformat() != day.name or version > date.today():
        raise ValueError("invalid archive day")
    paths = sorted(day.glob("*/products.csv"))
    if {p.parent.name for p in paths} != set(daily.EXPECTED):
        raise ValueError("incomplete chain roster")
    digest = hashlib.sha256()
    for path in paths:
        chain = path.parent.name
        counts = daily.count_rows(path.parent)
        if not counts or not counts.products or not daily.is_complete(chain, counts):
            raise ValueError(f"incomplete archive for {chain}")
        digest.update(chain.encode())
        with path.open("rb") as stream:
            digest.update(hashlib.file_digest(stream, "sha256").digest())
    return {"day": day.name, "sha256": digest.hexdigest()}


def reviewed_inputs(day: Path, chain: str) -> tuple[list[Pair], dict[str, str]]:
    version = snapshot(day)
    pairs, _ = candidates(day, chain)
    if snapshot(day) != version:
        raise ValueError("archive changed during matching")
    return pairs, version


def packet(
    pairs: list[Pair],
    votes: dict[str, float],
    version: dict[str, str],
    *,
    chain: str | None = None,
) -> dict:
    """Blind review of every proposed listing that could be served."""
    if set(votes) != {p.key for p in pairs} or not all(
        map(valid_score, votes.values())
    ):
        raise ValueError("proposals do not match this archive")
    positives = sorted(
        (p for p in pairs if votes[p.key] >= MIN_ALIAS_CONFIDENCE), key=lambda p: p.key
    )
    review = [{"key": p.key, **asdict(p), "approved": None} for p in positives]
    if not review:
        # With no surviving pairs the digest would otherwise be identical
        # for every chain in the archive. Require an explicit removal vote.
        if pairs:
            chain = pairs[0].retailer.chain
        if not chain:
            raise ValueError("revocation requires a chain")
        review = [{"revoke_all": chain, "approved": None}]
    payload = json.dumps(
        [version, votes] if positives else [version, votes, review], sort_keys=True
    )
    return {
        "snapshot": version,
        "batch": hashlib.sha256(payload.encode()).hexdigest(),
        "review": review,
    }


async def publish(
    database: str, chain: str, day: Path, votes: dict[str, float], review: dict
) -> None:
    if not re.fullmatch(r"cjena_stage_[a-z0-9_]+", database):
        raise ValueError("staging database required")
    pairs, version = reviewed_inputs(day, chain)
    if any(p.retailer.chain != chain for p in pairs):
        raise ValueError("expected a single-chain batch")
    for pair in pairs:
        key = pair.retailer.identity()
        if (
            not pair.retailer.product_id
            or not pair.canonical.product_id
            or pair.canonical.chain == chain
            or not key
            or pair.canonical.identity() != key
        ):
            raise ValueError("unsafe alias pair")
    expected = packet(pairs, votes, version, chain=chain)
    for row in expected["review"]:
        row["approved"] = True
    if review != expected or any(
        row["approved"] is not True for row in review["review"]
    ):
        raise ValueError("missing, changed or failed human review")
    accepted = [p for p in pairs if votes[p.key] >= MIN_ALIAS_CONFIDENCE]
    source_day = date.fromisoformat(version["day"])
    conn = await asyncpg.connect(database=database, host="/run/postgresql", port=5432)
    try:
        async with conn.transaction():
            if await conn.fetchval("SELECT current_database()") != database:
                raise ValueError("unexpected staging database")
            await conn.execute(DDL.read_text())
            await conn.execute("LOCK TABLE cjena.ean_alias IN SHARE ROW EXCLUSIVE MODE")
            current = await conn.fetchrow(
                """SELECT snapshot_day, batch_hash FROM cjena.ean_alias_snapshot
                   WHERE chain = $1 AND method = $2""",
                chain,
                METHOD,
            )
            if current and current["snapshot_day"] >= source_day:
                if (
                    current["snapshot_day"] == source_day
                    and current["batch_hash"] == expected["batch"]
                ):
                    return
                raise ValueError("stale or conflicting alias snapshot")
            await conn.execute(
                """INSERT INTO cjena.ean_alias_snapshot (chain, method, snapshot_day, batch_hash)
                   VALUES ($1, $2, $3, $4)
                   ON CONFLICT (chain, method) DO UPDATE
                   SET snapshot_day = excluded.snapshot_day, batch_hash = excluded.batch_hash""",
                chain,
                METHOD,
                source_day,
                expected["batch"],
            )
            await conn.execute(
                "DELETE FROM cjena.ean_alias WHERE chain = $1 AND method = $2",
                chain,
                METHOD,
            )
            await conn.executemany(
                """INSERT INTO cjena.ean_alias
                   (chain, chain_ean, canonical_ean, method, confidence,
                    retailer_code, retailer_pack, canonical_chain, canonical_code,
                    canonical_pack, snapshot_day, batch_hash)
                   VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)""",
                [
                    (
                        chain,
                        normalize_barcode(p.retailer.ean),
                        normalize_barcode(p.canonical.ean),
                        METHOD,
                        Decimal(str(votes[p.key])),
                        p.retailer.product_id,
                        p.retailer.fingerprint(),
                        p.canonical.chain,
                        p.canonical.product_id,
                        p.canonical.fingerprint(),
                        source_day,
                        expected["batch"],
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
    parser.add_argument(
        "--samples", type=int, default=0, help="preview matched and blocked pairs"
    )
    args = parser.parse_args()
    if not args.propose and not args.publish:
        blocked: list[Pair] = []
        pairs, counts = candidates(args.day, args.chain, blocked=blocked)
        print(json.dumps(counts, sort_keys=True))
        for pair in (pairs + blocked)[: max(0, args.samples)]:
            print(
                json.dumps(
                    {"band": pair.band, "blocked": pair in blocked, **asdict(pair)},
                    ensure_ascii=False,
                )
            )
        return
    if args.propose:
        pairs, version = reviewed_inputs(args.day, args.chain)
        votes = asyncio.run(propose(pairs))
        review = packet(pairs, votes, version, chain=args.chain)
        args.propose.mkdir()
        (args.propose / "votes.json").write_text(json.dumps(votes))
        (args.propose / "review.json").write_text(
            json.dumps(review, ensure_ascii=False, indent=2)
        )
    if args.publish:
        votes = json.loads((args.publish / "votes.json").read_text())
        review = json.loads((args.publish / "review.json").read_text())
        asyncio.run(publish(args.database, args.chain, args.day, votes, review))
        print(
            f"Published {sum(v >= MIN_ALIAS_CONFIDENCE for v in votes.values())} aliases"
        )


if __name__ == "__main__":
    logging.getLogger("pack_size").setLevel(logging.ERROR)
    main()
