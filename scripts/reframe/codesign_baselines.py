"""Co-design baselines asked for in review: TPE with a shorter random start-up, two cache-aware ordering rules, and the
share of each method's searches near the optimum.

Every strategy is replayed on the lookup table of codesign_replay.py (results/reframe/codesign/sweep.csv) with its
scoring: an evaluation is one simulated design, regret after k evaluations is (best finish so far - optimum) / optimum
over the 106 feasible designs, and a search with no feasible design yet has infinite regret.

    random_feasible        uniform over the feasible designs, no repeats (codesign_replay.random_feasible)
    tpe_feasible_sN        Optuna's TPE sampler with N random start-up trials (N = 2, 5, 10; Optuna's default is 10);
                           an infeasible or repeated proposal costs nothing (codesign_replay.tpe)
    tpe_plain_sN           the same, but an infeasible proposal costs an evaluation
    grid18                 the paper's 18-point grid, in order
    rule_l1d_first         every feasible design, largest L1D first, then largest L1.5, then largest L2; a tie on all
                           three sizes goes to more ways (L1D ways, then L1.5 ways, then L2 ways)
    rule_most_bytes        every feasible design, most cache bytes (L1D + L1.5 + L2; the L1I is fixed) first; a tie
                           goes to the larger analytical cache area, then the design name. The first design is
                           codesign_replay's largest_capacity
    mace_live              MACE's 3 searches that simulated each design in the loop: runs of method codesign_mace on
                           ariane-2x2-matmul-codesign in runs/eval_backup/vm5/small/codesign_v4.db
    mace_replayed          MACE's 8 searches answered from the table: results/reframe/codesign/mace_replay_runs.csv
                           rows with model gemini-2.5-flash (runs 1 to 8; run 0 used gemini-3.6-flash and is left out)
    mace_pooled            the 11 above, as in codesign_replay.py and the paper

The two rules use only the design knobs and the area model, never a finish time. They are deterministic orders over all
106 feasible designs, so the designs they need are counted past the 20-evaluation budget of the searches. For each rule
the summary also gives the range of that count over every order of the designs that tie before the tie-break: designs
with the same three cache sizes for rule_l1d_first, and the same cache bytes for rule_most_bytes.

The TPE start-up count includes the free trials of tpe_feasible (proposals the table answers as infeasible or
repeated), as Optuna counts every finished trial.

With --set-rule, the feasible designs are the 53 that also keep Ariane's set rule, and the MACE searches leave out the
designs that break it, as codesign_replay.py --set-rule does (run that first: the check reads its replay_curves.csv).

Run, in WSL, from the repo root, with a Python that has optuna (the paper's replay used optuna 5.0.0):
    python scripts/reframe/codesign_baselines.py [--set-rule]
Writes results/reframe/codesign/{baselines_summary.csv,baselines_curves.csv,baselines_README.md}, or the same files
under results/reframe/codesign/set_rule/ with --set-rule.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sqlite3
import statistics
import subprocess
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import codesign_replay as cr  # noqa: E402
from access_numbers import fisher  # noqa: E402  (stats.fisher imports mace)

OUT = cr.OUT
INF = math.inf
STARTUPS = (2, 5, 10)
BANDS = (("opt", 0.0), ("1pct", 0.01), ("2pct", 0.02), ("5pct", 0.05))
AT = (3, 5, 10, 20)
TOL = 1e-12


def best_curve(times: list[int | None], optimum: int, length: int) -> list[float]:
    """Exact regret after 1..length evaluations (cr.curve, without its fixed length)."""
    best, out = INF, []
    for i in range(length):
        t = times[i] if i < len(times) else None
        if t is not None:
            best = min(best, t)
        out.append(INF if best == INF else (best - optimum) / optimum)
    return out


def first_within(regrets: list[float], band: float) -> int | None:
    return next((k for k, r in enumerate(regrets, start=1) if r <= band + TOL), None)


def tie_range(order: list[dict], key, optimum: int, band: float) -> tuple[int, int]:
    """Fewest and most designs a rule needs to reach *band*, over every order of the designs its *key* ties."""
    groups: list[list[dict]] = []
    for row in order:
        if groups and key(groups[-1][0]) == key(row):
            groups[-1].append(row)
        else:
            groups.append([row])
    before = 0
    for g in groups:
        hits = sum(1 for r in g if (r["time"] - optimum) / optimum <= band + TOL)
        if hits:
            return before + 1, before + len(g) - hits + 1
        before += len(g)
    raise ValueError("no design in the band")


def mace_runs(optimum: int, set_rule: bool = False) -> tuple[dict, dict, dict]:
    """(live, replayed, model of each live run) MACE searches, as codesign_replay.main builds them."""
    db = cr.BACKUP / "vm5" / "small" / "codesign_v4.db"
    live = cr.recorded(db, "codesign_mace", set_rule)
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    meta = {rid: m for rid, m in con.execute("SELECT run_id, meta FROM runs WHERE method = 'codesign_mace' "
                                              "AND task = 'ariane-2x2-matmul-codesign'")}
    con.close()
    models ={rid: (json.loads(m or "{}").get("backend"), json.loads(m or "{}").get("model")) for rid, m in meta.items()}
    per_run: dict[str, list[tuple[int, int | None]]] = {}
    excluded = set()
    for r in csv.DictReader(open(OUT / "mace_replay_runs.csv", newline="")):
        if r["model"] != "gemini-2.5-flash":
            excluded.add((r["run"], r["backend"], r["model"]))
            continue
        if r["simulated"] == "True" and not (set_rule and cr.breaks_set_rule(r["design"])):
            per_run.setdefault(r["run"], []).append((int(r["idx"]), int(r["sim_time"]) if r["sim_time"] else None))
    replayed = {k: [t for _, t in sorted(v)] for k, v in per_run.items()}
    return live, replayed, {"models": models, "excluded": sorted(excluded)}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--set-rule", action="store_true", help="also count a design that breaks the set rule as infeasible")
    set_rule = ap.parse_args().set_rule
    out = cr.out_dir_for(set_rule)
    out.mkdir(parents=True, exist_ok=True)
    table, feasible = cr.load_table(set_rule=set_rule)
    if any(r["time"] is None for r in feasible):
        raise SystemExit("a feasible design has no finish time; run codesign_sweep.py first")
    optimum = min(r["time"] for r in feasible)

    live, replayed, info = mace_runs(optimum, set_rule)
    runs: dict[str, dict] = {
        "mace_live": live,
        "mace_replayed": replayed,
        "mace_pooled": {**{f"rec-{k}": v for k, v in live.items()}, **{f"rep-{k}": v for k, v in replayed.items()}},
        "random_feasible": {s: cr.random_feasible(feasible, s) for s in range(cr.SEEDS)},
    }
    for n in STARTUPS:
        runs[f"tpe_feasible_s{n}"] = {s: cr.tpe(table, feasible, s, False, n_startup_trials=n) for s in range(cr.SEEDS)}
        runs[f"tpe_plain_s{n}"] = {s: cr.tpe(table, feasible, s, True, n_startup_trials=n) for s in range(cr.SEEDS)}
        print(f"tpe start-up {n} done", flush=True)
    runs["grid18"] = {0: cr.grid18(table)}

    def key_l1d(r: dict) -> tuple:
        return (r["l1d_size"], r["l15_size"], r["l2_size"], r["l1d_assoc"], r["l15_assoc"], r["l2_assoc"])

    def key_bytes(r: dict) -> int:
        return cr.total_bytes(r)

    # (order, the part of the sort key the tie range holds fixed): the range shows what the tie-break decides.
    rules = {
        "rule_l1d_first": (sorted(feasible, key=lambda r: (key_l1d(r), r["design"]), reverse=True),
                           lambda r: key_l1d(r)[:3]),
        "rule_most_bytes": (sorted(feasible, key=lambda r: (-key_bytes(r), -r["area"], r["design"])), key_bytes),
    }
    for name, (order, _) in rules.items():
        runs[name] = {0: [r["time"] for r in order]}

    # Check against the stored replay: the curves of the methods both scripts build must match replay_curves.csv.
    stored: dict = {}
    for r in csv.DictReader(open(out / "replay_curves.csv", newline="")):
        stored.setdefault(r["method"], {})[(str(r["run"]), int(r["k"]))] = r["regret"]
    checks = {}
    for mine, theirs in (("mace_live", "mace"), ("mace_replayed", "mace_replay"), ("mace_pooled", "mace_pooled"),
                         ("random_feasible", "random_feasible"), ("grid18", "grid18"),
                         ("tpe_feasible_s10", "tpe_feasible"), ("tpe_plain_s10", "tpe_plain")):
        ours = {(str(run), k): cr.fmt(v) for run, times in runs[mine].items()
                for k, v in enumerate(cr.curve(times, optimum), start=1)}
        checks[mine] = (theirs, ours == stored.get(theirs))

    curves_out, summary = [], []
    first_opt_mace = [first_within(best_curve(t, optimum, cr.EVALS), 0.0) for t in runs["mace_pooled"].values()]
    for method, per in runs.items():
        rule = method.startswith("rule_")
        length = len(feasible) if rule else cr.EVALS
        regrets = {run: best_curve(times, optimum, length) for run, times in per.items()}
        for run, c in regrets.items():
            for k, v in enumerate(c, start=1):
                curves_out.append({"method": method, "run": run, "k": k, "regret": cr.fmt(v)})
        row: dict = {"method": method, "runs": len(per), "budget": length}
        for tag, band in BANDS:
            firsts = [first_within(c, band) for c in regrets.values()]
            hit = [f for f in firsts if f is not None and f <= cr.EVALS]
            row[f"{tag}_reached_within_20"] = f"{len(hit)}/{len(per)}"
            row[f"{tag}_designs_median_reached"] = f"{statistics.median(hit):g}" if hit else ""
            row[f"{tag}_designs_median_all"] = (
                f"{statistics.median([f if f is not None else INF for f in firsts]):g}")
            for k in AT:
                row[f"{tag}_share@{k}"] = f"{sum(1 for c in regrets.values() if c[k - 1] <= band + TOL) / len(per):.3f}"
            if rule:
                order, key = rules[method]
                lo, hi = tie_range(order, key, optimum, band)
                row[f"{tag}_tie_range"] = f"{lo}-{hi}"
            else:
                row[f"{tag}_tie_range"] = ""
        row["first_regret"] = cr.fmt(regrets[next(iter(regrets))][0]) if rule else ""
        row["first_regret_tie_range"] = ""
        if rule:
            order, key = rules[method]
            tied = [(r["time"] - optimum) / optimum for r in order if key(r) == key(order[0])]
            row["first_regret_tie_range"] = f"{cr.fmt(min(tied))}-{cr.fmt(max(tied))}"
        # MACE (11 searches) against this method: searches at the optimum within 20 designs and by 5, two-sided Fisher.
        if not method.startswith("mace"):
            for k in (5, 20):
                a = sum(1 for f in first_opt_mace if f is not None and f <= k)
                b = sum(1 for c in regrets.values() if c[k - 1] <= TOL)
                row[f"fisher_p_vs_mace_opt@{k}"] = f"{fisher(a, len(first_opt_mace), b, len(per)):.3g}"
        else:
            row["fisher_p_vs_mace_opt@5"] = row["fisher_p_vs_mace_opt@20"] = ""
        summary.append(row)

    fields = list(summary[0])
    with open(out / "baselines_summary.csv", "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        writer.writerows(summary)
    with open(out / "baselines_curves.csv", "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=["method", "run", "k", "regret"])
        writer.writeheader()
        writer.writerows(curves_out)

    import optuna

    commit = subprocess.run(["git", "-C", str(cr.REPO), "rev-parse", "--short", "HEAD"], capture_output=True,
                            text=True).stdout.strip()
    by = {r["method"]: r for r in summary}

    def line(m: str) -> str:
        r = by[m]
        return (f"| {m} | {r['runs']} | {r['opt_reached_within_20']} | {r['opt_designs_median_reached'] or '--'} | "
                f"{r['1pct_reached_within_20']} | {r['1pct_designs_median_reached'] or '--'} | {r['1pct_share@3']} | "
                f"{r['1pct_share@5']} | {r['1pct_share@10']} | {r['1pct_share@20']} | {r['fisher_p_vs_mace_opt@20']} |")

    def rule_line(m: str) -> str:
        r = by[m]
        return (f"| {m} | {r['first_regret']} ({r['first_regret_tie_range']}) | "
                f"{r['opt_designs_median_all']} ({r['opt_tie_range']}) | "
                f"{r['1pct_designs_median_all']} ({r['1pct_tie_range']}) | {r['2pct_designs_median_all']} "
                f"({r['2pct_tie_range']}) | {r['5pct_designs_median_all']} ({r['5pct_tie_range']}) |")

    live_models = sorted({f"{b}/{m}" for b, m in info["models"].values()})
    check_lines = "\n".join(f"- `{mine}` against `replay_curves.csv` `{theirs}`: {'identical' if ok else 'DIFFERENT'}"
                            for mine, (theirs, ok) in checks.items())
    (out / "baselines_README.md").write_text(
        "# Co-design baselines\n\n"
        f"Date: {date.today().isoformat()}  \nCommit: {commit or 'unknown'} (codesign_replay.tpe takes a new "
        "`n_startup_trials` argument; its default keeps Optuna's)  \n"
        f"Command: `python scripts/reframe/codesign_baselines.py{' --set-rule' if set_rule else ''}` (in WSL, from the "
        f"repo root; Python {sys.version.split()[0]}, optuna {optuna.__version__})\n\n"
        f"Inputs: `sweep.csv` ({len(feasible)} feasible designs, optimum {optimum}), `mace_replay_runs.csv`, "
        "`runs/eval_backup/vm5/small/codesign_v4.db`. Methods and scoring are defined in the docstring of "
        "`scripts/reframe/codesign_baselines.py`. A band is regret at most 0, 1, 2, or 5%.\n\n"
        + ("Set rule: a design whose L1D has more sets than its L1.5 is infeasible, and the MACE searches leave out "
           "the ones they simulated.\n\n" if set_rule else "") +
        "MACE groups. `mace_live` is the 3 runs of method `codesign_mace` on `ariane-2x2-matmul-codesign` in "
        f"`codesign_v4.db` (backend/model in the run meta: {', '.join(live_models)}); they simulated every design with "
        "Verilator. `mace_replayed` is runs 1 to 8 of `mace_replay_runs.csv` (vertex, gemini-2.5-flash), which "
        f"queried `sweep.csv`. Left out: {', '.join(f'run {r} ({b}, {m})' for r, b, m in info['excluded'])}. "
        "`codesign_replay.py` builds `mace_pooled` the same way, by model.\n\n"
        "Checks:\n\n" + check_lines + "\n\n"
        "## Searches (20 simulated designs)\n\n"
        "Opt = the exact optimum; 1% = a design within 1% of it. Designs = median simulated designs among the searches "
        "that reached it. Share@k = share of searches within 1% after k designs. p = two-sided Fisher test of MACE's "
        "11 searches against the method, on reaching the optimum within 20 designs.\n\n"
        "| Method | Runs | Opt | Designs | 1% | Designs | Share@3 | Share@5 | Share@10 | Share@20 | p |\n"
        "|---|---|---|---|---|---|---|---|---|---|---|\n"
        + "\n".join(line(m) for m in by if not m.startswith("rule_")) + "\n\n"
        f"## Ordering rules (all {len(feasible)} feasible designs)\n\n"
        "Designs simulated in the rule's order until the band is reached. First = regret of the first design. In "
        "brackets: the range over every order of the designs that tie before the tie-break (the same three cache "
        "sizes for rule_l1d_first, the same cache bytes for rule_most_bytes).\n\n"
        "| Rule | First | Opt | 1% | 2% | 5% |\n|---|---|---|---|---|---|\n"
        + "\n".join(rule_line(m) for m in rules) + "\n\n"
        "`baselines_summary.csv` has every band (opt, 1pct, 2pct, 5pct) with the share of searches in it after 3, 5, "
        "10, and 20 designs, the median designs to reach it (among searches that did, and over all searches with "
        "a miss counted as infinite), and Fisher tests at 5 and 20 designs. `baselines_curves.csv` has each search's "
        "regret after every design.\n"
    )
    for mine, (theirs, ok) in checks.items():
        print(f"check {mine} vs stored {theirs}: {'identical' if ok else 'DIFFERENT'}")
    print("excluded replay runs:", info["excluded"], "live models:", info["models"])
    for r in summary:
        print({k: v for k, v in r.items() if not k.startswith(("2pct", "5pct"))})
    return 0


if __name__ == "__main__":
    sys.exit(main())
