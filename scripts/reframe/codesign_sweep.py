"""The lookup table of the co-design task: every design of the space, its area, and its finish time.

The task is `ariane-2x2-matmul-codesign` (examples/eval/tasks.yaml): 216 cache geometries, a design is feasible when
its cache area fits the default caches' area and it keeps Ariane's way rule. A simulation is deterministic, so a
design simulated by any earlier search (runs/eval_backup, every database that holds this task's `evaluations`) has its
finish time already; this script checks that repeated designs agree, simulates the feasible designs no search tried,
and writes the whole table.

Run, in WSL, from the repo root, one worker per OpenPiton checkout (the number of workers follows the checkouts and
the free memory; each worker needs about 6 GB):
    MAKEFLAGS=-j1 python scripts/reframe/codesign_sweep.py --piton-root ~/openpiton-eval-b [--piton-root ~/openpiton-eval]
    python scripts/reframe/codesign_sweep.py --table-only      # write sweep.csv from what is known, simulate nothing

Resumable: a design in results/reframe/codesign/sweep_runs.csv is not simulated again.
Writes results/reframe/codesign/{sweep.csv,sweep_runs.csv,README.md}.
"""

from __future__ import annotations

import argparse
import csv
import glob
import itertools
import sqlite3
import subprocess
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
BACKUP = REPO / "runs" / "eval_backup"
OUT = REPO / "results" / "reframe" / "codesign"
SWEEP = OUT / "sweep.csv"
RUNS = OUT / "sweep_runs.csv"
TASK_ID = "ariane-2x2-matmul-codesign"
GB_PER_WORKER = 6
RUN_FIELDS = ["utc", "commit", "design", "passed", "sim_time", "wall_s", "root"]
TABLE_FIELDS = ["design", "l1d_size", "l1d_assoc", "l15_size", "l15_assoc", "l2_size", "l2_assoc", "area_um2", "area_source",
                "feasible_by_rules", "reason", "sim_time", "source", "runs_seen"]


def task_and_space():
    from mace.eval.suite import load_suite

    task = next(t for t in load_suite(REPO / "examples" / "eval" / "tasks.yaml") if t.id == TASK_ID)
    return task, task.codesign.space


def all_designs(task, space):
    """Every design of the space with its area and whether the rules allow it: (design, Area, reason)."""
    from mace.codesign.area import design_area
    from mace.codesign.space import Design

    tiles = task.mesh[0] * task.mesh[1]
    budget = task.codesign.area_budget_ratio * design_area(Design.of({}), tiles).area_um2
    rows = []
    for combo in itertools.product(*space.knobs.values()):
        design = space.design(dict(zip(space.knobs, combo)))
        area = design_area(design, tiles)
        broken = design.way_violations(task.core)
        reason = "; ".join(broken) if broken else ("over the area budget" if area.area_um2 > budget else "")
        rows.append((design, area, reason))
    return rows


def prior_results() -> tuple[dict[str, list[tuple[int, str]]], list[str]]:
    """{design json: [(sim_time, database)]} for every simulated, passing design of the task in any database."""
    seen: dict[str, list[tuple[int, str]]] = {}
    for path in sorted(glob.glob(str(BACKUP / "**" / "*.db"), recursive=True)):
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            rows = con.execute(
                "SELECT e.design, e.sim_time FROM evaluations e JOIN runs r USING (run_id) "
                "WHERE r.task = ? AND e.simulated = 1 AND e.passed = 1 AND e.sim_time IS NOT NULL", (TASK_ID,)).fetchall()
            con.close()
        except sqlite3.Error:
            continue
        for design, sim_time in rows:
            seen.setdefault(design, []).append((int(sim_time), str(Path(path).relative_to(BACKUP))))
    disagree = [d for d, v in seen.items() if len({t for t, _ in v}) > 1]
    return seen, disagree


def simulated_now() -> dict[str, dict]:
    if not RUNS.exists():
        return {}
    return {r["design"]: r for r in csv.DictReader(open(RUNS, newline=""))}


def write_table(task, space) -> int:
    designs = all_designs(task, space)
    seen, _ = prior_results()
    now = simulated_now()
    rows = []
    for design, area, reason in designs:
        key = design.as_json()
        sim_time, source, count = "", "", 0
        if key in seen:
            sim_time, source, count = seen[key][0][0], "prior runs", len(seen[key])
        elif key in now and now[key]["passed"] == "True":
            sim_time, source, count = now[key]["sim_time"], "sweep", 1
        caches = design.caches_dict()
        rows.append({
            "design": design.describe(), "l1d_size": caches["l1d"][0], "l1d_assoc": caches["l1d"][1],
            "l15_size": caches["l15"][0], "l15_assoc": caches["l15"][1], "l2_size": caches["l2"][0],
            "l2_assoc": caches["l2"][1], "area_um2": round(area.area_um2, 1), "area_source": area.source,
            "feasible_by_rules": not reason, "reason": reason, "sim_time": sim_time, "source": source, "runs_seen": count,
        })
    OUT.mkdir(parents=True, exist_ok=True)
    with open(SWEEP, "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=TABLE_FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    missing = [r for r in rows if r["feasible_by_rules"] and r["sim_time"] == ""]
    print(f"{len(rows)} designs, {sum(r['feasible_by_rules'] for r in rows)} feasible, "
          f"{sum(1 for r in rows if r['sim_time'] != '')} with a finish time, {len(missing)} feasible ones without")
    return len(missing)


def free_memory_gb() -> float:
    for line in open("/proc/meminfo"):
        if line.startswith("MemAvailable"):
            return int(line.split()[1]) / 1048576
    return 0.0


def sweep(roots: list[str], task, space) -> None:
    import ray

    from mace.eval.runner import clear_build_cache
    from mace.integrator import close_nodes, integrate_parallel, open_nodes
    from mace.spec import LoopOptions
    from mace.workloads import verify_checksums

    verify_checksums()
    seen, disagree = prior_results()
    if disagree:
        raise SystemExit(f"{len(disagree)} designs have more than one finish time in the earlier runs; the sweep stops")
    todo = []
    done = simulated_now()
    for design, _, reason in all_designs(task, space):
        key = design.as_json()
        if not reason and key not in seen and key not in done:
            todo.append(design)
    workers = max(1, min(len(roots), int(free_memory_gb() // GB_PER_WORKER)))
    roots = roots[:workers]
    print(f"{len(todo)} feasible designs to simulate on {workers} worker(s) ({free_memory_gb():.0f} GB free)", flush=True)
    if not todo:
        return
    commit = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"], capture_output=True,
                            text=True).stdout.strip()
    spec = task.spec()
    ray.init(address="local", resources={"openpiton": len(roots)}, include_dashboard=False)
    OUT.mkdir(parents=True, exist_ok=True)
    new_file = not RUNS.exists()
    nodes = None
    try:
        for start in range(0, len(todo), workers):
            batch = todo[start:start + workers]
            while free_memory_gb() < GB_PER_WORKER * len(batch):
                time.sleep(60)  # other jobs on the machine use the memory
            for root in roots:
                clear_build_cache(root)
            if nodes is None:
                nodes = open_nodes(tuple(roots))
            tasks = tuple(d.task(f"d{start + i}") for i, d in enumerate(batch))
            began = time.monotonic()
            results = integrate_parallel(
                tuple(roots), spec, tasks, None, nodes=nodes, options=LoopOptions(task_prompts=False),
                deadline=began + spec.budget.max_wall_s,
            )
            for i, (design, result) in enumerate(zip(batch, results)):
                sim_time = (sum(r.sim_time or 0 for r in result.runs)
                            if result.passed and all(r.sim_time is not None for r in result.runs) else None)
                row = {"utc": datetime.now(timezone.utc).strftime("%F %T"), "commit": commit, "design": design.as_json(),
                       "passed": result.passed, "sim_time": sim_time if sim_time is not None else "",
                       "wall_s": round(result.build.wall_time_s + sum(r.wall_time_s for r in result.runs), 1),
                       "root": roots[i % len(roots)]}
                with open(RUNS, "a", newline="") as fh:
                    writer = csv.DictWriter(fh, fieldnames=RUN_FIELDS)
                    if new_file:
                        writer.writeheader()
                        new_file = False
                    writer.writerow(row)
                print(f"{datetime.now():%F %T} {design.describe()}  passed={row['passed']}  sim_time={row['sim_time']}  "
                      f"{row['wall_s']}s", flush=True)
            write_table(task, space)
    finally:
        if nodes is not None:
            close_nodes(nodes)
        ray.shutdown()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--piton-root", action="append", default=[])
    ap.add_argument("--table-only", action="store_true")
    args = ap.parse_args()
    task, space = task_and_space()
    if not args.table_only:
        if not args.piton_root:
            ap.error("--piton-root is needed unless --table-only")
        sweep([str(Path(p).expanduser().resolve()) for p in args.piton_root], task, space)
    missing = write_table(task, space)
    commit = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
    seen, disagree = prior_results()
    (OUT / "README.md").write_text(
        "# Co-design lookup table\n\n"
        f"Date: {date.today().isoformat()}  \nCommit: {commit or 'unknown'}  \n"
        "Command: `python scripts/reframe/codesign_sweep.py --piton-root <checkout>` (in WSL, from the repo root)\n\n"
        f"Task `{TASK_ID}`: 216 cache geometries on a 2x2 Ariane mesh running matmul.c. A design is feasible when its cache "
        "area (analytical model) is within the default caches' area and it keeps the way rule.\n\n"
        f"`sweep.csv` has one row per design. `sim_time` comes from an earlier search's simulation (`prior runs`, "
        f"{len(seen)} distinct designs; {len(disagree)} of them have more than one distinct finish time) or from this "
        f"script's own simulation (`sweep`, listed in `sweep_runs.csv`). Feasible designs still without a finish time: {missing}.\n"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
