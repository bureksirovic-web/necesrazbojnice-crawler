"""#758 tests for scripts/remap_konzum_enrichment.py.

Since 2026-12-11 the retailer publishes Konzum price-list file names carrying
store codes of the form MALI-/SUPER-/MAXI-/INTERNET-NNNN (parsed by
crawler/store/konzum.py), while enrichment/stores.csv still keys 183 Konzum
rows by the bare number; service/db/enrich.py matches on (chain_code, code),
so the shops under the new codes get no enrichment. The script rewrites only
the code field of matched Konzum rows; every other line stays byte-identical.
No network, no crawl.
"""

import csv
import runpy
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "remap_konzum_enrichment.py"
HEADER = [
    "id",
    "chain_code",
    "code",
    "type",
    "address",
    "city",
    "zipcode",
    "lat",
    "lon",
    "phone",
]

CRAWL_CSV = (
    "store_id,type,address,city,zipcode,lat,lon\n"
    "MALI-3222,supermarket,Trg Kralja Tomislava 17,Daruvar,43500,45.5923704,17.2244228\n"
    "SUPER-0463,supermarket,Rubeši 78 A,Rubeši,51215,45.363545,14.342454\n"
    "MAXI-1435,supermarket,Ulica Kralja Tomislava 56A,Križevci,48260,46.0168671,16.544098\n"
    "MALI-0458,supermarket,Trg Maršala Tita 12A,Matulji,51212,45.3638634,14.3242504\n"
    "SUPER-0738,minimarket,Prilaz Dr. Franje Tuđmana 9A,Zabok,49210,46.2123571,16.7075857\n"
    "MALI-0738,minimarket,Prilaz Dr. Franje Tuđmana 9A,Zabok,49210,46.2123571,16.7075857\n"
    "SUPER-1234,supermarket,Nepostojeca 1,Somewhere,10000,45.7000000,16.1000000\n"
    "SUPER-1234,supermarket,Nepostojeca 1,Somewhere,10000,45.7000000,16.1000000\n"
)

# Row 30/0458 is verbatim from enrichment/stores.csv except the deliberately
# broken zipcode (file says 51211, crawl says 51212). Row 62/0738 keeps the
# file's id/address/city/zipcode but its lat/lon are the crawl row's (the
# file's own differ); 0738 is ambiguous (two crawl codes share the number).
# Row 5/9999 is invented (no crawl counterpart); row 90/1234 has two crawl
# rows for the same full code. The links row is never touched.
ENRICH_SEED = (
    "id,chain_code,code,type,address,city,zipcode,lat,lon,phone\n"
    "70,konzum,3222,supermarket,Trg Kralja Tomislava 17,Daruvar,43500,45.5923704,17.2244228,+385800400000\n"
    "52,konzum,0463,supermarket,Rubeši 78 A,Rubeši,51215,45.363545,14.342454,+385800400000\n"
    "84,konzum,1435,supermarket,Ulica Kralja Tomislava 56A,Križevci,48260,46.0168671,16.544098,+385800400000\n"
    "5,konzum,9999,supermarket,Nepostojeca 1,Somewhere,12345,,,\n"
    "30,konzum,0458,supermarket,Trg Maršala Tita 12A,Matulji,51211,45.3638634,14.3242504,+385800400000\n"
    "62,konzum,0738,supermarket,Prilaz Dr. Franje Tuđmana 9A,Zabok,49210,46.2123571,16.7075857,+385800400000\n"
    "90,konzum,1234,supermarket,Nepostojeca 1,Somewhere,10000,45.7000000,16.1000000,+385800400000\n"
    "6,links,1,prodavaonica,Glamocka 1,Zagreb,,,\n"
)

SEED_LINES = ENRICH_SEED.splitlines()


@pytest.fixture
def crawl_path(tmp_path):
    path = tmp_path / "crawl_stores.csv"
    path.write_text(CRAWL_CSV, encoding="utf-8")
    return path


@pytest.fixture
def enrichment(tmp_path):
    path = tmp_path / "stores.csv"
    path.write_text(ENRICH_SEED, encoding="utf-8")
    return path


def run_script(crawl_path, enrichment, capsys, *extra):
    argv = [
        str(SCRIPT),
        "--crawl-stores",
        str(crawl_path),
        "--enrichment",
        str(enrichment),
        *extra,
    ]
    saved = sys.argv
    sys.argv = argv
    try:
        runpy.run_path(str(SCRIPT), run_name="__main__")
        code = 0
    except SystemExit as exc:
        code = exc.code or 0
    finally:
        sys.argv = saved
    assert code == 0
    out = capsys.readouterr().out
    with enrichment.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    for row in rows:
        assert list(row.keys()) == HEADER
    return rows, out


def out_lines(out):
    return [line for line in out.splitlines() if line.startswith("unchanged:")]


def test_remapped_codes_take_current_form(crawl_path, enrichment, capsys):
    rows, out = run_script(crawl_path, enrichment, capsys)
    by_id = {row["id"]: row for row in rows}
    assert by_id["70"]["code"] == "MALI-3222"
    assert by_id["52"]["code"] == "SUPER-0463"
    assert by_id["84"]["code"] == "MAXI-1435"
    assert "rewrote 3" in out
    # Every other line is byte-identical: header and the untouched rows.
    written = enrichment.read_text(encoding="utf-8").splitlines()
    assert len(written) == len(SEED_LINES)
    assert written[0] == SEED_LINES[0]  # header byte-identical
    for idx, line in zip(range(1, len(SEED_LINES)), SEED_LINES[1:]):
        if line.split(",")[0] in ("30", "62", "5", "90", "6"):
            assert written[idx] == line
    assert written[1] == (
        "70,konzum,MALI-3222,supermarket,Trg Kralja Tomislava 17,"
        "Daruvar,43500,45.5923704,17.2244228,+385800400000"
    )
    assert written[2] == (
        "52,konzum,SUPER-0463,supermarket,Rubeši 78 A,Rubeši,"
        "51215,45.363545,14.342454,+385800400000"
    )
    assert written[3] == (
        "84,konzum,MAXI-1435,supermarket,Ulica Kralja Tomislava 56A,"
        "Križevci,48260,46.0168671,16.544098,+385800400000"
    )


def test_row_without_counterpart_unchanged_and_listed(crawl_path, enrichment, capsys):
    rows, out = run_script(crawl_path, enrichment, capsys)
    by_id = {row["id"]: row for row in rows}
    assert by_id["5"]["code"] == "9999"
    listed = out_lines(out)
    assert any(line.startswith("unchanged: 9999") for line in listed)


def test_zipcode_mismatch_unchanged_and_listed(crawl_path, enrichment, capsys):
    rows, out = run_script(crawl_path, enrichment, capsys)
    by_id = {row["id"]: row for row in rows}
    assert by_id["30"]["code"] == "0458"
    listed = out_lines(out)
    match = [line for line in listed if line.startswith("unchanged: 0458")]
    assert match and "zipcode mismatch" in match[0]


def test_ambiguous_number_refused(crawl_path, enrichment, capsys):
    rows, out = run_script(crawl_path, enrichment, capsys)
    by_id = {row["id"]: row for row in rows}
    assert by_id["62"]["code"] == "0738"  # SUPER-0738 and MALI-0738: refused
    listed = out_lines(out)
    match = [line for line in listed if line.startswith("unchanged: 0738")]
    assert match and "ambiguous" in match[0]


def test_duplicate_crawl_matches_listed_with_duplicate_reason(
    crawl_path, enrichment, capsys
):
    rows, out = run_script(crawl_path, enrichment, capsys)
    by_id = {row["id"]: row for row in rows}
    assert by_id["90"]["code"] == "1234"  # two SUPER-1234 rows: not rewritten
    listed = out_lines(out)
    match = [line for line in listed if line.startswith("unchanged: 1234")]
    assert match and "duplicate" in match[0]


def test_unchanged_list_sorted_by_code(crawl_path, enrichment, capsys):
    _, out = run_script(crawl_path, enrichment, capsys)
    codes = [line.split()[1].rstrip(":") for line in out_lines(out)]
    assert codes == sorted(codes) == ["0458", "0738", "1234", "9999"]


def test_idempotent_second_run_changes_nothing(crawl_path, enrichment, capsys):
    run_script(crawl_path, enrichment, capsys)
    before = enrichment.read_bytes()
    run_script(crawl_path, enrichment, capsys)
    assert enrichment.read_bytes() == before


def test_dry_run_writes_nothing(crawl_path, enrichment, capsys):
    before = enrichment.read_bytes()
    _, out = run_script(crawl_path, enrichment, capsys, "--dry-run")
    assert enrichment.read_bytes() == before
    assert "dry-run" in out
