"""Numbers for the IEEE Access paper, written as LaTeX macros to paper/access/numbers_reframe.tex.

These are the results of the reframe (results/reframe/) with the corrections of the deep literature read applied:
the build-only gate is scored by the share of its accepts that every-tile simulation rejects, the random co-design
baseline by its exact hit rate, and the generic-tile comparison under both rerun rules. The draft's older macros
(runs/eval_backup/findings_numbers_v5.tex, from findings_tables_v5.py in the same folder) stay as they are and are
input beside this file. Also writes paper/access/figures/codesign.dat, the median best finish time of each search
method after each evaluation.

Run, in WSL, from the repo root:
    python scripts/reframe/access_numbers.py
"""

from __future__ import annotations

import csv
import math
import sqlite3
import statistics
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
RES = REPO / "results" / "reframe"
BACKUP = REPO / "runs" / "eval_backup"
OUT = REPO / "paper" / "access"


Z = 1.959964
# sim_time is the testbench's $time on the verdict line, in picoseconds. OpenPiton's Verilator main (my_top.cpp)
# advances it by 500 per clock cycle.
PS_PER_CYCLE = 500


def kcycles(sim_time) -> float:
    """A finish time in thousands of clock cycles."""
    return float(sim_time) / PS_PER_CYCLE / 1000


# wilson() and fisher() are copies of those in stats.py, which imports mace and so needs the Nix shell.
def wilson(k: int, n: int) -> tuple[float, float]:
    p = k / n
    denom = 1 + Z * Z / n
    centre = (p + Z * Z / (2 * n)) / denom
    half = Z * math.sqrt(p * (1 - p) / n + Z * Z / (4 * n * n)) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


def fisher(a: int, n1: int, b: int, n2: int) -> float:
    k, total = a + b, n1 + n2

    def prob(x: int) -> float:
        return math.comb(k, x) * math.comb(total - k, n1 - x) / math.comb(total, n1)

    observed = prob(a)
    lo, hi = max(0, k - n2), min(k, n1)
    return min(1.0, sum(p for p in (prob(x) for x in range(lo, hi + 1)) if p <= observed * (1 + 1e-9)))


def read(rel: str) -> list[dict]:
    return list(csv.DictReader(open(RES / rel, newline="")))


def newcombe(k1: int, n1: int, k2: int, n2: int) -> tuple[float, float]:
    """95% interval for p1 - p2 from the two Wilson intervals (Newcombe's hybrid score method)."""
    p1, p2 = k1 / n1, k2 / n2
    l1, u1 = wilson(k1, n1)
    l2, u2 = wilson(k2, n2)
    d = p1 - p2
    return d - math.sqrt((p1 - l1) ** 2 + (u2 - p2) ** 2), d + math.sqrt((u1 - p1) ** 2 + (p2 - l2) ** 2)


def pct(x: float, digits: int = 1) -> str:
    return f"{100 * x:.{digits}f}"


def pval(p: float) -> str:
    if p < 0.001:
        exp = math.floor(math.log10(p))
        return f"\\ensuremath{{{p / 10 ** exp:.1f}\\times 10^{{{exp}}}}}"
    return f"{p:.2f}" if p >= 0.01 else f"{p:.3f}"


def gate(m: dict) -> None:
    designs = [d for d in read("gate_ablation/designs.csv") if d["R5"] in ("accept", "reject")]
    false_accepts = read("gate_ablation/false_accepts.csv")
    resim = read("gate_ablation/resim.csv")
    distinct = lambda rows: len({d["design"] for d in rows})
    r5_acc = [d for d in designs if d["R5"] == "accept"]
    r5_rej = [d for d in designs if d["R5"] == "reject"]
    r1_acc = [d for d in designs if d["R1"] == "accept"]
    r1_fa = [d for d in r1_acc if d["R5"] == "reject"]
    env = [r for r in false_accepts if r["rule"] == "R1" and r["class"] == "environment fault"]
    env_designs = {r["design"] for r in env}
    fa_no_env = [d for d in r1_fa if d["class"] != "environment fault"]
    acc_no_env = [d for d in r1_acc if d["class"] != "environment fault"]
    assert len(r1_fa) == len([r for r in false_accepts if r["rule"] == "R1"])
    m.update(
        GateRecords=f"{len(designs):,}", GateDesigns=distinct(designs),
        GateDbs=len({d["db"] for d in designs}),
        GateFiveAccepts=f"{len(r5_acc):,}", GateFiveAcceptDesigns=distinct(r5_acc),
        GateFiveRejects=f"{len(r5_rej):,}", GateFiveRejectDesigns=distinct(r5_rej),
        GateOneAccepts=f"{len(r1_acc):,}", GateOneAcceptDesigns=distinct(r1_acc),
        GateOneFalse=len(r1_fa), GateOneFalseDesigns=distinct(r1_fa),
        GateOneFalseRuns=len({(d["db"], d["run_id"]) for d in r1_fa}),
        GateOneShare=pct(len(r1_fa) / len(r1_acc)), GateOneShareDesigns=pct(distinct(r1_fa) / distinct(r1_acc)),
        GateEnvRecords=len(env), GateEnvDesigns=len(env_designs),
        GateOneFalseNoEnv=len(fa_no_env), GateOneFalseNoEnvDesigns=distinct(fa_no_env),
        GateOneAcceptsNoEnv=f"{len(acc_no_env):,}", GateOneShareNoEnv=pct(len(fa_no_env) / len(acc_no_env)),
    )
    natural = [r for r in resim if "lasttile" not in r["run_task"]]
    built = [r for r in natural if r["R5_rerun"] != "build_failed"]
    m.update(ResimNatural=len(natural), ResimBuilt=len(built),
             ResimTwoRejects=sum(r["R2"] == "reject" for r in built),
             ResimBuildFailed=len(natural) - len(built),
             ResimThreeScored=sum(1 for r in natural if r["R3"]))

    # Table rows: records (designs) that R5 rejects, by failure class, and how many each weaker rule accepted.
    # A bracketed count is records the rule could not score, because the databases keep no per-tile finish times.
    summary = read("gate_ablation/summary.csv")
    classes = ("build error", "environment fault", "no verdict", "simulation hang or timeout", "wrong result on some tile")
    names = ("Build error", "Simulator or toolchain fault", "No verdict", "Hang or timeout", "Wrong result on a tile")

    def cell(rule: str, cls: str, field: str) -> int:
        return int(next(r for r in summary if r["rule"] == rule and r["class"] == cls)[field])

    def fa(rule: str, cls_list) -> str:
        k = sum(cell(rule, c, "false_accepts") for c in cls_list)
        kd = sum(cell(rule, c, "false_accept_designs") for c in cls_list)
        un = sum(cell(rule, c, "unscored") for c in cls_list)
        return f"{k:,} ({kd})" + (f" [{un}]" if un else "")

    rows = []
    for cls, name in zip(classes, names):
        rows.append(f"{name} & {cell('R1', cls, 'r5_rejects'):,} ({cell('R1', cls, 'r5_rejects_designs')}) & "
                    + " & ".join(fa(rule, (cls,)) for rule in ("R1", "R2", "R3", "R4")) + r" \\")
    rows.append(r"\midrule")
    rows.append(f"All & {sum(cell('R1', c, 'r5_rejects') for c in classes):,} "
                f"({sum(cell('R1', c, 'r5_rejects_designs') for c in classes)}) & "
                + " & ".join(fa(rule, classes) for rule in ("R1", "R2", "R3", "R4")) + r" \\")
    # The whole tabular is written, since \input inside a tabular breaks the rules that follow a row.
    OUT.joinpath("tables").mkdir(parents=True, exist_ok=True)
    head = [r"\begin{tabular}{@{}lrrrrr@{}}", r"\toprule",
            r"Failure class & R5 rejects & R1 build only & R2 tile 0 only & R3 first 32 slots & R4 no first-fetch check \\",
            r"\midrule"]
    (OUT / "tables" / "gate.tex").write_text(
        "% Written by scripts/reframe/access_numbers.py from results/reframe/gate_ablation/summary.csv.\n"
        + "\n".join(head + rows + [r"\bottomrule", r"\end{tabular}"]) + "\n")


def generic(m: dict) -> None:
    def attempts(db: Path, method: str) -> tuple[sqlite3.Connection, dict]:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        out: dict = {}
        for run_id, task, rep, status in con.execute(
                "SELECT run_id, task, repeat, status FROM runs WHERE method = ? AND task LIKE 'integrate-%-2x2' "
                "ORDER BY started_at", (method,)):
            out.setdefault((task, rep), []).append((run_id, status))
        return con, out

    for tag, db, method in (("Mace", BACKUP / "vm5" / "local" / "generic_v6.db", "mace"),
                            ("Min", BACKUP / "p5" / "l2.db", "retry_agent_rtl")):
        con, att = attempts(db, method)
        final = sum(a[-1][1] == "passed" for a in att.values())
        # The strict rule counts a job's first attempt that ended, so an attempt stopped by an error is a failure.
        strict = sum(next((s for _, s in a if s != "running"), None) == "passed" for a in att.values())
        calls, inp, think, usd = [], [], [], []
        for a in att.values():
            c, i, t, u = con.execute(
                "SELECT COUNT(*), COALESCE(SUM(input_tokens), 0), COALESCE(SUM(thinking_tokens), 0), "
                "COALESCE(SUM(usd), 0) FROM llm_calls WHERE run_id = ?", (a[-1][0],)).fetchone()
            calls.append(c), inp.append(i), think.append(t), usd.append(u)
        n = len(att)
        m.update({f"Gen{tag}Pass": f"{final}/{n}", f"Gen{tag}Strict": f"{strict}/{n}",
                  f"Gen{tag}Calls": f"{sum(calls) / n:.1f}", f"Gen{tag}Input": f"{sum(inp) / n / 1000:.0f}k",
                  f"Gen{tag}Thinking": f"{sum(think) / n / 1000:.0f}k",
                  f"Gen{tag}UsdRun": f"{statistics.median(usd):.2f}", f"Gen{tag}UsdPass": f"{sum(usd) / final:.2f}",
                  f"Gen{tag}Errors": sum(s == "error" for a in att.values() for _, s in a)})
        m[f"_{tag}"] = (final, n, strict, sum(calls) / n, sum(inp) / n)
        con.close()
    mk, n, ms, mc, mi = m.pop("_Mace")
    rk, _, rs, rc, ri = m.pop("_Min")
    lo, hi = newcombe(mk, n, rk, n)
    m.update(GenP=f"{fisher(mk, n, rk, n):.2f}", GenDiffLo=pct(lo, 0), GenDiffHi=pct(hi, 0),
             GenStrictP=f"{fisher(ms, n, rs, n):.2f}",
             GenMoreCalls=f"{100 * (mc / rc - 1):.0f}", GenMoreInput=f"{100 * (mi / ri - 1):.0f}")
    for r in read("llm_runs/l2_vs_mace.csv"):
        tag = {"serv": "Serv", "ibex": "Ibex", "picorv32_wb": "Pico", "vexriscv": "Vex"}.get(r["core"])
        if tag:
            m[f"GenMin{tag}"] = r["minimal"]
    taxonomy = read("generic_taxonomy/runs.csv")
    for tag, rows in (("Mace", [r for r in taxonomy if r["db"] == "v6" and r["method"] == "mace" and r["mesh"] == "2x2"]),
                      ("Min", [r for r in taxonomy if r["db"] == "l2"]),
                      ("MaceFour", [r for r in taxonomy if r["db"] == "v6" and r["method"] == "mace" and r["mesh"] == "4x4"])):
        failed = [r for r in rows if r["status"] != "passed"]
        hit = lambda col: sum(int(r[col]) > 0 for r in failed)
        m.update({f"Tax{tag}Runs": len(rows), f"Tax{tag}Failed": len(failed), f"Tax{tag}Build": hit("build_error_iterations"),
                  f"Tax{tag}NoFetch": hit("no_fetch_iterations"), f"Tax{tag}Hang": hit("fetched_hang_iterations")})


def repair(m: dict) -> None:
    runs = read("llm_runs/runs.csv")
    l1 = [r for r in runs if r["stage"] == "L1"]
    l1b = [r for r in runs if r["stage"] == "L1b"]

    def task_rate(task: str) -> tuple[int, int]:
        rs = [r for r in l1 if r["task"] == task]
        return sum(r["passed"] == "True" for r in rs), len(rs)

    lw, hello, nohint = (task_rate(t) for t in ("pico-2x2-lw-twofault", "ariane-2x2-hello-twofault",
                                                "pico-2x2-addi-rtlfault-nohint"))
    k, n = lw[0] + hello[0] + nohint[0], lw[1] + hello[1] + nohint[1]
    lo, hi = newcombe(k, n, 5, 15)
    tuned = next(r for r in read("stats/comparisons.csv") if r["comparison"] == "3 bugs pooled")
    m["TunedP"] = f"{float(tuned['fisher_p_two_sided']):.2f}"
    m.update(TwoAfter=f"{k}/{n}", TwoAfterP=f"{fisher(k, n, 5, 15):.2f}", TwoBeforeP=pval(fisher(0, 15, k, n)),
             TwoDiffLo=pct(lo, 0), TwoDiffHi=pct(hi, 0),
             TwoLw=f"{lw[0]}/{lw[1]}", TwoHello=f"{hello[0]}/{hello[1]}", TwoNohint=f"{nohint[0]}/{nohint[1]}",
             HeldCarry=f"{sum(r['passed'] == 'True' for r in l1b)}/{len(l1b)}",
             TwoUsd=f"{sum(float(r['usd']) for r in l1):.2f}")


def codesign(m: dict) -> None:
    summary = {r["method"]: r for r in read("codesign/replay_summary.csv")}
    land = read("codesign/landscape.csv")[0]
    sweep = read("codesign/sweep.csv")
    feasible = [r for r in sweep if r["sim_time"]]
    optimum = int(land["optimum"])
    default = next(int(r["sim_time"]) for r in sweep if r["l1d_size"] == "8192" and r["l1d_assoc"] == "4"
                   and r["l15_size"] == "8192" and r["l2_size"] == "65536" and r["l2_assoc"] == "4")
    curves: dict = {}
    for r in read("codesign/replay_curves.csv"):
        curves.setdefault(r["method"], {}).setdefault(r["run"], {})[int(r["k"])] = float(r["regret"])

    def first(method: str, tol: float) -> list:
        return [next((k for k in sorted(c) if c[k] <= tol + 1e-12), None) for c in curves[method].values()]

    def reached(method: str, tol: float) -> tuple[int, int, float | None]:
        f = first(method, tol)
        hit = [x for x in f if x is not None]
        return len(hit), len(f), (statistics.median(hit) if hit else None)

    for tag, method in (("Mace", "mace_pooled"), ("Tpe", "tpe_feasible"), ("TpePlain", "tpe_plain"), ("Rand", "random_feasible")):
        for ttag, tol in (("Exact", 0.0), ("One", 0.01)):
            k, n, med = reached(method, tol)
            m[f"Cd{tag}{ttag}"] = f"{k}/{n}"
            m[f"Cd{tag}{ttag}Med"] = "--" if med is None else f"{med:g}"
    mace_first = [x for x in first("mace_pooled", 0.0)]
    rec_first = [x for x in first("mace", 0.0)]
    p_rand = 20 / len(feasible)
    m.update(CdFeasible=len(feasible), CdSpace=len(sweep), CdOptimum=f"{optimum:,}", CdSecond=f"{int(land['second_best']):,}",
             CdWithinOne=land["within_1pct"], CdDefault=f"{default:,}", CdDefaultGain=pct(1 - optimum / default),
             CdMaceRange=f"{min(mace_first)} to {max(mace_first)}", CdMaceMed=f"{statistics.median(mace_first):g}",
             CdMaceSearches=len(mace_first), CdMaceRecorded=len(rec_first),
             CdMaceReplays=len(mace_first) - len(rec_first),
             CdRandExactRate=pct(p_rand), CdRandAllHit=pval(p_rand ** len(mace_first)),
             CdTpeP=pval(fisher(len(mace_first), len(mace_first), *map(int, summary["tpe_feasible"]["reached_optimum_within_20"].split("/")))),
             CdLargest=pct(float(summary["largest_capacity"]["regret@20_median"])))
    # Round 0 is the first batch of proposals, made before any simulation result.
    con = sqlite3.connect(f"file:{BACKUP / 'vm5' / 'small' / 'codesign_v4.db'}?mode=ro", uri=True)
    rec_r0 = sum(1 for (rid,) in con.execute("SELECT run_id FROM runs WHERE method = 'codesign_mace' AND "
                                              "task = 'ariane-2x2-matmul-codesign'")
                 if con.execute("SELECT COUNT(*) FROM evaluations WHERE run_id = ? AND round = 0 AND sim_time = ?",
                                (rid, optimum)).fetchone()[0])
    con.close()
    replay = [r for r in read("codesign/mace_replay_runs.csv") if r["model"] == "gemini-2.5-flash"]
    rep_r0 = len({r["run"] for r in replay if r["round"] == "0" and r["sim_time"] == str(optimum)})
    m.update(CdRoundZero=rec_r0 + rep_r0)

    # Median best finish (thousand cycles) after each evaluation, for the figure.
    cols = (("mace", "mace_pooled"), ("bayes", "tpe_feasible"), ("random", "random_feasible"), ("grid", "grid18"))
    OUT.joinpath("figures").mkdir(parents=True, exist_ok=True)
    with open(OUT / "figures" / "codesign.dat", "w") as fh:
        fh.write("sims " + " ".join(c for c, _ in cols) + "\n")
        for k in range(1, 21):
            vals = []
            for _, method in cols:
                rs = [c[k] for c in curves[method].values() if k in c and math.isfinite(c[k])]
                vals.append(f"{kcycles(optimum * (1 + statistics.median(rs))):.3f}" if rs else "nan")
            fh.write(f"{k} " + " ".join(vals) + "\n")


def scripted(m: dict) -> None:
    rows = read("scripted_baseline/scripted_baseline.csv")
    for tag, suite in (("Main", "main suite"), ("TOne", "T1")):
        rs = [r for r in rows if r["suite"] == suite]
        m[f"Script{tag}Pass"] = f"{sum(r['passed'] == 'True' for r in rs)}/{len(rs)}"
        m[f"Script{tag}Time"] = f"{statistics.median(float(r['wall_s']) for r in rs):.0f}"


def main() -> int:
    m: dict = {}
    scripted(m)
    gate(m)
    generic(m)
    repair(m)
    codesign(m)
    OUT.mkdir(parents=True, exist_ok=True)
    lines = ["% Written by scripts/reframe/access_numbers.py from results/reframe/ and runs/eval_backup/; do not edit by hand."]
    lines += [f"\\newcommand{{\\r{k}}}{{{v}}}" for k, v in sorted(m.items())]
    (OUT / "numbers_reframe.tex").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
