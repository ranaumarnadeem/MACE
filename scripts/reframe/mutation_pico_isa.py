"""The mutants that survived mutation_pico.py, run again with all of OpenPiton's PicoRV32 instruction tests in the gate.

mutation_pico.py ran the five gate programs of the main suite on each mutant. This script takes the mutants that passed
them and runs the rest of piton/verif/diag/assembly/riscv/pico/ on each: one short program per RV32IMA instruction. The
set is every program in that directory that the unmutated design passes, in alphabetical order; none is chosen by the
mutant it might catch. A mutant is killed when one of them fails on some tile. The other mutants keep their first result,
since a gate with more programs still holds the five.

The build, the mesh, and the gate path are mutation_pico.py's own. Each program of the unmutated design runs by itself
first (row M000), and a program that does not pass there leaves the set.

Run, in WSL, from the repo root (resumable):
    MAKEFLAGS=-j1 python scripts/reframe/mutation_pico_isa.py --piton-root ~/runs/mace/openpiton-val
    python scripts/reframe/mutation_pico_isa.py --summary
"""

from __future__ import annotations

import argparse
import collections
import contextlib
import csv
import dataclasses
import json
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from mutation_pico import CORE, MUTANTS, OUT, PROGRAMS, REPO, RESULTS, TEMPLATE, Site, read_core, unique_edit, wilson
from tile_sweep import transcript

DIAGS = "piton/verif/diag/assembly/riscv/pico"
ISA_RESULTS = OUT / "mutation_pico_isa.csv"
ISA_SET = OUT / "mutation_pico_isa_programs.json"
FIELDS = ["id", "region", "operator", "line", "original", "mutated", "utc", "commit", "build_ok", "build_s", "status",
          "programs_run", "failed_program", "fail_verdict", "fail_good_tiles", "fail_timeout_slots", "fail_bad_slots",
          "fail_reason", "wall_s"]


def rows_of(path: Path) -> list[dict]:
    return list(csv.DictReader(open(path, newline=""))) if path.exists() else []


def run(root_arg: str, only: list[str] | None) -> int:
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
    mutants = {m["id"]: m for m in rows_of(MUTANTS)}
    if next(iter(mutants.values()))["core_sha256"] != digest:
        raise SystemExit(f"{CORE} in {root} is not the file the mutant list was made from")
    survivors = [r["id"] for r in rows_of(RESULTS) if r["status"] == "survived" and r["id"] != "M000"]
    survivors.sort(key=lambda i: int(mutants[i]["rank"]))
    if only:
        survivors = [i for i in survivors if i in only]
    done = {r["id"] for r in rows_of(ISA_RESULTS)}
    candidates = sorted(p.name for p in (Path(root) / DIAGS).glob("*.S") if p.name not in PROGRAMS)
    task = next(t for t in load_suite(str(REPO / "examples" / "eval" / "tasks.yaml")) if t.id == TEMPLATE)
    design = expert_task(config_rtl=task.expert_config_rtl or None)
    commit = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"], capture_output=True,
                            text=True).stdout.strip()
    ray.init(address="local", resources={"openpiton": 1}, include_dashboard=False)

    def record(row: dict) -> None:
        new = not ISA_RESULTS.exists()
        with open(ISA_RESULTS, "a", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=FIELDS)
            if new:
                writer.writeheader()
            writer.writerow(row)

    def on_design(ident: str, edits: tuple, body) -> None:
        """Build the design with *edits* and hand *body* a gate function; the checkout is restored whatever happens."""
        started = time.monotonic()
        restore(root)
        clear_build_cache(root)
        nodes = open_nodes((root,))

        def gate(programs: tuple[str, ...]):
            spec = dataclasses.replace(task.spec(), openpiton_tests=False, workloads=programs, workload_args=())
            t0 = time.monotonic()
            return integrate_parallel((root,), spec, (design,), None, nodes=nodes, options=LoopOptions(task_prompts=False),
                                      deadline=t0 + spec.budget.max_wall_s * len(programs))[0]

        try:
            with faulted((root,), edits) if edits else contextlib.nullcontext():
                row = body(gate)
        finally:
            close_nodes(nodes)
            restore(root)
            clear_build_cache(root)
        row.update(id=ident, utc=datetime.now(timezone.utc).strftime("%F %T"), commit=commit,
                   wall_s=round(time.monotonic() - started, 1))
        record(row)
        print(f"{datetime.now():%F %T}    {ident} {row['status']} {row.get('failed_program', '')} "
              f"{row.get('fail_verdict', '')} after {row['programs_run']} programs, {row['wall_s']}s", flush=True)

    def baseline(gate) -> dict:
        verdicts, build = {}, None
        for program in candidates:
            r = gate((program,))
            build = build or r.build
            if not r.build.success:
                raise SystemExit("the unmutated design does not build")
            verdicts[program] = (r.runs[0].verdict or "none") if r.runs else "not run"
        ISA_SET.write_text(json.dumps({"directory": DIAGS, "gate_programs": list(PROGRAMS), "unmutated": verdicts}, indent=1) + "\n")
        kept = sum(v == "pass" for v in verdicts.values())
        print("left out:", {p: v for p, v in verdicts.items() if v != "pass"}, flush=True)
        return {"build_ok": True, "build_s": round(build.wall_time_s, 1), "status": "survived", "programs_run": kept}

    try:
        if "M000" not in done:
            on_design("M000", (), baseline)
        programs = tuple(p for p, v in json.loads(ISA_SET.read_text())["unmutated"].items() if v == "pass")
        print(f"{len(programs)} programs, {len([i for i in survivors if i not in done])} mutants to run", flush=True)
        for ident in survivors:
            if ident in done:
                continue
            m = mutants[ident]
            original = lines[int(m["line"]) - 1]
            if original.strip() != m["original"]:
                raise SystemExit(f"{ident}: line {m['line']} no longer reads {m['original']!r}")
            indent = original[: len(original) - len(original.lstrip())]
            edit = unique_edit(text, lines, Site(int(m["line"]), 0, m["operator"], m["subtype"], original, indent + m["mutated"]))
            print(f"{datetime.now():%F %T} {ident} {m['region']} line {m['line']}: {m['mutated']}", flush=True)

            def body(gate) -> dict:
                r = gate(programs)
                row = {k: m[k] for k in ("region", "operator", "line", "original", "mutated")}
                row.update(build_ok=r.build.success, build_s=round(r.build.wall_time_s, 1), programs_run=len(r.runs))
                if not r.build.success:
                    row["status"] = "build_failed"
                elif r.passed:
                    row["status"] = "survived"
                else:
                    failed = r.runs[-1]
                    if failed.verdict is None:
                        raise SystemExit(f"{ident}: {failed.test} gave no verdict; stopping\n{(failed.stdout + failed.stderr)[-1500:]}")
                    seen = transcript(failed.run_dir, failed.sim_log_tail)
                    row.update(status="killed", failed_program=failed.test, fail_verdict=failed.verdict,
                               fail_good_tiles=seen["good_tiles"], fail_timeout_slots=seen["timeout_slots"],
                               fail_bad_slots=seen["bad_slots"], fail_reason=seen["fail_reason"])
                return row

            on_design(ident, (edit,), body)
        print("all done", flush=True)
    finally:
        ray.shutdown()
    return 0


def summarize() -> None:
    first = [r for r in rows_of(RESULTS) if r["id"] != "M000"]
    again = {r["id"]: r for r in rows_of(ISA_RESULTS) if r["id"] != "M000"}
    killed = sum(r["status"] == "killed" for r in first)
    more = sum(r["status"] == "killed" for r in again.values())
    n = len(first)
    for name, k in (("five gate programs", killed), ("with the instruction tests", killed + more)):
        low, high = wilson(k, n)
        print(f"{name}: {k}/{n} = {100 * k / n:.1f}% (95% Wilson {100 * low:.1f} to {100 * high:.1f})")
    waiting = [r["id"] for r in first if r["status"] == "survived" and r["id"] not in again]
    print("rerun:", len(again), "still to run:", len(waiting))
    print("killed by:", dict(collections.Counter(r["failed_program"] for r in again.values() if r["status"] == "killed")))
    print("still survive:", " ".join(i for i, r in again.items() if r["status"] != "killed"))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--piton-root")
    ap.add_argument("--only", nargs="*", help="run only these mutant ids")
    ap.add_argument("--summary", action="store_true")
    args = ap.parse_args()
    if args.summary:
        summarize()
        return 0
    if not args.piton_root:
        ap.error("--piton-root is required unless --summary is given")
    return run(args.piton_root, args.only)


if __name__ == "__main__":
    sys.exit(main())
