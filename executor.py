"""
THE EXECUTOR
============
Applies plans/creature_plan.json, quest_plan.json, item_plan.json and
spell_plan.json to the live DB - or exports the equivalent SQL to a file
instead of/as well as applying it.

Safety defaults:
  - Dry-run unless you pass --apply. Dry-run prints every statement it WOULD run.
  - A read-only pre-flight check runs first and refuses to continue if a plan
    doesn't match the live DB any more (made against another database, made
    before someone changed the rows, already applied, or built from a
    different creature_plan.json). Nothing is written when it fails.
  - Timestamped backup tables (with primary keys and indexes, via
    CREATE TABLE ... LIKE) and the tracking tables are created BEFORE any
    data is changed. MySQL commits automatically on every CREATE TABLE, so
    doing this first is what keeps the data changes below in ONE transaction.
  - All data changes run inside one transaction; any failure rolls back
    every data change (the backup tables made beforehand are kept).
  - Every UPDATE is guarded with the plan's old values (e.g.
    "... WHERE entry = 123 AND minlevel <=> 70 AND maxlevel <=> 72") and must
    match exactly one row, otherwise the whole run is rolled back.
  - Clone-required creatures/items (shared with content outside the target
    maps) are skipped unless you pass --include-clones.

Usage:
  python executor.py                              # dry run, prints statements, writes nothing
  python executor.py --apply                       # actually write to the DB
  python executor.py --apply --include-clones       # also handle clones
  python executor.py --export-sql changes.sql       # write a standalone .sql file, don't touch the DB
  python executor.py --apply --export-sql changes.sql  # do both: apply AND keep a copy of the SQL
  add -q to hide the per-row lines, -v for debug output
"""
import argparse
import json
import os
import sys
import time

from config import (PLAN_DIR, CLONE_ENTRY_OFFSET, CREATURE_STATE_TABLE, QUEST_STATE_TABLE,
                    ITEM_STATE_TABLE, SPELL_NERF_STATE_TABLE)
import db
from db import (get_connection, ensure_state_table, mark_processed, table_row_counts,
                backup_name_for, backup_statements)
import scaler_log
import spell_lookup

log = scaler_log.get("executor")

# Which tables each plan writes to. Used for backups and for the
# row-count part of the pre-flight fingerprint check.
PLAN_WRITES = {
    "creature_plan": ("creature_template", "creature"),
    "quest_plan": ("quest_template",),
    "item_plan": ("item_template",),
    "spell_plan": ("spell_dbc",),
}

STATE_TABLE_FOR_PLAN = {
    "creature_plan": CREATURE_STATE_TABLE,
    "quest_plan": QUEST_STATE_TABLE,
    "item_plan": ITEM_STATE_TABLE,
    "spell_plan": SPELL_NERF_STATE_TABLE,
}


class StalePlanError(RuntimeError):
    """A guarded statement did not match exactly one row: the DB no longer
    looks like it did when the plan was made."""


# ---------------------------------------------------------------------------
# SQL export
# ---------------------------------------------------------------------------

class SQLWriter:
    """Collects fully-substituted, properly-escaped SQL statements as they're
    generated, so the whole run can be dumped to a standalone .sql file -
    reviewable before running, or runnable by hand outside this tool.

    The file has two parts:
      1. table creation (tracking tables, backups) - in MySQL every
         CREATE TABLE commits on its own, so these must come BEFORE the
         transaction, never inside it;
      2. every data change, inside one START TRANSACTION ... COMMIT."""

    def __init__(self, conn, path):
        self.conn = conn
        self.path = path
        self.declared_tables = set()
        self.ddl_lines = []
        self.lines = []

    def ddl_comment(self, text):
        self.ddl_lines.append(f"-- {text}")

    def ddl(self, stmt):
        self.ddl_lines.append(stmt + ";")

    def comment(self, text):
        self.lines.append(f"-- {text}")

    def statement(self, stmt, params=None):
        self.lines.append(self.render(stmt, params) + ";")

    def declare_state_table(self, table_name):
        """Emits the CREATE TABLE IF NOT EXISTS for a tracking table exactly
        once per export, in the table-creation part of the file."""
        if table_name in self.declared_tables:
            return
        self.declared_tables.add(table_name)
        self.ddl(
            f"CREATE TABLE IF NOT EXISTS `{table_name}` ("
            f"entry_id BIGINT NOT NULL PRIMARY KEY, "
            f"detail VARCHAR(255) NULL, "
            f"applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP"
            f") ENGINE=InnoDB"
        )

    def mark_processed(self, table_name, entry_id, detail=""):
        """Emits the same tracking INSERT db.mark_processed() would run
        against a live connection - included in every export (dry-run or
        not) so a standalone-run .sql file still keeps future runs of
        brain.py/item_scaler.py idempotent, not just Python --apply runs."""
        self.declare_state_table(table_name)
        self.statement(
            f"INSERT INTO `{table_name}` (entry_id, detail) VALUES (%s, %s) "
            f"ON DUPLICATE KEY UPDATE detail = VALUES(detail), applied_at = CURRENT_TIMESTAMP",
            (entry_id, (detail or "")[:255]),
        )

    def render(self, stmt, params=None):
        if not params:
            return stmt
        escaped = [self.conn.escape(p) for p in params]
        parts = stmt.split("%s")
        if len(parts) - 1 != len(escaped):
            raise ValueError(f"Placeholder/param count mismatch rendering: {stmt!r} with {params!r}")
        out = []
        for i, e in enumerate(escaped):
            out.append(parts[i])
            out.append(str(e))
        out.append(parts[-1])
        return "".join(out)

    def text(self):
        out = [
            f"-- Generated by executor.py on {time.strftime('%Y-%m-%d %H:%M:%S')}",
            "-- Review before running.",
            "--",
            "-- Part 1 creates tracking and backup tables. MySQL commits each CREATE TABLE",
            "-- on its own, which is why this part comes BEFORE the transaction.",
            "-- Part 2 changes data inside ONE transaction (all-or-nothing).",
            "-- Every UPDATE is guarded with the old values from the plan: run against a",
            "-- database that has changed since planning, a guarded row is simply left",
            "-- alone. Applying through executor.py --apply instead aborts the whole run.",
            "",
            "-- ===== Part 1: tracking and backup tables =====",
        ]
        out.extend(self.ddl_lines)
        out += ["", "-- ===== Part 2: data changes =====", "START TRANSACTION;", ""]
        out.extend(self.lines)
        out += ["", "COMMIT;"]
        return "\n".join(out) + "\n"

    def flush(self):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(self.text())


# ---------------------------------------------------------------------------
# Plans
# ---------------------------------------------------------------------------

def _read_plan(name):
    path = os.path.join(PLAN_DIR, f"{name}.json")
    if not os.path.exists(path):
        return None
    with open(path) as f:
        return json.load(f)


def load_plans(args):
    """Returns (creature_plan, quest_plan, item_plan, spell_plan). A plan
    that is skipped on the command line is never required. creature/quest
    plans are required unless skipped; item/spell plans are optional (a
    missing file just means nothing to do)."""
    creature_plan = {} if args.skip_creatures else _read_plan("creature_plan")
    quest_plan = {} if args.skip_quests else _read_plan("quest_plan")
    missing = [n for n, p in (("creature_plan", creature_plan), ("quest_plan", quest_plan)) if p is None]
    if missing:
        raise SystemExit(f"[ERROR] {', '.join(m + '.json' for m in missing)} not found in {PLAN_DIR} - "
                         f"run brain.py first (or pass --skip-creatures / --skip-quests).")
    item_plan = {} if args.skip_items else (_read_plan("item_plan") or {})
    spell_plan = {} if args.skip_spells else (_read_plan("spell_plan") or {})
    return creature_plan, quest_plan, item_plan, spell_plan


def plan_has_work(name, plan, include_clones):
    if not plan:
        return False
    if name in ("creature_plan", "item_plan"):
        return bool(plan.get("simple") or (include_clones and plan.get("cloned")))
    if name == "quest_plan":
        return bool(plan.get("quests"))
    if name == "spell_plan":
        return bool(plan.get("spells"))
    return False


# ---------------------------------------------------------------------------
# Pre-flight (read-only)
# ---------------------------------------------------------------------------

def _fetch_by_ids(conn, table, id_col, cols, ids):
    """{id: row} for the given ids, in batches."""
    out = {}
    ids = list(ids)
    select = ", ".join(f"`{c}`" for c in [id_col] + [c for c in cols if c != id_col])
    with conn.cursor() as cur:
        for i in range(0, len(ids), 1000):
            chunk = ids[i:i + 1000]
            cur.execute(f"SELECT {select} FROM `{table}` WHERE `{id_col}` IN "
                        f"({','.join(str(int(x)) for x in chunk)})")
            for row in cur.fetchall():
                out[row[id_col]] = row
    return out


def check_fingerprints(conn, plans, include_clones):
    """Every plan that will be applied must carry a meta block, come from
    the same database, and the tables it writes to must have the same row
    counts as when it was made. Returns a list of problem strings."""
    problems = []
    live_counts = table_row_counts(conn)
    for name, plan in plans.items():
        if not plan_has_work(name, plan, include_clones):
            continue
        meta = plan.get("meta")
        if not meta:
            problems.append(f"{name}.json has no 'meta' block (made by an older version of the scripts) - "
                            f"re-run the planning step to regenerate it.")
            continue
        planned_db = meta.get("db", {}).get("name")
        if planned_db != db.DB_NAME:
            problems.append(f"{name}.json was made against database '{planned_db}', "
                            f"but you are connected to '{db.DB_NAME}'.")
        for table in PLAN_WRITES[name]:
            planned = meta.get("row_counts", {}).get(table)
            live = live_counts.get(table)
            if planned != live:
                problems.append(f"{name}.json: `{table}` had {planned} rows when the plan was made, "
                                f"it has {live} now - the DB changed since planning (or this plan was "
                                f"already applied). Re-run the planning step.")
    creature_created = (plans.get("creature_plan") or {}).get("meta", {}).get("created_at")
    quest_created = (plans.get("quest_plan") or {}).get("meta", {}).get("created_at")
    for name in ("item_plan", "spell_plan"):
        plan = plans.get(name)
        if not plan_has_work(name, plan, include_clones) or not plan.get("meta"):
            continue
        based_on = plan["meta"].get("based_on", {})
        if creature_created and based_on.get("creature_plan") != creature_created:
            problems.append(f"{name}.json was built from a different creature_plan.json "
                            f"(made {based_on.get('creature_plan')}) than the one in {PLAN_DIR} "
                            f"(made {creature_created}). Re-run {'item_scaler.py' if name == 'item_plan' else 'spell_nerf.py'}.")
        if name == "item_plan" and quest_created and based_on.get("quest_plan") != quest_created:
            problems.append(f"item_plan.json was built from a different quest_plan.json "
                            f"(made {based_on.get('quest_plan')}) than the one in {PLAN_DIR} "
                            f"(made {quest_created}). Re-run item_scaler.py.")
    return problems


def _same(live_value, planned_value):
    """Plans store some old values as 'x or 0', so NULL and 0 compare equal."""
    return (live_value or 0) == (planned_value or 0)


def check_rows(conn, creature_plan, quest_plan, item_plan, include_clones):
    """Compares the plan's old values against the live rows, in bulk.
    Returns a list of problem strings (examples capped per category)."""
    problems = []

    def add(category, items, limit=10):
        if items:
            shown = "; ".join(items[:limit])
            more = f" ... and {len(items) - limit} more" if len(items) > limit else ""
            problems.append(f"{category} ({len(items)}): {shown}{more}")

    if plan_has_work("creature_plan", creature_plan, include_clones):
        cols = creature_plan["columns"]["creature_template"]
        ccols = creature_plan["columns"]["creature"]
        clones = creature_plan.get("cloned", []) if include_clones else []
        ids = [r["entry"] for r in creature_plan.get("simple", [])] + [r["entry"] for r in clones]
        live = _fetch_by_ids(conn, "creature_template", cols["entry"], [cols["minlevel"], cols["maxlevel"]], ids)
        bad = []
        for r in creature_plan.get("simple", []):
            row = live.get(r["entry"])
            if row is None:
                bad.append(f"entry {r['entry']} no longer exists")
            elif not (_same(row[cols["minlevel"]], r["old_minlevel"])
                      and _same(row[cols["maxlevel"]], r["old_maxlevel"])):
                bad.append(f"entry {r['entry']} is now level {row[cols['minlevel']]}-{row[cols['maxlevel']]}, "
                           f"plan expected {r['old_minlevel']}-{r['old_maxlevel']}")
        add("Creatures that changed since planning", bad)
        if clones:
            taken = _fetch_by_ids(conn, "creature_template", cols["entry"], [], [r["new_entry"] for r in clones])
            add("Creature clone entries already taken",
                [f"new_entry {r['new_entry']} (clone of {r['entry']})" for r in clones if r["new_entry"] in taken])
            add("Creatures to clone that no longer exist",
                [f"entry {r['entry']}" for r in clones if r["entry"] not in live])
            guids = [g for r in clones for g in r["spawn_guids_to_repoint"]]
            spawns = _fetch_by_ids(conn, "creature", ccols["guid"], [ccols["id"]], guids)
            bad_spawns = []
            for r in clones:
                for g in r["spawn_guids_to_repoint"]:
                    s = spawns.get(g)
                    if s is None or s[ccols["id"]] != r["entry"]:
                        bad_spawns.append(f"guid {g} (expected {ccols['id']}={r['entry']}, "
                                          f"found {None if s is None else s[ccols['id']]})")
            add("Creature spawns to repoint that changed", bad_spawns)

    if quest_plan.get("quests"):
        cols = quest_plan["columns"]["quest_template"]
        check_cols = [c for c in (cols["level"], cols.get("minlevel"), cols.get("money")) if c]
        live = _fetch_by_ids(conn, "quest_template", cols["id"], check_cols,
                             [q["quest_id"] for q in quest_plan["quests"]])
        bad = []
        for q in quest_plan["quests"]:
            row = live.get(q["quest_id"])
            if row is None:
                bad.append(f"quest {q['quest_id']} no longer exists")
                continue
            diffs = []
            if not _same(row[cols["level"]], q["old_level"]):
                diffs.append(f"level {row[cols['level']]} (plan: {q['old_level']})")
            if cols.get("minlevel") and not _same(row[cols["minlevel"]], q.get("old_minlevel")):
                diffs.append(f"minlevel {row[cols['minlevel']]} (plan: {q.get('old_minlevel')})")
            if cols.get("money") and not _same(row[cols["money"]], q.get("old_reward_money")):
                diffs.append(f"money {row[cols['money']]} (plan: {q.get('old_reward_money')})")
            if diffs:
                bad.append(f"quest {q['quest_id']}: " + ", ".join(diffs))
        add("Quests that changed since planning", bad)

    if plan_has_work("item_plan", item_plan, include_clones):
        ic = item_plan["columns"]
        recs = [r for r in item_plan.get("simple", []) if r.get("resolved", True)]
        clones = [r for r in item_plan.get("cloned", []) if r.get("resolved", True)] if include_clones else []
        live = _fetch_by_ids(conn, "item_template", ic["entry"], [ic["itemlevel"], ic["reqlevel"]],
                             [r["entry"] for r in recs + clones])
        bad = []
        for r in recs:
            row = live.get(r["entry"])
            if row is None:
                bad.append(f"item {r['entry']} no longer exists")
            elif not (_same(row[ic["itemlevel"]], r["old_item_level"])
                      and _same(row[ic["reqlevel"]], r["old_required_level"])):
                bad.append(f"item {r['entry']} is now itemlevel {row[ic['itemlevel']]} / reqlevel "
                           f"{row[ic['reqlevel']]}, plan expected {r['old_item_level']} / {r['old_required_level']}")
        add("Items that changed since planning", bad)
        add("Items to clone that no longer exist", [f"item {r['entry']}" for r in clones if r["entry"] not in live])

    return problems


def preflight(conn, plans, include_clones):
    problems = check_fingerprints(conn, plans, include_clones)
    if not problems:  # row checks are only meaningful once the fingerprints agree
        problems += check_rows(conn, plans.get("creature_plan") or {}, plans.get("quest_plan") or {},
                               plans.get("item_plan") or {}, include_clones)
    return problems


# ---------------------------------------------------------------------------
# Statement helpers
# ---------------------------------------------------------------------------

def run(conn, stmt, params=None):
    with conn.cursor() as cur:
        cur.execute(stmt, params)
        return cur.rowcount


def run_guarded(conn, stmt, params, what):
    """Executes a guarded UPDATE that must match exactly one row."""
    matched = run(conn, stmt, params)
    if matched != 1:
        raise StalePlanError(f"{what}: expected to match exactly 1 row, matched {matched}. "
                             f"The DB changed since planning.")


def make_backup(conn, source_table, backup_name, dry_run, sql_writer=None):
    stmts = backup_statements(source_table, backup_name)
    for stmt in stmts:
        log.info(f"[BACKUP] {stmt}")
    if sql_writer:
        sql_writer.ddl_comment(f"Backup of {source_table} before changes (keeps keys and indexes)")
        for stmt in stmts:
            sql_writer.ddl(stmt)
    if not dry_run:
        for stmt in stmts:
            run(conn, stmt)
    return backup_name


# ---------------------------------------------------------------------------
# Creatures
# ---------------------------------------------------------------------------

def apply_creature_plan(conn, plan, dry_run, include_clones, sql_writer=None):
    cols = plan["columns"]["creature_template"]
    ccols = plan["columns"]["creature"]
    entry_col, minlvl_col, maxlvl_col = cols["entry"], cols["minlevel"], cols["maxlevel"]

    n_simple = n_cloned = 0

    if sql_writer:
        sql_writer.comment("=== Creatures: simple level updates ===")

    for rec in plan.get("simple", []):
        stmt = (
            f"UPDATE creature_template SET {minlvl_col} = %s, {maxlvl_col} = %s "
            f"WHERE {entry_col} = %s AND {minlvl_col} <=> %s AND {maxlvl_col} <=> %s"
        )
        params = (rec["new_minlevel"], rec["new_maxlevel"], rec["entry"], rec["old_minlevel"], rec["old_maxlevel"])
        detail = f"{rec['old_minlevel']}-{rec['old_maxlevel']} -> {rec['new_minlevel']}-{rec['new_maxlevel']}"
        log.detail(f"[CREATURE] entry={rec['entry']} ({rec['name']}): {detail}")
        if sql_writer:
            sql_writer.statement(stmt, params)
            sql_writer.mark_processed(CREATURE_STATE_TABLE, rec["entry"], detail)
        if not dry_run:
            run_guarded(conn, stmt, params, f"creature entry {rec['entry']}")
            mark_processed(conn, CREATURE_STATE_TABLE, rec["entry"], detail)
        n_simple += 1

    if include_clones:
        if sql_writer:
            sql_writer.comment("=== Creatures: clones (shared templates) ===")
        for rec in plan.get("cloned", []):
            with conn.cursor() as cur:
                cur.execute(f"SELECT * FROM creature_template WHERE {entry_col} = %s", (rec["entry"],))
                base_row = cur.fetchone()
            if not base_row:
                raise StalePlanError(f"creature entry {rec['entry']} no longer exists, cannot clone it")

            new_row = dict(base_row)
            new_row[entry_col] = rec["new_entry"]
            new_row[minlvl_col] = rec["new_minlevel"]
            new_row[maxlvl_col] = rec["new_maxlevel"]

            col_names = list(new_row.keys())
            placeholders = ", ".join(["%s"] * len(col_names))
            insert_stmt = (
                f"INSERT INTO creature_template ({', '.join('`' + c + '`' for c in col_names)}) "
                f"VALUES ({placeholders})"
            )
            insert_params = [new_row[c] for c in col_names]
            log.detail(f"[CREATURE][CLONE] entry={rec['entry']} -> new_entry={rec['new_entry']} "
                       f"({rec['name']}), also spawns in maps {rec['also_spawns_in_maps']}")
            if sql_writer:
                sql_writer.statement(insert_stmt, insert_params)
            if not dry_run:
                run(conn, insert_stmt, insert_params)

            for guid in rec["spawn_guids_to_repoint"]:
                repoint_stmt = (f"UPDATE creature SET {ccols['id']} = %s "
                                f"WHERE {ccols['guid']} = %s AND {ccols['id']} = %s")
                repoint_params = (rec["new_entry"], guid, rec["entry"])
                log.detail(f"[CREATURE][REPOINT] guid={guid}: {ccols['id']} {rec['entry']} -> {rec['new_entry']}")
                if sql_writer:
                    sql_writer.statement(repoint_stmt, repoint_params)
                if not dry_run:
                    run_guarded(conn, repoint_stmt, repoint_params, f"creature spawn guid {guid}")
            if sql_writer:
                sql_writer.mark_processed(CREATURE_STATE_TABLE, rec["entry"], f"cloned -> {rec['new_entry']}")
            if not dry_run:
                mark_processed(conn, CREATURE_STATE_TABLE, rec["entry"], f"cloned -> {rec['new_entry']}")
            n_cloned += 1
    elif plan.get("cloned"):
        log.info(f"[CREATURE] Skipping {len(plan['cloned'])} clone-required entries "
                 f"(pass --include-clones to handle them).")

    return n_simple, n_cloned


# ---------------------------------------------------------------------------
# Quests
# ---------------------------------------------------------------------------

def apply_quest_plan(conn, plan, dry_run, sql_writer=None):
    cols = plan["columns"]["quest_template"]
    id_col, level_col = cols["id"], cols["level"]
    minlevel_col, money_col = cols.get("minlevel"), cols.get("money")

    if sql_writer:
        sql_writer.comment("=== Quests ===")

    n = 0
    for rec in plan.get("quests", []):
        set_clauses = [f"{level_col} = %s"]
        params = [rec["new_level"]]
        if minlevel_col and rec.get("new_minlevel") is not None:
            set_clauses.append(f"{minlevel_col} = %s")
            params.append(rec["new_minlevel"])
        if money_col and rec.get("new_reward_money") is not None:
            set_clauses.append(f"{money_col} = %s")
            params.append(rec["new_reward_money"])

        where = [f"{id_col} = %s", f"{level_col} <=> %s"]
        params += [rec["quest_id"], rec["old_level"]]
        if minlevel_col:
            where.append(f"{minlevel_col} <=> %s")
            params.append(rec.get("old_minlevel"))
        if money_col:
            where.append(f"{money_col} <=> %s")
            params.append(rec.get("old_reward_money"))

        stmt = f"UPDATE quest_template SET {', '.join(set_clauses)} WHERE {' AND '.join(where)}"
        note = f" [{rec['note']}]" if rec.get("note") else ""
        minlvl_str = f", minlevel {rec['old_minlevel']}->{rec['new_minlevel']}" if minlevel_col else ""
        money_str = f", money {rec['old_reward_money']}->{rec['new_reward_money']}" if money_col else ""
        log.detail(f"[QUEST] id={rec['quest_id']} ({rec.get('title')}): "
                   f"level {rec['old_level']}->{rec['new_level']}{minlvl_str}{money_str}{note}")
        detail = f"level {rec['old_level']}->{rec['new_level']}"
        if sql_writer:
            sql_writer.statement(stmt, params)
            sql_writer.mark_processed(QUEST_STATE_TABLE, rec["quest_id"], detail)
        if not dry_run:
            run_guarded(conn, stmt, params, f"quest {rec['quest_id']}")
            mark_processed(conn, QUEST_STATE_TABLE, rec["quest_id"], detail)
        n += 1
    return n


# ---------------------------------------------------------------------------
# Items
# ---------------------------------------------------------------------------

def _item_changes(rec, ic):
    """(column, new_value) pairs for one item record."""
    changes = []
    if rec.get("new_item_level") is not None:
        changes.append((ic["itemlevel"], rec["new_item_level"]))
    if rec.get("write_required_level", True):
        changes.append((ic["reqlevel"], rec["new_required_level"]))
    changes += list(rec.get("new_stat_values", {}).items())
    changes += list(rec.get("new_stat_types", {}).items())
    changes += [(c, 0) for c in rec.get("cleared_spell_slots", [])]
    if rec.get("new_armor") is not None:
        changes.append((ic["armor"], rec["new_armor"]))
    if rec.get("new_dmg_min") is not None:
        changes.append((ic["dmgmin"], rec["new_dmg_min"]))
    if rec.get("new_dmg_max") is not None:
        changes.append((ic["dmgmax"], rec["new_dmg_max"]))
    if rec.get("new_random_property") is not None and ic.get("randomproperty"):
        changes.append((ic["randomproperty"], rec["new_random_property"]))
    if rec.get("new_random_suffix") is not None and ic.get("randomsuffix"):
        changes.append((ic["randomsuffix"], rec["new_random_suffix"]))
    return changes


def apply_item_plan(conn, plan, dry_run, include_clones, sql_writer=None):
    ic = plan.get("columns")
    if not ic:
        return 0, 0

    n_simple = n_cloned = 0

    if sql_writer:
        sql_writer.comment("=== Items: simple downscale (unshared items) ===")

    for rec in plan.get("simple", []):
        if not rec.get("resolved", True):
            continue
        changes = _item_changes(rec, ic)
        stmt = (f"UPDATE item_template SET {', '.join(f'{c} = %s' for c, _ in changes)} "
                f"WHERE {ic['entry']} = %s AND {ic['itemlevel']} <=> %s AND {ic['reqlevel']} <=> %s")
        params = [v for _, v in changes] + [rec["entry"], rec["old_item_level"], rec["old_required_level"]]
        if rec.get("write_required_level", True):
            reqlevel_str = f"reqlevel {rec['old_required_level']}->{rec['new_required_level']}, "
        else:
            reqlevel_str = f"reqlevel unchanged (quest reward - {rec['new_required_level']} was reference-only), "
        log.detail(f"[ITEM] entry={rec['entry']} ({rec['name']}): {reqlevel_str}"
                   f"itemlevel {rec['old_item_level']}->{rec['new_item_level']}")
        detail = f"reqlevel {rec['old_required_level']}->{rec['new_required_level']}"
        if sql_writer:
            sql_writer.statement(stmt, params)
            sql_writer.mark_processed(ITEM_STATE_TABLE, rec["entry"], detail)
        if not dry_run:
            run_guarded(conn, stmt, params, f"item {rec['entry']}")
            mark_processed(conn, ITEM_STATE_TABLE, rec["entry"], detail)
        n_simple += 1

    if include_clones:
        # NOTE: item cloning is still incomplete - see the audit (finding C2,
        # planned for Phase 2). Clones are inserted but quest/loot/vendor
        # references are NOT repointed to them yet.
        if sql_writer:
            sql_writer.comment("=== Items: clones (shared items) ===")
        for rec in plan.get("cloned", []):
            if not rec.get("resolved", True):
                continue
            with conn.cursor() as cur:
                cur.execute(f"SELECT * FROM item_template WHERE {ic['entry']} = %s", (rec["entry"],))
                base_row = cur.fetchone()
            if not base_row:
                raise StalePlanError(f"item {rec['entry']} no longer exists, cannot clone it")

            with conn.cursor() as cur:
                cur.execute(f"SELECT MAX({ic['entry']}) AS m FROM item_template")
                new_entry = (cur.fetchone()["m"] or 0) + CLONE_ENTRY_OFFSET + n_cloned

            new_row = dict(base_row)
            new_row[ic["entry"]] = new_entry
            for col, value in _item_changes(rec, ic):
                new_row[col] = value

            col_names = list(new_row.keys())
            insert_stmt = (
                f"INSERT INTO item_template ({', '.join('`' + c + '`' for c in col_names)}) "
                f"VALUES ({', '.join(['%s'] * len(col_names))})"
            )
            insert_params = [new_row[c] for c in col_names]
            log.detail(f"[ITEM][CLONE] entry={rec['entry']} -> new_entry={new_entry} ({rec['name']})")
            if sql_writer:
                sql_writer.statement(insert_stmt, insert_params)
                sql_writer.mark_processed(ITEM_STATE_TABLE, rec["entry"], f"cloned -> {new_entry}")
            if not dry_run:
                run(conn, insert_stmt, insert_params)
                mark_processed(conn, ITEM_STATE_TABLE, rec["entry"], f"cloned -> {new_entry}")

            for src in rec.get("sources", []):
                if src["type"] == "quest":
                    msg = (f"[ITEM][REPOINT] quest {src['quest_id']}: item {rec['entry']} -> {new_entry} "
                           f"(manual check needed - update the matching RewardItem/RewardChoiceItemID column)")
                elif src["type"] == "creature":
                    msg = (f"[ITEM][REPOINT] creature {src['creature_entry']} loot: item {rec['entry']} -> "
                           f"{new_entry} (manual check needed - update creature_loot_template.Item)")
                else:
                    continue
                log.detail(msg)
                if sql_writer:
                    sql_writer.comment(msg)
            n_cloned += 1
    elif plan.get("cloned"):
        log.info(f"[ITEM] Skipping {len(plan['cloned'])} clone-required items (pass --include-clones to handle them).")

    return n_simple, n_cloned


# ---------------------------------------------------------------------------
# Spells
# ---------------------------------------------------------------------------

def apply_spell_plan(conn, plan, dry_run, sql_writer=None):
    """Applies plans/spell_plan.json to the live spell_dbc table. Same-ID
    overwrite (no cloning) by design - see spell_nerf.py's module docstring.
    For each spell: if spell_dbc already has an override row for that ID, a
    narrow UPDATE touches only the changed effect columns (preserving
    whatever else that override customized); otherwise a full INSERT ...
    ON DUPLICATE KEY UPDATE writes the complete nerfed row (built from
    Spell.csv's native definition) as spell_dbc's new override for that ID."""
    spells = plan.get("spells", [])
    if not spells:
        return 0

    if sql_writer:
        sql_writer.comment("=== Spell nerfs (same-ID overwrite in spell_dbc) ===")

    n = 0
    for rec in spells:
        spell_id = rec["spell_id"]
        new_row = rec["new_row"]
        all_columns = list(new_row.keys())

        with conn.cursor() as cur:
            cur.execute("SELECT 1 AS x FROM spell_dbc WHERE ID = %s", (spell_id,))
            already_overridden = cur.fetchone() is not None

        effect_changes = [(e["slot"], e["old_magnitude"], e["new_magnitude"]) for e in rec["effect_changes"]]

        if already_overridden:
            stmt, params = spell_lookup.spell_dbc_targeted_update_sql(spell_id, effect_changes)
            mode = "UPDATE (existing override)"
        else:
            stmt, params = spell_lookup.spell_dbc_upsert_sql(new_row, all_columns)
            mode = "INSERT (new override)"

        changes_str = ", ".join(f"slot{e['slot']} {e['kind']} {e['old_magnitude']}->{e['new_magnitude']}"
                                 for e in rec["effect_changes"])
        outside_flag = " [ALSO CAST OUTSIDE TARGET SET]" if rec.get("has_outside_caster") else ""
        log.detail(f"[SPELL] id={spell_id} ({rec.get('name')}) {mode}: {changes_str}{outside_flag}")

        if sql_writer:
            sql_writer.statement(stmt, params)
            sql_writer.mark_processed(SPELL_NERF_STATE_TABLE, spell_id, changes_str)
        if not dry_run:
            run(conn, stmt, params)
            mark_processed(conn, SPELL_NERF_STATE_TABLE, spell_id, changes_str)
        n += 1

    return n


# ---------------------------------------------------------------------------

def tables_to_back_up(plans, include_clones):
    tables = []
    for name, plan in plans.items():
        if not plan_has_work(name, plan, include_clones):
            continue
        if name == "creature_plan":
            tables.append("creature_template")
            if include_clones and plan.get("cloned"):
                tables.append("creature")
        else:
            tables.extend(PLAN_WRITES[name])
    return tables


def parse_args(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="Actually write to the DB (default is dry-run)")
    parser.add_argument("--include-clones", action="store_true",
                         help="Also handle entries shared with non-target maps/content")
    parser.add_argument("--skip-creatures", action="store_true")
    parser.add_argument("--skip-quests", action="store_true")
    parser.add_argument("--skip-items", action="store_true")
    parser.add_argument("--skip-spells", action="store_true")
    parser.add_argument("--export-sql", metavar="PATH",
                         help="Write every generated statement, fully substituted and escaped, to this "
                              "file as a standalone .sql script. Works with or without --apply. "
                              "Defaults to an auto-named file when running as a dry run (see --no-export-sql "
                              "to suppress that).")
    parser.add_argument("--no-export-sql", action="store_true",
                         help="Suppress the automatic SQL export that otherwise happens on a dry run.")
    parser.add_argument("--yes", action="store_true",
                         help="Skip the typed YES confirmation (for scripted test runs only)")
    scaler_log.add_arguments(parser)
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    scaler_log.setup_from_args(args)

    dry_run = not args.apply

    export_path = args.export_sql
    if export_path is None and dry_run and not args.no_export_sql:
        export_path = f"executor_changes_{time.strftime('%Y%m%d_%H%M%S')}.sql"

    if dry_run:
        log.info("=== DRY RUN (no changes will be written to the DB; pass --apply to execute) ===")
        if export_path:
            log.info(f"    A standalone SQL file will be written to: {export_path}")
            log.info("    --apply goes through Python/pymysql one statement at a time and can be slow for "
                     "large runs. Running this file directly instead is much faster, e.g.:")
            log.info(f"        mysql -h <host> -u <user> -p <database> < {export_path}")
        log.info("")
    else:
        log.info("=== APPLYING CHANGES TO LIVE DATABASE ===\n")

    creature_plan, quest_plan, item_plan, spell_plan = load_plans(args)
    plans = {"creature_plan": creature_plan, "quest_plan": quest_plan,
             "item_plan": item_plan, "spell_plan": spell_plan}

    with get_connection(autocommit=False) as conn:
        # --- Step 0: read-only pre-flight ------------------------------------
        log.info("Pre-flight: checking the plans still match the database...")
        problems = preflight(conn, plans, args.include_clones)
        if problems:
            for p in problems:
                log.error(p)
            log.error("Pre-flight failed - nothing was written. Re-run the planning steps "
                      "(brain.py, item_scaler.py, spell_nerf.py) and try again.")
            return 2
        log.info("Pre-flight OK.\n")

        if not dry_run and not args.yes:
            confirm = input("Type YES to confirm you want to modify the database: ")
            if confirm != "YES":
                log.info("Aborted.")
                return 1

        sql_writer = SQLWriter(conn, export_path) if export_path else None

        # --- Step 1: tracking tables + backups (each CREATE TABLE commits on its own)
        ts = time.strftime("%Y%m%d_%H%M%S")
        for name, plan in plans.items():
            if plan_has_work(name, plan, args.include_clones):
                if not dry_run:
                    ensure_state_table(conn, STATE_TABLE_FOR_PLAN[name])
                if sql_writer:
                    sql_writer.declare_state_table(STATE_TABLE_FOR_PLAN[name])
        for table in tables_to_back_up(plans, args.include_clones):
            make_backup(conn, table, backup_name_for(table, ts), dry_run, sql_writer)
        if not dry_run:
            conn.commit()

        # --- Step 2: every data change in one transaction ---------------------
        n_simple = n_cloned = n_quests = n_items_simple = n_items_cloned = n_spells = 0
        try:
            if creature_plan:
                n_simple, n_cloned = apply_creature_plan(
                    conn, creature_plan, dry_run, args.include_clones, sql_writer)
            if quest_plan:
                n_quests = apply_quest_plan(conn, quest_plan, dry_run, sql_writer)
            if item_plan:
                n_items_simple, n_items_cloned = apply_item_plan(
                    conn, item_plan, dry_run, args.include_clones, sql_writer)
            if spell_plan:
                n_spells = apply_spell_plan(conn, spell_plan, dry_run, sql_writer)

            if not dry_run:
                conn.commit()
                log.info("\nCOMMITTED.")
            else:
                log.info("\nDry run complete, nothing written to the DB.")
        except Exception:
            if not dry_run:
                conn.rollback()
                log.error("Transaction rolled back - no data changes were kept "
                          "(the backup tables made before the changes remain).")
            raise

        if sql_writer:
            sql_writer.flush()
            log.info(f"SQL script written to {export_path}")

        log.info(f"\nCreatures updated (simple): {n_simple}")
        log.info(f"Creatures cloned:           {n_cloned}")
        log.info(f"Quests updated:             {n_quests}")
        log.info(f"Items updated (simple):     {n_items_simple}")
        log.info(f"Items cloned:               {n_items_cloned}")
        log.info(f"Spells nerfed:              {n_spells}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
