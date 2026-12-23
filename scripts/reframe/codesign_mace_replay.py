"""More MACE co-design searches, answered from the lookup table instead of simulations.

MACE's co-design search asks an LLM (mace.codesign.search.LLMProposer) for two designs a round, builds and simulates
them, and tells it what happened. The lookup table (results/reframe/codesign/sweep.csv) holds the finish time of every
feasible design, so a search can run with no build: the proposer, its prompt, the area budget, the way rule, the batch
of two, the 20 simulations, and the rule that a design the rules forbid is rejected without using a simulation are
those of mace.codesign.run, only the simulation is a table lookup. The LLM is Gemini 3.6 Flash on AI Studio's free tier
(Gemini 3.8 Flash was overloaded on 2026-10-26): the recorded searches used Gemini 2.5 Flash on Vertex, which new
AI Studio keys can no longer use.

Run, in WSL, from the repo root, with GEMINI_API_KEY exported:
    python scripts/reframe/codesign_mace_replay.py --runs 20

Resumable: a run already in results/reframe/codesign/mace_replay_runs.csv is skipped. A run starts only while the
free tier's daily count (results/reframe/llm_quota.json) is under its limit; a run the backend rate-limits is left out
and starts again on the next invocation. Writes mace_replay_runs.csv (one row per evaluation) and
mace_replay_calls.csv (one row per LLM call).
"""

from __future__ import annotations

import argparse
import csv
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
OUT = REPO / "results" / "reframe" / "codesign"
RUNS = OUT / "mace_replay_runs.csv"
CALLS = OUT / "mace_replay_calls.csv"
RUN_FIELDS = ["run", "idx", "round", "design", "simulated", "feasible", "sim_time", "rejected", "utc", "commit", "backend", "model"]
CALL_FIELDS = ["run", "round", "requests", "input_tokens", "output_tokens", "thinking_tokens", "usd", "latency_s", "ok", "utc",
               "backend", "model"]


def load_lookup(path: Path = OUT / "sweep.csv") -> dict:
    """{Design: finish time or None} for every design of the table."""
    import csv as _csv

    from mace.codesign.space import parse_design

    lookup = {}
    for row in _csv.DictReader(open(path, newline="")):
        design = parse_design(row["design"])
        lookup[design] = int(row["sim_time"]) if row["sim_time"] else None
    return lookup


class RetryingLLM:
    """*llm* whose prompt waits and asks again when the backend rate-limits it, as mace.usage.prompt_retrying does for
    the planner: the proposer's own calls go through mace.usage.prompt, which does not, and a search spends minutes
    and cents before its last call. CHIA answers a call whose every try failed with an empty, unsuccessful reply, which
    the search would read as a round with no designs, so that raises here."""

    def __init__(self, llm, waits=None):
        self._llm = llm
        self._waits = waits

    def prompt(self, message, tools=()):
        import time

        from mace import usage

        for wait in (*(usage.RATE_LIMIT_WAITS if self._waits is None else self._waits), None):
            try:
                reply = self._llm.prompt(message, tools=tools)
                if not reply.success:
                    raise RuntimeError("every try of the LLM call failed")
                return reply
            except Exception as e:
                if wait is None or not usage.is_rate_limit(e):
                    raise
                time.sleep(wait)

    def __getattr__(self, name):
        return getattr(self._llm, name)


def replay_search(llm, spec, space, lookup, area_budget_um2, area_notes_text, simulations=20, batch=2, area_fn=None,
                  save=None, resume=()):
    """One search as mace.codesign.run._search runs it, with *lookup* in place of builds. Returns (evaluations, calls),
    the calls being the UsageLog's LLM calls, one per round. *save*, when given, gets both lists after every round and
    before an LLM error is raised, so a search that ends early keeps its rounds and its calls. *resume* is
    the evaluations of such a search: the new one goes on from its last saved round."""
    from mace import usage
    from mace.codesign.area import design_area
    from mace.codesign.run import Evaluation
    from mace.codesign.search import LLMProposer

    area_fn = area_fn or design_area
    strategy = LLMProposer(llm, spec, space, area_budget_um2, area_notes_text)
    tiles = spec.target_mesh[0] * spec.target_mesh[1]
    history: list[Evaluation] = list(resume)
    calls = usage.UsageLog()
    taken = []
    round_no, idle = (history[-1].round + 1 if history else 0), 0

    def simulated() -> int:
        return sum(1 for e in history if e.simulated)

    with usage.recording(calls):
        while simulated() < simulations and len(history) < 10 * simulations:
            want = min(batch, simulations - simulated())
            seen = {e.design for e in history}
            try:
                proposed = [d for d in strategy.propose(history, want) if d not in seen][:want]
            except Exception:
                taken.extend(calls.take())
                if save is not None:
                    save(history, taken)
                raise
            taken.extend(calls.take())
            areas = {d: area_fn(d, tiles) for d in proposed}
            reasons = {}
            for d in proposed:
                broken = d.cache_violations(spec.core)  # the way rule and the set rule, as mace.codesign.run
                if broken:
                    reasons[d] = "; ".join(broken)
                elif area_budget_um2 is not None and areas[d].area_um2 > area_budget_um2:
                    reasons[d] = "over the area budget"
            if not proposed:
                idle += 1
                if idle >= 2:
                    break
                continue
            idle = 0
            for d in proposed:
                if d in reasons:
                    history.append(Evaluation(
                        index=len(history), round=round_no, design=d, passed=False, feasible=False, sim_time=None,
                        area_um2=areas[d].area_um2, read_energy_nj=areas[d].read_energy_nj, area_source=areas[d].source,
                        wall_s=0.0, simulated=False, rejected=reasons[d]))
                else:
                    sim_time = lookup.get(d)
                    history.append(Evaluation(
                        index=len(history), round=round_no, design=d, passed=sim_time is not None,
                        feasible=sim_time is not None, sim_time=sim_time, area_um2=areas[d].area_um2,
                        read_energy_nj=areas[d].read_energy_nj, area_source=areas[d].source, wall_s=0.0))
            round_no += 1
            if save is not None:
                save(history, taken)
    return history, taken


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--runs", type=int, default=20)
    ap.add_argument("--backend", default="aistudio")
    ap.add_argument("--limit-usd", type=float, default=None,
                    help="stop before a run when the reframe's paid spend (scripts/reframe/spend.py) plus --reserve passes this")
    ap.add_argument("--reserve", type=float, default=0.3, help="the most one search can cost, for --limit-usd")
    ap.add_argument("--model", default="gemini-3.6-flash",
                    help="gemini-2.5-flash is closed to new AI Studio keys; the recorded searches used it on Vertex")
    args = ap.parse_args()

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import spend

    from mace import aistudio
    from mace.codesign.area import area_notes, design_area
    from mace.codesign.space import Design
    from mace.eval.suite import load_suite
    from mace.llm import make_llm

    task = next(t for t in load_suite(REPO / "examples" / "eval" / "tasks.yaml") if t.id == "ariane-2x2-matmul-codesign")
    space, spec = task.codesign.space, task.spec()
    tiles = task.mesh[0] * task.mesh[1]
    budget = task.codesign.area_budget_ratio * design_area(Design.of({}), tiles).area_um2
    notes = area_notes(space, tiles)
    lookup = load_lookup()
    commit = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"], capture_output=True,
                            text=True).stdout.strip()
    done = set()
    if RUNS.exists():
        done = {int(r["run"]) for r in csv.DictReader(open(RUNS, newline=""))}
    # The LLM call is a CHIA function that asks for the backend's credentials resource, so Ray starts with it, as in
    # examples/eval_batch.py.
    import ray

    from mace.llm import creds_resource

    ray.init(address="local", resources={creds_resource(args.backend): 4}, include_dashboard=False)
    llm = RetryingLLM(make_llm(args.backend, model=args.model))
    OUT.mkdir(parents=True, exist_ok=True)
    started_any = 0
    for run in range(args.runs):
        if run in done:
            continue
        if args.limit_usd is not None:
            spent, _ = spend.total()
            if spent + args.reserve > args.limit_usd:
                print(f"spent ${spent:.2f} and a search can cost ${args.reserve:.2f}: the ${args.limit_usd:.2f} limit stops the replay",
                      flush=True)
                break
        if args.backend == "aistudio" and not aistudio.may_start_run():
            print(f"the day's free-tier count is {aistudio.daily_count()}: no new run starts until the UTC day changes", flush=True)
            break
        try:
            history, calls = replay_search(llm, spec, space, lookup, budget, notes, task.codesign.simulations, task.codesign.batch)
        except aistudio.AIStudioRateLimited as e:
            print(f"run {run}: rate limited ({e}); left for the next invocation", flush=True)
            break
        utc = datetime.now(timezone.utc).strftime("%F %T")
        write_header = not RUNS.exists()
        with open(RUNS, "a", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=RUN_FIELDS)
            if write_header:
                writer.writeheader()
            for e in history:
                writer.writerow({"run": run, "idx": e.index, "round": e.round, "design": e.design.describe(),
                                 "simulated": e.simulated, "feasible": e.feasible,
                                 "sim_time": e.sim_time if e.sim_time is not None else "", "rejected": e.rejected,
                                 "utc": utc, "commit": commit, "backend": args.backend, "model": args.model})
        write_header = not CALLS.exists()
        with open(CALLS, "a", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=CALL_FIELDS)
            if write_header:
                writer.writeheader()
            for i, c in enumerate(calls):
                writer.writerow({"run": run, "round": i, "requests": c.requests or 1, "input_tokens": c.input_tokens,
                                 "output_tokens": c.output_tokens, "thinking_tokens": c.thinking_tokens,
                                 "usd": round(c.usd, 6), "latency_s": round(c.latency_s or c.wall_s, 2), "ok": c.ok,
                                 "utc": utc, "backend": args.backend, "model": args.model})
        best = min((e.sim_time for e in history if e.feasible), default=None)
        print(f"{datetime.now():%F %T} run {run}: {sum(e.simulated for e in history)} simulated, "
              f"{sum(bool(e.rejected) for e in history)} rejected, best {best}, {len(calls)} LLM calls, "
              f"${sum(c.usd for c in calls):.4f}", flush=True)
        started_any += 1
    print(f"{started_any} runs written; {len(done) + started_any} of {args.runs} done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
