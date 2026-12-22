"""Verilator line coverage of PicoRV32 under the five gate programs and under all 46 programs.

Builds the unmutated 2x2 PicoRV32 design of the mutation runs with `--coverage-line` and runs the 46 programs of
mutation_pico_unseen.py's gate (the five gate programs, then the 41 instruction tests), each as its own run with its
own coverage.dat. verilator_coverage then merges the first five and all 46, and the lines of picorv32.v that ran are
counted. A line counts as covered when any tile ran it.

It also joins the result to the 100 mutants: whether each mutant's line ran, and whether the mutant was killed.

Run, in WSL, from the repo root:
    MAKEFLAGS=-j1 python scripts/reframe/coverage_pico.py --piton-root ~/runs/mace/openpiton-val --keep ~/runs/mace/coverage_pico
"""

from __future__ import annotations

import argparse
import collections
import csv
import dataclasses
import glob
import shutil
import subprocess
import sys
import time
from pathlib import Path

from mutation_pico import CORE, MUTANTS, OUT, PROGRAMS, REPO, RESULTS, TEMPLATE, read_core
from mutation_pico_isa import ISA_RESULTS, rows_of
from mutation_pico_unseen import gate_programs

COVERAGE = "/usr/bin/verilator_coverage"
SUMMARY = OUT / "coverage_pico.csv"
BY_MUTANT = OUT / "coverage_pico_mutants.csv"
UNSEEN = OUT / "mutation_pico_unseen.csv"


def read_info(path: Path) -> tuple[dict[int, int], dict[str, tuple[int, int]]]:
    """(hits per line of picorv32.v, (lines hit, lines instrumented) per source file) from an lcov .info file."""
    core: dict[int, int] = collections.defaultdict(int)
    files: dict[str, dict[int, int]] = collections.defaultdict(lambda: collections.defaultdict(int))
    source = ""
    for line in open(path):
        if line.startswith("SF:"):
            source = line[3:].strip()
        elif line.startswith("DA:"):
            number, count = line[3:].split(",")[:2]
            files[source][int(number)] += int(count)
            if source.endswith(CORE):
                core[int(number)] += int(count)
    totals = {s: (sum(c > 0 for c in d.values()), len(d)) for s, d in files.items()}
    return dict(core), totals


def write_info(dats: list[Path], out: Path) -> None:
    subprocess.run([COVERAGE, "--write-info", str(out), *map(str, dats)], check=True, capture_output=True)


def run(root_arg: str, keep: Path) -> int:
    import ray

    from mace.baselines.expert import expert_task
    from mace.eval.runner import clear_build_cache
    from mace.eval.source_faults import restore
    from mace.eval.suite import load_suite
    from mace.integrator import close_nodes, integrate_parallel, open_nodes
    from mace.spec import LoopOptions

    root = str(Path(root_arg).expanduser().resolve())
    restore(root)
    if rows_of(MUTANTS)[0]["core_sha256"] != read_core(root)[2]:
        raise SystemExit(f"{CORE} in {root} is not the unmutated core")
    programs = gate_programs()
    suite = {}
    for path in sorted(glob.glob(str(REPO / "examples" / "eval" / "tasks*.yaml"))):
        for t in load_suite(path):
            suite.setdefault(t.id, t)
    task = suite[TEMPLATE]
    design = expert_task(config_rtl=task.expert_config_rtl or None)
    dat_dir = keep / "dat"
    dat_dir.mkdir(parents=True, exist_ok=True)
    clear_build_cache(root)
    ray.init(address="local", resources={"openpiton": 1}, include_dashboard=False)
    nodes = open_nodes((root,))
    started = time.monotonic()
    try:
        spec = dataclasses.replace(task.spec(), openpiton_tests=False, workloads=programs, workload_args=(), coverage=True)
        r = integrate_parallel((root,), spec, (design,), None, nodes=nodes, options=LoopOptions(task_prompts=False),
                               deadline=time.monotonic() + spec.budget.max_wall_s * len(programs))[0]
        print(f"build {r.build.success} {r.build.wall_time_s:.0f}s, {len(r.runs)} runs, passed {r.passed}", flush=True)
        if not r.passed or len(r.runs) != len(programs):
            raise SystemExit("the unmutated design must pass all programs")
        for q in r.runs:
            src = Path(q.run_dir) / "coverage.dat"
            if not src.exists():
                raise SystemExit(f"{q.test}: no coverage.dat in {q.run_dir}")
            shutil.copy(src, dat_dir / f"{q.test}.dat")
    finally:
        close_nodes(nodes)
        clear_build_cache(root)
        ray.shutdown()
    print(f"runs done in {time.monotonic() - started:.0f}s", flush=True)
    report(keep)
    return 0


def report(keep: Path) -> None:
    programs = gate_programs()
    dat = {p: keep / "dat" / f"{p}.dat" for p in programs}
    sets = {"five gate programs": list(PROGRAMS), "all 46 programs": list(programs)}
    sets.update({p: [p] for p in programs})
    rows, hit_sets = [], {}
    for name, members in sets.items():
        info = keep / f"{name.replace(' ', '_')}.info"
        write_info([dat[p] for p in members], info)
        core, totals = read_info(info)
        design_hit = sum(h for h, _ in totals.values())
        design_all = sum(n for _, n in totals.values())
        hit = {n for n, c in core.items() if c > 0}
        hit_sets[name] = hit
        rows.append({"set": name, "programs": len(members), "core_lines_hit": len(hit), "core_lines": len(core),
                     "core_percent": round(100 * len(hit) / len(core), 1), "design_lines_hit": design_hit,
                     "design_lines": design_all, "design_percent": round(100 * design_hit / design_all, 1)})
        if name in ("five gate programs", "all 46 programs"):
            print(rows[-1], flush=True)
            # Keep picorv32.v's own records, with the path relative to the checkout: the whole-design .info files
            # stay in --keep.
            with open(info) as src, open(OUT / f"coverage_pico_{name.split()[0]}.info", "w") as dst:
                record, take = [], False
                for line in src:
                    if line.startswith("SF:"):
                        take = line.strip().endswith(CORE)
                        line = f"SF:{CORE}\n" if take else line
                    record.append(line)
                    if line.startswith("end_of_record"):
                        if take:
                            dst.writelines(record)
                        record, take = [], False
    with open(SUMMARY, "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)

    core_lines = set(read_info(keep / "all_46_programs.info")[0])
    first = {r["id"]: r for r in rows_of(RESULTS) if r["id"] != "M000"}
    again = {r["id"]: r for r in rows_of(ISA_RESULTS) if r["id"] != "M000"}
    unseen = {r["id"]: r for r in rows_of(UNSEEN) if r["id"] != "M000"}
    out = []
    for m in rows_of(MUTANTS):
        i, line = m["id"], int(m["line"])
        if i in first:
            five = first[i]["status"] == "killed"
            all46 = five or again.get(i, {}).get("status") == "killed"
            batch = "first 60"
        elif i in unseen:
            five = unseen[i]["killed_by_five"] == "True"
            all46 = unseen[i]["status"] == "killed"
            batch = "unseen 40"
        else:
            continue
        out.append({"id": i, "batch": batch, "region": m["region"], "operator": m["operator"], "line": line,
                    "instrumented": line in core_lines, "covered_five": line in hit_sets["five gate programs"],
                    "covered_46": line in hit_sets["all 46 programs"], "killed_five": five, "killed_46": all46})
    with open(BY_MUTANT, "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(out[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(out)
    for gate, cov, kill in (("five", "covered_five", "killed_five"), ("46", "covered_46", "killed_46")):
        table = collections.Counter((r["instrumented"], r[cov], r[kill]) for r in out)
        print(f"{gate} programs: (instrumented, line ran, killed) -> mutants", dict(sorted(table.items())), flush=True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--piton-root")
    ap.add_argument("--keep", required=True, help="directory for the coverage.dat and whole-design .info files")
    ap.add_argument("--report-only", action="store_true", help="rebuild the tables from the files in --keep")
    args = ap.parse_args()
    keep = Path(args.keep).expanduser()
    if args.report_only:
        report(keep)
        return 0
    if not args.piton_root:
        ap.error("--piton-root is required unless --report-only is given")
    return run(args.piton_root, keep)


if __name__ == "__main__":
    sys.exit(main())
