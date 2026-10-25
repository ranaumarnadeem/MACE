"""LLM requests per run, from the runs already made: what the free tier's 230 requests a day will buy.

The free tier counts ``generate_content`` requests, and an LLM call with tools sends one per model turn, so the
number of calls a run made (``llm_calls`` in its database) is a lower bound. Where a log of the batch exists, a
run's requests are the model-request lines whose time falls between its start and finish; jobs ran one at a time,
so none belongs to two runs. Where no such log exists (the generic-tile batches filtered their logs), the
requests are the calls times the requests-per-call of the RTL-bug runs of the same method, and the row says so.

Run, in WSL, from the repo root:
    python scripts/reframe/llm_budget.py

Writes results/reframe/llm_budget.csv and results/reframe/llm_budget.README.md.
"""

from __future__ import annotations

import calendar
import csv
import math
import re
import sqlite3
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
BACKUP = REPO / "runs" / "eval_backup"
OUT = REPO / "results" / "reframe"
FINISHED = ("passed", "failed", "budget_exceeded")
DAILY_REQUESTS = 230
GENERIC_ITERATIONS = 5  # a generic-tile run's iteration budget

REQUEST_LINE = re.compile(
    r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d),\d+ INFO httpx: HTTP Request: POST \S*googleapis\.com\S*:generateContent"
)

# (category, method, databases, task filter, log of the batch and its clock). A log is read as local time unless
# it came from a cloud machine, whose clock is UTC.
RTL_DBS = ("next/rtl_pico.db", "next/rtl_control.db", "next/rtl_heldout.db")
CATEGORIES = [
    ("main_suite", "mace", ("vm5/big/main_v4.db",), None, ("vm5/big/vm5big.log", "utc")),
    ("rtl_bug", "mace_rtl", RTL_DBS, None, ("next/next.log", "local")),
    ("rtl_bug", "retry_agent_rtl", RTL_DBS, None, ("next/next.log", "local")),
    ("generic_2x2", "mace", ("vm5/small/generic_v4.db", "vm5/local/generic_v6.db"), "2x2", None),
    ("generic_4x4", "mace", ("vm5/small/generic_v4.db", "vm5/local/generic_v6.db"), "4x4", None),
]


def percentile(values: list[float], q: float) -> float:
    """Nearest-rank percentile, so a small sample gives a value that occurred."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q * len(ordered)) - 1)]


def median(values: list[float]) -> float:
    ordered = sorted(values)
    n = len(ordered)
    return ordered[n // 2] if n % 2 else (ordered[n // 2 - 1] + ordered[n // 2]) / 2


def request_times(path: Path, clock: str) -> list[float]:
    """Epoch seconds of every model-request line in the log at *path*."""
    times = []
    for line in path.read_text(errors="replace").splitlines():
        m = REQUEST_LINE.match(line)
        if m:
            stamp = time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
            times.append(calendar.timegm(stamp) if clock == "utc" else time.mktime(stamp))
    return sorted(times)


def finished_runs(db_path: Path, method: str, mesh: str | None) -> list[dict]:
    """The latest finished run of each (task, repeat) of *method* in the database at *db_path*."""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    runs = con.execute(
        "SELECT run_id, task, repeat, status, started_at, finished_at FROM runs WHERE method = ? ORDER BY started_at",
        (method,),
    ).fetchall()
    latest: dict = {}
    for r in runs:
        if mesh and not (r["task"] or "").endswith(mesh):
            continue
        latest[(r["task"], r["repeat"])] = r  # a later run of the same job replaces an earlier one
    out = []
    for r in latest.values():
        if r["status"] not in FINISHED or r["finished_at"] is None:
            continue
        calls = con.execute("SELECT COUNT(*) FROM llm_calls WHERE run_id = ?", (r["run_id"],)).fetchone()[0]
        iterations = con.execute("SELECT COUNT(DISTINCT iteration) FROM iterations WHERE run_id = ?", (r["run_id"],))
        out.append({
            "db": db_path.name, "task": r["task"], "repeat": r["repeat"], "status": r["status"],
            "start": r["started_at"], "end": r["finished_at"], "calls": calls,
            "iterations": max(1, iterations.fetchone()[0]),
        })
    con.close()
    return out


def attach_requests(runs: list[dict], times: list[float]) -> None:
    """Add ``requests`` to each run: the request lines inside its window."""
    for r in runs:
        r["requests"] = sum(1 for t in times if r["start"] <= t <= r["end"] + 1.0)


def summarize(values: list[float]) -> tuple[float, float, float]:
    return median(values), percentile(values, 0.9), sum(values) / len(values)


def main() -> int:
    rows, ratios, per_iteration = [], {}, {}
    pending = []
    for category, method, dbs, mesh, log in CATEGORIES:
        runs = [r for db in dbs for r in finished_runs(BACKUP / db, method, mesh)]
        if not runs:
            print(f"no finished runs for {category} / {method}", file=sys.stderr)
            continue
        source = "estimate from calls"
        if log is not None and (BACKUP / log[0]).exists():
            times = request_times(BACKUP / log[0], log[1])
            attach_requests(runs, times)
            inside = sum(r["requests"] for r in runs)
            source = f"log {log[0]} ({inside} of {len(times)} request lines fall inside these runs)"
            calls, requests = sum(r["calls"] for r in runs), inside
            if method in ("mace_rtl", "retry_agent_rtl") and calls:
                ratios[method] = requests / calls
                per_iteration[method] = [r["requests"] / r["iterations"] for r in runs]
        pending.append((category, method, runs, source))

    for category, method, runs, source in pending:
        calls = [r["calls"] for r in runs]
        if "requests" not in runs[0]:
            ratio = ratios.get("mace_rtl", 1.0)  # generic-tile runs use the same agents as the RTL-bug runs
            for r in runs:
                r["requests"] = r["calls"] * ratio
            source += f" x {ratio:.2f} requests per call of mace_rtl"
        requests = [r["requests"] for r in runs]
        c_med, c_p90, c_mean = summarize(calls)
        q_med, q_p90, q_mean = summarize(requests)
        rows.append({
            "category": category, "method": method, "runs": len(runs),
            "calls_median": c_med, "calls_p90": c_p90, "calls_mean": round(c_mean, 2),
            "requests_median": round(q_med, 1), "requests_p90": round(q_p90, 1), "requests_mean": round(q_mean, 2),
            "runs_per_day_at_median": int(DAILY_REQUESTS // q_med) if q_med else "",
            "runs_per_day_at_p90": int(DAILY_REQUESTS // q_p90) if q_p90 else "",
            "requests_source": source,
        })

    # The minimal loop has not run on the generic tile; project it from its RTL-bug runs, per iteration, over the
    # generic tile's whole iteration budget (an upper bound, since a run that passes early stops early).
    if "retry_agent_rtl" in per_iteration:
        per_run = [x * GENERIC_ITERATIONS for x in per_iteration["retry_agent_rtl"]]
        q_med, q_p90, q_mean = summarize(per_run)
        rows.append({
            "category": "generic (projected)", "method": "retry_agent", "runs": 0,
            "calls_median": "", "calls_p90": "", "calls_mean": "",
            "requests_median": round(q_med, 1), "requests_p90": round(q_p90, 1), "requests_mean": round(q_mean, 2),
            "runs_per_day_at_median": int(DAILY_REQUESTS // q_med), "runs_per_day_at_p90": int(DAILY_REQUESTS // q_p90),
            "requests_source": f"projection: retry_agent_rtl requests per iteration x {GENERIC_ITERATIONS} iterations",
        })

    OUT.mkdir(parents=True, exist_ok=True)
    with open(OUT / "llm_budget.csv", "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)

    commit = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
    (OUT / "llm_budget.README.md").write_text(
        "# LLM requests per run\n\n"
        f"Date: {date.today().isoformat()}  \nCommit: {commit or 'unknown'}  \n"
        "Command: `python scripts/reframe/llm_budget.py` (in WSL, from the repo root)\n\n"
        "Inputs: the run databases and logs under `runs/eval_backup/` (listed in `requests_source` of each row).\n\n"
        "A free-tier request is one `generate_content` request; a call with tools sends one per model turn.\n"
        f"`runs_per_day_*` is {DAILY_REQUESTS} divided by the median or 90th-percentile requests per run.\n"
        "Rows whose source says *estimate* or *projection* are not measured: the generic-tile logs were filtered, and\n"
        "the minimal loop has not run on the generic tile.\n"
    )
    for row in rows:
        print({k: row[k] for k in ("category", "method", "runs", "calls_median", "requests_median", "requests_p90", "runs_per_day_at_p90")})
    return 0


if __name__ == "__main__":
    sys.exit(main())
