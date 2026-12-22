"""Tier-0 tests for mace.spec.

Run:
    pytest mace/test/test_spec.py -q
"""

from __future__ import annotations

import dataclasses

import pytest

from chia_openpiton.state_def import MAX_TILES_PER_AXIS
from mace.spec import Budget, LoopResult, MaceSpec, PostMortem, Task, Triage


def make_spec(**override):
    kwargs = {"workloads": ("hello_world.c",), "objective": "bring up a 2x2 mesh"}
    kwargs.update(override)
    return MaceSpec(**kwargs)


class TestBudgetValidation:
    def test_defaults_are_valid(self):
        b = Budget()
        assert (b.max_iterations, b.max_usd, b.max_wall_s) == (10, 20.0, 3600)

    @pytest.mark.parametrize("bad", [0, -1])
    def test_max_iterations_must_be_positive(self, bad):
        with pytest.raises(ValueError, match="max_iterations"):
            Budget(max_iterations=bad)

    def test_bool_is_not_accepted_as_max_iterations(self):
        with pytest.raises(ValueError, match="max_iterations"):
            Budget(max_iterations=True)

    @pytest.mark.parametrize("bad", [0, -5.0])
    def test_max_usd_must_be_positive(self, bad):
        with pytest.raises(ValueError, match="max_usd"):
            Budget(max_usd=bad)

    def test_bool_is_not_accepted_as_max_usd(self):
        """True/False are ints in Python, so True <= 0 is False -- without
        an explicit bool exclusion (matching max_iterations's own guard),
        Budget(max_usd=True) silently passed validation and was then used
        as a $1 budget everywhere the loop compares against it.
        """
        with pytest.raises(ValueError, match="max_usd"):
            Budget(max_usd=True)

    @pytest.mark.parametrize("bad", [0, -1])
    def test_max_wall_s_must_be_positive(self, bad):
        with pytest.raises(ValueError, match="max_wall_s"):
            Budget(max_wall_s=bad)

    def test_bool_is_not_accepted_as_max_wall_s(self):
        with pytest.raises(ValueError, match="max_wall_s"):
            Budget(max_wall_s=True)


class TestMaceSpecValidation:
    def test_minimal_spec_is_valid(self):
        spec = make_spec()
        assert spec.core == "ariane"
        assert spec.target_mesh == (1, 1)
        assert spec.budget == Budget()

    def test_workloads_must_be_non_empty(self):
        with pytest.raises(ValueError, match="workloads"):
            make_spec(workloads=())

    @pytest.mark.parametrize("bad", ["", "   ", 123])
    def test_workload_names_must_be_non_empty_strings(self, bad):
        with pytest.raises(ValueError, match="workload"):
            make_spec(workloads=(bad,))

    @pytest.mark.parametrize("bad", ["", "   "])
    def test_objective_must_be_non_empty(self, bad):
        with pytest.raises(ValueError, match="objective"):
            make_spec(objective=bad)

    def test_unknown_core_rejected(self):
        with pytest.raises(ValueError, match="core"):
            make_spec(core="mips")

    @pytest.mark.parametrize("bad", [(1,), (1, 1, 1), [1, 1]])
    def test_target_mesh_must_be_a_2tuple(self, bad):
        with pytest.raises(ValueError, match="target_mesh"):
            make_spec(target_mesh=bad)

    @pytest.mark.parametrize("bad", [0, -1, MAX_TILES_PER_AXIS + 1])
    def test_target_mesh_axis_bounds(self, bad):
        with pytest.raises(ValueError, match="target_mesh"):
            make_spec(target_mesh=(bad, 1))

    def test_bool_is_not_accepted_as_a_mesh_axis(self):
        with pytest.raises(ValueError, match="target_mesh"):
            make_spec(target_mesh=(True, 1))

    def test_budget_must_be_a_budget_instance(self):
        with pytest.raises(ValueError, match="budget"):
            make_spec(budget=(10, 20.0, 3600))

    def test_custom_budget_is_kept(self):
        spec = make_spec(budget=Budget(max_iterations=3))
        assert spec.budget.max_iterations == 3

    def test_openpiton_tests_default_on(self):
        assert make_spec().openpiton_tests is True

    def test_openpiton_tests_must_be_a_bool(self):
        with pytest.raises(ValueError, match="openpiton_tests"):
            make_spec(openpiton_tests="no")


def test_spec_is_immutable():
    with pytest.raises(dataclasses.FrozenInstanceError):
        make_spec().objective = "something else"


def test_budget_is_immutable():
    with pytest.raises(dataclasses.FrozenInstanceError):
        Budget().max_iterations = 1


class TestTaskValidation:
    def test_minimal_task_is_valid(self):
        t = Task(id="t1", deps=(), kind="config", spec="x_tiles=2,y_tiles=2")
        assert t.deps == ()

    @pytest.mark.parametrize("bad", ["", "   "])
    def test_id_must_be_non_empty(self, bad):
        with pytest.raises(ValueError, match="task id"):
            Task(id=bad, deps=(), kind="config", spec="s")

    def test_kind_must_be_known(self):
        with pytest.raises(ValueError, match="kind"):
            Task(id="t1", deps=(), kind="rebuild", spec="s")

    def test_unit_test_kind_is_accepted(self):
        t = Task(id="t1", deps=(), kind="unit_test", spec="picorv32.v")
        assert t.kind == "unit_test"

    def test_test_kind_is_accepted_but_is_not_a_planned_kind(self):
        from mace.spec import PLANNED_KINDS, TASK_KINDS

        assert Task(id="t1", deps=(), kind="test", spec="write a test").kind == "test"
        assert "test" in TASK_KINDS and "test" not in PLANNED_KINDS
        assert PLANNED_KINDS == TASK_KINDS - {"test"}

    @pytest.mark.parametrize("bad_deps", [("",), ("t1", ""), (123,)])
    def test_dep_ids_must_be_non_empty_strings(self, bad_deps):
        with pytest.raises(ValueError, match="dep ids"):
            Task(id="t1", deps=bad_deps, kind="workload", spec="s")

    def test_multiple_deps_kept_in_order(self):
        t = Task(id="t3", deps=("t1", "t2"), kind="workload", spec="hello_world.c")
        assert t.deps == ("t1", "t2")

    def test_caches_defaults_to_none(self):
        t = Task(id="t1", deps=(), kind="config", spec="s")
        assert t.caches is None
        assert t.caches_dict is None

    def test_valid_caches_is_kept_and_exposed_as_a_dict(self):
        t = Task(id="t1", deps=(), kind="config", spec="s", caches=(("l1d", (128, 1)),))
        assert t.caches == (("l1d", (128, 1)),)
        assert t.caches_dict == {"l1d": (128, 1)}

    def test_unknown_cache_name_rejected(self):
        with pytest.raises(ValueError, match="unknown cache"):
            Task(id="t1", deps=(), kind="config", spec="s", caches=(("l3", (128, 1)),))

    def test_duplicate_cache_name_rejected(self):
        with pytest.raises(ValueError, match="duplicate cache"):
            Task(
                id="t1",
                deps=(),
                kind="config",
                spec="s",
                caches=(("l1d", (128, 1)), ("l1d", (256, 2))),
            )

    @pytest.mark.parametrize("bad_geom", [(0, 1), (128, 0), (-8, 4)])
    def test_non_positive_cache_geometry_rejected(self, bad_geom):
        with pytest.raises(ValueError, match="positive"):
            Task(id="t1", deps=(), kind="config", spec="s", caches=(("l1d", bad_geom),))

    def test_config_rtl_defaults_to_none(self):
        t = Task(id="t1", deps=(), kind="config", spec="s")
        assert t.config_rtl is None

    def test_valid_config_rtl_is_kept(self):
        t = Task(id="t1", deps=(), kind="config", spec="s", config_rtl=("CONFIG_DISABLE_BIST_CLEAR",))
        assert t.config_rtl == ("CONFIG_DISABLE_BIST_CLEAR",)

    @pytest.mark.parametrize("bad_flag", ["config_disable_bist_clear", "1FLAG", "FLAG-A", "", "Flag"])
    def test_malformed_config_rtl_flag_rejected(self, bad_flag):
        with pytest.raises(ValueError, match="config_rtl"):
            Task(id="t1", deps=(), kind="config", spec="s", config_rtl=(bad_flag,))

    def test_duplicate_config_rtl_flag_rejected(self):
        with pytest.raises(ValueError, match="duplicate config_rtl"):
            Task(id="t1", deps=(), kind="config", spec="s", config_rtl=("FLAG_A", "FLAG_A"))

    def test_drop_rtl_defaults_to_none(self):
        assert Task(id="t1", deps=(), kind="config", spec="s").drop_rtl is None

    def test_valid_drop_rtl_is_kept(self):
        t = Task(id="t1", deps=(), kind="config", spec="s", drop_rtl=("MINIMAL_MONITORING",))
        assert t.drop_rtl == ("MINIMAL_MONITORING",)

    @pytest.mark.parametrize("bad_flag", ["minimal_monitoring", "1FLAG", "FLAG-A", ""])
    def test_malformed_drop_rtl_flag_rejected(self, bad_flag):
        with pytest.raises(ValueError, match="drop_rtl"):
            Task(id="t1", deps=(), kind="config", spec="s", drop_rtl=(bad_flag,))

    def test_duplicate_drop_rtl_flag_rejected(self):
        with pytest.raises(ValueError, match="duplicate drop_rtl"):
            Task(id="t1", deps=(), kind="config", spec="s", drop_rtl=("FLAG_A", "FLAG_A"))


def test_task_is_immutable():
    with pytest.raises(dataclasses.FrozenInstanceError):
        Task(id="t1", deps=(), kind="config", spec="s").spec = "other"


class TestTriageValidation:
    def test_minimal_triage_is_valid(self):
        t = Triage(diagnosis="timeout", fix="")
        assert t.fix == ""

    @pytest.mark.parametrize("bad", ["", "   "])
    def test_diagnosis_must_be_non_empty(self, bad):
        with pytest.raises(ValueError, match="diagnosis"):
            Triage(diagnosis=bad, fix="x")


def test_triage_is_immutable():
    with pytest.raises(dataclasses.FrozenInstanceError):
        Triage(diagnosis="timeout", fix="").fix = "other"


class TestPostMortemValidation:
    def test_minimal_post_mortem_is_valid(self):
        pm = PostMortem(assessment="inconclusive")
        assert (pm.explanation, pm.next_steps) == ("", "")

    @pytest.mark.parametrize("bad", ["", "   "])
    def test_assessment_must_be_non_empty(self, bad):
        with pytest.raises(ValueError, match="assessment"):
            PostMortem(assessment=bad)


def test_post_mortem_is_immutable():
    with pytest.raises(dataclasses.FrozenInstanceError):
        PostMortem(assessment="inconclusive").assessment = "other"


def test_loop_result_holds_its_fields():
    result = LoopResult(run_id="r1", status="passed", iterations=())
    assert (result.run_id, result.status, result.iterations, result.post_mortem) == (
        "r1", "passed", (), None,
    )


def test_loop_result_post_mortem_defaults_to_none_but_is_settable():
    pm = PostMortem(assessment="likely_hardware_limitation")
    result = LoopResult(run_id="r1", status="budget_exceeded", iterations=(), post_mortem=pm)
    assert result.post_mortem is pm


class TestLoopOptions:
    def test_defaults_are_the_full_loop(self):
        from mace.spec import LoopOptions

        opts = LoopOptions()
        assert (opts.triage, opts.check, opts.reuse_builds, opts.task_prompts, opts.post_mortem) == (
            "llm", "sim", True, True, True,
        )

    @pytest.mark.parametrize("field,value", [("triage", "maybe"), ("check", "lint")])
    def test_an_unknown_mode_raises(self, field, value):
        from mace.spec import LoopOptions

        with pytest.raises(ValueError, match=field):
            LoopOptions(**{field: value})

    def test_the_planner_s_thinking_is_capped_by_default_and_can_be_left_to_the_model(self):
        from mace.spec import PLANNER_THINKING_BUDGET, LoopOptions

        assert PLANNER_THINKING_BUDGET == 512
        assert LoopOptions().planner_thinking == PLANNER_THINKING_BUDGET
        assert LoopOptions(planner_thinking=None).planner_thinking is None

    @pytest.mark.parametrize("value", [0, 1, 256, 24576])
    def test_a_planner_thinking_cap_is_a_non_negative_int(self, value):
        from mace.spec import LoopOptions

        assert LoopOptions(planner_thinking=value).planner_thinking == value

    @pytest.mark.parametrize("bad", [-1, 1.5, "256", True])
    def test_anything_else_raises(self, bad):
        from mace.spec import LoopOptions

        with pytest.raises(ValueError, match="planner_thinking"):
            LoopOptions(planner_thinking=bad)


class TestRtlTimeout:
    def test_defaults_to_none(self):
        assert MaceSpec(workloads=("w.c",), objective="o").rtl_timeout is None

    @pytest.mark.parametrize("bad", [0, -5, 1.5, True])
    def test_must_be_a_positive_int(self, bad):
        with pytest.raises(ValueError, match="rtl_timeout"):
            MaceSpec(workloads=("w.c",), objective="o", rtl_timeout=bad)


class TestMaxCycle:
    def test_defaults_to_none(self):
        assert MaceSpec(workloads=("w.c",), objective="o").max_cycle is None

    def test_keeps_a_positive_int(self):
        assert MaceSpec(workloads=("w.c",), objective="o", max_cycle=6_000_000).max_cycle == 6_000_000

    @pytest.mark.parametrize("bad", [0, -5, 1.5, True, "6000000"])
    def test_must_be_a_positive_int(self, bad):
        with pytest.raises(ValueError, match="max_cycle"):
            MaceSpec(workloads=("w.c",), objective="o", max_cycle=bad)


class TestTaskNetwork:
    def test_defaults_to_none(self):
        assert Task(id="t", deps=(), kind="config", spec="s").network is None

    def test_accepts_the_two_interconnects(self):
        for network in ("2dmesh_config", "xbar_config"):
            assert Task(id="t", deps=(), kind="config", spec="s", network=network).network == network

    def test_rejects_anything_else(self):
        with pytest.raises(ValueError, match="network"):
            Task(id="t", deps=(), kind="config", spec="s", network="torus")


class TestWorkloadArgs:
    def test_run_options_returns_a_program_s_mask_and_args(self):
        spec = make_spec(workload_args=(("hello_world.c", "3333", ("-midas_args=-DTHREAD_COUNT=8",)),))
        assert spec.run_options("hello_world.c") == ("3333", ("-midas_args=-DTHREAD_COUNT=8",))

    def test_a_program_without_options_keeps_the_defaults(self):
        assert make_spec().run_options("hello_world.c") == (None, ())
        assert make_spec(workload_args=(("hello_world.c", "", ()),)).run_options("hello_world.c") == (None, ())

    @pytest.mark.parametrize(
        "entry",
        [("other.c", "", ()), ("hello_world.c", "33x", ()), ("hello_world.c", "", ("THREAD_COUNT=8",))],
    )
    def test_bad_entries_are_refused(self, entry):
        with pytest.raises(ValueError):
            make_spec(workload_args=(entry,))


class TestDirectedTest:
    def test_the_program_name_carries_the_form(self):
        from mace.spec import DirectedTest

        assert DirectedTest("lh_sign", "piton/design/x.v", "S", "src").program == "dt_lh_sign.S"
        assert DirectedTest("count", "piton/design/x.v", "c", "src").program == "dt_count.c"

    def test_a_step_result_carries_no_tests_by_default(self):
        from mace.spec import StepResult

        assert StepResult.__dataclass_fields__["tests"].default == ()
