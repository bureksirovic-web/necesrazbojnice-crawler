# marusic-498 report — Luna FIX round 2 on PR #538 (issue #498)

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
    unexpected = set(re.findall(r"(\d+) passed", evidence)) - {"4173"}
    assert unexpected == set(), unexpected
```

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

`evidence/marusic-498/full-suite.txt` was NOT touched — it is the measured
record and 4173 is correct there. The CHANGELOG (#498 entry) and the PR body
were checked against full-suite.txt and already carried 4173; only the
round-2 note was appended to the CHANGELOG entry.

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