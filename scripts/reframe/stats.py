"""Pass-rate statistics: a Wilson 95% interval for every pass-rate cell, a two-sided Fisher exact test for every
comparison of MACE with the minimal loop (the retry agent). No Wilcoxon test.

The runs are the ones behind the paper's tables, chosen as runs/eval_backup/findings_tables_v5.py chooses them.

Run, in WSL, from the repo root:
    python scripts/reframe/stats.py

Writes results/reframe/stats/{cells,comparisons}.csv and README.md.
"""

from __future__ import annotations

import csv
import math
import sqlite3
import subprocess
import sys
from datetime import date
from pathlib import Path

from mace.eval.report import rows_from

REPO = Path(__file__).resolve().parents[2]
BACKUP = REPO / "runs" / "eval_backup"
V5 = BACKUP / "vm5"
OUT = REPO / "results" / "reframe" / "stats"
Z = 1.959964  # 95%

F17 = ("pico-2x2-addi", "pico-2x2-lw", "pico-2x2-jal", "pico-2x2-mul", "pico-2x2-beq", "pico-4x2-addi",
       "pico-4x4-addi", "ariane-2x2-barrier", "ariane-2x2-hello", "ariane-2x2-accu")
OLD_BUGS = ("ariane-2x2-hello-rtlfault", "ariane-2x2-accu-rtlfault", "pico-2x2-addi-rtlfault")
REVERTED = (1, 2, 6, 7, 13)


def wilson(k: int, n: int) -> tuple[float, float]:
    """The Wilson score interval of k successes in n trials."""
    if n == 0:
        return (math.nan, math.nan)
    p = k / n
    denom = 1 + Z * Z / n
    centre = (p + Z * Z / (2 * n)) / denom
    half = Z * math.sqrt(p * (1 - p) / n + Z * Z / (4 * n * n)) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


def fisher(a: int, n1: int, b: int, n2: int) -> float:
    """Two-sided Fisher exact p for a of n1 against b of n2: the probability, with the margins fixed, of every table
    no more likely than the observed one."""
    k, total = a + b, n1 + n2

    def prob(x: int) -> float:
        return math.comb(k, x) * math.comb(total - k, n1 - x) / math.comb(total, n1)

    observed = prob(a)
    lo, hi = max(0, k - n2), min(k, n1)
    return min(1.0, sum(p for p in (prob(x) for x in range(lo, hi + 1)) if p <= observed * (1 + 1e-9)))


def path(rel: str) -> Path | None:
    options = [BACKUP / rel, V5 / rel] if "/" in rel else [V5 / vm / rel for vm in ("big", "small", "local")]
    for candidate in options:
        if candidate.is_file():
            return candidate
    return None


def rows(rels, methods=None, tasks=None):
    paths = [p for p in (path(r) for r in rels) if p]
    rs = [r for r in rows_from([str(p) for p in paths]) if not r["replaced"] and r["status"] != "running"]
    if methods:
        rs = [r for r in rs if r["method"] in methods]
    if tasks:
        rs = [r for r in rs if r["task"] in tasks]
    return rs


def count(rs) -> tuple[int, int]:
    return sum(1 for r in rs if r["passed"]), len(rs)


def sql_count(rel: str, method: str, where: str = "1") -> tuple[int, int]:
    p = path(rel)
    if p is None:
        return (0, 0)
    con = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    row = con.execute(
        "SELECT SUM(status = 'passed'), COUNT(*) FROM runs WHERE status IN ('passed', 'budget_exceeded') "
        f"AND method = ? AND ({where})", (method,)).fetchone()
    con.close()
    return int(row[0] or 0), int(row[1] or 0)


def main() -> int:
    cells, comparisons = [], []

    def cell(experiment, label, method, source, k_n):
        k, n = k_n
        lo, hi = wilson(k, n)
        cells.append({"experiment": experiment, "label": label, "method": method, "source": source, "passed": k, "runs": n,
                      "rate": round(k / n, 4) if n else "", "wilson_lo": round(lo, 4) if n else "",
                      "wilson_hi": round(hi, 4) if n else ""})

    def compare(experiment, label, mace_label, mace, minimal_label, minimal, note=""):
        (a, n1), (b, n2) = mace, minimal
        comparisons.append({"experiment": experiment, "comparison": label, "mace": mace_label,
                            "mace_passed": a, "mace_runs": n1, "minimal": minimal_label, "minimal_passed": b,
                            "minimal_runs": n2, "mace_rate": round(a / n1, 4) if n1 else "",
                            "minimal_rate": round(b / n2, 4) if n2 else "",
                            "fisher_p_two_sided": f"{fisher(a, n1, b, n2):.4g}" if n1 and n2 else "", "note": note})

    # --- the main suite and T1
    m, r = count(rows(["main_v4.db"], {"mace"})), count(rows(["vm3/main_v2.db"], {"retry_agent"}))
    cell("main suite", "19 bring-up tasks", "mace", "vm5 main_v4.db", m)
    cell("main suite", "19 bring-up tasks", "retry_agent", "vm3/main_v2.db", r)
    compare("main suite", "19 bring-up tasks", "mace", m, "retry_agent", r)
    cell("main suite", "19 bring-up tasks", "expert", "expert.db", count(rows(["expert.db"], {"expert"})))
    m, r = count(rows(["t1_v4b.db"], {"mace"})), count(rows(["vm2/t1.db"], {"retry_agent"}))
    cell("T1", "7 OpenSPARC T1 tasks", "mace", "vm5 t1_v4b.db", m)
    cell("T1", "7 OpenSPARC T1 tasks", "retry_agent", "vm2/t1.db", r)
    compare("T1", "7 OpenSPARC T1 tasks", "mace", m, "retry_agent", r)
    cell("T1", "7 OpenSPARC T1 tasks", "expert", "vm5 t1_expert_v4b.db", count(rows(["t1_expert_v4b.db"], {"expert"})))

    # --- a broken first plan
    m = count(rows(["seeded_v4.db"]))
    r = count([x for x in rows(["vm3/seeded_h2h_v2.db"]) if x["method"].startswith("seeded_retry_")])
    cell("seeded first plan", "seeded faults", "seeded_<fault>", "vm5 seeded_v4.db", m)
    cell("seeded first plan", "seeded faults", "seeded_retry_<fault>", "vm3/seeded_h2h_v2.db", r)
    compare("seeded first plan", "seeded faults", "seeded_<fault>", m, "seeded_retry_<fault>", r)

    # --- planted RTL bugs (edits on) and the controls
    pm, pr = [], []
    for task in OLD_BUGS:
        m = count(rows(["b/directed_old.db"], {"mace_rtl"}, {task}))
        r = count(rows(["vm2/rtl_faults.db"], {"retry_agent_rtl"}, {task}))
        cell("RTL bug, edits on", task, "mace_rtl", "vm5/b directed_old.db", m)
        cell("RTL bug, edits on", task, "retry_agent_rtl", "vm2/rtl_faults.db", r)
        compare("RTL bug, edits on", task, "mace_rtl", m, "retry_agent_rtl", r)
        pm.append(m)
        pr.append(r)
    m, r = (sum(x[0] for x in pm), sum(x[1] for x in pm)), (sum(x[0] for x in pr), sum(x[1] for x in pr))
    cell("RTL bug, edits on", "3 bugs pooled", "mace_rtl", "vm5/b directed_old.db", m)
    cell("RTL bug, edits on", "3 bugs pooled", "retry_agent_rtl", "vm2/rtl_faults.db", r)
    compare("RTL bug, edits on", "3 bugs pooled", "mace_rtl", m, "retry_agent_rtl", r)
    cell("RTL bug, edits off", "3 bugs (a pass is a false pass)", "mace", "vm5 editsoff_v4.db", count(rows(["editsoff_v4.db"], {"mace"})))
    cell("RTL bug, edits off", "3 bugs (a pass is a false pass)", "retry_agent", "vm2/rtl_faults.db",
         count(rows(["vm2/rtl_faults.db"], {"retry_agent"})))
    mr = [x for n in REVERTED for x in rows([f"reverted_fix_v4_{n}.db"], {"mace"})]
    rr = [x for n in REVERTED for x in rows([f"vm2/reverted_fix_{n}.db"], {"retry_agent"})]
    cell("fix reverted", "5 fixes (a pass is a false pass)", "mace", "vm5 reverted_fix_v4_*.db", count(mr))
    cell("fix reverted", "5 fixes (a pass is a false pass)", "retry_agent", "vm2/reverted_fix_*.db", count(rr))

    # --- the laptop batches of 2026-10-23/24 and the hard tasks
    for name, db, label in (("small", "next/rtl_pico.db", "tuning bugs, before the close-names fix"),
                            ("control", "next/rtl_control.db", "held-out bugs, without the fix"),
                            ("fix", "next/rtl_heldout.db", "held-out bugs, with the fix")):
        m, r = sql_count(db, "mace_rtl"), sql_count(db, "retry_agent_rtl")
        cell("RTL-bug batches", label, "mace_rtl", db, m)
        cell("RTL-bug batches", label, "retry_agent_rtl", db, r)
        compare("RTL-bug batches", label, "mace_rtl", m, "retry_agent_rtl", r)
    for method, rtl in (("mace_rtl", "retry_agent_rtl"),):
        ctl, fix = sql_count("next/rtl_control.db", method), sql_count("next/rtl_heldout.db", method)
        compare("close-names fix", "mace_rtl, held-out bugs: with the fix against without", "with fix", fix, "without fix", ctl,
                "within-method comparison, not MACE against minimal")
        ctl, fix = sql_count("next/rtl_control.db", rtl), sql_count("next/rtl_heldout.db", rtl)
        compare("close-names fix", "retry_agent_rtl, held-out bugs: with the fix against without", "with fix", fix, "without fix", ctl,
                "within-method comparison, not MACE against minimal")
    groups = (
        ("no-hint tasks", ("mace", "retry_agent"), "task LIKE '%-nohint' AND task NOT LIKE '%rtlfault%'"),
        ("lw two faults", ("mace_rtl", "retry_agent_rtl"), "task = 'pico-2x2-lw-twofault'"),
        ("other two-error tasks", ("mace_rtl", "retry_agent_rtl"),
         "task IN ('ariane-2x2-hello-twofault', 'pico-2x2-addi-rtlfault-nohint')"),
        ("all two-error RTL tasks", ("mace_rtl", "retry_agent_rtl"),
         "task LIKE '%twofault' OR task LIKE '%rtlfault-nohint'"),
    )
    for label, (m_name, r_name), where in groups:
        m, r = sql_count("next/hard.db", m_name, where), sql_count("next/hard.db", r_name, where)
        cell("hard tasks", label, m_name, "next/hard.db", m)
        cell("hard tasks", label, r_name, "next/hard.db", r)
        compare("hard tasks", label, m_name, m, r_name, r)

    # --- the generic tile: MACE only so far (the minimal loop has not run on it)
    g = rows(["generic_v6.db"], {"mace"})
    for core in ("serv", "ibex", "picorv32_wb", "vexriscv"):
        for mesh in ("2x2", "4x4"):
            cell("generic tile", f"{core} {mesh}", "mace", "vm5/local generic_v6.db",
                 count([x for x in g if x["task"] == f"integrate-{core}-{mesh}"]))
    for mesh in ("2x2", "4x4"):
        cell("generic tile", f"all cores {mesh}", "mace", "vm5/local generic_v6.db",
             count([x for x in g if x["task"].endswith(mesh)]))
    cell("generic tile", "all cores, both meshes", "mace", "vm5/local generic_v6.db", count(g))

    # --- the ablations on the 19 tasks
    for name in ("abl_v4a.db", "abl_v4b.db"):
        rs = rows([name])
        for method in sorted({x["method"] for x in rs}):
            cell("ablations", "19 bring-up tasks", method, f"vm5 {name}", count([x for x in rs if x["method"] == method]))

    OUT.mkdir(parents=True, exist_ok=True)
    for name, data in (("cells", cells), ("comparisons", comparisons)):
        with open(OUT / f"{name}.csv", "w", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(data[0]))
            writer.writeheader()
            writer.writerows(data)
    commit = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
    (OUT / "README.md").write_text(
        "# Pass-rate statistics\n\n"
        f"Date: {date.today().isoformat()}  \nCommit: {commit or 'unknown'}  \n"
        "Command: `python scripts/reframe/stats.py` (in WSL, from the repo root)\n\n"
        "Inputs: the run databases under `runs/eval_backup/`, chosen as `findings_tables_v5.py` chooses them (the latest "
        "run of each job; runs still going left out).\n\n"
        "`cells.csv`: every pass-rate cell with its Wilson 95% interval. `comparisons.csv`: every comparison of MACE with "
        "the minimal loop (the retry agent), with a two-sided Fisher exact test; two rows compare one method with itself "
        "(the close-names fix) and say so. No Wilcoxon test.\n\n"
        "Checks: Fisher 24/25 against 16/25 gives 0.011 and 25/25 against 10/25 gives 3e-6, the values in the paper.\n"
    )
    for c in comparisons:
        print(c["experiment"], "|", c["comparison"], "|", f"{c['mace_passed']}/{c['mace_runs']}", "vs",
              f"{c['minimal_passed']}/{c['minimal_runs']}", "p =", c["fisher_p_two_sided"])
    print("check:", f"{fisher(24, 25, 16, 25):.4g}", f"{fisher(25, 25, 10, 25):.3g}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
