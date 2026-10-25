"""Tier-0 tests for mace.carry, which decides whether the RTL edits of a task whose build failed stay applied,
and for how run_mace_loop uses it on a design with two build errors in separate files.

Run:
    pytest mace/test/test_carry.py -q
"""

from __future__ import annotations

import dataclasses
import json

import pytest

from chia_openpiton.state_def import PitonBuildArtifact, PitonConfig, PitonRunResult
from mace import carry, metrics
from mace.carry import decide, parse_error, parse_errors
from mace.orchestrator import run_mace_loop
from mace.spec import Budget, LoopOptions, MaceSpec, StepResult, Task
from mace.test.conftest import FakeLLM

ROOT = "/home/u/openpiton"
FILE_A = "piton/design/a.v"
FILE_B = "piton/design/b.v"


def error(path, line, name):
    return f"%Error: {ROOT}/{path}:{line}:5: Can't find definition of variable: '{name}'"


class TestParse:
    def test_a_verilator_error_has_its_file_line_and_undefined_name(self):
        e = parse_error(error(FILE_A, 12, "foo"))
        assert (e.path, e.line, e.name) == (f"{ROOT}/{FILE_A}", 12, "foo")

    def test_the_closest_names_hint_is_not_part_of_the_message(self):
        line = error(FILE_A, 12, "foo") + " (names in a.v closest to 'foo': 'fop')"
        assert parse_error(line).message.endswith("'foo'")

    def test_a_compiler_error_parses_too(self):
        e = parse_error("/x/y.cpp:7:3: error: 'z' was not declared")
        assert (e.path, e.line, e.name) == ("/x/y.cpp", 7, "")

    def test_a_line_that_names_no_file_is_skipped(self):
        assert parse_error("%Error: Exiting due to 2 error(s)") is None
        assert parse_errors(("make: *** [x] Error 2", error(FILE_A, 1, "q"))) == (parse_error(error(FILE_A, 1, "q")),)


class TestDecide:
    EDITS = {FILE_A: "fixed a"}

    def errors(self, *specs):
        return parse_errors(tuple(error(*s) for s in specs))

    def test_the_first_error_moved_to_another_file_and_nothing_is_new_in_the_edited_file(self):
        d = decide(self.EDITS, self.errors((FILE_A, 10, "x"), (FILE_B, 3, "y")), self.errors((FILE_B, 3, "y")))
        assert d.carry and "moved" in d.reason
        assert (d.before.name, d.after.name) == ("x", "y")

    def test_the_same_first_error_means_the_edits_did_not_help(self):
        same = self.errors((FILE_A, 10, "x"))
        assert not decide(self.EDITS, same, same).carry

    def test_a_new_error_in_an_edited_file_drops_the_edits(self):
        d = decide(self.EDITS, self.errors((FILE_A, 10, "x"), (FILE_B, 3, "y")),
                   self.errors((FILE_B, 3, "y"), (FILE_A, 11, "broke")))
        assert not d.carry and "new error" in d.reason

    def test_an_old_error_in_an_edited_file_is_not_new(self):
        before = self.errors((FILE_A, 10, "x"), (FILE_A, 20, "w"), (FILE_B, 3, "y"))
        after = self.errors((FILE_A, 22, "w"), (FILE_B, 3, "y"))  # w moved down two lines
        assert decide(self.EDITS, before, after).carry

    def test_a_line_shifted_by_the_edit_is_not_a_moved_error(self):
        before = self.errors((FILE_A, 10, "x"))
        assert not decide(self.EDITS, before, self.errors((FILE_A, 12, "x"))).carry

    def test_a_line_change_outside_the_edited_files_counts_as_moved(self):
        before = self.errors((FILE_B, 10, "x"))
        assert decide(self.EDITS, before, self.errors((FILE_B, 40, "x"))).carry

    def test_without_earlier_errors_the_edited_files_must_have_none(self):
        assert decide(self.EDITS, None, self.errors((FILE_B, 3, "y"))).carry
        assert not decide(self.EDITS, None, self.errors((FILE_A, 3, "y"))).carry

    def test_a_build_with_no_error_that_names_a_file_drops_the_edits(self):
        assert not decide(self.EDITS, self.errors((FILE_A, 1, "x")), ()).carry


class TestEnabled:
    def test_on_unless_the_variable_is_zero(self, monkeypatch):
        monkeypatch.delenv("MACE_CARRY_FAILED_EDITS", raising=False)
        assert carry.enabled()
        monkeypatch.setenv("MACE_CARRY_FAILED_EDITS", "1")
        assert carry.enabled()
        monkeypatch.setenv("MACE_CARRY_FAILED_EDITS", "0")
        assert not carry.enabled()


# --- the loop on a design with two errors ------------------------------------------------------------------------

SPEC = MaceSpec(workloads=("addi.S",), objective="Verify addi.S.", core="pico", budget=Budget(max_iterations=2))
OPTIONS = LoopOptions(triage="off", narrowing=False, post_mortem=False, plan_check=False, fast_path=False)
BUGS = ((FILE_A, 10, "x"), (FILE_B, 3, "y"))  # two undefined names, one per file; fixing a file removes its error


class TwoErrorDesign:
    """integrate_parallel for a design with two build errors. The stubbed agent fixes one error per call: the first
    still in the design. Counts the calls, and records the edits each iteration started from and the planner's
    feedback."""

    def __init__(self):
        self.agent_calls = 0
        self.base_edits = []
        self.feedback = []

    def plan(self, spec, llm, tools=(), feedback="", rtl_edits=True, **kwargs):
        self.feedback.append(feedback)
        return (Task(id="fix", deps=(), kind="rtl", spec="fix the build"),)

    def integrate(self, piton_roots, spec, tasks, llm, iteration=0, base_edits=None, **kwargs):
        edits = dict(base_edits or {})
        self.base_edits.append(dict(edits))
        self.agent_calls += 1
        remaining = [b for b in BUGS if b[0] not in edits]
        edits[remaining[0][0]] = "fixed"
        remaining = remaining[1:]
        config = PitonConfig()
        ok = not remaining
        build = PitonBuildArtifact(
            success=ok, returncode=0 if ok else 1, config=config, sim_type="vlt", model_dir="/x",
            binary_path="/x/Vcmp_top" if ok else "", wall_time_s=1.0,
            errors=() if ok else tuple(error(*b) for b in remaining),
        )
        run = PitonRunResult(success=True, returncode=0, test="addi.S", sim_type="vlt", run_dir="/x/r",
                             verdict="pass") if ok else None
        query = FakeLLM(responses=["edit"]).prompt("edit")
        return (StepResult(task=tasks[0], query=query, build=build, run=run, passed=ok,
                           runs=(run,) if run else (), edits=edits),)


@pytest.fixture
def design(tmp_path, monkeypatch):
    stub = TwoErrorDesign()
    monkeypatch.setattr("mace.orchestrator.plan", stub.plan)
    monkeypatch.setattr("mace.orchestrator.integrate_parallel", stub.integrate)
    monkeypatch.setattr("mace.orchestrator.open_nodes", lambda roots: [])
    db = metrics.open_db(str(tmp_path / "m.db"), ray_placement=False)

    def start(options=OPTIONS):
        return run_mace_loop(("/fake/root",), SPEC, FakeLLM(responses=[]), db=db, options=options), db

    return stub, start


class TestLoopWithTwoErrors:
    def test_with_the_flag_on_the_first_fix_carries_and_the_run_passes_in_two_iterations(self, design, monkeypatch):
        stub, start = design
        monkeypatch.setenv("MACE_CARRY_FAILED_EDITS", "1")
        result, db = start()
        assert result.status == "passed" and len(result.iterations) == 2
        assert stub.base_edits == [{}, {FILE_A: "fixed"}]
        assert FILE_A in stub.feedback[1] and "do not redo them" in stub.feedback[1]
        row = db.query("SELECT * FROM carried_edits WHERE run_id = ?", (result.run_id,))[0]
        assert row["carried"] == 1 and json.loads(row["files"]) == [FILE_A]
        assert row["error_before"] is None  # the first iteration has no earlier build to compare with
        assert "'y'" in row["error_after"]

    def test_with_the_flag_off_the_edits_drop_and_the_run_fails(self, design, monkeypatch):
        stub, start = design
        monkeypatch.setenv("MACE_CARRY_FAILED_EDITS", "0")
        result, db = start()
        assert result.status == "budget_exceeded" and len(result.iterations) == 2
        assert stub.base_edits == [{}, {}]
        assert stub.agent_calls == 2  # the second call fixed the same error again
        rows = db.query("SELECT carried, reason FROM carried_edits WHERE run_id = ?", (result.run_id,))
        assert rows and all(r["carried"] == 0 for r in rows)
        assert "MACE_CARRY_FAILED_EDITS" in rows[0]["reason"]

    def test_carry_edits_off_carries_nothing_whatever_the_flag(self, design, monkeypatch):
        stub, start = design
        monkeypatch.setenv("MACE_CARRY_FAILED_EDITS", "1")
        result, _ = start(dataclasses.replace(OPTIONS, carry_edits=False))
        assert result.status == "budget_exceeded" and stub.base_edits == [{}, {}]
