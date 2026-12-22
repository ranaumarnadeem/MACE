"""Reruns the mutants that a test now kept to one tile killed, under the 2x2 gate without them.

mutation_pico_isa.py and mutation_pico_unseen.py ran the five gate programs, then 41 instruction tests that the
unmutated 2x2 design passes. Five of those tests store to fixed words that every tile shares (sb.S, sh.S, sw.S,
amoand_w.S, amominu_w.S), and mace.workloads now runs them on a single tile only (OPENPITON_PICO_ONE_TILE_TESTS). At
commit 770d651, a 2x2 gate was the five programs, then mace.workloads.openpiton_tests: 41 programs, in the old gate's
order with the five tests left out. A mutant that another program failed first keeps its result. This script reruns,
through MACE's own gate path, each mutant that one of the five tests failed first. Later commits end a mesh's gate
with PICO_TILE_TESTS, so a rerun now also runs them (mutation_pico_tile_tests.py).

Two controls run first: the unmutated design on 2x2 through the 2x2 gate (M000), and the unmutated design on 1x1
through the 1x1 gate, which adds the 12 one-tile tests (M000-1x1). The script stops if either fails.

Run, in WSL, from the repo root (resumable):
    MAKEFLAGS=-j1 python scripts/reframe/mutation_pico_one_tile.py --piton-root ~/runs/mace/openpiton-val
    python scripts/reframe/mutation_pico_one_tile.py --summary
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import dataclasses
import glob
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from mutation_pico import CORE, MUTANTS, OUT, PROGRAMS, REPO, TEMPLATE, Site, read_core, unique_edit, wilson
from mutation_pico_isa import ISA_RESULTS, rows_of
from tile_sweep import transcript

UNSEEN_RESULTS = OUT / "mutation_pico_unseen.csv"
RESULTS = OUT / "mutation_pico_one_tile.csv"
FIELDS = ["id", "stage", "region", "operator", "line", "original", "mutated", "old_failed_program", "mesh", "programs",
          "utc", "commit", "build_ok", "build_s", "status", "programs_run", "failed_program", "fail_verdict",
          "fail_good_tiles", "fail_timeout_slots", "fail_bad_slots", "fail_reason", "wall_s"]
# The scores this rerun corrects: (killed, built) per stage before it.
BEFORE = {"isa": (17, 26), "unseen": (26, 40), "all 100": (77, 100)}


def affected() -> list[dict]:
    """Mutants whose first failing program in the isa or unseen run is now a one-tile test."""
    from mace.workloads import OPENPITON_PICO_ONE_TILE_TESTS

    mutants = {m["id"]: m for m in rows_of(MUTANTS)}
    found = []
    for stage, path in (("isa", ISA_RESULTS), ("unseen", UNSEEN_RESULTS)):
        for r in rows_of(path):
            if r["id"] != "M000" and r["status"] == "killed" and r["failed_program"] in OPENPITON_PICO_ONE_TILE_TESTS:
                m = mutants[r["id"]]
                found.append({"id": r["id"], "stage": stage, "region": m["region"], "operator": m["operator"],
                              "subtype": m["subtype"], "line": m["line"], "original": m["original"],
                              "mutated": m["mutated"], "old_failed_program": r["failed_program"]})
    return found


def gate(spec, mesh: tuple[int, int]) -> tuple[str, ...]:
    from chia_openpiton.state_def import PitonConfig
    from mace.workloads import gate_programs

    return gate_programs(spec, PitonConfig(core="pico", x_tiles=mesh[0], y_tiles=mesh[1]))


CONTROL = {"stage": "control", "region": "", "operator": "", "subtype": "", "line": "", "original": "",
           "mutated": "", "old_failed_program": ""}


def run(root_arg: str) -> int:
    items = [({"id": "M000", **CONTROL}, (2, 2), PROGRAMS), ({"id": "M000-1x1", **CONTROL}, (1, 1), PROGRAMS)]
    items += [(m, (2, 2), PROGRAMS) for m in affected()]
    return run_rows(root_arg, items, RESULTS)


def run_rows(root_arg: str, items: list[tuple[dict, tuple[int, int], tuple[str, ...]]], results: Path) -> int:
    """Builds each item, (row, mesh, gate workloads), unmutated for an M000 row and mutated otherwise, runs its
    gate through integrate_parallel with the instruction tests on, and appends a row to *results*. Stops if an
    M000 row fails."""
    import ray

    from mace.baselines.expert import expert_task
    from mace.eval.runner import clear_build_cache
    from mace.eval.source_faults import faulted, restore
    from mace.eval.suite import load_suite
    from mace.integrator import close_nodes, integrate_parallel, open_nodes
    from mace.spec import LoopOptions

    root = str(Path(root_arg).expanduser().resolve())
    restore(root)
    text, lines, digest = read_core(root)
    if rows_of(MUTANTS)[0]["core_sha256"] != digest:
        raise SystemExit(f"{CORE} in {root} is not the file the mutant list was made from")
    suite = {}
    for path in sorted(glob.glob(str(REPO / "examples" / "eval" / "tasks*.yaml"))):
        for t in load_suite(path):
            suite.setdefault(t.id, t)
    task = suite[TEMPLATE]
    design = expert_task(config_rtl=task.expert_config_rtl or None)
    # A copy without .git (a VM's git archive) names its commit in MACE_COMMIT.
    commit = os.environ.get("MACE_COMMIT") or subprocess.run(
        ["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
    done = {r["id"] for r in rows_of(results)}
    print(f"{len(items)} rows, {len(done)} done", flush=True)
    ray.init(address="local", resources={"openpiton": 1}, include_dashboard=False)
    try:
        for m, mesh, workloads in items:
            if m["id"] in done:
                continue
            spec = dataclasses.replace(task.spec(), workloads=workloads, workload_args=(), openpiton_tests=True,
                                       target_mesh=mesh)
            programs = gate(spec, mesh)
            if m["id"].startswith("M000"):
                edits = ()
            else:
                original = lines[int(m["line"]) - 1]
                if original.strip() != m["original"]:
                    raise SystemExit(f"{m['id']}: line {m['line']} no longer reads {m['original']!r}")
                indent = original[: len(original) - len(original.lstrip())]
                edits = (unique_edit(text, lines, Site(int(m["line"]), 0, m["operator"], m["subtype"], original,
                                                       indent + m["mutated"])),)
            print(f"{datetime.now():%F %T} {m['id']} {mesh[0]}x{mesh[1]}, {len(programs)} programs: "
                  f"{m['mutated'] or 'unmutated'}", flush=True)
            started = time.monotonic()
            restore(root)
            clear_build_cache(root)
            nodes = open_nodes((root,))
            row = {k: m[k] for k in ("id", "stage", "region", "operator", "line", "original", "mutated",
                                     "old_failed_program")}
            row.update(mesh=f"{mesh[0]}x{mesh[1]}", programs=len(programs))
            try:
                with faulted((root,), edits) if edits else contextlib.nullcontext():
                    r = integrate_parallel((root,), spec, (design,), None, nodes=nodes,
                                           options=LoopOptions(task_prompts=False),
                                           deadline=time.monotonic() + spec.budget.max_wall_s * len(programs))[0]
                    row.update(build_ok=r.build.success, build_s=round(r.build.wall_time_s, 1),
                               programs_run=len(r.runs))
                    if not r.build.success:
                        row["status"] = "build_failed"
                    elif r.passed:
                        row["status"] = "survived"
                    else:
                        failed = r.runs[-1]
                        if failed.verdict is None:
                            raise SystemExit(f"{m['id']}: {failed.test} gave no verdict; stopping\n"
                                             f"{(failed.stdout + failed.stderr)[-1500:]}")
                        seen = transcript(failed.run_dir, failed.sim_log_tail)
                        row.update(status="killed", failed_program=failed.test, fail_verdict=failed.verdict,
                                   fail_good_tiles=seen["good_tiles"], fail_timeout_slots=seen["timeout_slots"],
                                   fail_bad_slots=seen["bad_slots"], fail_reason=seen["fail_reason"])
            finally:
                close_nodes(nodes)
                restore(root)
                clear_build_cache(root)
            row.update(utc=datetime.now(timezone.utc).strftime("%F %T"), commit=commit,
                       wall_s=round(time.monotonic() - started, 1))
            new = not results.exists()
            with open(results, "a", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=FIELDS)
                if new:
                    writer.writeheader()
                writer.writerow(row)
            print(f"{datetime.now():%F %T}    {m['id']} {row['status']} {row.get('failed_program', '')} "
                  f"{row.get('fail_verdict', '')} after {row['programs_run']} of {len(programs)} programs, "
                  f"{row['wall_s']}s", flush=True)
            if m["id"].startswith("M000") and row["status"] != "survived":
                raise SystemExit("the unmutated design does not pass the gate; stopping")
    finally:
        ray.shutdown()
    return 0


def summarize() -> None:
    rows = rows_of(RESULTS)
    for r in rows:
        print(f"{r['id']:9s} {r['stage']:7s} {r['mesh']} {r['old_failed_program'] or '-':12s} -> {r['status']} "
              f"{r['failed_program']} {r['fail_verdict']} ({r['programs_run']} of {r['programs']} programs)")
    lost = {stage: sum(r["stage"] == stage and r["status"] == "survived" for r in rows) for stage in ("isa", "unseen")}
    lost["all 100"] = lost["isa"] + lost["unseen"]
    for stage, (killed, built) in BEFORE.items():
        k = killed - lost[stage]
        low, high = wilson(k, built)
        print(f"{stage}: {killed} -> {k} of {built} = {100 * k / built:.1f}% (95% Wilson {100 * low:.1f} to "
              f"{100 * high:.1f})")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--piton-root")
    ap.add_argument("--list", action="store_true", help="print the mutants to rerun and the gates, and stop")
    ap.add_argument("--summary", action="store_true")
    args = ap.parse_args()
    if args.summary:
        summarize()
        return 0
    if args.list:
        from mace.spec import MaceSpec

        for mesh in ((2, 2), (1, 1)):
            spec = MaceSpec(core="pico", workloads=PROGRAMS, objective="o", target_mesh=mesh)
            print(f"{mesh[0]}x{mesh[1]}:", len(gate(spec, mesh)), "programs:", " ".join(gate(spec, mesh)))
        for m in affected():
            print(m["id"], m["stage"], m["region"], m["line"], m["old_failed_program"])
        return 0
    if not args.piton_root:
        ap.error("--piton-root is required unless --summary or --list is given")
    return run(args.piton_root)


if __name__ == "__main__":
    sys.exit(main())
