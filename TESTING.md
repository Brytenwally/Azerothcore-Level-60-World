# Testing the scaler safely

Two kinds of testing:

1. **A full dry run on a copy of your own world DB.** Shows what the scaler
   does to your actual data, and lets you practise applying and restoring
   without touching the real database.
2. **Automated tests (pytest).** Check the math, the parsers and the
   apply/restore logic. Run them after changing any script.

## 1. Full run on a test copy

All commands run from the repository folder. Credentials come from
`config.py` (or the `AC_DB_*` environment variables).

**Make the copy** (a few minutes; copies table by table on the same server):

```
python make_test_db.py --target acore_world_test
```

It refuses to overwrite the database set in `config.py` and refuses an
existing test database unless you add `--replace`.

**Point every script at the copy** for the rest of this terminal session:

| Shell | Command |
|---|---|
| Windows cmd | `set AC_DB_NAME=acore_world_test` |
| Windows PowerShell | `$env:AC_DB_NAME = "acore_world_test"` |
| Linux / macOS | `export AC_DB_NAME=acore_world_test` |

Open a new terminal (or unset it) to go back to the real database.

**Record the problems the data already has** (stock AzerothCore data has a
few broken references of its own):

```
python verify.py --save-baseline
```

**Plan and dry run** (writes nothing to the database):

```
python run_pipeline.py --include-clones
```

Add `--skip-spells` if `Spell.csv` isn't in place. Then read
`plans/report.md` (level bands now vs planned, counts, warnings) and, if you
like, `plans/pipeline_changes.sql`.

**Apply to the copy and check it:**

```
python executor.py --apply --include-clones
python verify.py
python verify.py --idempotency
```

`verify.py` should end with "No new problems". Known issues it reports
today: creature clones have no model rows (they would be invisible) and
re-running the pipeline would shift some clones again. Both are scheduled
fixes; see the completion plan.

**Undo it** (restores every table to its earliest backup):

```
python restore.py --list
python restore.py --apply
python verify.py
```

After the restore, `verify.py` should report no new problems again.

## 2. Automated tests

Install once:

```
pip install -r requirements-dev.txt
```

**Unit tests** need only Python:

```
python -m pytest
```

Integration tests are skipped unless you turn them on. They need a
MySQL/MariaDB server and the normal credentials. They create and drop their
**own** small database (`level_scaler_pytest`; change it with
`LEVEL_SCALER_TEST_DB_NAME`) and never touch `acore_world`:

| Shell | Command |
|---|---|
| Windows cmd | `set LEVEL_SCALER_TEST_DB=1` then `python -m pytest` |
| Windows PowerShell | `$env:LEVEL_SCALER_TEST_DB = "1"; python -m pytest` |
| Linux / macOS | `LEVEL_SCALER_TEST_DB=1 python -m pytest` |

Expected result: everything passes. A few tests are marked `xfail`: they
describe known bugs that are not fixed yet, and they start failing loudly
("XPASS") once the bug is fixed, as a reminder to remove the marker. The
HP-curve test is skipped if `odfpy` isn't installed.
