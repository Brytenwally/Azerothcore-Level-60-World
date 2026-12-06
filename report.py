"""
REPORT
======
Read-only summary of what the current plans would do, written to
plans/report.md and printed to the console. Run it after brain.py (and
optionally item_scaler.py / spell_nerf.py):

    python report.py

Contents:
  - creature level bands per map (and per zone when the creature table has
    zoneId filled in): current levels vs the planned new levels;
  - counts per category from each plan file;
  - the main warnings worth reviewing before applying.
"""
import json
import os
import statistics
import sys
from collections import Counter, defaultdict

from config import PLAN_DIR, MAP_NAMES, LEVEL_SHIFT
from db import get_connection, table_columns
import scaler_log

log = scaler_log.get("report")

REPORT_PATH = os.path.join(PLAN_DIR, "report.md")

# Zone (AreaTable) ids for the open-world zones of Outland and Northrend, only
# used when creature.zoneId is populated (it often is all 0 in stock data).
ZONE_NAMES = {
    3483: "Hellfire Peninsula", 3521: "Zangarmarsh", 3519: "Terokkar Forest", 3518: "Nagrand",
    3522: "Blade's Edge Mountains", 3523: "Netherstorm", 3520: "Shadowmoon Valley", 3703: "Shattrath City",
    4080: "Isle of Quel'Danas", 3430: "Eversong Woods", 3433: "Ghostlands", 3524: "Azuremyst Isle",
    3525: "Bloodmyst Isle", 3487: "Silvermoon City", 3557: "The Exodar",
    3537: "Borean Tundra", 495: "Howling Fjord", 65: "Dragonblight", 394: "Grizzly Hills", 66: "Zul'Drak",
    3711: "Sholazar Basin", 67: "The Storm Peaks", 210: "Icecrown", 2817: "Crystalsong Forest",
    4197: "Wintergrasp", 4395: "Dalaran", 4742: "Hrothgar's Landing",
}


def load(name):
    path = os.path.join(PLAN_DIR, f"{name}.json")
    if not os.path.exists(path):
        return None
    with open(path) as f:
        return json.load(f)


def band(levels):
    if not levels:
        return "-"
    return f"{min(levels)}-{max(levels)} (median {statistics.median(levels):g})"


def creature_levels_by_area(conn, creature_plan):
    """Per (map, zone): current min-levels of every non-critter spawned entry,
    and the planned new min-levels of the entries the plan changes."""
    planned = {r["entry"]: r["new_minlevel"] for r in creature_plan.get("simple", []) + creature_plan.get("cloned", [])}
    ccols = table_columns(conn, "creature")
    id_col = "id1" if "id1" in ccols else "id"
    zone_col = "zoneId" if "zoneId" in ccols else None
    maps = tuple(MAP_NAMES)
    with conn.cursor() as cur:
        cur.execute(
            f"SELECT DISTINCT c.map AS map, {('c.' + zone_col) if zone_col else '0'} AS zone, "
            f"c.{id_col} AS entry, t.minlevel AS lvl FROM creature c "
            f"JOIN creature_template t ON t.entry = c.{id_col} "
            f"WHERE c.map IN ({','.join(str(m) for m in maps)}) AND t.type <> 8"
        )
        rows = cur.fetchall()
    zone_filled = sum(1 for r in rows if r["zone"]) > len(rows) / 2
    current, new = defaultdict(list), defaultdict(list)
    for r in rows:
        key = (r["map"], r["zone"] if zone_filled else 0)
        current[key].append(r["lvl"])
        new[key].append(planned.get(r["entry"], r["lvl"]))
    return current, new, zone_filled


def build_report(conn):
    creature_plan = load("creature_plan")
    if creature_plan is None:
        raise SystemExit(f"[ERROR] {PLAN_DIR}/creature_plan.json not found - run brain.py first.")
    quest_plan = load("quest_plan") or {}
    item_plan = load("item_plan")
    spell_plan = load("spell_plan")

    lines = ["# Level scaler report", ""]
    meta = creature_plan.get("meta", {})
    if meta:
        lines += [f"Plans made {meta.get('created_at')} against `{meta.get('db', {}).get('name')}`.", ""]

    # --- creature level bands ------------------------------------------------
    current, new, zone_filled = creature_levels_by_area(conn, creature_plan)
    lines += ["## Creature levels (spawned, non-critter entries)", ""]
    if not zone_filled:
        lines += ["`creature.zoneId` is mostly 0 in this database, so levels are grouped per map only. "
                  "Open-world maps include starting zones and other low-level areas that the scaler "
                  "leaves alone (below the level floor).", ""]
    lines += ["| Map | Zone | Entries | Now | Planned |", "|---|---|---|---|---|"]
    for key in sorted(current, key=lambda k: (LEVEL_SHIFT.get(k[0], 0), k[0], k[1])):
        map_id, zone = key
        zone_name = ZONE_NAMES.get(zone, str(zone)) if zone_filled else "(all)"
        lines.append(f"| {MAP_NAMES.get(map_id, map_id)} | {zone_name} | {len(current[key])} | "
                     f"{band(current[key])} | {band(new[key])} |")
    lines.append("")

    # --- counts -------------------------------------------------------------
    lines += ["## Planned changes", "", "| Plan | Category | Count |", "|---|---|---|"]
    for cat in ("simple", "cloned", "skipped_multi_target", "skipped_below_threshold"):
        lines.append(f"| creatures | {cat} | {len(creature_plan.get(cat, []))} |")
    lines.append(f"| quests | to change | {len(quest_plan.get('quests', []))} |")
    lines.append(f"| quests | skipped_below_threshold | {len(quest_plan.get('skipped_below_threshold', []))} |")
    if item_plan:
        for cat in ("simple", "cloned", "skipped_not_weapon_or_armor"):
            lines.append(f"| items | {cat} | {len(item_plan.get(cat, []))} |")
    else:
        lines.append("| items | (item_plan.json not found) | - |")
    if spell_plan:
        lines.append(f"| spells | to nerf | {len(spell_plan.get('spells', []))} |")
        lines.append(f"| spells | no spell data | {spell_plan.get('skipped_no_spell_data_count', 0)} |")
        lines.append(f"| spells | not damage/heal | {spell_plan.get('skipped_not_damage_or_heal_count', 0)} |")
    else:
        lines.append("| spells | (spell_plan.json not found) | - |")
    lines.append("")

    # --- warnings -----------------------------------------------------------
    warnings = []
    multi = creature_plan.get("skipped_multi_target", [])
    same_shift = [r for r in multi if len({LEVEL_SHIFT[m] for m in r["maps"] if m in LEVEL_SHIFT}) == 1]
    if multi:
        warnings.append(f"{len(multi)} creature entries skipped as 'ambiguous' (spawn in several target maps); "
                        f"{len(same_shift)} of them only use maps with the SAME shift and could be shifted "
                        f"safely (audit finding H2).")
    no_money_ref = [q for q in quest_plan.get("quests", []) if q.get("note")]
    if no_money_ref:
        warnings.append(f"{len(no_money_ref)} quests had no money curve reference (money left unchanged).")
    if item_plan:
        recs = item_plan.get("simple", []) + item_plan.get("cloned", [])
        sources = Counter(r.get("budget_source") for r in recs)
        low = sum(1 for r in recs if r.get("low_confidence"))
        if low:
            warnings.append(f"{low} of {len(recs)} items use a lower-confidence fallback. Budget sources: "
                            + ", ".join(f"{k}: {v}" for k, v in sources.most_common()) + ".")
        rand = sum(1 for r in recs if r.get("has_unhandled_random_bonus"))
        if rand:
            warnings.append(f"{rand} items keep an unscaled RandomProperty bonus.")
        if item_plan.get("cloned"):
            warnings.append(f"{len(item_plan['cloned'])} items are shared and would be CLONED - item cloning is "
                            f"incomplete (clones are not wired into loot/quests/vendors yet, audit finding C2).")
    if creature_plan.get("cloned"):
        warnings.append(f"{len(creature_plan['cloned'])} creatures would be CLONED - clones currently get no "
                        f"model rows and no scripts/text/vendor data (audit finding C3).")
    if spell_plan and spell_plan.get("skipped_no_spell_data_count"):
        warnings.append(f"{spell_plan['skipped_no_spell_data_count']} cast spells have no data in Spell.csv/"
                        f"spell_dbc and cannot be nerfed (is Spell.csv in place?).")
    lines += ["## Warnings to review", ""]
    lines += [f"- {w}" for w in warnings] or ["- none"]
    lines.append("")
    return "\n".join(lines)


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description="Summarise the current plans (read-only).")
    scaler_log.add_arguments(parser)
    args = parser.parse_args(argv)
    scaler_log.setup_from_args(args)

    with get_connection() as conn:
        text = build_report(conn)
    os.makedirs(PLAN_DIR, exist_ok=True)
    with open(REPORT_PATH, "w", encoding="utf-8") as f:
        f.write(text)
    log.info(text)
    log.info(f"Report written to {REPORT_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
