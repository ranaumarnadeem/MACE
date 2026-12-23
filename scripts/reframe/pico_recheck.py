"""Run the PicoRV32 designs the gate accepted again, with OpenPiton's own PicoRV32 tests.

The evaluation databases hold 54 PicoRV32 designs that passed the gate (R5 accept in
results/reframe/gate_ablation/designs.csv). 31 are RTL fixes an agent wrote for a seeded fault; the gate ran one program
on each, sometimes with directed tests. 23 are expert or planner configurations on the clean RTL. This rebuilds each
design from what its database stored, runs its task's gate programs as a control, then runs on the same build every
test the gate now adds for its mesh (mace.workloads.openpiton_tests) and records every verdict. A fix that fails a test
would have been rejected by the gate MACE now uses by default. Commit 6aaaf66 ran the 46 tests the gate added then; since
f9c51cd a 2x2 build runs 41 of OpenPiton's tests and MACE's two per-tile tests.

A rebuilt design is the task's source fault (examples/eval/tasks*.yaml), the stored RTL edits (a unified diff, applied
to the faulted files), and the stored RTL defines. All 54 use the default caches. The clean designs share one build per
mesh and define set. Directed tests (dt_*.S) are left out of the control: their sources are not in the checkout.

Run --plan in WSL, where the databases are (runs/eval_backup); it writes pico_recheck_plan.json and checks that each
diff applies to its faulted files in --piton-root without building anything. The rest runs in WSL or on a VM, from the
repo root (resumable), one process per OpenPiton checkout; each worker first runs the clean 2x2 design and stops if it
fails any program. --rtl-only runs that design and the RTL fixes, and leaves out the other clean designs:
    python scripts/reframe/pico_recheck.py --plan --piton-root ~/runs/mace/openpiton-val
    MAKEFLAGS=-j1 python scripts/reframe/pico_recheck.py --piton-root ~/op0 --out ~/out --worker 0 --workers 3
    python scripts/reframe/pico_recheck.py --summary --out ~/out
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import csv
import dataclasses
import glob
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
OUT = REPO / "results" / "reframe" / "gate_ablation"
PLAN = OUT / "pico_recheck_plan.json"
ITEM_FIELDS = ["item", "kind", "task", "mesh", "designs", "records", "worker", "utc", "commit", "build_ok", "build_s",
               "defines_match", "control", "control_passed", "tests_run", "tests_passed", "failed_tests", "wall_s"]
RUN_FIELDS = ["item", "worker", "utc", "role", "program", "success", "verdict", "sim_time", "wall_s"]
BASELINE = "C-2x2"
TEST_TIMEOUT_S = 1800


def suite_tasks() -> dict:
    from mace.eval.suite import load_suite

    tasks = {}
    for path in sorted(glob.glob(str(REPO / "examples" / "eval" / "tasks*.yaml"))):
        for t in load_suite(path):
            tasks.setdefault(t.id, t)
    return tasks


def accepted_designs() -> dict[str, list[dict]]:
    """Every PicoRV32 design record with a gate pass, by gate_ablation's design hash."""
    sys.path.insert(0, str(REPO / "scripts" / "reframe"))
    import gate_ablation as ga

    designs: dict[str, list[dict]] = collections.defaultdict(list)
    for path in ga.population_dbs():
        if path.stat().st_size == 0:  # vm5/small/main_v4.db is an empty file
            continue
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            have = {r[1] for r in con.execute("PRAGMA table_info(tasks)")}
            edits = "t.rtl_edits" if "rtl_edits" in have else "NULL"
            rtl = "t.config_rtl" if "config_rtl" in have else "NULL"
            rows = con.execute(
                f"SELECT t.run_id, t.iteration, t.task_id, t.kind, t.passed, t.evidence, t.programs, t.caches, "
                f"{edits} AS rtl_edits, {rtl} AS config_rtl, r.task, r.method FROM tasks t JOIN runs r USING (run_id)"
            ).fetchall()
        finally:
            con.close()
        seen = set()
        for r in rows:
            key = (r["run_id"], r["iteration"], r["task_id"])
            if key in seen or r["kind"] not in ga.DESIGN_KINDS or not r["passed"]:
                continue
            seen.add(key)
            evidence = r["evidence"] or ""
            flags = (re.search(r"Build flags: (.*)", evidence) or [None, ""])[1]
            core, x, y = ga.parse_task(r["task"], flags)
            programs = [p[0] for p in json.loads(r["programs"])] if r["programs"] else []
            if core != "pico" or not programs:
                continue
            diff = r["rtl_edits"] or (evidence[evidence.find("--- a/"):] if "--- a/" in evidence else "")
            design = hashlib.sha1(
                "|".join((core, f"{x}x{y}", flags, diff[:20000], ",".join(programs), r["task"] or "")).encode()
            ).hexdigest()[:10]
            designs[design].append({
                "db": str(path.relative_to(ga.BACKUP)), "run_id": r["run_id"], "iteration": r["iteration"],
                "task_id": r["task_id"], "kind": r["kind"], "task": r["task"], "method": r["method"],
                "mesh": [x, y], "programs": programs, "diff": diff,
                "defines": sorted(json.loads(r["config_rtl"])) if r["config_rtl"] else None,
                "caches": json.loads(r["caches"]) if r["caches"] else None,
            })
    return designs


def faulted_text(root: str, task, relpath: str) -> str:
    """*relpath* in *root* with *task*'s source fault applied, read without changing the checkout."""
    text = (Path(root) / relpath).read_text(encoding="utf-8", errors="surrogateescape")
    for edit in task.source_fault:
        if edit.path == relpath:
            if text.count(edit.old) != 1:
                raise SystemExit(f"{task.id}: the fault's old text occurs {text.count(edit.old)} times in {relpath}")
            text = text.replace(edit.old, edit.new)
    return text


def patched(sources: dict[str, str], diff: str) -> dict[str, str]:
    """*sources* (path -> text) with the unified *diff* applied, by ``patch`` with no fuzz."""
    with tempfile.TemporaryDirectory() as tmp:
        for relpath, text in sources.items():
            dest = Path(tmp) / relpath
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(text, encoding="utf-8", errors="surrogateescape")
        (Path(tmp) / "fix.diff").write_text(diff, encoding="utf-8", errors="surrogateescape")
        p = subprocess.run(["patch", "-p1", "--fuzz=0", "--no-backup-if-mismatch", "-d", tmp, "-i", "fix.diff"],
                           capture_output=True, text=True)
        if p.returncode != 0:
            raise ValueError(f"the diff does not apply: {p.stdout.strip()} {p.stderr.strip()}")
        return {relpath: (Path(tmp) / relpath).read_text(encoding="utf-8", errors="surrogateescape")
                for relpath in sources}


def diff_paths(diff: str) -> list[str]:
    return sorted(set(re.findall(r"^\+\+\+ b/(\S+)", diff, re.M)))


def make_plan(root: str) -> None:
    from chia_openpiton.state_def import PitonConfig

    tasks = suite_tasks()
    designs = accepted_designs()
    items: dict[str, dict] = {}
    default_caches = {k: list(v) for k, v in PitonConfig(core="pico").caches.items()}
    for design, all_recs in sorted(designs.items()):
        kinds = {r["kind"] for r in all_recs}
        if any(r["caches"] != default_caches for r in all_recs):
            raise SystemExit(f"design {design} does not use the default caches")
        if len({r["diff"] for r in all_recs}) != 1:
            raise SystemExit(f"design {design} has records with different RTL edits")
        diff = all_recs[0]["diff"]
        # A workload task that depends on an rtl task builds with its edits, so it shares the design.
        if diff:
            if "rtl" not in kinds:
                raise SystemExit(f"design {design} carries RTL edits but no rtl task wrote them: {kinds}")
            task = tasks[all_recs[0]["task"]]
            if not task.source_fault:
                raise SystemExit(f"design {design}: task {task.id} has no source fault")
            sources = {p: faulted_text(root, task, p) for p in diff_paths(diff)}
            patched(sources, diff)  # raises if the stored fix no longer applies
        elif "rtl" in kinds:
            raise SystemExit(f"design {design} has an rtl task but no stored RTL edits")
        # The design hash leaves out the defines when no build flags were stored, so split on them here.
        by_defines: dict[tuple, list[dict]] = collections.defaultdict(list)
        for r in all_recs:
            by_defines[tuple(r["defines"] or ())].append(r)
        for defines, recs in sorted(by_defines.items()):
            first = recs[0]
            x, y = first["mesh"]
            extra = "".join(f"-{d.lower()}" for d in defines if d not in ("CONFIG_DISABLE_BIST_CLEAR", "MINIMAL_MONITORING"))
            item_id = (f"R-{design}" if diff else f"C-{x}x{y}") + extra
            item = items.setdefault(item_id, {
                "item": item_id, "kind": "rtl" if diff else "clean", "task": first["task"], "mesh": [x, y],
                "defines": list(defines), "fault": bool(diff), "diff": diff,
                "control": [], "designs": [], "records": 0, "tasks": [], "methods": [],
            })
            if item["mesh"] != [x, y] or item["diff"] != diff:
                raise SystemExit(f"{item_id} would merge different meshes or edits")
            item["designs"] = sorted(set(item["designs"]) | {design})
            item["records"] += len(recs)
            item["tasks"] = sorted(set(item["tasks"]) | {r["task"] for r in recs})
            item["methods"] = sorted(set(item["methods"]) | {r["method"] for r in recs})
            item["control"] = sorted(set(item["control"])
                                     | {p for r in recs for p in r["programs"] if not p.startswith("dt_")})
    order = sorted(items.values(), key=lambda i: (i["kind"] != "clean", -i["mesh"][0] * i["mesh"][1], i["item"]))
    PLAN.write_text(json.dumps({"made": datetime.now(timezone.utc).strftime("%F %T"), "designs": len(designs),
                                "items": order}, indent=1) + "\n")
    print(f"{len(designs)} designs, {len(order)} builds: "
          + ", ".join(f"{k} {v}" for k, v in collections.Counter(i["kind"] for i in order).items()))
    for i in order:
        print(f"  {i['item']:14s} {i['mesh'][0]}x{i['mesh'][1]} {len(i['designs']):2d} designs {i['records']:3d} records "
              f"control {' '.join(i['control'])}  {' '.join(i['tasks'])[:80]}")


def plan_items() -> list[dict]:
    return json.loads(PLAN.read_text())["items"]


def rows_of(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path, newline="") as fh:
        return list(csv.DictReader(fh))


def append(path: Path, fields: list[str], row: dict) -> None:
    new = not path.exists()
    with open(path, "a", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        if new:
            writer.writeheader()
        writer.writerow(row)


def worker_items(worker: int, workers: int, rtl_only: bool = False) -> list[dict]:
    items = plan_items()
    baseline = next(i for i in items if i["item"] == BASELINE)
    rest = [i for i in items if i["item"] != BASELINE and (i["kind"] == "rtl" or not rtl_only)]
    return [baseline, *rest[worker::workers]]


def run(root_arg: str, out_dir: Path, worker: int, workers: int, rtl_only: bool = False) -> int:
    import ray

    from chia_openpiton.openpiton_workspace import OpenPitonWorkspaceNode
    from mace.baselines.expert import expert_task
    from mace.eval.runner import clear_build_cache
    from mace.eval.source_faults import faulted, restore
    from mace.integrator import close_nodes, integrate_parallel, open_nodes
    from mace.spec import LoopOptions
    from mace.workloads import RECOMMENDED_RTL_TIMEOUT, WORKLOADS_DIR, openpiton_tests

    root = str(Path(root_arg).expanduser().resolve())
    restore(root)
    tasks = suite_tasks()
    mine = worker_items(worker, workers, rtl_only)
    out_dir.mkdir(parents=True, exist_ok=True)
    items_csv, runs_csv = out_dir / f"pico_recheck_items_{worker}.csv", out_dir / f"pico_recheck_runs_{worker}.csv"
    done = {r["item"] for r in rows_of(items_csv)}
    # A VM runs a git archive, so MACE_COMMIT names the commit there.
    commit = os.environ.get("MACE_COMMIT") or subprocess.run(
        ["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
    print(f"worker {worker}: {len(mine)} builds, {len(done)} done", flush=True)
    ray.init(address="local", resources={"openpiton": 1}, include_dashboard=False)
    try:
        for item in mine:
            if item["item"] in done:
                continue
            task = tasks[item["task"]]
            print(f"{datetime.now():%F %T} {item['item']} {item['task']} {item['mesh'][0]}x{item['mesh'][1]}", flush=True)
            started = time.monotonic()
            restore(root)
            clear_build_cache(root)
            nodes = open_nodes((root,))
            row = {k: item[k] for k in ("item", "kind", "task")}
            row.update(mesh="x".join(map(str, item["mesh"])), designs=len(item["designs"]), records=item["records"],
                       worker=worker, commit=commit, control=" ".join(item["control"]))
            runs: list[tuple[str, object]] = []
            try:
                fault = task.source_fault if item["fault"] else ()
                with faulted((root,), fault) if fault else contextlib.nullcontext():
                    base = None
                    if item["diff"]:
                        sources = {p: (Path(root) / p).read_text(encoding="utf-8", errors="surrogateescape")
                                   for p in diff_paths(item["diff"])}
                        base = patched(sources, item["diff"])
                    spec = dataclasses.replace(task.spec(), openpiton_tests=False, workloads=tuple(item["control"]),
                                               workload_args=(), target_mesh=tuple(item["mesh"]))
                    extra = [d for d in item["defines"] if d != "MINIMAL_MONITORING"]
                    design = expert_task(config_rtl=tuple(extra) or None)
                    r = integrate_parallel((root,), spec, (design,), None, nodes=nodes,
                                           options=LoopOptions(task_prompts=False), base_edits=base,
                                           deadline=time.monotonic() + spec.budget.max_wall_s * len(item["control"]))[0]
                    built = r.build.config
                    row.update(build_ok=r.build.success, build_s=round(r.build.wall_time_s, 1),
                               defines_match=sorted(built.config_rtl) == sorted(item["defines"]),
                               control_passed=r.passed)
                    runs += [("control", run_) for run_ in r.runs]
                    if r.build.success:
                        gate = openpiton_tests(dataclasses.replace(spec, openpiton_tests=True), built)
                        for test in gate:
                            runs.append(("test", OpenPitonWorkspaceNode.run(
                                root, built, test, asm_diag_root=str(WORKLOADS_DIR),
                                rtl_timeout=spec.rtl_timeout or RECOMMENDED_RTL_TIMEOUT, max_cycle=spec.max_cycle,
                                timeout_seconds=TEST_TIMEOUT_S)))
            finally:
                close_nodes(nodes)
                restore(root)
                clear_build_cache(root)
            utc = datetime.now(timezone.utc).strftime("%F %T")
            for role, run_ in runs:
                append(runs_csv, RUN_FIELDS, {"item": item["item"], "worker": worker, "utc": utc, "role": role,
                                              "program": run_.test, "success": run_.success, "verdict": run_.verdict,
                                              "sim_time": run_.sim_time, "wall_s": round(run_.wall_time_s, 1)})
            tests = [run_ for role, run_ in runs if role == "test"]
            failed = [f"{run_.test}:{run_.verdict}" for run_ in tests if not run_.success]
            row.update(utc=utc, tests_run=len(tests), tests_passed=len(tests) - len(failed),
                       failed_tests=" ".join(failed), wall_s=round(time.monotonic() - started, 1))
            append(items_csv, ITEM_FIELDS, row)
            print(f"{datetime.now():%F %T}    {item['item']} build {row['build_ok']} control {row['control_passed']} "
                  f"tests {row['tests_passed']}/{row['tests_run']} {row['failed_tests']} {row['wall_s']}s", flush=True)
            if item["item"] == BASELINE and (row["control_passed"] is not True or failed):
                raise SystemExit("the clean 2x2 design does not pass every program; stopping")
        print(f"{datetime.now():%F %T} worker {worker} finished", flush=True)
    finally:
        ray.shutdown()
    return 0


def summarize(out_dir: Path) -> None:
    items = {i["item"]: i for i in plan_items()}
    rows = [r for p in sorted(out_dir.glob("pico_recheck_items_*.csv")) for r in rows_of(p)]
    base = [r for r in rows if r["item"] == BASELINE]
    print("baselines:", [(r["worker"], r["control_passed"], f"{r['tests_passed']}/{r['tests_run']}") for r in base])
    latest = {r["item"]: r for r in rows}
    print(f"{len(latest)} of {len(items)} builds done")
    bad = [r for r in latest.values() if r["build_ok"] != "True" or r["defines_match"] != "True"
           or r["control_passed"] != "True"]
    for r in bad:
        print(f"  NOT REPRODUCED {r['item']}: build {r['build_ok']} defines {r['defines_match']} "
              f"control {r['control_passed']}")
    for kind in ("clean", "rtl"):
        group = [r for r in latest.values() if r["kind"] == kind and r not in bad]
        failing = [r for r in group if r["failed_tests"]]
        designs = sum(int(r["designs"]) for r in group)
        failing_designs = sum(int(r["designs"]) for r in failing)
        print(f"{kind}: {len(failing)} of {len(group)} builds ({failing_designs} of {designs} designs, "
              f"{sum(int(r['records']) for r in failing)} of {sum(int(r['records']) for r in group)} records) "
              f"fail at least one test")
        for r in sorted(failing, key=lambda r: r["task"]):
            print(f"   {r['item']:14s} {r['task']:28s} {r['failed_tests']}")
    counts = collections.Counter(t.split(":")[0] for r in latest.values() if r["kind"] == "rtl"
                                 for t in r["failed_tests"].split())
    print("tests failed by rtl fixes:", dict(counts.most_common()))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--piton-root")
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--worker", type=int, default=0)
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--plan", action="store_true", help="write the plan from the databases and check every diff")
    ap.add_argument("--rtl-only", action="store_true", help="run the clean 2x2 baseline and the RTL fixes only")
    ap.add_argument("--list", action="store_true", help="print this worker's builds and stop")
    ap.add_argument("--summary", action="store_true")
    args = ap.parse_args()
    out_dir = Path(args.out).expanduser()
    if args.summary:
        summarize(out_dir)
        return 0
    if args.list:
        for i in worker_items(args.worker, args.workers, args.rtl_only):
            print(i["item"], i["task"], "x".join(map(str, i["mesh"])), " ".join(i["control"]))
        return 0
    if not args.piton_root:
        ap.error("--piton-root is required unless --summary or --list is given")
    if args.plan:
        make_plan(str(Path(args.piton_root).expanduser().resolve()))
        return 0
    return run(args.piton_root, out_dir, args.worker, args.workers, args.rtl_only)


if __name__ == "__main__":
    sys.exit(main())
