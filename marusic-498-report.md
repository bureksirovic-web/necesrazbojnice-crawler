# marusic-498 report — Luna FIX rounds 2–3 on PR #538 (issue #498)

## The rejection (why this round exists)

Luna kept rejecting inconsistent suite counts on PR #538. The SOL diagnosis
(gpt-6.2-sol, read-only, head e5cff896) named the current rejection correct:

- `evidence/marusic-498/measurements.txt` line 30 claimed **"4156 passed"**,
  while `evidence/marusic-498/full-suite.txt` line 11 — the measured run
  record — records **"4173 passed, 473 skipped, 7 warnings"**.
- The same line 30 was also malformed: the suite-count sentence ran together
  with the preceding sentence
  (`...comment-only fix in crawler/cli/daily.py.4156 passed, 473 skipped, ...`).

No product decision is missing; this is an evidence correction, so per the
owning-team rule the SOL-named test went in FIRST (red), then the fix (no
third blind retry).

## Red-first (Rule 1)

New file `tests/test_marusic_evidence.py`, verbatim from the SOL diagnosis:

```python
import re
from pathlib import Path


def test_marusic_measurements_match_recorded_pass_count():
    evidence = Path("evidence/marusic-498/measurements.txt").read_text()
    unexpected = set(re.findall(r"(\d+) passed", evidence)) - {"4180"}
    assert unexpected == set(), unexpected
```

(Round 2 pinned `{"4173"}` — the count `full-suite.txt` recorded at that head;
the committed test pins the final recorded count `{"4180"}`, see Round 3 below.)

Proven RED on the pre-fix head (e5cff896 + the new test only):

```
$ .venv/bin/pytest tests/test_marusic_evidence.py -q
E       AssertionError: {'4156'}
FAILED tests/test_marusic_evidence.py::test_marusic_measurements_match_recorded_pass_count
1 failed in 0.05s
```

## The fix

`evidence/marusic-498/measurements.txt` line 30, before:

```
  comment-only fix in crawler/cli/daily.py.4156 passed, 473 skipped, 0 failed at this head (full-suite.txt).
```

after (stale 4156 corrected to the recorded 4173; suite-count sentence split
onto its own line):

```
  comment-only fix in crawler/cli/daily.py.
  Suite count at this head: 4173 passed, 473 skipped, 0 failed (full-suite.txt).
```

`evidence/marusic-498/full-suite.txt` was NOT touched in round 2 — it is the
measured record. The CHANGELOG (#498 entry) and the PR body were checked
against full-suite.txt and carried the then-recorded count; only the round-2
note was appended to the CHANGELOG entry. Round 3 superseded the count: see
below.

## Round 3 — final-head reconciliation (the recorded count is 4180)

The full suite was re-run at the round-3 head (merge of gh/main c7ea4a77 +
the recorded-download assert in `test_unknown_branch_marks_incomplete`) and
the summary re-saved as `evidence/marusic-498/full-suite.txt`, which now
records **"4180 passed, 473 skipped, 7 warnings in 356.35s"** — 4180 is the
single canonical count. Reconciled to it:

- `evidence/marusic-498/measurements.txt` suite-count line: 4180.
- `tests/test_marusic_evidence.py` pin: `{"4180"}` (matches full-suite.txt).
- CHANGELOG #498 entry: every count mention is 4180 (commits 65af4c84
  "4180 is the single recorded suite count; supersede earlier counts" and
  aef3061d entry consolidation); the round-2-era 4156/4162/4173 are
  historical and explicitly superseded.
- PR #538 body: 4173 → 4180 in both count mentions.

Green proof at the final head (8ab7ea17):

```
$ .venv/bin/pytest tests/test_marusic_evidence.py tests/test_marusic.py -q
33 passed in 0.67s

$ .venv/bin/ruff check tests/test_marusic_evidence.py tests/test_marusic.py
All checks passed!
```

## Green proof and regression check

```
$ .venv/bin/pytest tests/test_marusic_evidence.py -q
1 passed in 0.04s

$ .venv/bin/pytest tests/test_marusic.py -q
32 passed in 0.55s          (no regression — adapter behavior unchanged)

$ .venv/bin/ruff check tests/test_marusic_evidence.py
All checks passed!

$ .venv/bin/ruff format --check tests/test_marusic_evidence.py
1 file already formatted
```

## Scope

Owned files committed (evidence/test only — no adapter change):

- `evidence/marusic-498/measurements.txt` — stale count corrected, line repaired
- `tests/test_marusic_evidence.py` — new SOL-named pinning test
- `CHANGELOG.md` — round-2 note appended to the existing #498 entry
- `marusic-498-report.md` — this report

Not touched: `crawler/store/marusic.py`, `tests/test_marusic.py`,
`evidence/marusic-498/full-suite.txt` (measured record), everything else.

Pushed to `lane/marusic-498-nits` to UPDATE PR #538's head (no new PR, no
rebase).
## Round 4 — SOL fix (the hard-coded count is gone; third rejection resolved)

Luna rejected twice; SOL diagnosis (issue #498, comment 7661573732): the
SOL-named test `tests/test_marusic_evidence.py::test_marusic_measurements_match_recorded_pass_count`
scanned EVERY "N passed" mention in `evidence/marusic-498/measurements.txt`
and hard-required 4180, while `evidence/marusic-498/full-suite.txt` records
the authoritative count. A later valid full-suite run with a different count
would break the suite.

### Red-first (owner rule)

The test was rewritten hermetic — `tmp_path` synthetic copies of both
evidence files, no dependency on the live files' numbers — with a consistent
later run at count 4181 (measurements.txt AND full-suite.txt both 4181),
while the assertion still hard-pinned 4180. Committed at 1c320315 and proven
red:

```
E         Extra items in the left set:
E         '4181'
tests/test_marusic_evidence.py:19: AssertionError
1 failed in 0.05s
```

i.e. the current test pins the hard-coded 4180 and rejects a consistent
later run — exactly the SOL finding.

### The fix

`_recorded_pass_count` parses the pass count from the pytest summary line
(`^(\d+) passed`, first match) in `full-suite.txt` — the authoritative
record — and the test compares the set of "N passed" counts in
`measurements.txt` against THAT recorded value, not a hard-coded number.
A second test pins the negative direction: a mismatch (measurements 4181
vs recorded 4182) raises AssertionError.

### Green proof

```
$ .venv/bin/pytest tests/test_marusic_evidence.py tests/test_marusic.py -q
..................................                                       [100%]
34 passed in 0.47s
```

`ruff check` and `ruff format --check` clean on the touched test file.

### Scope

- `tests/test_marusic_evidence.py` — hermetic, recorded-count comparison
- `CHANGELOG.md` — SOL FIX round-4 note appended to the #498 entry
- `marusic-498-report.md` — this section

Not touched: `evidence/marusic-498/*` (the recorded 4180 pair stays as-is),
`crawler/store/marusic.py`, `tests/test_marusic.py`.
