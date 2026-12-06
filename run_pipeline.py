"""
RUN PIPELINE
============
Runs every planning step in order and stops at the first failure. It never
writes to the world database: the last step is an executor DRY RUN that
exports the SQL it would run, so you can review it.

    python run_pipeline.py                  # brain -> items -> spells -> report -> dry run
    python run_pipeline.py --skip-spells    # e.g. when Spell.csv isn't in place yet
    python run_pipeline.py --include-clones # include creature/item clones in the dry run

Then review plans/report.md and plans/pipeline_changes.sql, and apply with:

    python executor.py --apply   (same --skip-*/--include-clones flags as here)
"""
import argparse
import os
import subprocess
import sys
import time

from config import SCRIPT_DIR, PLAN_DIR
import scaler_log

log = scaler_log.get("pipeline")

EXPORT_PATH = os.path.join(PLAN_DIR, "pipeline_changes.sql")


def build_steps(args, verbosity_flags):
    steps = [("brain", ["brain.py"])]
    if not args.skip_items:
        steps.append(("item_scaler", ["item_scaler.py"]))
    if not args.skip_spells:
        steps.append(("spell_nerf", ["spell_nerf.py"]))
    steps.append(("report", ["report.py"] + verbosity_flags))
    dry = ["executor.py", "--export-sql", EXPORT_PATH] + verbosity_flags
    if args.include_clones:
        dry.append("--include-clones")
    if args.skip_items:
        dry.append("--skip-items")
    if args.skip_spells:
        dry.append("--skip-spells")
    steps.append(("executor (dry run)", dry))
    return steps


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run all planning steps and a dry run. Writes nothing to the DB.")
    parser.add_argument("--skip-items", action="store_true", help="Skip item_scaler.py (and items in the dry run)")
    parser.add_argument("--skip-spells", action="store_true", help="Skip spell_nerf.py (and spells in the dry run)")
    parser.add_argument("--include-clones", action="store_true", help="Include clones in the dry run")
    scaler_log.add_arguments(parser)
    args = parser.parse_args(argv)
    scaler_log.setup_from_args(args)
    verbosity_flags = (["-q"] if args.quiet else []) + (["-v"] if args.verbose else [])

    for name, cmd in build_steps(args, verbosity_flags):
        log.info(f"\n=== {name} ===")
        start = time.time()
        result = subprocess.run([sys.executable] + cmd, cwd=SCRIPT_DIR)
        if result.returncode != 0:
            log.error(f"Step '{name}' failed (exit code {result.returncode}) - stopping. Nothing was applied.")
            return result.returncode
        log.info(f"--- {name} done in {time.time() - start:.0f}s")

    log.info(f"\nAll steps done. Nothing was written to the database. Review:\n"
             f"  {os.path.join(PLAN_DIR, 'report.md')}\n  {EXPORT_PATH}\n"
             f"then apply with: python executor.py --apply")
    return 0


if __name__ == "__main__":
    sys.exit(main())
