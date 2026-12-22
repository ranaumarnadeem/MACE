"""mace.planner -- turns a MaceSpec into a task DAG, via one LLM call.

The Planner is the first "intelligence" piece in the loop: it has an
opinion about how to decompose an objective into tasks, expressed as a
prompt. Everything downstream (mace.integrator, mace.loop) was proven
against hand-built Task tuples before this module existed, and does not
care where its tasks came from -- only that they are well-formed, which
mace.integrator.topological_levels already knows how to check.
"""

from __future__ import annotations

import dataclasses

from mace import generic_core, usage
from mace.agents import parse_tasks
from mace.integrator import topological_levels, topological_order
from mace.spec import MaceSpec, Task

# The run's inputs, in the words every LLM method's prompt uses. The
# baselines render them with render_inputs() too (see mace/baselines/), so
# a comparison differs in what each method does, never in what it is told.
_INPUTS_TEMPLATE = """\
Objective: {objective}
Target mesh: {x_tiles}x{y_tiles} tiles
Gate workloads (must all still pass after every task): {workloads}
"""

_TASK_RULES = """\
Break this into an ordered set of tasks. Respond with one line per task,
in exactly this format (a footer, not prose):

TASK: <id> | deps=<comma-separated task ids, or empty> | kind={kinds} | <short instruction>

- <id> must be unique.
- deps must name only ids you also define here, and must not form a cycle.
- kind is "config" for a change to the build configuration, "workload" for running
  or fixing a gate workload, "unit_test" for a standalone unit test of one
  RTL module (added or changed this run) separate from the whole-chip build
  -- for a unit_test task, the instruction must be just that module's RTL
  path relative to the checkout root (e.g. piton/design/chip/tile/pico/rtl/
  picorv32.v), nothing else.
{rtl_rule}- Emit at least one TASK: line. Nothing else you write is parsed, but keep
  the rest brief.
"""

# How a task asks for a non-default cache geometry or extra RTL defines.
# Shared with the baselines, whose one design per attempt is one task.
OVERRIDE_RULES = """\
If a task must build against a non-default cache geometry, also emit one
line naming that task's id (defaults if omitted: l1i=16384,4 l1d=8192,4
l15=8192,4 l2=65536,4):

CACHES: <task id> | <name>=<size>,<associativity> ...

Only l1i, l1d, l15, l2 are recognized names; size and associativity must be
positive integers. On Ariane, neither l1d nor l1i may have more ways than
l15, l1d may not have more sets than l15 (sets = size / associativity / 16),
and a build that breaks either rule is refused. A task with no CACHES: line
keeps the mesh's default cache geometry.

If a task needs a specific RTL define set on top of the mesh's defaults --
for example because an earlier attempt's failure feedback identified one a
build needs -- also emit one line naming that task's id:

CONFIG_RTL: <task id> | <FLAG1> <FLAG2> ...

Each flag is an upper-snake-case identifier (e.g. CONFIG_DISABLE_BIST_CLEAR).
These add to the mesh's default RTL defines; they never replace them. A task
also builds with the CONFIG_RTL: flags of every task it depends on; a task
with neither keeps the mesh's default RTL defines only.
"""


def render_inputs(spec: MaceSpec) -> str:
    """The objective, mesh, and gate workloads of *spec*, as every LLM
    method's prompt states them."""
    return _INPUTS_TEMPLATE.format(
        objective=spec.objective,
        x_tiles=spec.target_mesh[0],
        y_tiles=spec.target_mesh[1],
        workloads=", ".join(spec.workloads),
    ) + generic_core.inputs_brief(spec)


def inherit_config_rtl(tasks: tuple[Task, ...]) -> tuple[Task, ...]:
    """*tasks*, each with the ``CONFIG_RTL:`` flags of every task it depends
    on, directly or through other tasks, added to its own.

    A plan that sets a define in a config task and runs the gate workload in
    a task that depends on it means the workload to build with that define.
    Cache geometry and network stay per task. *tasks* must form a valid DAG.
    """
    flags: dict[str, frozenset[str]] = {}
    for task in topological_order(tasks):
        merged = set(task.config_rtl or ())
        for dep in task.deps:
            merged |= flags[dep]
        flags[task.id] = frozenset(merged)
    return tuple(
        dataclasses.replace(t, config_rtl=tuple(sorted(flags[t.id]))) if flags[t.id] else t
        for t in tasks
    )


class PlanningError(Exception):
    """The Planner's response produced no usable task DAG."""


class LLMCallFailed(RuntimeError):
    """The LLM call itself failed: the backend gave no reply, as when the
    network or the credentials are down. Not a PlanningError, so the run ends
    as an error a batch runs again rather than as a failed plan."""


# What a run without rtl edits can change, in the prompt when LoopOptions.rtl_edits is off.
NO_RTL_RULE = """- No task in this run can edit a source file. A config or workload task
  changes only what CACHES: and CONFIG_RTL: below set, so plan no task whose
  instruction needs a source edit. When feedback suggests one, fix the
  failure through the configuration instead: a build that fails with RTL
  defines or caches changed from the defaults may fail because of one of
  those changes, so leave out a change the objective does not ask for.
"""


# The rtl kind's rule, in the prompt only when LoopOptions.rtl_edits is on.
RTL_RULE = """\
- kind "rtl" is a change to the design's RTL source. Its agent gets tools to
  read files under piton/design/ and replace text in them; the changed
  design is built and every gate workload simulated. Say in the instruction
  which file to change, what is wrong in it, and how. A task that depends on
  an rtl task builds with its changes. Testbench and monitor files under
  piton/verif/ cannot change. Plan an rtl task only when an earlier attempt's
  feedback or evidence names the file and the error; before any attempt has
  run, plan the workload so its build reports the problem.
"""


def build_prompt(spec: MaceSpec, feedback: str = "", rtl_edits: bool = False, rejection: str = "") -> str:
    """The planner's prompt; *rtl_edits* True adds the rtl kind. *rejection*
    says why the plan this call replaces was turned away before any build
    (see :mod:`mace.plan_check`)."""
    rules = _TASK_RULES.format(
        kinds="config|workload|unit_test|rtl" if rtl_edits else "config|workload|unit_test",
        rtl_rule=RTL_RULE if rtl_edits else NO_RTL_RULE,
    )
    prompt = (
        f"You are planning the work for one MACE loop run against OpenPiton/{spec.core}.\n\n"
        f"{render_inputs(spec)}\n{rules}\n{OVERRIDE_RULES}"
    )
    if feedback:
        prompt += f"\nFeedback from a previous attempt, to inform this plan:\n{feedback}\n"
    if rejection:
        prompt += f"\n{rejection}\n"
    return prompt


def plan(
    spec: MaceSpec, llm, tools=(), feedback: str = "", rtl_edits: bool = False, rejection: str = "",
    phase: str = "plan",
) -> tuple[Task, ...]:
    """One LLM call, turned into a validated task DAG.

    ``feedback`` (from mace.triage.triage, via mace.loop's replan-on-failure
    loop) is appended as extra context for a replan attempt; empty for a
    first attempt.

    Each task also gets its dependencies' RTL defines (see
    :func:`inherit_config_rtl`). *rtl_edits* True adds the ``rtl`` kind to
    the prompt (see :class:`~mace.spec.LoopOptions`). *rejection* is the
    note :func:`mace.plan_check.format_rejection` writes when a plan was
    turned away; *phase* names the call in the usage records, ``plan`` for
    a first call and ``plan_retry`` for one that follows a rejection.

    Raises:
        PlanningError: no ``TASK:`` lines, or the ones that parsed don't
            form a valid DAG (unknown dep, cycle). Both cases mean "not
            enough to act on" -- the same fail-open posture mace.agents'
            parsers document (see their module docstring). Deciding what a
            failed plan means (retry with more context, give up) is the
            caller's job; this only refuses to hand back something broken.
        LLMCallFailed: the backend gave no reply at all.
    """
    query = usage.prompt_retrying(llm, phase, build_prompt(spec, feedback, rtl_edits, rejection), tools)
    if not getattr(query, "success", True):
        raise LLMCallFailed(f"the planner's LLM call failed: {(query.stderr or 'no reply')[:300]}")
    tasks = parse_tasks(query.result)
    if not tasks:
        raise PlanningError(f"no TASK: lines in the planner's response: {query.result!r}")
    try:
        topological_levels(tasks)
    except ValueError as e:
        raise PlanningError(f"planner produced an invalid task DAG: {e}") from e
    return inherit_config_rtl(tasks)
