"""mace.spec -- MaceSpec: what one MACE loop run is for.

A spec is fixed for the life of a run: which OpenPiton core and mesh size to
target, which gate workloads decide "the design still works", the objective
text the Planner turns into a task DAG, and the budget that stops the loop.
Nothing here talks to Ray, an LLM, or OpenPiton -- validation only, so it is
testable without any of that running. The immutability matters for the same
reason chia_openpiton.state_def.PitonConfig is frozen: a spec mutated mid-run
would let a task's view of "what we're building" silently drift from another
task's view of the same run.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from chia.base.llm_call import QueryResult
from chia_openpiton.state_def import (
    DEFAULT_CACHES,
    MAX_TILES_PER_AXIS,
    PITON_CORES,
    PitonBuildArtifact,
    PitonCore,
    PitonRunResult,
)

# A real sims -config_rtl=<unit> flag name (e.g. CONFIG_DISABLE_BIST_CLEAR,
# MINIMAL_MONITORING) is always an upper-snake-case C preprocessor define --
# this is a sanity check, not an allowlist, since chia_openpiton.state_def.
# PitonConfig itself places no restriction on which names sims accepts.
_RTL_FLAG_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")


@dataclass(frozen=True)
class Budget:
    """Stop conditions for one MACE loop run.

    All three are independent hard caps. A run can be cheap on one axis and
    blow another -- few iterations but a stuck worker burns wall time, a
    single iteration on an expensive model burns dollars -- so the loop must
    check all three rather than assuming one implies the others.
    """

    max_iterations: int = 10
    max_usd: float = 20.0
    max_wall_s: int = 3600

    def __post_init__(self) -> None:
        if not isinstance(self.max_iterations, int) or isinstance(self.max_iterations, bool):
            raise ValueError(f"max_iterations must be an int, got {self.max_iterations!r}")
        if self.max_iterations <= 0:
            raise ValueError(f"max_iterations must be positive, got {self.max_iterations}")
        if not isinstance(self.max_usd, (int, float)) or isinstance(self.max_usd, bool):
            raise ValueError(f"max_usd must be a number, got {self.max_usd!r}")
        if self.max_usd <= 0:
            raise ValueError(f"max_usd must be positive, got {self.max_usd}")
        if not isinstance(self.max_wall_s, int) or isinstance(self.max_wall_s, bool):
            raise ValueError(f"max_wall_s must be an int, got {self.max_wall_s!r}")
        if self.max_wall_s <= 0:
            raise ValueError(f"max_wall_s must be positive, got {self.max_wall_s}")


@dataclass(frozen=True)
class MaceSpec:
    """One MACE loop run: what to build, what "done" means, and its limits."""

    workloads: tuple[str, ...]
    objective: str
    core: PitonCore = "ariane"
    target_mesh: tuple[int, int] = (1, 1)
    budget: Budget = field(default_factory=Budget)
    coverage: bool = False
    # OpenPiton's TIMEOUT limit. The testbench fails a thread slot that goes
    # this many cycles without retiring an instruction, and three of each
    # Ariane or PicoRV32 tile's four slots never retire, so a gate program's
    # run fails with TIMEOUT once it lasts this many cycles. None uses
    # mace.workloads.RECOMMENDED_RTL_TIMEOUT. Larger meshes need more.
    rtl_timeout: int | None = None
    # The most cycles a gate program's run may take before OpenPiton ends it
    # at max cycles; None keeps OpenPiton's limit, 1,500,000 under Verilator.
    # A run stops at the lower of the two limits.
    max_cycle: int | None = None
    # The finish mask and extra sims run arguments some gate programs need,
    # as (program, finish_mask, run_args) entries; a finish_mask of "" keeps
    # the mesh's one-per-tile default. OpenSPARC T1's multi-thread diags
    # name their thread count this way (-midas_args=-DTHREAD_COUNT=8).
    workload_args: tuple[tuple[str, str, tuple[str, ...]], ...] = ()
    # For core="generic", the core descriptor's YAML file
    # (chia_openpiton.core_descriptor): the core's RTL, ISA, bus, and reset
    # vector. Required for "generic", empty for the other cores.
    core_descriptor: str = ""
    # Whether a PicoRV32 design also runs OpenPiton's own PicoRV32 tests, and
    # on a mesh MACE's per-tile tests, after the gate workloads
    # (mace.workloads.openpiton_tests). False skips them, for a faster gate.
    openpiton_tests: bool = True

    def run_options(self, program: str) -> tuple[str | None, tuple[str, ...]]:
        """(finish_mask or None, extra run args) for gate *program*."""
        for name, mask, args in self.workload_args:
            if name == program:
                return (mask or None, tuple(args))
        return None, ()

    def __post_init__(self) -> None:
        for name, mask, args in self.workload_args:
            if name not in self.workloads:
                raise ValueError(f"workload_args names {name!r}, which is not a gate workload")
            if not isinstance(mask, str) or not re.fullmatch(r"[0-9a-fA-F]*", mask):
                raise ValueError(f"finish mask for {name!r} must be hex digits, got {mask!r}")
            if not all(isinstance(a, str) and a.startswith("-") for a in args):
                raise ValueError(f"run args for {name!r} must be sims options starting with '-', got {args!r}")
        for name in ("rtl_timeout", "max_cycle"):
            value = getattr(self, name)
            if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value <= 0):
                raise ValueError(f"{name} must be a positive int or None, got {value!r}")
        if self.core not in PITON_CORES:
            raise ValueError(f"core must be one of {', '.join(PITON_CORES)}, got {self.core!r}")
        if (self.core == "generic") != bool(self.core_descriptor):
            raise ValueError("core='generic' needs a core_descriptor, and only it takes one")
        if not isinstance(self.coverage, bool):
            raise ValueError(f"coverage must be a bool, got {self.coverage!r}")
        if not isinstance(self.openpiton_tests, bool):
            raise ValueError(f"openpiton_tests must be a bool, got {self.openpiton_tests!r}")
        if not self.workloads:
            raise ValueError("workloads must be non-empty -- nothing to gate on")
        for w in self.workloads:
            if not isinstance(w, str) or not w.strip():
                raise ValueError(f"workload names must be non-empty strings, got {w!r}")
        if not self.objective.strip():
            raise ValueError("objective must be a non-empty string")
        if not (isinstance(self.target_mesh, tuple) and len(self.target_mesh) == 2):
            raise ValueError(
                f"target_mesh must be an (x_tiles, y_tiles) tuple, got {self.target_mesh!r}"
            )
        for axis, n in zip(("target_mesh.x", "target_mesh.y"), self.target_mesh):
            if not isinstance(n, int) or isinstance(n, bool):
                raise ValueError(f"{axis} must be an int, got {n!r}")
            if not 1 <= n <= MAX_TILES_PER_AXIS:
                raise ValueError(f"{axis} must be 1..{MAX_TILES_PER_AXIS}, got {n}")
        if not isinstance(self.budget, Budget):
            raise ValueError(f"budget must be a Budget, got {type(self.budget).__name__}")


TRIAGE_MODES: frozenset[str] = frozenset(("llm", "raw", "off"))
CHECK_MODES: frozenset[str] = frozenset(("sim", "build"))

# The most thinking tokens one planner call may spend, by default. Uncapped, Gemini 2.5 Flash thought a median of
# 1564 tokens per planner call in the recorded main comparison, against 283 per retry-agent call, and thinking was
# most of a planner call's cost. A planner-only experiment on 2026-10-12 (see runs/eval_backup/FINDINGS_A.md) found
# caps from 128 to 512 cut the cost of a call by 70 to 90% with no clear change in how often the plan was usable.
PLANNER_THINKING_BUDGET = 512


@dataclass(frozen=True)
class LoopOptions:
    """Parts of the loop an evaluation turns off, one at a time.

    The defaults are the full loop. The baselines and ablations each change
    one field:

    - ``triage``: ``"llm"`` diagnoses a failed task with triage's LLM call;
      ``"raw"`` hands the re-plan the failure's raw evidence instead;
      ``"off"`` gives the re-plan nothing.
    - ``check``: ``"sim"`` passes a task when its gate programs pass in
      simulation; ``"build"`` passes it when its build succeeds.
    - ``reuse_builds``: ``False`` rebuilds every task, even a configuration
      already built on the checkout.
    - ``task_prompts``: ``False`` skips each task's own LLM call, whose
      reply changes nothing that is built.
    - ``post_mortem``: ``False`` skips the post-mortem of a run that ends
      without passing.
    - ``rtl_edits``: ``True`` offers the ``rtl`` task kind in the planner's
      prompt and gives each ``rtl`` task an RTL edit tool. The default,
      ``False``, changes only the build configuration: offered on tasks
      that pass at their defaults, the kind made the planner invent RTL
      bugs in files that do not exist.
    - ``plan_check``: ``False`` runs each plan as the planner wrote it,
      without :mod:`mace.plan_check` rejecting or cleaning it first.
    - ``raw_evidence``: ``False`` gives the re-plan triage's label and fix
      only; the default adds the build's or simulation's own report (see
      :func:`mace.triage.replan_feedback`).
    - ``narrowing``: ``False`` triages a failed task without first rebuilding
      it with each change from the defaults undone (see :mod:`mace.narrowing`).
    - ``fast_path``: ``False`` runs every plan as the planner wrote it, with
      each task's own LLM call; the default runs every plan without those
      calls, and a plan that builds one design as a single task (see
      :mod:`mace.fast_path`).
    - ``planner_thinking``: the most thinking tokens one planner call may
      spend, set on the Vertex request (see :func:`mace.llm.thinking_budget`);
      :data:`PLANNER_THINKING_BUDGET` by default, and ``None`` leaves the
      amount to the model. A backend that cannot cap thinking ignores it. The
      cap applies to the planner only, so every method that runs the planner
      (``one_shot``, the ablations) has it, and the retry agent does not.
    - ``gate_pass_ends_run``: ``False`` passes a run only when every task of
      an iteration passes; the default also passes it when one task ran every
      gate program to a pass, since that design meets the objective, whatever
      a speculative extra task did.
    - ``carry_edits``: ``False`` starts every iteration from the design as it
      stands; the default carries the RTL edits of the last task whose build
      succeeded into the next iteration, as the edits its tasks start from.
    """

    triage: str = "llm"
    check: str = "sim"
    reuse_builds: bool = True
    task_prompts: bool = True
    post_mortem: bool = True
    rtl_edits: bool = False
    plan_check: bool = True
    raw_evidence: bool = True
    narrowing: bool = True
    fast_path: bool = True
    planner_thinking: int | None = PLANNER_THINKING_BUDGET
    gate_pass_ends_run: bool = True
    carry_edits: bool = True

    def __post_init__(self) -> None:
        if self.planner_thinking is not None and (
            not isinstance(self.planner_thinking, int) or isinstance(self.planner_thinking, bool) or self.planner_thinking < 0
        ):
            raise ValueError(f"planner_thinking must be a non-negative int or None, got {self.planner_thinking!r}")
        if self.triage not in TRIAGE_MODES:
            raise ValueError(f"triage must be one of {sorted(TRIAGE_MODES)}, got {self.triage!r}")
        if self.check not in CHECK_MODES:
            raise ValueError(f"check must be one of {sorted(CHECK_MODES)}, got {self.check!r}")


TASK_KINDS: frozenset[str] = frozenset(("config", "workload", "unit_test", "rtl", "test"))
# The kinds a plan's TASK lines may name. A ``test`` task (a directed test
# written by an agent, see mace.directed) enters a run through a plan hook,
# never through the planner's own output.
PLANNED_KINDS: frozenset[str] = TASK_KINDS - {"test"}
NETWORKS: frozenset[str] = frozenset(("2dmesh_config", "xbar_config"))


@dataclass(frozen=True)
class Task:
    """One node in a Planner-produced task DAG.

    See mace.agents.parse_tasks -- this is deliberately just the parsed shape
    (id, deps, kind, spec), not a runnable unit; dispatch belongs to the loop.
    """

    id: str
    deps: tuple[str, ...]
    kind: str
    spec: str
    # A sorted tuple of (cache_name, (size, associativity)) pairs -- not a
    # dict, so Task stays hashable like every other frozen dataclass here.
    # None means "no override": the task builds with the mesh's default
    # cache geometry. See mace.agents.parse_cache_overrides for how this
    # gets populated from a Planner-produced CACHES: line.
    caches: tuple[tuple[str, tuple[int, int]], ...] | None = None
    # Extra RTL define flags (e.g. "CONFIG_DISABLE_BIST_CLEAR") this task's
    # build needs on top of the mesh's default config_rtl -- never a
    # replacement for it (see mace.loop._config_for_task). None means "no
    # override". See mace.agents.parse_config_rtl_overrides for how this
    # gets populated from a Planner-produced CONFIG_RTL: line. PitonConfig
    # itself places no restriction on which flag names sims accepts, so
    # neither does this -- only that each one looks like a real RTL define,
    # not typo'd or empty.
    config_rtl: tuple[str, ...] | None = None
    # The interconnect this task's build uses, "2dmesh_config" or
    # "xbar_config"; None keeps PitonConfig's default mesh. The planner has
    # no directive for it; co-design searches set it (see mace.codesign).
    network: str | None = None
    # Default RTL defines this task's build leaves out. Only a seeded fault
    # sets it (see mace.eval.faults): the planner has no directive for it,
    # because config_rtl only ever adds to the mesh's defaults.
    drop_rtl: tuple[str, ...] | None = None

    def __post_init__(self) -> None:
        if self.network is not None and self.network not in NETWORKS:
            raise ValueError(f"network must be one of {sorted(NETWORKS)}, got {self.network!r}")
        if not isinstance(self.id, str) or not self.id.strip():
            raise ValueError(f"task id must be a non-empty string, got {self.id!r}")
        if self.kind not in TASK_KINDS:
            raise ValueError(f"kind must be one of {sorted(TASK_KINDS)}, got {self.kind!r}")
        for d in self.deps:
            if not isinstance(d, str) or not d.strip():
                raise ValueError(f"dep ids must be non-empty strings, got {d!r}")
        if self.caches is not None:
            seen_names: set[str] = set()
            for name, geom in self.caches:
                if name not in DEFAULT_CACHES:
                    raise ValueError(f"unknown cache {name!r}; valid: {sorted(DEFAULT_CACHES)}")
                if name in seen_names:
                    # dict(self.caches) would otherwise silently keep only the last
                    # entry, dropping an earlier override with no error.
                    raise ValueError(f"duplicate cache {name!r} in caches")
                seen_names.add(name)
                size, assoc = geom
                if size <= 0 or assoc <= 0:
                    raise ValueError(f"cache {name} size/associativity must be positive, got {geom}")
        if self.config_rtl is not None:
            seen_flags: set[str] = set()
            for flag in self.config_rtl:
                if not isinstance(flag, str) or not _RTL_FLAG_RE.match(flag):
                    raise ValueError(
                        f"config_rtl flags must be non-empty upper-snake-case identifiers, got {flag!r}"
                    )
                if flag in seen_flags:
                    raise ValueError(f"duplicate config_rtl flag {flag!r}")
                seen_flags.add(flag)
        if self.drop_rtl is not None:
            for flag in self.drop_rtl:
                if not isinstance(flag, str) or not _RTL_FLAG_RE.match(flag):
                    raise ValueError(
                        f"drop_rtl flags must be non-empty upper-snake-case identifiers, got {flag!r}"
                    )
            if len(set(self.drop_rtl)) != len(self.drop_rtl):
                raise ValueError(f"duplicate drop_rtl flag in {self.drop_rtl!r}")

    @property
    def caches_dict(self) -> dict[str, tuple[int, int]] | None:
        """``caches`` as a plain dict, ready for ``PitonConfig(caches=...)``
        -- ``None`` when this task set no override."""
        return dict(self.caches) if self.caches is not None else None


@dataclass(frozen=True)
class DirectedTest:
    """A directed test program an agent wrote, and how it ran on the design
    its task built.

    ``form`` is ``"S"`` (RV32 assembly, PicoRV32) or ``"c"`` (C, Ariane);
    ``target`` is the RTL file under ``piton/design/`` the test is for.
    ``verdict`` is the run's verdict (``pass``, ``fail``, ``timeout``,
    ``maxcycles``), ``no_verdict`` when the test did not compile or the
    simulation reported nothing, or ``not_built`` when the design did not
    build. ``evidence`` is the end of the log of a run that did not pass.
    """

    name: str
    target: str
    form: str
    source: str
    attempt: int = 1
    verdict: str = "no_verdict"
    wall_s: float = 0.0
    evidence: str = ""

    @property
    def program(self) -> str:
        """The file name sims runs: ``dt_<name>.S`` or ``dt_<name>.c``."""
        return f"dt_{self.name}.{self.form}"


@dataclass
class StepResult:
    """Outcome of one run_mace_step call: an edit attempt, gated by a build+run.

    Not frozen -- unlike MaceSpec/Task (validated inputs to a run), this is a
    result record, the same convention chia_openpiton.state_def's own result
    types (PitonBuildArtifact, PitonRunResult, ...) use.

    ``runs`` holds one run per gate program, in the spec's order, stopping
    at the first that failed. ``run`` is the last of them: the failing run,
    or the final passing one.

    ``edits`` and ``edits_diff`` describe the RTL edits applied for the
    build (see mace.integrator); ``None`` and ``""`` when there were none.
    ``edit_recorded`` is False for an rtl task whose agent recorded no edit
    of its own: the task still built the design as it stood.
    """

    task: Task
    query: QueryResult
    build: PitonBuildArtifact
    run: PitonRunResult | None
    passed: bool
    runs: tuple[PitonRunResult, ...] = ()
    # The RTL edits this task's build carried, its own and its
    # dependencies' (path -> full new content), and their unified diff.
    edits: dict[str, str] | None = None
    edits_diff: str = ""
    # False for an rtl task whose agent recorded no edit of its own.
    edit_recorded: bool = True
    # The directed tests a ``test`` task wrote, every attempt's, with their
    # verdicts on the design the task built.
    tests: tuple[DirectedTest, ...] = ()
    # For core="generic", the tiles whose core did not start at the core
    # descriptor's reset vector (mace.generic_core.boot_failures); a task
    # with any fails.
    boot_problems: tuple[str, ...] = ()


@dataclass(frozen=True)
class Triage:
    """One failed task's diagnosis, from mace.triage.triage()."""

    diagnosis: str
    fix: str

    def __post_init__(self) -> None:
        if not isinstance(self.diagnosis, str) or not self.diagnosis.strip():
            raise ValueError(f"diagnosis must be a non-empty string, got {self.diagnosis!r}")


@dataclass(frozen=True)
class PostMortem:
    """A whole run's final diagnosis, from mace.report.generate_post_mortem()
    -- produced only when a run ends without ever reaching "passed" (see
    mace.orchestrator.run_mace_loop for exactly which statuses trigger this).

    Distinct from Triage: a Triage diagnoses one failed task to inform the
    next replan; a PostMortem synthesizes an entire exhausted run into a
    single verdict on whether the objective looks achievable at all.
    """

    assessment: str
    explanation: str = ""
    next_steps: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.assessment, str) or not self.assessment.strip():
            raise ValueError(f"assessment must be a non-empty string, got {self.assessment!r}")


@dataclass
class LoopResult:
    """Outcome of one full mace.orchestrator.run_mace_loop call: every
    iteration it took, and why it stopped."""

    run_id: str
    status: str  # "passed" | "failed" | "planning_failed" | "budget_exceeded"
    #             | "checksum_mismatch" | "unsupported_core"
    iterations: tuple[tuple[StepResult, ...], ...]
    post_mortem: PostMortem | None = None
    # Why the core descriptor's core cannot run on the generic tile, for
    # status "unsupported_core"; empty otherwise.
    unsupported: tuple[str, ...] = ()
