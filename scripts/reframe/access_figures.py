"""Figure data for the IEEE Access paper, written to paper/access/figures/*.dat, and the numbers the text quotes about
the figures, written as LaTeX macros to paper/access/numbers_figures.tex.

The sources are those of access_numbers.py (results/reframe/ and the run databases in runs/eval_backup/). Runs are
selected as mace.eval.report selects them: a run that a later run of the same job replaced is left out, and so is a
run still in progress. Each comparison's pass counts are checked against results/reframe/stats/cells.csv.

Run, in WSL, from the repo root:
    python scripts/reframe/access_figures.py
"""

from __future__ import annotations

import csv
import json
import math
import sqlite3
import statistics
import sys
from collections import Counter, defaultdict
from pathlib import Path

from access_numbers import BACKUP, OUT, fisher, kcycles, newcombe, pct, read, wilson

FIG = OUT / "figures"
DEFAULT_MODEL = "gemini-2.5-flash"
OLD_BUGS = ("ariane-2x2-hello-rtlfault", "ariane-2x2-accu-rtlfault", "pico-2x2-addi-rtlfault")
TWO_ERRORS = ("pico-2x2-lw-twofault", "ariane-2x2-hello-twofault", "pico-2x2-addi-rtlfault-nohint")
NO_HINT = ("pico-2x2-addi-nohint", "pico-2x2-lw-nohint", "pico-4x2-addi-nohint")


def runs(db: str, methods=None, prefix: str | None = None, exclude: str | None = None, tasks=None,
         like: str | None = None) -> list[dict]:
    """Finished, current runs of *db*, one dict per run, as mace.eval.report.run_rows reads them."""
    con = sqlite3.connect(f"file:{BACKUP / db}?mode=ro", uri=True)
    rows = con.execute("SELECT run_id, task, method, repeat, status, started_at, finished_at, meta FROM runs "
                       "WHERE task IS NOT NULL AND repeat IS NOT NULL ORDER BY started_at").fetchall()
    out = []
    for run_id, task, method, repeat, status, start, end, meta in rows:
        model = (json.loads(meta) if meta else {}).get("model")
        label = method if not model or model == DEFAULT_MODEL else f"{method}@{model}"
        out.append(dict(run_id=run_id, task=task, label=label, repeat=repeat, status=status, start=start, end=end))
    latest = {(r["task"], r["label"], r["repeat"]): r["run_id"] for r in out}
    keep = []
    for r in out:
        if latest[(r["task"], r["label"], r["repeat"])] != r["run_id"] or r["status"] == "running":
            continue
        if methods and r["label"] not in methods:
            continue
        if prefix and not r["label"].startswith(prefix):
            continue
        if exclude and r["label"].startswith(exclude):
            continue
        if tasks and r["task"] not in tasks:
            continue
        if like and not (r["task"].startswith(like[0]) and r["task"].endswith(like[1])):
            continue
        rid = r["run_id"]
        n, inp, outp, think, usd, llm_s = con.execute(
            "SELECT COUNT(*), COALESCE(SUM(input_tokens), 0), COALESCE(SUM(output_tokens), 0), "
            "COALESCE(SUM(thinking_tokens), 0), COALESCE(SUM(usd), 0), COALESCE(SUM(wall_s), 0) "
            "FROM llm_calls WHERE run_id = ?", (rid,)).fetchone()
        tasks_rows = con.execute("SELECT build_s, run_s, programs FROM tasks WHERE run_id = ?", (rid,)).fetchall()
        r.update(db=db, passed=r["status"] == "passed", wall=(r["end"] - r["start"]) if r["end"] else None,
                 calls=n, input=inp, output=outp, thinking=think, usd=usd, llm_s=llm_s,
                 build_s=sum(b or 0.0 for b, _, _ in tasks_rows), run_s=sum(s or 0.0 for _, s, _ in tasks_rows),
                 builds=[b for b, _, _ in tasks_rows if b and b > 0],
                 sims=[s / len(json.loads(p)) for _, s, p in tasks_rows if s and p and json.loads(p)])
        keep.append(r)
    con.close()
    return keep


def l1_runs() -> list[dict]:
    """The two-error repair runs with carried edits (Phase 5 L1), from results/reframe/llm_runs/runs.csv."""
    return [dict(db="p5/l1.db", run_id=r["run_id"], passed=r["passed"] == "True", usd=float(r["usd"]),
                 calls=int(r["llm_calls"]), wall=float(r["wall_s"]))
            for r in read("llm_runs/runs.csv") if r["stage"] == "L1"]


def write(name: str, header: list[str], rows: list[list], sep: str = " ") -> None:
    FIG.mkdir(parents=True, exist_ok=True)
    with open(FIG / name, "w") as fh:
        fh.write(f"% Written by scripts/reframe/access_figures.py.\n")
        fh.write(sep.join(header) + "\n")
        for row in rows:
            fh.write(sep.join(f"{v:.4g}" if isinstance(v, float) else str(v) for v in row) + "\n")


# Rows that an older MACE ran on a task set that a later row also covers. Pooled totals leave them out, so that each
# task set, and each retry-agent run, counts once.
SUPERSEDED = ("Two errors, no carried edits", "Held-out, no closest names")


# Each comparison of MACE against the retry agent: its label, MACE's runs, and the retry agent's runs. The edits-off
# and reverted-fix controls are left out, since a pass there is a false pass.
def comparisons() -> list[tuple[str, str, list[dict], list[dict]]]:
    two_retry = runs("next/hard.db", methods={"retry_agent_rtl"}, tasks=TWO_ERRORS)
    return [
        ("Main bring-up", "19 bring-up tasks", runs("vm5/big/main_v4.db", methods={"mace"}),
         runs("vm3/main_v2.db", methods={"retry_agent"})),
        ("OpenSPARC T1", "7 OpenSPARC T1 tasks", runs("vm5/small/t1_v4b.db", methods={"mace"}),
         runs("vm2/t1.db", methods={"retry_agent"})),
        ("Broken first plan", "seeded faults", runs("vm5/small/seeded_v4.db", prefix="seeded_", exclude="seeded_retry_"),
         runs("vm3/seeded_h2h_v2.db", prefix="seeded_retry_")),
        ("Tuned RTL bugs", "3 bugs pooled", runs("vm5/b/directed_old.db", methods={"mace_rtl"}, tasks=OLD_BUGS),
         runs("vm2/rtl_faults.db", methods={"retry_agent_rtl"}, tasks=OLD_BUGS)),
        ("New build errors", "tuning bugs, before the close-names fix",
         runs("next/rtl_pico.db", methods={"mace_rtl"}), runs("next/rtl_pico.db", methods={"retry_agent_rtl"})),
        ("Held-out, no closest names", "held-out bugs, without the fix",
         runs("next/rtl_control.db", methods={"mace_rtl"}), runs("next/rtl_control.db", methods={"retry_agent_rtl"})),
        ("Held-out, closest names", "held-out bugs, with the fix",
         runs("next/rtl_heldout.db", methods={"mace_rtl"}), runs("next/rtl_heldout.db", methods={"retry_agent_rtl"})),
        ("Two errors, no carried edits", "all two-error RTL tasks",
         runs("next/hard.db", methods={"mace_rtl"}, tasks=TWO_ERRORS), two_retry),
        ("Two errors, carried edits", None, l1_runs(), two_retry),
        ("Define unnamed", "no-hint tasks", runs("next/hard.db", methods={"mace"}, tasks=NO_HINT),
         runs("next/hard.db", methods={"retry_agent"}, tasks=NO_HINT)),
        ("Generic tile, 2x2", "all cores 2x2", runs("vm5/local/generic_v6.db", methods={"mace"}, like=("integrate-", "-2x2")),
         runs("p5/l2.db", methods={"retry_agent_rtl"}, like=("integrate-", "-2x2"))),
    ]


def check_counts(comps) -> None:
    """Each comparison's MACE count must equal the one stats/cells.csv records for that cell."""
    cells = {(r["label"], r["method"]): (int(r["passed"]), int(r["runs"])) for r in read("stats/cells.csv")}
    for label, cell, mace, retry in comps:
        if cell is None:
            continue
        got = (sum(r["passed"] for r in mace), len(mace))
        want = [v for (lab, meth), v in cells.items() if lab == cell and not meth.startswith(("retry", "seeded_retry", "expert"))]
        assert got in want, (label, got, want)
        got_r = (sum(r["passed"] for r in retry), len(retry))
        want_r = [v for (lab, meth), v in cells.items() if lab == cell and meth.startswith(("retry", "seeded_retry"))]
        assert not want_r or got_r in want_r, (label, got_r, want_r)


def forest(m: dict, comps) -> None:
    rows = []
    for i, (label, _, mace, retry) in enumerate(reversed(comps)):
        k1, n1 = sum(r["passed"] for r in mace), len(mace)
        k2, n2 = sum(r["passed"] for r in retry), len(retry)
        lo, hi = newcombe(k1, n1, k2, n2)
        d = k1 / n1 - k2 / n2
        rows.append([i, f"{{{label}\\\\{k1}/{n1} vs {k2}/{n2}}}", 100 * d, 100 * (d - lo), 100 * (hi - d),
                     f"{fisher(k1, n1, k2, n2):.3g}"])
    write("forest.dat", ["y", "label", "diff", "lo", "hi", "p"], rows, sep=",")
    sig = [r for r in rows if float(r[5]) < 0.05]
    m.update(FgComparisons=len(rows), FgSignificant=len(sig))
    diff = {c[0]: 100 * (sum(r["passed"] for r in c[2]) / len(c[2]) - sum(r["passed"] for r in c[3]) / len(c[3]))
            for c in comps}
    m.update(FgLeadTwo=f"{diff['Two errors, carried edits']:.0f}", FgLeadHeld=f"{diff['Held-out, no closest names']:.0f}",
             FgLeadRetry=f"{-diff['Two errors, no carried edits']:.0f}")
    m["FgMaxRunUsd"] = f"{max(r['usd'] for c in comps for r in c[2] + c[3]):.2f}"
    # Mantel-Haenszel risk difference across the comparisons, weighted n1 n2 / (n1 + n2), with the Greenland-Robins
    # variance. Each task set is one stratum, at the latest MACE that ran on it.
    def mantel_haenszel(strata) -> tuple[float, float, float]:
        num = den = var_num = 0.0
        for _, _, mace, retry in strata:
            k1, n1 = sum(r["passed"] for r in mace), len(mace)
            k2, n2 = sum(r["passed"] for r in retry), len(retry)
            w = n1 * n2 / (n1 + n2)
            num += w * (k1 / n1 - k2 / n2)
            den += w
            var_num += (k1 * (n1 - k1) * n2 ** 3 + k2 * (n2 - k2) * n1 ** 3) / (n1 * n2 * (n1 + n2) ** 2)
        rd, se = num / den, math.sqrt(var_num) / den
        return rd, rd - 1.959964 * se, rd + 1.959964 * se

    pooled = [c for c in comps if c[0] not in SUPERSEDED]
    rd, lo, hi = mantel_haenszel(pooled)
    # The same over the task sets that need repair or a new wrapper, where the methods can differ.
    hard = [c for c in pooled if c[0] not in ("Main bring-up", "OpenSPARC T1", "Broken first plan")]
    hrd, hlo, hhi = mantel_haenszel(hard)
    m.update(FgMhHardDiff=f"{100 * hrd:.1f}", FgMhHardLo=f"{100 * hlo:.1f}", FgMhHardHi=f"{100 * hhi:.1f}",
             FgMhHardLoAbs=f"{abs(100 * hlo):.1f}",
             FgMhHardSets=len(hard),
             FgHardMace=f"{sum(sum(r['passed'] for r in c[2]) for c in hard)}/{sum(len(c[2]) for c in hard)}",
             FgHardRetry=f"{sum(sum(r['passed'] for r in c[3]) for c in hard)}/{sum(len(c[3]) for c in hard)}")
    m.update(FgMhDiff=f"{100 * rd:.1f}", FgMhLo=f"{100 * lo:.1f}", FgMhHi=f"{100 * hi:.1f}",
             FgPooledSets=len(pooled),
             FgPooledMace=f"{sum(sum(r['passed'] for r in c[2]) for c in pooled)}/{sum(len(c[2]) for c in pooled)}",
             FgPooledRetry=f"{sum(sum(r['passed'] for r in c[3]) for c in pooled)}/{sum(len(c[3]) for c in pooled)}")


def power(m: dict) -> None:
    """Exact power of the two-sided Fisher test at alpha 0.05, for two arms of n runs whose pass rates sit
    symmetrically about one half, the case with the widest spread."""
    def pmf(n: int, p: float) -> list[float]:
        return [math.comb(n, k) * p ** k * (1 - p) ** (n - k) for k in range(n + 1)]

    sizes = (5, 15, 20, 25)
    reject = {n: [[fisher(a, n, b, n) < 0.05 for b in range(n + 1)] for a in range(n + 1)] for n in sizes}
    diffs = [i / 50 for i in range(0, 46)]
    rows, mdd = [], {}
    for d in diffs:
        row = [100 * d]
        for n in sizes:
            p1, p2 = pmf(n, 0.5 + d / 2), pmf(n, 0.5 - d / 2)
            pw = sum(p1[a] * p2[b] for a in range(n + 1) for b in range(n + 1) if reject[n][a][b])
            row.append(pw)
            if pw >= 0.8 and n not in mdd:
                mdd[n] = d
        rows.append(row)
    write("power.dat", ["diff"] + [f"n{n}" for n in sizes], rows)
    for n, word in zip(sizes, ("Five", "Fifteen", "Twenty", "TwentyFive")):
        m[f"FgMdd{word}"] = f"{100 * mdd[n]:.0f}" if n in mdd else "--"


def costs(m: dict, comps) -> None:
    """Mean LLM dollars and calls per run, for each comparison with LLM calls on both sides."""
    rows = []
    for i, (label, _, mace, retry) in enumerate(reversed(comps)):
        mu = sum(r["usd"] for r in mace) / len(mace)
        ru = sum(r["usd"] for r in retry) / len(retry)
        mc = sum(r["calls"] for r in mace) / len(mace)
        rc = sum(r["calls"] for r in retry) / len(retry)
        rows.append([i, f"{{{label}}}", mu, ru, mc, rc])
    write("cost.dat", ["y", "label", "mace_usd", "retry_usd", "mace_calls", "retry_calls"], rows, sep=",")
    pooled = [c for c in comps if c[0] not in SUPERSEDED]
    tot_m = sum(r["usd"] for c in pooled for r in c[2])
    tot_r = sum(r["usd"] for c in pooled for r in c[3])
    calls_m = sum(r["calls"] for c in pooled for r in c[2])
    calls_r = sum(r["calls"] for c in pooled for r in c[3])
    pass_m = sum(r["passed"] for c in pooled for r in c[2])
    pass_r = sum(r["passed"] for c in pooled for r in c[3])
    m.update(FgUsdPassMace=f"{100 * tot_m / pass_m:.1f}", FgUsdPassRetry=f"{100 * tot_r / pass_r:.1f}",
             FgUsdPassMore=f"{100 * ((tot_m / pass_m) / (tot_r / pass_r) - 1):.0f}")
    m.update(FgUsdMace=f"{tot_m:.2f}", FgUsdRetry=f"{tot_r:.2f}", FgUsdMore=f"{100 * (tot_m / tot_r - 1):.0f}",
             FgCallsMore=f"{100 * (calls_m / calls_r - 1):.0f}",
             FgRunsMace=sum(len(c[2]) for c in pooled), FgRunsRetry=sum(len(c[3]) for c in pooled))
    # On the repair task sets, how many times as many LLM calls a MACE run made as a retry-agent run.
    repair = [c for c in pooled if c[0] not in ("Main bring-up", "OpenSPARC T1", "Broken first plan")]
    ratio = [statistics.mean(r["calls"] for r in c[2]) / statistics.mean(r["calls"] for r in c[3]) for c in repair]
    m.update(FgRepairCallRatioLo=f"{min(ratio):.1f}", FgRepairCallRatioHi=f"{max(ratio):.1f}")
    main_m, main_r = comps[0][2], comps[0][3]
    m.update(FgMainCallsMace=f"{statistics.mean(r['calls'] for r in main_m):.2f}",
             FgMainCallsRetry=f"{statistics.mean(r['calls'] for r in main_r):.2f}",
             FgMainUsdMace=f"{1000 * statistics.mean(r['usd'] for r in main_m):.1f}",
             FgMainUsdRetry=f"{1000 * statistics.mean(r['usd'] for r in main_r):.1f}")


def call_sources(m: dict, comps) -> None:
    """Where MACE's extra LLM calls fall: the fast path's one-design iterations, and MACE's calls by phase."""
    pooled = [c for c in comps if c[0] not in SUPERSEDED]
    hard = [c for c in pooled if c[0] not in ("Main bring-up", "OpenSPARC T1", "Broken first plan")]

    def extra(sets):
        return sum(r["calls"] for c in sets for r in c[2]) - sum(r["calls"] for c in sets for r in c[3])

    m["FgHardExtraShare"] = pct(extra(hard) / extra(pooled), 0)

    def scan(mace):
        """Iterations, one-design (fast-path) iterations, RTL tasks, and LLM calls by phase over *mace*'s runs."""
        its = fast = rtl = 0
        phases = Counter()
        for r in mace:
            con = sqlite3.connect(f"file:{BACKUP / r['db']}?mode=ro", uri=True)
            its += con.execute("SELECT COUNT(*) FROM iterations WHERE run_id = ?", (r["run_id"],)).fetchone()[0]
            fast += con.execute("SELECT COUNT(DISTINCT iteration) FROM fast_paths WHERE run_id = ?",
                                (r["run_id"],)).fetchone()[0]
            rtl += con.execute("SELECT COUNT(*) FROM tasks WHERE run_id = ? AND kind = 'rtl'", (r["run_id"],)).fetchone()[0]
            phases.update(dict(con.execute("SELECT phase, COUNT(*) FROM llm_calls WHERE run_id = ? GROUP BY phase",
                                           (r["run_id"],)).fetchall()))
            con.close()
        assert sum(phases.values()) == sum(r["calls"] for r in mace), "calls by phase must add up to the run totals"
        return its, fast, rtl, phases

    by = {c[0]: scan(c[2]) for c in pooled}
    its, fast, _, _ = by["Main bring-up"]
    m.update(FgMainIters=its, FgMainFastIters=fast)
    # The task sets whose plans edit RTL: the repair sets with RTL tasks and the generic tile.
    edit_sets = [c[0] for c in hard if by[c[0]][2] > 0]
    assert "Define unnamed" not in edit_sets, edit_sets
    m.update(FgRtlSets=len(edit_sets), FgRtlIters=sum(by[s][0] for s in edit_sets),
             FgRtlFastIters=sum(by[s][1] for s in edit_sets))
    nohint = next(c for c in hard if c[0] == "Define unnamed")
    m.update(FgNohintIters=by["Define unnamed"][0], FgNohintFastIters=by["Define unnamed"][1],
             FgNohintPassed=sum(r["passed"] for r in nohint[2]), FgNohintRuns=len(nohint[2]),
             FgNohintCalls=f"{statistics.mean(r['calls'] for r in nohint[2]):.1f}")
    phases = sum((by[c[0]][3] for c in hard), Counter())
    total = sum(phases.values())
    m["FgHardStructShare"] = pct((phases["plan"] + phases["plan_retry"] + phases["triage"]) / total, 0)
    m["FgHardRtlTaskShare"] = pct(phases["task"] / total, 0)


def gate_by_core(m: dict) -> None:
    designs = [d for d in read("gate_ablation/designs.csv") if d["R5"] in ("accept", "reject")]
    classes = ("simulation hang or timeout", "wrong result on some tile", "environment fault", "no verdict")
    names = {"ariane": "Ariane", "sparc": "OpenSPARC T1", "pico": "PicoRV32", "generic": "Generic tile"}
    rows = []
    for i, core in enumerate(("generic", "pico", "sparc", "ariane")):
        acc = [d for d in designs if d["core"] == core and d["R1"] == "accept"]
        bad = [d for d in acc if d["R5"] == "reject"]
        by = Counter(d["class"] for d in bad)
        assert set(by) <= set(classes), by
        lo, hi = wilson(len(bad), len(acc))
        share = len(bad) / len(acc)
        rows.append([i, f"{{{names[core]}, {pct(share)}\\%\\\\{len(bad)} of {len(acc):,}}}".replace(",", "{,}")]
                    + [100 * by[c] / len(acc) for c in classes] + [100 * share, 100 * (share - lo), 100 * (hi - share)])
        tag = {"ariane": "Ariane", "sparc": "Sparc", "pico": "Pico", "generic": "Generic"}[core]
        m.update({f"FgGate{tag}Share": pct(share), f"FgGate{tag}False": len(bad), f"FgGate{tag}Accepts": f"{len(acc):,}",
                  f"FgGate{tag}Hang": by[classes[0]], f"FgGate{tag}Wrong": by[classes[1]],
                  f"FgGate{tag}Env": by[classes[2]]})
    write("gate_core.dat", ["y", "label", "hang", "wrong", "env", "noverdict", "share", "lo", "hi"], rows, sep=",")
    # By the kind of task that made the design, for the text.
    for kind, tag in (("config", "Config"), ("workload", "Workload"), ("rtl", "Rtl")):
        acc = [d for d in designs if d["kind"] == kind and d["R1"] == "accept"]
        bad = [d for d in acc if d["R5"] == "reject"]
        m.update({f"FgGateKind{tag}Share": pct(len(bad) / len(acc)), f"FgGateKind{tag}Accepts": f"{len(acc):,}"})
    allbad = [d for d in designs if d["R1"] == "accept" and d["R5"] == "reject"]
    m["FgGateHangShare"] = pct(sum(d["class"] == classes[0] for d in allbad) / len(allbad), 0)


def ablations(m: dict) -> None:
    """Median wall time of passed runs and median LLM calls for each ablation. The 19-task ablations ran on the same
    machine as the full loop's main suite (mace-eval-5big); the four 10-task ablations ran on mace-eval-5small, where
    no full-loop runs exist, so the three that keep the fast path are the reference for the one that drops it."""
    full = runs("vm5/big/main_v4.db", methods={"mace"})
    big = [("Full loop", full)]
    for name, db, method in (("No triage", "vm5/big/abl_v4b.db", "no_triage"),
                             ("One checkout", "vm5/big/abl_v4b.db", "one_checkout"),
                             ("No build reuse", "vm5/big/abl_v4b.db", "no_reuse"),
                             ("Build-only check", "vm5/big/abl_v4a.db", "build_check"),
                             ("No end at gate pass", "vm5/big/abl_v4a.db", "no_gate_pass_ends_run")):
        big.append((name, runs(db, methods={method})))
    small = [(name, runs("vm5/small/abl_a_v4.db", methods={method}))
             for name, method in (("No reports", "no_raw_evidence"), ("No narrowing", "no_narrowing"),
                                  ("No plan check", "no_plan_check"), ("No fast path", "no_fast_path"))]
    med = lambda rs: statistics.median(r["wall"] for r in rs if r["passed"])
    rows = []
    for i, (name, rs) in enumerate(reversed(big + small)):
        k, n = sum(r["passed"] for r in rs), len(rs)
        rows.append([i, f"{{{name} ({k}/{n})}}", med(rs), statistics.median(r["calls"] for r in rs)])
    write("ablation.dat", ["y", "label", "time", "calls"], rows, sep=",")
    keep_fast = [r for _, rs in small[:3] for r in rs]
    m.update(FgAblFullTime=f"{med(full):.0f}", FgAblSmallFastTime=f"{med(keep_fast):.0f}",
             FgAblNoFastTime=f"{med(small[3][1]):.0f}",
             FgAblSmallFastCalls=f"{statistics.median(r['calls'] for r in keep_fast):g}",
             FgAblSmallLo=f"{min(med(rs) for _, rs in small[:3]):.0f}",
             FgAblSmallHi=f"{max(med(rs) for _, rs in small[:3]):.0f}",
             FgAblBigTimeLo=f"{min(med(rs) for _, rs in big):.0f}", FgAblBigTimeHi=f"{max(med(rs) for _, rs in big):.0f}",
             FgAblSplit=f"{len(small) - 0.5:g}")


def time_breakdown(m: dict) -> None:
    """Shares of a passing MACE run's wall time on the main suite, and the medians by tile count."""
    rs = [r for r in runs("vm5/big/main_v4.db", methods={"mace"}) if r["passed"]]
    groups = defaultdict(list)
    for r in rs:
        core = r["task"].split("-")[0]
        x, y = (int(v) for v in r["task"].split("-")[1].split("x"))
        groups[(core, x * y)].append(r)
    share_rows, scale_rows = [], []
    order = [("ariane", 4), ("ariane", 8), ("ariane", 16), ("pico", 4), ("pico", 8), ("pico", 16)]
    for i, key in enumerate(order):
        g = groups[key]
        wall = sum(r["wall"] for r in g)
        build, sim, llm = (sum(r[f] for r in g) for f in ("build_s", "run_s", "llm_s"))
        other = wall - build - sim - llm
        assert other > -1e-6 * wall, key
        label = f"{{{'Ariane' if key[0] == 'ariane' else 'PicoRV32'} {({4: '2x2', 8: '4x2', 16: '4x4'})[key[1]]}}}"
        share_rows.append([i, label, 100 * build / wall, 100 * sim / wall, 100 * llm / wall, 100 * other / wall, len(g)])
    write("timeshare.dat", ["x", "label", "build", "sim", "llm", "other", "runs"], share_rows, sep=",")
    for tiles in (4, 8, 16):
        row = [tiles]
        for core in ("ariane", "pico"):
            g = groups[(core, tiles)]
            row += [statistics.median(b for r in g for b in r["builds"]),
                    statistics.median(s for r in g for s in r["sims"]),
                    statistics.median(r["llm_s"] for r in g)]
        scale_rows.append(row)
    write("scaling.dat", ["tiles", "ariane_build", "ariane_sim", "ariane_llm", "pico_build", "pico_sim", "pico_llm"],
          scale_rows)
    build_share = [r[2] for r in share_rows]
    llm_share = [r[4] for r in share_rows]
    m.update(FgBuildShareLo=f"{min(build_share):.0f}", FgBuildShareHi=f"{max(build_share):.0f}",
             FgLlmShareLo=f"{min(llm_share):.1f}", FgLlmShareHi=f"{max(llm_share):.1f}",
             FgSimShareHi=f"{max(r[3] for r in share_rows):.0f}")
    a, p = scale_rows[0], scale_rows[-1]
    m.update(FgArianeBuildGrowth=f"{p[1] / a[1]:.1f}", FgArianeSimGrowth=f"{p[2] / a[2]:.1f}",
             FgPicoBuildGrowth=f"{p[4] / a[4]:.1f}", FgPicoSimGrowth=f"{p[5] / a[5]:.1f}")


def codesign(m: dict) -> None:
    sweep = read("codesign/sweep.csv")
    land = read("codesign/landscape.csv")[0]
    optimum = int(land["optimum"])
    key = lambda r: (int(r["l1d_size"]), int(r["l1d_assoc"]), int(r["l15_size"]), int(r["l2_size"]), int(r["l2_assoc"]))
    default = next(r for r in sweep if key(r) == (8192, 4, 8192, 65536, 4))
    budget = float(default["area_um2"])
    l1d = sorted({(int(r["l1d_size"]), int(r["l1d_assoc"])) for r in sweep})
    cols = sorted({(int(r["l15_size"]), int(r["l2_size"]), int(r["l2_assoc"])) for r in sweep})
    cell = {key(r): r for r in sweep}
    assert len(l1d) * len(cols) == len(sweep) == len(cell)
    # The heat map: rows are L1D geometries, columns L1.5 and L2 geometries, and a cell is the speed-up over the
    # default design; an infeasible design has no value.
    heat = []
    base = int(default["sim_time"])
    for yi, (ds, da) in enumerate(l1d):
        for xi, (s15, s2, a2) in enumerate(cols):
            r = cell[(ds, da, s15, s2, a2)]
            heat.append([xi, yi, base / int(r["sim_time"]) if r["sim_time"] else "nan"])
    write("cd_heat.dat", ["x", "y", "s"], heat)
    m.update(FgCdSpeedMax=f"{base / optimum:.2f}", FgCdSpeedMin=f"{base / max(int(r['sim_time']) for r in sweep if r['sim_time']):.2f}")
    opt = next(r for r in sweep if r["sim_time"] and int(r["sim_time"]) == optimum)
    m.update(FgCdOptX=cols.index((int(opt["l15_size"]), int(opt["l2_size"]), int(opt["l2_assoc"]))),
             FgCdOptY=l1d.index((int(opt["l1d_size"]), int(opt["l1d_assoc"]))),
             FgCdDefX=cols.index((8192, 65536, 4)), FgCdDefY=l1d.index((8192, 4)),
             FgCdRows=len(l1d), FgCdCols=len(cols))
    # The landscape: area against finish time for the feasible designs.
    feas = [r for r in sweep if r["sim_time"]]
    within = [r for r in feas if int(r["sim_time"]) <= optimum * 1.01]
    write("cd_land.dat", ["area", "cycles", "near"],
          [[float(r["area_um2"]) / budget, kcycles(r["sim_time"]), int(int(r["sim_time"]) <= optimum * 1.01)]
           for r in feas])
    write("cd_points.dat", ["area", "cycles"],
          [[float(r["area_um2"]) / budget, kcycles(r["sim_time"])] for r in (opt, default)])
    areas = [float(r["area_um2"]) / budget for r in feas]
    times = [kcycles(r["sim_time"]) for r in feas]
    m.update(FgCdNearSixteen=sum(int(r["l1d_size"]) == 16384 for r in within))
    m.update(FgCdOptArea=pct(float(opt["area_um2"]) / budget, 0), FgCdNear=len(within),
             FgCdNearAreaLo=pct(min(float(r["area_um2"]) / budget for r in within), 0),
             FgCdNearAreaHi=pct(max(float(r["area_um2"]) / budget for r in within), 0),
             FgCdCorr=f"{statistics.correlation(areas, times):.2f}",
             FgCdWorst=f"{max(times):.1f}", FgCdOverBudget=len(sweep) - len(feas))
    # Main effects: the best finish over the feasible designs at each level of one parameter.
    def best_by(field: str) -> dict:
        out = defaultdict(lambda: math.inf)
        for r in feas:
            out[int(r[field])] = min(out[int(r[field])], int(r["sim_time"]))
        return out
    l1d_best = best_by("l1d_size")
    m.update(FgCdLOneSmallBest=f"{100 * (l1d_best[2048] / optimum - 1):.0f}")
    # The 16 KB L1D rows: direct-mapped is near the optimum with any L1.5, 4-way only with the 16 KB L1.5.
    row = lambda da: [int(r["sim_time"]) for r in feas if (int(r["l1d_size"]), int(r["l1d_assoc"])) == (16384, da)]
    four_small = [int(r["sim_time"]) for r in feas if (int(r["l1d_size"]), int(r["l1d_assoc"])) == (16384, 4)
                  and int(r["l15_size"]) < 16384]
    m.update(FgCdOneWayWorst=f"{100 * (max(row(1)) / optimum - 1):.1f}",
             FgCdFourWaySmall=f"{kcycles(min(four_small)):.1f}", FgCdFourWaySmallGap=f"{100 * (min(four_small) / optimum - 1):.0f}")
    # With L1D and L1.5 fixed, how much the L2 geometry moves the finish time (largest relative spread).
    spread = []
    for (ds, da) in l1d:
        for s15 in sorted({c[0] for c in cols}):
            ts = [int(cell[(ds, da, s15, s2, a2)]["sim_time"]) for (c15, s2, a2) in cols
                  if c15 == s15 and cell[(ds, da, s15, s2, a2)]["sim_time"]]
            if len(ts) > 1:
                spread.append(max(ts) / min(ts) - 1)
    m.update(FgCdLTwoSpread=f"{100 * max(spread):.1f}", FgCdLTwoSpreadMed=f"{100 * statistics.median(spread):.1f}")
    l1d_spread = []
    for (s15, s2, a2) in cols:
        ts = [int(cell[(ds, da, s15, s2, a2)]["sim_time"]) for (ds, da) in l1d if cell[(ds, da, s15, s2, a2)]["sim_time"]]
        if len(ts) > 1:
            l1d_spread.append(max(ts) / min(ts) - 1)
    m.update(FgCdLOneSpreadMed=f"{100 * statistics.median(l1d_spread):.0f}")

    # Share of searches at the optimum (exact, and within 1%) after each evaluation.
    curves: dict = {}
    for r in read("codesign/replay_curves.csv"):
        curves.setdefault(r["method"], {}).setdefault(r["run"], {})[int(r["k"])] = float(r["regret"])
    methods = (("mace", "mace_pooled"), ("tpe", "tpe_feasible"), ("tpeplain", "tpe_plain"),
               ("random", "random_feasible"))
    for name, tol in (("cd_ecdf.dat", 0.0), ("cd_ecdf1.dat", 0.01)):
        rows = []
        for k in range(1, 21):
            row = [k]
            for _, method in methods:
                runs_ = curves[method].values()
                row.append(sum(any(c.get(j, math.inf) <= tol + 1e-12 for j in range(1, k + 1)) for c in runs_)
                           / len(runs_))
            rows.append(row)
        write(name, ["k"] + [t for t, _ in methods], rows)
        if tol == 0.0:
            at = {k: r for k, r in zip(range(1, 21), rows)}
            m.update(FgCdMaceAtFive=pct(at[5][1], 0), FgCdTpeAtFive=pct(at[5][2], 0),
                     FgCdTpeAtTwenty=pct(at[20][2], 0), FgCdRandAtTwenty=pct(at[20][4], 0))
    # The grid search's single curve, for the median-curve figure's companion.
    grid = curves["grid18"]
    m["FgCdGridExact"] = sum(any(v <= 1e-12 for v in c.values()) for c in grid.values())


def generic_attempts(m: dict) -> None:
    """The outcome of each attempt of the generic-tile 2x2 runs: passed, or the failure class of its best task."""
    runs_csv = read("generic_taxonomy/runs.csv")
    iters = read("generic_taxonomy/iterations.csv")
    rank = {"wrapper build error": 0, "build timeout": 0, "no core fetched": 1, "fetched, never finished": 2}
    for tag, db, method, path in (("mace", "v6", "mace", "vm5/local/generic_v6.db"),
                                  ("retry", "l2", "retry_agent_rtl", "p5/l2.db")):
        rs = [r for r in runs_csv if r["db"] == db and r["method"] == method and r["mesh"] == "2x2"]
        fails = defaultdict(list)
        for it in iters:
            if it["db"] == db and it["method"] == method and it["mesh"] == "2x2":
                fails[(it["run_id"], int(it["iteration"]))].append(it["class"])
        con = sqlite3.connect(f"file:{BACKUP / path}?mode=ro", uri=True)
        counts = [[0, 0, 0, 0, 0] for _ in range(5)]  # passed, build error, no fetch, hang, no design
        for r in rs:
            n = int(r["iterations"])
            for i in range(n):
                f = fails.get((r["run_id"], i))
                if f:
                    counts[i][1 + max(rank[c] for c in f)] += 1
                elif i == n - 1 and r["status"] == "passed":
                    counts[i][0] += 1
                else:
                    # An attempt whose reply named no design, so nothing was built.
                    tasks = con.execute("SELECT num_tasks FROM iterations WHERE run_id = ? AND iteration = ?",
                                        (r["run_id"], i)).fetchone()[0]
                    assert tasks == 0, (tag, r["run_id"], i, r["status"], tasks)
                    counts[i][4] += 1
        con.close()
        write(f"gen_{tag}.dat", ["attempt", "passed", "build", "nofetch", "hang", "nodesign"],
              [[i + 1] + c for i, c in enumerate(counts)])
        m[f"FgGen{'Mace' if tag == 'mace' else 'Retry'}NoDesign"] = sum(c[4] for c in counts)
        first = counts[0]
        cap = "Mace" if tag == "mace" else "Retry"
        m.update({f"FgGen{cap}FirstPass": first[0], f"FgGen{cap}FirstBuild": first[1],
                  f"FgGen{cap}LatePass": sum(c[0] for c in counts[1:]),
                  f"FgGen{cap}Attempts": sum(sum(c) for c in counts)})


def main() -> int:
    m: dict = {}
    comps = comparisons()
    check_counts(comps)
    forest(m, comps)
    costs(m, comps)
    call_sources(m, comps)
    power(m)
    gate_by_core(m)
    ablations(m)
    time_breakdown(m)
    codesign(m)
    generic_attempts(m)
    lines = ["% Written by scripts/reframe/access_figures.py; do not edit by hand."]
    lines += [f"\\newcommand{{\\{k}}}{{{v}}}" for k, v in sorted(m.items())]
    (OUT / "numbers_figures.tex").write_text("\n".join(lines) + "\n")
    print("\n".join(lines))
    for name in sorted(FIG.glob("*.dat")):
        print(f"--- {name.name}\n" + name.read_text())
    return 0


if __name__ == "__main__":
    sys.exit(main())
