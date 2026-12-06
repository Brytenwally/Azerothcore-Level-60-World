"""run_pipeline.py: step order and flag forwarding (no DB, nothing is run)."""
import argparse

import run_pipeline


def steps(**kw):
    args = argparse.Namespace(**{"skip_items": False, "skip_spells": False, "include_clones": False, **kw})
    return run_pipeline.build_steps(args, [])


def test_default_order_ends_with_dry_run():
    s = steps()
    assert [n for n, _ in s] == ["brain", "item_scaler", "spell_nerf", "report", "executor (dry run)"]
    dry = s[-1][1]
    assert "--apply" not in dry and "--export-sql" in dry


def test_skip_flags_drop_steps_and_reach_the_dry_run():
    s = steps(skip_items=True, skip_spells=True, include_clones=True)
    names = [n for n, _ in s]
    assert "item_scaler" not in names and "spell_nerf" not in names
    dry = s[-1][1]
    assert {"--skip-items", "--skip-spells", "--include-clones"} <= set(dry)
    assert "--apply" not in dry
