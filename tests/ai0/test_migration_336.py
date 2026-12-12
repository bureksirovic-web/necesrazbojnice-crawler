"""AI0-ENRICH#8 (cjena-crawler#336): additive migration for the reviewed
enrichment tables + cjena_enrich role.

Applies the migration SQL to a throwaway postgres (scratch container, never
prod), asserts the additive-only contract, then removes the container. The
host tomi role has no CREATEROLE and rig-admin denies agent ancestry, so
the role-creation half of the contract is proven inside the container
where postgres is superuser.
"""

import subprocess
import time
import uuid

import pytest

REPO_ROOT = __file__.rsplit("/tests/", 1)[0]
MIGRATION = f"{REPO_ROOT}/service/db/migrations/2026-12-11_ai_enrichment.sql"
ROLE_SQL = f"{REPO_ROOT}/ops/provision-enrich-role.sql"

TABLES = (
    "cjena.ai_product_enrichment",
    "cjena.ai_synonyms",
    "cjena.ai_store_names",
)
PRIVILEGES = ("INSERT", "UPDATE", "DELETE")
REVIEW_STATUSES = (
    "proposed",
    "auto_validated",
    "reviewed",
    "quarantined",
    "rejected",
    "rolled_back",
)
SOURCES = ("retailer_raw", "rule", "ai_proposal", "human")

IMAGE = "postgres:16-alpine"


class _ScratchPg:
    """Throwaway postgres container; postgres is superuser inside, host
    untouched. Mirrors the guide's pg_virtualenv semantics."""

    def __init__(self, name):
        self.name = name
        subprocess.check_call(
            [
                "docker",
                "run",
                "-d",
                "--rm",
                "--name",
                name,
                "-e",
                "POSTGRES_HOST_AUTH_METHOD=trust",
                IMAGE,
            ],
            stdout=subprocess.DEVNULL,
        )
        for _ in range(60):
            try:
                self.sql("SELECT 1")
                break
            except subprocess.CalledProcessError:
                time.sleep(0.5)
        else:
            raise RuntimeError(f"container {name} never became ready")

    def sql(self, statement):
        return subprocess.check_output(
            [
                "docker",
                "exec",
                "-i",
                self.name,
                "psql",
                "-XAt",
                "-v",
                "ON_ERROR_STOP=1",
                "-U",
                "postgres",
                "-d",
                "postgres",
                "-c",
                statement,
            ],
            text=True,
        ).strip()

    def apply(self, path):
        with open(path, "rb") as fh:
            subprocess.check_call(
                [
                    "docker",
                    "exec",
                    "-i",
                    self.name,
                    "psql",
                    "-X",
                    "-v",
                    "ON_ERROR_STOP=1",
                    "-U",
                    "postgres",
                    "-d",
                    "postgres",
                    "-f",
                    "-",
                ],
                stdin=fh,
                stdout=subprocess.DEVNULL,
            )

    def stop(self):
        subprocess.call(["docker", "stop", self.name], stdout=subprocess.DEVNULL)


@pytest.fixture(scope="module")
def pg():
    scratch = _ScratchPg(f"ai0-336-{uuid.uuid4().hex[:8]}")
    yield scratch
    scratch.stop()


@pytest.fixture(scope="module")
def applied(pg):
    pg.sql("CREATE SCHEMA cjena")
    # Sentinel: an existing table that must survive untouched (no ALTER).
    pg.sql("CREATE TABLE cjena.sentinel (id integer PRIMARY KEY, note text)")
    pg.sql("INSERT INTO cjena.sentinel VALUES (1, 'stara podataka, netaknuto')")
    before = pg.sql(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_schema='cjena' AND table_name='sentinel'"
    )
    for _ in range(2):  # idempotent: apply twice
        pg.apply(MIGRATION)
        pg.apply(ROLE_SQL)
    return pg, before


def test_migration_and_role_files_exist():
    import os

    assert os.path.isfile(MIGRATION)
    assert os.path.isfile(ROLE_SQL)


def test_three_tables_created(applied):
    pg, _ = applied
    for table in TABLES:
        assert pg.sql(f"SELECT to_regclass('{table}') IS NOT NULL") == "t", table


def test_sentinel_untouched_no_alter(applied):
    pg, before = applied
    after = pg.sql(
        "SELECT count(*) FROM information_schema.columns "
        "WHERE table_schema='cjena' AND table_name='sentinel'"
    )
    assert before == after == "2"
    assert pg.sql("SELECT note FROM cjena.sentinel WHERE id=1") == (
        "stara podataka, netaknuto"
    )


def test_enrich_role_privileges_exactly_three_tables(applied):
    pg, _ = applied
    assert pg.sql("SELECT rolname FROM pg_roles WHERE rolname='cjena_enrich'") == (
        "cjena_enrich"
    )
    for privilege in PRIVILEGES:
        for table in TABLES:
            assert (
                pg.sql(
                    "SELECT has_table_privilege('cjena_enrich', "
                    f"'{table}', '{privilege}')"
                )
                == "t"
            ), (privilege, table)
        assert (
            pg.sql(
                "SELECT has_table_privilege('cjena_enrich', "
                f"'cjena.sentinel', '{privilege}')"
            )
            == "f"
        )


def test_provenance_and_review_columns(applied):
    pg, _ = applied
    expected = {
        "batch_id",
        "source",
        "model_id",
        "prompt_version",
        "validator_version",
        "review_status",
        "reviewed_by",
        "reviewed_at",
        "product_kind_class",
        "search_exclusions",
    }
    cols = set(
        pg.sql(
            "SELECT string_agg(column_name, ',' ORDER BY column_name) "
            "FROM information_schema.columns "
            "WHERE table_schema='cjena' AND table_name='ai_product_enrichment'"
        ).split(",")
    )
    assert expected <= cols


def test_constraints_closed_vocabularies(applied):
    pg, _ = applied
    checks = pg.sql(
        "SELECT conname||'='||pg_get_constraintdef(oid) FROM pg_constraint "
        "WHERE conrelid='cjena.ai_product_enrichment'::regclass AND contype='c'"
    )
    for status in REVIEW_STATUSES:
        assert status in checks, f"review_status missing {status}"
    for source in SOURCES:
        assert source in checks, f"source missing {source}"


def test_croatian_diacritics_preserved(applied):
    pg, _ = applied
    pg.sql(
        "INSERT INTO cjena.ai_synonyms (batch_id, source, review_status, "
        "term, kind, target) VALUES ('b1', 'human', 'reviewed', "
        "'ćevapi, ćevap, ćevapa', 'staple', 'meso-ćevapi')"
    )
    assert (
        pg.sql("SELECT term FROM cjena.ai_synonyms WHERE batch_id='b1'")
        == "ćevapi, ćevap, ćevapa"
    )
    pg.sql(
        "INSERT INTO cjena.ai_store_names (batch_id, source, review_status, "
        "store_key, clean_name) VALUES ('b1', 'rule', 'reviewed', "
        "'konzum-zg-1', 'Konzum Zagreb Črnomerec')"
    )
    assert (
        pg.sql(
            "SELECT clean_name FROM cjena.ai_store_names WHERE store_key='konzum-zg-1'"
        )
        == "Konzum Zagreb Črnomerec"
    )


def test_rollback_drops_only_new_tables(applied):
    pg, _ = applied
    pg.sql("DROP TABLE " + ", ".join(TABLES))
    for table in TABLES:
        assert pg.sql(f"SELECT to_regclass('{table}') IS NULL") == "t", table
    assert pg.sql("SELECT to_regclass('cjena.sentinel') IS NOT NULL") == "t"
