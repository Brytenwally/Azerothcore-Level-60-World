"""Unit tests for the pure (no database) functions."""
import os

import pytest

import blizzlike_brain
import boss_script_parser as bsp
import brain
import config
import spell_lookup
import spell_nerf_math as snm

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")


# ---------------------------------------------------------------------------
# config
# ---------------------------------------------------------------------------

def test_local_paths_are_script_relative():
    for path in (config.PLAN_DIR, config.SPELL_CSV_PATH, config.BRAIN_PKL_PATH,
                 config.HP_VALUES_PATH, config.BOSS_SCRIPTS_DIR):
        assert os.path.isabs(path)
        assert os.path.dirname(path) == config.SCRIPT_DIR


def test_every_modified_table_has_a_state_table():
    assert set(config.STATE_TABLE_FOR) == {"creature_template", "quest_template", "item_template", "spell_dbc"}


# ---------------------------------------------------------------------------
# brain.py helpers
# ---------------------------------------------------------------------------

def test_clamp_level_shifts_and_floors():
    assert brain.clamp_level(70, -10) == 60
    assert brain.clamp_level(5, -10) == 1
    assert brain.clamp_level(5, -10, floor=3) == 3


def test_curve_lookup_exact_interpolated_and_clamped():
    curve = {10: 100.0, 20: 200.0}
    assert brain.curve_lookup(curve, 10) == 100.0
    assert brain.curve_lookup(curve, 15) == pytest.approx(150.0)
    assert brain.curve_lookup(curve, 5) == 100.0
    assert brain.curve_lookup(curve, 99) == 200.0
    assert brain.curve_lookup({}, 10) is None


# ---------------------------------------------------------------------------
# spell_nerf_math
# ---------------------------------------------------------------------------

HP = [{"level": 50, "hp": 4000.0}, {"level": 60, "hp": 6000.0}, {"level": 70, "hp": 16000.0}]


def test_interpolate_hp():
    assert snm.interpolate_hp(HP, 55) == pytest.approx(5000.0)
    assert snm.interpolate_hp(HP, 40) == 4000.0
    assert snm.interpolate_hp(HP, 90) == 16000.0
    assert snm.interpolate_hp([], 60) is None


def test_safe_float_handles_decimal_commas():
    assert snm._safe_float("2,5") == 2.5
    assert snm._safe_float("1.25") == 1.25
    assert snm._safe_float("") == 0.0
    assert snm._safe_float("abc", default=-1.0) == -1.0
    assert snm._safe_float(None, default=3.0) == 3.0


def test_classify_spell_effects():
    row = {
        "Effect_1": snm.SPELL_EFFECT_SCHOOL_DAMAGE, "EffectBasePoints_1": 99,
        "Effect_2": snm.SPELL_EFFECT_APPLY_AURA, "EffectAura_2": snm.SPELL_AURA_PERIODIC_HEAL,
        "EffectBasePoints_2": 9,
        "Effect_3": snm.SPELL_EFFECT_APPLY_AURA, "EffectAura_3": 29, "EffectBasePoints_3": 4,  # a buff
    }
    assert snm.classify_spell_effects(row) == [(1, "damage", 100), (2, "heal", 10)]


def test_nerf_damage_keeps_share_of_player_hp():
    # 1600 damage vs a 16000 HP level-70 player = 10%; 10% of a level-60 player = 600
    assert snm.nerf_damage_magnitude(1600, 70, 60, HP) == 600


def test_nerf_heal_uses_mob_hp_ratio():
    assert snm.nerf_heal_magnitude(1000, old_mob_hp=8000, new_mob_hp=4000) == 500
    assert snm.nerf_heal_magnitude(1000, old_mob_hp=0, new_mob_hp=4000) == 1000


def test_load_hp_curve_from_the_repo_spreadsheet():
    pytest.importorskip("odf", reason="odfpy not installed")
    curve = snm.load_hp_curve(config.HP_VALUES_PATH)
    assert curve[0] == {"level": 48, "hp": 3829.0}
    assert curve[-1]["level"] == 80
    assert len(curve) == 33  # leveling block only, stops before the endgame tables


# ---------------------------------------------------------------------------
# spell_lookup
# ---------------------------------------------------------------------------

def _aura(k, aura, base, misc=0):
    return {f"Effect_{k}": spell_lookup.SPELL_EFFECT_APPLY_AURA, f"EffectAura_{k}": aura,
            f"EffectBasePoints_{k}": base, f"EffectMiscValue_{k}": misc}


def test_classify_item_spell_stats():
    conv, unhandled = spell_lookup.classify_spell_stats(_aura(1, spell_lookup.SPELL_AURA_MOD_ATTACK_POWER, 37))
    assert conv == [(spell_lookup.ITEM_MOD_ATTACK_POWER, 38)] and unhandled == []

    conv, _ = spell_lookup.classify_spell_stats(_aura(1, spell_lookup.SPELL_AURA_MOD_STAT, 4, misc=-1))
    assert sorted(m for m, _ in conv) == sorted(spell_lookup.ALL_STATS_ITEM_MODS)

    conv, unhandled = spell_lookup.classify_spell_stats(
        _aura(1, spell_lookup.SPELL_AURA_MOD_DAMAGE_DONE, 9, misc=spell_lookup.SPELL_SCHOOL_MASK_PHYSICAL))
    assert conv == [] and len(unhandled) == 1


@pytest.mark.xfail(strict=True, reason="audit M5: '+damage and healing' spells (auras 13 + 135 with the "
                                       "same value) are converted to Spell Power twice")
def test_damage_and_healing_spell_converts_to_spell_power_once():
    row = {**_aura(1, spell_lookup.SPELL_AURA_MOD_DAMAGE_DONE, 19, misc=126),
           **_aura(2, spell_lookup.SPELL_AURA_MOD_HEALING_DONE, 19, misc=126)}
    conv, _ = spell_lookup.classify_spell_stats(row)
    assert conv == [(spell_lookup.ITEM_MOD_SPELL_POWER, 20)]


def test_build_nerfed_spell_row_scales_dice_and_per_level():
    base = {"ID": 1, "EffectBasePoints_1": 999, "EffectDieSides_1": 1001, "EffectRealPointsPerLevel_1": "2,0"}
    row = spell_lookup.build_nerfed_spell_row(base, [(1, 1000, 500)])
    assert row["EffectBasePoints_1"] == 499
    assert row["EffectDieSides_1"] == 500  # round(1001 * 0.5)
    assert row["EffectRealPointsPerLevel_1"] == pytest.approx(1.0)
    assert base["EffectBasePoints_1"] == 999  # input not mutated


def test_spell_dbc_sql_builders_have_matching_params():
    stmt, params = spell_lookup.spell_dbc_upsert_sql({"ID": 5, "A": 1, "B": 2}, ["ID", "A", "B"])
    assert stmt.count("%s") == len(params) == 3
    assert "`ID` = VALUES" not in stmt
    stmt, params = spell_lookup.spell_dbc_targeted_update_sql(5, [(1, 100, 50), (2, 10, 5)])
    assert stmt.count("%s") == len(params) == 7
    assert params[-1] == 5


def test_normalize_spell_dbc_value_types():
    assert spell_lookup._normalize_spell_dbc_value("Speed", "1,5") == 1.5
    assert spell_lookup._normalize_spell_dbc_value("EffectBasePoints_1", "12") == 12
    assert spell_lookup._normalize_spell_dbc_value("Name_Lang_enUS", "Fireball") == "Fireball"


# ---------------------------------------------------------------------------
# blizzlike_brain
# ---------------------------------------------------------------------------

def test_brain_interpolation_and_fallbacks():
    nodes = [{"itemlevel": 50, "avg_budget": 20.0}, {"itemlevel": 100, "avg_budget": 60.0}]
    assert blizzlike_brain._interpolate(nodes, 75, "avg_budget") == pytest.approx(40.0)
    assert blizzlike_brain._interpolate(nodes, 10, "avg_budget") == 20.0

    brain_data = {"slot_budget_curves": {}, "global_budget_curves": {(5, 2): nodes}}
    assert blizzlike_brain.get_budget(brain_data, 4, 1, 5, 2, 100) == (60.0, "global_budget_curve")
    assert blizzlike_brain.get_budget(brain_data, 4, 1, 7, 2, 100) == (None, None)
    assert blizzlike_brain.get_budget(None, 4, 1, 5, 2, 100) == (None, None)


def test_stat_costs_and_weighted_total():
    brain_data = {"ilvl_brackets": [(0, 60), (60, 300)], "bracket_stat_costs": {0: {7: 0.5}, 1: {7: 0.7}}}
    assert blizzlike_brain.get_stat_cost(brain_data, 7, 30) == 0.5
    assert blizzlike_brain.get_stat_cost(brain_data, 7, 100) == 0.7
    assert blizzlike_brain.get_stat_cost(brain_data, 3, 100) == 1.0
    assert blizzlike_brain.get_stat_cost(None, 7, 100) == 1.0

    ic = {"stat_types": ["t1", "t2"], "stat_values": ["v1", "v2"]}
    row = {"t1": 7, "v1": 10, "t2": 3, "v2": 4}
    assert blizzlike_brain.weighted_stat_total(None, row, ic, 100) == 14
    assert blizzlike_brain.weighted_stat_total(brain_data, row, ic, 100) == pytest.approx(11.0)


# ---------------------------------------------------------------------------
# boss_script_parser
# ---------------------------------------------------------------------------

def test_parse_modern_boss_script():
    p = bsp.parse_cpp_file(os.path.join(FIXTURES, "boss_example.cpp"))
    assert p["script_name"] == "boss_example"
    assert p["spell_ids"] == [30686, 30707]  # the commented-out 99999 is ignored
    assert p["has_inline_numeric_casts"] is False


def test_flags_script_with_only_inline_casts():
    p = bsp.parse_cpp_file(os.path.join(FIXTURES, "npc_inline_only.cpp"))
    assert p["spell_ids"] == []
    assert p["has_inline_numeric_casts"] is True


@pytest.mark.xfail(strict=True, reason="audit H13: NPC_ constants inside a Spells enum are read as spell IDs")
def test_npc_constants_are_not_spells():
    p = bsp.parse_cpp_file(os.path.join(FIXTURES, "boss_mixed_enum.cpp"))
    assert p["spell_ids"] == [42708]


def test_parse_folder_missing_is_empty(tmp_path):
    assert bsp.parse_cpp_folder(str(tmp_path / "nope")) == []
