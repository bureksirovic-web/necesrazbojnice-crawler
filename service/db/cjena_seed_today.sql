-- Test fixture, loaded LAST (after cjena_seed.sql, the projection migration and
-- cjena_seed_stage2.sql): every seeded chain counts as imported today.
--
-- The seeded prices carry fixed days of December 2026. The readers hide the
-- offers of a chain that was last imported more than 14 days before the asked
-- day, so without this file the seeded shops would drop out of the answers 15
-- days after the seed day and the tests with them. The prices keep their days:
-- a price that has not changed since is exactly what the readers must show.
BEGIN;

INSERT INTO cjena.chain_latest_price (chain_id, latest_price)
SELECT DISTINCT chain_id, CURRENT_DATE FROM cjena.current_store_prices
ON CONFLICT (chain_id) DO UPDATE SET latest_price = EXCLUDED.latest_price;

INSERT INTO cjena.fold_runs (chain_id, price_date, verdict, gate_reason)
SELECT DISTINCT chain_id, CURRENT_DATE, 'folded', NULL
FROM cjena.fold_runs WHERE verdict = 'folded';

COMMIT;
