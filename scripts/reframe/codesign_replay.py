"""Replay search strategies on the co-design lookup table, and load MACE's recorded traces.

The table (results/reframe/codesign/sweep.csv, from codesign_sweep.py) holds the finish time of every feasible design of
`ariane-2x2-matmul-codesign`, so a strategy is replayed without a simulation: it proposes a design and the table
answers. An evaluation is one design the strategy spends a simulation on; a design the rules forbid (over the area
budget) costs a simulation only for the strategies that cannot see the rules, as noted below. Each stochastic strategy
runs for SEEDS seeds, EVALS evaluations each.

    random_feasible   uniform over the feasible designs, no repeats
    tpe_feasible      Optuna's TPE sampler; a proposal that is infeasible or already tried costs nothing and is told
                      to the sampler as a penalty, so every evaluation is a new feasible design
    tpe_plain         the same sampler, but an infeasible proposal costs an evaluation (the repo's BayesianSearch with
                      the area budget unknown to it); a repeated proposal costs nothing
    grid18            the paper's 18-point grid (examples/eval/tasks.yaml `grid`), in order; an infeasible point costs
                      an evaluation
    largest_capacity  one evaluation: the feasible design with the most cache bytes
    largest_area      one evaluation: the feasible design with the largest cache area
    mace              the 3 recorded MACE searches (codesign_v4.db); mace_earlier the 5 older ones (vm2/codesign_mace.db)

Regret after k evaluations is (best finish so far - optimum) / optimum over the feasible table; a strategy with no
feasible design yet has no best and counts as infinite regret.

With --set-rule, a design that breaks Ariane's set rule (chia_openpiton.state_def.ARIANE_SET_RULE: the L1D may not have
more sets than the L1.5) is infeasible too. Such a design returns stale data, and the build and the search now refuse it
before any simulation, as they refuse one over the area budget. The recorded searches simulated some of these designs;
they are left out of each search's sequence, since the current code would not spend a simulation on them.

Run, in WSL, from the repo root:
    python scripts/reframe/codesign_replay.py [--allow-partial] [--set-rule]
Writes results/reframe/codesign/{replay_curves.csv,replay_summary.csv,replay_README.md}, or the same files under
results/reframe/codesign/set_rule/ with --set-rule.
"""

from __future__ import annotations

import argparse
import csv
import itertools
import json
import math
import random
import re
import sqlite3
import statistics
import subprocess
import sys
from datetime import date
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
OUT = REPO / "results" / "reframe" / "codesign"
BACKUP = REPO / "runs" / "eval_backup"
SEEDS = 50
EVALS = 20
INF = math.inf
KNOBS = ("l1d_size", "l1d_assoc", "l15_size", "l15_assoc", "l2_size", "l2_assoc")
LINE_BYTES = 16  # Ariane's L1D and the L1.5 (chia_openpiton.state_def.L1_LINE_BYTES)


def out_dir_for(set_rule: bool) -> Path:
    return OUT / "set_rule" if set_rule else OUT


def caches_of(design: str) -> dict[str, tuple[int, int]]:
    """{cache: (size, ways)} of a design as sweep.csv writes it ("l15=8192,4 l1d=...") or a run database (JSON)."""
    if design.lstrip().startswith("{"):
        return {k: (int(v[0]), int(v[1])) for k, v in json.loads(design)["caches"].items()}
    return {k: (int(s), int(w)) for k, s, w in re.findall(r"(\w+)=(\d+),(\d+)", design)}


def breaks_set_rule(design: str) -> bool:
    """Whether the design's L1D has more sets than its L1.5 (PitonConfig.set_violations)."""
    (l1d_size, l1d_ways), (l15_size, l15_ways) = (caches_of(design)[c] for c in ("l1d", "l15"))
    return l1d_size // l1d_ways // LINE_BYTES > l15_size // l15_ways // LINE_BYTES


def load_table(path: Path = OUT / "sweep.csv", set_rule: bool = False) -> tuple[list[dict], list[dict]]:
    """(all rows, feasible rows) of the lookup table, with integer knobs and finish times; *set_rule* makes a design
    that breaks the set rule infeasible."""
    rows = []
    for r in csv.DictReader(open(path, newline="")):
        row = {k: int(r[k]) for k in KNOBS}
        feasible = r["feasible_by_rules"] == "True" and not (set_rule and breaks_set_rule(r["design"]))
        row.update(design=r["design"], area=float(r["area_um2"]), feasible=feasible,
                   time=int(r["sim_time"]) if r["sim_time"] else None)
        rows.append(row)
    return rows, [r for r in rows if r["feasible"]]


def key_of(row: dict) -> tuple:
    return tuple(row[k] for k in KNOBS)


def curve(times: list[int | None], optimum: int, evals: int = EVALS) -> list[float]:
    """Regret after 1..evals evaluations; *times* is each evaluation's finish time, None for a wasted one."""
    best, out = INF, []
    for i in range(evals):
        t = times[i] if i < len(times) else None
        if t is not None:
            best = min(best, t)
        out.append(INF if best == INF else (best - optimum) / optimum)
    return out


def random_feasible(feasible: list[dict], seed: int) -> list[int | None]:
    rng = random.Random(seed)
    order = list(feasible)
    rng.shuffle(order)
    return [r["time"] for r in order[:EVALS]]


def tpe(table: list[dict], feasible: list[dict], seed: int, count_infeasible: bool,
        n_startup_trials: int | None = None) -> list[int | None]:
    """*n_startup_trials* None keeps Optuna's default (10); codesign_baselines.py sets it."""
    import optuna

    optuna.logging.set_verbosity(optuna.logging.WARNING)
    by_key = {key_of(r): r for r in table}
    values = {k: sorted({r[k] for r in table}) for k in KNOBS}
    startup = {} if n_startup_trials is None else {"n_startup_trials": n_startup_trials}
    study = optuna.create_study(direction="minimize",
                                sampler=optuna.samplers.TPESampler(seed=seed, constant_liar=True, **startup))
    worst, seen, out = 0, set(), []
    for _ in range(5000):
        if len(out) == EVALS:
            break
        # Every design the strategy could still spend an evaluation on has been tried: nothing is left to ask.
        exhausted = (len(seen) >= len(table)) if count_infeasible else (
            sum(1 for k in seen if by_key[k]["feasible"]) >= len(feasible))
        if exhausted:
            break
        trial = study.ask()
        key = tuple(trial.suggest_categorical(k, values[k]) for k in KNOBS)
        row = by_key.get(key)
        penalty = 10.0 * worst if worst else 1e12
        if row is None or key in seen:
            study.tell(trial, penalty)  # not a design of the space, or tried already: free
            continue
        seen.add(key)
        if not row["feasible"]:
            study.tell(trial, penalty)
            if count_infeasible:
                out.append(None)
            continue
        worst = max(worst, row["time"])
        study.tell(trial, float(row["time"]))
        out.append(row["time"])
    return out


def grid18(table: list[dict]) -> list[int | None]:
    by_key = {(r["l1d_size"], r["l1d_assoc"], r["l15_size"], r["l15_assoc"], r["l2_size"], r["l2_assoc"]): r for r in table}
    default = {"l1d_assoc": 4, "l15_assoc": 4, "l2_assoc": 4}
    out = []
    for l1d, l15, l2 in itertools.product((4096, 8192, 16384), (4096, 8192, 16384), (32768, 65536)):
        row = by_key[(l1d, default["l1d_assoc"], l15, default["l15_assoc"], l2, default["l2_assoc"])]
        out.append(row["time"] if row["feasible"] else None)
    return out


def total_bytes(row: dict) -> int:
    return row["l1d_size"] + row["l15_size"] + row["l2_size"]  # the l1i is fixed in every design


def recorded(path: Path, method: str, set_rule: bool = False) -> dict[str, list[int | None]]:
    """{run id: finish time of each simulated design, in order} for the co-design runs of *method* in a database;
    *set_rule* leaves out the designs that break the set rule, which the current code refuses without a simulation."""
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    out = {}
    for (run_id,) in con.execute("SELECT run_id FROM runs WHERE method = ? AND task = 'ariane-2x2-matmul-codesign' "
                                 "ORDER BY started_at", (method,)):
        out[run_id] = [t if feasible else None for t, feasible, design in con.execute(
            "SELECT sim_time, feasible, design FROM evaluations WHERE run_id = ? AND simulated = 1 ORDER BY idx",
            (run_id,)) if not (set_rule and breaks_set_rule(design))]
    con.close()
    return out


def quartiles(values: list[float]) -> tuple[float, float, float]:
    ordered = sorted(values)
    n = len(ordered)

    def q(p: float) -> float:
        pos = p * (n - 1)
        lo, hi = math.floor(pos), math.ceil(pos)
        if ordered[lo] == ordered[hi]:
            return ordered[lo]
        return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)

    return q(0.25), q(0.5), q(0.75)


def first_optimum(times: list[int | None], optimum: int) -> int | None:
    for i, t in enumerate(times[:EVALS], start=1):
        if t == optimum:
            return i
    return None


def fmt(x: float) -> str:
    return "inf" if x == INF else f"{x:.6f}"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--allow-partial", action="store_true", help="replay on the designs that have a finish time (a trial)")
    ap.add_argument("--set-rule", action="store_true", help="also count a design that breaks the set rule as infeasible")
    args = ap.parse_args()
    set_rule = args.set_rule
    table, feasible = load_table(set_rule=set_rule)
    missing = [r for r in feasible if r["time"] is None]
    out_dir = out_dir_for(set_rule)
    if missing:
        if not args.allow_partial:
            raise SystemExit(f"{len(missing)} feasible designs have no finish time; run codesign_sweep.py first")
        feasible = [r for r in feasible if r["time"] is not None]
        for r in table:
            if r["feasible"] and r["time"] is None:
                r["feasible"] = False
        out_dir = out_dir / "partial"
    out_dir.mkdir(parents=True, exist_ok=True)
    optimum = min(r["time"] for r in feasible)
    best_designs = [r["design"] for r in feasible if r["time"] == optimum]

    runs: dict[str, dict[int | str, list[int | None]]] = {
        "random_feasible": {s: random_feasible(feasible, s) for s in range(SEEDS)},
        "tpe_feasible": {s: tpe(table, feasible, s, False) for s in range(SEEDS)},
        "tpe_plain": {s: tpe(table, feasible, s, True) for s in range(SEEDS)},
        "grid18": {0: grid18(table)},
        "largest_capacity": {0: [max(feasible, key=lambda r: (total_bytes(r), r["area"]))["time"]]},
        "largest_area": {0: [max(feasible, key=lambda r: r["area"])["time"]]},
        "mace": recorded(BACKUP / "vm5" / "small" / "codesign_v4.db", "codesign_mace", set_rule),
        "mace_earlier": recorded(BACKUP / "vm2" / "codesign_mace.db", "codesign_mace", set_rule),
    }
    # MACE searches answered from the table (codesign_mace_replay.py), alone and pooled with the recorded three.
    replayed_path = OUT / "mace_replay_runs.csv"
    if replayed_path.exists():
        by_model: dict[str, dict[str, list[tuple[int, int | None]]]] = {}
        for r in csv.DictReader(open(replayed_path, newline="")):
            if r["simulated"] == "True" and not (set_rule and breaks_set_rule(r["design"])):
                by_model.setdefault(r.get("model", ""), {}).setdefault(r["run"], []).append(
                    (int(r["idx"]), int(r["sim_time"]) if r["sim_time"] else None))
        # The recorded searches used Gemini 2.5 Flash; only its replays pool with them.
        for model, per_run in by_model.items():
            key = "mace_replay" if model == "gemini-2.5-flash" else f"mace_replay_{model}"
            runs[key] = {k: [t for _, t in sorted(v)] for k, v in per_run.items()}
        if "mace_replay" in runs:
            runs["mace_pooled"] = {**{f"rec-{k}": v for k, v in runs["mace"].items()},
                                   **{f"rep-{k}": v for k, v in runs["mace_replay"].items()}}
    for method, seeds in (("recorded_random", "codesign_random"), ("recorded_bayes", "codesign_bayes"),
                          ("recorded_grid", "codesign_grid")):
        runs[method] = recorded(BACKUP / "codesign.db", seeds, set_rule)

    curves, summary = [], []
    for method, per in runs.items():
        regrets = {}
        for seed, times in per.items():
            c = curve(times, optimum)
            regrets[seed] = c
            for k, value in enumerate(c, start=1):
                curves.append({"method": method, "run": seed, "k": k, "regret": fmt(value)})
        row = {"method": method, "runs": len(per)}
        for k in (1, 5, 10, 20):
            q1, med, q3 = quartiles([c[k - 1] for c in regrets.values()])
            row[f"regret@{k}_median"], row[f"regret@{k}_q1"], row[f"regret@{k}_q3"] = fmt(med), fmt(q1), fmt(q3)
        reach = [first_optimum(t, optimum) for t in per.values()]
        found = [r for r in reach if r is not None]
        row["reached_optimum_within_20"] = f"{len(found)}/{len(per)}"
        row["evals_to_optimum_median_of_reached"] = statistics.median(found) if found else ""
        row["evals_to_optimum_median_all_runs"] = (
            statistics.median([r if r is not None else INF for r in reach]) if reach else "")
        row["feasible_by_eval_20"] = f"{sum(1 for c in regrets.values() if c[-1] != INF)}/{len(per)}"
        summary.append(row)

    # MACE against each baseline: runs that reach the optimum within EVALS evaluations (two-sided Fisher exact test),
    # and the median evaluation at which a run first holds it.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from stats import fisher

    comparisons = []
    for variant in [v for v in ("mace", "mace_replay", "mace_pooled") if v in runs]:
        for method in ("random_feasible", "tpe_feasible", "tpe_plain", "grid18", "largest_capacity", "largest_area"):
            hit = {m: sum(1 for t in runs[m].values() if first_optimum(t, optimum) is not None) for m in (variant, method)}
            n = {m: len(runs[m]) for m in (variant, method)}
            firsts = [first_optimum(t, optimum) for t in runs[variant].values()]
            comparisons.append({
                "mace_runs": variant, "baseline": method, "mace_reached": f"{hit[variant]}/{n[variant]}",
                "baseline_reached": f"{hit[method]}/{n[method]}",
                "fisher_p_two_sided": f"{fisher(hit[variant], n[variant], hit[method], n[method]):.4g}",
                "mace_first_optimum_median": statistics.median([f if f is not None else INF for f in firsts]),
                "mace_first_optimum_all": ",".join(str(f) for f in firsts),
            })
    spread = sorted(r["time"] for r in feasible)
    landscape = {
        "designs": len(spread), "optimum": optimum, "second_best": next((t for t in spread if t > optimum), optimum),
        "designs_at_optimum": sum(1 for t in spread if t == optimum),
        "within_0.1pct": sum(1 for t in spread if (t - optimum) / optimum <= 0.001),
        "within_1pct": sum(1 for t in spread if (t - optimum) / optimum <= 0.01),
        "worst": spread[-1],
    }
    with open(out_dir / "replay_comparisons.csv", "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(comparisons[0]))
        writer.writeheader()
        writer.writerows(comparisons)
    with open(out_dir / "landscape.csv", "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(landscape))
        writer.writeheader()
        writer.writerow(landscape)
    with open(out_dir / "replay_curves.csv", "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=["method", "run", "k", "regret"])
        writer.writeheader()
        writer.writerows(curves)
    with open(out_dir / "replay_summary.csv", "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(summary[0]))
        writer.writeheader()
        writer.writerows(summary)
    commit = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
    (out_dir / "replay_README.md").write_text(
        "# Co-design replay\n\n"
        f"Date: {date.today().isoformat()}  \nCommit: {commit or 'unknown'}  \n"
        f"Command: `python scripts/reframe/codesign_replay.py{' --allow-partial' if missing else ''}"
        f"{' --set-rule' if set_rule else ''}` (in WSL, from the repo root)\n\n"
        f"Inputs: `sweep.csv` ({len(feasible)} feasible designs with a finish time{'; PARTIAL, ' + str(len(missing)) + ' feasible designs have none' if missing else ''}) "
        f"and the recorded searches under `runs/eval_backup/`. Optimum: {optimum} at {', '.join(best_designs)}.\n\n"
        + ("Set rule: a design whose L1D has more sets than its L1.5 is infeasible, and the recorded and replayed "
           "MACE searches and the recorded baselines leave out the ones they simulated (see the script's docstring).\n\n"
           if set_rule else "")
        + (__doc__.split("Run, in WSL")[0].split("Each stochastic", 1)[0] and "") +
        f"Each stochastic strategy: {SEEDS} seeds x {EVALS} evaluations. Strategies and regret are defined in the docstring of "
        "`scripts/reframe/codesign_replay.py`. `replay_summary.csv`: median and quartiles of regret after 1, 5, 10 and 20 "
        "evaluations, how many runs reach the optimum, and the evaluation at which they do.\n"
    )
    print(f"optimum {optimum}; {len(feasible)} feasible designs; out {out_dir}")
    print("landscape:", landscape)
    for c in comparisons:
        print("MACE vs", c)
    for r in summary:
        print(f"{r['method']:18s} runs {r['runs']:3d}  regret@5 {r['regret@5_median']:>8} regret@10 {r['regret@10_median']:>8} "
              f"regret@20 {r['regret@20_median']:>8} [{r['regret@20_q1']},{r['regret@20_q3']}]  opt {r['reached_optimum_within_20']}"
              f"  evals {r['evals_to_optimum_median_of_reached']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
