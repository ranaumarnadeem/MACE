"""MACE's co-design search and its baselines on another workload, answered from that workload's table of finish times.

The matrix multiply's best design has the largest L1D, so a rule that simulates the largest L1D first finds it at once
(codesign_baselines.py). The best design for stream_dot.c has a 4 KB L1D, so the rule starts far from it. This runs, on
the 53 feasible designs that keep Ariane's set rule,

    mace                   mace.codesign.search.LLMProposer through codesign_mace_replay.replay_search: the same prompt,
                           area budget, cache rules, batch of 2 and 20 simulations as the matrix multiply's table
                           searches. The objective names the other program and says nothing else about it.
    random_feasible, tpe_feasible_sN, tpe_plain_sN, grid18, rule_l1d_first
                           as in codesign_baselines.py, 50 seeds for the random ones

The finish times are RTL simulations: workload_sweep.csv for stream_dot.c and shared_table.c, sweep.csv for matmul.c.

--area-ratio 0.95 allows 95% of the default caches' area instead of all of it, which leaves 48 designs. With the whole
area, OpenPiton's default design is within 0.15% of stream_dot.c's best, so a search that tries the default first has
nothing left to find. The ratio was chosen on 2026-12-23 after the baselines' results were known and before any search ran
with it.

The protocol was fixed before the first search: 8 searches, Gemini 2.5 Flash on Vertex AI, 20 simulations each, scored
on the exact best design and on designs within 1% of it. Every finished search counts.

Run, in WSL, from the repo root. The searches write one file per run under --work, so several can run at once. A
search that an LLM error ends keeps its rounds in partial_runs_<run>.csv, and starting the run again goes on from its last
round, as a retried call would. Only a search with all its simulations counts as finished. The summary merges those into
results/reframe/codesign/<program>/ (<program>_area95/ for a ratio of 0.95) and adds the baselines:
    GOOGLE_CLOUD_PROJECT=<project> python scripts/reframe/codesign_workload_search.py --search --run 0
    python scripts/reframe/codesign_workload_search.py --summary
"""

from __future__ import annotations

import argparse
import csv
import dataclasses
import itertools
import statistics
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import codesign_mace_replay as mr  # noqa: E402
import codesign_replay as cr  # noqa: E402

SWEEP = cr.OUT / "workload_sweep.csv"
WORK = Path.home() / "runs" / "mace" / "workload_search"
TASK_ID = "ariane-2x2-matmul-codesign"
MODEL = "gemini-2.5-flash"
DEFAULT_KEY = (8192, 4, 8192, 4, 65536, 4)  # OpenPiton's default caches, in codesign_replay.KNOBS order
BANDS = (("opt", 0.0), ("1pct", 0.01))
AT = (1, 3, 5, 10, 20)
STARTUPS = (2, 5, 10)
# A call that raises reports no tokens. The dollar stop prices it at the most it can cost: CHIA sends a truncated call
# twice, each up to 65,535 output tokens at $2.50 per million.
FAILED_CALL_USD = 2 * 65_535 * 2.50 / 1e6
# Gemini 2.5 Flash's own output limit. Its reasoning counts toward a call's limit and took 12,000 to 16,000 tokens a call,
# so CHIA's default of 16,000 cut calls off: 7 of 8 stream_dot.c searches ended on it on 2026-12-23. All 8 were run again.
MAX_OUTPUT_TOKENS = 65_535
RATE_LIMIT_WAITS = (30, 60, 120, 240, 480)


def times_for(program: str) -> dict[str, int]:
    """{design text: finish time in ps} of *program* on the feasible designs that keep the set rule."""
    if program == "matmul.c":
        return {r["design"]: r["time"] for r in cr.load_table(set_rule=True)[1]}
    return {r["design"]: int(r["sim_time"]) for r in csv.DictReader(open(SWEEP, newline=""))
            if r["program"] == program and r["verdict"] == "pass" and not cr.breaks_set_rule(r["design"])}


def lookup_for(program: str, area_ratio: float = 1.0) -> dict:
    """{Design: finish time} for codesign_mace_replay.replay_search."""
    from mace.codesign.space import parse_design

    return {parse_design(r["design"]): r["time"] for r in table_for(program, area_ratio)[1]}


def table_for(program: str, area_ratio: float = 1.0) -> tuple[list[dict], list[dict]]:
    """(all 216 rows, the feasible rows) as codesign_replay's strategies read them, with *program*'s times and
    *area_ratio* of the default caches' area as the budget."""
    times = times_for(program)
    table, _ = cr.load_table(set_rule=True)
    default = next(r["area"] for r in table if cr.key_of(r) == DEFAULT_KEY)
    for r in table:
        r["feasible"] = r["feasible"] and r["area"] <= area_ratio * default
        r["time"] = times[r["design"]] if r["feasible"] else None
    return table, [r for r in table if r["feasible"]]


def spec_for(task, program: str, area_ratio: float = 1.0):
    """The matrix multiply task's spec with the program, and the share of the area when it is not all, put in its text."""
    spec, whole = task.spec(), "within the cache area of"
    objective = spec.objective.replace("matmul.c", program)
    if area_ratio != 1.0:
        if objective.count(whole) != 1:
            raise ValueError(f"the objective does not say {whole!r}: {objective}")
        objective = objective.replace(whole, f"within {area_ratio:.0%} of the cache area of")
    return dataclasses.replace(spec, workloads=(program,), objective=objective)


def name_for(program: str, area_ratio: float) -> str:
    return program.removesuffix(".c") + ("" if area_ratio == 1.0 else f"_area{round(100 * area_ratio)}")


def size_key(row: dict) -> tuple:
    return row["l1d_size"], row["l15_size"], row["l2_size"]


def l1d_first(feasible: list[dict]) -> list[dict]:
    """codesign_baselines.py's rule_l1d_first: largest L1D, then L1.5, then L2; ties go to more ways."""
    return sorted(feasible, reverse=True,
                  key=lambda r: (*size_key(r), r["l1d_assoc"], r["l15_assoc"], r["l2_assoc"], r["design"]))


def size_rules(feasible: list[dict]) -> list[dict]:
    """The designs each of the 12 orders by cache size needs to come within 1% of the best and to reach it: L1D, L1.5, and
    L2 in any order of priority, largest or smallest first. Each count is a range over every order of the rule's ties."""
    import codesign_baselines as cb

    best = min(r["time"] for r in feasible)
    out = []
    for order in itertools.permutations(("l1d_size", "l15_size", "l2_size")):
        for sign, word in ((1, "largest"), (-1, "smallest")):
            def key(row, order=order, sign=sign):
                return tuple(sign * row[c] for c in order)

            rows = sorted(feasible, key=key, reverse=True)
            row = {"rule": word + " first: " + ", ".join(c.removesuffix("_size") for c in order)}
            for tag, band in BANDS:
                row[tag + "_from"], row[tag + "_to"] = cb.tie_range(rows, key, best, band)
            out.append(row)
    return out


def commit() -> str:
    return subprocess.run(["git", "-C", str(cr.REPO), "rev-parse", "--short", "HEAD"], capture_output=True,
                          text=True).stdout.strip()


def write(path: Path, fields: list[str], rows: list[dict]) -> None:
    with open(path, "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def spent_usd(work: Path) -> float:
    """What the searches under *work* have cost so far, with each failed call at FAILED_CALL_USD."""
    return sum(float(r["usd"]) if r["ok"] == "True" else FAILED_CALL_USD
               for p in work.rglob("calls_*.csv") for r in csv.DictReader(open(p, newline="")))


def evaluations(path: Path, tiles: int) -> list:
    """The evaluations a partial_runs file holds, for replay_search to go on from."""
    from mace.codesign.area import design_area
    from mace.codesign.run import Evaluation
    from mace.codesign.space import parse_design

    out = []
    for r in csv.DictReader(open(path, newline="")):
        design = parse_design(r["design"])
        area = design_area(design, tiles)
        out.append(Evaluation(
            index=int(r["idx"]), round=int(r["round"]), design=design, passed=r["feasible"] == "True",
            feasible=r["feasible"] == "True", sim_time=int(r["sim_time"]) if r["sim_time"] else None,
            area_um2=area.area_um2, read_energy_nj=area.read_energy_nj, area_source=area.source, wall_s=0.0,
            simulated=r["simulated"] == "True", rejected=r["rejected"]))
    return out


def search(program: str, run: int, work: Path, limit_usd: float, area_ratio: float = 1.0) -> int:
    import ray

    from mace.codesign.area import area_notes, design_area
    from mace.codesign.space import Design
    from mace.eval.suite import load_suite
    from mace.llm import creds_resource, make_llm

    out = work / name_for(program, area_ratio)
    out.mkdir(parents=True, exist_ok=True)
    runs_csv, calls_csv = out / f"runs_{run}.csv", out / f"calls_{run}.csv"
    if runs_csv.exists():
        print(f"run {run} is already done")
        return 0
    spent = spent_usd(work)
    if spent >= limit_usd:
        print(f"run {run} not started: ${spent:.2f} spent, the limit is ${limit_usd:.2f}")
        return 1
    task = next(t for t in load_suite(cr.REPO / "examples" / "eval" / "tasks.yaml") if t.id == TASK_ID)
    space, spec, tiles = task.codesign.space, spec_for(task, program, area_ratio), task.mesh[0] * task.mesh[1]
    budget = area_ratio * design_area(Design.of({}), tiles).area_um2
    stamp = {"run": run, "backend": "vertex", "model": MODEL}
    partial = out / f"partial_runs_{run}.csv"
    earlier = evaluations(partial, tiles) if partial.exists() else []
    earlier_calls = list(csv.DictReader(open(calls_csv, newline=""))) if calls_csv.exists() else []

    def save(history, calls, finished=False) -> None:
        utc = datetime.now(timezone.utc).strftime("%F %T")
        write(calls_csv, mr.CALL_FIELDS, earlier_calls + [
            {**stamp, "utc": utc, "round": len(earlier_calls) + i, "requests": c.requests or 1, "input_tokens": c.input_tokens,
             "output_tokens": c.output_tokens, "thinking_tokens": c.thinking_tokens, "usd": round(c.usd, 6),
             "latency_s": round(c.latency_s or c.wall_s, 2), "ok": c.ok} for i, c in enumerate(calls)])
        write(runs_csv if finished else partial, mr.RUN_FIELDS, [
            {**stamp, "utc": utc, "commit": commit(), "idx": e.index, "round": e.round, "design": e.design.describe(),
             "simulated": e.simulated, "feasible": e.feasible,
             "sim_time": e.sim_time if e.sim_time is not None else "", "rejected": e.rejected} for e in history])
        if finished:
            partial.unlink(missing_ok=True)

    lookup = lookup_for(program, area_ratio)
    ray.init(address="local", resources={creds_resource("vertex"): 1}, include_dashboard=False)
    llm = mr.RetryingLLM(make_llm("vertex", model=MODEL, max_tokens=MAX_OUTPUT_TOKENS), RATE_LIMIT_WAITS)
    history, calls = mr.replay_search(llm, spec, space, lookup, budget, area_notes(space, tiles),
                                      task.codesign.simulations, task.codesign.batch, save=save, resume=earlier)
    done = sum(e.simulated for e in history)
    if done != task.codesign.simulations:
        raise SystemExit(f"{program} run {run} ended after {done} simulations, so it does not count as finished")
    save(history, calls, finished=True)
    best = min((e.sim_time for e in history if e.feasible), default=None)
    print(f"{datetime.now():%F %T} {program} run {run}: {sum(e.simulated for e in history)} simulated, "
          f"{sum(bool(e.rejected) for e in history)} rejected, best {best}, optimum {min(lookup.values())}, "
          f"{len(calls)} calls, ${sum(c.usd for c in calls):.4f}", flush=True)
    return 0


def summarize(program: str, work: Path, area_ratio: float = 1.0) -> int:
    import codesign_baselines as cb

    name = name_for(program, area_ratio)
    out = cr.OUT / name
    out.mkdir(parents=True, exist_ok=True)
    order = lambda p: int(p.stem.split("_")[1])  # noqa: E731
    for kind, fields in (("runs", mr.RUN_FIELDS), ("calls", mr.CALL_FIELDS)):
        files = sorted((work / name).glob(f"{kind}_*.csv"), key=order)
        if files:
            write(out / f"mace_{kind}.csv", fields, [r for p in files for r in csv.DictReader(open(p, newline=""))])
    mace: dict[str, list] = {}
    for r in csv.DictReader(open(out / "mace_runs.csv", newline="")):
        if r["simulated"] == "True":
            mace.setdefault(r["run"], []).append(int(r["sim_time"]) if r["sim_time"] else None)
    table, feasible = table_for(program, area_ratio)
    optimum = min(r["time"] for r in feasible)
    runs: dict[str, dict] = {"mace": mace, "random_feasible": {s: cr.random_feasible(feasible, s) for s in range(cr.SEEDS)}}
    for n in STARTUPS:
        runs[f"tpe_feasible_s{n}"] = {s: cr.tpe(table, feasible, s, False, n_startup_trials=n) for s in range(cr.SEEDS)}
        runs[f"tpe_plain_s{n}"] = {s: cr.tpe(table, feasible, s, True, n_startup_trials=n) for s in range(cr.SEEDS)}
    runs["grid18"] = {0: cr.grid18(table)}
    rule = l1d_first(feasible)
    runs["rule_l1d_first"] = {0: [r["time"] for r in rule]}

    curves, summary, hits = [], [], {}
    for method, per in runs.items():
        length = len(feasible) if method.startswith("rule_") else cr.EVALS
        regrets = {run: cb.best_curve(times, optimum, length) for run, times in per.items()}
        curves += [{"method": method, "run": run, "k": k, "regret": cr.fmt(v)}
                   for run, c in regrets.items() for k, v in enumerate(c, start=1)]
        row: dict = {"method": method, "runs": len(per)}
        for tag, band in BANDS:
            firsts = [cb.first_within(c, band) for c in regrets.values()]
            reached = [f for f in firsts if f is not None and f <= cr.EVALS]
            row[f"{tag}_reached"] = len(reached)
            row[f"{tag}_median"] = f"{statistics.median(reached):g}" if reached else ""
            for k in AT:
                row[f"{tag}@{k}"] = hits[method, tag, k] = sum(f <= k for f in reached)
                a, b = hits["mace", tag, k], hits[method, tag, k]
                row[f"{tag}_p@{k}"] = "" if method == "mace" else f"{cb.fisher(a, len(mace), b, len(per)):.3g}"
        row["regret@1_median"] = cr.fmt(statistics.median(c[0] for c in regrets.values()))
        row["regret@20_median"] = cr.fmt(statistics.median(c[min(cr.EVALS, length) - 1] for c in regrets.values()))
        summary.append(row)
    write(out / "summary.csv", list(summary[0]), summary)
    write(out / "curves.csv", ["method", "run", "k", "regret"], curves)
    rules = size_rules(feasible)
    write(out / "rules.csv", list(rules[0]), rules)

    print(f"{name}: {len(feasible)} designs, optimum {optimum} ps, "
          f"{sum(r['time'] <= 1.01 * optimum for r in feasible)} within 1%")
    for tag, band in BANDS:
        print(f"rule_l1d_first reaches {tag} after {cb.first_within(cb.best_curve(runs['rule_l1d_first'][0], optimum, len(feasible)), band)}"
              f" designs (ties: {'-'.join(map(str, cb.tie_range(rule, size_key, optimum, band)))})")
    for r in summary:
        n = r["runs"]
        print(f"{r['method']:18s} opt {r['opt_reached']}/{n} med {r['opt_median'] or '-':>4} by5 {r['opt@5']}/{n} p5 "
              f"{r['opt_p@5'] or '-':>8} p20 {r['opt_p@20'] or '-':>8} | 1% {r['1pct_reached']}/{n} med "
              f"{r['1pct_median'] or '-':>4} by5 {r['1pct@5']}/{n} p5 {r['1pct_p@5'] or '-':>8} p20 "
              f"{r['1pct_p@20'] or '-':>8} | regret@1 {r['regret@1_median']} @20 {r['regret@20_median']}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--program", default="stream_dot.c", choices=("stream_dot.c", "shared_table.c", "matmul.c"))
    ap.add_argument("--area-ratio", type=float, default=1.0, help="the share of the default caches' area allowed")
    ap.add_argument("--search", action="store_true")
    ap.add_argument("--run", type=int, default=0)
    ap.add_argument("--work", type=Path, default=WORK)
    ap.add_argument("--limit-usd", type=float, default=2.5, help="start no search once the searches in --work cost this")
    ap.add_argument("--summary", action="store_true")
    args = ap.parse_args()
    if args.search:
        return search(args.program, args.run, args.work, args.limit_usd, args.area_ratio)
    if args.summary:
        return summarize(args.program, args.work, args.area_ratio)
    ap.error("give --search or --summary")


if __name__ == "__main__":
    sys.exit(main())
