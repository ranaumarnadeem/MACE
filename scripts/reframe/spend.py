"""The paid LLM spend of the reframe's Phase 5 and the co-design replay, and a hard stop.

On 2026-10-26 the user approved paid Vertex AI (Gemini 2.5 Flash) for Phase 5 and the remaining co-design replay with a
hard stop at $10. This adds up what those runs cost: the ``llm_calls.usd`` of every run in the Phase 5 databases
(``~/runs/p5/*.db``) and the ``usd`` of every Vertex call of the replay (``mace_replay_calls.csv``). A job starts only
when the total plus the most the job can cost (``--reserve``) stays within ``--limit``; the queue scripts call this
before every job and stop when it exits 1.

    python scripts/reframe/spend.py                         # print the total
    python scripts/reframe/spend.py --limit 10 --reserve 1  # exit 1 when 10 would not hold a $1 job
"""

from __future__ import annotations

import argparse
import csv
import sqlite3
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
P5_DIR = Path.home() / "runs" / "p5"
REPLAY_CALLS = REPO / "results" / "reframe" / "codesign" / "mace_replay_calls.csv"


def database_spend(directory: Path) -> dict[str, float]:
    out: dict[str, float] = {}
    for path in sorted(directory.glob("*.db")):
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            out[path.name] = float(con.execute("SELECT COALESCE(SUM(usd), 0) FROM llm_calls").fetchone()[0])
        except sqlite3.Error:
            out[path.name] = 0.0
        finally:
            con.close()
    return out


def replay_spend(path: Path = REPLAY_CALLS) -> float:
    if not path.exists():
        return 0.0
    return sum(float(r.get("usd") or 0) for r in csv.DictReader(open(path, newline="")))


def total(directory: Path = P5_DIR, replay: Path = REPLAY_CALLS) -> tuple[float, dict[str, float]]:
    parts = database_spend(directory) if directory.is_dir() else {}
    parts["co-design replay"] = replay_spend(replay)
    return sum(parts.values()), parts


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dir", type=Path, default=P5_DIR)
    ap.add_argument("--limit", type=float, default=None)
    ap.add_argument("--reserve", type=float, default=0.0, help="the most the next job can cost")
    args = ap.parse_args()
    spent, parts = total(args.dir)
    print(f"spent ${spent:.4f}: " + ", ".join(f"{k} ${v:.4f}" for k, v in parts.items()))
    if args.limit is not None and spent + args.reserve > args.limit:
        print(f"STOP: ${spent:.2f} + a ${args.reserve:.2f} job would pass the ${args.limit:.2f} limit")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
