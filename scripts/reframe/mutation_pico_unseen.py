"""The 40 mutants that mutation_pico.py never ran, scored with the five gate programs and the 41 instruction tests.

mutation_pico.py drew 100 mutants and ran the 60 of lowest rank. The 41 instruction tests (mutation_pico_isa.py) were
added after the survivors of those 60 were known, so the score on the 60 is no fair measure of them. Neither the tests
nor the rule that chose them has seen the other 40. This script runs those 40 with one gate: the five programs in suite
order, then the 41 tests in alphabetical order. The gate stops at the first failing program, so a mutant that one of the
five kills gives the same result as in a five-program gate, and one run yields both scores.

Row M000 runs the unmutated design through the whole gate first, on each worker's checkout; if a program fails there,
the worker stops.

Run, in WSL or on a VM, from the repo root (resumable), one process per OpenPiton checkout:
    MAKEFLAGS=-j1 python scripts/reframe/mutation_pico_unseen.py --piton-root ~/op0 --out ~/out --worker 0 --workers 3
    python scripts/reframe/mutation_pico_unseen.py --summary --out ~/out
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import csv
import dataclasses
import glob
import json
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from mutation_pico import CORE, MUTANTS, OUT, PROGRAMS, REPO, RESULTS, TEMPLATE, Site, read_core, unique_edit, wilson
from mutation_pico_isa import ISA_SET, rows_of
from tile_sweep import transcript

FIELDS = ["id", "rank", "region", "operator", "subtype", "line", "original", "mutated", "utc", "commit", "worker",
          "build_ok", "build_s", "status", "programs_run", "failed_program", "killed_by_five", "fail_verdict",
          "fail_good_tiles", "fail_timeout_slots", "fail_bad_slots", "fail_reason", "wall_s"]


def unseen() -> list[dict]:
    ran = {r["id"] for r in rows_of(RESULTS)}
    left = [m for m in rows_of(MUTANTS) if m["id"] not in ran]
    return sorted(left, key=lambda m: int(m["rank"]))


def gate_programs() -> tuple[str, ...]:
    tests = sorted(p for p, v in json.loads(ISA_SET.read_text())["unmutated"].items() if v == "pass")
    return PROGRAMS + tuple(tests)


def run(root_arg: str, out_dir: Path, worker: int, workers: int) -> int:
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
    programs = gate_programs()
    mine = unseen()[worker::workers]
    out = out_dir / f"mutation_pico_unseen_{worker}.csv"
    out.parent.mkdir(parents=True, exist_ok=True)
    done = {r["id"] for r in rows_of(out)}
    suite = {}
    for path in sorted(glob.glob(str(REPO / "examples" / "eval" / "tasks*.yaml"))):
        for t in load_suite(path):
            suite.setdefault(t.id, t)
    task = suite[TEMPLATE]
    design = expert_task(config_rtl=task.expert_config_rtl or None)
    commit = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"], capture_output=True,
                            text=True).stdout.strip()
    print(f"worker {worker}: {len(programs)} programs, {len(mine)} mutants, {len(done)} rows done", flush=True)
    ray.init(address="local", resources={"openpiton": 1}, include_dashboard=False)
    baseline = {"id": "M000", "rank": "0", "region": "", "operator": "", "subtype": "", "line": "", "original": "",
                "mutated": ""}
    try:
        for m in [baseline, *mine]:
            if m["id"] in done:
                continue
            if m["id"] == "M000":
                edits = ()
            else:
                original = lines[int(m["line"]) - 1]
                if original.strip() != m["original"]:
                    raise SystemExit(f"{m['id']}: line {m['line']} no longer reads {m['original']!r}")
                indent = original[: len(original) - len(original.lstrip())]
                edits = (unique_edit(text, lines, Site(int(m["line"]), 0, m["operator"], m["subtype"], original,
                                                       indent + m["mutated"])),)
            print(f"{datetime.now():%F %T} {m['id']} (rank {m['rank']}) {m['region']} line {m['line']}: "
                  f"{m['mutated'] or 'unmutated'}", flush=True)
            started = time.monotonic()
            restore(root)
            clear_build_cache(root)
            nodes = open_nodes((root,))
            row = {k: m[k] for k in ("id", "rank", "region", "operator", "subtype", "line", "original", "mutated")}
            try:
                with faulted((root,), edits) if edits else contextlib.nullcontext():
                    spec = dataclasses.replace(task.spec(), openpiton_tests=False, workloads=programs, workload_args=())
                    r = integrate_parallel((root,), spec, (design,), None, nodes=nodes,
                                           options=LoopOptions(task_prompts=False),
                                           deadline=time.monotonic() + spec.budget.max_wall_s * len(programs))[0]
                    row.update(build_ok=r.build.success, build_s=round(r.build.wall_time_s, 1), programs_run=len(r.runs))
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
                        row.update(status="killed", failed_program=failed.test,
                                   killed_by_five=str(failed.test in PROGRAMS), fail_verdict=failed.verdict,
                                   fail_good_tiles=seen["good_tiles"], fail_timeout_slots=seen["timeout_slots"],
                                   fail_bad_slots=seen["bad_slots"], fail_reason=seen["fail_reason"])
            finally:
                close_nodes(nodes)
                restore(root)
                clear_build_cache(root)
            row.update(utc=datetime.now(timezone.utc).strftime("%F %T"), commit=commit, worker=worker,
                       wall_s=round(time.monotonic() - started, 1))
            new = not out.exists()
            with open(out, "a", newline="") as fh:
                writer = csv.DictWriter(fh, fieldnames=FIELDS)
                if new:
                    writer.writeheader()
                writer.writerow(row)
            print(f"{datetime.now():%F %T}    {m['id']} {row['status']} {row.get('failed_program', '')} "
                  f"{row.get('fail_verdict', '')} after {row['programs_run']} programs, {row['wall_s']}s", flush=True)
            if m["id"] == "M000" and row["status"] != "survived":
                raise SystemExit("the unmutated design does not pass the whole gate; stopping")
        print(f"{datetime.now():%F %T} worker {worker} finished {len(mine)} mutants", flush=True)
    finally:
        ray.shutdown()
    return 0


def summarize(out_dir: Path) -> None:
    rows = [r for p in sorted(out_dir.glob("mutation_pico_unseen_*.csv")) for r in rows_of(p)]
    control = [r for r in rows if r["id"] == "M000"]
    rows = [r for r in rows if r["id"] != "M000"]
    print("controls:", [(r["worker"], r["status"], r["programs_run"]) for r in control])
    print("mutants:", len(rows), "of", len(unseen()), dict(collections.Counter(r["status"] for r in rows)))
    built = [r for r in rows if r["status"] != "build_failed"]
    by_five = sum(r["killed_by_five"] == "True" for r in built)
    by_all = sum(r["status"] == "killed" for r in built)
    for name, k in (("five gate programs", by_five), ("five programs and the instruction tests", by_all)):
        low, high = wilson(k, len(built))
        print(f"{name}: {k}/{len(built)} = {100 * k / max(1, len(built)):.1f}% (95% Wilson {100 * low:.1f} to {100 * high:.1f})")
    print("killed by:", dict(collections.Counter(r["failed_program"] for r in built if r["status"] == "killed")))
    print("survivors:", " ".join(f"{r['id']}({r['region']} {r['line']})" for r in built if r["status"] == "survived"))
    for region in sorted({r["region"] for r in built}):
        g = [r for r in built if r["region"] == region]
        print(f"   {region:18s} {len(g):2d} mutants, five {sum(r['killed_by_five'] == 'True' for r in g):2d}, "
              f"all {sum(r['status'] == 'killed' for r in g):2d}")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--piton-root")
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--worker", type=int, default=0)
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--list", action="store_true", help="print this worker's mutants and the gate, and stop")
    ap.add_argument("--summary", action="store_true")
    args = ap.parse_args()
    out_dir = Path(args.out).expanduser()
    if args.summary:
        summarize(out_dir)
        return 0
    if args.list:
        print(len(gate_programs()), "programs:", " ".join(gate_programs()))
        mine = unseen()[args.worker :: args.workers]
        print(len(mine), "mutants:", " ".join(f"{m['id']}/{m['rank']}" for m in mine))
        return 0
    if not args.piton_root:
        ap.error("--piton-root is required unless --summary or --list is given")
    return run(args.piton_root, out_dir, args.worker, args.workers)


if __name__ == "__main__":
    sys.exit(main())
