"""Numbers that the revised IEEE Access paper adds: the planted-fault study, the stalled-tile sweep, the re-check of the
accepted repairs, the cache co-design of three programs, and the model comparison.

access_numbers.py and access_figures.py compute the numbers the first submission already had, and access_figures.py the
data of every figure. This script reads results/reframe/ and, for the model comparison, runs/eval_backup/. It prints one
"name = value" line per number and checks counts that two files both hold.

Run from the repo root:
    python scripts/reframe/access_revision.py
"""

from __future__ import annotations

import csv
import json
import math
import random
import re
import sqlite3
import statistics
import sys
from collections import Counter, defaultdict

from access_numbers import BACKUP, RES, fisher, kcycles, pct, read, wilson

GATE = "gate_ablation/"
FIVE = ("addi.S", "lw.S", "jal.S", "mul.S", "beq.S")
CANNOT = {"M010", "M015", "M017", "M058", "M086",  # among the 60 (mutation_pico_README.md)
          "M004", "M006", "M008", "M009", "M033", "M034", "M035", "M036", "M037"}  # among the 40
HIDDEN = {"M011", "M012"}  # faults in a reset that Verilator's zero start hides


def score(k: int, n: int) -> str:
    lo, hi = wilson(k, n)
    return f"{k}/{n} = {pct(k / n)}% ({pct(lo)} to {pct(hi)})"


def mutation(m: dict) -> None:
    sixty = [r for r in read(GATE + "mutation_pico.csv") if r["id"] != "M000"]
    isa = [r for r in read(GATE + "mutation_pico_isa.csv") if r["id"] != "M000"]
    forty = [r for r in read(GATE + "mutation_pico_unseen.csv") if r["id"] != "M000"]
    tile = {r["id"]: r for r in read(GATE + "mutation_pico_tile_tests.csv") if r["stage"] != "control"}
    assert len(sixty) == 60 and len(forty) == 40 and not {r["id"] for r in sixty} & {r["id"] for r in forty}
    assert all(r["build_ok"] == "True" for r in sixty + forty + isa)
    five = {r["id"] for r in sixty if r["status"] == "killed"} | {r["id"] for r in forty if r["killed_by_five"] == "True"}
    assert {r["id"] for r in isa} == {r["id"] for r in sixty} - five
    tests = {r["id"]: r["failed_program"] for r in isa + forty if r["status"] == "killed" and r["id"] not in five}
    # OpenPiton's store and atomic tests write words that every tile shares, so the gate no longer runs them on a mesh.
    # The faults that only they had caught ran again with the per-tile tests that replace them.
    moved = {i for i, p in tests.items() if p in ("sb.S", "sh.S", "sw.S", "amoand_w.S", "amominu_w.S")}
    assert moved == set(tile), (moved, set(tile))
    now = five | (set(tests) - moved) | {i for i, r in tile.items() if r["status"] == "killed"}
    ids60, ids40 = {r["id"] for r in sixty}, {r["id"] for r in forty}
    for name, ids in (("60 used to choose the tests", ids60), ("40 not used", ids40), ("all 100", ids60 | ids40)):
        m[f"faults, {name}: five programs"] = score(len(five & ids), len(ids))
        m[f"faults, {name}: stronger gate"] = score(len(now & ids), len(ids))
        m[f"faults, {name}: stronger gate without faults that cannot change a result"] = score(
            len(now & ids), len(ids - CANNOT))
    first = Counter(r["failed_program"] for r in sixty + forty if r["id"] in five)
    m["faults: addi.S alone (it runs first)"] = score(first["addi.S"], 100)
    m["faults: first failing program of the five"] = dict(first)
    left = (ids60 | ids40) - now
    assert CANNOT | HIDDEN <= left
    m["faults: survivors of the stronger gate"] = (f"{len(left)}: {len(CANNOT)} cannot change a result, {len(HIDDEN)} hidden "
                                                   f"by the simulator, {len(left) - len(CANNOT) - len(HIDDEN)} not exercised "
                                                   f"({', '.join(sorted(left - CANNOT - HIDDEN))})")
    region = {r["id"]: r["region"] for r in sixty + forty}
    m["faults by region (n, five, stronger)"] = {
        g: (n, sum(region[i] == g for i in five), sum(region[i] == g for i in now))
        for g, n in Counter(region.values()).most_common()}
    m["faults: tile 0 caught too, of the 60"] = sum(r["tile0_caught"] == "True" for r in sixty if r["status"] == "killed")
    cov = {r["set"]: r for r in read(GATE + "coverage_pico.csv")}
    m["coverage of picorv32.v lines, five and 46 programs"] = [cov[s]["core_percent"] for s in ("five gate programs", "all 46 programs")]


def sweep(m: dict) -> None:
    rows = read(GATE + "tile_sweep.csv")
    for mesh in ("2x2", "4x4"):
        rs = [r for r in rows if r["mesh"] == mesh]
        m[f"sweep {mesh}: accepted of {len(rs)}"] = {k: sum(r[k] == "accept" for r in rs) for k in ("R1", "R2", "R3", "R4")}
    m["sweep: tile 0 accepted"] = score(sum(r["R2"] == "accept" for r in rows), len(rows))


def recheck(m: dict) -> None:
    items = [r for r in read(GATE + "pico_recheck_fixes_items.csv") if r["kind"] == "rtl"]
    ok = [r for r in items if r["build_ok"] == r["defines_match"] == r["control_passed"] == "True"
          and r["tests_run"] == r["tests_passed"] and not r["failed_tests"]]
    m["re-check: repairs that pass the stronger gate"] = f"{score(len(ok), len(items))}, {sum(int(r['records']) for r in items)} records"
    stale = Counter((r["group"], r["verdict"]) for r in read("codesign/workload_sweep.csv") if r["program"] == "stale_lines.c")
    m["stale_lines.c by rule group"] = dict(stale)


def caches(m: dict) -> None:
    table = [r for r in read("codesign/sweep.csv") if r["sim_time"]]
    sets = lambda r, c: int(r[f"{c}_size"]) // int(r[f"{c}_assoc"])
    valid = [r for r in table if sets(r, "l1d") <= sets(r, "l15")]
    runs = {(r["design"], r["program"]): r["sim_time"] for r in read("codesign/workload_sweep.csv") if r["verdict"] == "pass"}
    times = {"matmul.c": {r["design"]: kcycles(r["sim_time"]) for r in valid}}
    for p in ("stream_dot.c", "shared_table.c"):
        times[p] = {r["design"]: kcycles(runs[r["design"], p]) for r in valid}
    name = {r["design"]: " ".join(f"{c.upper()} {int(r[f'{c}_size']) // 1024}K/{r[f'{c}_assoc']}" for c in ("l1d", "l15", "l2"))
            for r in valid}
    default = next(r["design"] for r in valid if name[r["design"]] == "L1D 8K/4 L15 8K/4 L2 64K/4")
    area = {r["design"]: float(r["area_um2"]) for r in valid}
    m["caches: within the budget, and valid"] = (len(table), len(valid))
    best = {p: min(t, key=t.get) for p, t in times.items()}
    for p, t in times.items():
        b = t[best[p]]
        m[f"caches, {p}"] = dict(best=name[best[p]], kcycles=round(b, 1), default=round(t[default], 1),
                                 default_over_best=round(t[default] / b, 3), worst_over_best=round(max(t.values()) / b, 2),
                                 within={q: sum(v <= b * (1 + q / 100) for v in t.values()) for q in (1, 2, 5)},
                                 area=round(area[best[p]] / area[default], 3))
        m[f"caches, best for {p}, slowdown on each program"] = {
            q: round(times[q][best[p]] / times[q][best[q]], 3) for q in times}
    m["caches: area and matmul time, Pearson r"] = round(statistics.correlation(
        [area[d] for d in area], [times["matmul.c"][d] for d in area]), 2)


def searches(m: dict) -> None:
    for folder in ("matmul", "stream_dot_area95"):
        curves: dict = defaultdict(lambda: defaultdict(dict))
        for r in read(f"codesign/{folder}/curves.csv"):
            curves[r["method"]][r["run"]][int(r["k"])] = float(r["regret"])

        def reach(method: str, tol: float) -> list:
            return [next((k for k in sorted(c) if c[k] <= tol + 1e-12), math.inf) for c in curves[method].values()]

        n0 = len(curves["mace"])
        for method in curves:
            row = {}
            for tag, tol in (("best", 0.0), ("1%", 0.01), ("5%", 0.05)):
                f = reach(method, tol)
                hit = [k for k in f if k <= 20]
                row[tag] = f"{len(hit)}/{len(f)}, median {statistics.median(hit) if hit else '--'}, in 5: {sum(k <= 5 for k in f)}"
                if method != "mace" and tag != "1%":
                    row[tag] += " (p at 5 %.2g, at 20 %.2g)" % tuple(
                        fisher(sum(x <= k for x in reach("mace", tol)), n0, sum(x <= k for x in f), len(f)) for k in (5, 20))
            m[f"search, {folder}, {method}"] = row
        m[f"search, {folder}, MACE's designs to the best"] = sorted(reach("mace", 0.0))
        m[f"search, {folder}, rules"] = {r["rule"]: f"{r['opt_from']} to {r['opt_to']}" for r in read(f"codesign/{folder}/rules.csv")
                                         if r["rule"].startswith("largest")}
        first = [r for r in read(f"codesign/{folder}/mace_runs.csv") if r["round"] == "0"]
        best = min(int(r["sim_time"]) for r in read(f"codesign/{folder}/mace_runs.csv") if r["sim_time"])
        m[f"search, {folder}, best design in round 0"] = len({r["run"] for r in first if r["sim_time"] == str(best)})
    # The slower of a rule's two programs, over the 12 rules, against MACE's slowest search.
    a, b = ({r["rule"]: int(r["opt_from"]) for r in read(f"codesign/{f}/rules.csv")} for f in ("matmul", "stream_dot_area95"))
    m["rules: the best worst case"] = min((max(a[r], b[r]), r) for r in a)
    m["rules: largest L1D (then L2) and largest L2 (then L1D) in turn"] = both_ends()
    # One of the first round's two designs has a 64 KB L2 and the other a 32 KB L2.
    pairs = 0
    for folder in ("matmul", "stream_dot_area95"):
        first = defaultdict(set)
        for r in read(f"codesign/{folder}/mace_runs.csv"):
            if r["round"] == "0":
                first[r["run"]].add(re.search(r"l2=(\d+)", r["design"])[1])
        pairs += sum(sizes == {"65536", "32768"} for sizes in first.values())
    m["search: first rounds with one 64 KB and one 32 KB L2, of 15"] = pairs


def both_ends() -> dict:
    """The designs a rule that alternates the two orders needs to reach each program's best, over both choices of the
    first order and every order of the designs that tie on all three sizes."""
    table = [r for r in read("codesign/sweep.csv") if r["sim_time"]]
    ways = lambda r, c: int(r[f"{c}_assoc"])
    size = lambda r, c: int(r[f"{c}_size"])
    valid = [r for r in table if size(r, "l1d") // ways(r, "l1d") <= size(r, "l15") // ways(r, "l15")]
    stream = {r["design"]: int(r["sim_time"]) for r in read("codesign/workload_sweep.csv")
              if r["program"] == "stream_dot.c" and r["verdict"] == "pass"}
    budget = next(float(r["area_um2"]) for r in valid if (size(r, "l1d"), size(r, "l15"), size(r, "l2"), ways(r, "l2"),
                                                          ways(r, "l1d")) == (8192, 8192, 65536, 4, 4))
    out = {}
    for name, cap, times in (("matmul", 1.0, {r["design"]: int(r["sim_time"]) for r in valid}),
                             ("streaming, 95% of the area", 0.95, stream)):
        rows = [r for r in valid if float(r["area_um2"]) <= cap * budget]
        best = min(times[r["design"]] for r in rows)
        found = []
        rng = random.Random(0)
        for start in (0, 1):
            for _ in range(500):  # random orders of the ties
                orders = [sorted(rng.sample(rows, len(rows)), key=lambda r, c=c: [-size(r, x) for x in c])
                          for c in (("l1d", "l2", "l15"), ("l2", "l1d", "l15"))]
                seq = list(dict.fromkeys(r["design"] for pair in zip(orders[start], orders[1 - start]) for r in pair))
                found.append(next(i for i, d in enumerate(seq, 1) if times[d] == best))
        out[name] = f"{min(found)} to {max(found)}"
    return out


# The model comparison: a label per database, in the paper's order.
MODELS = ("gemini-2.5-flash", "gemini-2.5-pro", "gemini-3-flash-preview", "gemini-3.1-pro-preview", "gemini-3.8-flash",
          "gpt-oss-120b", "gpt-4.1-mini", "Llama-3.3-70B-Instruct", "Phi-4")

# Deployments that cannot serve the RTL agent, which has four tools. A first batch ran the planted bug on Llama anyway:
# Azure refused every edit call, so azure_models/not_counted/ keeps that database out of the table.
NO_RTL_TOOLS = {"Llama-3.3-70B-Instruct": "one tool per request", "Phi-4": "no tools"}


def models(m: dict) -> None:
    for model in MODELS:
        row = {}
        usd = 0.0
        for kind in ("pico", "rtlfault"):
            paths = sorted((BACKUP / "azure_models").glob(f"{kind}_{model}*.db")) or sorted(BACKUP.glob(f"{kind}_{model}.db"))
            seen: dict = {}
            for p in paths:
                con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
                for rid, task, method, rep, status, meta in con.execute(
                        "SELECT run_id, task, method, repeat, status, meta FROM runs WHERE task IS NOT NULL AND repeat IS "
                        "NOT NULL ORDER BY started_at"):
                    assert (json.loads(meta) if meta else {}).get("model") == model, (p, rid)
                    if status != "running":
                        seen[task, method, rep] = (status, con.execute(
                            "SELECT COALESCE(SUM(usd), 0) FROM llm_calls WHERE run_id = ?", (rid,)).fetchone()[0])
                con.close()
            for method in sorted({k[1] for k in seen}):
                rs = [v for k, v in seen.items() if k[1] == method]
                row[f"{kind} {method}"] = f"{sum(s == 'passed' for s, _ in rs)}/{len(rs)}"
                usd += sum(u for _, u in rs)
        row["usd"] = round(usd, 3)
        if model in NO_RTL_TOOLS:
            assert not any(k.startswith("rtlfault") for k in row), model
            row["rtlfault"] = "not run: " + NO_RTL_TOOLS[model]
        m[f"model {model}"] = row


def main() -> int:
    m: dict = {}
    for part in (mutation, sweep, recheck, caches, searches, models):
        part(m)
    for k, v in m.items():
        print(f"{k} = {v}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
