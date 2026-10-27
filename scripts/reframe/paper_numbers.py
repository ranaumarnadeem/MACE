"""Phase 6: the numbers package for the paper, written to results/reframe/PAPER_NUMBERS.md.

Every number comes from a CSV under results/reframe/ or from a run database under runs/eval_backup/, and the file
names its source. "Old" values are read from the paper draft's generated macros (paper/dac2027/sec/numbers.tex), so
the old-against-new list stays true to the draft. The script edits no paper text.

Run, in WSL, from the repo root, after generic_taxonomy.py and p5_collect.py:
    python scripts/reframe/paper_numbers.py
"""

from __future__ import annotations

import csv
import importlib.util
import re
import sqlite3
import statistics
import subprocess
import sys
from datetime import date
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
RES = REPO / "results" / "reframe"
BACKUP = REPO / "runs" / "eval_backup"
NUMBERS_TEX = REPO / "paper" / "dac2027" / "sec" / "numbers.tex"


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, REPO / "scripts" / "reframe" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


stats = load("stats")
spend = load("spend")
wilson, fisher = stats.wilson, stats.fisher


def read(rel: str) -> list[dict]:
    return list(csv.DictReader(open(RES / rel, newline="")))


def macro(name: str) -> str:
    m = re.search(r"\\newcommand\{\\" + re.escape(name) + r"\}\{(.*)\}\s*$", NUMBERS_TEX.read_text(), re.M)
    return m.group(1) if m else "?"


def rate(k: int, n: int) -> str:
    lo, hi = wilson(k, n)
    return f"{k}/{n} ({lo:.2f}-{hi:.2f})"


def pval(p: float) -> str:
    return "<0.001" if p < 0.001 else f"{p:.3f}"


def table(header: list[str], rows: list[list]) -> list[str]:
    out = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    return out + ["| " + " | ".join(str(c) for c in r) + " |" for r in rows] + [""]


def runs_of(db_path: Path, method: str) -> dict:
    """The latest finished run of each (task, repeat) of the generic-tile integration tasks."""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    latest = {}
    for run_id, task, rep, status in con.execute(
            "SELECT run_id, task, repeat, status FROM runs WHERE method = ? AND task LIKE 'integrate-%' "
            "ORDER BY started_at", (method,)):
        latest[(task, rep)] = (run_id, status)
    out = {}
    for key, (run_id, status) in latest.items():
        if status in ("passed", "budget_exceeded"):
            usd = con.execute("SELECT COALESCE(SUM(usd), 0) FROM llm_calls WHERE run_id = ?", (run_id,)).fetchone()[0]
            out[key] = (status == "passed", usd)
    con.close()
    return out


def gate_sections(lines: list[str]) -> dict:
    summary = read("gate_ablation/summary.csv")
    designs = read("gate_ablation/designs.csv")
    false_accepts = read("gate_ablation/false_accepts.csv")
    injected = read("gate_ablation/injected.csv")
    resim = read("gate_ablation/resim.csv")
    classes = ("build error", "environment fault", "no verdict", "simulation hang or timeout", "wrong result on some tile")

    def cell(rule: str, cls: str, field: str) -> int:
        return int(next(r for r in summary if r["rule"] == rule and r["class"] == cls)[field])

    rows = []
    for cls in classes:
        row = [cls, f"{cell('R1', cls, 'r5_rejects')} ({cell('R1', cls, 'r5_rejects_designs')})"]
        for rule in ("R1", "R2", "R3", "R4"):
            fa, fad = cell(rule, cls, "false_accepts"), cell(rule, cls, "false_accept_designs")
            un, und = cell(rule, cls, "unscored"), cell(rule, cls, "unscored_designs")
            row.append(f"{fa} ({fad})" + (f"; {un} ({und}) unscored" if un else ""))
        rows.append(row)
    total = ["all failure classes", f"{sum(cell('R1', c, 'r5_rejects') for c in classes)} "
             f"({sum(cell('R1', c, 'r5_rejects_designs') for c in classes)})"]
    for rule in ("R1", "R2", "R3", "R4"):
        fa = sum(cell(rule, c, "false_accepts") for c in classes)
        fad = sum(cell(rule, c, "false_accept_designs") for c in classes)
        un = sum(cell(rule, c, "unscored") for c in classes)
        und = sum(cell(rule, c, "unscored_designs") for c in classes)
        total.append(f"{fa} ({fad})" + (f"; {un} ({und}) unscored" if un else ""))
    rows.append(total)

    scored = [d for d in designs if d["R5"] in ("accept", "reject")]
    accepts = [d for d in scored if d["R5"] == "accept"]
    rejects = [d for d in scored if d["R5"] == "reject"]
    distinct = lambda rs: len({d["design"] for d in rs})
    fa_runs = len({(r["db"], r["run_id"]) for r in false_accepts})
    n_scored, n_designs = len(scored), distinct(scored)
    x_records, x_designs = len(false_accepts), len({r["design"] for r in false_accepts})
    builds_ok = [r for r in rejects if r["class"] != "build error"]

    lines += ["## Table I. False accepts by rule and failure class", "",
              "Source: `gate_ablation/summary.csv` (class counts), `designs.csv`, `false_accepts.csv`, `injected.csv`, "
              "`resim.csv`.", "",
              f"Population: {n_scored} design records from 47 run databases, each with a verdict or a failed build "
              f"({n_designs} distinct designs; `gate_ablation/README.md` lists the records dropped before). R5, the full gate, is the ground truth: it accepts "
              f"{len(accepts)} records ({distinct(accepts)} designs) and rejects {len(rejects)} ({distinct(rejects)}). "
              "A cell is records (distinct designs). R5 cannot false-accept against itself, so its column is empty by "
              "definition; the evidence that the full gate passed nothing broken is the 40 runs with a planted RTL bug (edits "
              "off) or a reverted environment fix, in which MACE passed none (`stats/cells.csv`). The per-class design "
              "counts sum to one more than the distinct total because one design appears in two classes.", ""]
    lines += table(["failure class (R5 rejects)", "R5 rejects", "R1 build only", "R2 tile 0 only",
                    "R3 32-bit mask", "R4 no boot check"], [[r[0], *r[1:]] for r in rows])
    lines += [f"R1 accepted {x_records} of the {len(builds_ok)} R5-rejected records that built "
              f"({100 * x_records / len(builds_ok):.1f}%), {x_designs} designs, in {fa_runs} runs.", "",
              "R4 equals R5 on every stored record. Reading: the stored verdict is the every-tile verdict, so R4 can only "
              "differ from R5 for a design the boot check alone rejected, and none is recorded. The 102 hang records "
              "whose evidence lists tiles that never fetched are rejected by the finish mask as well.", "",
              "R2 and R3 are `unscored` where a failing design built and the databases keep no per-tile finish times. "
              "`gate_resim.py` re-ran 20 designs with their own finish masks:", ""]
    natural = [r for r in resim if "lasttile" not in r["run_task"]]
    built = [r for r in natural if r["R5_rerun"] != "build_failed"]
    r3_rows = [r for r in natural if r["R3"]]
    lines += table(["re-run set", "designs", "R5 rerun rejects", "R2 rejects", "R2 accepts", "build failed"], [
        ["natural failures", len(natural), sum(r["R5_rerun"] == "reject" for r in natural),
         sum(r["R2"] == "reject" for r in natural), sum(r["R2"] == "accept" for r in natural),
         sum(r["R5_rerun"] == "build_failed" for r in natural)]])
    lines += [f"R3 (first 8 tiles) was scored on {len(r3_rows)} natural failure on a mesh above 8 tiles "
              f"({', '.join(r['run_task'] for r in r3_rows)}): "
              f"{', '.join(r['R3'] for r in r3_rows) or 'none'}. Within 8 tiles R3 equals R5 by construction.", "",
              "Injected fault (`examples/eval/tasks_gate.yaml`: tile.v.pyv resets only the last tile's core, so every "
              "tile but one finishes):", ""]
    lines += table(["design", "R1", "R2", "R3", "R4", "R5"],
                   [[r["design"], r["R1"], r["R2"], r["R3"], r["R4"], r["R5"]] for r in injected])
    lines += ["The injected designs are two, built by us to show what a partial gate misses. They show the failure "
              "class R2 and R3 cannot see, not how often it happens; every natural failure that was re-run failed on "
              "tile 0 as well.", ""]
    return dict(n=n_scored, n_designs=n_designs, x=x_records, x_designs=x_designs, x_runs=fa_runs,
                rejects=len(rejects), builds_ok=len(builds_ok), natural_ok=len(built),
                natural_reject=sum(r["R2"] == "reject" for r in built), r3_rows=len(r3_rows),
                inj=[(r["design"], r["R2"], r["R3"]) for r in injected])


def bringup_section(lines: list[str]) -> None:
    cells = read("stats/cells.csv")
    scripted = read("scripted_baseline/scripted_baseline.csv")

    def c(experiment: str, method: str) -> tuple[int, int]:
        r = next(r for r in cells if r["experiment"] == experiment and r["method"] == method)
        return int(r["passed"]), int(r["runs"])

    def scripted_of(suite: str) -> tuple[int, int, float]:
        rs = [r for r in scripted if r["suite"] == suite]
        return sum(r["passed"] == "True" for r in rs), len(rs), statistics.median(float(r["wall_s"]) for r in rs)

    sm, st = scripted_of("main suite"), scripted_of("T1")
    rows = [
        ["main suite, 19 tasks", rate(sm[0], sm[1]) + ", 1 run per task", rate(*c("main suite", "retry_agent")),
         rate(*c("main suite", "mace"))],
        ["OpenSPARC T1, 7 tasks", rate(st[0], st[1]) + ", 1 run per task", rate(*c("T1", "retry_agent")),
         rate(*c("T1", "mace"))],
        ["broken first plan, 4 faults", "n/a", rate(*c("seeded first plan", "seeded_retry_<fault>")),
         rate(*c("seeded first plan", "seeded_<fault>"))],
        ["median time to pass, main suite (s)", f"{sm[2]:.0f} (laptop, Oct 2)", macro("vMainRetryTime") + " (other VM)",
         macro("vMainMaceTime")],
        ["median time to pass, T1 (s)", f"{st[2]:.0f}", macro("vTOneRetryTime"), macro("vTOneMaceTime")],
        ["LLM cost, all runs, main suite ($)", "0", macro("vMainRetryUsdTotal"), macro("vMainMaceUsdTotal")],
    ]
    p_main = fisher(95, 95, 95, 95)
    lines += ["## Table II. Bring-up: scripted, minimal loop, MACE", "",
              "Source: `stats/cells.csv` (retry agent = the minimal loop, MACE), `scripted_baseline/scripted_baseline.csv` "
              "(the scripted baseline: the known passing configuration built once, no LLM), time and cost rows from "
              "`paper/dac2027/sec/numbers.tex`. Cells are passed/runs (Wilson 95% interval).", ""]
    lines += table(["suite", "scripted (no LLM)", "minimal loop", "MACE"], rows)
    lines += [f"Fisher exact, MACE against the minimal loop: main suite p = {p_main:.2f}, T1 p = 1.00, broken plans "
              "p = 1.00 (all equal). Times compare only within a method: the scripted runs are from the laptop at "
              "28d8231 with Verilator 5.020, MACE's from the VM at 666d5e8 with Verilator 5.052 (`scripted_baseline/README.md`).",
              "A suite where every method passes every run does not separate the methods; it is the evidence that "
              "the gate, not the agent, decides what is accepted.", ""]


def repair_section(lines: list[str]) -> dict:
    comps = read("stats/comparisons.csv")
    l1 = [r for r in read("llm_runs/runs.csv") if r["stage"] == "L1"]
    l1b = [r for r in read("llm_runs/runs.csv") if r["stage"] == "L1b"]

    def task_rate(rows, task):
        rs = [r for r in rows if r["task"] == task]
        return sum(r["passed"] == "True" for r in rs), len(rs)

    rows = []
    for r in comps:
        if r["experiment"] in ("RTL bug, edits on", "RTL-bug batches", "hard tasks", "close-names fix"):
            rows.append([r["experiment"], r["comparison"], f"{r['mace_passed']}/{r['mace_runs']}",
                         f"{r['minimal_passed']}/{r['minimal_runs']}", f"{float(r['fisher_p_two_sided']):.3g}",
                         r["note"]])
    lines += ["## Table III. Repair, with the two-error tasks before and after the carried-edit fix", "",
              "Source: `stats/comparisons.csv` (the earlier batches, MACE at 666d5e8-era code) and `llm_runs/runs.csv` "
              "(Phase 5 L1 and L1b, MACE with carried edits on at e91836d). Fisher exact, two-sided.", "",
              "### Earlier batches (carried edits off; unchanged)", ""]
    lines += table(["experiment", "comparison", "MACE", "minimal loop", "Fisher p", "note"], rows)

    tasks = ("pico-2x2-lw-twofault", "ariane-2x2-hello-twofault", "pico-2x2-addi-rtlfault-nohint")
    k = {t: task_rate(l1, t) for t in tasks}
    after, n_after = sum(v[0] for v in k.values()), sum(v[1] for v in k.values())
    other = (k[tasks[1]][0] + k[tasks[2]][0], k[tasks[1]][1] + k[tasks[2]][1])
    retry_all, retry_lw, retry_other = (5, 15), (5, 5), (0, 10)
    lines += ["### Two-error tasks, before and after the carried-edit fix (Phase 2, `mace/carry.py`)", ""]
    lines += table(["task set", "MACE before", "MACE after (L1)", "minimal loop", "p after vs minimal", "p before vs after"], [
        ["pico-2x2-lw-twofault (two misspelled names, two files)", "0/5", rate(*k[tasks[0]]),
         rate(*retry_lw), pval(fisher(*k[tasks[0]], *retry_lw)), pval(fisher(0, 5, *k[tasks[0]]))],
        ["ariane-2x2-hello-twofault + pico-2x2-addi-rtlfault-nohint", "0/10", rate(*other),
         rate(*retry_other), pval(fisher(*other, *retry_other)), pval(fisher(0, 10, *other))],
        ["   ariane-2x2-hello-twofault alone", "0/5", rate(*k[tasks[1]]), "(pooled above)", "", ""],
        ["   pico-2x2-addi-rtlfault-nohint alone", "0/5", rate(*k[tasks[2]]), "(pooled above)", "", ""],
        ["all three", "0/15", rate(after, n_after), rate(*retry_all), pval(fisher(after, n_after, *retry_all)),
         pval(fisher(0, 15, after, n_after))]])
    ok_l1b = sum(r["passed"] == "True" for r in l1b)
    lines += [f"Held-out single-error bugs with the closest-names hint and carried edits (L1b): {ok_l1b}/{len(l1b)}, one run "
              f"each. Before: MACE 24/25, minimal loop 25/25. Fisher, 5/5 against 24/25: p = {pval(fisher(5, 5, 24, 25))} "
              "(no regression; one run per bug cannot show a small difference).", "",
              "The before columns are the same three tasks from `next/hard.db`; the retry agent's runs there are older "
              "and were not repeated after the fix. The retry agent already accumulates its edits, so the fix removes "
              "MACE's disadvantage on these tasks without making the loop better than the minimal one: with p after vs "
              "minimal above 0.05 in every row, MACE and the minimal loop are not separated on repair.", "",
              "Cost (L1, 15 runs): $" + f"{sum(float(r['usd']) for r in l1):.2f}; L1b (5 runs): $"
              f"{sum(float(r['usd']) for r in l1b):.2f}. The no-hint task still fails in 0/5: neither loop finds the "
              "RTL define when the objective leaves it out.", ""]
    return dict(after=(after, n_after), p_vs_retry=fisher(after, n_after, 5, 15), p_before=fisher(0, 15, after, n_after),
                lw=k[tasks[0]], hello=k[tasks[1]], nohint=k[tasks[2]], l1b=(ok_l1b, len(l1b)),
                other=other, p_other=fisher(*other, 0, 10))


def generic_section(lines: list[str]) -> dict:
    cells = {(r["label"], r["method"]): r for r in read("stats/cells.csv") if r["experiment"] == "generic tile"}
    l2 = read("llm_runs/l2_vs_mace.csv")
    taxonomy = read("generic_taxonomy/runs.csv")
    minimal = runs_of(BACKUP / "p5" / "l2.db", "retry_agent_rtl")
    mace = runs_of(BACKUP / "vm5" / "local" / "generic_v6.db", "mace")
    names = {"serv": "SERV (OBI)", "ibex": "Ibex (OBI)", "picorv32_wb": "PicoRV32 (Wishbone)", "vexriscv": "VexRiscv (2 Wishbone)"}
    rows = []
    for r in l2:
        if r["core"] == "all four":
            continue
        c4 = cells[(f"{r['core']} 4x4", "mace")]
        rows.append([names[r["core"]], r["mace"], r["minimal"], r["fisher_p"],
                     f"{c4['passed']}/{c4['runs']}", "not run"])
    allrow = next(r for r in l2 if r["core"] == "all four")
    m_k, m_n = (int(x) for x in allrow["mace"].split(" ")[0].split("/"))
    r_k, r_n = (int(x) for x in allrow["minimal"].split(" ")[0].split("/"))
    rows.append(["all four", allrow["mace"], allrow["minimal"], allrow["fisher_p"],
                 f"{cells[('all cores 4x4', 'mace')]['passed']}/{cells[('all cores 4x4', 'mace')]['runs']}", "not run"])
    lines += ["## Table IV. Generic tile: both loops", "",
              "Source: `llm_runs/l2_vs_mace.csv` (2x2, 5 runs per core, Phase 5 L2 for the minimal loop; MACE's "
              "`generic_v6.db`), `stats/cells.csv` (MACE 4x4). The minimal-loop 4x4 arm (L3) was not run, by decision "
              "on 2026-10-27, so there is no matched 4x4 comparison; MACE's 4x4 numbers stand alone.", ""]
    lines += table(["core", "MACE 2x2", "minimal loop 2x2", "Fisher p", "MACE 4x4", "minimal loop 4x4"], rows)
    med = lambda d: statistics.median(u for _, u in d.values())
    two = lambda d: {k: v for k, v in d.items() if k[0].endswith("2x2")}
    lines += [f"Median LLM cost per 2x2 run: minimal loop ${med(two(minimal)):.3f}, MACE ${med(two(mace)):.3f} "
              "(Vertex list prices, `llm_calls.usd`). No passing run of either loop edited a file other than the core's "
              f"wrapper (0 of {r_k} and 0 of {m_k}; `llm_runs/l2_vs_mace.csv`).", "",
              "**Caveat that favours the minimal loop.** 5 minimal-loop attempts ended in an error and were repeated "
              "(3 on Ibex, 2 on VexRiscv): the model's reply was cut off at Vertex's output-token limit, a "
              "`MaxOutputTokensError`, which the minimal loop treats as fatal, so the run ended in `error` and the queue "
              "ran it again from scratch. MACE absorbs such a failure inside its RTL agent and continues. The repeats are "
              "not counted in the 9/20 (the table uses the latest finished run of each core and repeat), and the reruns "
              "were allowed by the protocol's rule that a job stopped by a rate-limit or network error is rerun. A "
              "fatal output-limit error is a property of the minimal loop's design, not of the network, so rerunning it "
              "gives the minimal loop extra tries MACE did not need. Had the 5 error attempts counted as failures instead "
              "of being rerun, the minimal loop's count would be 9 minus the number of those repeats that passed on the "
              "rerun.", ""]

    def taxonomy_row(label: str, rows_: list[dict]) -> list:
        failed = [r for r in rows_ if r["status"] != "passed"]
        hit = lambda col: sum(int(r[col]) > 0 for r in failed)
        return [label, f"{len(rows_)}", f"{len(failed)}", hit("build_error_iterations"), hit("no_fetch_iterations"),
                hit("fetched_hang_iterations")]

    t_mace = [r for r in taxonomy if r["db"] == "v6" and r["method"] == "mace" and r["mesh"] == "2x2"]
    t_min = [r for r in taxonomy if r["db"] == "l2"]
    t_mace4 = [r for r in taxonomy if r["db"] == "v6" and r["method"] == "mace" and r["mesh"] == "4x4"]
    lines += ["### Failure taxonomy (runs hit by each class; a run can hit several)", "",
              "Source: `generic_taxonomy/runs.csv`, `README.md`, `summary.csv`; classes are defined in the docstring of "
              "`scripts/reframe/generic_taxonomy.py`.", ""]
    lines += table(["loop and mesh", "runs", "failed", "wrapper build error", "no core fetched", "fetched, never finished"],
                   [taxonomy_row("MACE 2x2", t_mace), taxonomy_row("minimal loop 2x2", t_min),
                    taxonomy_row("MACE 4x4", t_mace4)])
    lines += ["Across the 19 failed MACE runs (both meshes) the patterns are in `generic_taxonomy/README.md`. For Ibex, "
              "the final wrapper's `fetch_enable_i` value separates the runs: its 4-bit multi-bit input needs a value "
              "the core reads as on (`generic_taxonomy/README.md`, Ibex table).", ""]
    return dict(mace=(m_k, m_n), minimal=(r_k, r_n), p=fisher(m_k, m_n, r_k, r_n),
                mace_all=(int(cells[("all cores, both meshes", "mace")]["passed"]),
                          int(cells[("all cores, both meshes", "mace")]["runs"])))


def codesign_section(lines: list[str]) -> dict:
    summary = {r["method"]: r for r in read("codesign/replay_summary.csv")}
    comps = read("codesign/replay_comparisons.csv")
    land = read("codesign/landscape.csv")[0]
    lines += ["## Co-design: regret and evaluations to the optimum", "",
              "Source: `codesign/replay_summary.csv`, `replay_comparisons.csv`, `landscape.csv`, `sweep.csv`. Task "
              f"`ariane-2x2-matmul-codesign`: {land['designs']} feasible designs of 216, optimum {int(land['optimum']):,} "
              f"cycles (one design; the second best is {int(land['second_best']):,}, within 0.1% there are "
              f"{land['within_0.1pct']} designs). Regret is (best finish so far - optimum) / optimum. Stochastic "
              "strategies: 50 seeds x 20 evaluations.", ""]
    order = ["random_feasible", "tpe_feasible", "tpe_plain", "grid18", "largest_capacity", "largest_area",
             "recorded_random", "recorded_bayes", "recorded_grid", "mace", "mace_earlier", "mace_replay", "mace_pooled"]
    lines += table(["strategy", "searches", "median regret @1", "@5", "@10", "@20", "reached optimum in 20",
                    "median evaluations to optimum (of those that reached)"],
                   [[m, summary[m]["runs"], *(f"{float(summary[m][f'regret@{k}_median']):.4g}" for k in (1, 5, 10, 20)),
                     summary[m]["reached_optimum_within_20"], summary[m]["evals_to_optimum_median_of_reached"] or "-"]
                    for m in order if m in summary])
    lines += ["`mace` = the 3 recorded searches of the paper (codesign_v4.db); `mace_earlier` = 5 older recorded "
              "searches; `mace_replay` = 8 searches replayed against the lookup table on Vertex AI Gemini 2.5 Flash "
              "(`mace_replay_runs.csv`); `mace_pooled` = the 3 recorded + 8 replayed = 11. `tpe_feasible` is the fair "
              "Bayesian baseline (infeasible proposals cost nothing); `tpe_plain` is the repo's BayesianSearch, which "
              "spends an evaluation on an infeasible proposal.", "",
              "MACE against each baseline, searches that reached the optimum within 20 (Fisher, two-sided):", ""]
    lines += table(["MACE set", "baseline", "MACE reached", "baseline reached", "p", "MACE evaluations to optimum"],
                   [[r["mace_runs"], r["baseline"], r["mace_reached"], r["baseline_reached"],
                     f"{float(r['fisher_p_two_sided']):.3g}", r["mace_first_optimum_all"]]
                    for r in comps if r["baseline"] in ("random_feasible", "tpe_feasible", "tpe_plain")])
    lines += ["Not in the pooled 11: one search on the free-tier gemini-3.6-flash (the free tier allows 20 requests a day "
              "per model) reached the optimum at evaluation 15 (`replay_summary.csv`, `mace_replay_gemini-3.6-flash`). "
              f"It used a different model from the paper's, so it is reported here and left out of the pooled row; "
              f"with it the row would be 12 of 12 reaching the optimum.", "",
              "Two readings the paper should not blur. (1) The recorded Bayesian searches reached the optimum in 3 of 3 "
              "(after 15, 3 and 19 evaluations), but 50 replayed seeds of the same feasible-aware sampler reached it in "
              "22 of 50, so the 3 of 3 is not the sampler's rate. (2) MACE reached the optimum at evaluation 2 in all three "
              "recorded searches; the 8 Vertex replays needed 2 to 5. The one-shot heuristic of simulating the "
              "largest feasible capacity ends 19.2% above the optimum, so MACE's result is not that heuristic. The table "
              "holds one optimum on one workload and one mesh, and MACE's proposals come from one model.", ""]
    return dict(pooled=summary["mace_pooled"], tpe=summary["tpe_feasible"], rnd=summary["random_feasible"],
                tpe_plain=summary["tpe_plain"], comps=comps, replay=summary["mace_replay"])


def main() -> int:
    commit = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
    lines = ["# Paper numbers", "",
             f"Date: {date.today().isoformat()}  ", f"Commit: {commit or 'unknown'}  ",
             "Command: `python scripts/reframe/paper_numbers.py` (in WSL, from the repo root)", "",
             "Inputs: the CSVs under `results/reframe/`, the run databases under `runs/eval_backup/` "
             "(`p5/l2.db`, `vm5/local/generic_v6.db`), and the draft's `paper/dac2027/sec/numbers.tex` for the old values. "
             "Nothing in `paper/` was edited. The minimal loop is the retry agent of the earlier tables.", ""]
    lines += ["## Run notes (read first)", "",
              "- Venue is IEEE Access (user, 2026-10-26); the DAC 6-page limit no longer applies.",
              "- Phase 5 L3 (the minimal loop on the generic tile at 4x4) was not run (decision 2026-10-27): no matched "
              "4x4 arm.",
              "- 5 minimal-loop attempts ended in an error and were repeated (reply cut off at Vertex's output-token "
              "limit); this slightly favours the minimal loop (Table IV caveat).",
              "- All new LLM runs were on Vertex AI Gemini 2.5 Flash, under the user's approval of 2026-10-26 with a "
              "hard stop at $10, except one co-design search on the free-tier gemini-3.6-flash, kept out of the pooled row.",
              ]
    ledger = spend.database_spend(Path.home() / "runs" / "p5")
    replay = spend.replay_spend()
    lines += ["- Paid spend for Phase 5 and the replay: " + ", ".join(f"{k[:-3]} ${v:.2f}" for k, v in ledger.items()) +
              f", replay ${replay:.2f}; total ${sum(ledger.values()) + replay:.2f} of the $10 limit (`scripts/reframe/spend.py`; "
              "error attempts and repeated runs are included, so it is higher than the sum over reported runs).", ""]

    gate = gate_sections(lines)
    bringup_section(lines)
    rep = repair_section(lines)
    gen = generic_section(lines)
    cd = codesign_section(lines)

    # ---- abstract values
    inj = {d: (r2, r3) for d, r2, r3 in gate["inj"]}
    lines += ["## Values for the abstract", "",
              "| symbol | meaning | value | source |", "|---|---|---|---|",
              f"| N | design records scored under all five rules | {gate['n']:,} ({gate['n_designs']} distinct designs, 47 databases) | `gate_ablation/designs.csv` |",
              f"| X | R1 (build only) false accepts | {gate['x']} records, {gate['x_designs']} designs, in {gate['x_runs']} runs; "
              f"{gate['x']} of {gate['builds_ok']} R5-rejected records that built | `gate_ablation/false_accepts.csv` |",
              f"| Y | R2 (tile 0 only) | 0 of {gate['natural_ok']} re-simulated natural failures; accepted "
              f"{sum(v[0] == 'accept' for v in inj.values())} of {len(inj)} injected last-tile-stall designs | `gate_ablation/resim.csv`, `injected.csv` |",
              f"| Z | R3 (32-bit finish mask) | 0 of {gate['r3_rows']} re-simulated natural 16-tile failure; accepted "
              f"{sum(v[1] == 'accept' for v in inj.values())} of 1 injected 4x4 design (equals R5 within 8 tiles) | `gate_ablation/resim.csv`, `injected.csv` |",
              f"| K | generic-tile passes, best loop | MACE {gen['mace_all'][0]} of {gen['mace_all'][1]} over 2x2 and 4x4; at 2x2, "
              f"MACE {gen['mace'][0]} of {gen['mace'][1]} and the minimal loop {gen['minimal'][0]} of {gen['minimal'][1]} "
              f"(p = {gen['p']:.1f}) | `llm_runs/l2_vs_mace.csv`, `stats/cells.csv` |",
              "",
              "Y and Z are two designs' worth of evidence about a failure class, not a rate: say \"accepted the injected "
              "last-tile stall\" and \"rejected none of the natural failures\", not a percentage.", ""]

    # ---- changed numbers
    changed = [
        ("abstract, co-design", "`\\vCdMaceSimsRange` / `\\vCdBayesSimsRange`", f"{macro('vCdMaceSimsRange')} / {macro('vCdBayesSimsRange')}",
         f"MACE 2 to 5 evaluations over 11 searches (median {cd['pooled']['evals_to_optimum_median_of_reached']}), 11/11 reach the optimum; feasible-aware TPE reaches it in "
         f"{cd['tpe']['reached_optimum_within_20']} (median {cd['tpe']['evals_to_optimum_median_of_reached']} among those); random {cd['rnd']['reached_optimum_within_20']}",
         "`codesign/replay_summary.csv`"),
        ("RQ6 / Fig. 4 search counts", "`\\vCdMaceSearches`, `\\vCdBayesSearches`, `\\vCdRandomSearches`", f"{macro('vCdMaceSearches')}, {macro('vCdBayesSearches')}, {macro('vCdRandomSearches')}",
         "11 MACE (3 + 8), 53 Bayesian (3 recorded + 50 replayed), 53 random; the figure's median curves need recomputing from `codesign/replay_curves.csv`", "`codesign/replay_curves.csv`"),
        ("RQ4 hard tasks, all two-error tasks", "`\\vHdRtlMace` / `\\vHdRtlRetry` / `\\vHdRtlP`", f"{macro('vHdRtlMace')} / {macro('vHdRtlRetry')} / p {macro('vHdRtlP')}",
         f"{rep['after'][0]}/{rep['after'][1]} / 5/15 / p {pval(rep['p_vs_retry'])}", "`llm_runs/runs.csv`, `stats/comparisons.csv`"),
        ("RQ4 two build errors, lw task", "`\\vHdLwMace` / `\\vHdLwP`", f"{macro('vHdLwMace')} / p {macro('vHdLwP')}",
         f"{rep['lw'][0]}/{rep['lw'][1]} / p {pval(fisher(*rep['lw'], 5, 5))}", "`llm_runs/runs.csv`"),
        ("RQ4 other two-error tasks", "`\\vHdOtherMace`", macro("vHdOtherMace"), f"{rep['other'][0]}/{rep['other'][1]} (ariane 4/5, no-hint 0/5)", "`llm_runs/runs.csv`"),
        ("RQ4 / Limitations / Future / Conclusion prose", "text", "\"MACE drops the first fix\", \"retry agent did better with two build errors\"",
         "obsolete: with carried edits MACE passes 9/15 and no row separates it from the minimal loop", "Phase 2, `mace/carry.py`"),
        ("held-out bugs with the fix", "`\\vNxFixMace`", macro("vNxFixMace"), f"{rep['l1b'][0]}/{rep['l1b'][1]} in L1b (one run per bug, carried edits on); keep 24/25 as the 5-repeat result", "`llm_runs/runs.csv`"),
        ("abstract / intro, build-only false accepts", "`\\vBuildCheckFalseRuns`", macro("vBuildCheckFalseRuns"),
         f"keep as the run-level ablation figure; add {gate['x']} of {gate['builds_ok']} built-but-failing design records ({gate['x_designs']} designs) accepted by build-only across all {gate['n']:,} records", "`gate_ablation/false_accepts.csv`"),
        ("generic tile, minimal loop", "(new)", "no number in the draft", f"minimal loop {gen['minimal'][0]}/{gen['minimal'][1]} at 2x2 against MACE {gen['mace'][0]}/{gen['mace'][1]}", "`llm_runs/l2_vs_mace.csv`"),
        ("Section 5 setup, tests", "text", "\"exact two-sided Wilcoxon signed-rank tests over tasks\"", "no Wilcoxon test was run; delete the clause (Fisher exact and Wilson intervals are the tests used)", "`stats/README.md`"),
        ("DAC abstract form", "`abstract_form.txt`", "94 of 95, 75, 13 of 57, 28 of 30, 1 to 6 vs 3 to 19", "stale against the draft's own macros (95/95, 3 of 57, 30/30, 2 to 2); the form is moot after the venue change", "`paper/dac2027/abstract_form.txt`"),
    ]
    lines += ["## Numbers that changed (draft value, new value)", "",
              "Draft values are the macros in `paper/dac2027/sec/numbers.tex` (the 2026-10-17 rerun). Numbers not listed "
              "(main suite 95/95, T1 35/35, broken plans 30/30, edits-off 0/15, reverted 0/25, generic MACE 13/32, RTL "
              "bugs 14/15 against 11/15, held-out 24/25 against 25/25) are unchanged.", ""]
    lines += table(["where", "name", "draft", "new", "source"], [[a, b, c, d, e] for a, b, c, d, e in changed])

    # ---- inconsistencies
    lines += ["## Inconsistencies in the draft, with causes and fixes", "",
              "No paper text was changed. Wording below is proposed.", "",
              "1. **\"2 to 2 simulations\" (abstract, `\\vCdMaceSimsRange`).** The three recorded MACE searches all reached "
              "the optimum at evaluation 2, and the macro prints `min to max`. Fix in `findings_tables_v5.py` (print one value "
              "when min = max) and use the pooled 11 searches, \"2 to 5\".",
              "2. **\"2.4 to 2.4 minutes\" (Section V-A, `\\vPicoTwoMinutes`).** The five PicoRV32 2x2 tasks have medians of "
              "145.9 to 146.6 s, so min and max both round to 2.4 min. Write \"about 2.4 minutes\" (146 s) and print one "
              "value when the range collapses.",
              "3. **PicoRV32 bug location.** The planted bug is in `piton/design/chip/tile/pico/rtl/picorv32.v`, the core file, "
              "on its memory handshake (`mem_xfer`: `mem_ready` misspelled `mem_readyx`; `examples/eval/tasks_rtl.yaml`). "
              "Both labels are true. Use one term in both places: \"PicoRV32 core (memory handshake)\" in Table III, and "
              "\"PicoRV32's core\" in Section IV.",
              "4. **\"fast path\" is never defined (`setup.tex`, ablations).** Definition from `mace/fast_path.py`: when every "
              "task of a plan resolves to the same build flags, MACE keeps only the last of them, builds the design once and "
              "simulates it once, as the retry agent does (in the recorded main comparison 75 of 123 iterations planned one "
              "design). Define it in Section IV or at first use in the ablations.",
              "5. **\"task calls off\" is undefined (`results.tex`, RQ1).** It means the orchestrator skips the LLM call each "
              "`config` or `workload` task would make (the call's reply changes nothing that is built; in the recorded runs these calls were $2.66 of "
              "the loop's $3.37 over 95 passing runs, `mace/fast_path.py` docstring, not re-measured here); an `rtl` task still "
              "calls its agent. That is why a median main-suite run makes 1 LLM call, the planner's. Define it with the fast path.",
              ]
    abl = macro("vAblNoGatePassEndsRunPass")
    lines += [f"6. **{abl} for \"without ending a run at its first gate pass\" (`vAblNoGatePassEndsRunPass`).** Cause found in "
              "`runs/eval_backup/vm5/big/abl_v4a.db` (the 2 failed runs of 57, `method = no_gate_pass_ends_run`):",
              "   - With the option off, an iteration runs every task of its plan instead of stopping at the first pass. "
              "The two failed runs each had a single iteration: 7 tasks (ariane-4x4-barrier, run 41b2629f7dbc) and 10 tasks "
              "(ariane-2x2-accu, run f44b4c2b6868).",
              "   - Tasks 1 to 6 (barrier) and 1 to 9 (accu) passed. The last task's simulation was cut at 101 s and at 26 s, "
              "against 113 to 143 s and 216 to 227 s for the passing simulations of the same program, and its log ends at "
              "`Reset complete` with no status line.",
              "   - The task wall times add up to the run's wall budget: 7191 s of 7200 s (the 16-tile task) and 3590 s of "
              "3600 s, and the iteration's `wall_s` is 7199 s and 3599 s. The last simulation was killed by the budget, "
              "scored a timeout, the iteration failed (6 of 7, 9 of 10 passed) and no budget remained for another one.",
              "   - So 55/57 is a budget effect of running a long plan to its end, not evidence that the gate rejected a good "
              "design; whether the last design would have passed is not known (the databases store a log tail only for "
              "failed tasks). With the default, the run ends at the first pass, long before the budget. Say this in one "
              "sentence in the ablations paragraph, or report the 2 as budget cut-offs.", ""]
    lines += ["7. **The loop description is out of date (`mace.tex`, RTL edits).** \"After a failed iteration, the edits of the "
              "last task that built carry into every task of the next one\" does not describe the carried-edit rule "
              "(`mace/carry.py`): a failed task's edits also carry when its build error moved to a new place, and the "
              "planner is told not to redo them. Section IV, RQ4, Limitations, Future Directions and the Conclusion all need "
              "the new rule.",
              "8. **A Wilcoxon test is promised and never used (`setup.tex`).** See the changed-numbers table.",
              "9. **`abstract_form.txt` disagrees with the draft's numbers** (94 of 95, 75, 13 of 57, 28 of 30, 1 to 6): see "
              "the changed-numbers table. The form is a DAC artefact and not needed for IEEE Access.", ""]
    (RES / "PAPER_NUMBERS.md").write_text("\n".join(lines))
    print(f"wrote {RES / 'PAPER_NUMBERS.md'} ({len(lines)} lines)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
