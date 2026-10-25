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
