"""Install and probe scan aliases before enabling SCAN_ALIAS. Staging only."""

import argparse
from pathlib import Path
import re
import subprocess

DB = "cjena_stage_scan"
STAGE_NAME = re.compile(r"cjena_stage_[a-z0-9_]{1,51}")
MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "service/db/migrations/2026-12-16_product_equiv.sql"
)


def rollout_sql() -> str:
    # Same transaction for new installations and upgrades from the #652 schema.
    return f"""
        BEGIN;
        {MIGRATION.read_text()}
        SET LOCAL ROLE cjena_ro;
        SELECT product_id_a, product_id_b FROM cjena.product_equiv LIMIT 0;
        SELECT cjena.product_equiv_valid(0, 0);
        COMMIT;
    """


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--db", default=DB)
    args = parser.parse_args(argv)
    if not STAGE_NAME.fullmatch(args.db):
        parser.error("--db must be a cjena_stage_* database name")
    subprocess.run(
        ["psql", "-X", "-v", "ON_ERROR_STOP=1", "-d", args.db],
        input=rollout_sql(),
        text=True,
        check=True,
    )


if __name__ == "__main__":
    main()
