"""Hold the core of one tile in reset at a time, and score acceptance rules R1 to R4 on each design.

The gate ablation's injected faults (examples/eval/tasks_gate.yaml) stall only the last tile of a mesh. This sweeps
every tile. For each tile of a 2x2 and a 4x4 PicoRV32 mesh, it builds the expert configuration with that tile's core
held in reset, by the same ``source_fault`` edit of piton/design/chip/tile/rtl/tile.v.pyv, and runs addi.S through
the loop's own gate path with the finish masks of gate_resim.py:

    full    one digit per tile: R4 (R5 adds a first-fetch check only on the generic tile, so it equals R4 here)
    tile0   only tile 0 must finish: R2
    first8  tiles 0 to 7 must finish: R3, run on the 4x4 mesh only; on 2x2 the full mask covers every tile, so R3 = R4

R1 is the build. Each design builds once, and its model is deleted once its runs are scored. Each run's sim.log
also gives the tiles that reached their good trap, and the thread slot that timed out or hit a bad trap.

The finish mask is a hex string with one digit per tile, tile 0 the last digit. Tile k sits at x = k % X, y = k // X,
as OpenPiton numbers tiles. Nothing under piton/verif/ and no gate program changes; the fault is in piton/design/
and is restored after each design.

Run, in WSL, from the repo root, one design at a time (resumable: variants already in tile_sweep_runs.csv are
skipped):
    MAKEFLAGS=-j1 python scripts/reframe/tile_sweep.py --piton-root ~/runs/mace/openpiton-val
    python scripts/reframe/tile_sweep.py --summary
"""

from __future__ import annotations

import argparse
import csv
import dataclasses
import glob
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from gate_resim import masks

REPO = Path(__file__).resolve().parents[2]
OUT = REPO / "results" / "reframe" / "gate_ablation"
RUNS = OUT / "tile_sweep_runs.csv"
SUMMARY = OUT / "tile_sweep.csv"
RUN_FIELDS = ["utc", "commit", "design", "mesh", "tile", "x", "y", "variant", "mask", "build_ok", "build_reused",
              "build_s", "verdict", "passed", "sim_time", "run_s", "wall_s", "good_tiles", "timeout_slots",
              "bad_slots", "fail_reason"]

FAULT_PATH = "piton/design/chip/tile/rtl/tile.v.pyv"
FAULT_OLD = ".reset_l    (rst_n_f),"
TEMPLATE = {(2, 2): "pico-2x2-addi-lasttile-stall", (4, 4): "pico-4x4-addi-lasttile-stall"}
# The order designs run in: the 2x2 mesh first, then the 4x4 mesh spread out, so a stopped sweep still covers both
# ends and both halves of the first-8 mask.
ORDER = [((2, 2), k) for k in range(4)] + [((4, 4), k) for k in (0, 15, 7, 8, 1, 14, 6, 9, 2, 13, 5, 10, 3, 12, 4, 11)]

# pc_cmp.v.pyv prints the tile in hex for a good trap ({1} / 4 of the long cpu id) and in decimal for the others.
_GOOD_RE = re.compile(r"Info: spc\(([0-9a-fA-F]+)\) thread\(([0-9a-fA-F]+)\) Hit Good trap")
_BAD_RE = re.compile(r"Hit Bad trap\. spc\((\d+)\) thread\((\d+)\)")
_TIMEOUT_RE = re.compile(r"Info: spc\((\d+)\) thread\((\d+)\) -> timeout happen")
_FAIL_RE = re.compile(r"Simulation\s*->\s*(FAIL\s*\(.*?\)|PASS|\(terminated by reaching max cycles.*?\))")


def transcript(run_dir: str, fallback: str = "") -> dict[str, str]:
    """From a run's sim.log (or *fallback*, the log tail, when the file is missing): the tiles whose thread 0 hit
    its good trap before the first timeout or bad trap, the slots that timed out or hit a bad trap (each once, in
    order of first report, written tile.thread), and the verdict line.

    A timeout or bad trap does not end the run at once: the monitor reports it for some cycles before it stops, and
    a tile can reach its good trap in between. Such a late good trap is left out, since a run with any finish mask
    fails at the first report."""
    path = Path(run_dir) / "sim.log" if run_dir else None
    good: set[int] = set()
    bad: dict[str, None] = {}
    timeout: dict[str, None] = {}
    verdict = ""
    lines = open(path, errors="replace") if path and path.is_file() else iter(fallback.splitlines())
    try:
        for line in lines:
            if "Simulation" not in line and "Info" not in line:
                continue
            if m := _GOOD_RE.search(line):
                if int(m.group(2), 16) == 0 and not bad and not timeout:
                    good.add(int(m.group(1), 16))
            elif m := _BAD_RE.search(line):
                bad.setdefault(f"{m.group(1)}.{m.group(2)}")
            elif m := _TIMEOUT_RE.search(line):
                timeout.setdefault(f"{m.group(1)}.{m.group(2)}")
            elif not verdict and (m := _FAIL_RE.search(line)):
                verdict = m.group(1)
    finally:
        if hasattr(lines, "close"):
            lines.close()
    return {"good_tiles": ";".join(str(t) for t in sorted(good)), "timeout_slots": ";".join(timeout),
            "bad_slots": ";".join(bad), "fail_reason": verdict}


def design_name(mesh: tuple[int, int], tile: int) -> str:
    return f"pico-{mesh[0]}x{mesh[1]}-addi-hold-t{tile}"


def fault_for(mesh: tuple[int, int], tile: int):
    from mace.eval.source_faults import SourceEdit

    x, y = tile % mesh[0], tile // mesh[0]
    new = f".reset_l    (rst_n_f & ~((default_coreid_x == {x}) & (default_coreid_y == {y}))),"
    return (SourceEdit(path=FAULT_PATH, old=FAULT_OLD, new=new),), x, y


def done_variants() -> dict[str, set[str]]:
    done: dict[str, set[str]] = {}
    if RUNS.exists():
        for row in csv.DictReader(open(RUNS, newline="")):
            done.setdefault(row["design"], set()).add(row["variant"])
    return done


def write_summary() -> None:
    """tile_sweep.csv: one row per design, with each rule's verdict and the runs behind it."""
    if not RUNS.exists():
        return
    per: dict[str, dict] = {}
    for row in csv.DictReader(open(RUNS, newline="")):
        d = per.setdefault(row["design"], {"design": row["design"], "mesh": row["mesh"], "tile_held": row["tile"],
                                           "x": row["x"], "y": row["y"]})
        d[row["variant"]] = row
    fields = ["design", "mesh", "tile_held", "x", "y", "R1", "R2", "R3", "R4", "R3_from", "full_verdict",
              "tile0_verdict", "first8_verdict", "build_s", "full_run_s", "tile0_run_s", "first8_run_s",
              "full_good_tiles", "full_timeout_slots", "full_bad_slots", "full_fail_reason", "tile0_good_in_full",
              "tile0_good_tiles", "first8_good_tiles"]

    def verdict(row: dict | None) -> str:
        if row is None:
            return ""
        if row["build_ok"] != "True":
            return "build_failed"
        return "accept" if row["passed"] == "True" else "reject"

    rows = []
    for d in per.values():
        full, tile0, first8 = d.get("full"), d.get("tile0"), d.get("first8")
        builds = [r for r in (full, tile0, first8) if r is not None and r["build_reused"] == "False"]
        small = int(d["mesh"].split("x")[0]) * int(d["mesh"].split("x")[1]) <= 8
        rows.append({
            "design": d["design"], "mesh": d["mesh"], "tile_held": d["tile_held"], "x": d["x"], "y": d["y"],
            "R1": "" if not builds else ("accept" if builds[0]["build_ok"] == "True" else "reject"),
            "R2": verdict(tile0), "R3": verdict(full) if small else verdict(first8), "R4": verdict(full),
            "R3_from": "full mask (mesh within 32 slots)" if small else "first8 mask",
            "full_verdict": full["verdict"] if full else "", "tile0_verdict": tile0["verdict"] if tile0 else "",
            "first8_verdict": first8["verdict"] if first8 else "",
            "build_s": builds[0]["build_s"] if builds else "",
            "full_run_s": full["run_s"] if full else "", "tile0_run_s": tile0["run_s"] if tile0 else "",
            "first8_run_s": first8["run_s"] if first8 else "",
            "full_good_tiles": full["good_tiles"] if full else "",
            "full_timeout_slots": full["timeout_slots"] if full else "",
            "full_bad_slots": full["bad_slots"] if full else "",
            "full_fail_reason": full["fail_reason"] if full else "",
            "tile0_good_in_full": "" if not full else str("0" in full["good_tiles"].split(";")),
            "tile0_good_tiles": tile0["good_tiles"] if tile0 else "",
            "first8_good_tiles": first8["good_tiles"] if first8 else "",
        })
    rows.sort(key=lambda r: (int(r["mesh"].split("x")[0]), int(r["tile_held"])))
    with open(SUMMARY, "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def run_sweep(piton_root: str, only: str | None) -> int:
    import ray

    from mace.baselines.expert import expert_task
    from mace.eval.runner import clear_build_cache
    from mace.eval.source_faults import faulted, restore
    from mace.eval.suite import load_suite
    from mace.integrator import close_nodes, integrate_parallel, open_nodes
    from mace.spec import LoopOptions
    from mace.workloads import verify_checksums

    verify_checksums()
    suite = {}
    for path in sorted(glob.glob(str(REPO / "examples" / "eval" / "tasks*.yaml"))):
        for t in load_suite(path):
            suite.setdefault(t.id, t)
    commit = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"], capture_output=True,
                            text=True).stdout.strip()
    root = str(Path(piton_root).expanduser().resolve())
    ray.init(address="local", resources={"openpiton": 1}, include_dashboard=False)
    new_file = not RUNS.exists()
    try:
        for mesh, tile in ORDER:
            name = design_name(mesh, tile)
            if only and only != name:
                continue
            task = suite[TEMPLATE[mesh]]
            variants = masks(mesh[0] * mesh[1])
            todo = [v for v in variants if v not in done_variants().get(name, set())]
            if not todo:
                continue
            edits, x, y = fault_for(mesh, tile)
            design = expert_task(config_rtl=task.expert_config_rtl or None)
            print(f"{datetime.now():%F %T} {name}: tile {tile} (x={x}, y={y}) held in reset ({', '.join(todo)})",
                  flush=True)
            restore(root)
            clear_build_cache(root)
            nodes = open_nodes((root,))
            try:
                with faulted((root,), edits):
                    for variant in todo:
                        mask = variants[variant]
                        args = tuple((w, mask, ()) for w in task.workloads) if mask else task.workload_args
                        spec = dataclasses.replace(task.spec(), openpiton_tests=False, workload_args=args)
                        started = time.monotonic()
                        results = integrate_parallel(
                            (root,), spec, (design,), None, nodes=nodes, options=LoopOptions(task_prompts=False),
                            deadline=started + spec.budget.max_wall_s,
                        )
                        r = results[0]
                        run = r.runs[0] if r.runs else None
                        seen = transcript(run.run_dir, run.sim_log_tail) if run else transcript("")
                        row = {
                            "utc": datetime.now(timezone.utc).strftime("%F %T"), "commit": commit, "design": name,
                            "mesh": f"{mesh[0]}x{mesh[1]}", "tile": tile, "x": x, "y": y, "variant": variant,
                            "mask": mask or "default", "build_ok": r.build.success, "build_reused": r.build.reused,
                            "build_s": round(r.build.wall_time_s, 1),
                            "verdict": ",".join(f"{q.test}:{q.verdict}" for q in r.runs) or "no run",
                            "passed": r.passed, "sim_time": run.sim_time if run else "",
                            "run_s": round(run.wall_time_s, 1) if run else "",
                            "wall_s": round(time.monotonic() - started, 1), **seen,
                        }
                        with open(RUNS, "a", newline="") as fh:
                            writer = csv.DictWriter(fh, fieldnames=RUN_FIELDS)
                            if new_file:
                                writer.writeheader()
                                new_file = False
                            writer.writerow(row)
                        print(f"   {variant:7s} mask {row['mask']:>16}  build {row['build_ok']}  {row['verdict']}  "
                              f"good {row['good_tiles'] or '-'}  timeout {row['timeout_slots'] or '-'}  "
                              f"{row['wall_s']}s", flush=True)
            finally:
                close_nodes(nodes)
                restore(root)
                # The model and its run logs are scored: delete them, so the disk holds one build at a time.
                clear_build_cache(root)
            write_summary()
    finally:
        write_summary()
        ray.shutdown()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--piton-root")
    ap.add_argument("--design", help="run only this design, e.g. pico-2x2-addi-hold-t0")
    ap.add_argument("--summary", action="store_true", help="rewrite tile_sweep.csv from tile_sweep_runs.csv and exit")
    args = ap.parse_args()
    if args.summary:
        write_summary()
        return 0
    if not args.piton_root:
        ap.error("--piton-root is required unless --summary is given")
    return run_sweep(args.piton_root, args.design)


if __name__ == "__main__":
    sys.exit(main())
