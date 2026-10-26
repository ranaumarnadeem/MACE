"""The minimal loop (retry_agent_rtl, Phase 5 L2) against MACE (generic_v6) on the generic tile, 2x2, four cores.

Latest finished run of each (core, repeat); an attempt that ended in error is repeated by the queue and counted apart.
Writes results/reframe/llm_runs/l2_vs_mace.csv.

Run, in WSL, from the repo root:
    python scripts/reframe/p5_l2_compare.py
"""

import collections
import csv
import math
import re
import sqlite3
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
L2_DB = Path.home() / "runs" / "p5" / "l2.db"
MACE_DB = REPO / "runs" / "eval_backup" / "vm5" / "local" / "generic_v6.db"
OUT = REPO / "results" / "reframe" / "llm_runs" / "l2_vs_mace.csv"

def fisher(a, n1, b, n2):
    k, total = a + b, n1 + n2
    prob = lambda x: math.comb(k, x) * math.comb(total - k, n1 - x) / math.comb(total, n1)
    obs = prob(a)
    return sum(p for p in (prob(x) for x in range(max(0, k - n2), min(k, n1) + 1)) if p <= obs * (1 + 1e-9))

def wilson(k, n, z=1.959964):
    p = k / n; d = 1 + z * z / n; c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0, c - h), min(1, c + h)

def runs(path, method):
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    latest = {}
    for run_id, task, rep, status, st in db.execute("select run_id, task, repeat, status, started_at from runs where method=? and task like 'integrate-%' order by started_at", (method,)):
        latest[(task, rep)] = (run_id, status)
    out = {}
    for (task, rep), (rid, status) in latest.items():
        if status not in ("passed", "budget_exceeded"):
            continue
        diff = db.execute("select rtl_edits from tasks where run_id=? and rtl_edits is not null and rtl_edits != '' order by iteration desc limit 1", (rid,)).fetchone()
        files = sorted(set(re.findall(r"^\+\+\+ b/(\S+)", diff[0], re.M))) if diff else []
        its = db.execute("select count(*) from iterations where run_id=?", (rid,)).fetchone()[0]
        usd = db.execute("select coalesce(sum(usd),0) from llm_calls where run_id=?", (rid,)).fetchone()[0]
        out[(task, rep)] = dict(passed=status == "passed", files=files, iterations=its, usd=usd)
    errs = collections.Counter()
    for task, rep, status in db.execute("select task, repeat, status from runs where method=? and task like 'integrate-%' and status='error'", (method,)):
        errs[task] += 1
    return out, errs

wrapper = {}
for core in ("serv", "ibex", "picorv32_wb", "vexriscv"):
    wrapper[core] = "piton/design/chip/tile/" + yaml.safe_load(open(REPO / "examples" / "cores" / f"{core}.yaml"))["wrapper"]
min2, errs = runs(L2_DB, "retry_agent_rtl")
mace6, _ = runs(MACE_DB, "mace")
rows = []
tot = collections.Counter()
for core in ("serv", "ibex", "picorv32_wb", "vexriscv"):
    task = f"integrate-{core}-2x2"
    a = [v for (t, r), v in min2.items() if t == task]
    b = [v for (t, r), v in mace6.items() if t == task]
    ka, kb = sum(v["passed"] for v in a), sum(v["passed"] for v in b)
    oa = sum(1 for v in a if v["passed"] and any(f != wrapper[core] for f in v["files"]))
    ob = sum(1 for v in b if v["passed"] and any(f != wrapper[core] for f in v["files"]))
    rows.append(dict(core=core, minimal=f"{ka}/{len(a)}", mace=f"{kb}/{len(b)}", fisher_p=round(fisher(ka, len(a), kb, len(b)), 4),
                     minimal_non_wrapper=oa, mace_non_wrapper=ob, minimal_error_attempts=errs[task]))
    for key, val in (("ka", ka), ("na", len(a)), ("kb", kb), ("nb", len(b)), ("oa", oa), ("ob", ob), ("e", errs[task])):
        tot[key] += val
lo, hi = wilson(tot["ka"], tot["na"])
lo2, hi2 = wilson(tot["kb"], tot["nb"])
rows.append(dict(core="all four", minimal=f"{tot['ka']}/{tot['na']} (Wilson {lo:.2f}-{hi:.2f})", mace=f"{tot['kb']}/{tot['nb']} (Wilson {lo2:.2f}-{hi2:.2f})",
                 fisher_p=round(fisher(tot["ka"], tot["na"], tot["kb"], tot["nb"]), 4), minimal_non_wrapper=tot["oa"],
                 mace_non_wrapper=tot["ob"], minimal_error_attempts=tot["e"]))
with open(OUT, "w", newline="") as fh:
    writer = csv.DictWriter(fh, fieldnames=list(rows[0]))
    writer.writeheader()
    writer.writerows(rows)
for r in rows:
    print(r)
