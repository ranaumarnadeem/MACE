"""The PicoRV32 instruction tests that mutation_pico_isa.py left out, run on a single tile.

Eight tests fail or time out on the unmutated 2x2 mesh. Every tile runs the same program there, and the atomic tests
keep their operand in one word that all tiles share. This script builds the unmutated core as a 1x1 mesh and runs the
eight, after addi.S as a control, to see which of them need a single core.

Run, in WSL, from the repo root:
    MAKEFLAGS=-j1 python scripts/reframe/pico_left_out.py --piton-root ~/runs/mace/openpiton-val
"""

from __future__ import annotations

import argparse
import csv
import dataclasses
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from mutation_pico import CORE, MUTANTS, OUT, REPO, TEMPLATE, read_core
from mutation_pico_isa import ISA_SET, rows_of
from tile_sweep import transcript

RESULTS = OUT / "mutation_pico_left_out.csv"
FIELDS = ["utc", "commit", "program", "verdict_2x2", "verdict_1x1", "sim_time", "build_s", "run_s", "good_tiles",
          "timeout_slots", "bad_slots", "fail_reason"]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--piton-root", required=True)
    root = str(Path(ap.parse_args().piton_root).expanduser().resolve())

    import ray

    from mace.baselines.expert import expert_task
    from mace.eval.runner import clear_build_cache
    from mace.eval.source_faults import restore
    from mace.eval.suite import load_suite
    from mace.integrator import close_nodes, integrate_parallel, open_nodes
    from mace.spec import LoopOptions

    restore(root)
    if rows_of(MUTANTS)[0]["core_sha256"] != read_core(root)[2]:
        raise SystemExit(f"{CORE} in {root} is not the unmutated core")
    before = json.loads(ISA_SET.read_text())["unmutated"]
    programs = ["addi.S", *(p for p, v in before.items() if v != "pass")]
    task = next(t for t in load_suite(str(REPO / "examples" / "eval" / "tasks.yaml")) if t.id == TEMPLATE)
    design = expert_task(config_rtl=task.expert_config_rtl or None)
    commit = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"], capture_output=True,
                            text=True).stdout.strip()
    ray.init(address="local", resources={"openpiton": 1}, include_dashboard=False)
    clear_build_cache(root)
    nodes = open_nodes((root,))
    rows = []
    try:
        for program in programs:
            spec = dataclasses.replace(task.spec(), openpiton_tests=False, target_mesh=(1, 1), workloads=(program,), workload_args=())
            r = integrate_parallel((root,), spec, (design,), None, nodes=nodes, options=LoopOptions(task_prompts=False))[0]
            if not r.build.success:
                raise SystemExit("the 1x1 design does not build")
            ran = r.runs[0]
            seen = transcript(ran.run_dir, ran.sim_log_tail)
            rows.append({"utc": datetime.now(timezone.utc).strftime("%F %T"), "commit": commit, "program": program,
                         "verdict_2x2": before.get(program, "pass"), "verdict_1x1": ran.verdict or "none",
                         "sim_time": ran.sim_time, "build_s": round(r.build.wall_time_s, 1),
                         "run_s": round(ran.wall_time_s, 1), "good_tiles": seen["good_tiles"],
                         "timeout_slots": seen["timeout_slots"], "bad_slots": seen["bad_slots"],
                         "fail_reason": seen["fail_reason"]})
            print(rows[-1], flush=True)
    finally:
        close_nodes(nodes)
        restore(root)
        clear_build_cache(root)
        ray.shutdown()
    with open(RESULTS, "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    return 0


if __name__ == "__main__":
    sys.exit(main())
