"""
MAKE TEST DB
============
Creates a throwaway copy of a world database to run the whole pipeline
against before touching the real one.

Default: copies your real world DB (config.DB_NAME, usually acore_world)
table by table on the same server - exact same AzerothCore revision and
custom changes as your server, no extra tools needed (works on Windows):

    python make_test_db.py --target acore_world_test

Then point every script at the copy with the AC_DB_NAME environment variable:

    Windows (cmd):        set AC_DB_NAME=acore_world_test
    Windows (PowerShell): $env:AC_DB_NAME = "acore_world_test"
    Linux/macOS:          export AC_DB_NAME=acore_world_test

Alternative: build it from AzerothCore's own SQL files (e.g. a checkout of
the azerothcore-wotlk repository at the same commit as your server), using
the mysql command-line client:

    python make_test_db.py --target acore_world_test --from-sql-dir path/to/azerothcore-wotlk/data/sql/base/db_world

Safety: refuses to write into the database configured in config.py (your
real one), and refuses a target that already has tables unless --replace.
"""
import argparse
import glob
import os
import subprocess
import sys

import pymysql

from config import DB_HOST, DB_PORT, DB_USER, DB_PASSWORD, DB_NAME
import scaler_log

log = scaler_log.get("make_test_db")

# Tables made by the scaler itself are not copied by default.
SKIP_MARKERS = ("_backup_", "_pre_restore_", "_restoring_")


def connect():
    return pymysql.connect(host=DB_HOST, port=DB_PORT, user=DB_USER, password=DB_PASSWORD,
                           autocommit=True, charset="utf8mb4", cursorclass=pymysql.cursors.DictCursor)


def base_tables(cur, schema):
    cur.execute("SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES "
                "WHERE TABLE_SCHEMA = %s AND TABLE_TYPE = 'BASE TABLE' ORDER BY TABLE_NAME", (schema,))
    return [r["TABLE_NAME"] for r in cur.fetchall()]


def prepare_target(cur, target, replace):
    if target == DB_NAME:
        raise SystemExit(f"[ERROR] '{target}' is the database configured in config.py / AC_DB_NAME - "
                         f"refusing to overwrite it. Pick another --target name.")
    cur.execute("SELECT SCHEMA_NAME FROM INFORMATION_SCHEMA.SCHEMATA WHERE SCHEMA_NAME = %s", (target,))
    if cur.fetchone():
        if base_tables(cur, target) and not replace:
            raise SystemExit(f"[ERROR] Database '{target}' already exists and has tables. "
                             f"Pass --replace to drop and recreate it.")
        cur.execute(f"DROP DATABASE `{target}`")
    cur.execute(f"CREATE DATABASE `{target}` CHARACTER SET utf8mb4")


def copy_database(source, target, replace, include_scaler_tables):
    conn = connect()
    try:
        with conn.cursor() as cur:
            tables = base_tables(cur, source)
            if not tables:
                raise SystemExit(f"[ERROR] Source database '{source}' has no tables (or doesn't exist).")
            prepare_target(cur, target, replace)
            if not include_scaler_tables:
                tables = [t for t in tables if not any(m in t for m in SKIP_MARKERS)]
            log.info(f"Copying {len(tables)} tables from `{source}` to `{target}`...")
            for i, t in enumerate(tables, 1):
                cur.execute(f"CREATE TABLE `{target}`.`{t}` LIKE `{source}`.`{t}`")
                cur.execute(f"INSERT INTO `{target}`.`{t}` SELECT * FROM `{source}`.`{t}`")
                log.detail(f"  [{i}/{len(tables)}] {t}")
    finally:
        conn.close()


def import_sql_dir(sql_dir, target, replace, mysql_bin):
    files = sorted(glob.glob(os.path.join(sql_dir, "*.sql")))
    if not files:
        raise SystemExit(f"[ERROR] No .sql files found in {sql_dir}")
    conn = connect()
    try:
        with conn.cursor() as cur:
            prepare_target(cur, target, replace)
    finally:
        conn.close()
    env = dict(os.environ, MYSQL_PWD=DB_PASSWORD)  # keeps the password off the command line
    log.info(f"Importing {len(files)} files into `{target}` with {mysql_bin}...")
    for i, path in enumerate(files, 1):
        with open(path, "rb") as f:
            result = subprocess.run([mysql_bin, "-h", DB_HOST, "-P", str(DB_PORT), "-u", DB_USER, target],
                                    stdin=f, env=env, capture_output=True)
        if result.returncode != 0:
            raise SystemExit(f"[ERROR] Import failed on {os.path.basename(path)}: "
                             f"{result.stderr.decode(errors='replace').strip()}")
        log.detail(f"  [{i}/{len(files)}] {os.path.basename(path)}")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Create a throwaway copy of the world database for testing.")
    parser.add_argument("--target", required=True, help="Name of the test database to create")
    parser.add_argument("--source", default=DB_NAME,
                        help=f"Database to copy (default: {DB_NAME}, from config.py / AC_DB_NAME)")
    parser.add_argument("--from-sql-dir", metavar="DIR",
                        help="Build from a folder of .sql files (e.g. azerothcore-wotlk/data/sql/base/db_world) "
                             "with the mysql client instead of copying a database")
    parser.add_argument("--mysql", default="mysql", help="Path to the mysql client (only for --from-sql-dir)")
    parser.add_argument("--replace", action="store_true", help="Drop and recreate the target if it has tables")
    parser.add_argument("--include-scaler-tables", action="store_true",
                        help="Also copy *_backup_*/*_pre_restore_* tables (skipped by default)")
    scaler_log.add_arguments(parser)
    args = parser.parse_args(argv)
    scaler_log.setup_from_args(args)

    if args.from_sql_dir:
        import_sql_dir(args.from_sql_dir, args.target, args.replace, args.mysql)
    else:
        copy_database(args.source, args.target, args.replace, args.include_scaler_tables)

    log.info(f"\nDone. Test database `{args.target}` is ready. Point the scripts at it with:")
    log.info(f"    AC_DB_NAME={args.target}   (see the top of make_test_db.py for Windows syntax)")
    log.info("Then: python verify.py --save-baseline, run the pipeline, python verify.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
