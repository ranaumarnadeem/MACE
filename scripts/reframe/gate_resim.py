"""Run failing designs again with the finish masks of rules R2 and R3, to score what the stored data cannot.

A design that fails the full gate (R5) either hangs, gives a wrong result, or never finishes on some tile. The
databases keep only the every-tile verdict, so whether tile 0 alone (R2) or the first 8 tiles (R3, the upstream
monitor's 32-bit finish mask) would have finished is not stored. This builds each chosen design once and runs its
gate program three times through the loop's own gate path, changing only ``-finish_mask``:

    full    the default mask, one digit per tile: R5, to check the failure reproduces
    tile0   only tile 0 must finish (R2)
    first8  only tiles 0 to 7 must finish (R3); run only on meshes of more than 8 tiles

The finish mask is a hex string with one digit per tile, tile 0 the last digit. Nothing under piton/verif/ and no
gate program changes.

Run, in WSL, from the repo root, one design at a time (resumable: items already in resim_runs.csv are skipped):
    MAKEFLAGS=-j1 python scripts/reframe/gate_resim.py --piton-root ~/openpiton-eval --plan
    MAKEFLAGS=-j1 python scripts/reframe/gate_resim.py --piton-root ~/openpiton-eval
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

REPO = Path(__file__).resolve().parents[2]
OUT = REPO / "results" / "reframe" / "gate_ablation"
PLAN = OUT / "resim_plan.csv"
RUNS = OUT / "resim_runs.csv"
SUMMARY = OUT / "resim.csv"
RUN_FIELDS = ["utc", "commit", "item", "task", "changes", "variant", "mask", "build_ok", "build_reused", "verdict",
              "passed", "wall_s"]

# Failing designs to run again, in the order they run (cheap builds first). Each is a suite task and, for the
# configuration, the most common recorded "Changes from the defaults" line of its failing designs.
# Injected single-tile faults (examples/eval/tasks_gate.yaml): no recorded design, so the configuration is fixed.
INJECTED = {"pico-2x2-addi-lasttile-stall": "RTL defines added: CONFIG_DISABLE_BIST_CLEAR",
            "pico-4x4-addi-lasttile-stall": "RTL defines added: CONFIG_DISABLE_BIST_CLEAR"}
ITEMS = [
    "pico-2x2-addi", "pico-2x2-sh-rtlbug", "pico-2x2-mulhsu-rtlbug", "pico-2x2-srai-rtlbug", "pico-2x2-jal-rtlfault",
    "pico-2x2-mul-rtlfault", "pico-4x2-addi",
    "ariane-2x2-barrier", "ariane-2x2-barrier-amobug", "ariane-2x2-accu", "ariane-2x2-lrsc", "ariane-2x2-lrsc-single",
    "ariane-2x2-producer-consumer", "ariane-2x2-shared-var", "ariane-2x2-scatter-gather", "ariane-2x2-hello-many",
    "pico-4x4-addi",
]
# A second recorded configuration. The Ariane 4x4 barrier designs were dropped from the plan on 2026-10-25: a barrier
# hang involves every tile, and each of their runs takes about an hour.
EXTRA = [("ariane-2x2-barrier-amobug", 1)]


def parse_changes(line: str):
    """(caches, added defines, removed defines, network) from a ``changes_from_defaults`` line."""
    caches, added, removed, network = {}, (), (), None
    if line.strip() in ("", "none"):
        return caches, added, removed, network
    for part in (p.strip() for p in line.split(";")):
        if part.startswith("RTL defines added:"):
            added = tuple(part.split(":", 1)[1].split())
        elif part.startswith("default RTL defines removed:"):
            removed = tuple(part.split(":", 1)[1].split())
        elif part.startswith("network "):
            network = part.split(" ", 1)[1].strip()
        else:
            m = re.match(r"(\w+)=(\d+),(\d+) \(default", part)
            if not m:
                raise ValueError(f"cannot read the change {part!r}")
            caches[m.group(1)] = (int(m.group(2)), int(m.group(3)))
    return caches, added, removed, network


def masks(tiles: int) -> dict[str, str]:
    """The finish mask of each variant for a mesh of *tiles* tiles (tile 0 is the last digit)."""
    out = {"full": "", "tile0": "0" * (tiles - 1) + "1"}
    if tiles > 8:
        out["first8"] = "0" * (tiles - 8) + "1" * 8
    return out


def make_plan() -> None:
    """Write resim_plan.csv: for each item the most common recorded configuration among its failing designs."""
    import collections

    designs = list(csv.DictReader(open(OUT / "designs.csv", newline="")))
    changes_of = {}
    for path in glob.glob(str(REPO / "runs" / "eval_backup" / "**" / "*.db"), recursive=True):
        import sqlite3

        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            for run_id, it, tid, ev in con.execute(
                    "SELECT run_id, iteration, task_id, evidence FROM tasks WHERE build_success = 1 AND passed = 0"):
                m = re.search(r"Changes from the defaults: (.*)", ev or "")
                if m:
                    changes_of[(run_id, str(it), tid)] = m.group(1).strip()
        except Exception:
            continue
    rows = []
    wanted = [(t, 0) for t in ITEMS] + EXTRA
    for task, changes in INJECTED.items():
        rows.append({"item": f"{task}#0", "task": task, "changes": changes})
    for task, rank in wanted:
        count = collections.Counter(
            changes_of.get((d["run_id"], d["iteration"], d["task_id"]))
            for d in designs
            if d["run_task"] == task and d["R2"] == "unscored" and not d["db"].startswith("reverted_fix")
            and not d["method"].startswith(("seeded", "faultcheck")))
        count.pop(None, None)
        ordered = [c for c, _ in count.most_common()]
        if rank >= len(ordered):
            print(f"no second configuration for {task}", file=sys.stderr)
            continue
        rows.append({"item": f"{task}#{rank}", "task": task, "changes": ordered[rank]})
    OUT.mkdir(parents=True, exist_ok=True)
    with open(PLAN, "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=["item", "task", "changes"])
        writer.writeheader()
        writer.writerows(rows)
    print(f"{len(rows)} items written to {PLAN}")


def done_items() -> dict[str, set[str]]:
    done: dict[str, set[str]] = {}
    if RUNS.exists():
        for row in csv.DictReader(open(RUNS, newline="")):
            done.setdefault(row["item"], set()).add(row["variant"])
    return done


def write_summary() -> None:
    """resim.csv: per (task, changes), the R5 rerun and the R2 and R3 verdicts."""
    if not RUNS.exists():
        return
    per: dict[tuple, dict] = {}
    for row in csv.DictReader(open(RUNS, newline="")):
        d = per.setdefault((row["task"], row["changes"]), {"run_task": row["task"], "changes": row["changes"]})
        # A design that did not build is not the recorded design (its failure was a hang or a wrong result).
        d[row["variant"]] = ("accept" if row["passed"] == "True" else "reject" if row["build_ok"] == "True"
                             else "build_failed")
        d[row["variant"] + "_verdict"] = row["verdict"]
    fields = ["run_task", "changes", "R5_rerun", "R2", "R3", "full_verdict", "tile0_verdict", "first8_verdict"]
    with open(SUMMARY, "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for d in per.values():
            writer.writerow({
                "run_task": d["run_task"], "changes": d["changes"], "R5_rerun": d.get("full", ""),
                "R2": d.get("tile0", ""), "R3": d.get("first8", ""),
                "full_verdict": d.get("full_verdict", ""), "tile0_verdict": d.get("tile0_verdict", ""),
                "first8_verdict": d.get("first8_verdict", ""),
            })


def run_items(piton_root: str) -> int:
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
    plan = list(csv.DictReader(open(PLAN, newline="")))
    commit = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"], capture_output=True,
                            text=True).stdout.strip()
    root = str(Path(piton_root).expanduser().resolve())
    ray.init(address="local", resources={"openpiton": 1}, include_dashboard=False)
    new_file = not RUNS.exists()
    try:
        for entry in plan:
            variants = masks(suite[entry["task"]].mesh[0] * suite[entry["task"]].mesh[1])
            have = done_items().get(entry["item"], set())
            todo = [v for v in variants if v not in have]
            if not todo:
                continue
            task = suite[entry["task"]]
            caches, added, removed, network = parse_changes(entry["changes"])
            design = dataclasses.replace(
                expert_task(caches=caches or None, config_rtl=added or None),
                drop_rtl=removed or None, network=network,
            )
            print(f"{datetime.now():%F %T} {entry['item']}: {entry['changes']} ({', '.join(todo)})", flush=True)
            restore(root)
            clear_build_cache(root)
            nodes = open_nodes((root,))
            try:
                def run_variants():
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
                        verdicts = ",".join(f"{x.test}:{x.verdict}" for x in r.runs) or "no run"
                        row = {
                            "utc": datetime.now(timezone.utc).strftime("%F %T"), "commit": commit,
                            "item": entry["item"], "task": entry["task"], "changes": entry["changes"],
                            "variant": variant, "mask": mask or "default", "build_ok": r.build.success,
                            "build_reused": r.build.reused, "verdict": verdicts, "passed": r.passed,
                            "wall_s": round(time.monotonic() - started, 1),
                        }
                        nonlocal new_file
                        with open(RUNS, "a", newline="") as fh:
                            writer = csv.DictWriter(fh, fieldnames=RUN_FIELDS)
                            if new_file:
                                writer.writeheader()
                                new_file = False
                            writer.writerow(row)
                        print(f"   {variant:7s} mask {row['mask']:>16}  build {row['build_ok']}  {verdicts}  "
                              f"{row['wall_s']}s", flush=True)

                if task.source_fault:
                    with faulted((root,), task.source_fault):
                        run_variants()
                else:
                    run_variants()
            finally:
                close_nodes(nodes)
                restore(root)
            write_summary()
    finally:
        write_summary()
        ray.shutdown()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--piton-root", required=True)
    ap.add_argument("--plan", action="store_true", help="write resim_plan.csv from designs.csv and exit")
    ap.add_argument("--summary", action="store_true", help="rewrite resim.csv from resim_runs.csv and exit")
    args = ap.parse_args()
    if args.summary:
        write_summary()
        return 0
    if args.plan:
        make_plan()
        return 0
    return run_items(args.piton_root)


if __name__ == "__main__":
    sys.exit(main())
