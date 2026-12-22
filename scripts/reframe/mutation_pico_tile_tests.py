"""Runs MACE's per-tile store and atomic tests (mace.workloads.PICO_TILE_TESTS) on the unmutated PicoRV32 core, and
reruns the four mutants that the gate missed without them.

mutation_pico_one_tile.py found that a 2x2 gate without OpenPiton's store and atomic tests misses M068, M013, M071, and
M072. A mesh's gate now ends with the two tile tests, in which each tile stores and updates only words of its own.
Each row goes through MACE's own gate path:

- M000-2x2: the unmutated design with the 2x2 gate. Each worker runs it first and stops if it fails.
- The four mutants with the same gate.
- M000-1x1: the unmutated design with the 1x1 gate and the two tile tests.
- M000-4x2 and M000-4x4: the unmutated design with each mesh's gate. OpenPiton's store tests fail on these meshes.

Run, in WSL or on a VM, from the repo root (resumable), one process per OpenPiton checkout:
    MAKEFLAGS=-j1 python scripts/reframe/mutation_pico_tile_tests.py --piton-root ~/op0 --out ~/out --worker 0 --workers 3
    python scripts/reframe/mutation_pico_tile_tests.py --summary --out ~/out
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from mutation_pico import OUT, PROGRAMS, wilson
from mutation_pico_isa import rows_of
from mutation_pico_one_tile import CONTROL, affected, run_rows

# Killed and built per set of mutants under the gate without the tile tests (mutation_pico_one_tile.py).
BEFORE = {"isa": ("the 60", 50, 60), "unseen": ("the 40", 23, 40)}


def items(worker: int = 0, workers: int = 1) -> list:
    """This worker's rows: the 2x2 control, then every workers-th of the rest, longest first."""
    from mace.workloads import PICO_TILE_TESTS

    tag = f"-w{worker}" if workers > 1 else ""
    rest = [({"id": f"M000-{x}x{y}", **CONTROL}, (x, y), PROGRAMS) for x, y in ((4, 4), (4, 2))]
    rest += [({"id": "M000-1x1", **CONTROL}, (1, 1), (*PROGRAMS, *PICO_TILE_TESTS))]
    rest += [(m, (2, 2), PROGRAMS) for m in affected()]
    return [({"id": f"M000-2x2{tag}", **CONTROL}, (2, 2), PROGRAMS), *rest[worker::workers]]


def summarize(out_dir: Path) -> None:
    rows = [r for p in sorted(out_dir.glob("mutation_pico_tile_tests*.csv")) for r in rows_of(p)]
    for r in rows:
        print(f"{r['id']:11s} {r['stage']:7s} {r['mesh']} -> {r['status']} {r['failed_program']} {r['fail_verdict']} "
              f"({r['programs_run']} of {r['programs']} programs, build {r['build_s']} s, {r['wall_s']} s)")
    for stage, (name, killed, built) in BEFORE.items():
        k = killed + sum(r["stage"] == stage and r["status"] == "killed" for r in rows)
        low, high = wilson(k, built)
        print(f"{name}: {killed} -> {k} of {built} = {100 * k / built:.1f}% (95% Wilson {100 * low:.1f} to "
              f"{100 * high:.1f}); the gate's other survivors did not run the tile tests")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--piton-root")
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--worker", type=int, default=0)
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--list", action="store_true", help="print this worker's rows and stop")
    ap.add_argument("--summary", action="store_true")
    args = ap.parse_args()
    out_dir = Path(args.out).expanduser()
    if args.summary:
        summarize(out_dir)
        return 0
    if args.list:
        for m, mesh, workloads in items(args.worker, args.workers):
            print(m["id"], f"{mesh[0]}x{mesh[1]}", " ".join(workloads))
        return 0
    if not args.piton_root:
        ap.error("--piton-root is required unless --summary or --list is given")
    out_dir.mkdir(parents=True, exist_ok=True)
    name = f"mutation_pico_tile_tests_{args.worker}.csv" if args.workers > 1 else "mutation_pico_tile_tests.csv"
    return run_rows(args.piton_root, items(args.worker, args.workers), out_dir / name)


if __name__ == "__main__":
    sys.exit(main())
