"""Tier-0 tests for the co-design replay and sweep scripts under scripts/reframe/ (no simulation, no Ray).

Run:
    pytest mace/test/test_reframe_codesign.py -q
"""

from __future__ import annotations

import importlib.util
import math
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "reframe"


def load(name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


replay = load("codesign_replay")


def row(l1d, l15, l2, time, feasible=True):
    return {"l1d_size": l1d, "l1d_assoc": 4, "l15_size": l15, "l15_assoc": 4, "l2_size": l2, "l2_assoc": 4,
            "design": f"l1d={l1d} l15={l15} l2={l2}", "area": float(l1d + l15 + l2), "feasible": feasible, "time": time}


def synthetic():
    """Sixteen designs on a grid, each with its own finish time; the two largest L1D designs with the big L2 or L1.5
    are over budget."""
    table = []
    for l1d in (2048, 4096, 8192, 16384):
        for l15 in (4096, 8192):
            for l2 in (32768, 65536):
                feasible = not (l1d == 16384 and l2 == 65536) and not (l1d == 16384 and l15 == 8192)
                table.append(row(l1d, l15, l2, 1_000_000 - 1000 * len(table) if feasible else None, feasible))
    return table


class TestCurve:
    def test_regret_is_the_gap_to_the_optimum_after_each_evaluation(self):
        assert replay.curve([150, 120, None, 100], 100, evals=4) == [0.5, 0.2, 0.2, 0.0]

    def test_no_feasible_design_yet_is_infinite_regret(self):
        assert replay.curve([None, 130], 100, evals=3) == [math.inf, 0.3, 0.3]

    def test_a_short_run_keeps_its_last_best(self):
        assert replay.curve([110], 100, evals=3) == pytest.approx([0.1, 0.1, 0.1])


class TestStrategies:
    def test_random_feasible_never_repeats_and_stays_feasible(self):
        table = synthetic()
        feasible = [r for r in table if r["feasible"]]
        times = replay.random_feasible(feasible, seed=3)
        assert len(times) == min(replay.EVALS, len(feasible)) and len(set(times)) == len(times)
        assert all(t is not None for t in times)

    def test_random_feasible_is_the_same_for_the_same_seed(self):
        feasible = [r for r in synthetic() if r["feasible"]]
        assert replay.random_feasible(feasible, 1) == replay.random_feasible(feasible, 1)

    def test_tpe_feasible_spends_every_evaluation_on_a_new_feasible_design(self):
        table = synthetic()
        feasible = [r for r in table if r["feasible"]]
        times = replay.tpe(table, feasible, seed=0, count_infeasible=False)
        assert None not in times and len(set(times)) == len(times) <= len(feasible)

    def test_tpe_plain_can_waste_evaluations_on_infeasible_designs(self):
        table = synthetic()
        feasible = [r for r in table if r["feasible"]]
        wasted = [sum(t is None for t in replay.tpe(table, feasible, seed=s, count_infeasible=True)) for s in range(10)]
        assert max(wasted) > 0

    def test_largest_feasible_ignores_the_over_budget_designs(self):
        feasible = [r for r in synthetic() if r["feasible"]]
        biggest = max(feasible, key=lambda r: (replay.total_bytes(r), r["area"]))
        assert biggest["feasible"] and biggest["l1d_size"] <= 16384


class TestQuartiles:
    def test_quartiles_of_odd_and_even_samples(self):
        assert replay.quartiles([1, 2, 3, 4, 5]) == (2, 3, 4)
        assert replay.quartiles([1, 2, 3, 4]) == (1.75, 2.5, 3.25)

    def test_first_optimum_is_one_based_and_none_when_missed(self):
        assert replay.first_optimum([5, 4, 3], 4) == 2
        assert replay.first_optimum([5, 6], 4) is None


# --- the table-backed MACE search --------------------------------------------------------------------------------

mace_replay = load("codesign_mace_replay")


def real_task():
    from mace.codesign.area import area_notes, design_area
    from mace.codesign.space import Design
    from mace.eval.suite import load_suite

    suite = SCRIPTS.parents[1] / "examples" / "eval" / "tasks.yaml"
    task = next(t for t in load_suite(suite) if t.id == "ariane-2x2-matmul-codesign")
    tiles = task.mesh[0] * task.mesh[1]
    budget = task.codesign.area_budget_ratio * design_area(Design.of({}), tiles).area_um2
    return task, budget, area_notes(task.codesign.space, tiles)


class TestMaceReplay:
    def designs(self, task, budget):
        """The space's designs split into those inside the area budget and those over it."""
        import itertools

        from mace.codesign.area import design_area

        space = task.codesign.space
        every = [space.design(dict(zip(space.knobs, c))) for c in itertools.product(*space.knobs.values())]
        every = [d for d in every if not d.cache_violations("ariane")]
        inside = [d for d in every if design_area(d, 4).area_um2 <= budget]
        return inside, [d for d in every if design_area(d, 4).area_um2 > budget]

    def test_twenty_simulations_in_ten_rounds_with_an_over_budget_design_costing_none(self):
        from mace.test.conftest import FakeLLM

        task, budget, notes = real_task()
        inside, over = self.designs(task, budget)
        lookup = {d: 1_000_000 - 1000 * i for i, d in enumerate(inside)}
        lines = lambda ds: "\n".join(f"DESIGN: {d.describe()}" for d in ds)  # noqa: E731
        replies = [lines([over[0], inside[0]])] + [lines(inside[1 + 2 * i:3 + 2 * i]) for i in range(10)]
        llm = FakeLLM(responses=replies)
        history, calls = mace_replay.replay_search(llm, task.spec(), task.codesign.space, lookup, budget, notes)
        assert sum(e.simulated for e in history) == 20
        rejected = [e for e in history if e.rejected]
        assert [e.design for e in rejected] == [over[0]] and rejected[0].rejected == "over the area budget"
        assert len(calls) == 11  # the rejection did not use a simulation, so the search asked once more
        best = min(e.sim_time for e in history if e.feasible)
        assert best == lookup[inside[20 - 1]] or best <= lookup[inside[19]]

    def test_a_design_with_no_finish_time_is_not_feasible(self):
        from mace.test.conftest import FakeLLM

        task, budget, notes = real_task()
        inside, _ = self.designs(task, budget)
        lookup = {d: None for d in inside}
        llm = FakeLLM(responses=[f"DESIGN: {inside[0].describe()}"] * 3)
        history, _ = mace_replay.replay_search(llm, task.spec(), task.codesign.space, lookup, budget, notes, simulations=2)
        assert history and not any(e.feasible for e in history)

    def test_two_replies_with_no_new_design_end_the_search(self):
        from mace.test.conftest import FakeLLM

        task, budget, notes = real_task()
        history, calls = mace_replay.replay_search(
            FakeLLM(responses=["no designs here", "still none"]), task.spec(), task.codesign.space, {}, budget, notes)
        assert history == [] and len(calls) == 2

    def test_a_design_that_breaks_the_set_rule_is_rejected_and_costs_no_simulation(self):
        from mace.codesign.space import parse_design
        from mace.test.conftest import FakeLLM

        task, budget, notes = real_task()
        inside, _ = self.designs(task, budget)
        breaker = parse_design("l15=4096,4 l1d=2048,1 l1i=16384,4 l2=32768,4 network=2dmesh_config")
        llm = FakeLLM(responses=[f"DESIGN: {d.describe()}" for d in (breaker, inside[0])])
        history, _ = mace_replay.replay_search(llm, task.spec(), task.codesign.space, {inside[0]: 5}, budget, notes,
                                               simulations=1)
        assert [(e.design, e.simulated) for e in history] == [(breaker, False), (inside[0], True)]
        assert "more than the L1.5" in history[0].rejected

    def test_a_search_that_an_llm_error_ends_saves_its_rounds_and_its_failed_call(self):
        from mace.test.conftest import FakeLLM

        task, budget, notes = real_task()
        inside, _ = self.designs(task, budget)
        llm = FakeLLM(responses=["\n".join(f"DESIGN: {d.describe()}" for d in inside[:2])])  # the second call raises
        saved = []
        with pytest.raises(RuntimeError, match="exhausted"):
            mace_replay.replay_search(llm, task.spec(), task.codesign.space, {d: 5 for d in inside}, budget, notes,
                                      save=lambda h, c: saved.append((len(h), [x.ok for x in c])))
        assert saved == [(2, [True]), (2, [True, False])]

    def test_an_unsuccessful_reply_raises_instead_of_reading_as_an_empty_round(self):
        from chia.base.llm_call import QueryResult

        class Failing:
            def prompt(self, message, tools=()):
                return QueryResult(result="", returncode=-1, stderr="", stream_result="", success=False)

        with pytest.raises(RuntimeError, match="every try"):
            mace_replay.RetryingLLM(Failing()).prompt("x")


# --- the search on another workload's table ------------------------------------------------------------------------

workload_search = load("codesign_workload_search")


class TestWorkloadTables:
    @pytest.mark.parametrize("program", ["stream_dot.c", "shared_table.c", "matmul.c"])
    def test_every_design_the_rules_allow_has_a_finish_time_and_no_other_has(self, program):
        task, budget, _ = real_task()
        inside, _ = TestMaceReplay().designs(task, budget)
        lookup = workload_search.lookup_for(program)
        assert set(lookup) == set(inside) and len(lookup) == 53

    def test_the_baselines_see_the_same_times_as_the_search(self):
        table, feasible = workload_search.table_for("stream_dot.c")
        assert len(table) == 216 and len(feasible) == 53
        assert sorted(r["time"] for r in feasible) == sorted(workload_search.lookup_for("stream_dot.c").values())
        assert all(r["time"] is None for r in table if not r["feasible"])

    def test_the_prompt_differs_from_the_matrix_multiply_only_in_the_program_name(self):
        task, _, _ = real_task()
        spec = workload_search.spec_for(task, "stream_dot.c")
        assert spec.workloads == ("stream_dot.c",)
        assert spec.objective.replace("stream_dot.c", "matmul.c") == task.spec().objective != spec.objective

    def test_at_95_percent_the_search_and_the_baselines_share_48_designs_without_the_default(self):
        from mace.codesign.area import design_area
        from mace.codesign.space import Design

        task, budget, _ = real_task()
        inside, _ = TestMaceReplay().designs(task, 0.95 * budget)
        lookup = workload_search.lookup_for("stream_dot.c", 0.95)
        _, feasible = workload_search.table_for("stream_dot.c", 0.95)
        assert set(lookup) == set(inside) and len(lookup) == len(feasible) == 48
        assert Design.of({}) not in lookup and Design.of({}) in workload_search.lookup_for("stream_dot.c")
        assert min(lookup.values()) == min(workload_search.lookup_for("stream_dot.c").values())
        assert all(design_area(d, 4).area_um2 <= 0.95 * budget for d in lookup)

    def test_at_95_percent_the_prompt_says_so_and_changes_nothing_else(self):
        task, _, _ = real_task()
        whole, part = (workload_search.spec_for(task, "stream_dot.c", r).objective for r in (1.0, 0.95))
        assert "within 95% of the cache area of OpenPiton's default" in part
        assert part.replace("95% of ", "") == whole
        assert workload_search.name_for("stream_dot.c", 0.95) == "stream_dot_area95"

    def test_no_order_by_cache_size_is_quick_on_both_programs(self):
        rules = {}
        for program, ratio in (("matmul.c", 1.0), ("stream_dot.c", 0.95)):
            for r in workload_search.size_rules(workload_search.table_for(program, ratio)[1]):
                rules.setdefault(r["rule"], []).append(r["1pct_to"])
        assert len(rules) == 12
        assert rules["largest first: l1d, l15, l2"] == [1, 19] and rules["largest first: l2, l1d, l15"] == [18, 1]
        assert min(max(v) for v in rules.values()) == 9

    def test_the_rule_starts_with_the_largest_l1d(self):
        _, feasible = workload_search.table_for("stream_dot.c")
        order = workload_search.l1d_first(feasible)
        assert order[0]["l1d_size"] == 16384 and len(order) == 53

    def test_the_dollar_stop_prices_a_failed_call_at_the_most_it_can_cost(self, tmp_path):
        (tmp_path / "stream_dot").mkdir()
        (tmp_path / "stream_dot" / "calls_0.csv").write_text("usd,ok\n0.03,True\n0.0,False\n")
        assert workload_search.spent_usd(tmp_path) == pytest.approx(0.03 + workload_search.FAILED_CALL_USD)


class TestWorkloadSearchEndToEnd:
    """search() itself, with a scripted LLM in place of Vertex and no Ray."""

    def _patch(self, monkeypatch, replies):
        import mace.llm
        import ray
        from mace.test.conftest import FakeLLM

        made = []

        def fake(backend, **kwargs):
            made.append((backend, kwargs, FakeLLM(responses=list(replies))))
            return made[-1][2]

        monkeypatch.setattr(mace.llm, "make_llm", fake)
        monkeypatch.setattr(ray, "init", lambda *a, **k: None)
        return made

    def _replies(self):
        task, budget, _ = real_task()
        inside, _ = TestMaceReplay().designs(task, budget)
        return ["\n".join(f"DESIGN: {d.describe()}" for d in inside[2 * i:2 * i + 2]) for i in range(10)], inside

    def rows(self, path):
        import csv
        return list(csv.DictReader(open(path, newline="")))

    def test_a_crashed_search_goes_on_from_its_last_round_and_ends_like_an_uninterrupted_one(self, monkeypatch, tmp_path):
        replies, inside = self._replies()
        made = self._patch(monkeypatch, replies)
        assert workload_search.search("stream_dot.c", 0, tmp_path / "whole", 5) == 0
        assert made[0][:2] == ("vertex", {"model": "gemini-2.5-flash", "max_tokens": 65_535})

        self._patch(monkeypatch, replies[:4])  # the fifth call raises
        with pytest.raises(RuntimeError, match="exhausted"):
            workload_search.search("stream_dot.c", 0, tmp_path / "cut", 5)
        out = tmp_path / "cut" / "stream_dot"
        assert not (out / "runs_0.csv").exists() and len(self.rows(out / "partial_runs_0.csv")) == 8

        made = self._patch(monkeypatch, replies[4:])
        assert workload_search.search("stream_dot.c", 0, tmp_path / "cut", 5) == 0
        assert not (out / "partial_runs_0.csv").exists()
        assert all(d.describe() in made[0][2].calls[0][0] for d in inside[:8])  # the prompt shows the saved rounds
        keep = ("idx", "round", "design", "simulated", "feasible", "sim_time", "rejected")
        whole = self.rows(tmp_path / "whole" / "stream_dot" / "runs_0.csv")
        assert [[r[k] for k in keep] for r in self.rows(out / "runs_0.csv")] == [[r[k] for k in keep] for r in whole]
        assert len(whole) == 20 and [r["ok"] for r in self.rows(out / "calls_0.csv")].count("False") == 1
        assert len(self.rows(out / "calls_0.csv")) == 11

    def test_a_search_short_of_its_simulations_does_not_count_as_finished(self, monkeypatch, tmp_path):
        replies, _ = self._replies()
        self._patch(monkeypatch, replies[:3] + ["no designs", "none again"])
        with pytest.raises(SystemExit, match="after 6 simulations"):
            workload_search.search("stream_dot.c", 1, tmp_path, 5)
        assert not (tmp_path / "stream_dot" / "runs_1.csv").exists()

    def test_at_95_percent_the_default_design_is_rejected_at_no_cost_and_the_budget_reaches_the_prompt(self, monkeypatch, tmp_path):
        from mace.codesign.space import Design

        task, budget, _ = real_task()
        inside, _ = TestMaceReplay().designs(task, 0.95 * budget)
        replies = [f"DESIGN: {Design.of({}).describe()}\nDESIGN: {inside[0].describe()}"]
        replies += ["\n".join(f"DESIGN: {d.describe()}" for d in inside[1 + 2 * i:3 + 2 * i]) for i in range(10)]
        made = self._patch(monkeypatch, replies)
        assert workload_search.search("stream_dot.c", 0, tmp_path, 5, 0.95) == 0
        rows = self.rows(tmp_path / "stream_dot_area95" / "runs_0.csv")
        assert rows[0]["rejected"] == "over the area budget" and rows[0]["simulated"] == "False"
        assert sum(r["simulated"] == "True" for r in rows) == 20 and all(r["sim_time"] for r in rows[1:])
        assert f"Total cache area budget: {0.95 * budget:.0f} square microns" in made[0][2].calls[0][0]

    def test_no_search_starts_past_the_dollar_stop(self, monkeypatch, tmp_path):
        made = self._patch(monkeypatch, [])
        (tmp_path / "stream_dot").mkdir()
        (tmp_path / "stream_dot" / "calls_0.csv").write_text("usd,ok\n5.0,True\n")
        assert workload_search.search("stream_dot.c", 1, tmp_path, 5) == 1 and not made
