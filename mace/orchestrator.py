"""mace.orchestrator -- the full loop: plan, execute, triage, replan, repeat.

Ties together every other piece: mace.planner (Requirement -> Planning),
mace.integrator (Task Decomposition -> Parallel Agent Execution -> RTL/
System Integration -> Verification), mace.triage (Failure Analysis), and
mace.metrics (recording), inside the Iteration loop the design's phase list
names. Lives above mace.planner in the dependency graph -- mace.planner
already imports mace.integrator (for topological_levels), so this had to be
a new module rather than living in either of those or in mace.loop.

Only the first failure in a failing level is triaged (see
mace.integrator.integrate_parallel's own docstring on why a failing level
can contain more than one result) -- the simplest version that still closes
the loop; triaging every simultaneous failure is future work if one turns
out to hide another.

Budget: max_iterations, max_wall_s, and max_usd are all enforced, checked
before each iteration starts (not mid-iteration -- there is no task-
cancellation machinery to interrupt one already in flight). The usd tally
covers every LLM call the run makes, planner, task, and triage alike: each
goes through mace.usage, and this loop records them in the llm_calls table,
one row per call. mace.llm.extract_cost_usd's docstring covers which
backends report a cost at all.
"""

from __future__ import annotations

import dataclasses
import logging
import os
import time

import ray
from chia.database.sqlite_node import SQLiteNode

from chia_openpiton.state_def import PitonConfig
from chia_openpiton.tools import PitonToolServer
from mace import carry, generic_core, usage
from mace.fast_path import collapse_single_design
from mace.integrator import close_nodes, integrate_parallel, open_nodes
from mace.llm import thinking_budget
from mace.metrics import (
    RunLabels,
    add_iteration_usd,
    error_status,
    finish_run,
    mark_all_recovered,
    record_failure,
    record_carry,
    record_fast_path,
    record_iteration,
    record_llm_calls,
    record_plan_check,
    record_post_mortem,
    record_probes,
    start_run,
)
from mace.narrowing import SKIPPED, Change, Narrowing, narrow
from mace.plan_check import (
    REQUIRED_DEFINE_ADDED,
    UNUSABLE_REPLY,
    add_required_defines,
    check_plan,
    define_index,
    format_rejection,
    format_unusable_reply,
    note_failed_config,
    objective_defines,
    strip_unknown_defines,
)
from mace.planner import PlanningError, plan
from mace.report import ReportError, generate_post_mortem
from mace.spec import LoopOptions, LoopResult, MaceSpec, StepResult, Task, Triage
from mace.triage import TriageError, failure_evidence, replan_feedback, triage
from mace.workloads import verify_checksums

logger = logging.getLogger(__name__)

# Statuses a post-mortem is worth generating for: the loop genuinely tried
# and ran real tasks but never reached "passed". Excluded on purpose:
# "passed" (nothing to explain), "checksum_mismatch" (an integrity problem,
# not a hardware-capability question), and "planning_failed" (no task
# history exists yet for a post-mortem to synthesize anything from).
_POST_MORTEM_STATUSES = frozenset(("failed", "budget_exceeded"))

# How many times one iteration sends a plan back to the planner. A plan still
# rejected after that runs as it stands, so the simulator stays the judge.
MAX_PLAN_REJECTIONS = 2


def _start_triage_tool_server(run_id: str, piton_root: str, failed: StepResult) -> PitonToolServer | None:
    """A read-only PitonToolServer pointed at *failed*'s own build and run,
    or None if it could not be started.

    Best-effort: this tool is a diagnostic aid for triage, not something
    the loop's own correctness depends on. A construction failure (e.g.
    ChiaTool's own port search exhausted on a crowded worker) must not
    abort the whole run on what is otherwise a recoverable condition --
    proceed without it, same as if Ray simply weren't initialized.
    """
    try:
        return PitonToolServer(
            f"triage-{run_id}", piton_root, PitonConfig(),
            expose=("grep", "collect", "compare_to_fixture", "symbol_check"),
            last_build=failed.build, last_run=failed.run,
        )
    except Exception:
        logger.exception(
            "run_mace_loop: failed to start the triage tool server -- continuing without it"
        )
        return None


def _plan_checked(
    db: SQLiteNode,
    run_id: str,
    iteration: int,
    spec: MaceSpec,
    llm,
    tools,
    feedback: str,
    options: LoopOptions,
    checkout: str | None,
    failed_configs: dict[tuple[str, ...], str],
    bad_changes: list[tuple[Change, ...]],
    unwritten_wrapper: str | None = None,
) -> tuple[Task, ...]:
    """The iteration's plan: one planner call, then :mod:`mace.plan_check`'s
    look at it before any build. *unwritten_wrapper* is the generic-tile
    wrapper that still holds its skeleton, if any.

    Defines no file of *checkout* mentions are removed, as they change
    nothing. A plan the loop cannot carry out goes back to the planner with
    the reasons, and so does a reply that holds no plan at all (a ``TASK:``
    line without its ``kind=`` field, or an empty reply), which would
    otherwise end the run. Both kinds of retry share one cap,
    :data:`MAX_PLAN_REJECTIONS` per iteration. When the cap is spent, a plan
    still rejected runs as it stands, and a reply with no plan raises
    :class:`~mace.planner.PlanningError`; a retry that gives no plan leaves
    the rejected plan it was asked to replace in force. Every look that
    rejected a plan, removed a define, or found a reply unusable is recorded.
    """
    retries = 0
    rejection = ""
    rejected_plan: tuple[Task, ...] | None = None
    rejected_problems: tuple = ()
    known = define_index(checkout) if checkout and options.plan_check else None
    path_exists = (lambda path: os.path.exists(os.path.join(checkout, path))) if checkout else None
    keep = objective_defines(spec.objective)
    while True:
        # The first call is the planner's plain call; a retry carries the note and its own phase.
        retry = {"rejection": rejection, "phase": "plan_retry"} if retries else {}
        try:
            with thinking_budget(options.planner_thinking):
                tasks = plan(spec, llm, tools=tools, feedback=feedback, rtl_edits=options.rtl_edits, **retry)
        except PlanningError as e:
            if not options.plan_check:
                raise
            if rejected_plan is not None:
                logger.warning("run %s: no usable plan after a rejection, running the rejected one: %s", run_id, e)
                record_plan_check(db, run_id, iteration, retries, "kept", rejected_problems, ())
                return rejected_plan
            if retries >= MAX_PLAN_REJECTIONS:
                raise
            logger.warning("run %s: the planner's reply held no plan, asking again: %s", run_id, e)
            record_plan_check(
                db, run_id, iteration, retries, "unusable", ((UNUSABLE_REPLY, "", str(e)[:400]),), (),
            )
            rejection = format_unusable_reply(str(e), options.rtl_edits)
            retries += 1
            continue
        if not options.plan_check:
            return tasks
        tasks, stripped = strip_unknown_defines(tasks, known, keep)
        # The objective's defines go on every task that builds, rtl tasks included.
        tasks, added = add_required_defines(tasks, keep)
        problems = check_plan(
            spec, tasks, rtl_edits=options.rtl_edits, path_exists=path_exists, failed_configs=failed_configs,
            bad_changes=bad_changes, unwritten_wrapper=unwritten_wrapper,
        )
        recorded = tuple((p.rule, p.task_id, p.reason) for p in problems) + tuple(
            (REQUIRED_DEFINE_ADDED, task_id, "added " + " ".join(defines)) for task_id, defines in added
        )
        rejected = bool(problems) and retries < MAX_PLAN_REJECTIONS
        if problems or stripped or retries or added:
            record_plan_check(db, run_id, iteration, retries, "rejected" if rejected else "accepted", recorded, stripped)
        if not rejected:
            return tasks
        rejected_plan, rejected_problems = tasks, recorded
        rejection = format_rejection(problems)
        retries += 1


def gate_passed(spec: MaceSpec, options: LoopOptions, result: StepResult) -> bool:
    """Whether *result*'s design ran every gate program to a pass in
    simulation (a ``test`` or ``unit_test`` task never does)."""
    if options.check != "sim" or not result.passed or result.task.kind in ("test", "unit_test"):
        return False
    passed = {run.test for run in result.runs if run.success}
    return all(program in passed for program in spec.workloads)


def _last_built_edits(results) -> StepResult | None:
    """The last of *results* whose build carried RTL edits and succeeded."""
    return next((r for r in reversed(results) if r.edits and r.build.success), None)


def _last_failed_edits(results) -> StepResult | None:
    """The last of *results* whose build carried RTL edits and failed."""
    return next((r for r in reversed(results) if r.edits and not r.build.success), None)


def _carry_failed_edits(
    db, run_id: str, iteration: int, result: StepResult, carried: dict[str, str],
    previous_errors: tuple[carry.BuildError, ...] | None,
) -> tuple[dict[str, str], str]:
    """Decide whether the edits of *result*, whose build failed, stay applied (see :mod:`mace.carry`), record the
    decision, and return the edits for the next iteration with the note the planner reads ("" when they drop)."""
    if carry.enabled():
        decision = carry.decide(result.edits, previous_errors, carry.parse_errors(result.build.errors))
    else:
        decision = carry.CarryDecision(False, "MACE_CARRY_FAILED_EDITS is 0", None, None)
    record_carry(db, run_id, iteration, result.task.id, decision, tuple(result.edits))
    logger.info(
        "run %s iteration %d: %s %d edited file(s) of task %s: %s", run_id, iteration,
        "carrying" if decision.carry else "dropping", len(result.edits), result.task.id, decision.reason,
    )
    if not decision.carry:
        return carried, ""
    files = ", ".join(sorted(result.edits))
    opening = f"Task {result.task.id}'s RTL edits fixed the build error at {decision.before}, and the build"
    if decision.before is None:
        opening = f"Task {result.task.id}'s RTL edits changed the build, which"
    return dict(result.edits), (
        f"{opening} now stops at {decision.after}. The edits stay applied to {files} for every task of the next "
        "plan. Fix the new error; do not redo them."
    )


def _rtl_context(feedback_history: list[str], last_evidence: str) -> str:
    """What an rtl task's agent is told earlier attempts reported: every
    failure's feedback, then the last failed task's own evidence (its build
    errors name the file and line to change)."""
    parts = list(feedback_history)
    if last_evidence:
        parts.append("The last failed task's own evidence:\n" + last_evidence[:3000])
    return "\n".join(parts)


def run_mace_loop(
    piton_roots: tuple[str, ...],
    spec: MaceSpec,
    llm,
    db: SQLiteNode,
    tools=(),
    on_iteration=None,
    on_task_progress=None,
    labels: RunLabels | None = None,
    options: LoopOptions | None = None,
    plan_hook=None,
) -> LoopResult:
    """Plan, execute, and -- if a task fails its gate -- triage and replan,
    until something passes or the spec's budget runs out.

    ``labels``, if given, are recorded with the run (see
    :class:`~mace.metrics.RunLabels`); the batch runner uses them to say
    which method, suite task, and repeat a run was.

    ``options`` (:class:`~mace.spec.LoopOptions`, the full loop by default)
    turn off one part of the loop for a baseline or an ablation. With
    ``triage="raw"``, a failure's raw evidence (see
    :func:`~mace.triage.failure_evidence`) goes to the next plan in place
    of a diagnosis; with ``triage="off"``, nothing does. Either way the
    failure is still recorded, with the diagnosis ``raw_evidence`` or
    ``not_triaged``. Every build and run also gets a timeout no longer than
    the time left in ``spec.budget.max_wall_s``.

    ``plan_hook(iteration, tasks)``, if given, returns the tasks each
    iteration actually runs in place of the planner's; a seeded fault uses
    it to break the first plan (see :mod:`mace.eval.faults`).

    Four fixed checks run inside the loop, each a ``LoopOptions`` field that
    is on by default. Each plan is cleaned and checked before any build
    (:mod:`mace.plan_check`) and, once the hook has run, a plan that builds
    one design becomes one task without the tasks' own LLM calls
    (:mod:`mace.fast_path`). A failed task is rebuilt with its changes from
    the defaults undone before it is triaged (:mod:`mace.narrowing`), and
    the re-plan's feedback carries the build's own report beside the
    diagnosis (:func:`mace.triage.replan_feedback`).

    ``on_task_progress``, if given, is passed straight through to
    :func:`~mace.integrator.integrate_parallel` -- see its own docstring.
    Real-time in-flight feedback (a batch's tasks entering prompting/
    building/running), unlike ``on_iteration`` below, which only fires once
    an entire iteration -- every level, every batch -- has already finished.

    ``on_iteration``, if given, is called as ``on_iteration(iteration,
    results)`` immediately after each iteration's results are recorded --
    before triage, before the loop decides whether to continue. This is the
    hook a caller (chiefly ``mace.cli``) uses for real incremental progress
    output (which task is building, which is verifying, the actual
    verification log) instead of the caller seeing nothing until the whole
    run finishes. Optional and side-effect-only: its return value is
    ignored, and an exception from it propagates (a broken progress printer
    should not be silently swallowed the way a broken triage response is).

    Each iteration: :func:`~mace.planner.plan` produces a task DAG (informed
    by every earlier iteration's triage in this run, if any), :func:`~mace.
    integrator.integrate_parallel` executes it, and the iteration is
    recorded via :mod:`mace.metrics`. If every task passed, the loop stops
    with ``status="passed"``. Otherwise the first failure is triaged
    (:func:`~mace.triage.triage`) and its diagnosis/fix are appended to the
    feedback carried into every subsequent :func:`~mace.planner.plan` call.

    If the run does eventually pass, every failure recorded earlier in it
    is marked recovered (see :func:`~mace.metrics.mark_all_recovered` for
    why this is coarser than per-task tracking, and why that's the right
    tradeoff here).

    An exception escaping any of this records the run as ``"error"`` before
    propagating, so a crashed run never stays ``"running"`` in the database.

    If the run instead ends with status ``"failed"`` or ``"budget_exceeded"``
    *and at least one iteration actually ran* (excludes, e.g., the wall-time
    budget already being exceeded before the first iteration even starts --
    nothing happened yet for a post-mortem to synthesize) -- one more LLM
    call synthesizes the whole run into a final verdict (see
    :func:`~mace.report.generate_post_mortem`): does the evidence look like a
    fixable configuration problem, or a genuine hardware/RTL limitation no
    amount of reconfiguration will fix. This is deliberately *not* generated
    for ``"checksum_mismatch"`` (an integrity problem, not a capability
    question) or ``"planning_failed"`` (no task history exists to
    synthesize). A post-mortem that fails to parse is dropped, not raised --
    the run's own status/iterations are the load-bearing result either way.

    Before any of that: the gate workloads' own integrity is checked first
    (:func:`~mace.workloads.verify_checksums`). They are the loop's pass/
    fail oracle, so a task that edited them (accidentally or otherwise)
    must not be trusted to grade its own work -- the run is recorded and
    stopped immediately with ``status="checksum_mismatch"``, before
    spending a single LLM call or touching any checkout.
    """
    run_id = start_run(db, spec, labels=labels)
    calls = usage.UsageLog()
    try:
        with usage.recording(calls):
            return _run_started_loop(
                run_id, piton_roots, spec, llm, db, tools, on_iteration, on_task_progress, calls,
                options or LoopOptions(), plan_hook,
            )
    except BaseException as error:
        _record_error(db, run_id, error)
        raise


def _record_error(db: SQLiteNode, run_id: str, error: BaseException | None = None) -> None:
    """Record *run_id* as ``"error"`` (``"rate_limited"`` for a backend's final rate-limit error, see
    :func:`~mace.metrics.error_status`), best-effort: a failure to write the status must not replace the
    exception that ended the run."""
    status = error_status(error) if error is not None else "error"
    try:
        finish_run(db, run_id, status)
    except Exception:
        logger.exception("run_mace_loop: could not record run %s as %r", run_id, status)


def _run_started_loop(
    run_id: str,
    piton_roots: tuple[str, ...],
    spec: MaceSpec,
    llm,
    db: SQLiteNode,
    tools,
    on_iteration,
    on_task_progress,
    calls: usage.UsageLog,
    options: LoopOptions,
    plan_hook=None,
) -> LoopResult:
    """run_mace_loop's body, from the checksum check to the final status
    write. Every exception it raises, including one from verify_checksums,
    the last tool_server.stop(), or the final status writes, reaches
    run_mace_loop's handler, which records the run as ``"error"``. Each LLM
    call lands in *calls*, and each iteration records the calls it made."""
    try:
        verify_checksums()
    except ValueError:
        finish_run(db, run_id, "checksum_mismatch")
        return LoopResult(run_id=run_id, status="checksum_mismatch", iterations=())
    checkout = piton_roots[0] if piton_roots and os.path.isdir(piton_roots[0]) else None
    unsupported = generic_core.unsupported_reasons(spec, checkout)
    if unsupported:
        finish_run(db, run_id, "unsupported_core")
        return LoopResult(run_id=run_id, status="unsupported_core", iterations=(), unsupported=unsupported)

    started = time.monotonic()
    feedback_history: list[str] = []
    iterations: list[tuple] = []
    diagnoses: list[tuple[str, Triage] | None] = []
    had_a_failure = False
    last_evidence = ""
    status = "budget_exceeded"
    # The build flags of every configuration that has failed in this run, for the plan check's repeat rule.
    failed_configs: dict[tuple[str, ...], str] = {}
    # Sets of changes narrowing showed break the design, for the plan check's known-bad-change rule.
    bad_changes: list[tuple[Change, ...]] = []
    required = objective_defines(spec.objective)
    # RTL edits the next iteration's tasks start from (options.carry_edits).
    carried: dict[str, str] = {}
    # The errors of the last iteration's first failed build (None when it built), what mace.carry compares to.
    previous_errors: tuple[carry.BuildError, ...] | None = None

    # Built on first use, inside the loop below (not here): a run that
    # fails at the planning stage before ever reaching integrate_parallel
    # must still touch no checkout, matching verify_checksums' own
    # before-any-checkout-or-LLM-call guarantee above. Built at most once,
    # then reused across every iteration and closed exactly once after the
    # loop -- iterations of the same run share the same, never-changing
    # piton_roots, so re-acquiring (and tearing down) a real Ray placement
    # group per checkout on every single replan iteration is pure waste.
    nodes: list | None = None
    # Read-only diagnostic tool over compare_to_fixture/symbol_check (see
    # chia_openpiton/tools.py) -- lets triage/report reach the same
    # fixture-diff/objdump evidence a human read by hand for the PicoRV32/
    # 2x2-mesh findings, instead of only via grep over text logs. Guarded
    # by ray.is_initialized() the same way mace.loop's own TestbenchEditTool
    # is: never constructed in a tier-0 test (which never calls ray.init()),
    # so `tools` stays exactly what was passed in there, unchanged.
    # A fresh one per triage, handed that failure at construction: its MCP
    # server answers from a snapshot taken when it starts, so pointing an
    # already-running one at a new failure would never reach the model.
    # The latest one outlives `nodes` on purpose -- generate_post_mortem
    # runs after nodes are already closed below, and still gets tool access
    # to the run's last failure.
    tool_server = None
    try:
        try:
            for iteration in range(spec.budget.max_iterations):
                if time.monotonic() - started > spec.budget.max_wall_s:
                    status = "budget_exceeded"
                    break
                if calls.total_usd() > spec.budget.max_usd:
                    status = "budget_exceeded"
                    break

                # Started before plan()'s own LLM round-trip, not just
                # integrate_parallel's: the recorded wall_s (and therefore the
                # execution_time_s the paper/README cite) must count real time
                # the same way baseline (b) (examples/baseline_one_shot_llm.py)
                # does -- that script's timer starts before its own LLM call
                # too. Starting this after plan() would silently exclude every
                # Planner call's latency, biasing the comparison in this loop's
                # favor.
                iter_started = time.monotonic()
                try:
                    tasks = _plan_checked(
                        db, run_id, iteration, spec, llm, tools, "\n".join(feedback_history), options, checkout,
                        failed_configs, bad_changes,
                        unwritten_wrapper=generic_core.unwritten_wrapper(spec, checkout, carried),
                    )
                except PlanningError as e:
                    logger.warning("run %s: %s", run_id, e)
                    # The planner's call still cost tokens, and its reply
                    # shows why no plan came of it.
                    record_llm_calls(db, run_id, iteration, calls.take())
                    status = "planning_failed"
                    break
                if plan_hook is not None:
                    tasks = plan_hook(iteration, tasks)
                iteration_options = options
                if options.fast_path:
                    # No plan's task calls change what is built; a plan of one design also becomes one task.
                    iteration_options = dataclasses.replace(options, task_prompts=False)
                    collapsed = collapse_single_design(spec, tasks)
                    if collapsed is not None:
                        tasks, dropped = collapsed
                        record_fast_path(db, run_id, iteration, tasks[0].id, dropped)

                if nodes is None:
                    generic_core.prepare_checkouts(spec, piton_roots)
                    nodes = open_nodes(piton_roots)
                results = integrate_parallel(
                    piton_roots, spec, tasks, llm, tools=tools, run_id=run_id, iteration=iteration,
                    on_task_progress=on_task_progress, nodes=nodes, options=iteration_options,
                    deadline=started + spec.budget.max_wall_s,
                    rtl_context=_rtl_context(feedback_history, last_evidence),
                    base_edits=carried,
                )
                iter_wall_s = time.monotonic() - iter_started
                iter_calls = calls.take()
                iterations.append(results)
                diagnoses.append(None)  # overwritten below if this level gets triaged
                record_iteration(
                    db, run_id, iteration, results, iter_wall_s, usd=sum(c.usd for c in iter_calls)
                )
                record_llm_calls(db, run_id, iteration, iter_calls)
                if on_iteration is not None:
                    on_iteration(iteration, results)
                for r in results:
                    note_failed_config(failed_configs, r, iteration)

                if results and all(r.passed for r in results):
                    status = "passed"
                    break
                if options.gate_pass_ends_run and any(gate_passed(spec, options, r) for r in results):
                    status = "passed"
                    break
                built = _last_built_edits(results) if options.carry_edits else None
                if built is not None:
                    record_carry(
                        db, run_id, iteration, built.task.id,
                        carry.CarryDecision(True, "the build succeeded", None, None), tuple(built.edits),
                    )
                    if built.edits != carried:
                        carried = dict(built.edits)
                        feedback_history.append(
                            f"Task {built.task.id}'s RTL edits built, so they stay applied for every task of the next "
                            f"plan: {', '.join(sorted(carried))}. Change them with an rtl task; do not start over."
                        )
                elif options.carry_edits and (unbuilt := _last_failed_edits(results)) is not None:
                    carried, note = _carry_failed_edits(
                        db, run_id, iteration, unbuilt, carried, previous_errors
                    )
                    if note:
                        feedback_history.append(note)

                failed = next((r for r in results if not r.passed), None)
                if failed is None:
                    # integrate_parallel returned nothing to run at all -- no
                    # task DAG produced any work, so there's nothing to triage
                    # either.
                    status = "failed"
                    break

                had_a_failure = True
                last_evidence = failure_evidence(failed)
                previous_errors = None if failed.build.success else carry.parse_errors(failed.build.errors)
                if options.triage == "llm":
                    narrowed = Narrowing(SKIPPED)
                    if options.narrowing and nodes:
                        narrowed = narrow(
                            spec, failed, required,
                            lambda probe_tasks, _iteration=iteration: integrate_parallel(
                                piton_roots, spec, probe_tasks, llm, tools=tools, run_id=run_id, iteration=_iteration,
                                on_task_progress=on_task_progress, nodes=nodes,
                                options=dataclasses.replace(options, task_prompts=False, rtl_edits=False),
                                deadline=started + spec.budget.max_wall_s,
                            ),
                            len(nodes),
                            lambda: started + spec.budget.max_wall_s - time.monotonic(),
                        )
                        record_probes(db, run_id, iteration, failed.task.id, narrowed)
                        for probe in narrowed.probes:
                            if probe.ran:
                                note_failed_config(failed_configs, probe.result, iteration)
                        if narrowed.definitive:
                            bad_changes.extend(narrowed.culprits)
                    if narrowed.definitive:
                        # The probes name what to leave out; an LLM's reading of the same failure could only
                        # disagree (it once advised editing manycore_top.v).
                        diagnosis = Triage(diagnosis="config_change", fix=narrowed.fix())
                    else:
                        triage_tools = tools
                        if ray.is_initialized():
                            if tool_server is not None:
                                tool_server.stop()
                            tool_server = _start_triage_tool_server(run_id, piton_roots[0], failed)
                            if tool_server is not None:
                                triage_tools = (*tools, tool_server)
                        try:
                            diagnosis = triage(
                                failed, llm, tools=triage_tools, objective=spec.objective,
                                rtl_edits=options.rtl_edits, narrowing=narrowed.summary(),
                            )
                        except TriageError:
                            diagnosis = Triage(diagnosis="unknown", fix="retry with more context")
                    feedback = replan_feedback(
                        failed, diagnosis, options.raw_evidence, narrowed.summary(), probed=narrowed.definitive
                    )
                elif options.triage == "raw":
                    diagnosis = Triage(diagnosis="raw_evidence", fix="")
                    verdict = failed.run.verdict if failed.run is not None else None
                    feedback = (
                        f"Task {failed.task.id} ({failed.task.spec}) failed "
                        f"(build succeeded: {failed.build.success}, run verdict: {verdict}). "
                        f"What the build and simulation reported:\n{failure_evidence(failed)}"
                    )
                else:
                    diagnosis = Triage(diagnosis="not_triaged", fix="")
                    feedback = ""
                diagnoses[-1] = (failed.task.id, diagnosis)
                record_failure(db, run_id, iteration, failed.task.id, diagnosis.diagnosis, diagnosis.fix)
                triage_calls = calls.take()
                if triage_calls:
                    add_iteration_usd(db, run_id, iteration, sum(c.usd for c in triage_calls))
                    record_llm_calls(db, run_id, iteration, triage_calls)
                if feedback:
                    feedback_history.append(feedback)
        finally:
            if nodes is not None:
                close_nodes(nodes)

        post_mortem = None
        if options.post_mortem and status in _POST_MORTEM_STATUSES and iterations:
            report_tools = (*tools, tool_server) if tool_server is not None else tools
            try:
                post_mortem = generate_post_mortem(
                    spec, tuple(iterations), tuple(diagnoses), status, llm, tools=report_tools
                )
                record_post_mortem(db, run_id, post_mortem)
            except ReportError:
                pass  # fail-open, matching triage's own posture
            record_llm_calls(db, run_id, None, calls.take())
    finally:
        if tool_server is not None:
            tool_server.stop()

    if status == "passed" and had_a_failure:
        mark_all_recovered(db, run_id)
    finish_run(db, run_id, status)
    return LoopResult(
        run_id=run_id, status=status, iterations=tuple(iterations), post_mortem=post_mortem
    )
