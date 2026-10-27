"""Failure taxonomy of the generic-tile runs: why each failed run and each failed iteration failed.

Reads the three generic-tile databases of the paper (generic_v4 on the VM, generic_v5 stopped after 14 runs,
generic_v6 on the laptop, the final code) and the minimal loop's runs on the generic tile (Phase 5 L2, l2.db), keeps the latest run of each (task, method, repeat), and classifies every
failed task row from what its evidence records:

    wrapper build error       the generated wrapper does not build; the code is Verilator's (PINNOTFOUND, PORTSHORT,
                              an instance that connects to a port the module lacks, a syntax error, an undefined name)
    build timeout             the build ran out of time
    no core fetched           the build passed, the simulation hung, and the boot check lists tiles whose core made
                              no memory request after reset (its clock, reset polarity, or fetch-enable input is wrong)
    fetched, never finished   the build passed, the simulation hung or gave no verdict, and every core fetched at the
                              reset vector: the program does not run to its end (a bus handshake or data path fault)

Run, in WSL, from the repo root:
    python scripts/reframe/generic_taxonomy.py

Writes results/reframe/generic_taxonomy/{runs,iterations,summary}.csv and README.md.
"""

from __future__ import annotations

import collections
import csv
import re
import sqlite3
import subprocess
import sys
from datetime import date
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
BACKUP = REPO / "runs" / "eval_backup" / "vm5"
OUT = REPO / "results" / "reframe" / "generic_taxonomy"
DBS = (("small/generic_v4.db", "v4"), ("small/generic_v5.db", "v5"), ("local/generic_v6.db", "v6"),
       ("../p5/l2.db", "l2"))
CLASSES = ("wrapper build error", "build timeout", "no core fetched", "fetched, never finished")
ERROR_KINDS = (
    ("PINNOTFOUND", re.compile(r"PINNOTFOUND|Pin not found")),
    ("PORTSHORT", re.compile(r"PORTSHORT|Output port is connected")),
    ("instance port missing", re.compile(r"Instance attempts to connect to")),
    ("syntax error", re.compile(r"syntax error|Illegal character|invalid token")),
    ("undefined name", re.compile(r"Can't find definition|not found in structure")),
)


def error_kind(first_error: str) -> str:
    for kind, pattern in ERROR_KINDS:
        if pattern.search(first_error):
            return kind
    return "other"


def classify(build_ok: bool, verdict: str | None, evidence: str) -> tuple[str, str, int]:
    """(class, detail, tiles that made no request) for a failed task row."""
    reason = re.search(r"Build failure reason: (\S+)", evidence)
    if not build_ok:
        if reason and reason.group(1) == "build_timeout":
            return "build timeout", "build_timeout", 0
        errs = re.search(r"Build errors:\n(.*)", evidence)
        first = errs.group(1) if errs else ""
        return "wrapper build error", error_kind(first), 0
    silent = len([ln for ln in evidence.splitlines() if re.match(r"tile \d+: the core made no memory request", ln)])
    if silent:
        return "no core fetched", f"{silent} tile(s) made no memory request", silent
    return "fetched, never finished", verdict or "no verdict", 0


def ibex_fetch_enable(con: sqlite3.Connection, tag: str) -> list[tuple]:
    """For each Ibex run, the value its final wrapper gives the fetch_enable_i input: Ibex's is a 4-bit multi-bit
    boolean, so the value must be one the core reads as on."""
    out = []
    for r in con.execute("SELECT run_id, task, repeat, status FROM runs WHERE task LIKE 'integrate-ibex-%' "
                         "AND method = 'mace' AND status != 'running' ORDER BY started_at"):
        row = con.execute("SELECT rtl_edits FROM tasks WHERE run_id = ? AND rtl_edits IS NOT NULL "
                          "ORDER BY iteration DESC LIMIT 1", (r["run_id"],)).fetchone()
        diff = row[0] if row else ""
        added = "\n".join(ln[1:] for ln in diff.splitlines() if ln.startswith("+") and not ln.startswith("+++"))
        found = re.findall(r"\.fetch_enable_i\s*\(([^)]*)\)", added)
        out.append((tag, r["task"].replace("integrate-ibex-", ""), r["repeat"], r["status"], found[0].strip() if found else "(not set)"))
    return out


def pattern_of(classes: list[str]) -> str:
    """One word for a failed run: what its iterations were, in order of first appearance."""
    seen = []
    for c in classes:
        if c not in seen:
            seen.append(c)
    if not seen:
        return "no failed iteration"
    if len(seen) == 1:
        return f"every iteration: {seen[0]}"
    return "mixed: " + ", ".join(seen)


def serv_timing() -> list[str]:
    rows = ["| db | mesh | outcome | simulations | median s | max s |", "|---|---|---|---|---|---|"]
    for rel, tag in DBS:
        con = sqlite3.connect(f"file:{BACKUP / rel}?mode=ro", uri=True)
        groups = collections.defaultdict(list)
        for task, passed, verdict, run_s in con.execute(
                "SELECT r.task, t.passed, t.run_verdict, t.run_s FROM tasks t JOIN runs r USING (run_id) "
                "WHERE r.task LIKE 'integrate-serv-%' AND r.method = 'mace' AND t.build_success = 1 AND t.run_s IS NOT NULL"):
            groups[(task.rsplit("-", 1)[1], "pass" if passed else str(verdict))].append(run_s)
        con.close()
        for (mesh, outcome), v in sorted(groups.items()):
            v = sorted(v)
            rows.append(f"| {tag} | {mesh} | {outcome} | {len(v)} | {v[len(v) // 2]:.0f} | {v[-1]:.0f} |")
    return rows


def main() -> int:
    runs_out, its_out, ibex_rows = [], [], []
    for rel, tag in DBS:
        con = sqlite3.connect(f"file:{BACKUP / rel}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        runs = con.execute(
            "SELECT run_id, task, method, repeat, status, started_at, finished_at FROM runs "
            "WHERE task LIKE 'integrate-%' ORDER BY started_at").fetchall()
        latest = {}
        for r in runs:
            latest[(r["task"], r["method"], r["repeat"])] = r
        for (task, method, repeat), r in sorted(latest.items()):
            if r["status"] == "running":
                continue
            _, core, mesh = task.split("-")
            rows = con.execute(
                "SELECT iteration, task_id, kind, build_success, passed, run_verdict, evidence, rtl_edits FROM tasks "
                "WHERE run_id = ? ORDER BY iteration, task_id", (r["run_id"],)).fetchall()
            iterations = con.execute("SELECT COUNT(*) FROM iterations WHERE run_id = ?", (r["run_id"],)).fetchone()[0]
            classes = []
            for t in rows:
                if t["passed"] or t["kind"] not in ("rtl", "workload", "config"):
                    continue
                cls, detail, silent = classify(bool(t["build_success"]), t["run_verdict"], t["evidence"] or "")
                classes.append(cls)
                errs = re.search(r"Build errors:\n(.*)", t["evidence"] or "")
                first = errs.group(1).split("generic/rtl/../../")[-1][:160] if errs else ""
                files = re.findall(r"^\+\+\+ b/(\S+)", t["rtl_edits"] or "", re.M)
                its_out.append({
                    "db": tag, "task": task, "core": core, "mesh": mesh, "method": method, "repeat": repeat,
                    "run_id": r["run_id"], "status": r["status"], "iteration": t["iteration"], "task_id": t["task_id"],
                    "class": cls, "detail": detail, "first_error": first,
                    "edited_files": ";".join(f.split("/")[-1] for f in files),
                })
            wall = round((r["finished_at"] or r["started_at"]) - r["started_at"])
            runs_out.append({
                "db": tag, "task": task, "core": core, "mesh": mesh, "method": method, "repeat": repeat,
                "run_id": r["run_id"], "status": r["status"], "iterations": iterations, "wall_s": wall,
                "failed_iterations": len(classes), "pattern": pattern_of(classes) if r["status"] != "passed" else "",
                "build_error_iterations": classes.count("wrapper build error"),
                "no_fetch_iterations": classes.count("no core fetched"),
                "fetched_hang_iterations": classes.count("fetched, never finished"),
            })
        ibex_rows += ibex_fetch_enable(con, tag)
        con.close()
    OUT.mkdir(parents=True, exist_ok=True)
    for name, rows in (("runs", runs_out), ("iterations", its_out)):
        with open(OUT / f"{name}.csv", "w", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)

    # core x mesh x class, counting failed iterations and the runs they came from
    summary = []
    keys = sorted({(r["db"], r["core"], r["mesh"], r["method"]) for r in runs_out})
    for db, core, mesh, method in keys:
        rs = [r for r in runs_out if (r["db"], r["core"], r["mesh"], r["method"]) == (db, core, mesh, method)]
        its = [i for i in its_out if (i["db"], i["core"], i["mesh"], i["method"]) == (db, core, mesh, method)]
        row = {"db": db, "core": core, "mesh": mesh, "method": method, "runs": len(rs),
               "passed": sum(r["status"] == "passed" for r in rs), "failed_runs": sum(r["status"] != "passed" for r in rs)}
        for c in CLASSES:
            row[c + " (iterations)"] = len({(i["run_id"], i["iteration"]) for i in its if i["class"] == c})
            row[c + " (runs hit)"] = len({i["run_id"] for i in its if i["class"] == c})
        summary.append(row)
    with open(OUT / "summary.csv", "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(summary[0]))
        writer.writeheader()
        writer.writerows(summary)

    commit = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
    v6 = [r for r in runs_out if r["db"] == "v6" and r["method"] == "mace"]
    failed = [r for r in v6 if r["status"] != "passed"]
    by_pattern = collections.Counter(r["pattern"] for r in failed)
    lines = [
        "# Generic-tile failure taxonomy", "",
        f"Date: {date.today().isoformat()}  ", f"Commit: {commit or 'unknown'}  ",
        "Command: `python scripts/reframe/generic_taxonomy.py` (in WSL, from the repo root)", "",
        "Inputs: `runs/eval_backup/vm5/small/generic_v4.db`, `generic_v5.db`, `vm5/local/generic_v6.db` and "
        "`p5/l2.db` (the minimal loop, `retry_agent_rtl`); the latest run of each (task, method, repeat).", "",
        f"`generic_v6.db`, method `mace`: {len(v6)} runs, {len(failed)} failed (status `budget_exceeded`).", "",
        "| failed-run pattern | runs |", "|---|---|",
    ]
    lines += [f"| {p} | {n} |" for p, n in by_pattern.most_common()]
    l2 = [r for r in runs_out if r["db"] == "l2"]
    l2_failed = [r for r in l2 if r["status"] != "passed"]
    lines += ["", f"`l2.db`, method `retry_agent_rtl` (the minimal loop, 2x2): {len(l2)} runs, {len(l2_failed)} failed.", "",
              "| failed-run pattern | runs |", "|---|---|"]
    lines += [f"| {p} | {n} |" for p, n in collections.Counter(r["pattern"] for r in l2_failed).most_common()]
    long = [r for r in runs_out if r["wall_s"] > 10800]
    lines += ["", "Runs longer than the 3-hour budget (the laptop was asleep; they are in the tables as they ended): "
              + (", ".join(f"{r['db']} {r['task']} #{r['repeat']} ({r['wall_s']} s)" for r in long) or "none") + ".", ""]
    lines += ["## Ibex: the value given to `fetch_enable_i`", "",
              "Ibex's `fetch_enable_i` is a 4-bit multi-bit boolean. The final wrapper of each Ibex run:", "",
              "| db | mesh | repeat | status | `fetch_enable_i` |", "|---|---|---|---|---|"]
    lines += [f"| {d} | {m} | {n} | {st} | `{v}` |" for d, m, n, st, v in ibex_rows]
    lines += ["", "## SERV: how close a passing simulation runs to the timeout", "",
              "Median simulation seconds of the passing and the timed-out simulations (method `mace`, `run_s`):", ""]
    lines += serv_timing()
    lines += ["", "See `summary.csv` for iterations by class, `iterations.csv` for each failed task row with Verilator's first "
              "error, and `runs.csv` for each run.", ""]
    (OUT / "README.md").write_text("\n".join(lines))
    print(f"{len(runs_out)} runs, {len(its_out)} failed task rows; v6 mace {len(v6)} runs, {len(failed)} failed")
    for p, n in by_pattern.most_common():
        print(n, p)
    return 0


if __name__ == "__main__":
    sys.exit(main())
