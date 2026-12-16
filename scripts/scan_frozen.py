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
FIXTURES = ROOT / "tests/fixtures/scan_frozen"
SCHEMA = (
    ROOT / "service/db/psql.sql",
    ROOT / "service/db/cjena_schema.sql",
    ROOT / "service/db/migrations/2026-12-10_current_store_prices.sql",
    ROOT / "service/db/migrations/2026-12-13_product_facts.sql",
)
DB = "cjena_stage_scan"
STAGE_NAME = re.compile(r"cjena_stage_[a-z0-9_]{1,51}")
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
def scratch(database):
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
            db.execute("BEGIN READ ONLY;")
            yield db
            db.execute("ROLLBACK;")


@asynccontextmanager
async def client_for(database):
    # Set the switch before importing the router as well as during requests.
    with patch.dict(os.environ, SCAN_ALIAS="0"), scratch(database) as db:
        from service.routers import v2

        snapshot = await db.fetchrow(
            "SELECT current_database() AS db, max(price_date) AS price_date FROM prices"
        )
        if not snapshot or snapshot["db"] != database or not snapshot["price_date"]:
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
        with (
            patch.object(v2.settings, "get_v2_db", lambda: db),
            # No external OSM adjacency file belongs to this snapshot.
            patch.object(v2.osm_municipality, "load_artifact", return_value={}),
            patch.object(
                v2, "dt", SimpleNamespace(date=FrozenDate, timedelta=dt.timedelta)
            ),
        ):
            async with AsyncClient(
                transport=ASGITransport(app=app), base_url="http://scan.test"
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
                if detail["status"] == 200:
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
    sys.path.insert(0, str(ROOT))
    main()
