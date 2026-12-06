"""Unit tests for executor.py / restore.py logic that doesn't need a database."""
import pymysql.converters
import pytest

import executor
import restore


class FakeConn:
    def escape(self, value):
        return pymysql.converters.escape_item(value, "utf8mb4")


# ---------------------------------------------------------------------------
# SQLWriter
# ---------------------------------------------------------------------------

def test_sql_writer_puts_table_creation_before_the_transaction():
    w = executor.SQLWriter(FakeConn(), "unused.sql")
    w.statement("UPDATE t SET a = %s WHERE id = %s", (5, 1))
    w.mark_processed("state_t", 1, "x")          # declares the state table lazily
    w.ddl("CREATE TABLE b LIKE t")
    text = w.text()
    start = text.index("START TRANSACTION;")
    assert text.index("CREATE TABLE IF NOT EXISTS `state_t`") < start
    assert text.index("CREATE TABLE b LIKE t;") < start
    assert text.index("UPDATE t SET a = 5 WHERE id = 1;") > start
    assert text.rstrip().endswith("COMMIT;")
    assert text.count("CREATE TABLE IF NOT EXISTS `state_t`") == 1


def test_sql_writer_render_escapes_and_checks_param_count():
    w = executor.SQLWriter(FakeConn(), "unused.sql")
    assert w.render("SELECT %s, %s", ("it's", None)) == "SELECT 'it\\'s', NULL"
    with pytest.raises(ValueError):
        w.render("SELECT %s", (1, 2))


# ---------------------------------------------------------------------------
# plan helpers
# ---------------------------------------------------------------------------

def test_plan_has_work():
    assert not executor.plan_has_work("creature_plan", {}, False)
    assert not executor.plan_has_work("creature_plan", {"simple": [], "cloned": [1]}, False)
    assert executor.plan_has_work("creature_plan", {"simple": [], "cloned": [1]}, True)
    assert executor.plan_has_work("quest_plan", {"quests": [1]}, False)
    assert executor.plan_has_work("spell_plan", {"spells": [1]}, False)


def test_tables_to_back_up():
    plans = {"creature_plan": {"simple": [1], "cloned": [1]}, "quest_plan": {"quests": []},
             "item_plan": {"simple": [1]}, "spell_plan": {}}
    assert executor.tables_to_back_up(plans, False) == ["creature_template", "item_template"]
    assert executor.tables_to_back_up(plans, True) == ["creature_template", "creature", "item_template"]


def _meta(counts, created="2026-01-01T00:00:00", based_on=None, name="acore_world"):
    return {"created_at": created, "db": {"name": name}, "row_counts": counts, "based_on": based_on or {}}


COUNTS = {"creature_template": 10, "creature": 20, "quest_template": 30, "item_template": 40, "spell_dbc": 5}


@pytest.fixture
def live_counts(monkeypatch):
    counts = dict(COUNTS)
    monkeypatch.setattr(executor, "table_row_counts", lambda conn: counts)
    monkeypatch.setattr(executor.db, "DB_NAME", "acore_world")
    return counts


def test_fingerprints_ok(live_counts):
    plans = {"creature_plan": {"simple": [1], "meta": _meta(COUNTS)},
             "quest_plan": {"quests": [1], "meta": _meta(COUNTS)},
             "item_plan": {"simple": [1], "meta": _meta(COUNTS, based_on={
                 "creature_plan": "2026-01-01T00:00:00", "quest_plan": "2026-01-01T00:00:00"})}}
    assert executor.check_fingerprints(None, plans, False) == []


def test_fingerprints_catch_missing_meta_other_db_and_changed_counts(live_counts):
    live_counts["quest_template"] = 31
    plans = {"creature_plan": {"simple": [1]},
             "quest_plan": {"quests": [1], "meta": _meta(COUNTS)},
             "spell_plan": {"spells": [1], "meta": _meta(COUNTS, name="other_db")}}
    problems = " | ".join(executor.check_fingerprints(None, plans, False))
    assert "creature_plan.json has no 'meta'" in problems
    assert "`quest_template` had 30 rows" in problems
    assert "made against database 'other_db'" in problems


def test_fingerprints_only_check_tables_the_plan_writes(live_counts):
    live_counts["item_template"] = 999  # items changed, but we only apply spells
    plans = {"spell_plan": {"spells": [1], "meta": _meta(COUNTS)}}
    assert executor.check_fingerprints(None, plans, False) == []


def test_fingerprints_catch_item_plan_built_from_another_creature_plan(live_counts):
    plans = {"creature_plan": {"simple": [1], "meta": _meta(COUNTS, created="B")},
             "item_plan": {"simple": [1], "meta": _meta(COUNTS, based_on={"creature_plan": "A"})}}
    problems = executor.check_fingerprints(None, plans, False)
    assert any("different creature_plan.json" in p for p in problems)


def test_skipped_plans_are_not_checked(live_counts):
    plans = {"creature_plan": {}, "quest_plan": {"quests": []}}
    assert executor.check_fingerprints(None, plans, False) == []


# ---------------------------------------------------------------------------
# restore planning
# ---------------------------------------------------------------------------

BACKUPS = {
    "creature_template": [("20260101_000000", "creature_template_backup_20260101_000000"),
                          ("20260202_000000", "creature_template_backup_20260202_000000")],
    "creature": [("20260202_000000", "creature_backup_20260202_000000")],
    "spell_dbc": [("20260101_000000", "spell_dbc_backup_20260101_000000")],
}


def test_build_plan_uses_earliest_or_requested_backup():
    plan, errors = restore.build_plan(BACKUPS)
    assert errors == []
    assert ("creature_template", "creature_template_backup_20260101_000000", "20260101_000000") in plan
    plan, errors = restore.build_plan(BACKUPS, only={"creature_template"},
                                      to_overrides={"creature_template": "20260202_000000"})
    assert plan == [("creature_template", "creature_template_backup_20260202_000000", "20260202_000000")]
    _, errors = restore.build_plan(BACKUPS, to_overrides={"spell_dbc": "19990101_000000"})
    assert errors and "19990101_000000" in errors[0]


def test_linked_tables_must_be_restored_together():
    plan = [("creature_template", "creature_template_backup_20260202_000000", "20260202_000000")]
    assert restore.check_linked_tables(plan, BACKUPS)
    plan_earliest = [("creature_template", "creature_template_backup_20260101_000000", "20260101_000000")]
    assert restore.check_linked_tables(plan_earliest, BACKUPS) == []  # no creature backup from that run


def test_only_the_restored_tables_state_is_cleared():
    plan = [("quest_template", "b", "t"), ("spell_dbc", "b", "t"), ("creature", "b", "t")]
    assert restore.state_tables_to_clear(plan) == ["level_scaler_quest_state", "level_scaler_spell_nerf_state"]
