"""Numbers from workload_sweep.py: how the best cache design changes with the program.

Reads results/reframe/codesign/workload_sweep.csv and the matmul.c times in sweep.csv, over the 53 feasible designs that
keep the cache-set rule. Times are in thousands of clock cycles; a cycle is 500 ps.

    python scripts/reframe/workload_analysis.py [--runs workload_sweep_0.csv workload_sweep_1.csv]
"""

from __future__ import annotations

import argparse
import collections
import csv
import statistics
from pathlib import Path

from workload_sweep import KEEPS, design_rows

OUT = Path(__file__).resolve().parents[2] / "results" / "reframe" / "codesign"
PS_PER_KCYCLE = 500_000
NEW = ("stream_dot.c", "shared_table.c")


def ranks(values: list[float]) -> list[float]:
    order = sorted(range(len(values)), key=values.__getitem__)
    out = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        for k in range(i, j + 1):
            out[order[k]] = (i + j) / 2
        i = j + 1
    return out


def short(row: dict) -> str:
    kb = lambda c: f"{int(row[c + '_size']) // 1024}K/{row[c + '_assoc']}"
    return f"L1D {kb('l1d')} L1.5 {kb('l15')} L2 {kb('l2')}"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--runs", nargs="*", default=[str(OUT / "workload_sweep.csv")])
    runs = [r for p in ap.parse_args().runs for r in csv.DictReader(open(p, newline=""))]
    designs = design_rows()
    group = {d["design"]: d["group"] for d in designs}
    by = {(r["design"], r["program"]): r for r in runs}
    print("runs", len(runs), "distinct", len(by), "verdicts",
          dict(collections.Counter((group.get(r["design"], "?"), r["program"], r["verdict"]) for r in runs)))

    keep = [d for d in designs if d["group"] == KEEPS]
    default = keep[0]
    times = {"matmul.c": {d["design"]: int(d["sim_time"]) / PS_PER_KCYCLE for d in keep}}
    for program in NEW:
        times[program] = {d["design"]: int(by[d["design"], program]["sim_time"]) / PS_PER_KCYCLE for d in keep}
    info = {d["design"]: d for d in keep}
    best = {}
    for program, t in times.items():
        ordered = sorted(t, key=t.get)
        best[program] = ordered[0]
        within = sum(v <= 1.01 * t[ordered[0]] for v in t.values())
        ties = sum(v == t[ordered[0]] for v in t.values())
        print(f"\n{program}: default {t[default['design']]:.1f} ({t[default['design']] / t[ordered[0]]:.3f} x best), "
              f"worst {t[ordered[-1]] / t[ordered[0]]:.2f} x best, within 1%: {within}, equal to the best: {ties}, "
              f"better than the default: {sum(v < t[default['design']] for v in t.values())}")
        for d in ordered[:5] + ordered[-2:]:
            print(f"   {t[d]:8.2f}  {short(info[d])}")
    print("\ntime of each program's best design on the other programs, over that program's own best")
    for a, d in best.items():
        print(f"   best for {a:15s} {short(info[d]):36s}",
              {b: round(times[b][d] / min(times[b].values()), 3) for b in times})
    names = list(times)
    order = [d["design"] for d in keep]
    print("\nSpearman rank correlation of the designs' times")
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            print(f"   {a} and {b}: {statistics.correlation(ranks([times[a][d] for d in order]), ranks([times[b][d] for d in order])):.2f}")
    # The design with the lowest summed slowdown is the best single choice for the three programs together.
    mean = {d: statistics.geometric_mean(times[p][d] / min(times[p].values()) for p in names) for d in order}
    d = min(mean, key=mean.get)
    print(f"\nbest geometric mean slowdown: {short(info[d])} {mean[d]:.3f}, default {mean[default['design']]:.3f}",
          {p: round(times[p][d] / min(times[p].values()), 3) for p in names})
    print("\nmean time over best, by cache setting")
    for p in names:
        low = min(times[p].values())
        for cache in ("l1d", "l15", "l2"):
            cells = collections.defaultdict(list)
            for x in keep:
                cells[int(x[cache + "_size"]) // 1024, int(x[cache + "_assoc"])].append(times[p][x["design"]] / low)
            print(f"   {p:15s} {cache:4s}", {f"{s}K/{w}": f"{statistics.mean(v):.3f} (n={len(v)})" for (s, w), v in sorted(cells.items())})


if __name__ == "__main__":
    main()
