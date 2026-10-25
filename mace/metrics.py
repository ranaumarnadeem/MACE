"""mace.metrics -- the loop's own record: runs, iterations, tasks, failures.

Backed by chia.database.sqlite_node.SQLiteNode (a plain @ChiaFunction-based
node, not an actor -- every write here is a local call by default, so
tier-0 tests need no Ray; see open_db()'s ray_placement argument for the
one place that changes).

Every write is INSERT OR REPLACE keyed by the row's full primary key
(run_id[, iteration[, task_id]]), so recording the same task twice --
a retried task, a resumed run -- overwrites the same row with fresher
data rather than duplicating it.

The five metrics the proposal promises are graduated from these tables at
read time (see summary()), not stored as their own thing.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from dataclasses import dataclass, field

from chia.database.sqlite_node import SQLiteNode

from mace.spec import MaceSpec, PostMortem, StepResult
from mace.triage import failure_evidence
from mace.unit_test_scaffold import module_name_from_path
from mace.usage import LLMCall

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    objective TEXT NOT NULL,
    core TEXT NOT NULL,
    x_tiles INTEGER NOT NULL,
    y_tiles INTEGER NOT NULL,
    started_at REAL NOT NULL,
    finished_at REAL,
    status TEXT NOT NULL DEFAULT 'running',
    method TEXT,
    task TEXT,
    repeat INTEGER,
    seed INTEGER,
    meta TEXT
);

CREATE TABLE IF NOT EXISTS iterations (
    run_id TEXT NOT NULL,
    iteration INTEGER NOT NULL,
    num_tasks INTEGER NOT NULL DEFAULT 0,
    num_passed INTEGER NOT NULL DEFAULT 0,
    wall_s REAL NOT NULL DEFAULT 0,
    usd REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (run_id, iteration)
);

CREATE TABLE IF NOT EXISTS tasks (
    run_id TEXT NOT NULL,
    iteration INTEGER NOT NULL,
    task_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    spec TEXT NOT NULL,
    passed INTEGER NOT NULL,
    build_success INTEGER NOT NULL,
    run_verdict TEXT,
    wall_s REAL NOT NULL DEFAULT 0,
    caches TEXT,
    module TEXT,
    build_s REAL,
    run_s REAL,
    programs TEXT,
    evidence TEXT,
    config_rtl TEXT,
    rtl_edits TEXT,
    PRIMARY KEY (run_id, iteration, task_id)
);

CREATE TABLE IF NOT EXISTS failures (
    run_id TEXT NOT NULL,
    iteration INTEGER NOT NULL,
    task_id TEXT NOT NULL,
    diagnosis TEXT NOT NULL,
    fix TEXT,
    recovered INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (run_id, iteration, task_id)
);

CREATE TABLE IF NOT EXISTS post_mortems (
    run_id TEXT PRIMARY KEY,
    assessment TEXT NOT NULL,
    explanation TEXT,
    next_steps TEXT
);

CREATE TABLE IF NOT EXISTS llm_calls (
    run_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    iteration INTEGER,
    phase TEXT NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    thinking_tokens INTEGER NOT NULL DEFAULT 0,
    usd REAL NOT NULL DEFAULT 0,
    wall_s REAL NOT NULL DEFAULT 0,
    ok INTEGER NOT NULL DEFAULT 1,
    reply TEXT,
    PRIMARY KEY (run_id, seq)
);

CREATE TABLE IF NOT EXISTS evaluations (
    run_id TEXT NOT NULL,
    idx INTEGER NOT NULL,
    round INTEGER NOT NULL,
    design TEXT NOT NULL,
    passed INTEGER NOT NULL,
    feasible INTEGER NOT NULL,
    sim_time INTEGER,
    area_um2 REAL,
    read_energy_nj REAL,
    area_source TEXT,
    wall_s REAL NOT NULL DEFAULT 0,
    simulated INTEGER NOT NULL DEFAULT 1,
    rejected TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (run_id, idx)
);

CREATE TABLE IF NOT EXISTS resimulations (
    run_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    program TEXT NOT NULL,
    verdict TEXT,
    passed INTEGER NOT NULL,
    wall_s REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (run_id, task_id, program)
);

CREATE TABLE IF NOT EXISTS probes (
    run_id TEXT NOT NULL,
    iteration INTEGER NOT NULL,
    probe INTEGER NOT NULL,
    failed_task TEXT NOT NULL,
    task_id TEXT NOT NULL,
    undone TEXT NOT NULL,
    verdict TEXT NOT NULL,
    ran INTEGER NOT NULL,
    passed INTEGER NOT NULL,
    build_success INTEGER,
    run_verdict TEXT,
    build_s REAL,
    run_s REAL,
    PRIMARY KEY (run_id, iteration, probe)
);

CREATE TABLE IF NOT EXISTS carried_edits (
    run_id TEXT NOT NULL,
    iteration INTEGER NOT NULL,
    task_id TEXT NOT NULL,
    carried INTEGER NOT NULL,
    reason TEXT NOT NULL,
    files TEXT NOT NULL,
    error_before TEXT,
    error_after TEXT,
    PRIMARY KEY (run_id, iteration)
);

CREATE TABLE IF NOT EXISTS fast_paths (
    run_id TEXT NOT NULL,
    iteration INTEGER NOT NULL,
    kept TEXT NOT NULL,
    dropped TEXT NOT NULL,
    PRIMARY KEY (run_id, iteration)
);

CREATE TABLE IF NOT EXISTS plan_checks (
    run_id TEXT NOT NULL,
    iteration INTEGER NOT NULL,
    attempt INTEGER NOT NULL,
    action TEXT NOT NULL,
    problems TEXT NOT NULL,
    stripped TEXT NOT NULL,
    PRIMARY KEY (run_id, iteration, attempt)
);

-- The directed tests a test task wrote (mace.directed), one row per test per
-- attempt, with its verdict on the design the task built.
CREATE TABLE IF NOT EXISTS directed_tests (
    run_id TEXT NOT NULL,
    iteration INTEGER NOT NULL,
    task_id TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    name TEXT NOT NULL,
    target TEXT NOT NULL,
    form TEXT NOT NULL,
    source TEXT NOT NULL,
    verdict TEXT NOT NULL,
    wall_s REAL NOT NULL DEFAULT 0,
    evidence TEXT,
    PRIMARY KEY (run_id, iteration, task_id, attempt, name)
);

-- The mutation check of a directed test (mace.eval.directed): its verdict on
-- the expert design with the planted bug and on the same design without it.
CREATE TABLE IF NOT EXISTS test_checks (
    run_id TEXT NOT NULL,
    iteration INTEGER NOT NULL,
    task_id TEXT NOT NULL,
    attempt INTEGER NOT NULL,
    name TEXT NOT NULL,
    fault_verdict TEXT,
    clean_verdict TEXT,
    outcome TEXT NOT NULL,
    wall_s REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (run_id, iteration, task_id, attempt, name)
);
"""

# Columns added after the first real runs/*.db files were written. CREATE
# TABLE IF NOT EXISTS leaves an existing table alone, so open_db and
# DBReader add whichever of these an older database lacks.
ADDED_COLUMNS: dict[str, dict[str, str]] = {
    "runs": {"method": "TEXT", "task": "TEXT", "repeat": "INTEGER", "seed": "INTEGER", "meta": "TEXT"},
    "tasks": {
        "caches": "TEXT", "module": "TEXT", "build_s": "REAL", "run_s": "REAL", "programs": "TEXT", "evidence": "TEXT",
        "config_rtl": "TEXT", "rtl_edits": "TEXT",
    },
    "llm_calls": {"reply": "TEXT"},
    "evaluations": {
        "simulated": "INTEGER NOT NULL DEFAULT 1", "rejected": "TEXT NOT NULL DEFAULT ''",
        "hart_cycles": "TEXT", "note": "TEXT", "storage_bits": "INTEGER",
    },
}


def new_run_id() -> str:
    return uuid.uuid4().hex[:12]


def open_db(db_path: str, *, ray_placement: bool = True) -> SQLiteNode:
    """A metrics DB, schema already applied.

    ``ray_placement=True`` (the default, for real use) pins the node to
    whichever worker calls this -- one metrics DB per run, living durably
    on one machine for the run's life, matching the design plan's
    ``pin_to_current_node=True``. Tests pass ``ray_placement=False`` to get
    SQLiteNode's no-Ray-needed path (``require_colocated=False``) instead.
    """
    if ray_placement:
        node = SQLiteNode(db_path, pin_to_current_node=True)
    else:
        node = SQLiteNode(db_path, require_colocated=False)
    node.init_schema(SCHEMA)
    for table, columns in ADDED_COLUMNS.items():
        for column, sql_type in columns.items():
            try:
                node.execute(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}")
            except Exception as e:
                if "duplicate column" not in str(e).lower():
                    raise
    return node


class DBReader:
    """The read side of a metrics DB, opened with the standard library's sqlite3.

    It offers the ``query``, ``query_one``, and ``query_value`` calls that
    :func:`summary`, :func:`all_runs`, :func:`failure_taxonomy`, and
    :func:`trace_run` make, so a read-only report needs no CHIA. The first
    call on a SQLiteNode starts Ray, because CHIA's profiler looks up its
    collector actor, and ``mace results`` should not pay that for a query.
    Like :func:`open_db`, it adds the tables and :data:`ADDED_COLUMNS` an
    older database lacks; after that, the connection refuses writes.
    """

    def __init__(self, db_path: str):
        self._conn = sqlite3.connect(db_path)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        for table, columns in ADDED_COLUMNS.items():
            existing = {row["name"] for row in self._conn.execute(f"PRAGMA table_info({table})")}
            for column, sql_type in columns.items():
                if column not in existing:
                    self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}")
        self._conn.commit()
        self._conn.execute("PRAGMA query_only = ON")

    def query(self, sql: str, params: tuple = ()) -> list[dict]:
        return [dict(row) for row in self._conn.execute(sql, params)]

    def query_one(self, sql: str, params: tuple = ()) -> dict | None:
        row = self._conn.execute(sql, params).fetchone()
        return dict(row) if row is not None else None

    def query_value(self, sql: str, params: tuple = (), *, default=None):
        row = self._conn.execute(sql, params).fetchone()
        return row[0] if row is not None else default

    def close(self) -> None:
        self._conn.close()


@dataclass(frozen=True)
class RunLabels:
    """What an evaluation run was: which method ran which suite task, and
    on what. ``meta`` holds the environment (MACE commit, checkout
    fingerprint, Verilator version, model ID, VM), stored as JSON."""

    method: str = "mace"
    task: str | None = None
    repeat: int | None = None
    seed: int | None = None
    meta: dict = field(default_factory=dict)


def start_run(
    db: SQLiteNode, spec: MaceSpec, run_id: str | None = None, labels: RunLabels | None = None
) -> str:
    """Record a new run's identity; returns the run_id (generated if omitted)."""
    run_id = run_id or new_run_id()
    labels = labels or RunLabels()
    db.execute(
        "INSERT OR REPLACE INTO runs "
        "(run_id, objective, core, x_tiles, y_tiles, started_at, status, method, task, repeat, seed, meta) "
        "VALUES (?, ?, ?, ?, ?, ?, 'running', ?, ?, ?, ?, ?)",
        (
            run_id,
            spec.objective,
            spec.core,
            spec.target_mesh[0],
            spec.target_mesh[1],
            time.time(),
            labels.method,
            labels.task,
            labels.repeat,
            labels.seed,
            json.dumps(labels.meta, sort_keys=True),
        ),
    )
    return run_id


def finish_run(db: SQLiteNode, run_id: str, status: str) -> None:
    db.execute(
        "UPDATE runs SET finished_at = ?, status = ? WHERE run_id = ?",
        (time.time(), status, run_id),
    )


def record_iteration(
    db: SQLiteNode,
    run_id: str,
    iteration: int,
    results: tuple[StepResult, ...],
    wall_s: float,
    usd: float = 0.0,
) -> None:
    """One row for the iteration, plus one row per task it ran -- all inside
    one db.transaction() so a mid-loop exception can't commit some task rows
    while leaving the iteration's num_tasks (or the rest of the tasks)
    unwritten; see SQLiteNode.transaction (BEGIN IMMEDIATE ... COMMIT,
    rolling back the whole batch on any error)."""
    num_passed = sum(1 for r in results if r.passed)
    ops = [
        (
            "INSERT OR REPLACE INTO iterations "
            "(run_id, iteration, num_tasks, num_passed, wall_s, usd) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (run_id, iteration, len(results), num_passed, wall_s, usd),
        )
    ]
    ops.extend(_task_op(run_id, iteration, result) for result in results)
    ops.extend(_test_op(run_id, iteration, result.task.id, t) for result in results for t in result.tests)
    db.transaction(ops)


def add_iteration_usd(db: SQLiteNode, run_id: str, iteration: int, usd: float) -> None:
    """Add *usd* to an iteration already recorded, for a call made after
    :func:`record_iteration` wrote it, such as that iteration's triage."""
    db.execute(
        "UPDATE iterations SET usd = usd + ? WHERE run_id = ? AND iteration = ?",
        (usd, run_id, iteration),
    )


def record_llm_calls(
    db: SQLiteNode, run_id: str, iteration: int | None, calls: tuple[LLMCall, ...]
) -> None:
    """One ``llm_calls`` row per call, numbered after the run's existing
    rows. *iteration* is ``None`` for a call that belongs to the whole run,
    such as the post-mortem."""
    if not calls:
        return
    db.transaction(
        [
            (
                "INSERT INTO llm_calls "
                "(run_id, seq, iteration, phase, input_tokens, output_tokens, thinking_tokens, usd, wall_s, ok, reply) "
                "VALUES (?, (SELECT COALESCE(MAX(seq), -1) + 1 FROM llm_calls WHERE run_id = ?), "
                "?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id, run_id, iteration, c.phase, c.input_tokens, c.output_tokens,
                    c.thinking_tokens, c.usd, c.wall_s, int(c.ok), c.reply,
                ),
            )
            for c in calls
        ]
    )
    if any(c.backend for c in calls):  # a free-tier backend's calls also go to its call log, with the run and iteration
        from mace.aistudio import log_calls

        log_calls(run_id, iteration, calls)


def error_status(error: BaseException) -> str:
    """The status a run that *error* ended gets: ``"rate_limited"`` for a backend's final rate-limit error
    (see :class:`mace.aistudio.AIStudioRateLimited`), which a later batch runs again like an error, else ``"error"``."""
    return "rate_limited" if getattr(error, "error_type", "") == "rate_limited" else "error"


def record_evaluation(db: SQLiteNode, run_id: str, evaluation) -> None:
    """One design a co-design search tried (a
    ``mace.codesign.run.Evaluation``)."""
    e = evaluation
    db.execute(
        "INSERT OR REPLACE INTO evaluations "
        "(run_id, idx, round, design, passed, feasible, sim_time, area_um2, read_energy_nj, area_source, wall_s, "
        "simulated, rejected) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            run_id, e.index, e.round, e.design.as_json(), int(e.passed), int(e.feasible), e.sim_time,
            e.area_um2, e.read_energy_nj, e.area_source, e.wall_s, int(e.simulated), e.rejected,
        ),
    )


def record_rtl_evaluation(db: SQLiteNode, run_id: str, evaluation) -> None:
    """One design an RTL-parameter search tried (a
    ``mace.codesign.rtlsearch.RtlEvaluation``). ``hart_cycles`` holds each
    gate program's per-hart ``[start, end]`` mcycle values as JSON, and
    ``note`` the proposer's bottleneck line."""
    e = evaluation
    harts = json.dumps(
        {program: {str(h): list(v) for h, v in sorted(by_hart.items())} for program, by_hart in e.hart_cycles.items()}
    )
    db.execute(
        "INSERT OR REPLACE INTO evaluations "
        "(run_id, idx, round, design, passed, feasible, sim_time, wall_s, simulated, rejected, "
        "hart_cycles, note, storage_bits) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            run_id, e.index, e.round, e.design.as_json(), int(e.passed), int(e.feasible), e.sim_time,
            e.wall_s, int(e.simulated), e.rejected, harts, e.note, e.storage_bits,
        ),
    )


def record_resimulation(db: SQLiteNode, run_id: str, task_id: str, run) -> None:
    """One gate workload simulated after a build-only-check run accepted
    *task_id*'s design: *run* is its ``PitonRunResult``. A design whose
    resimulation fails is a false accept."""
    db.execute(
        "INSERT OR REPLACE INTO resimulations (run_id, task_id, program, verdict, passed, wall_s) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (run_id, task_id, run.test, run.verdict, int(run.success), run.wall_time_s),
    )


def record_probes(db: SQLiteNode, run_id: str, iteration: int, failed_task: str, narrowing) -> None:
    """One row per probe of a :class:`mace.narrowing.Narrowing`, tied to the
    task whose failure it examined. The rows stay out of ``tasks``: a probe
    is not a task of the plan, and the tables that count a run's tasks and
    failures should not count it. Each row repeats the narrowing's verdict."""
    ops = []
    for n, probe in enumerate(narrowing.probes):
        result = probe.result
        run = result.run if (result is not None and probe.ran) else None
        runs = (result.runs or ((run,) if run is not None else ())) if probe.ran else ()
        ops.append((
            "INSERT OR REPLACE INTO probes (run_id, iteration, probe, failed_task, task_id, undone, verdict, ran, "
            "passed, build_success, run_verdict, build_s, run_s) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id, iteration, n, failed_task, probe.task.id,
                json.dumps([c.undone() for c in probe.undone]), narrowing.verdict, int(probe.ran), int(probe.passed),
                int(result.build.success) if probe.ran else None,
                run.verdict if run is not None else None,
                result.build.wall_time_s if probe.ran else None,
                sum(r.wall_time_s for r in runs) if probe.ran else None,
            ),
        ))
    if ops:
        db.transaction(ops)


def record_fast_path(db: SQLiteNode, run_id: str, iteration: int, kept: str, dropped: tuple[str, ...]) -> None:
    """An iteration whose plan built one design and ran as the single task
    *kept*; *dropped* are the ids of the tasks it stood in for."""
    db.execute(
        "INSERT OR REPLACE INTO fast_paths (run_id, iteration, kept, dropped) VALUES (?, ?, ?, ?)",
        (run_id, iteration, kept, json.dumps(list(dropped))),
    )


def record_carry(
    db: SQLiteNode, run_id: str, iteration: int, task_id: str, decision, files: tuple[str, ...]
) -> None:
    """What the loop did with the RTL edits of an iteration's last task that carried any: kept them for the next
    iteration or dropped them, why, which files they touch, and the first build error before and after
    (see :mod:`mace.carry`)."""
    db.execute(
        "INSERT OR REPLACE INTO carried_edits "
        "(run_id, iteration, task_id, carried, reason, files, error_before, error_after) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            run_id, iteration, task_id, int(decision.carry), decision.reason, json.dumps(sorted(files)),
            str(decision.before) if decision.before else None, str(decision.after) if decision.after else None,
        ),
    )


def record_plan_check(
    db: SQLiteNode,
    run_id: str,
    iteration: int,
    attempt: int,
    action: str,
    problems: tuple[tuple[str, str, str], ...],
    stripped: tuple[str, ...],
) -> None:
    """One look at a plan by :mod:`mace.plan_check`, before any build.

    *attempt* counts the plans the iteration asked for (0 is the first).
    *action* is ``rejected`` when the planner was asked again, else
    ``accepted``; an accepted plan can still hold *problems* when the
    iteration had used up its rejections. *problems* are ``(rule, task id,
    reason)`` triples and *stripped* the defines removed from the plan.
    """
    db.execute(
        "INSERT OR REPLACE INTO plan_checks (run_id, iteration, attempt, action, problems, stripped) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (run_id, iteration, attempt, action, json.dumps(problems), json.dumps(list(stripped))),
    )


def _test_op(run_id: str, iteration: int, task_id: str, test) -> tuple[str, tuple]:
    """One directed test's row for record_iteration's transaction."""
    return (
        "INSERT OR REPLACE INTO directed_tests "
        "(run_id, iteration, task_id, attempt, name, target, form, source, verdict, wall_s, evidence) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            run_id, iteration, task_id, test.attempt, test.name, test.target, test.form, test.source,
            test.verdict, test.wall_s, test.evidence or None,
        ),
    )


def record_test_check(
    db: SQLiteNode,
    run_id: str,
    iteration: int,
    task_id: str,
    attempt: int,
    name: str,
    fault_verdict: str | None,
    clean_verdict: str | None,
    outcome: str,
    wall_s: float = 0.0,
) -> None:
    """The mutation check of one directed test (see mace.eval.directed)."""
    db.execute(
        "INSERT OR REPLACE INTO test_checks "
        "(run_id, iteration, task_id, attempt, name, fault_verdict, clean_verdict, outcome, wall_s) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (run_id, iteration, task_id, attempt, name, fault_verdict, clean_verdict, outcome, wall_s),
    )


def _task_op(run_id: str, iteration: int, result: StepResult) -> tuple[str, tuple]:
    """Build one task row's (sql, params) for record_iteration's transaction.

    Records the cache geometry and RTL defines the build *actually* used
    (``result.build.config``), not what the task's own spec text
    asked for -- the two can disagree (a Planner-requested override that
    never reached the build is exactly the failure mode this column exists
    to make visible), and only the build's own resolved PitonConfig is
    ground truth for what really got tested.
    """
    runs = result.runs or ((result.run,) if result.run else ())
    build_s = result.build.wall_time_s
    run_s = sum(run.wall_time_s for run in runs)
    module = module_name_from_path(result.task.spec) if result.task.kind == "unit_test" else None
    return (
        "INSERT OR REPLACE INTO tasks "
        "(run_id, iteration, task_id, kind, spec, passed, build_success, run_verdict, wall_s, caches, module, "
        "build_s, run_s, programs, evidence, config_rtl, rtl_edits) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            run_id,
            iteration,
            result.task.id,
            result.task.kind,
            result.task.spec,
            int(result.passed),
            int(result.build.success),
            result.run.verdict if result.run else None,
            build_s + run_s,
            json.dumps(result.build.config.caches, sort_keys=True),
            module,
            build_s,
            run_s,
            json.dumps([[run.test, run.verdict] for run in runs]),
            # The logs live in the model directory, which the next
            # evaluation job's cache clear removes, and a run without triage
            # keeps no other account of why a task failed.
            None if result.passed else failure_evidence(result),
            json.dumps(sorted(result.build.config.config_rtl)),
            result.edits_diff or None,
        ),
    )


def record_failure(
    db: SQLiteNode,
    run_id: str,
    iteration: int,
    task_id: str,
    diagnosis: str,
    fix: str = "",
    recovered: bool = False,
) -> None:
    """One taxonomy row for a failed task (see mace.agents.KNOWN_DIAGNOSES)."""
    db.execute(
        "INSERT OR REPLACE INTO failures "
        "(run_id, iteration, task_id, diagnosis, fix, recovered) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (run_id, iteration, task_id, diagnosis, fix, int(recovered)),
    )


def mark_recovered(db: SQLiteNode, run_id: str, iteration: int, task_id: str) -> None:
    """A later attempt at the same task passed -- the diagnosis led somewhere."""
    db.execute(
        "UPDATE failures SET recovered = 1 WHERE run_id = ? AND iteration = ? AND task_id = ?",
        (run_id, iteration, task_id),
    )


def record_post_mortem(db: SQLiteNode, run_id: str, post_mortem: PostMortem) -> None:
    """The final synthesis for a run that never reached "passed" -- see
    mace.report.generate_post_mortem. One row per run, same INSERT OR
    REPLACE idempotency convention as every other table here."""
    db.execute(
        "INSERT OR REPLACE INTO post_mortems (run_id, assessment, explanation, next_steps) "
        "VALUES (?, ?, ?, ?)",
        (run_id, post_mortem.assessment, post_mortem.explanation, post_mortem.next_steps),
    )


def get_post_mortem(db: SQLiteNode, run_id: str) -> PostMortem | None:
    """The recorded post-mortem for *run_id*, or ``None`` if it never got one
    (the run passed, hit a checksum mismatch, or failed planning outright --
    see run_mace_loop's docstring for which statuses produce a post-mortem
    at all)."""
    row = db.query_one(
        "SELECT assessment, explanation, next_steps FROM post_mortems WHERE run_id = ?",
        (run_id,),
    )
    if row is None:
        return None
    return PostMortem(
        assessment=row["assessment"],
        explanation=row["explanation"] or "",
        next_steps=row["next_steps"] or "",
    )


def mark_all_recovered(db: SQLiteNode, run_id: str) -> None:
    """Every recorded failure in *run_id* is recovered.

    A replanned task DAG is not guaranteed to reuse the same task id for
    "retry the same thing" (that's entirely the Planner's call each time),
    so matching a specific later success back to a specific earlier failure
    by id is unreliable. This is the coarser, robust alternative mace.loop's
    replan loop actually uses: if the run ultimately finishes "passed" after
    one or more earlier iterations recorded a failure, every failure
    recorded so far in this run is marked recovered -- whatever was
    diagnosed and fixed evidently led to the run succeeding, even without
    tracing which specific task carried the fix forward.
    """
    db.execute("UPDATE failures SET recovered = 1 WHERE run_id = ?", (run_id,))


def module_status(db: SQLiteNode, run_id: str) -> list[dict]:
    """Latest pass/fail status per module with a unit_test task in *run_id*.

    Answers "status of each added module" (plan.md sec 21, Layer 3) directly
    off the tasks table every other kind already writes to -- no new table.

    A module can appear across multiple iterations (a retried task after
    triage) or under different task ids (a replanned DAG isn't guaranteed to
    reuse the same task id), so this keeps only the highest-iteration row
    per module -- that's the module's current, most-informative status, not
    its whole history. ``rowid DESC`` breaks a tie between two rows for the
    same module in the SAME iteration (two unit_test tasks targeting it at
    once) deterministically, favoring whichever was written last --
    ``ORDER BY iteration DESC`` alone leaves that case to SQLite's
    unspecified tie order.

    Deduplicates on ``spec`` (the task's real RTL file path), not the bare
    ``module`` name: two real, different modules can share a filename in
    different directories (the same reason
    :func:`mace.unit_test_scaffold.unit_test_env_name` deliberately keys on
    more than the bare stem) -- deduping on ``module`` alone would collide
    them into one entry and silently drop the other's status.
    """
    rows = db.query(
        "SELECT module, spec, task_id, iteration, passed, build_success, run_verdict "
        "FROM tasks WHERE run_id = ? AND kind = 'unit_test' AND module IS NOT NULL "
        "ORDER BY iteration DESC, rowid DESC",
        (run_id,),
    )
    seen: set[str] = set()
    result = []
    for row in rows:
        if row["spec"] in seen:
            continue
        seen.add(row["spec"])
        result.append(
            {
                "module": row["module"],
                "task_id": row["task_id"],
                "iteration": row["iteration"],
                "passed": bool(row["passed"]),
                "build_success": bool(row["build_success"]),
                "run_verdict": row["run_verdict"],
            }
        )
    return result


def failure_taxonomy(db: SQLiteNode, run_id: str | None = None) -> list[dict]:
    """Failure counts by diagnosis category, across one run or the whole db.

    Answers whether triage's diagnosis categories (mace.agents.KNOWN_DIAGNOSES)
    actually predict recovery, not just how many failures happened. diagnosis
    is recorded as free text (KNOWN_DIAGNOSES is advisory, not enforced --
    see record_failure's own docstring), so an unrecognized string gets its
    own row here rather than being silently folded into an "other" bucket.
    """
    sql = "SELECT diagnosis, COUNT(*) AS total, SUM(recovered) AS recovered FROM failures"
    if run_id is not None:
        rows = db.query(sql + " WHERE run_id = ? GROUP BY diagnosis ORDER BY total DESC", (run_id,))
    else:
        rows = db.query(sql + " GROUP BY diagnosis ORDER BY total DESC", ())
    return [
        {"diagnosis": r["diagnosis"], "total": r["total"], "recovered": r["recovered"] or 0}
        for r in rows
    ]


def all_runs(db: SQLiteNode) -> list[dict]:
    """Every recorded run's identity plus its summary() metrics, most recent
    first -- the cross-run view nothing here provided before: summary()
    answers "how did run X do" one run at a time, this answers "how has
    this db's whole history of runs gone" without hand-joining
    runs/iterations/tasks/failures at every call site.

    ``rowid DESC`` breaks a tie between two runs started in the same
    wall-clock tick (module_status's own ORDER BY has the identical issue,
    for the identical reason -- see its docstring).
    """
    runs = db.query(
        "SELECT run_id, objective, core, x_tiles, y_tiles, started_at, finished_at, status, "
        "method, task, repeat, seed "
        "FROM runs ORDER BY started_at DESC, rowid DESC",
        (),
    )
    return [{**row, **summary(db, row["run_id"])} for row in runs]


def trace_run(db: SQLiteNode, run_id: str) -> dict | None:
    """The full plan -> dispatch -> triage -> replan story for one run,
    reconstructed from the same tasks/failures/iterations/runs rows
    start_run/record_iteration/record_failure already write -- no new
    instrumentation, just a read path over data every run already
    records. This is the loop's real novel contribution (the agentic
    replan loop) made visible without hand-written SQL.

    Returns ``None`` if run_id isn't recorded (get_post_mortem's own
    missing-row convention). Otherwise
    ``{run_id, objective, core, mesh, status, iterations}``, where each
    iteration is ``{iteration, wall_s, usd, tasks, failures}`` -- tasks and
    failures are each in real recorded order (``rowid``), not task_id or
    diagnosis order, so the story reads the way it actually happened, one
    replan at a time.
    """
    run = db.query_one(
        "SELECT run_id, objective, core, x_tiles, y_tiles, status FROM runs WHERE run_id = ?",
        (run_id,),
    )
    if run is None:
        return None
    iterations = db.query(
        "SELECT iteration, wall_s, usd FROM iterations WHERE run_id = ? ORDER BY iteration",
        (run_id,),
    )
    trace_iterations = []
    for it in iterations:
        tasks = db.query(
            "SELECT task_id, kind, spec, passed, build_success, run_verdict, module "
            "FROM tasks WHERE run_id = ? AND iteration = ? ORDER BY rowid",
            (run_id, it["iteration"]),
        )
        failures = db.query(
            "SELECT task_id, diagnosis, fix, recovered FROM failures "
            "WHERE run_id = ? AND iteration = ? ORDER BY rowid",
            (run_id, it["iteration"]),
        )
        trace_iterations.append(
            {
                "iteration": it["iteration"],
                "wall_s": it["wall_s"],
                "usd": it["usd"],
                "tasks": [
                    {**t, "passed": bool(t["passed"]), "build_success": bool(t["build_success"])}
                    for t in tasks
                ],
                "failures": [{**f, "recovered": bool(f["recovered"])} for f in failures],
            }
        )
    return {
        "run_id": run["run_id"],
        "objective": run["objective"],
        "core": run["core"],
        "mesh": f"{run['x_tiles']}x{run['y_tiles']}",
        "status": run["status"],
        "iterations": trace_iterations,
    }


def summary(db: SQLiteNode, run_id: str) -> dict:
    """The five metrics the proposal promises, for one run."""
    return {
        "successful_tasks": db.query_value(
            "SELECT COUNT(*) FROM tasks WHERE run_id = ? AND passed = 1", (run_id,), default=0
        ),
        "iterations": db.query_value(
            "SELECT COUNT(*) FROM iterations WHERE run_id = ?", (run_id,), default=0
        ),
        "failures_recovered": db.query_value(
            "SELECT COUNT(*) FROM failures WHERE run_id = ? AND recovered = 1",
            (run_id,),
            default=0,
        ),
        "execution_time_s": db.query_value(
            "SELECT COALESCE(SUM(wall_s), 0) FROM iterations WHERE run_id = ?",
            (run_id,),
            default=0.0,
        ),
        # Every LLM call when the run recorded them one by one, which
        # includes the post-mortem; otherwise the per-iteration tally an
        # older run kept.
        "compute_usd": db.query_value(
            "SELECT COALESCE((SELECT SUM(usd) FROM llm_calls WHERE run_id = ?), "
            "(SELECT SUM(usd) FROM iterations WHERE run_id = ?), 0)",
            (run_id, run_id),
            default=0.0,
        ),
    }
