# Changelog

## Unreleased

- RC6-T9 (bureksirovic-web/necesrazbojnice-crawler#292): enrichment store rows for links (18) and cakovec (11) with known addresses only, plus `scripts/enrich_stores_from_crawl.py` (idempotent, from each chain's crawl `stores.csv`) and `tests/test_enrich_stores_rc6.py`; code-only stores (babycenter, bauhaus) left for a later geocoding pass, never guessed.