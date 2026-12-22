% Copyright (c) 2026 Rana Umar Nadeem, Samrah Mumtaz, Muhammad Imran

# Running the Loop

A frozen `MaceSpec` from `mace/spec.py` describes a loop run.
`examples/mace_end_to_end.py` and `mace shell` each build one and pass it to `mace.orchestrator.run_mace_loop`.

## MaceSpec

| Field | Default | Rule |
|---|---|---|
| `workloads` | required | Non-empty tuple of gate workload file names. |
| `objective` | required | Non-empty text for the planner. |
| `core` | `"ariane"` | `"ariane"`, `"sparc"`, `"pico"`, or `"generic"`. |
| `target_mesh` | `(1, 1)` | `(x_tiles, y_tiles)`, each from 1 to 256. |
| `budget` | `Budget()` | Stop conditions; see below. |
| `coverage` | `False` | Adds Verilator line coverage to every `config` and `workload` build; see [Code Coverage](Code_Coverage.md). |
| `rtl_timeout` | `None` | OpenPiton's `TIMEOUT` limit, which caps a gate workload's simulation at this many cycles; `None` uses `RECOMMENDED_RTL_TIMEOUT` (1,000,000). Larger meshes need more. |
| `max_cycle` | `None` | The most cycles a gate workload's simulation may take before it ends with verdict `maxcycles`; `None` keeps OpenPiton's limit. |
| `workload_args` | `()` | `(program, finish_mask, run_args)` entries that give a gate workload its own finish mask, in hex digits, and extra `sims` run options starting with `-`, as OpenSPARC T1's multi-thread diags need. |
| `core_descriptor` | `""` | The core descriptor's YAML file, required for `core="generic"` and refused for the other cores; see [Generic Tile](../05_mace_cores/generic.md). |

`target_mesh` sets `x_tiles` and `y_tiles` for every `config` and `workload` build.
The planner sees the mesh in its prompt but cannot change it.

## Gate workloads

A `config` or `workload` task runs one build, with no LLM call of its own by default: the fast path, one of the [Fixed Checks](../03_mace_design/fixed_checks.md), turns task calls off because their replies change nothing that is built.
If the build succeeds, the task simulates each entry of `workloads` in order on that build.
It passes when every one reports `pass`, and it stops at the first that does not.
The run passes as soon as one task's design passes every gate workload, even if another task of the plan failed.
A `unit_test` task builds a standalone testbench for one RTL module and is gated on that build alone.

`mace/workloads/` holds six RISC-V C gate programs:

| Workload | Check |
|---|---|
| `barrier_atomic.c` | Every hart adds to one shared atomic counter between two barriers, then every hart checks that the count equals the number of harts. |
| `producer_consumer.c` | Hart 0 publishes values behind per-slot ready flags; the highest-numbered hart reads and checksums them. |
| `scatter_gather.c` | Each hart writes its ID plus one to its own slot; after a barrier, every hart gathers and checksums the array. |
| `matmul.c` | The harts share out the rows of a 16x56 by 56x56 matrix product, and every hart checks each element it computes against a closed form. For every row, a hart walks all of the 12.25 KB second matrix, which is larger than the default L1D, so the co-design searches use it. |
| `matmul_scaled.c` | Each hart multiplies its own four rows by the same 56x56 matrix, so the work grows with the hart count. It stores each element on its stack, reads it back, and checks it against a closed form. Each hart prints the `mcycle` values at the start and end of its work. |
| `stale_lines.c` | Each hart loads its own lines, evicts them from the L1.5 with conflicting loads, and lets the next hart update them; a plain load must then return the new value. |

The loop runs `stale_lines.c` by itself, after the listed workloads, on every multi-tile Ariane design whose caches differ from the defaults.
The other programs share data through atomics, which the L2 serves, or share none, so they can pass on a design whose L1D keeps old values.

A PicoRV32 design also runs OpenPiton's own PicoRV32 tests after the listed workloads, except any that the workloads already name.
They come from `piton/verif/diag/assembly/riscv/pico` in the checkout, one per instruction, and `OPENPITON_PICO_TESTS` in `mace/workloads.py` names the 41 that every tile of a mesh can run at once.
A one-tile design also runs the 12 tests in `OPENPITON_PICO_ONE_TILE_TESTS`: the 9 atomic tests and `sb.S`, `sh.S`, and `sw.S`.
Each of them stores to fixed words, and every tile runs the same program, so on a mesh a tile can load a value that another tile stored.
On the unmodified core, `sb.S` and `sh.S` fail on 4x2, and those two with `sw.S` and `amominu_w.S` on 4x4.
`simple.S` never runs: it has no `pass` label, so it cannot reach the good trap.
None of the 41 checks a stored value or runs an atomic instruction, so a mesh then runs MACE's `pico_tile_stores.S` and `pico_tile_amo.S` from `mace/workloads/`.
A PicoRV32 tile has no ID register, so in these each tile takes a slot number from a shared counter with `amoadd.w` and stores and updates only words in its own 64-byte slot.
The unmodified core passes them on 1x1, 2x2, 4x2, and 4x4.
Mutation testing of `picorv32.v` on 2x2 measured what the tests add: of 40 seeded faults, `addi.S`, `beq.S`, `jal.S`, `lw.S`, and `mul.S` killed 12, and the whole 2x2 gate at least 26.
Set `openpiton_tests: false` on a suite task, or pass `-no_openpiton_tests` to the shell's `run`, for a faster gate without them.

A hart that finds a wrong value returns nonzero and ends at the bad trap, so a run passes only when every hart saw the right result.
Only hart 0 prints, except in `matmul_scaled.c`, where every hart prints one line in hart order, and in `stale_lines.c`, where each hart that read an old value reports it.

Before any LLM call or checkout access, `run_mace_loop` checks these files against `mace/workloads/CHECKSUMS` and stops with status `checksum_mismatch` on any difference.
Update `CHECKSUMS` when you add or change a workload; `sha256sum -c CHECKSUMS` in `mace/workloads/` checks it.

The loop adds `mace/workloads/` to the diag directories `sims` searches, so OpenPiton's own diags still resolve by name.
Use `addi.S` for PicoRV32, which has an assembler but no C compiler in OpenPiton.
The C workloads use RISC-V inline assembly and do not run on OpenSPARC T1.

## Simulation limits

OpenPiton's testbench ends a simulation that has not passed in one of two ways.
Its `TIMEOUT` check fails a thread slot that goes `-rtl_timeout` cycles without retiring an instruction.
Each Ariane or PicoRV32 tile has four thread slots, and three of them never retire, so a run fails with `TIMEOUT` once it lasts that many cycles.
Its cycle limit ends a run after `-max_cycle` cycles with verdict `maxcycles`.

Each loop simulation runs with `-rtl_timeout` set to the spec's `rtl_timeout`, or to 1,000,000 (`RECOMMENDED_RTL_TIMEOUT` in `mace/workloads.py`) when that is `None`.
OpenPiton's own default is 50,000 cycles.
When the spec sets `max_cycle`, each simulation also runs with `-max_cycle`; otherwise OpenPiton's testbench ends a Verilator simulation after 1,500,000 cycles.
A run stops at the lower limit, so an `rtl_timeout` above 1,500,000 needs a `max_cycle` as well.
No command-line flag sets either field: build the spec in Python, or set them on a task of the [evaluation suite](../06_mace_evaluation/harness.md).

## Budget

| Field | Default | Cap |
|---|---|---|
| `max_iterations` | `10` | Plan, execute, and triage cycles. |
| `max_usd` | `20.0` | Summed cost in USD of the run's planner, task, and triage calls. |
| `max_wall_s` | `3600` | Wall-clock seconds since the checksum check. |

The caps are independent and must be positive.
The loop checks them before each iteration, so a started iteration always finishes.
A run that uses all its iterations without a pass ends with status `budget_exceeded`.
[LLM Backends](LLM_Backends.md) explains how each backend reports cost.

## Planner directives

The planner replies with footer lines: `TASK:` lines form the DAG, and `CACHES:` and `CONFIG_RTL:` lines change one task's build.

```text
TASK: <id> | deps=<comma-separated task ids, or empty> | kind=config|workload|unit_test|rtl | <short instruction>
CACHES: <task id> | <name>=<size>,<associativity> ...
CONFIG_RTL: <task id> | <FLAG1> <FLAG2> ...
```

Task LLM calls get no tools, except a testbench editor for `unit_test` tasks and, with `LoopOptions(rtl_edits=True)`, an RTL editor for `rtl` tasks. An `rtl` task can change files under `piton/design/`, never the testbench or monitors under `piton/verif/`; see [Parallel Task Execution](../03_mace_design/task_execution.md). Otherwise only these directives change a task's build.
`CACHES:` accepts `l1i`, `l1d`, `l15`, and `l2`, with defaults `l1i=16384,4 l1d=8192,4 l15=8192,4 l2=65536,4`.

### CONFIG_RTL

`CONFIG_RTL:` adds RTL defines to one task's build as `-config_rtl=<FLAG>` arguments to `sims`.
They extend the default `MINIMAL_MONITORING` and never replace it.
Each flag must match `^[A-Z][A-Z0-9_]*$`.
The parser drops other tokens and merges several lines for one task.

- Nothing checks a define against the RTL, so an unknown define is accepted and costs a full build.
- A task also builds with the defines of every task it depends on, directly or through other tasks. `CACHES:` overrides stay with the task they name.
- The planner can request a define named in the objective or in triage feedback. Name `CONFIG_DISABLE_BIST_CLEAR` in a PicoRV32 objective.

## Driving the loop from Python

```python
import ray

from mace.llm import make_llm
from mace.metrics import open_db, summary
from mace.orchestrator import run_mace_loop
from mace.spec import Budget, MaceSpec

ray.init(address="local", resources={"openpiton": 1, "vertex_creds": 1}, include_dashboard=False)
spec = MaceSpec(
    workloads=("barrier_atomic.c",),
    objective="Verify the barrier_atomic.c gate workload passes on a 2x2 mesh.",
    core="ariane",
    target_mesh=(2, 2),
    budget=Budget(max_iterations=3),
)
llm = make_llm("vertex", model="gemini-2.5-flash")
db = open_db("/home/you/MACE/runs/mace_end_to_end.db", ray_placement=False)
result = run_mace_loop(("/home/you/openpiton",), spec, llm, db)
print(result.run_id, result.status, summary(db, result.run_id))
```

Declare one `openpiton` and one `<backend>_creds` resource per checkout, and set `GOOGLE_CLOUD_PROJECT` for Vertex.
`result.post_mortem` holds the post-mortem of a run that ended `failed` or `budget_exceeded`.
[Results and Metrics](Results_and_Metrics.md) lists the statuses.
