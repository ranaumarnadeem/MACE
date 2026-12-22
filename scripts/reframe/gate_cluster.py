"""Cluster-aware intervals for the build-only check's false-accept share in the gate ablation.

results/reframe/gate_ablation/designs.csv (gate_ablation.py) has one row per design record. A design repeats across
retries, replays, and runs, and the records of one run, one run database, or one task share a task, a method, and a
machine, so the records are not independent. This script reports the share of R1 (build only) accepts that R5 (the
full gate) rejects, over the records with an R5 verdict, as access_numbers.py counts it:

    record         each record: 845 of 2,870 in the paper
    design         each distinct design once: R1 accepted it when it accepted any of its records, and the design is a
                   false accept when R5 rejected one of those (276 of 454 in the paper)
    first_record   each distinct design once, by its first record only (earliest run start, then iteration, then
                   the order of designs.csv); the design counts when R1 accepted that record
    first_record_file_order   the same, with the first record taken in the order of designs.csv

Each share gets a 95% percentile interval from a cluster bootstrap that resamples whole clusters with replacement
(RESAMPLES resamples, seed SEED): runs, run database files, or suite tasks. A design-level unit belongs to the cluster
of the record that admits it (its first R1-accepted record, or its first record), so it counts once per draw of that
cluster and the estimate on the original sample is the published share. Only clusters with at least one unit of a
statistic are resampled for it. The Wilson interval beside it treats the units as independent; design_effect is the
squared ratio of the bootstrap standard error to the independent one.

designs.csv keeps a database's file name, and five names occur at two paths under runs/eval_backup. A record's
database file is the first one, in gate_ablation.POPULATION order, that holds its run, as gate_ablation.py reads
them; its run start time comes from there.

Run, in WSL, from the repo root (needs numpy):
    python scripts/reframe/gate_cluster.py
Writes results/reframe/gate_ablation/{cluster_ci.csv,cluster_ci_README.md}.
"""

from __future__ import annotations

import csv
import math
import sqlite3
import subprocess
import sys
from datetime import date
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gate_ablation as ga  # noqa: E402
from access_numbers import wilson  # noqa: E402  (stats.wilson imports mace)

OUT = ga.OUT
RESAMPLES = 10_000
SEED = 20261220
LEVELS = ("run", "database", "task")


def run_locations() -> dict[str, tuple[str, float]]:
    """{run id: (database path under runs/eval_backup, start time)}, first database in population order."""
    out: dict[str, tuple[str, float]] = {}
    for path in ga.population_dbs():
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            if not con.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'runs'").fetchone():
                continue  # an empty database in the population
            for run_id, started in con.execute("SELECT run_id, started_at FROM runs"):
                out.setdefault(run_id, (str(path.relative_to(ga.BACKUP)), float(started) if started is not None
                                        else math.inf))
        finally:
            con.close()
    return out


def bootstrap(units: list[tuple[str, int]], seed: int) -> dict:
    """Share of units with y = 1, and its cluster-bootstrap interval; *units* are (cluster, y)."""
    clusters = sorted({c for c, _ in units})
    index = {c: i for i, c in enumerate(clusters)}
    num, den = np.zeros(len(clusters)), np.zeros(len(clusters))
    for c, y in units:
        num[index[c]] += y
        den[index[c]] += 1
    rng = np.random.default_rng(seed)
    shares = []
    for start in range(0, RESAMPLES, 1000):
        draw = rng.integers(0, len(clusters), size=(min(1000, RESAMPLES - start), len(clusters)))
        shares.append(num[draw].sum(axis=1) / den[draw].sum(axis=1))
    s = np.concatenate(shares)
    k, n = int(num.sum()), int(den.sum())
    p = k / n
    se_ind = math.sqrt(p * (1 - p) / n)
    se_boot = float(s.std(ddof=1))
    lo, hi = np.percentile(s, [2.5, 97.5])
    return {"clusters": len(clusters), "units": n, "false_accepts": k, "share": p, "ci_low": float(lo),
            "ci_high": float(hi), "se_bootstrap": se_boot, "se_independent": se_ind,
            "design_effect": (se_boot / se_ind) ** 2 if se_ind else math.nan}


def main() -> int:
    rows = [r for r in csv.DictReader(open(OUT / "designs.csv", newline="")) if r["R5"] in ("accept", "reject")]
    where = run_locations()
    missing = sorted({r["run_id"] for r in rows if r["run_id"] not in where})
    if missing:
        raise SystemExit(f"{len(missing)} runs of designs.csv are in no population database: {missing[:5]}")
    for i, r in enumerate(rows):
        r["order"] = i
        r["db_path"], r["started"] = where[r["run_id"]]
        r["cluster_run"], r["cluster_database"], r["cluster_task"] = r["run_id"], r["db_path"], r["run_task"]
        if Path(r["db_path"]).name != r["db"]:
            raise SystemExit(f"run {r['run_id']}: designs.csv names {r['db']}, the population gives {r['db_path']}")
    chrono = sorted(rows, key=lambda r: (r["started"], int(r["iteration"]), r["order"]))
    unknown_start = sum(1 for r in rows if r["started"] == math.inf)

    def first_per_design(ordered: list[dict], keep) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for r in ordered:
            if keep(r):
                out.setdefault(r["design"], r)
        return out

    r1 = [r for r in rows if r["R1"] == "accept"]
    fa_designs = {r["design"] for r in r1 if r["R5"] == "reject"}
    first_r1 = first_per_design(chrono, lambda r: r["R1"] == "accept")
    first_any = first_per_design(chrono, lambda r: True)
    first_file = first_per_design(rows, lambda r: True)
    stats = {
        "record": [(r, int(r["R5"] == "reject")) for r in r1],
        "design": [(r, int(d in fa_designs)) for d, r in first_r1.items()],
        "first_record": [(r, int(r["R5"] == "reject")) for r in first_any.values() if r["R1"] == "accept"],
        "first_record_file_order": [(r, int(r["R5"] == "reject")) for r in first_file.values() if r["R1"] == "accept"],
    }
    out = []
    for statistic, units in stats.items():
        k, n = sum(y for _, y in units), len(units)
        wl, wh = wilson(k, n)
        for level in LEVELS:
            res = bootstrap([(r[f"cluster_{level}"], y) for r, y in units], SEED)
            out.append({"statistic": statistic, "cluster": level, **res, "wilson_low": wl, "wilson_high": wh,
                        "resamples": RESAMPLES, "seed": SEED})
    fields = list(out[0])
    with open(OUT / "cluster_ci.csv", "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        for row in out:
            writer.writerow({k: (f"{v:.4f}" if isinstance(v, float) else v) for k, v in row.items()})

    pct = lambda x: f"{100 * x:.1f}%"  # noqa: E731
    table = "\n".join(
        f"| {r['statistic']} | {r['cluster']} | {r['clusters']} | {r['false_accepts']}/{r['units']} | {pct(r['share'])} "
        f"| {pct(r['ci_low'])} to {pct(r['ci_high'])} | {pct(r['wilson_low'])} to {pct(r['wilson_high'])} "
        f"| {r['design_effect']:.1f} |" for r in out)
    paths = sorted({r["db_path"] for r in rows})
    commit = subprocess.run(["git", "-C", str(ga.REPO), "rev-parse", "--short", "HEAD"], capture_output=True,
                            text=True).stdout.strip()
    (OUT / "cluster_ci_README.md").write_text(
        "# Gate ablation: cluster-aware intervals\n\n"
        f"Date: {date.today().isoformat()}  \nCommit: {commit or 'unknown'}  \n"
        f"Command: `python scripts/reframe/gate_cluster.py` (in WSL, from the repo root; numpy {np.__version__})\n\n"
        f"Inputs: `designs.csv`, {len(rows):,} records with an R5 verdict, {len({r['design'] for r in rows})} distinct "
        f"designs, {len({r['run_id'] for r in rows})} runs, {len({r['db'] for r in rows})} database file names "
        f"({len(paths)} database files), {len({r['run_task'] for r in rows})} tasks. Runs with no start time: "
        f"{unknown_start}. The statistics, the clusters, and the bootstrap are defined in the docstring of "
        "`scripts/reframe/gate_cluster.py`.\n\n"
        f"Share of R1 accepts that R5 rejects. Bootstrap: {RESAMPLES:,} resamples of whole clusters, seed {SEED}, "
        "95% percentile interval. Wilson: the units taken as independent.\n\n"
        "| Statistic | Cluster | Clusters | False accepts | Share | Bootstrap 95% | Wilson 95% | Design effect |\n"
        "|---|---|---|---|---|---|---|---|\n" + table + "\n"
    )
    for r in out:
        print({k: (round(v, 4) if isinstance(v, float) else v) for k, v in r.items()})
    print("database files:", len(paths), "names:", len({r["db"] for r in rows}), "no start time:", unknown_start)
    return 0


if __name__ == "__main__":
    sys.exit(main())
