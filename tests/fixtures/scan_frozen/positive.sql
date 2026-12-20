-- #655 supplemental assertions only. Keep the #652 recording unchanged.
-- KTC has no town store in the original three towns.
INSERT INTO stores (chain_id, code, address, city)
VALUES (6, 'scan-test', 'Test KTC', 'Đakovo');
INSERT INTO cjena.store_town
    (store_key, chain_code, store_code, address, town_slug, method, confidence)
VALUES ('ktc:scan-test', 'ktc', 'scan-test', 'Test KTC', 'djakovo', 'city', 1);

-- Exercise every qualified key at its own chain, including both kiwi listings.
INSERT INTO prices (chain_product_id, store_id, price_date, regular_price)
SELECT cp.id, min(s.id), DATE '2026-12-15', 1.25
FROM chain_products cp JOIN products p ON p.id = cp.product_id
JOIN stores s ON s.chain_id = cp.chain_id
WHERE p.ean LIKE '%:%' AND s.city IN ('Đakovo', 'Gornji Bogićevci')
GROUP BY cp.id
ON CONFLICT DO NOTHING;

-- One chain, two stores, two source codes, different promotions and history.
INSERT INTO chain_products (chain_id, product_id, code, name, unit, quantity)
SELECT 5, id, 'promo-' || id, name, 'kg', '0.3' FROM products WHERE id IN (49, 51);
INSERT INTO prices (chain_product_id, store_id, price_date, regular_price, special_price, best_price_30)
SELECT cp.id, v.store_id, v.day::date, v.regular, v.special, v.low
FROM (VALUES (49, 12, '2026-12-14', 2.85, NULL, NULL),
             (49, 12, '2026-12-15', 3.90, 2.40, 2.70),
             (51, 13, '2026-12-14', 3.45, NULL, NULL),
             (51, 13, '2026-12-15', 4.50, 3.00, 3.30))
     AS v(pid, store_id, day, regular, special, low)
JOIN chain_products cp ON cp.code = 'promo-' || v.pid AND cp.chain_id = 5;

-- A third Boso prices the same alias without a published promotional low.
INSERT INTO stores (chain_id, code, address, city)
VALUES (5, 'scan-third', 'Test Boso', 'Đakovo');
INSERT INTO cjena.store_town
    (store_key, chain_code, store_code, address, town_slug, method, confidence)
VALUES ('boso:scan-third', 'boso', 'scan-third', 'Test Boso', 'djakovo', 'city', 1);
INSERT INTO prices (chain_product_id, store_id, price_date, regular_price)
SELECT cp.id, s.id, DATE '2026-12-15', 4.00
FROM chain_products cp JOIN stores s ON s.chain_id = cp.chain_id
WHERE cp.code = 'promo-51' AND s.code = 'scan-third';

-- Beyond Zagreb's 200 nearest candidates, available only via the reverse link.
INSERT INTO prices (chain_product_id, store_id, price_date, regular_price)
VALUES (89, 17, '2026-12-15', 5.19);

-- The 200 g regular offer wins the chain minimum without a published low.
-- A different store quotes a 500 g promotion for the same EAN.
INSERT INTO chain_products (chain_id, product_id, code, name, unit, quantity)
VALUES (5, 50, 'promo-500', 'Test keksi 500 g', 'kg', '0.5');
INSERT INTO prices (chain_product_id, store_id, price_date, regular_price, special_price, best_price_30)
SELECT id, 13, DATE '2026-12-15', 4.50, 3.60, 3.80
FROM chain_products WHERE chain_id = 5 AND code = 'promo-500';
