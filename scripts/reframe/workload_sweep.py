"""Two more cache workloads, and the stale-line test, over the co-design task's 106 feasible designs.

The 106 designs are the rows of results/reframe/codesign/sweep.csv that keep Ariane's way rule and the area budget. They
split on the set rule: an L1D with more sets than the L1.5 can keep a line that the L1.5 has evicted, and then return an
old value. This script runs

    designs that keep the set rule    stream_dot.c, shared_table.c, stale_lines.c
    designs that break it             stale_lines.c

on a 2x2 Ariane mesh, each program on its own, so one that fails does not stop the others. First it runs matmul.c on the
default design and on the matmul optimum, which must finish at the paper's times to the picosecond. A mismatch means
another toolchain, simulator, or checkout, and the sweep stops.

It needs a MACE without the set rule (commit c828145), since the build refuses the second group once the rule is in.
--programs names the directory that holds the four programs.

Run (resumable: a design and program already in the output file is skipped), one process per checkout:
    MAKEFLAGS=-j1 python scripts/reframe/workload_sweep.py --piton-root ~/op0 --programs ~/programs --out ~/out --worker 0 --workers 2
"""

from __future__ import annotations

import argparse
import csv
import dataclasses
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
TABLE = REPO / "results" / "reframe" / "codesign" / "sweep.csv"
TASK_ID = "ariane-2x2-matmul-codesign"
FIELDS = ["utc", "worker", "group", "design", "program", "verdict", "sim_time", "build_ok", "build_reason", "build_s", "run_s", "uart"]
KEEPS, BREAKS = "keeps", "breaks"
PROGRAMS = {KEEPS: ("stream_dot.c", "shared_table.c", "stale_lines.c"), BREAKS: ("stale_lines.c",)}
# matmul.c's finish times in the paper, in picoseconds: the default design and the optimum.
CALIBRATION = {"default": 136656750, "optimum": 101149250}


def sets(row: dict, cache: str) -> int:
    return int(row[f"{cache}_size"]) // int(row[f"{cache}_assoc"]) // 16


def design_rows() -> list[dict]:
    """The 106 feasible designs, each with its group; the default and the optimum come first."""
    rows = [r for r in csv.DictReader(open(TABLE, newline="")) if r["feasible_by_rules"] == "True"]
    for r in rows:
        r["group"] = BREAKS if sets(r, "l1d") > sets(r, "l15") else KEEPS
    first = {t: next(r for r in rows if r["sim_time"] == str(t) and r["group"] == KEEPS) for t in CALIBRATION.values()}
    head = list(first.values())
    rest = [r for r in rows if r not in head]
    return head + [r for r in rest if r["group"] == KEEPS] + [r for r in rest if r["group"] == BREAKS]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--piton-root")
    ap.add_argument("--programs")
    ap.add_argument("--out")
    ap.add_argument("--worker", type=int, default=0)
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--list", action="store_true", help="print this worker's designs and stop")
    ap.add_argument("--only", help="run only the design with this text, without the calibration (a smoke test)")
    ap.add_argument("--keep-builds", action="store_true", help="do not empty the build cache after a design")
    args = ap.parse_args()

    rows = design_rows()
    mine = rows[args.worker :: args.workers]
    if args.only:
        mine = [r for r in rows if r["design"] == args.only]
    if args.list:
        for r in mine:
            print(r["group"], r["design"])
        print(f"{len(mine)} designs, {sum(len(PROGRAMS[r['group']]) for r in mine)} runs")
        return 0

    import ray

    from mace.codesign.space import parse_design
    from mace.eval.runner import clear_build_cache
    from mace.eval.suite import load_suite
    from mace.integrator import close_nodes, integrate_parallel, open_nodes
    from mace.spec import LoopOptions

    root = str(Path(args.piton_root).expanduser().resolve())
    programs = str(Path(args.programs).expanduser().resolve())
    out = Path(args.out).expanduser() / f"workload_sweep_{args.worker}.csv"
    out.parent.mkdir(parents=True, exist_ok=True)
    done = {}
    if out.exists():
        done = {(r["design"], r["program"]): r for r in csv.DictReader(open(out, newline=""))}
    base = next(t for t in load_suite(str(REPO / "examples" / "eval" / "tasks.yaml")) if t.id == TASK_ID).spec()

    ray.init(address="local", resources={"openpiton": 1}, include_dashboard=False)
    nodes = open_nodes((root,))

    def run(row: dict, program: str) -> dict:
        design = parse_design(row["design"])
        began = time.monotonic()
        result = integrate_parallel(
            (root,), dataclasses.replace(base, workloads=(program,)), (design.task("d"),), None, nodes=nodes,
            options=LoopOptions(task_prompts=False), deadline=began + base.budget.max_wall_s, asm_diag_root=programs,
        )[0]
        sim = result.runs[0] if result.runs else None
        record = {
            "utc": datetime.now(timezone.utc).strftime("%F %T"), "worker": args.worker, "group": row["group"],
            "design": row["design"], "program": program, "verdict": (sim.verdict or "none") if sim else "not_run",
            "sim_time": sim.sim_time if sim and sim.sim_time is not None else "", "build_ok": result.build.success,
            "build_reason": result.build.failure_reason, "build_s": round(result.build.wall_time_s, 1),
            "run_s": round(sim.wall_time_s, 1) if sim else "",
            "uart": " | ".join(sim.fake_uart.split("\n"))[:600] if sim else "",
        }
        new = not out.exists()
        with open(out, "a", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=FIELDS)
            if new:
                writer.writeheader()
            writer.writerow(record)
        print(f"{datetime.now():%F %T} {row['group']} {row['design']} {program}: {record['verdict']} "
              f"{record['sim_time']} build {record['build_s']}s run {record['run_s']}s", flush=True)
        if not result.build.success or record["verdict"] in ("none", "not_run"):
            tail = (result.build.stdout + result.build.stderr)[-1500:] if not result.build.success else (sim.stdout + sim.stderr)[-1500:]
            raise SystemExit(f"no verdict for {program} on {row['design']}: stopping\n{tail}")
        return record

    try:
        for row in mine:
            expected = int(row["sim_time"]) if int(row["sim_time"] or 0) in CALIBRATION.values() and row in rows[:2] else None
            if expected and not args.only:
                record = done.get((row["design"], "matmul.c")) or run(row, "matmul.c")
                if record["verdict"] != "pass" or int(record["sim_time"]) != expected:
                    raise SystemExit(f"matmul.c on {row['design']} finished at {record['sim_time']}, the paper has {expected}")
                print(f"calibration: matmul.c at {expected}, as in the paper", flush=True)
            for program in PROGRAMS[row["group"]]:
                if (row["design"], program) not in done:
                    run(row, program)
            if not args.keep_builds:
                clear_build_cache(root)
        print(f"{datetime.now():%F %T} worker {args.worker} finished {len(mine)} designs", flush=True)
    finally:
        close_nodes(nodes)
        ray.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
