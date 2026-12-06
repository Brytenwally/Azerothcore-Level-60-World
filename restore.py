"""
RESTORE
=======
Restores creature_template, quest_template, item_template, spell_dbc and
creature (only relevant if you ran --include-clones for creatures) to the
state captured in the EARLIEST backup table executor.py created for each -
i.e. genuinely back to how things were before this tool ever touched them,
not just undoing the most recent run.

Usage:
  python restore.py                        # dry run - shows what it found and what it WOULD do
  python restore.py --list                  # just list every backup table found, no restore
  python restore.py --apply                  # actually restore (asks for typed confirmation)
  python restore.py --apply --only creature_template,quest_template   # restore only these tables
  python restore.py --apply --to creature_template=20260710_120000     # restore to a SPECIFIC
                                                                          # backup instead of earliest

Safety:
  - Each backup is copied into a fresh table created with CREATE TABLE ... LIKE
    the CURRENT table, so the restored table always keeps the current primary
    key, indexes and column definitions - even when the backup itself was made
    by an older version of executor.py with CREATE TABLE ... AS SELECT (which
    drops keys and indexes). Only columns present in both are copied.
  - All table swaps then happen in a single RENAME TABLE statement, which
    MySQL/MariaDB executes atomically (all pairs succeed or none do).
  - Your current (modified) tables are never dropped - they're renamed to
    <table>_pre_restore_<timestamp> so you can double check before deleting
    them yourself.
  - Only the idempotency state tables belonging to the RESTORED tables are
    cleared (creature_template -> creature state, etc.), so restoring one
    table never makes the others eligible to be shifted a second time.
  - creature_template and creature are restored together or not at all
    when backups of both exist from the same run (creature clones need both).
"""
import argparse
import re
import sys
import time
from collections import defaultdict

from config import STATE_TABLE_FOR
from db import get_connection, table_exists, table_columns
import scaler_log

log = scaler_log.get("restore")

RESTORABLE_TABLES = ["creature_template", "creature", "quest_template", "item_template", "spell_dbc"]

# Tables that must be restored together when both have a backup from the
# same run: creature clones add creature_template rows AND repoint spawns.
LINKED_TABLES = [("creature_template", "creature")]

BACKUP_RE = re.compile(r"^(?P<table>.+)_backup_(?P<ts>\d{8}_\d{6})$")


def find_backups(conn):
    """Returns {source_table: [(timestamp_str, backup_table_name), ...]}, oldest first."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME LIKE '%\\_backup\\_%'"
        )
        rows = cur.fetchall()

    backups = defaultdict(list)
    for row in rows:
        name = row["TABLE_NAME"]
        m = BACKUP_RE.match(name)
        if m and m.group("table") in RESTORABLE_TABLES:
            backups[m.group("table")].append((m.group("ts"), name))

    for table in backups:
        backups[table].sort()  # zero-padded YYYYMMDD_HHMMSS sorts correctly as plain strings
    return dict(backups)


def build_plan(backups, only=None, to_overrides=None):
    """Returns ([(table, backup_name, ts), ...], [error strings])."""
    to_overrides = to_overrides or {}
    plan, errors = [], []
    for table, versions in backups.items():
        if only and table not in only:
            continue
        if table in to_overrides:
            target_ts = to_overrides[table]
            match = next((n for ts, n in versions if ts == target_ts), None)
            if not match:
                errors.append(f"No backup found for {table} at timestamp {target_ts}.")
                continue
            plan.append((table, match, target_ts))
        else:
            ts, name = versions[0]  # earliest = pristine original
            plan.append((table, name, ts))
    return plan, errors


def check_linked_tables(plan, backups):
    """creature_template and creature must be restored together when a
    backup of both was taken by the same executor run (clones touched both)."""
    errors = []
    planned = {table: ts for table, _, ts in plan}
    for a, b in LINKED_TABLES:
        for x, y in ((a, b), (b, a)):
            if x in planned and y not in planned:
                ts = planned[x]
                if any(t == ts for t, _ in backups.get(y, [])):
                    errors.append(f"{x} is being restored to {ts}, and a backup of {y} exists from the "
                                  f"same run - restore both together (add {y} to --only), otherwise "
                                  f"cloned creatures and their spawns end up out of step.")
    return errors


def state_tables_to_clear(plan):
    return sorted({STATE_TABLE_FOR[t] for t, _, _ in plan if t in STATE_TABLE_FOR})


def restore_statements(conn, plan, safety_ts):
    """For each table: CREATE TABLE <tmp> LIKE <current>; INSERT INTO <tmp>
    (common columns) SELECT common columns FROM <backup>. Then one atomic
    RENAME swapping every <current> -> <pre_restore> and <tmp> -> <current>.
    Returns (prepare_statements, rename_statement, tmp_tables)."""
    prepare, rename_pairs, tmp_tables = [], [], []
    for table, backup_name, ts in plan:
        tmp = f"{table}_restoring_{safety_ts}"
        tmp_tables.append(tmp)
        current_cols = table_columns(conn, table)
        backup_cols = table_columns(conn, backup_name)
        common = [c for c in sorted(current_cols) if c in backup_cols]
        dropped = sorted(backup_cols - current_cols)
        added = sorted(current_cols - backup_cols)
        if dropped:
            log.warning(f"{backup_name} has columns the current {table} doesn't: {dropped} (not restored)")
        if added:
            log.warning(f"current {table} has columns {backup_name} doesn't: {added} (they get their defaults)")
        collist = ", ".join(f"`{c}`" for c in common)
        prepare.append(f"CREATE TABLE `{tmp}` LIKE `{table}`")
        prepare.append(f"INSERT INTO `{tmp}` ({collist}) SELECT {collist} FROM `{backup_name}`")
        rename_pairs.append(f"`{table}` TO `{table}_pre_restore_{safety_ts}`")
        rename_pairs.append(f"`{tmp}` TO `{table}`")
    return prepare, "RENAME TABLE " + ", ".join(rename_pairs), tmp_tables


def parse_args(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="Actually restore (default is dry-run/preview)")
    parser.add_argument("--list", action="store_true", help="Just list found backups and exit")
    parser.add_argument("--only", help="Comma-separated table names to restore (default: all found)")
    parser.add_argument("--to", action="append", default=[],
                         help="table=timestamp to restore a specific table to a specific backup "
                              "instead of the earliest one. Repeatable.")
    parser.add_argument("--yes", action="store_true",
                         help="Skip the typed YES confirmation (for scripted test runs only)")
    scaler_log.add_arguments(parser)
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    scaler_log.setup_from_args(args)

    only = set(args.only.split(",")) if args.only else None
    to_overrides = {}
    for item in args.to:
        table, _, ts = item.partition("=")
        to_overrides[table] = ts

    with get_connection(autocommit=True) as conn:  # RENAME/CREATE are DDL - always auto-commit anyway
        backups = find_backups(conn)

        if not backups:
            log.info("No backup tables found - nothing for restore.py to work with yet "
                     "(executor.py only creates these on an --apply run).")
            return 0

        log.info("Backup tables found:")
        for table, versions in backups.items():
            log.info(f"  {table}:")
            for ts, name in versions:
                marker = " <- EARLIEST (used by default)" if ts == versions[0][0] else ""
                log.info(f"    {ts}  ({name}){marker}")

        if args.list:
            return 0

        plan, errors = build_plan(backups, only, to_overrides)
        errors += check_linked_tables(plan, backups)
        if errors:
            for e in errors:
                log.error(e)
            log.error("Nothing was restored.")
            return 2
        if not plan:
            log.info("\nNothing to restore (check your --only / --to filters).")
            return 0

        log.info("\nPlanned restore:")
        for table, backup_name, ts in plan:
            log.info(f"  {table}  <-  {backup_name}  (captured {ts})")
        clear = state_tables_to_clear(plan)
        log.info(f"\nState tables that will be cleared (so this content is eligible for brain.py again): "
                 f"{', '.join(clear) if clear else '(none)'}")

        if not args.apply:
            log.info("\nDry run - nothing changed. Pass --apply to actually restore.")
            return 0

        if not args.yes:
            confirm = input("\nType YES to confirm you want to overwrite the current tables with these backups: ")
            if confirm != "YES":
                log.info("Aborted.")
                return 1

        safety_ts = time.strftime("%Y%m%d_%H%M%S")
        prepare, rename_stmt, tmp_tables = restore_statements(conn, plan, safety_ts)
        try:
            with conn.cursor() as cur:
                for stmt in prepare:
                    log.detail(f"[RESTORE] {stmt[:200]}{'...' if len(stmt) > 200 else ''}")
                    cur.execute(stmt)
                log.info(f"[RESTORE] {rename_stmt}")
                cur.execute(rename_stmt)
        except Exception:
            # Nothing has been swapped if we got here before the RENAME (or
            # the RENAME itself failed, which is atomic): drop the half-built
            # temporary copies and leave the live tables alone.
            with conn.cursor() as cur:
                for tmp in tmp_tables:
                    cur.execute(f"DROP TABLE IF EXISTS `{tmp}`")
            log.error("Restore failed - your current tables were NOT changed.")
            raise

        for state_table in clear:
            if table_exists(conn, state_table):
                log.info(f"[RESTORE] Clearing {state_table}")
                with conn.cursor() as cur:
                    cur.execute(f"DROP TABLE `{state_table}`")

        log.info("\nRESTORED. Your previous (modified) tables were kept as "
                 f"<table>_pre_restore_{safety_ts} - verify everything looks right, then drop those "
                 "yourself once you're confident you don't need them. The backup tables were left "
                 "in place.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
