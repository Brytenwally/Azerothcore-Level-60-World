"""
VERIFY
======
Read-only consistency checks on the world database, meant to be run before
and after applying the scaler (ideally on a test copy - see make_test_db.py).

Checks for broken references the scaler could cause (or that already exist
in the data), backup tables without primary keys, clones recorded in the
state tables that don't exist, and - optionally - whether a second pipeline
run would still find work (it should find none after a full apply).

Upstream AzerothCore data already contains some broken references, so the
intended workflow is:

    python verify.py --save-baseline     # once, BEFORE applying anything
    ... run the pipeline, executor.py --apply ...
    python verify.py                     # reports only problems that are NEW since the baseline
    python verify.py --idempotency       # also checks a second run would change nothing

Exit code 0 = no new problems, 1 = new problems found.
"""
import argparse
import json
import os
import sys

from config import (SCRIPT_DIR, CREATURE_STATE_TABLE, ITEM_STATE_TABLE, MAP_NAMES)
from db import get_connection, table_exists, table_columns, has_primary_key
import scaler_log

log = scaler_log.get("verify")

BASELINE_PATH = os.path.join(SCRIPT_DIR, "verify_baseline.json")

LOOT_TABLES = [
    "creature_loot_template", "gameobject_loot_template", "reference_loot_template", "item_loot_template",
    "pickpocketing_loot_template", "skinning_loot_template", "disenchant_loot_template",
    "fishing_loot_template", "mail_loot_template", "prospecting_loot_template", "milling_loot_template",
    "spell_loot_template",
]

QUEST_REWARD_COLS = ([f"RewardItem{i}" for i in range(1, 5)] + [f"RewardChoiceItemID{i}" for i in range(1, 7)])


def _ids(cur, sql, params=None):
    cur.execute(sql, params)
    return sorted(str(next(iter(r.values()))) for r in cur.fetchall())


def check_spawns_missing_template(conn):
    out = []
    cols = table_columns(conn, "creature")
    with conn.cursor() as cur:
        for c in ("id1", "id2", "id3", "id"):
            if c in cols:
                out += _ids(cur, f"SELECT DISTINCT CONCAT('{c}:', s.{c}) FROM creature s "
                                 f"LEFT JOIN creature_template t ON t.entry = s.{c} "
                                 f"WHERE s.{c} <> 0 AND t.entry IS NULL")
    return out


def check_spawned_templates_without_model(conn):
    if not table_exists(conn, "creature_template_model"):
        return []
    cols = table_columns(conn, "creature")
    id_col = "id1" if "id1" in cols else "id"
    with conn.cursor() as cur:
        return _ids(cur, f"SELECT DISTINCT s.{id_col} FROM creature s "
                         f"JOIN creature_template t ON t.entry = s.{id_col} "
                         f"LEFT JOIN creature_template_model m ON m.CreatureID = t.entry "
                         f"WHERE m.CreatureID IS NULL")


def check_loot_missing_items(conn):
    out = []
    with conn.cursor() as cur:
        for t in LOOT_TABLES:
            if not table_exists(conn, t):
                continue
            cols = table_columns(conn, t)
            ref = "Reference" if "Reference" in cols else None
            where_item = f"l.Reference = 0" if ref else "1=1"
            out += _ids(cur, f"SELECT DISTINCT CONCAT('{t}:', l.Entry, ':', l.Item) FROM `{t}` l "
                             f"LEFT JOIN item_template i ON i.entry = l.Item "
                             f"WHERE {where_item} AND l.Item > 0 AND i.entry IS NULL")
            if ref and table_exists(conn, "reference_loot_template"):
                out += _ids(cur, f"SELECT DISTINCT CONCAT('{t}:', l.Entry, ':ref', l.Reference) FROM `{t}` l "
                                 f"LEFT JOIN reference_loot_template r ON r.Entry = l.Reference "
                                 f"WHERE l.Reference <> 0 AND r.Entry IS NULL")
    return out


def check_vendor_missing_items(conn):
    if not table_exists(conn, "npc_vendor"):
        return []
    with conn.cursor() as cur:
        return _ids(cur, "SELECT DISTINCT CONCAT(v.entry, ':', v.item) FROM npc_vendor v "
                         "LEFT JOIN item_template i ON i.entry = v.item WHERE v.item > 0 AND i.entry IS NULL")


def check_quest_rewards_missing_items(conn):
    cols = [c for c in QUEST_REWARD_COLS if c in table_columns(conn, "quest_template")]
    out = []
    with conn.cursor() as cur:
        for c in cols:
            out += _ids(cur, f"SELECT DISTINCT CONCAT(q.ID, ':{c}:', q.{c}) FROM quest_template q "
                             f"LEFT JOIN item_template i ON i.entry = q.{c} WHERE q.{c} > 0 AND i.entry IS NULL")
    return out


def check_backups_without_primary_key(conn):
    with conn.cursor() as cur:
        cur.execute("SELECT TABLE_NAME AS t FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA = DATABASE() "
                    "AND TABLE_NAME LIKE '%\\_backup\\_%'")
        names = [r["t"] for r in cur.fetchall()]
    return sorted(n for n in names if not has_primary_key(conn, n))


def check_recorded_clones_exist(conn):
    """State rows like 'cloned -> 900123' must point at an existing entry."""
    out = []
    for state, table in ((CREATURE_STATE_TABLE, "creature_template"), (ITEM_STATE_TABLE, "item_template")):
        if not table_exists(conn, state):
            continue
        with conn.cursor() as cur:
            cur.execute(f"SELECT entry_id, detail FROM `{state}` WHERE detail LIKE 'cloned -> %%'")
            rows = cur.fetchall()
            for r in rows:
                new_entry = int(r["detail"].split("->")[1].strip())
                cur.execute(f"SELECT 1 AS x FROM `{table}` WHERE entry = %s", (new_entry,))
                if not cur.fetchone():
                    out.append(f"{table}:{r['entry_id']}->{new_entry}")
    return out


CHECKS = [
    ("spawns_missing_template", "Creature spawns pointing at a creature_template that doesn't exist",
     check_spawns_missing_template),
    ("spawned_templates_without_model", "Spawned creature templates with no creature_template_model row "
                                        "(invisible in game)", check_spawned_templates_without_model),
    ("loot_missing_items", "Loot rows pointing at missing items or missing reference groups", check_loot_missing_items),
    ("vendor_missing_items", "Vendor rows pointing at missing items", check_vendor_missing_items),
    ("quest_rewards_missing_items", "Quest rewards pointing at missing items", check_quest_rewards_missing_items),
    ("backups_without_primary_key", "Backup tables without a primary key (made by the old executor - "
                                    "restore.py handles them, but keep it in mind)", check_backups_without_primary_key),
    ("recorded_clones_missing", "Clones recorded in the state tables that don't exist", check_recorded_clones_exist),
]


def run_checks(conn):
    return {key: check(conn) for key, _, check in CHECKS}


def idempotency_check(conn):
    """Runs brain.py's analysis in memory (writes nothing) and returns how
    many creatures/quests it would change again. After a full apply of the
    creature and quest plans, both should be 0."""
    import brain
    creature_plan = brain.analyze_creatures(conn)
    quest_plan = brain.analyze_quests(conn)
    return {
        "creatures_simple": len(creature_plan["simple"]),
        "creatures_cloned": len(creature_plan["cloned"]),
        "quests": len(quest_plan.get("quests", [])),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description="Read-only consistency checks on the world database.")
    parser.add_argument("--save-baseline", action="store_true",
                        help=f"Record the current problems as the baseline ({os.path.basename(BASELINE_PATH)})")
    parser.add_argument("--baseline", default=BASELINE_PATH, help="Baseline file to compare against / write")
    parser.add_argument("--idempotency", action="store_true",
                        help="Also check that a second brain.py run would find nothing left to change")
    scaler_log.add_arguments(parser)
    args = parser.parse_args(argv)
    scaler_log.setup_from_args(args)

    with get_connection() as conn:
        log.info("Running checks...")
        results = run_checks(conn)
        idem = idempotency_check(conn) if args.idempotency else None
        with conn.cursor() as cur:
            cur.execute("SELECT DATABASE() AS d")
            dbname = cur.fetchone()["d"]

    if args.save_baseline:
        with open(args.baseline, "w") as f:
            json.dump({"database": dbname, "results": results}, f, indent=1)
        log.info(f"Baseline saved to {args.baseline}:")
        for key, label, _ in CHECKS:
            log.info(f"  {len(results[key]):>6}  {label}")
        return 0

    baseline = None
    if os.path.exists(args.baseline):
        with open(args.baseline) as f:
            baseline = json.load(f)
        if baseline.get("database") != dbname:
            log.warning(f"Baseline was saved on database '{baseline.get('database')}', you are checking "
                        f"'{dbname}' - comparing anyway.")
    else:
        log.warning("No baseline found - every problem is reported, including ones that were already in "
                    "the data before the scaler ran. Run `python verify.py --save-baseline` on an "
                    "untouched database first.")

    new_problems = 0
    for key, label, _ in CHECKS:
        current = set(results[key])
        before = set(baseline["results"].get(key, [])) if baseline else set()
        new = sorted(current - before)
        fixed = sorted(before - current)
        status = "OK " if not new else "NEW"
        log.info(f"[{status}] {label}: {len(current)} total, {len(new)} new"
                 + (f", {len(fixed)} gone" if fixed else ""))
        for item in new[:15]:
            log.detail(f"        {item}")
        if len(new) > 15:
            log.detail(f"        ... and {len(new) - 15} more")
        new_problems += len(new)

    if idem is not None:
        leftover = sum(idem.values())
        status = "OK " if leftover == 0 else "NEW"
        log.info(f"[{status}] Second brain.py run would still change: {idem['creatures_simple']} creatures, "
                 f"{idem['creatures_cloned']} creature clones, {idem['quests']} quests "
                 f"(expected 0 after a full apply of creature and quest plans)")
        new_problems += leftover

    if new_problems:
        log.info(f"\n{new_problems} new problem(s) found.")
        return 1
    log.info("\nNo new problems.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
