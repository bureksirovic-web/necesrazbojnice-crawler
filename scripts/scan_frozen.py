"""Re-record #650 from the bundled one-day crawl subset, never a running DB.

    python scripts/scan_frozen.py --regenerate --db cjena_stage_scan

Requires PostgreSQL server binaries and contrib (as an ordinary user). --db
names a database created inside a fresh temporary cluster. PostgreSQL runs
in single-user mode over pipes, with no listener, DSN or shared state.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from contextlib import asynccontextmanager, contextmanager
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import quote

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from scripts.rollout_scan_alias import DB, STAGE_NAME, rollout_sql  # noqa: E402

FIXTURES = ROOT / "tests/fixtures/scan_frozen"
SCHEMA = (
    ROOT / "service/db/psql.sql",
    ROOT / "service/db/cjena_schema.sql",
    ROOT / "service/db/migrations/2026-12-10_current_store_prices.sql",
    ROOT / "service/db/migrations/2026-12-13_product_facts.sql",
    FIXTURES / "product_equiv_v1.sql",
)
TOWNS = ("djakovo", "zagreb", "gornji-bogicevci")


def canonical(record) -> bytes:
    return (
        json.dumps(
            record,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
        + b"\n"
    )


def _literal(value) -> str:
    """EXECUTE parameters for the scan queries (types inferred by PREPARE)."""
    if value is None:
        return "NULL"
    if isinstance(value, (tuple, list)):
        if not value:
            return "'{}'"
        return "ARRAY[" + ",".join(map(_literal, value)) + "]"
    if isinstance(value, (int, float)):
        return str(value)
    return "'" + str(value).replace("'", "''") + "'"


class ScratchDB:
    """Run the router's actual parameterized SQL in a standalone backend."""

    def __init__(self, process):
        self.process = process
        self.acquired = False
        self.depth = 0

    @asynccontextmanager
    async def acquire(self):
        # Model a one-connection pool. A nested checkout would deadlock.
        if self.acquired:
            raise RuntimeError("scan escaped its pinned connection")
        self.acquired = True
        try:
            yield self
        finally:
            self.acquired = False

    @asynccontextmanager
    async def transaction(self, *, isolation="repeatable_read", readonly=True):
        if isolation != "repeatable_read" or not readonly:
            raise ValueError("expected a read-only repeatable-read scan")
        if self.depth:
            # asyncpg nests a transaction() inside an open transaction as a
            # SAVEPOINT (#723 fetch_in_savepoint); these reads are read-only,
            # so the savepoint needs no backend statement and a nested
            # BEGIN/ROLLBACK pair must not abort the pinned scan transaction.
            yield
            return
        self.depth += 1
        self.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;")
        try:
            yield
        finally:
            self.depth -= 1
            self.execute("ROLLBACK;")

    def execute(self, sql):
        # -j ends a command on semicolon + blank line. COPY emits the marker
        # even for an empty result. exit_on_error makes SQL errors fatal.
        sql = re.sub(r"\n\s*\n", "\n", sql.strip())
        self.process.stdin.write(sql + "\nCOPY (SELECT 'SCAN_END') TO STDOUT;\n\n")
        self.process.stdin.flush()
        output = []
        for line in self.process.stdout:
            if line.endswith("SCAN_END\n"):
                return output
            output.append(line)
        raise RuntimeError("scratch PostgreSQL exited:\n" + "".join(output))

    async def fetch(self, sql, *args):
        params = "(" + ",".join(map(_literal, args)) + ")" if args else ""
        lines = self.execute(f"""
            PREPARE scan AS SELECT array_to_json(ARRAY(
                SELECT row_to_json(r) FROM ({sql}) r
            )) AS payload;
            EXECUTE scan{params};
            DEALLOCATE scan;
        """)
        # Always one JSON array, including [] on misses. Unexpected backend
        # output must fail rather than silently turn a hit into a miss.
        (payload,) = (line for line in lines if 'payload = "' in line)
        decoder = json.JSONDecoder(parse_float=Decimal)
        rows, _ = decoder.raw_decode(payload.split('payload = "', 1)[1])
        for row in rows:
            # Restore the asyncpg types used by the offer and history paths.
            for field in ("price_date", "anchor_price_date"):
                if row.get(field):
                    row[field] = dt.date.fromisoformat(row[field])
            for field in ("lat", "lon", "distance_m"):
                if row.get(field) is not None:
                    row[field] = float(row[field])
        return rows

    async def fetchrow(self, sql, *args):
        return next(iter(await self.fetch(sql, *args)), None)


@contextmanager
def scratch(database, *, supplemental=False):
    if not STAGE_NAME.fullmatch(database):
        raise ValueError("expected a cjena_stage_* scratch database name")
    bindir = Path(subprocess.check_output(["pg_config", "--bindir"], text=True).strip())
    with tempfile.TemporaryDirectory(prefix="scan-frozen-") as directory:
        subprocess.run(
            [
                bindir / "initdb",
                "-D",
                directory,
                "--no-sync",
                "-A",
                "reject",
                "--no-locale",
                "-E",
                "UTF8",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        backend = [
            bindir / "postgres",
            "--single",
            "-F",
            "-j",
            "-D",
            directory,
            "-c",
            "exit_on_error=on",
            "-c",
            "log_min_messages=error",
        ]
        subprocess.run(
            [*backend, "postgres"],
            input=f'CREATE DATABASE "{database}";\n\n',
            text=True,
            check=True,
            capture_output=True,
        )
        with subprocess.Popen(
            [*backend, database],
            text=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        ) as process:
            db = ScratchDB(process)
            for path in (*SCHEMA, FIXTURES / "seed.sql"):
                db.execute(path.read_text())
            if supplemental:
                db.execute((FIXTURES / "positive.sql").read_text())
            # #753: mirror the seeded raw prices into cjena.price_spans as
            # one-day spans ([price_date, price_date + 1)) so the spans-based
            # history read reproduces the raw days exactly and the frozen
            # replay stays byte-identical.
            db.execute("""
                INSERT INTO cjena.price_spans (chain_product_id, store_id, chain_id, valid_from, valid_to, regular_price, special_price, unit_price, best_price_30, anchor_price, available, special_sale_type, anchor_price_date)
                SELECT p.chain_product_id, p.store_id, cp.chain_id, p.price_date, p.price_date + 1, p.regular_price, p.special_price, p.unit_price, p.best_price_30, p.anchor_price, p.available, p.special_sale_type, p.anchor_price_date
                FROM public.prices p JOIN public.chain_products cp ON cp.id = p.chain_product_id;
            """)
            # Simulate the existing reader grants. Only rollout may grant the
            # new table, even on an upgrade from the original frozen schema.
            db.execute("""
                CREATE ROLE cjena_ro NOLOGIN;
                GRANT USAGE ON SCHEMA cjena TO cjena_ro;
                GRANT SELECT ON ALL TABLES IN SCHEMA public, cjena TO cjena_ro;
                REVOKE SELECT ON cjena.product_equiv FROM cjena_ro;
            """)
            db.execute(rollout_sql())
            yield db


@asynccontextmanager
async def client_for(database, *, supplemental=False, scan_alias="0"):
    # Set the switch before importing the router as well as during requests.
    with (
        patch.dict(os.environ, SCAN_ALIAS=scan_alias),
        scratch(database, supplemental=supplemental) as db,
    ):
        from service.db.ro import ReadOnlyDatabase
        from service.routers import v2

        reader = ReadOnlyDatabase("")
        db.execute("SET ROLE cjena_ro; SET default_transaction_read_only = on;")
        snapshot = await db.fetchrow(
            "SELECT current_user AS reader, current_database() AS db, max(price_date) AS price_date FROM prices"
        )
        if (
            not snapshot
            or snapshot["reader"] != "cjena_ro"
            or snapshot["db"] != database
            or not snapshot["price_date"]
        ):
            raise RuntimeError("wrong or empty scratch snapshot")

        class FrozenDate(dt.date):
            @classmethod
            def today(cls):
                return snapshot["price_date"]

        app = FastAPI()
        app.include_router(v2.router, prefix="/v2")

        async def unlimited():
            pass

        app.dependency_overrides[v2.enforce_rate_limit] = unlimited

        async def frozen_app(scope, receive, send):
            # Limit overrides to the request. Replacing v2.dt while other
            # routers are being registered breaks FastAPI's annotation lookup.
            with (
                patch.object(reader, "_require_pool", lambda: db),
                patch.object(v2.settings, "get_v2_db", lambda: reader),
                patch.object(v2.osm_municipality, "load_artifact", return_value={}),
                patch.object(
                    v2, "dt", SimpleNamespace(date=FrozenDate, timedelta=dt.timedelta)
                ),
            ):
                await app(scope, receive, send)

        async with AsyncClient(
            transport=ASGITransport(app=frozen_app), base_url="http://scan.test"
        ) as client:
            yield client, FrozenDate.today()


async def lookup(client, request):
    response = await client.get(request, follow_redirects=False)
    return {
        "request": request,
        "status": response.status_code,
        "response": response.json(),
    }


async def record(database):
    async with client_for(database) as (client, day):
        inputs = json.loads((FIXTURES / "inputs.json").read_bytes())
        schema = b"".join(path.read_bytes() for path in SCHEMA)
        manifest = {
            "snapshot_date": day.isoformat(),
            "db": database,
            "schema_sha256": hashlib.sha256(schema).hexdigest(),
            "seed_sha256": hashlib.sha256(
                (FIXTURES / "seed.sql").read_bytes()
            ).hexdigest(),
            "SCAN_ALIAS": "0",
        }
        files = {"manifest.json": canonical(manifest)}
        for town in TOWNS:
            lines = []
            for ean in (code for group in inputs.values() for code in group):
                detail = await lookup(client, f"/v2/products/{quote(ean)}/?town={town}")
                if detail["status"] not in (200, 404) or (
                    detail["status"] == 404
                    and "Town" in detail["response"].get("detail", "")
                ):
                    raise RuntimeError(detail)
                lines.append(canonical(detail))
                basket = await lookup(
                    client, f"/v2/basket/?town={town}&eans={quote(ean)}"
                )
                if basket["status"] != 200:
                    raise RuntimeError(basket)
                lines.append(canonical(basket))
            files[f"{town}.jsonl"] = b"".join(lines)
        return files


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--regenerate", action="store_true", required=True)
    parser.add_argument("--db", default=DB, help="new, private cjena_stage_* DB name")
    args = parser.parse_args(argv)
    if not STAGE_NAME.fullmatch(args.db):
        parser.error("--db must be a cjena_stage_* name")
    files = asyncio.run(record(args.db))
    for filename, content in files.items():
        (FIXTURES / filename).write_bytes(content)
    count = sum(files[f"{town}.jsonl"].count(b"\n") for town in TOWNS)
    print(f"Recorded {count} requests from scratch DB {args.db} in {FIXTURES}")


if __name__ == "__main__":
    main()
