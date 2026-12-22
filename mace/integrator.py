"""mace.integrator -- apply a task DAG, in dependency order.

No LLM lives here: this module only decides *order* and *whether to keep
going*, not what an edit should say. Deciding that is run_mace_step's job
(and, upstream of it, the Planner's).

Two appliers, for two settled design decisions:

* :func:`integrate` -- one shared checkout, fully serial. build_id already
  isolates concurrent *builds* by configuration, and nothing here ever runs
  two builds against the same checkout at once, so one checkout is enough;
  a per-task checkout would protect against a race this function never
  creates.
* :func:`integrate_parallel` -- multiple checkouts, one level of
  independent tasks in flight at a time. This is where that assumption
  actually gets exercised: each checkout gets its own
  ``OpenPitonWorkspaceNode`` (real placement-group-bound dispatch, mirroring
  chia_openpiton's own proven parallel-build acceptance test), so two tasks
  in the same level never share a checkout.
"""

from __future__ import annotations

import concurrent.futures
import dataclasses
import hashlib
import json
import logging
import os
import threading
import time

import ray
from chia.base.ChiaFunction import get
from chia.base.llm_call import QueryResult
from chia_openpiton.openpiton_workspace import EDIT_STAGING_DIR, OpenPitonWorkspaceNode
from chia_openpiton.state_def import PitonBuildArtifact, PitonConfig, PitonRunResult
from mace import directed, generic_core, usage
from mace.loop import _config_for_task, run_gate_programs, run_mace_step
from mace.replay import tag_for
from mace.spec import DirectedTest, LoopOptions, MaceSpec, StepResult, Task
from mace.tools import RtlEditTool
from mace.workloads import MACE_PROGRAMS, RECOMMENDED_RTL_TIMEOUT, WORKLOADS_DIR, gate_programs

logger = logging.getLogger(__name__)

# OpenPitonWorkspaceNode's own defaults for one build and one run. A run
# with a deadline gets the smaller of these and the time left.
BUILD_TIMEOUT_S = 7200
RUN_TIMEOUT_S = 3600
NOT_STARTED = "budget_exhausted"


def timeout_before(deadline: float | None, default: int) -> int:
    """*default* seconds, or the whole seconds left before *deadline* (a
    ``time.monotonic()`` value) if fewer; 0 once it has passed."""
    if deadline is None:
        return default
    return max(0, min(default, int(deadline - time.monotonic())))


def _not_built(config: PitonConfig) -> PitonBuildArtifact:
    """The build a task gets when its run's time budget ran out first."""
    return PitonBuildArtifact(
        success=False, returncode=-1, config=config, sim_type="vlt", model_dir="",
        binary_path="", wall_time_s=0.0, failure_reason=NOT_STARTED,
    )


def _not_run(test: str) -> PitonRunResult:
    """The run a task gets when its run's time budget ran out after its build."""
    return PitonRunResult(
        success=False, returncode=-1, test=test, sim_type="vlt", run_dir="",
        stderr=f"{NOT_STARTED}: the run's time budget ran out before this simulation",
    )


def edits_digest(edits: dict[str, str]) -> str:
    """A short hash of *edits*, for ``PitonConfig.source_edits``."""
    blob = json.dumps(edits, sort_keys=True).encode("utf-8", "surrogateescape")
    return hashlib.sha256(blob).hexdigest()[:16]


# The key in integrate_parallel's map of applied edits that holds the edits
# every task of the iteration starts from (its base_edits). No task has an
# empty id.
BASE_EDITS = ""


def inherited_edits(task: Task, applied: dict[str, dict[str, str]]) -> dict[str, str]:
    """The iteration's base edits, then the RTL edits of the tasks *task*
    depends on, merged in ``deps`` order. *applied* maps each passed task to
    every edit its build carried, its dependencies' included, so this
    reaches indirect dependencies."""
    merged: dict[str, str] = dict(applied.get(BASE_EDITS) or {})
    for dep in task.deps:
        merged.update(applied.get(dep) or {})
    return merged


def rtl_prompt(
    spec: MaceSpec, task: Task, inherited: dict[str, str], context: str = "",
    tests: tuple[DirectedTest, ...] = (),
) -> str:
    """What an rtl task's agent is told. *context* is what earlier attempts
    in the run reported: the failure feedback and the last failed task's own
    evidence, such as a build error with its file and line. *tests* are the
    directed tests an earlier task wrote; the changed design must pass them
    as well as the gate workloads."""
    lines = [
        f"You are changing the RTL of OpenPiton/{spec.core} for one task of a MACE run.",
        "",
        f"Objective: {spec.objective}",
        f"Target mesh: {spec.target_mesh[0]}x{spec.target_mesh[1]} tiles",
        f"Gate workloads (they must all pass on the changed design): {', '.join(spec.workloads)}",
        "",
        f"Task {task.id}: {task.spec}",
        "",
        "Find and read the relevant files under piton/design/ with the tools, then record the change "
        "with the replace tool. Make the smallest change that does what the task says, and no other. "
        "If the task and the report below do not tell you what is wrong and where, record no edit and say "
        "what is missing: an edit made on a guess hides the real problem. Files under "
        "piton/verif/, such as the testbench and the monitors, cannot change. After you finish, the "
        "design is built and every gate workload simulated; you cannot run anything yourself. End with "
        "one line saying what you changed and why.",
    ]
    if spec.core == "pico" and spec.openpiton_tests:
        lines[4:5] = [lines[4], "OpenPiton's own PicoRV32 tests, one per instruction "
                      "(piton/verif/diag/assembly/riscv/pico), run after them and must pass too."]
    brief = generic_core.wrapper_brief(spec)
    if brief:
        lines += ["", brief]
    if context.strip():
        lines += ["", "What the earlier attempts in this run reported:", context.strip()]
    if inherited:
        lines += ["", "Edits from earlier tasks are already applied to: " + ", ".join(sorted(inherited))]
    if tests:
        lines += [
            "",
            "Directed tests an earlier task wrote for this change. After your change, the gate workloads and "
            "every one of these tests must pass. A test is an agent's work and can be wrong: if a test fails "
            "because of its own mistake, say so in your closing line.",
            directed.tests_report(tests),
        ]
    return "\n".join(lines)


def _rtl_session(
    node, spec: MaceSpec, task: Task, llm, tools, inherited: dict[str, str], run_id, iteration, context: str = "",
    tests: tuple[DirectedTest, ...] = (),
):
    """An rtl task's agent call, with an :class:`~mace.tools.RtlEditTool`
    when Ray is up. Returns the reply and the name of the staging file the
    tool records into ("" without a tool). The inherited edits are applied
    first, so the agent reads the design it will change."""
    tag = hashlib.sha1(f"{run_id}:{iteration}:{task.id}".encode()).hexdigest()[:8]
    staged = f"{tag}.json"
    tool = None
    if ray.is_initialized():
        if inherited:
            get(node.apply_edits.chia_remote(inherited))
        tool = RtlEditTool(
            f"rtl_{tag}", node.piton_root, os.path.join(node.piton_root, EDIT_STAGING_DIR, staged),
            task_options=node.task_options,
        )
    try:
        query = usage.prompt_retrying(
            llm, "task", rtl_prompt(spec, task, inherited, context, tests), (*tools, tool) if tool else tools
        )
    except Exception as e:
        if usage.is_rate_limit(e):
            raise  # not a failed repair: once the waits are used the run ends as an error, which the batch runs again
        logger.warning("task %s: rtl agent call failed: %s", task.id, e)
        query = QueryResult(result="", returncode=1, stderr=str(e), stream_result="")
    finally:
        if tool is not None:
            tool.stop()
    return query, (staged if tool is not None else "")


def open_nodes(piton_roots: tuple[str, ...]) -> list:
    """One ``OpenPitonWorkspaceNode`` per checkout in *piton_roots*, order
    preserved (matching *piton_roots*' own order, regardless of which
    finishes constructing first). A thin wrapper over the constructor --
    exists so a caller managing nodes' lifecycle itself across multiple
    :func:`integrate_parallel` calls against the same checkouts
    (mace.orchestrator.run_mace_loop, across its replan iterations) has one
    seam to call and monkeypatch, instead of reaching into chia_openpiton
    directly.

    Constructed concurrently, not sequentially: each one can block for up
    to its own ``pg_ready_timeout_s`` (120s) waiting on a real Ray
    placement group, independently of every other checkout's, so K
    checkouts should cost close to the slowest single one, not the sum of
    all of them. Not validated against a live multi-checkout Ray cluster
    in the environment this was written in (no cluster was available) --
    confirm on a real ``--piton-root-2`` run before fully trusting the
    speedup claim, though the underlying pattern (independent blocking I/O
    calls off the main thread) is a standard, low-risk one.

    If any one construction fails (e.g. a real placement-group-ready
    timeout on a contended cluster), every other checkout's already-
    successfully-constructed node is closed before the error propagates --
    a plain ``pool.map`` would instead discard those live nodes with
    nothing left holding a reference to close them, permanently leaking
    their placement groups.
    """
    if not piton_roots:
        return []
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(piton_roots)) as pool:
        futures = [
            pool.submit(OpenPitonWorkspaceNode, root, pg_ready_timeout_s=120) for root in piton_roots
        ]
        concurrent.futures.wait(futures)  # let every construction finish, success or failure
        errors = [f.exception() for f in futures if f.exception() is not None]
        if errors:
            close_nodes([f.result() for f in futures if f.exception() is None])
            raise errors[0]
        return [f.result() for f in futures]


def close_nodes(nodes: list) -> None:
    """Counterpart to :func:`open_nodes`.

    Attempts every node's own ``.close()`` even if an earlier one raises
    (a real Ray GCS RPC, not guaranteed never to fail) -- one node's
    failure must not abort cleanup of the rest and leak their placement
    groups too. Logs each failure rather than raising: this already runs
    from a ``finally`` block in mace.orchestrator.run_mace_loop, where
    raising here would itself abort the run before it can record its
    actual result.
    """
    for node in nodes:
        try:
            node.close()
        except Exception:
            logger.exception("close_nodes: failed to close %r -- its placement group may be leaked", node)


def topological_levels(tasks: tuple[Task, ...]) -> tuple[tuple[Task, ...], ...]:
    """*tasks* grouped into levels: level N depends only on levels < N.

    Tasks within one level have no dependency relationship to each other,
    so they may run in parallel; levels themselves must still run in order.
    Deterministic: within a level, relative order in *tasks* is preserved.

    Raises:
        ValueError: a duplicate task id, a dep id that isn't any task's id,
            or a dependency cycle.
    """
    by_id = {t.id: t for t in tasks}
    seen: set[str] = set()
    dupes: set[str] = set()
    for t in tasks:
        (dupes if t.id in seen else seen).add(t.id)
    if dupes:
        raise ValueError(f"duplicate task ids: {', '.join(sorted(dupes))}")
    for t in tasks:
        for d in t.deps:
            if d not in by_id:
                raise ValueError(f"task {t.id!r} depends on unknown task {d!r}")

    levels: list[tuple[Task, ...]] = []
    done: set[str] = set()
    remaining = list(tasks)
    while remaining:
        ready = [t for t in remaining if all(d in done for d in t.deps)]
        if not ready:
            stuck = ", ".join(t.id for t in remaining)
            raise ValueError(f"dependency cycle among tasks: {stuck}")
        levels.append(tuple(ready))
        done.update(t.id for t in ready)
        remaining = [t for t in remaining if t.id not in done]
    return tuple(levels)


def topological_order(tasks: tuple[Task, ...]) -> tuple[Task, ...]:
    """*tasks* flattened from :func:`topological_levels`, one after another."""
    return tuple(t for level in topological_levels(tasks) for t in level)


def integrate(
    piton_root: str, spec: MaceSpec, tasks: tuple[Task, ...], llm, tools=()
) -> tuple[StepResult, ...]:
    """Apply *tasks* to *piton_root*, one at a time, in dependency order.

    Each task is a full :func:`~mace.loop.run_mace_step` (edit, build, run,
    gate) against the same checkout. Stops at the first task that fails its
    gate -- nothing later in the order gets to build on a tree that just
    failed verification. Returns every :class:`~mace.spec.StepResult`
    produced up to and including that failure (or all of them, if every
    task passed).
    """
    results: list[StepResult] = []
    for task in topological_order(tasks):
        result = run_mace_step(piton_root, spec, task, llm, tools=tools)
        results.append(result)
        if not result.passed:
            break
    return tuple(results)


def integrate_parallel(
    piton_roots: tuple[str, ...],
    spec: MaceSpec,
    tasks: tuple[Task, ...],
    llm,
    tools=(),
    asm_diag_root: str | None = None,
    run_id: str | None = None,
    iteration: int = 0,
    on_task_progress=None,
    nodes: list | None = None,
    options: LoopOptions | None = None,
    deadline: float | None = None,
    rtl_context: str = "",
    base_edits: dict[str, str] | None = None,
) -> tuple[StepResult, ...]:
    """Apply *tasks* across *piton_roots* in parallel, one level at a time.

    *base_edits* (path -> full new content) are RTL edits every task builds
    with, under its own and its dependencies' edits; the loop passes the
    last edits that built when it carries them into a new iteration.

    Each level's tasks are dispatched round-robin, one per checkout, batched
    in groups of ``len(piton_roots)`` when a level has more tasks than
    checkouts available. Within a batch, each task's own prompt -> build ->
    run is pipelined independently of its batch-mates (see ``_run_batch``'s
    own docstring) -- batches genuinely overlap on the cluster, and so does
    each task's progression through its own stages, rather than one slow
    task in any stage holding every other task's next stage hostage.

    Stops at the first level containing any failed gate: nothing in a later
    level gets to build on a tree that just failed verification. Returns
    every StepResult produced up to and including that level (or all of
    them, if every task passed).

    ``asm_diag_root`` defaults to mace's own ``workloads/`` directory --
    see run_mace_step's docstring for why that's safe as a default even for
    an OpenPiton-native test name.

    ``run_id`` (with ``iteration``) tags every remote dispatch here with
    ``mace.replay.tag_for(run_id, iteration, task.id, phase)`` for
    ``phase`` in ``"prompt"``/``"build"``/``"run"`` -- the one place in this
    codebase these calls are structurally cacheable/replayable (see
    mace.replay's module docstring: a local call, which is all
    mace.loop.run_mace_step and mace.integrator.integrate ever make, can't
    be tagged at all). Omitting ``run_id`` (the default) dispatches
    untagged, exactly as before -- tagging alone does nothing without a
    caller that has also called mace.replay.enable_caching/enable_replay.

    ``on_task_progress``, if given, is called as ``on_task_progress(task_ids,
    stage)`` (``stage`` one of ``"prompting"``, ``"building"``, ``"running"``)
    right *before* each dispatch that can genuinely take a while --
    real-time in-flight feedback for a caller (chiefly ``mace.cli``) that
    would otherwise see nothing at all until a whole batch (a build/run can
    take minutes) or, worse, a whole iteration finishes. ``task_ids`` is
    normally a single task's id, called from whichever of that task's own
    threads reaches its next stage first -- pipelining means two batch-mates
    can genuinely be in different stages (or the same stage) at once, so
    calls are serialized against each other but not batched together. A
    ``unit_test`` task (run locally, not pipelined) is the one case that's
    always exactly one task anyway.

    ``nodes``, if given, are already-constructed ``OpenPitonWorkspaceNode``
    instances (one per checkout, matching *piton_roots*' order) to dispatch
    against directly -- this function then neither constructs nor closes
    them, leaving their lifecycle to the caller. This is for a caller
    running *multiple* calls against the same checkouts (mace.orchestrator.
    run_mace_loop, across its replan iterations): building nodes once
    outside that loop avoids paying a fresh Ray placement-group acquire/
    release cycle on every iteration for checkouts that never actually
    change. Omitted (the default, ``None``), this function builds and
    closes its own nodes from *piton_roots*, exactly as before -- the right
    default for a single call.

    ``options`` (:class:`~mace.spec.LoopOptions`) decide whether each task
    makes its own LLM call, whether a build may be reused, and whether a
    task passes on its build alone. ``deadline``, a ``time.monotonic()``
    value, caps every build's and run's timeout at the time left before it;
    a build or run that would start after it is not started, and its task
    fails with ``failure_reason="budget_exhausted"``.
    """
    options = options or LoopOptions()
    owns_nodes = nodes is None
    if owns_nodes:
        nodes = open_nodes(piton_roots)
    try:
        root_dir = str(WORKLOADS_DIR) if asm_diag_root is None else asm_diag_root
        results: list[StepResult] = []
        # Each passed task's RTL edits, its dependencies' included, for the
        # tasks in later levels that depend on it.
        applied: dict[str, dict[str, str]] = {BASE_EDITS: dict(base_edits)} if base_edits else {}
        # Each passed task's directed tests that ran, its dependencies' included.
        applied_tests: dict[str, tuple[DirectedTest, ...]] = {}
        for level in topological_levels(tasks):
            level_results = _run_level(
                nodes, spec, level, llm, tools, root_dir, run_id, iteration, on_task_progress,
                options, deadline, applied, rtl_context, applied_tests,
            )
            results.extend(level_results)
            if not all(r.passed for r in level_results):
                break
            applied.update({r.task.id: r.edits for r in level_results if r.edits})
            for r in level_results:
                carried = directed.carry_tests(r.task, r.tests, applied_tests)
                if carried:
                    applied_tests[r.task.id] = carried
        return tuple(results)
    finally:
        if owns_nodes:
            close_nodes(nodes)


def _run_level(
    nodes: list,
    spec: MaceSpec,
    level: tuple[Task, ...],
    llm,
    tools,
    asm_diag_root: str,
    run_id: str | None,
    iteration: int,
    on_task_progress=None,
    options: LoopOptions | None = None,
    deadline: float | None = None,
    applied: dict[str, dict[str, str]] | None = None,
    rtl_context: str = "",
    applied_tests: dict[str, tuple[DirectedTest, ...]] | None = None,
) -> list[StepResult]:
    """One level, batched to at most ``len(nodes)`` tasks in flight at once."""
    results: list[StepResult] = []
    tasks = list(level)
    while tasks:
        batch = tasks[: len(nodes)]
        tasks = tasks[len(nodes) :]
        results.extend(
            _run_batch(
                nodes[: len(batch)], spec, batch, llm, tools, asm_diag_root, run_id, iteration,
                on_task_progress, options, deadline, applied, rtl_context, applied_tests,
            )
        )
    return results


def _run_batch(
    nodes: list,
    spec: MaceSpec,
    batch: list[Task],
    llm,
    tools,
    asm_diag_root: str,
    run_id: str | None,
    iteration: int,
    on_task_progress=None,
    options: LoopOptions | None = None,
    deadline: float | None = None,
    applied: dict[str, dict[str, str]] | None = None,
    rtl_context: str = "",
    applied_tests: dict[str, tuple[DirectedTest, ...]] | None = None,
) -> list[StepResult]:
    """One (node, task) pair per entry.

    A config, workload, or rtl task builds with the RTL edits of the tasks
    it depends on (*applied*, see :func:`inherited_edits`). An rtl task's
    agent records its own edits with an :class:`~mace.tools.RtlEditTool`.
    The node applies all of them to the task's checkout before the build
    and reverts them after the task's runs, however the task ends; the
    build gets its own build_id through ``PitonConfig.source_edits``. An rtl
    task whose agent recorded no edit builds the design as it stands, and its
    result says so (``StepResult.edit_recorded``). Its agent call is made whether or not
    ``options.task_prompts`` is on, since that call is the edit, and its
    prompt carries *rtl_context*, what earlier attempts reported.

    Each task gets its own PitonConfig (mace.loop._config_for_task) rather
    than one shared for the whole batch, since a task's own CACHES: line
    (mace.agents.parse_cache_overrides) can give it a different cache
    geometry than its batch-mates -- e.g. one task deliberately building an
    undersized L1D to probe a gate workload, another building the mesh's
    normal default in the same level.

    A ``unit_test``-kind task is run locally instead, via
    mace.loop.run_mace_step against its slot's own checkout (scaffold,
    reconcile, build -- never run; see run_mace_step's own docstring) --
    exactly like mace.integrator.integrate's serial path, and never through
    the remote pipeline below. ``task.spec`` for a unit_test task is a bare
    RTL path, not an edit instruction, and _config_for_task builds the full
    manycore mesh spec.core describes, not the scaffolded single-module
    ``PitonConfig(sys=env_name)`` run_mace_step._run_unit_test_step builds
    -- dispatching it through the remote prompt/build/run calls below would
    silently build and run the wrong thing.

    A ``test``-kind task builds the design as it stands, asks its agent for
    directed tests, and runs them (see :mod:`mace.directed`). It passes
    whatever the tests' verdicts, even when none ran, so writing tests never
    blocks the tasks that depend on it. Its tests (*applied_tests*, by task id) are
    inherited like RTL edits: a task that depends on it runs them after its
    gate workloads and passes only if both pass, and an rtl task's agent is
    shown them.

    Each remote task's own prompt -> build -> run is pipelined on its own
    thread, independently of its batch-mates -- a fast task dispatches its
    build the moment its OWN prompt resolves, not once every task in the
    batch has (the previous shape: collect every prompt, THEN dispatch
    every build, THEN collect every build, THEN dispatch every run -- one
    slow task in any stage held every other task's next stage hostage). The
    batch is still bounded to len(nodes) tasks at a time (one checkout
    each), but within it, wall time now approaches the slowest single
    task's own pipeline, not the sum of each stage's slowest task.
    """
    options = options or LoopOptions()
    progress_lock = threading.Lock()

    def _progress(task_ids: tuple[str, ...], stage: str) -> None:
        # Serialized, not just called concurrently: on_task_progress is a
        # caller's callback (chiefly mace.cli's Rich console print) that
        # may not itself be safe to call from multiple threads at once, and
        # pipelining now means several tasks can genuinely enter a stage at
        # the same instant.
        if on_task_progress is not None and task_ids:
            with progress_lock:
                on_task_progress(task_ids, stage)

    results: list[StepResult | None] = [None] * len(batch)
    remote_indices = [i for i, task in enumerate(batch) if task.kind != "unit_test"]
    for i, (node, task) in enumerate(zip(nodes, batch)):
        if task.kind == "unit_test":
            _progress((task.id,), "building")
            results[i] = run_mace_step(node.piton_root, spec, task, llm, tools=tools)

    if not remote_indices:
        return results

    remote_batch = [batch[i] for i in remote_indices]
    remote_nodes = [nodes[i] for i in remote_indices]
    configs = [_config_for_task(spec, task) for task in remote_batch]

    def _tag(task_id: str, phase: str) -> str | None:
        return tag_for(run_id, iteration, task_id, phase) if run_id is not None else None

    def _run_one(node, config: PitonConfig, task: Task) -> StepResult:
        inherited = inherited_edits(task, applied or {})
        if task.kind == "test":
            return _test_task(node, config, task, inherited)
        inherited_dt = directed.merge_tests(task, applied_tests or {})
        rtl = task.kind == "rtl" and options.rtl_edits
        staged = ""
        query = QueryResult(result="", returncode=0, stderr="", stream_result="", success=True)
        if rtl:
            _progress((task.id,), "prompting")
            query, staged = _rtl_session(
                node, spec, task, llm, tools, inherited, run_id, iteration, rtl_context,
                **({"tests": inherited_dt} if inherited_dt else {}),
            )
        elif options.task_prompts:
            _progress((task.id,), "prompting")
            started = time.monotonic()
            try:
                query = get(
                    llm.prompt.chia_remote(llm, task.spec, list(tools), _chia_tag=_tag(task.id, "prompt"))
                )
                usage.note("task", query, time.monotonic() - started)
            except Exception as e:
                usage.note_failure("task", time.monotonic() - started)
                # The reply changes nothing that is built or run: the config
                # comes from the plan's task. So a failed call, such as a reply
                # cut off at the model's output limit, is logged and the task
                # still builds and runs.
                logger.warning("task %s: prompt failed, building without its reply: %s", task.id, e)
                query = QueryResult(result="", returncode=1, stderr=str(e), stream_result="")

        edits: dict[str, str] | None = None
        diff = ""
        if inherited or staged:
            applied_now = get(node.apply_edits.chia_remote(inherited, staged=staged))
            edits, diff = applied_now["edits"], applied_now["diff"]
        else:
            # Edits a killed task left applied would otherwise be built here.
            get(node.revert_edits.chia_remote())
        try:
            if edits:
                config = dataclasses.replace(config, source_edits=edits_digest(edits))
            result = _check(node, config, task, query, inherited_dt)
        finally:
            if edits is not None:
                get(node.revert_edits.chia_remote())
        if edits:
            result.edits, result.edits_diff = edits, diff
        # An rtl task whose agent recorded nothing new still builds and runs
        # the design as it stands, so a failure carries the real build error.
        result.edit_recorded = not rtl or (edits or {}) != inherited
        return result

    def _build(node, config: PitonConfig, task: Task) -> PitonBuildArtifact:
        """*task*'s build of *config*, unless the run's time budget ran out."""
        build_timeout = timeout_before(deadline, BUILD_TIMEOUT_S)
        if build_timeout == 0:
            return _not_built(config)
        _progress((task.id,), "building")
        return get(
            node.build.chia_remote(
                config,
                clean=not options.reuse_builds,
                timeout_seconds=build_timeout,
                _chia_tag=_tag(task.id, "build"),
            )
        )

    def _run_program(node, config: PitonConfig, task: Task, program: str, root: str | None = None) -> PitonRunResult:
        """One program on *task*'s build; *root* is where sims finds it
        (the gate workloads' directory unless a directed test's)."""
        run_timeout = timeout_before(deadline, RUN_TIMEOUT_S)
        if run_timeout == 0:
            return _not_run(program)
        _progress((task.id,), "running")
        # The first program keeps the tag it always had, so a replay of
        # an older run still finds its runs.
        phase = "run" if program == spec.workloads[0] else f"run:{program}"
        finish_mask, run_args = spec.run_options(program)
        return get(
            node.run.chia_remote(
                config,
                program,
                asm_diag_root=root or asm_diag_root,
                rtl_timeout=spec.rtl_timeout or RECOMMENDED_RTL_TIMEOUT,
                max_cycle=spec.max_cycle,
                finish_mask=finish_mask,
                extra_run_args=run_args,
                timeout_seconds=run_timeout,
                _chia_tag=_tag(task.id, phase),
            )
        )

    def _check(node, config: PitonConfig, task: Task, query, tests: tuple[DirectedTest, ...] = ()) -> StepResult:
        """*task*'s build and gate runs on *config*: the gate workloads, the
        coherence program on changed Ariane caches (:func:`~mace.workloads.
        gate_programs`), then any directed *tests* an earlier task wrote."""
        build = _build(node, config, task)

        if options.check == "build":
            return StepResult(task=task, query=query, build=build, run=None, passed=build.success)

        if not build.success:
            return StepResult(task=task, query=query, build=build, run=None, passed=False)

        programs, roots = gate_programs(spec, config), {p: str(WORKLOADS_DIR) for p in MACE_PROGRAMS}
        if tests:
            directory = directed.install_tests(node, directed.test_tag(run_id, iteration, task.id) + "i", tests)
            programs = (*programs, *(t.program for t in tests))
            roots.update({t.program: directory for t in tests})
        runs, passed = run_gate_programs(
            lambda program: _run_program(node, config, task, program, roots.get(program)), programs
        )
        boot = generic_core.boot_failures(spec, runs, config.num_tiles)
        return StepResult(
            task=task, query=query, build=build, run=runs[-1], passed=passed and not boot, runs=runs,
            boot_problems=boot,
        )

    def _test_task(node, config: PitonConfig, task: Task, inherited: dict[str, str]) -> StepResult:
        """A ``test`` task: the design as it stands, with the RTL edits of the
        tasks it depends on applied, then an agent's directed tests (see
        :mod:`mace.directed`), each run on it. The task passes whatever the
        verdicts, and even when no test ran; only a core with no test form
        fails it."""
        edits: dict[str, str] | None = None
        diff = ""
        if inherited:
            applied_now = get(node.apply_edits.chia_remote(inherited))
            edits, diff = applied_now["edits"], applied_now["diff"]
        else:
            get(node.revert_edits.chia_remote())
        try:
            if edits:
                config = dataclasses.replace(config, source_edits=edits_digest(edits))
            result = _write_tests(node, config, task)
        finally:
            if edits is not None:
                get(node.revert_edits.chia_remote())
        if edits:
            result.edits, result.edits_diff = edits, diff
        return result

    def _write_tests(node, config: PitonConfig, task: Task) -> StepResult:
        form = directed.test_form(spec.core)
        query = QueryResult(result="", returncode=0, stderr="", stream_result="", success=True)
        build = _build(node, config, task)
        if form is None:
            query = QueryResult(
                result="", returncode=1, stderr=f"directed tests are not available for {spec.core}", stream_result=""
            )
            return StepResult(task=task, query=query, build=build, run=None, passed=False)
        if options.check == "build":
            return StepResult(task=task, query=query, build=build, run=None, passed=build.success)
        if not build.success:
            # Nothing can run on a design that does not build; the task that
            # repairs the design builds it, and its gates then run.
            return StepResult(task=task, query=query, build=build, run=None, passed=True)

        tag = directed.test_tag(run_id, iteration, task.id)

        def session(attempt: int, directory: str, feedback: str) -> QueryResult:
            _progress((task.id,), "prompting")
            return directed.test_session(
                node, spec, task, llm, tools, form, directory, f"{tag}a{attempt}", rtl_context, feedback
            )

        tests, runs, reply = directed.run_test_attempts(
            spec, task, form, tag, node.piton_root,
            session=session,
            read=lambda directory: directed.read_tests(node, directory),
            run_program=lambda program, directory: _run_program(node, config, task, program, directory),
            explain=lambda run: directed.compile_log(node, run),
            out_of_time=lambda: timeout_before(deadline, 1) == 0,
            assembly_error=lambda run: directed.assembly_error(node, run),
        )
        # Best effort: a task that got no working test still passes, with its
        # attempts on record, so a failed test-writer never costs the run the
        # iteration its repair task needs.
        return StepResult(
            task=task, query=reply or query, build=build, run=runs[-1] if runs else None,
            passed=True, runs=runs, tests=tests,
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(remote_batch)) as pool:
        futures = [
            pool.submit(_run_one, node, config, task)
            for node, config, task in zip(remote_nodes, configs, remote_batch)
        ]
        for i, future in zip(remote_indices, futures):
            results[i] = future.result()

    return results
