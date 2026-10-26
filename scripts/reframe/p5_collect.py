"""The Phase 5 runs as one table: method, task, seed, passed, iterations, LLM calls, wall time, final diff files.

Reads the latest run of each (task, method, repeat) in every database under ~/runs/p5 (the databases the Phase 5 queue
writes) and writes results/reframe/llm_runs/runs.csv. For the generic-tile runs it also says whether the final RTL
diff touched a file other than the core's wrapper.

Run, in WSL, from the repo root:
    python scripts/reframe/p5_collect.py
"""

from __future__ import annotations

import csv
import json
import re
import sqlite3
import subprocess
import sys
from datetime import date
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
P5_DIR = Path.home() / "runs" / "p5"
OUT = REPO / "results" / "reframe" / "llm_runs"
FIELDS = ["stage", "method", "task", "seed", "status", "passed", "iterations", "llm_calls", "usd", "wall_s",
          "final_diff_files", "touches_non_wrapper", "model", "backend", "commit", "carry_failed_edits", "run_id"]
STAGE_OF = {"l1.db": "L1", "l1b.db": "L1b", "l2.db": "L2", "l3.db": "L3", "l2b.db": "L2b"}


def wrapper_of(task: str) -> str | None:
    m = re.match(r"integrate-(.+)-\d+x\d+", task or "")
    if not m:
        return None
    path = REPO / "examples" / "cores" / f"{m.group(1)}.yaml"
    if not path.exists():
        return None
    return "piton/design/chip/tile/" + yaml.safe_load(open(path))["wrapper"]


def main() -> int:
    rows = []
    for path in sorted(P5_DIR.glob("*.db")):
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        latest = {}
        for r in con.execute("SELECT run_id, task, method, repeat, status, started_at, finished_at, meta FROM runs "
                             "WHERE task IS NOT NULL ORDER BY started_at"):
            latest[(r["task"], r["method"], r["repeat"])] = r
        for (task, method, repeat), r in sorted(latest.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][2] or 0)):
            if r["status"] == "running":
                continue
            meta = json.loads(r["meta"]) if r["meta"] else {}
            iterations = con.execute("SELECT COUNT(*) FROM iterations WHERE run_id = ?", (r["run_id"],)).fetchone()[0]
            calls, usd = con.execute("SELECT COUNT(*), COALESCE(SUM(usd), 0) FROM llm_calls WHERE run_id = ?", (r["run_id"],)).fetchone()
            diff = con.execute("SELECT rtl_edits FROM tasks WHERE run_id = ? AND rtl_edits IS NOT NULL AND rtl_edits != '' "
                               "ORDER BY iteration DESC LIMIT 1", (r["run_id"],)).fetchone()
            files = sorted(set(re.findall(r"^\+\+\+ b/(\S+)", diff[0], re.M))) if diff else []
            wrapper = wrapper_of(task)
            rows.append({
                "stage": STAGE_OF.get(path.name, path.stem), "method": method, "task": task, "seed": repeat,
                "status": r["status"], "passed": r["status"] == "passed", "iterations": iterations, "llm_calls": calls,
                "usd": round(usd, 4), "wall_s": round((r["finished_at"] or r["started_at"]) - r["started_at"]),
                "final_diff_files": ";".join(files),
                "touches_non_wrapper": ("" if wrapper is None else any(f != wrapper for f in files)),
                "model": meta.get("model", ""), "backend": meta.get("backend", ""),
                "commit": meta.get("mace_commit", ""), "carry_failed_edits": meta.get("carry_failed_edits", ""),
                "run_id": r["run_id"],
            })
        con.close()
    OUT.mkdir(parents=True, exist_ok=True)
    with open(OUT / "runs.csv", "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    commit = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
    (OUT / "README.md").write_text(
        "# Phase 5 runs\n\n"
        f"Date: {date.today().isoformat()}  \nCommit: {commit or 'unknown'}  \n"
        "Command: `python scripts/reframe/p5_collect.py` (in WSL, from the repo root)\n\n"
        "Inputs: the databases under `~/runs/p5` (copied to `runs/eval_backup/p5`), one run per (task, method, seed): the "
        "latest. Stages: L1 MACE with carried edits on the three two-error RTL tasks; L1b MACE on the five held-out "
        "build-error bugs; L2 the minimal loop (`retry_agent_rtl`) on the generic tile, 2x2; L3 the same on 4x4. "
        "Every run is on Vertex AI, Gemini 2.5 Flash, the model of the earlier results. `llm_calls` counts the model calls "
        "the run recorded (a call with tools sends one request per turn, so requests are at least this many).\n"
    )
    print(f"{len(rows)} runs; passed {sum(r['passed'] for r in rows)}; ${sum(r['usd'] for r in rows):.2f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
