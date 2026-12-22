"""mace.eval.runner -- run every method on every suite task, and record it.

A job is one (task, method, repeat). :func:`plan_jobs` expands a suite into
jobs and shuffles them, so a slow hour on the LLM service does not land on
one method. :func:`run_batch` runs each job that has no finished run in the
database yet, so a batch stopped midway resumes where it left off. Before
each job it empties MACE's build directories on every checkout, so every
run starts from an empty build cache; builds are reused only inside a run.
RTL-parameter searches are the exception: they keep the cache, since a
design's finish time does not depend on whether its build was reused.

Every method records its run in the same database, labelled with
:class:`mace.metrics.RunLabels` (method, suite task, repeat) and with the
environment in ``meta``: MACE's commit, each checkout's source
fingerprint, the Verilator version, the model, and the host.
"""

from __future__ import annotations

import dataclasses
import logging
import os
import random
import shutil
import socket
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from chia.database.sqlite_node import SQLiteNode

from chia_openpiton.openpiton_workspace import OpenPitonWorkspaceNode
from mace.baselines.expert import run_expert
from mace.baselines.one_shot import run_one_shot
from mace.baselines.retry_agent import run_retry_agent
from mace.codesign.area import area_notes, design_area
from mace.codesign.run import run_codesign
from mace.codesign.rtlsearch import RtlProposer, run_rtlsearch
from mace.codesign.search import BayesianSearch, GridSearch, LLMProposer, RandomSearch
from mace import carry, directed
from mace.eval.directed import check_tests, compose, keep_defines, run_testgen, test_first
from mace.eval.faults import FAULTS, first_design_breaker, first_plan_breaker
from mace.eval.source_faults import faulted, restore
from mace.eval.suite import SuiteTask
from mace.loop import run_gate_programs
from mace.metrics import RunLabels, error_status, finish_run, record_resimulation
from mace.orchestrator import run_mace_loop
from mace.spec import LoopOptions, LoopResult, MaceSpec
from mace.workloads import RECOMMENDED_RTL_TIMEOUT, WORKLOADS_DIR, gate_programs

logger = logging.getLogger(__name__)

METHODS: dict[str, str] = {
    "mace": "The full loop.",
    "one_shot": "B1: the planner's first plan, run once. Also the no-re-plan ablation.",
    "retry_agent": "B2: one agent, one design per attempt, raw errors, one checkout.",
    "expert": "B0: the known passing configuration, built and checked once, with no LLM.",
    "no_triage": "A1: the re-plan gets raw evidence in place of a diagnosis.",
    "one_checkout": "A2: the full loop on one checkout.",
    "build_check": "A3: a task passes on its build; accepted designs are simulated afterwards.",
    "no_reuse": "A5: every task rebuilds, even a configuration already built.",
    "mace_rtl": "The loop with rtl tasks: its agents may also edit the design's RTL.",
    "retry_agent_rtl": "B2 with rtl designs: the retry agent may also edit the design's RTL.",
    "one_shot_rtl": "B1 with rtl tasks: the planner's first plan, run once, may also edit the design's RTL.",
    "codesign_mace": "C0: MACE's LLM proposer picks each round's designs.",
    "codesign_random": "C1: uniform random designs, seeded by the repeat.",
    "codesign_grid": "C2: the task's fixed grid, in order.",
    "codesign_bayes": "C3: Optuna's TPE sampler, seeded by the repeat.",
}

CODESIGN_METHODS = frozenset(m for m in METHODS if m.startswith("codesign_"))

# One method per seeded fault (see mace.eval.faults): the full loop with its
# first plan broken. Only asked-for methods run, so an unverified fault runs
# only when a batch names it.
SEEDED_PREFIX = "seeded_"
for _name, _fault in FAULTS.items():
    METHODS[f"{SEEDED_PREFIX}{_name}"] = f"RQ3: the loop with its first plan broken. {_fault.description}"

# The same faults seeded into the retry agent's first design, on one
# checkout, for the head-to-head with the loop's seeded runs.
SEEDED_RETRY_PREFIX = "seeded_retry_"
SEEDED_RETRY_METHODS = frozenset(f"{SEEDED_RETRY_PREFIX}{name}" for name in FAULTS)
for _name, _fault in FAULTS.items():
    METHODS[f"{SEEDED_RETRY_PREFIX}{_name}"] = f"B2 with its first design broken. {_fault.description}"

# One more per fault, with no LLM: the expert configuration with the fault
# applied. The fault is verified on a task when this run fails.
FAULTCHECK_PREFIX = "faultcheck_"
FAULTCHECK_METHODS = frozenset(f"{FAULTCHECK_PREFIX}{name}" for name in FAULTS)
for _name in FAULTS:
    METHODS[f"{FAULTCHECK_PREFIX}{_name}"] = f"The expert configuration with {_name} applied; it should fail."

# ---- session A (a stronger loop) -----------------------------------------------------------------------
# The four fixed checks of mace.orchestrator and gate_pass_ends_run are LoopOptions fields, on by default. Each
# ablation is the full loop with one of them off: no_<part> on the bring-up tasks, and seeded_no_<part>_<fault> with
# a seeded fault's first plan broken. Runs of these methods record the part in meta["ablation"]. carry_edits is left
# out: it acts only on RTL edits, which the bring-up tasks do not make.
A_PARTS = ("plan_check", "raw_evidence", "narrowing", "fast_path", "gate_pass_ends_run")
A_PREFIX = "no_"
A_SEEDED_PREFIX = "seeded_no_"
for _part in A_PARTS:
    METHODS[f"{A_PREFIX}{_part}"] = f"A: the full loop with {_part} off."
    for _name, _fault in FAULTS.items():
        METHODS[f"{A_SEEDED_PREFIX}{_part}_{_name}"] = f"RQ3 ablation: seeded_{_name} with {_part} off."


def a_ablation(method: str) -> tuple[str, str | None] | None:
    """(part, fault name or None) when *method* is one of session A's ablations, else None."""
    if method.startswith(A_SEEDED_PREFIX):
        rest = method[len(A_SEEDED_PREFIX):]
        for part in A_PARTS:
            if rest.startswith(part + "_") and rest[len(part) + 1:] in FAULTS:
                return part, rest[len(part) + 1:]
    elif method.startswith(A_PREFIX) and method[len(A_PREFIX):] in A_PARTS:
        return method[len(A_PREFIX):], None
    return None


def a_options(options: LoopOptions, method: str) -> LoopOptions:
    """*options* with the part that session A's ablation *method* turns off set to False."""
    ablation = a_ablation(method)
    return dataclasses.replace(options, **{ablation[0]: False}) if ablation else options


# Methods with no randomness run once per task unless asked otherwise.
ONCE_METHODS = frozenset(("expert", "codesign_grid")) | FAULTCHECK_METHODS

# Methods that never call an LLM: a batch of only these needs no backend.
NO_LLM_METHODS = frozenset(("expert", "codesign_random", "codesign_grid", "codesign_bayes")) | FAULTCHECK_METHODS

# --- session B: directed tests (docs/06_mace_evaluation/directed_tests.md) ---
# These methods run only on tasks with a source fault. A method in
# CLEAN_METHODS runs on the design without that fault.
EXPERT_CLEAN = "expert_clean"
TESTGEN = "testgen"
MACE_RTL_TEST = "mace_rtl_test"
MACE_RTL_DEFS = "mace_rtl_defs"
METHODS[EXPERT_CLEAN] = "The expert configuration on the design without the task's source fault; it should pass."
METHODS[TESTGEN] = "Detection: an agent writes directed tests for the planted bug; the mutation check judges them."
METHODS[MACE_RTL_DEFS] = "mace_rtl with the task's required RTL defines added to every task: the control of mace_rtl_test."
METHODS[MACE_RTL_TEST] = (
    "mace_rtl_defs with a test task before each rtl task; the mutation check judges the tests."
)
SESSION_B_METHODS = frozenset((EXPERT_CLEAN, TESTGEN, MACE_RTL_DEFS, MACE_RTL_TEST))
CLEAN_METHODS = frozenset((EXPERT_CLEAN,))
ONCE_METHODS = ONCE_METHODS | frozenset((EXPERT_CLEAN,))
NO_LLM_METHODS = NO_LLM_METHODS | frozenset((EXPERT_CLEAN,))
# --- end session B ---

# --- session C: RTL-parameter searches (mace.codesign.rtlsearch) --------------
# They run on tasks with an rtlparam block, on one checkout, and keep the build
# cache between jobs: a design's finish time does not depend on whether its
# build was reused, and the default design is built once for every search.
RTLPARAM_METHODS = frozenset(
    ("rtlparam_default", "rtlparam_sweep", "rtlparam_trades", "rtlparam_mace", "rtlparam_bayes")
)
METHODS.update(
    {
        "rtlparam_default": "RP0: the default design only: its finish time and per-hart cycles, with no LLM.",
        "rtlparam_sweep": "RP1: the default design, then each parameter alone at each other value, with no LLM.",
        "rtlparam_mace": "RP2: MACE's LLM proposer reads the per-hart cycles and picks each design.",
        "rtlparam_bayes": "RP3: Optuna's TPE sampler over the same parameters, seeded by the repeat.",
        "rtlparam_trades": "RP4: the default design, then the in-budget trade designs the task lists, with no LLM.",
    }
)
ONCE_METHODS = ONCE_METHODS | frozenset(("rtlparam_default", "rtlparam_sweep", "rtlparam_trades"))
NO_LLM_METHODS = NO_LLM_METHODS | (RTLPARAM_METHODS - {"rtlparam_mace"})
# --- end session C -------------------------------------------------------------


def _fault_of(method: str):
    """The fault a ``seeded_`` or ``faultcheck_`` method applies, or ``None``."""
    ablation = a_ablation(method)  # session A: seeded_no_<part>_<fault> also starts with seeded_
    if ablation is not None and ablation[1] is not None:
        return FAULTS[ablation[1]]
    # seeded_retry_ first: its names also start with seeded_.
    for prefix in (SEEDED_RETRY_PREFIX, SEEDED_PREFIX, FAULTCHECK_PREFIX):
        if method.startswith(prefix):
            return FAULTS[method[len(prefix):]]
    return None


def applies(method: str, task: SuiteTask) -> bool:
    """Co-design methods run on co-design tasks, RTL-parameter methods on
    tasks with an rtlparam block, the others on bring-up tasks; a fault's
    methods run only on tasks it breaks (see
    :meth:`mace.eval.faults.Fault.applies_to`)."""
    if method in SESSION_B_METHODS:  # session B
        return task.kind == "bringup" and bool(task.source_fault)
    fault = _fault_of(method)
    if fault is not None:
        return task.kind == "bringup" and fault.applies_to(task.core, task.mesh)
    if method in RTLPARAM_METHODS or task.kind == "rtlparam":  # session C
        if method == "rtlparam_trades":  # it needs designs to simulate
            return task.kind == "rtlparam" and bool(task.rtlparam.trades)
        return method in RTLPARAM_METHODS and task.kind == "rtlparam"
    return (method in CODESIGN_METHODS) == (task.kind == "codesign")

# A run in one of these states counts as done; a run left "running" by a
# killed process, or ended "error" by an exception, runs again.
FINISHED = frozenset(
    ("passed", "failed", "planning_failed", "budget_exceeded", "checksum_mismatch", "unsupported_core")
)

BUILD_ID_PREFIX = "mace_"


@dataclass(frozen=True)
class Job:
    task: SuiteTask
    method: str
    repeat: int

    @property
    def key(self) -> tuple[str, str, int]:
        return (self.task.id, self.method, self.repeat)


@dataclass
class RunEnv:
    """What every job in a batch shares."""

    piton_roots: tuple[str, ...]
    llm: object
    db: SQLiteNode
    meta: dict = field(default_factory=dict)
    task_prompts: bool = True
    clear_cache: bool = True


def plan_jobs(
    tasks: tuple[SuiteTask, ...],
    methods: tuple[str, ...],
    repeats: int,
    once_repeats: int = 1,
    seed: int = 0,
) -> list[Job]:
    """Every (task, method, repeat), shuffled with *seed*.

    Methods in :data:`ONCE_METHODS` get *once_repeats* repeats, the others
    *repeats*. A method runs only on the tasks it :func:`applies` to.
    """
    unknown = [m for m in methods if m not in METHODS]
    if unknown:
        raise ValueError(f"unknown methods {unknown}; known: {sorted(METHODS)}")
    jobs = [
        Job(task, method, repeat)
        for task in tasks
        for method in methods
        if applies(method, task)
        for repeat in range(once_repeats if method in ONCE_METHODS else repeats)
    ]
    random.Random(seed).shuffle(jobs)
    return jobs


def finished_keys(db) -> set[tuple[str, str, int]]:
    """(task, method, repeat) of every finished run in *db*."""
    rows = db.query(
        "SELECT task, method, repeat, status FROM runs WHERE task IS NOT NULL AND repeat IS NOT NULL",
        (),
    )
    return {(r["task"], r["method"], r["repeat"]) for r in rows if r["status"] in FINISHED}


def clear_build_cache(piton_root: str) -> int:
    """Remove every MACE model directory under *piton_root*; returns how many.

    Only directories named with MACE's build-id prefix go, so models built
    by hand or by other tools in the same checkout stay.
    """
    build_dir = Path(piton_root) / "build" / "manycore"
    if not build_dir.is_dir():
        return 0
    removed = 0
    for entry in build_dir.iterdir():
        if entry.is_dir() and entry.name.startswith(BUILD_ID_PREFIX):
            shutil.rmtree(entry)
            removed += 1
    return removed


def environment_meta(piton_roots: tuple[str, ...], backend: str | None, model: str | None) -> dict:
    """The environment every run of a batch records.

    A probe that fails records its error in place of a value, so a batch
    never stops for want of a label.
    """
    repo = Path(__file__).resolve().parents[2]
    meta: dict = {
        "backend": backend,
        "model": model,
        "host": socket.gethostname(),
        "makeflags": os.environ.get("MAKEFLAGS", ""),
        "carry_failed_edits": carry.enabled(),
    }
    meta["mace_commit"] = _probe(lambda: _git(repo, "rev-parse", "HEAD"))
    meta["mace_dirty"] = _probe(lambda: bool(_git(repo, "status", "--porcelain", "--untracked-files=no")))
    checkouts = {}
    for root in piton_roots:
        version = _probe(lambda: OpenPitonWorkspaceNode.verilator_version_text(root))
        checkouts[root] = {
            "verilator": version.splitlines()[0] if isinstance(version, str) and version else version,
            "fingerprint": _probe(lambda: OpenPitonWorkspaceNode.source_fingerprint(root, version)),
        }
    meta["checkouts"] = checkouts
    return meta


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True, timeout=60
    ).stdout.strip()


def _probe(fn):
    try:
        return fn()
    except Exception as e:  # noqa: BLE001 -- a label must never stop a batch
        return f"error: {e}"


def run_job(job: Job, env: RunEnv):
    """Run *job* on an empty build cache, and record it. A task with a
    ``source_fault`` runs on checkouts that carry the fault, restored after.
    Any other job first restores a fault or RTL edits a killed job left, so
    it never builds them. A session B clean method runs on the design
    without the fault."""
    if job.task.source_fault and job.method not in CLEAN_METHODS:
        with faulted(env.piton_roots, job.task.source_fault):
            return _run_job(job, env)
    for root in env.piton_roots:
        restore(root)
    return _run_job(job, env)


def _run_job(job: Job, env: RunEnv):
    one_root = (
        job.method in ("one_checkout", "retry_agent", "retry_agent_rtl", "expert", EXPERT_CLEAN, TESTGEN)
        or job.method in FAULTCHECK_METHODS
        or job.method in SEEDED_RETRY_METHODS
        or job.method in RTLPARAM_METHODS  # session C
    )
    roots = env.piton_roots[:1] if one_root else env.piton_roots
    labels = RunLabels(
        method=job.method,
        task=job.task.id,
        repeat=job.repeat,
        meta={**env.meta, "piton_roots": list(roots), "task_prompts": env.task_prompts,
              **({"source_fault": [e.path for e in job.task.source_fault]}
                 if job.task.source_fault and job.method not in CLEAN_METHODS else {})},
    )
    if env.clear_cache and job.method not in RTLPARAM_METHODS:
        for root in env.piton_roots:
            clear_build_cache(root)
            directed.clear_tests(root)  # session B
    spec = job.task.spec()
    if job.method in CODESIGN_METHODS:
        return _run_codesign_job(job, env, roots, spec, labels)
    ablation = a_ablation(job.method)
    if ablation is not None:
        labels = dataclasses.replace(labels, meta={**labels.meta, "ablation": ablation[0]})
    if job.method in RTLPARAM_METHODS:  # session C
        return _run_rtlparam_job(job, env, roots, spec, labels)
    fault = _fault_of(job.method)
    if fault is not None:
        labels = dataclasses.replace(labels, meta={**labels.meta, "fault": fault.name})
        if job.method in FAULTCHECK_METHODS:
            return run_expert(roots, spec, fault.break_task(job.task.expert_task()), env.db, labels=labels)
        if job.method in SEEDED_RETRY_METHODS:
            return run_retry_agent(
                roots[0], spec, env.llm, env.db, labels=labels, design_hook=first_design_breaker(fault)
            )
        return run_mace_loop(
            roots, spec, env.llm, env.db, labels=labels,
            options=a_options(LoopOptions(task_prompts=env.task_prompts), job.method),
            plan_hook=first_plan_breaker(fault),
        )
    options = a_options(LoopOptions(task_prompts=env.task_prompts), job.method)
    method = job.method
    if method == "mace" or method == "one_checkout" or ablation is not None:
        return run_mace_loop(roots, spec, env.llm, env.db, labels=labels, options=options)
    if method in ("one_shot", "one_shot_rtl"):
        return run_one_shot(
            roots, spec, env.llm, env.db, labels=labels, task_prompts=env.task_prompts,
            rtl_edits=method == "one_shot_rtl",
        )
    if method == "retry_agent":
        return run_retry_agent(roots[0], spec, env.llm, env.db, labels=labels)
    if method == "expert" or method == EXPERT_CLEAN:
        return run_expert(roots, spec, job.task.expert_task(), env.db, labels=labels)
    if method == "no_triage":
        return run_mace_loop(
            roots, spec, env.llm, env.db, labels=labels, options=dataclasses.replace(options, triage="raw")
        )
    if method == "no_reuse":
        return run_mace_loop(
            roots, spec, env.llm, env.db, labels=labels,
            options=dataclasses.replace(options, reuse_builds=False),
        )
    if method == "mace_rtl":
        return run_mace_loop(
            roots, spec, env.llm, env.db, labels=labels, options=dataclasses.replace(options, rtl_edits=True)
        )
    if method == "retry_agent_rtl":
        return run_retry_agent(roots[0], spec, env.llm, env.db, labels=labels, rtl_edits=True)
    if method == TESTGEN:  # session B
        return run_testgen(roots, spec, job.task.expert_task(), env.llm, env.db, labels=labels)
    if method == MACE_RTL_DEFS:  # session B
        return run_mace_loop(
            roots, spec, env.llm, env.db, labels=labels, options=dataclasses.replace(options, rtl_edits=True),
            plan_hook=keep_defines(job.task.expert_task().config_rtl or ()),
        )
    if method == MACE_RTL_TEST:  # session B
        result = run_mace_loop(
            roots, spec, env.llm, env.db, labels=labels, options=dataclasses.replace(options, rtl_edits=True),
            plan_hook=compose(keep_defines(job.task.expert_task().config_rtl or ()), test_first()),
        )
        try:
            check_tests(roots, spec, job.task.expert_task(), env.db, result.run_id)
        except BaseException:
            # The loop already finished the run, so without this a run whose tests were never judged
            # counts as done and no later pass runs it again.
            finish_run(env.db, result.run_id, "error")
            raise
        return result
    if method == "build_check":
        result = run_mace_loop(
            roots, spec, env.llm, env.db, labels=labels, options=dataclasses.replace(options, check="build")
        )
        resimulate_accepted(env.db, result, spec)
        return result
    raise ValueError(f"unknown method {method!r}")


def area_budget_um2(task: SuiteTask) -> float | None:
    """The co-design task's area budget: its ratio times the default
    caches' area on the task's mesh, from the same area model the search
    scores designs with."""
    ratio = task.codesign.area_budget_ratio
    if ratio is None:
        return None
    tiles = task.mesh[0] * task.mesh[1]
    return ratio * design_area(task.codesign.default_design(), tiles).area_um2


def _run_codesign_job(job: Job, env: RunEnv, roots, spec: MaceSpec, labels: RunLabels):
    config = job.task.codesign
    budget = area_budget_um2(job.task)
    seed = job.repeat
    if job.method == "codesign_mace":
        tiles = job.task.mesh[0] * job.task.mesh[1]
        strategy, seed = LLMProposer(env.llm, spec, config.space, budget, area_notes(config.space, tiles)), None
    elif job.method == "codesign_random":
        strategy = RandomSearch(config.space, seed=seed)
    elif job.method == "codesign_grid":
        strategy, seed = GridSearch(config.grid_designs()), None
    else:
        strategy = BayesianSearch(config.space, seed=seed)
    labels = dataclasses.replace(labels, seed=seed, meta={**labels.meta, "area_budget_um2": budget})
    return run_codesign(
        roots, spec, strategy, env.db, simulations=config.simulations, batch=config.batch,
        area_budget_um2=budget, labels=labels,
    )


# --- session C: RTL-parameter searches ----------------------------------------


def _run_rtlparam_job(job: Job, env: RunEnv, roots, spec: MaceSpec, labels: RunLabels):
    config = job.task.rtlparam
    space = config.space
    default = space.default()
    seed, simulations, budget = job.repeat, config.simulations, config.storage_budget_bits()
    if job.method == "rtlparam_default":
        strategy, seed, simulations, budget = GridSearch([default]), None, 1, None
    elif job.method == "rtlparam_sweep":
        designs = space.one_at_a_time()
        strategy, seed, simulations, budget = GridSearch(designs), None, len(designs), None
    elif job.method == "rtlparam_trades":
        # The task's budget stays on, so a trade over it is rejected and recorded, not simulated.
        designs = [default, *config.trades]
        strategy, seed, simulations = GridSearch(designs), None, len(designs)
    elif job.method == "rtlparam_mace":
        strategy, seed = RtlProposer(env.llm, spec, space, budget, finish=config.finish), None
    elif job.method == "rtlparam_bayes":
        # TPE draws its first trials at random; with ten simulations, Optuna's default of ten
        # would leave it nothing to model, so it starts modelling after three.
        strategy = BayesianSearch(space, seed=seed, n_startup_trials=3, first=dict(default.values))
    else:
        raise ValueError(f"unknown RTL-parameter method {job.method!r}")
    ratio = config.storage_budget_ratio if budget is not None else None
    labels = dataclasses.replace(
        labels, seed=seed,
        meta={
            **labels.meta, "simulations": simulations, "storage_budget_ratio": ratio, "storage_budget_bits": budget,
            "finish": config.finish, "win_margin": config.win_margin,
        },
    )
    return run_rtlsearch(
        roots, spec, strategy, env.db, simulations=simulations, storage_budget_bits=budget, labels=labels,
        finish=config.finish,
    )


# --- end session C -------------------------------------------------------------


def _run_program(root: str, config, program: str, spec: MaceSpec):
    finish_mask, run_args = spec.run_options(program)
    return OpenPitonWorkspaceNode.run(
        root, config, program, asm_diag_root=str(WORKLOADS_DIR),
        rtl_timeout=spec.rtl_timeout or RECOMMENDED_RTL_TIMEOUT, max_cycle=spec.max_cycle,
        finish_mask=finish_mask, extra_run_args=run_args,
    )


def resimulate_accepted(db, result: LoopResult, spec: MaceSpec, run_program=_run_program) -> int:
    """Simulate the gate programs on each design a build-only-check run
    accepted, and record the verdicts; returns the number of designs.

    Only a passed run's last iteration holds accepted designs. Each is
    simulated on the checkout that built it, found from its model
    directory, before the next job empties the build cache.
    """
    if result.status != "passed" or not result.iterations:
        return 0
    checked = 0
    for step in result.iterations[-1]:
        if not (step.passed and step.build.success and step.build.model_dir):
            continue
        root = str(Path(step.build.model_dir).parents[2])
        runs, _ = run_gate_programs(
            lambda program: run_program(root, step.build.config, program, spec),
            gate_programs(spec, step.build.config),
        )
        for run in runs:
            record_resimulation(db, result.run_id, step.task.id, run)
        checked += 1
    return checked


def _may_start_run(llm) -> bool:
    """Whether *llm*'s backend leaves room for another run today: always, unless it has a daily limit."""
    if getattr(llm, "daily_run_limit", None) is None:
        return True
    from mace.aistudio import may_start_run

    return may_start_run()


def run_batch(jobs: list[Job], env: RunEnv, on_job=None) -> dict[str, int]:
    """Run each job in *jobs* that has no finished run yet.

    An exception in one job is logged and the batch moves on; the job's run
    is already recorded as ``error``, so a later batch retries it. A final
    rate-limit error (:func:`~mace.metrics.error_status`) records the run as
    ``rate_limited``, which a later batch retries the same way, and counts
    apart. With a free-tier backend the batch also stops, between runs, once
    the day's request count has reached the daily limit (see
    :mod:`mace.aistudio`): no new run starts, and ``quota_stopped`` is 1.
    ``on_job(job, result_or_exception)`` reports each job as it ends.
    Returns counts of ``skipped``, ``ran``, and ``errors``, plus
    ``rate_limited`` and ``quota_stopped`` when they happen.
    """
    done = finished_keys(env.db)
    counts = {"skipped": 0, "ran": 0, "errors": 0}
    for job in jobs:
        if job.key in done:
            counts["skipped"] += 1
            continue
        if not _may_start_run(env.llm):
            counts["quota_stopped"] = 1
            logger.warning("the day's request quota is used up: no new run starts until 00:00 UTC")
            break
        try:
            result = run_job(job, env)
        except Exception as e:  # noqa: BLE001 -- one failed job must not end the batch
            logger.exception("job %s failed", job.key)
            key = "rate_limited" if error_status(e) == "rate_limited" else "errors"
            counts[key] = counts.get(key, 0) + 1
            if on_job is not None:
                on_job(job, e)
            continue
        counts["ran"] += 1
        if on_job is not None:
            on_job(job, result)
    return counts
