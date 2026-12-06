"""Integration tests: executor.py and restore.py against a real MySQL/MariaDB.

Skipped unless LEVEL_SCALER_TEST_DB=1. Each test builds a tiny throwaway
database (LEVEL_SCALER_TEST_DB_NAME, default `level_scaler_pytest`) from
scratch and drops it afterwards. Your acore_world is never touched.

    LEVEL_SCALER_TEST_DB=1 python -m pytest tests/test_integration_db.py
"""
import json
import os

import pymysql
import pytest

import config
import db
import executor
import restore

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(os.environ.get("LEVEL_SCALER_TEST_DB") != "1",
                       reason="set LEVEL_SCALER_TEST_DB=1 to run tests against a MySQL/MariaDB server"),
]

TEST_DB = os.environ.get("LEVEL_SCALER_TEST_DB_NAME", "level_scaler_pytest")

SCHEMA = [
    """CREATE TABLE creature_template (
        entry INT UNSIGNED NOT NULL PRIMARY KEY, name VARCHAR(100) NOT NULL DEFAULT '',
        minlevel TINYINT UNSIGNED NOT NULL DEFAULT 1, maxlevel TINYINT UNSIGNED NOT NULL DEFAULT 1,
        type TINYINT UNSIGNED NOT NULL DEFAULT 0, KEY idx_name (name)) ENGINE=InnoDB""",
    """CREATE TABLE creature (
        guid INT UNSIGNED NOT NULL PRIMARY KEY, id1 INT UNSIGNED NOT NULL DEFAULT 0,
        map SMALLINT UNSIGNED NOT NULL DEFAULT 0, KEY idx_id (id1)) ENGINE=InnoDB""",
    """CREATE TABLE quest_template (
        ID INT UNSIGNED NOT NULL PRIMARY KEY, QuestLevel SMALLINT NOT NULL DEFAULT 1,
        MinLevel TINYINT UNSIGNED NOT NULL DEFAULT 0, RewardMoney INT NOT NULL DEFAULT 0,
        LogTitle TEXT) ENGINE=InnoDB""",
    """CREATE TABLE item_template (
        entry INT UNSIGNED NOT NULL PRIMARY KEY, name VARCHAR(100) NOT NULL DEFAULT '',
        ItemLevel SMALLINT UNSIGNED NOT NULL DEFAULT 0, RequiredLevel TINYINT UNSIGNED NOT NULL DEFAULT 0,
        stat_value1 INT NOT NULL DEFAULT 0) ENGINE=InnoDB""",
    """CREATE TABLE spell_dbc (
        ID INT UNSIGNED NOT NULL PRIMARY KEY, EffectBasePoints_1 INT NOT NULL DEFAULT 0,
        EffectDieSides_1 INT NOT NULL DEFAULT 0, EffectRealPointsPerLevel_1 FLOAT NOT NULL) ENGINE=InnoDB""",
]

ROWS = [
    "INSERT INTO creature_template VALUES (1, 'Fel Orc', 60, 61, 7), (2, 'Shared Wolf', 62, 62, 1)",
    "INSERT INTO creature VALUES (100, 1, 530), (200, 2, 530), (201, 2, 0)",
    "INSERT INTO quest_template VALUES (10, 62, 58, 5000, 'Kill Orcs')",
    "INSERT INTO item_template VALUES (500, 'Orc Axe', 100, 60, 20)",
    "INSERT INTO spell_dbc VALUES (9000, 1, 1, 0)",
]


def _connect(database=None, dict_cursor=True):
    return pymysql.connect(host=config.DB_HOST, port=config.DB_PORT, user=config.DB_USER,
                           password=config.DB_PASSWORD, database=database, autocommit=True,
                           cursorclass=pymysql.cursors.DictCursor if dict_cursor else pymysql.cursors.Cursor)


def q(sql, params=None):
    conn = _connect(TEST_DB)
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()
    finally:
        conn.close()


def tables():
    return {r["TABLE_NAME"] for r in q("SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA = %s",
                                       (TEST_DB,))}


@pytest.fixture
def testdb(monkeypatch, tmp_path):
    root = _connect()
    with root.cursor() as cur:
        cur.execute(f"DROP DATABASE IF EXISTS `{TEST_DB}`")
        cur.execute(f"CREATE DATABASE `{TEST_DB}`")
        cur.execute(f"USE `{TEST_DB}`")
        for stmt in SCHEMA + ROWS:
            cur.execute(stmt)
    monkeypatch.setattr(db, "DB_NAME", TEST_DB)
    monkeypatch.setattr(executor, "PLAN_DIR", str(tmp_path))
    yield tmp_path
    with root.cursor() as cur:
        cur.execute(f"DROP DATABASE IF EXISTS `{TEST_DB}`")
    root.close()


def write_plans(plan_dir, with_clone=False):
    """Hand-built plans equivalent to what brain.py/item_scaler.py/spell_nerf.py
    would produce for the tiny test DB, with real meta blocks."""
    with db.get_connection() as conn:
        creature_meta = db.plan_meta(conn, "creature_plan")
        quest_meta = db.plan_meta(conn, "quest_plan")
        based = {"creature_plan": creature_meta["created_at"], "quest_plan": quest_meta["created_at"]}
        item_meta = db.plan_meta(conn, "item_plan", based_on=based)
        spell_meta = db.plan_meta(conn, "spell_plan", based_on={"creature_plan": creature_meta["created_at"]})
    creature_plan = {
        "simple": [{"entry": 1, "name": "Fel Orc", "map": 530, "old_minlevel": 60, "old_maxlevel": 61,
                    "new_minlevel": 50, "new_maxlevel": 51}],
        "cloned": [{"entry": 2, "name": "Shared Wolf", "map": 530, "old_minlevel": 62, "old_maxlevel": 62,
                    "new_minlevel": 52, "new_maxlevel": 52, "new_entry": 900002,
                    "also_spawns_in_maps": [0], "spawn_guids_to_repoint": [200]}] if with_clone else [],
        "columns": {"creature_template": {"entry": "entry", "name": "name", "minlevel": "minlevel",
                                          "maxlevel": "maxlevel", "type": "type"},
                    "creature": {"id": "id1", "map": "map", "guid": "guid"}},
        "meta": creature_meta,
    }
    quest_plan = {
        "quests": [{"quest_id": 10, "title": "Kill Orcs", "old_level": 62, "new_level": 52, "old_minlevel": 58,
                    "new_minlevel": 48, "old_reward_money": 5000, "new_reward_money": 2500}],
        "columns": {"quest_template": {"id": "ID", "level": "QuestLevel", "minlevel": "MinLevel",
                                       "money": "RewardMoney", "title": "LogTitle"}},
        "meta": quest_meta,
    }
    item_plan = {
        "simple": [{"entry": 500, "name": "Orc Axe", "resolved": True, "old_item_level": 100,
                    "new_item_level": 55, "old_required_level": 60, "new_required_level": 50,
                    "write_required_level": True, "new_stat_values": {"stat_value1": 10}}],
        "cloned": [],
        "columns": {"entry": "entry", "itemlevel": "ItemLevel", "reqlevel": "RequiredLevel",
                    "armor": None, "dmgmin": None, "dmgmax": None},
        "meta": item_meta,
    }
    spell_plan = {
        "spells": [{"spell_id": 9000, "name": "Fel Bolt", "effect_changes": [
            {"slot": 1, "kind": "damage", "old_magnitude": 2, "new_magnitude": 1}],
            "new_row": {"ID": 9000, "EffectBasePoints_1": 0, "EffectDieSides_1": 1,
                        "EffectRealPointsPerLevel_1": 0.0}}],
        "meta": spell_meta,
    }
    for name, plan in (("creature_plan", creature_plan), ("quest_plan", quest_plan),
                       ("item_plan", item_plan), ("spell_plan", spell_plan)):
        with open(os.path.join(plan_dir, f"{name}.json"), "w") as f:
            json.dump(plan, f)


def snapshot():
    return {
        "creature_template": q("SELECT * FROM creature_template ORDER BY entry"),
        "creature": q("SELECT * FROM creature ORDER BY guid"),
        "quest_template": q("SELECT * FROM quest_template ORDER BY ID"),
        "item_template": q("SELECT * FROM item_template ORDER BY entry"),
        "spell_dbc": q("SELECT * FROM spell_dbc ORDER BY ID"),
    }


def apply(*extra):
    return executor.main(["--apply", "--yes", "--no-export-sql", "-q", *extra])


def backups():
    return sorted(t for t in tables() if "_backup_" in t)


# ---------------------------------------------------------------------------


def test_apply_changes_rows_records_state_and_backs_up_with_keys(testdb):
    write_plans(testdb)
    assert apply() == 0
    assert q("SELECT minlevel, maxlevel FROM creature_template WHERE entry = 1") == [{"minlevel": 50, "maxlevel": 51}]
    assert q("SELECT QuestLevel, MinLevel, RewardMoney FROM quest_template")[0] == \
        {"QuestLevel": 52, "MinLevel": 48, "RewardMoney": 2500}
    assert q("SELECT ItemLevel, RequiredLevel, stat_value1 FROM item_template")[0] == \
        {"ItemLevel": 55, "RequiredLevel": 50, "stat_value1": 10}
    assert q("SELECT EffectBasePoints_1 FROM spell_dbc WHERE ID = 9000")[0]["EffectBasePoints_1"] == 0
    assert q("SELECT entry_id FROM level_scaler_creature_state") == [{"entry_id": 1}]
    names = backups()
    assert len(names) == 4  # creature_template, quest_template, item_template, spell_dbc
    with db.get_connection() as conn:
        for name in names:
            assert db.has_primary_key(conn, name), name


def test_failure_mid_run_rolls_back_every_data_change(testdb, monkeypatch):
    write_plans(testdb)
    before = snapshot()

    def boom(*args, **kwargs):
        raise RuntimeError("simulated failure after creatures and quests were updated")

    monkeypatch.setattr(executor, "apply_item_plan", boom)
    with pytest.raises(RuntimeError, match="simulated failure"):
        apply()
    assert snapshot() == before
    assert q("SELECT COUNT(*) AS n FROM level_scaler_creature_state")[0]["n"] == 0
    assert q("SELECT COUNT(*) AS n FROM level_scaler_quest_state")[0]["n"] == 0


def test_stale_plan_is_refused_before_anything_is_written(testdb):
    write_plans(testdb)
    q("UPDATE creature_template SET minlevel = 59 WHERE entry = 1")  # someone edits the DB after planning
    before = snapshot()
    assert apply() == 2
    assert snapshot() == before
    assert backups() == []


def test_applying_the_same_plan_twice_is_refused(testdb):
    write_plans(testdb)
    assert apply() == 0
    after_first = snapshot()
    assert apply() == 2
    assert snapshot() == after_first


def test_plan_without_meta_is_refused(testdb):
    write_plans(testdb)
    path = os.path.join(testdb, "quest_plan.json")
    with open(path) as f:
        plan = json.load(f)
    del plan["meta"]
    with open(path, "w") as f:
        json.dump(plan, f)
    assert apply() == 2


def test_guarded_update_rolls_back_when_a_row_changes_after_preflight(testdb, monkeypatch):
    write_plans(testdb)
    before = snapshot()
    real_quest = executor.apply_quest_plan

    def change_then_apply(conn, *args, **kwargs):
        q("UPDATE item_template SET ItemLevel = 101 WHERE entry = 500")  # concurrent edit
        return real_quest(conn, *args, **kwargs)

    monkeypatch.setattr(executor, "apply_quest_plan", change_then_apply)
    with pytest.raises(executor.StalePlanError):
        apply()
    after = snapshot()
    after["item_template"][0]["ItemLevel"] = 100  # undo the simulated concurrent edit for comparison
    assert after == before


def test_skipping_a_plan_never_requires_its_file(testdb):
    write_plans(testdb)
    os.remove(os.path.join(testdb, "creature_plan.json"))
    os.remove(os.path.join(testdb, "quest_plan.json"))
    os.remove(os.path.join(testdb, "item_plan.json"))
    # spell_plan was based on the (now deleted) creature plan - no creature plan, nothing to compare against
    assert apply("--skip-creatures", "--skip-quests", "--skip-items") == 0
    assert q("SELECT EffectBasePoints_1 FROM spell_dbc WHERE ID = 9000")[0]["EffectBasePoints_1"] == 0


def test_clones_insert_repoint_and_back_up_creature(testdb):
    write_plans(testdb, with_clone=True)
    assert apply("--include-clones") == 0
    assert q("SELECT minlevel FROM creature_template WHERE entry = 900002") == [{"minlevel": 52}]
    assert q("SELECT id1 FROM creature WHERE guid IN (200, 201) ORDER BY guid") == [{"id1": 900002}, {"id1": 2}]
    assert any(b.startswith("creature_backup_") for b in backups())


def test_export_file_runs_by_hand_and_matches_apply(testdb):
    write_plans(testdb)
    out = os.path.join(testdb, "changes.sql")
    assert executor.main(["--export-sql", out, "-q"]) == 0
    assert backups() == []  # a dry run creates nothing
    with open(out, encoding="utf-8") as f:
        text = f.read()
    assert text.index("CREATE TABLE IF NOT EXISTS") < text.index("START TRANSACTION;")
    conn = _connect(TEST_DB)
    with conn.cursor() as cur:
        for line in text.splitlines():
            if line and not line.startswith("--"):
                cur.execute(line)
    conn.close()
    assert q("SELECT minlevel FROM creature_template WHERE entry = 1") == [{"minlevel": 50}]
    assert q("SELECT QuestLevel FROM quest_template")[0]["QuestLevel"] == 52


# ---------------------------------------------------------------------------
# restore
# ---------------------------------------------------------------------------

def test_restore_round_trip_keeps_keys_and_restores_spells(testdb):
    before = snapshot()
    write_plans(testdb)
    assert apply() == 0
    assert restore.main(["--apply", "--yes", "-q"]) == 0
    assert snapshot() == before
    with db.get_connection() as conn:
        for t in ("creature_template", "quest_template", "item_template", "spell_dbc"):
            assert db.has_primary_key(conn, t), t
    assert not any(t.startswith("level_scaler_") and t.endswith("_state") for t in tables())
    assert any("_pre_restore_" in t for t in tables())


def test_partial_restore_only_clears_its_own_state(testdb):
    write_plans(testdb)
    assert apply() == 0
    assert restore.main(["--apply", "--yes", "-q", "--only", "quest_template"]) == 0
    assert q("SELECT QuestLevel FROM quest_template")[0]["QuestLevel"] == 62
    remaining = tables()
    assert "level_scaler_quest_state" not in remaining
    assert {"level_scaler_creature_state", "level_scaler_item_state", "level_scaler_spell_nerf_state"} <= remaining
    assert q("SELECT minlevel FROM creature_template WHERE entry = 1") == [{"minlevel": 50}]  # untouched


def test_restore_refuses_creature_template_without_creature_after_clones(testdb):
    write_plans(testdb, with_clone=True)
    assert apply("--include-clones") == 0
    after = snapshot()
    assert restore.main(["--apply", "--yes", "-q", "--only", "creature_template"]) == 2
    assert snapshot() == after


def test_restore_from_an_old_style_backup_without_keys(testdb):
    """Backups made by the previous executor (CREATE TABLE ... AS SELECT) have
    no primary key. Restoring one must still give a keyed table back."""
    before = snapshot()
    q("CREATE TABLE creature_template_backup_20200101_000000 AS SELECT * FROM creature_template")
    q("UPDATE creature_template SET minlevel = 1")
    assert restore.main(["--apply", "--yes", "-q"]) == 0
    assert snapshot()["creature_template"] == before["creature_template"]
    with db.get_connection() as conn:
        assert db.has_primary_key(conn, "creature_template")
