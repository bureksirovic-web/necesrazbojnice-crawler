# overrides-588 report (cr#588)

- data/facts_overrides.tsv: product_id/leaf/source/note; one row ships (9584 voce.banane — Djakovo owner case row 2 banane, Boso BANANA CAVENDISH II KL).
- scripts/facts/triage.py: triage() sorts failed acceptance tasks into facts/intent/ranking/web (defect column forces a bucket); CLI prints the four groups.
- scripts/facts/merge.py: --overrides (default data/facts_overrides.tsv); _read_overrides (source=human only, malformed skipped); _apply_overrides replaces the product's rows with one published fact (source review, confidence 1.0) — human overrides win over rule/OFF/Qwen; report gains overrides_applied.
- Prove: uv run pytest tests/test_facts_overrides.py tests/test_facts_merge.py -q -> 19 passed; staging batch 7 reload reports overrides_applied and product 9584 published voce.banane/review/1.0.
- Rollback: git revert; overrides are additive.
