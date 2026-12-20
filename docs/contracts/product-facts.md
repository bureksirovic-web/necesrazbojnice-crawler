# Contract: product_facts + offer_pack (facts batch TSV → API reader)

**Owner:** team D (GROCERY F1·D, epic cr#577 scope v2 ruling 1). Source: `scope-review-20261213/` (Fable 5.2 + Astra 6.3); parent rulings on cr#577 are binding.
**Applies to:** every GROCERY facts ticket (cr#580 schema/reader, cr#582 leaf/kind rules, cr#583+ fill/publish). A ticket that writes a facts batch or reads facts links this file.

## The rule
1. **Facts are filled once per batch and published by moving a head pointer.** `cjena.facts_batch(id, taxonomy_sha, rules_sha, report)` records a fill; `cjena.facts_head(singleton, batch_id)` points at the published batch. Publish = one `UPDATE cjena.facts_head SET batch_id = <new>`; rollback = move it back. The reader goes through the ACTIVE views (`cjena.product_facts_active` / `cjena.offer_pack_active`), so a rolled-back head returns nothing.
2. **Identity is `product_id`** (facts) and `chain_product_id` (pack). Every chain product already has one — synthetic for restricted/non-EAN codes (`import.py:400–434`). No EAN/chain+code identity in the facts tables; the old ean-XOR-(chain_code,code) design is superseded.
3. **Agreement publishes, conflict quarantines** (ruling 1): rule + (OFF or retailer category) → `review_status='published'`; rule alone in a weak parent (`voce_povrce`, `meso`) → `review_status='unknown'` (leaf_id NULL); Qwen only where all are silent; human overrides win (`source='review'`).
4. **Unknown never wins a basket line.** A quarantined or unknown product has no active fact row, so `facts_for`/`pack_for` return None and callers fall back to today's text ranking. Unknown is `leaf_id NULL`, never a guess.
5. **Pack is per offer and uses `price_row`** (`pack_size.py:1128–1138`). `offer_pack.price_dependent` marks rows whose pack came from a price row; conditional (loyalty/coupon) and `wholesale_case` offers cannot win a retail comparison (ruling 2).

## TSV columns (the batch fill writes these; the reader reads the same names)

`facts-20261213/facts.tsv` — one row per product, columns exactly:

| column | type | meaning |
|---|---|---|
| product_id | int | identity (products.id); required |
| leaf_id | text or empty | taxonomy_v1 leaf; empty = unknown |
| commodity | text | coarse commodity group |
| variant | text | variant descriptor |
| brand | text | brand, empty if unknown |
| clean_name | text | clean name, Croatian letters restored |
| confidence | numeric 0–1 | filler confidence |
| source | rule/OFF/retailer/qwen/review | who filled it |
| review_status | published/quarantined/unknown | agreement outcome |
| input_hash | text | hash of the inputs that produced the row |

`facts-20261213/offer_pack.tsv` — one row per offer, columns exactly:

| column | type | meaning |
|---|---|---|
| chain_product_id | int | identity (chain_products.id); required |
| family | text | comparison family |
| inner_qty | numeric | inner quantity |
| pack_count | int | multipack count |
| size | numeric | pack size in base units |
| wholesale_case | bool | wholesale case flag |
| evidence | text | pack evidence (name-slash, sales-unit, …) |
| price_dependent | bool | pack came from a price row |
| price_basis_date | date | price basis date, empty if none |
| input_hash | text | hash of the inputs that produced the row |

## Reader API (`service/product_facts.py`)
- `facts_for(product_ids) -> list[ProductFacts | None]` — bulk, ONE query, input order and multiplicity preserved; unknown/stale/quarantined → None; empty → [] without querying.
- `pack_for(chain_product_ids) -> list[OfferPack | None]` — same contract for offer packs.
- Both read the ACTIVE views through the v2 read-only pool (`settings.get_v2_db()`); DB errors propagate.

## Proving command
`CJENA_CI_DSN=postgresql://postgres:postgres@127.0.0.1:55432/postgres uv run python -m pytest tests/test_product_facts.py -q` → 7 passed (migration applies twice idempotently; duplicate and cross-batch keys enforced; head move publishes / rollback hides; bulk reader order + unknown → None).

## Release steps

For #622 and #625, Claude runs this once via rig-admin from the tagged checkout after the #622 head backup, migration and reader grants, outside crawl slots. Keep the facts timer stopped until the seed succeeds. Set `FACTS_INPUT` to the approved production export with matching product and offer IDs, including the reviewed #588 overrides. Use a fresh directory so the rules and OFF seed includes no staging or Qwen files.

```bash
set +x
set -euo pipefail
umask 077
src=${FACTS_INPUT:?production export required}
dir=/home/tomi/.local/share/cjena/facts
mkdir -p "$(dirname "$dir")"
mkdir -m 700 "$dir"
install -m 600 "$src"/{leaf,pack,facts_overrides}.tsv "$dir/"
printf 'cjena\n' > "$dir/.database"

sudo /usr/local/sbin/rig-admin -u postgres -- psql -X -v ON_ERROR_STOP=1 -d cjena <<'SQL'
GRANT USAGE ON SCHEMA cjena TO cjena_rw;
GRANT SELECT ON cjena.fold_runs, cjena.product_facts_active, cjena.offer_pack_active TO cjena_rw;
GRANT SELECT, INSERT ON cjena.facts_batch TO cjena_rw;
GRANT INSERT ON cjena.product_facts, cjena.offer_pack TO cjena_rw;
GRANT SELECT, INSERT, UPDATE ON cjena.facts_head TO cjena_rw;
GRANT USAGE ON SEQUENCE cjena.facts_batch_id_seq TO cjena_rw;
SQL
# The writer password is never decrypted into a shell variable, file or argv:
# the seed runs as a transient unit that loads the encrypted credential, and
# the code reads it from $CREDENTIALS_DIRECTORY (fails closed if absent).
sudo /usr/local/sbin/rig-admin -- systemd-run --pipe --wait --collect \
  -p User=tomi -p WorkingDirectory="$PWD" -p UMask=0077 \
  -p LoadCredentialEncrypted=importer-db-password.cred:/etc/cjena/importer-db-password.cred \
  /usr/bin/uv run --frozen python -m scripts.facts.merge --prod --qwen-dir /home/tomi/.local/share/cjena/facts
sudo /usr/local/sbin/rig-admin -- systemctl link "$PWD/ops/systemd/cjena-facts.service" "$PWD/ops/systemd/cjena-facts.timer"
sudo /usr/local/sbin/rig-admin -- systemctl daemon-reload
sudo /usr/local/sbin/rig-admin -- systemctl start cjena-facts.service
sudo /usr/local/sbin/rig-admin -- systemctl enable --now cjena-facts.timer
```

`cjena-facts.service` is a SYSTEM unit (a user manager ignores `User=` and cannot be assumed to decrypt a host-key credential). UNVERIFIED: that systemd decrypts the existing `importer-db-password.cred` for this unit has not been exercised, nor has the transient-unit seed. Before enabling the timer, the operator checks the first `systemctl start` log shows the credential loaded; tracked as a needs-admin issue.

The Qwen pass (`cjena-facts-qwen.*`, staging only) is a user unit pair. #625 criterion 3 (nightly 01:00-05:00) is met by engine-idle gating (`admit()` plus ENGINE-HOLD) rather than a clock window.

On failure leave the timer stopped and restore the saved #622 head, including NULL.

## Rollback
`git revert` the migration + reader; `DROP VIEW cjena.product_facts_active; DROP VIEW cjena.offer_pack_active; DROP TABLE cjena.offer_pack; DROP TABLE cjena.product_facts; DROP TABLE cjena.facts_head; DROP TABLE cjena.facts_batch;` (additive; nothing reads facts until the fill ships).