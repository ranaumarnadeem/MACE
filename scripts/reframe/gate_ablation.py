"""Gate ablation: score every simulated design in the evaluation databases under five acceptance rules.

R1  build only: the build succeeded.
R2  tile 0 only: the build succeeded and tile 0 reached the good trap.
R3  upstream monitor: the finish mask is 32 bits, so a mesh with more than 32 thread slots is checked on the first
    32 only (OpenPiton's unpatched pc_cmp; patch fix 10 widens it). Ariane and PicoRV32 have 4 slots per tile, so
    this differs from R5 above 8 tiles; the generic tile has 1 slot per tile.
R4  every tile, with no check that each tile's first fetch is at the reset vector.
R5  the full gate (every tile, boot check): the verdict the databases record. Ground truth.

The databases keep each design's every-tile verdict, and a log tail for failures; they keep no per-tile finish
times. R1, R4 and R5 are scored from what is stored. R2 and R3 are exact where they must equal R5 (the design
passed, did not build, or R3 on a mesh within 32 slots) and are "unscored" otherwise, until a design is run again
with another finish mask (scripts/reframe/gate_resim.py), whose results this script merges from
results/reframe/gate_ablation/resim.csv.

Run, in WSL, from the repo root:
    python scripts/reframe/gate_ablation.py
"""

from __future__ import annotations

import csv
import glob
import hashlib
import json
import re
import sqlite3
import subprocess
import sys
from datetime import date
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
BACKUP = REPO / "runs" / "eval_backup"
OUT = REPO / "results" / "reframe" / "gate_ablation"
RESIM = OUT / "resim.csv"

# The databases behind the paper's tables (runs/eval_backup/findings_tables_v5.py).
POPULATION = (
    "vm5/big/*.db", "vm5/small/*.db", "vm5/local/*.db", "vm5/b/*.db", "next/*.db",
    "vm3/main_v2.db", "vm3/seeded_h2h_v2.db", "vm2/t1.db", "vm2/rtl_faults.db", "vm2/reverted_fix_*.db",
    "vm2/seeded.db",
)
DESIGN_KINDS = ("config", "workload", "rtl")
SLOTS_PER_TILE = {"ariane": 4, "pico": 4, "generic": 1}
MASK_SLOTS = 32
RULES = ("R1", "R2", "R3", "R4", "R5")
ENV_MARKERS = ("Can't locate", "No space left on device", "midas compilation error")


def parse_task(task: str, flags: str) -> tuple[str, int, int]:
    """The core and the mesh (x, y) of a run's task id, falling back to the build flags."""
    task = task or ""
    mesh = re.search(r"(\d+)x(\d+)", task) or re.search(r"-x_tiles=(\d+) -y_tiles=(\d+)", flags)
    x, y = (int(mesh.group(1)), int(mesh.group(2))) if mesh else (0, 0)
    if task.startswith("integrate-"):
        core = "generic"
    elif task.startswith("pico"):
        core = "pico"
    elif task.startswith("ariane"):
        core = "ariane"
    elif "-ariane" in flags:
        core = "ariane"
    elif "-pico" in flags:
        core = "pico"
    elif "sparc" in task or "t1" in task or "-sys=" in flags and "manycore" not in flags:
        core = "sparc"
    else:
        core = "unknown"
    return core, x, y


def population_dbs() -> list[Path]:
    found: list[Path] = []
    for pattern in POPULATION:
        found += sorted(Path(p) for p in glob.glob(str(BACKUP / pattern)))
    return found


def load_records() -> tuple[list[dict], list[dict]]:
    """Every design record, once, and the records whose stored data could not be read."""
    seen: set = set()
    records, unparsable = [], []
    for path in population_dbs():
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            have = {r[1] for r in con.execute("PRAGMA table_info(tasks)")}
            edits = "t.rtl_edits" if "rtl_edits" in have else "NULL"
            rows = con.execute(
                f"SELECT t.run_id, t.iteration, t.task_id, t.kind, t.build_success, t.passed, t.run_verdict, "
                f"t.evidence, t.programs, {edits} AS rtl_edits, r.task, r.method, r.status "
                f"FROM tasks t JOIN runs r USING (run_id)"
            ).fetchall()
        finally:
            con.close()
        for r in rows:
            key = (r["run_id"], r["iteration"], r["task_id"])
            if key in seen or r["kind"] not in DESIGN_KINDS:
                continue
            seen.add(key)
            evidence = r["evidence"] or ""
            flags_m = re.search(r"Build flags: (.*)", evidence)
            flags = flags_m.group(1) if flags_m else ""
            try:
                programs = json.loads(r["programs"]) if r["programs"] else []
            except ValueError:
                unparsable.append({"db": path.name, "run_id": r["run_id"], "task_id": r["task_id"],
                                   "reason": "programs is not JSON"})
                continue
            core, x, y = parse_task(r["task"], flags)
            diff = r["rtl_edits"] or (evidence[evidence.find("--- a/"):] if "--- a/" in evidence else "")
            design = hashlib.sha1(
                "|".join((core, f"{x}x{y}", flags, diff[:20000], ",".join(p[0] for p in programs), r["task"] or "")).encode()
            ).hexdigest()[:10]
            records.append({
                "db": path.name, "run_id": r["run_id"], "iteration": r["iteration"], "task_id": r["task_id"],
                "run_task": r["task"], "method": r["method"], "kind": r["kind"], "core": core, "mesh": f"{x}x{y}",
                "changes": (re.search(r"Changes from the defaults: (.*)", evidence) or [None, ""])[1].strip(),
                "tiles": x * y, "build_ok": bool(r["build_success"]), "passed": bool(r["passed"]),
                "verdict": r["run_verdict"], "programs": programs, "evidence": evidence, "design": design,
            })
    return records, unparsable


def failure_class(rec: dict) -> tuple[str, str]:
    """Why the full gate (R5) rejected a design, as (class, detail); ("", "") when it accepted."""
    ev = rec["evidence"]
    if rec["passed"]:
        return "", ""
    if not rec["build_ok"]:
        m = re.search(r"Build failure reason: (\S+)", ev)
        reason = m.group(1) if m else "unknown"
        if any(marker in ev for marker in ENV_MARKERS) or reason in ("build_timeout", "budget_exhausted"):
            return "environment fault", reason
        return "build error", reason
    if not rec["programs"]:
        return "no gate run", "build-only task"
    if rec["verdict"] == "pass" or all(p[1] == "pass" for p in rec["programs"]):
        if "Boot check" in ev:
            return "late first fetch", "every program passed, but a tile did not start at the reset vector"
        return "other post-simulation reject", "every program passed; the task still failed"
    if rec["verdict"] in ("timeout", "maxcycles"):
        if "Boot check" in ev:
            return "simulation hang or timeout", f"{rec['verdict']}; the boot check names tiles that never fetched"
        return "simulation hang or timeout", rec["verdict"]
    if rec["verdict"] == "fail":
        return "wrong result on some tile", "fail verdict; the tile is not recorded"
    if any(marker in ev for marker in ENV_MARKERS):
        return "environment fault", "simulator or toolchain error"
    return "no verdict", "the simulator ended without one"


def resim_table() -> dict[tuple[str, str], dict]:
    """Re-simulation results by (suite task, changes from the defaults): {"R2": "accept"|"reject", "R3": ...}."""
    if not RESIM.exists():
        return {}
    with open(RESIM, newline="") as fh:
        return {(row["run_task"], row["changes"]): row for row in csv.DictReader(fh)}


def score(rec: dict, resim: dict[tuple[str, str], dict]) -> dict:
    cls, detail = failure_class(rec)
    ok5 = rec["passed"]
    programs_pass = bool(rec["programs"]) and all(p[1] == "pass" for p in rec["programs"])
    out = {"R1": "accept" if rec["build_ok"] else "reject", "R5": "accept" if ok5 else "reject"}
    out["R4"] = "accept" if rec["build_ok"] and programs_pass else "reject"
    slots = SLOTS_PER_TILE.get(rec["core"])
    for rule in ("R2", "R3"):
        if ok5 or not rec["build_ok"] or rec["core"] not in SLOTS_PER_TILE:  # sparc runs use their own mask
            out[rule] = out["R5"]  # a design that passed every tile passed any subset; one that did not build passed none
        elif rule == "R3" and slots and rec["tiles"] * slots <= MASK_SLOTS:
            out[rule] = out["R5"]  # the mask covers every slot, so R3 is R5
        elif rec["tiles"] == 1:
            out[rule] = out["R5"]
        elif resim.get((rec["run_task"], rec["changes"]), {}).get("R5_rerun") == "reject" and resim[
                (rec["run_task"], rec["changes"])].get(rule):  # a rerun that passes did not reproduce the failure
            out[rule] = resim[(rec["run_task"], rec["changes"])][rule]
        else:
            out[rule] = "unscored"
    return {**out, "class": cls, "detail": detail}


def main() -> int:
    records, unparsable = load_records()
    resim = resim_table()
    OUT.mkdir(parents=True, exist_ok=True)
    fields = ["db", "run_id", "iteration", "task_id", "run_task", "method", "kind", "core", "mesh", "design",
              "changes", "programs", "R1", "R2", "R3", "R4", "R5", "class", "detail"]
    scored = []
    for rec in records:
        s = score(rec, resim)
        if rec["build_ok"] and not rec["programs"]:
            continue  # a build-only task: no gate ran, so there is no verdict to compare rules on
        if not rec["passed"] and not rec["build_ok"] and not rec["evidence"] and not rec["verdict"]:
            unparsable.append({"db": rec["db"], "run_id": rec["run_id"], "task_id": rec["task_id"],
                               "reason": "failed build with no stored evidence"})
        scored.append({**{k: rec[k] for k in fields if k in rec}, "programs": ",".join(f"{p[0]}:{p[1]}" for p in rec["programs"]), **s})
    with open(OUT / "designs.csv", "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        writer.writerows(scored)

    false_accepts = []
    for row in scored:
        for rule in ("R1", "R2", "R3", "R4"):
            if row[rule] == "accept" and row["R5"] == "reject":
                false_accepts.append({"rule": rule, **{k: row[k] for k in ("class", "detail", "db", "run_id", "task_id",
                                                                       "run_task", "method", "core", "mesh", "design")}})
    fa_fields = ["rule", "class", "detail", "db", "run_id", "task_id", "run_task", "method", "core", "mesh", "design"]
    with open(OUT / "false_accepts.csv", "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fa_fields)
        writer.writeheader()
        writer.writerows(false_accepts)

    # rule x class: records, distinct designs, and designs the rule could not be scored on
    classes = sorted({r["class"] for r in scored if r["class"]})
    summary = []
    for rule in ("R1", "R2", "R3", "R4"):
        for cls in classes:
            rows = [r for r in scored if r["class"] == cls]
            fa = [r for r in rows if r[rule] == "accept"]
            un = [r for r in rows if r[rule] == "unscored"]
            summary.append({
                "rule": rule, "class": cls, "r5_rejects": len(rows), "r5_rejects_designs": len({r["design"] for r in rows}),
                "false_accepts": len(fa), "false_accept_designs": len({r["design"] for r in fa}),
                "unscored": len(un), "unscored_designs": len({r["design"] for r in un}),
            })
    with open(OUT / "summary.csv", "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(summary[0]))
        writer.writeheader()
        writer.writerows(summary)
    with open(OUT / "unparsable.csv", "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=["db", "run_id", "task_id", "reason"])
        writer.writeheader()
        writer.writerows(unparsable)

    # Injected single-tile faults (examples/eval/tasks_gate.yaml): designs made to fail on one tile, rerun under each rule.
    injected = [
        {"design": r["run_task"], "R1": "accept" if r["full_verdict"] != "no run" else "reject", "R2": r["R2"],
         "R3": r["R3"] or "same as R5 (mesh within 32 slots)", "R4": r["R5_rerun"], "R5": r["R5_rerun"],
         "full_verdict": r["full_verdict"], "tile0_verdict": r["tile0_verdict"], "first8_verdict": r["first8_verdict"]}
        for r in resim.values() if "lasttile" in r["run_task"]
    ]
    if injected:
        with open(OUT / "injected.csv", "w", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=list(injected[0]))
            writer.writeheader()
            writer.writerows(injected)

    commit = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
    dbs = population_dbs()
    (OUT / "README.md").write_text(
        "# Gate ablation\n\n"
        f"Date: {date.today().isoformat()}  \nCommit: {commit or 'unknown'}  \n"
        "Command: `python scripts/reframe/gate_ablation.py` (in WSL, from the repo root)\n\n"
        f"Inputs: {len(dbs)} run databases under `runs/eval_backup/` (patterns in `POPULATION`), "
        f"{len(records)} design records after removing repeats of the same (run, iteration, task), "
        f"{len(scored)} of them with a gate verdict or a failed build. Re-simulation results, when present: "
        f"`resim.csv` ({len(resim)} designs).\n\n"
        "Rules: R1 build only; R2 tile 0 only; R3 the upstream monitor's 32-bit finish mask; R4 every tile without the "
        "first-fetch check; R5 the full gate, the stored verdict.\n\n"
        "The databases hold no per-tile finish times, so R2 and R3 are `unscored` for a failing design that built "
        "until it is run again with another finish mask.\n\n"
        "Files: `designs.csv` (one row per design record), `false_accepts.csv` (a rule accepts, R5 rejects), "
        "`summary.csv` (rule by failure class), `unparsable.csv`.\n"
    )
    print(f"{len(records)} records, {len(scored)} scored, {len(unparsable)} unparsable, {len(false_accepts)} false accepts")
    for row in summary:
        if row["false_accepts"] or row["unscored"]:
            print(row)
    return 0


if __name__ == "__main__":
    sys.exit(main())
