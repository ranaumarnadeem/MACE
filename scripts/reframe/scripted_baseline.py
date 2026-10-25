"""The scripted (expert) baseline: one run of the known passing configuration per task, with no LLM.

Reads the expert runs of the 19 main-suite tasks (runs/eval_backup/expert.db) and of the 7 OpenSPARC T1 tasks
(runs/eval_backup/vm5/small/t1_expert_v4b.db), and lists any task of either suite with no expert run.

Run, in WSL, from the repo root:
    python scripts/reframe/scripted_baseline.py

Writes results/reframe/scripted_baseline/{scripted_baseline.csv,README.md}.
"""

from __future__ import annotations

import csv
import json
import sqlite3
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
BACKUP = REPO / "runs" / "eval_backup"
OUT = REPO / "results" / "reframe" / "scripted_baseline"
SOURCES = (("main suite", "examples/eval/tasks.yaml", "expert.db"),
           ("T1", "examples/eval/tasks_sparc.yaml", "vm5/small/t1_expert_v4b.db"))


def main() -> int:
    rows, missing = [], []
    for suite, yaml_path, rel in SOURCES:
        tasks = [t["id"] for t in yaml.safe_load(open(REPO / yaml_path))["tasks"] if "codesign" not in t and "rtlparam" not in t]
        con = sqlite3.connect(f"file:{BACKUP / rel}?mode=ro", uri=True)
        latest = {}
        for run_id, task, status, started, finished, meta in con.execute(
                "SELECT run_id, task, status, started_at, finished_at, meta FROM runs WHERE method = 'expert' ORDER BY started_at"):
            latest[task] = (run_id, status, started, finished, json.loads(meta) if meta else {})
        for task in tasks:
            if task not in latest:
                missing.append(f"{suite}: {task}")
                continue
            run_id, status, started, finished, meta = latest[task]
            build_s, run_s = con.execute("SELECT COALESCE(SUM(build_s), 0), COALESCE(SUM(run_s), 0) FROM tasks WHERE run_id = ?", (run_id,)).fetchone()
            checkouts = list((meta.get("checkouts") or {}).values())
            rows.append({
                "suite": suite, "task": task, "passed": status == "passed", "status": status,
                "wall_s": round(finished - started, 1), "build_s": round(build_s, 1), "run_s": round(run_s, 1),
                "date": datetime.fromtimestamp(started).strftime("%Y-%m-%d"), "commit": (meta.get("mace_commit") or "")[:7],
                "host": (meta.get("host") or "").split(".")[0],
                "verilator": (checkouts[0].get("verilator") if checkouts else "") or "", "source": rel, "run_id": run_id,
            })
        con.close()
    OUT.mkdir(parents=True, exist_ok=True)
    with open(OUT / "scripted_baseline.csv", "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    commit = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
    by_suite = {s: [r for r in rows if r["suite"] == s] for s, _, _ in SOURCES}
    lines = ["# Scripted baseline", "", f"Date: {date.today().isoformat()}  ", f"Commit: {commit or 'unknown'}  ",
             "Command: `python scripts/reframe/scripted_baseline.py` (in WSL, from the repo root)", "",
             "Inputs: `runs/eval_backup/expert.db` and `runs/eval_backup/vm5/small/t1_expert_v4b.db`.", ""]
    for suite, rs in by_suite.items():
        lines.append(f"- {suite}: {sum(r['passed'] for r in rs)} of {len(rs)} tasks pass, with no LLM call; median wall "
                     f"{sorted(r['wall_s'] for r in rs)[len(rs) // 2]:.0f} s.")
    lines += ["", "Tasks with no expert run: " + ("; ".join(missing) if missing else "none") + ".", "",
              "The main-suite runs are from 2026-10-02 at the commit and Verilator shown in the CSV, on the laptop; MACE's main-suite "
              "runs are from the VM at 666d5e8 with Verilator 5.052. The pass column compares; the time columns do not. "
              "`t1_expert_v4.db` holds the first T1 attempt, which ended in `budget_exceeded` for a missing Perl module "
              "(an environment fault, not a failure of the configuration); the table uses the rerun."]
    (OUT / "README.md").write_text("\n".join(lines) + "\n")
    print("\n".join(lines[6:]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
