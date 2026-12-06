"""
Connection + schema-introspection helpers.

AzerothCore's column names have drifted slightly across revisions
(e.g. `minlevel` vs `MinLevel`, `id` vs `id1`, `RewardXP` vs `RewXP`).
Rather than hardcode one revision's names and break silently on another,
every column we touch is resolved against INFORMATION_SCHEMA first.
"""
import contextlib
import sys
import time

import pymysql
import pymysql.cursors
from pymysql.constants import CLIENT

from config import DB_HOST, DB_PORT, DB_USER, DB_PASSWORD, DB_NAME


@contextlib.contextmanager
def get_connection(autocommit=False, dict_cursor=True):
    """dict_cursor=False gives plain tuple rows (needed by pandas.read_sql).

    CLIENT.FOUND_ROWS makes cursor.rowcount report rows MATCHED by an
    UPDATE's WHERE clause rather than rows actually changed, which is what
    the executor's stale-plan guards need to check."""
    try:
        conn = pymysql.connect(
            host=DB_HOST,
            port=DB_PORT,
            user=DB_USER,
            password=DB_PASSWORD,
            database=DB_NAME,
            cursorclass=pymysql.cursors.DictCursor if dict_cursor else pymysql.cursors.Cursor,
            autocommit=autocommit,
            charset="utf8mb4",
            client_flag=CLIENT.FOUND_ROWS,
        )
    except pymysql.err.OperationalError as e:
        print(f"[FATAL] Could not connect to {DB_USER}@{DB_HOST}:{DB_PORT}/{DB_NAME}: {e}",
              file=sys.stderr)
        sys.exit(1)
    try:
        yield conn
    finally:
        conn.close()


def table_columns(conn, table_name):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
            "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s",
            (DB_NAME, table_name),
        )
        return {row["COLUMN_NAME"] for row in cur.fetchall()}


def table_exists(conn, table_name):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) AS n FROM INFORMATION_SCHEMA.TABLES "
            "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s",
            (DB_NAME, table_name),
        )
        return cur.fetchone()["n"] > 0


def resolve_column(available_columns, candidates, required=True, context=""):  # noqa: reused across modules
    """Return the first candidate name that actually exists in the table."""
    for c in candidates:
        if c in available_columns:
            return c
    if required:
        raise RuntimeError(
            f"None of the expected columns {candidates} found{' for ' + context if context else ''}. "
            f"Available columns: {sorted(available_columns)}"
        )
    return None


def ensure_state_table(conn, table_name):
    """Creates a small tracking table (if missing) recording which entries
    this tool has already modified, so re-running brain.py doesn't re-shift
    already-shifted rows."""
    with conn.cursor() as cur:
        cur.execute(
            f"CREATE TABLE IF NOT EXISTS `{table_name}` ("
            f"entry_id BIGINT NOT NULL PRIMARY KEY, "
            f"detail VARCHAR(255) NULL, "
            f"applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP"
            f") ENGINE=InnoDB"
        )


def get_processed_ids(conn, table_name):
    """Returns the set of entry_ids already recorded in a state table. Empty
    set (not an error) if the table doesn't exist yet."""
    if not table_exists(conn, table_name):
        return set()
    with conn.cursor() as cur:
        cur.execute(f"SELECT entry_id FROM `{table_name}`")
        return {row["entry_id"] for row in cur.fetchall()}


def mark_processed(conn, table_name, entry_id, detail=""):
    with conn.cursor() as cur:
        cur.execute(
            f"INSERT INTO `{table_name}` (entry_id, detail) VALUES (%s, %s) "
            f"ON DUPLICATE KEY UPDATE detail = VALUES(detail), applied_at = CURRENT_TIMESTAMP",
            (entry_id, detail[:255] if detail else None),
        )


# ---------------------------------------------------------------------------
# Backups
# ---------------------------------------------------------------------------

def backup_name_for(table_name, timestamp):
    return f"{table_name}_backup_{timestamp}"


def backup_statements(table_name, backup_name):
    """Two statements that copy a table WITH its primary key, indexes and
    column defaults. (CREATE TABLE ... AS SELECT copies data only: a backup
    made that way and later renamed back into place by restore.py would
    leave e.g. creature_template without a primary key.)"""
    return [
        f"CREATE TABLE `{backup_name}` LIKE `{table_name}`",
        f"INSERT INTO `{backup_name}` SELECT * FROM `{table_name}`",
    ]


def has_primary_key(conn, table_name):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) AS n FROM INFORMATION_SCHEMA.TABLE_CONSTRAINTS "
            "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s AND CONSTRAINT_TYPE = 'PRIMARY KEY'",
            (DB_NAME, table_name),
        )
        return cur.fetchone()["n"] > 0


# ---------------------------------------------------------------------------
# Plan fingerprints
# ---------------------------------------------------------------------------

# Tables whose row counts are recorded in every plan's "meta" block. The
# executor compares the counts of the tables a plan WRITES TO against the
# live DB before applying it, so a plan made against a different database,
# or before someone else changed it, is refused instead of applied blindly.
FINGERPRINT_TABLES = ("creature_template", "creature", "quest_template", "item_template", "spell_dbc")


def table_row_counts(conn, tables=FINGERPRINT_TABLES):
    counts = {}
    with conn.cursor() as cur:
        for t in tables:
            if table_exists(conn, t):
                cur.execute(f"SELECT COUNT(*) AS n FROM `{t}`")
                counts[t] = cur.fetchone()["n"]
            else:
                counts[t] = None
    return counts


def plan_meta(conn, plan_name, based_on=None):
    """The "meta" block written into every plan file. based_on maps the
    names of the plan files this plan was built from to their created_at,
    so the executor can tell when e.g. item_plan.json was built from an
    older creature_plan.json than the one sitting next to it."""
    return {
        "plan": plan_name,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "db": {"host": DB_HOST, "port": DB_PORT, "name": DB_NAME},
        "row_counts": table_row_counts(conn),
        "based_on": based_on or {},
    }
