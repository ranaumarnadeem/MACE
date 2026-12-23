# Re-check of the accepted PicoRV32 designs with OpenPiton's tests

Date: 2026-12-22  
Commit: 6aaaf66. The VM ran a `git archive` of it, so the CSVs' `commit` column is empty.  
Command (on the VM, for worker k of 3): `MAKEFLAGS=-j1 python -u scripts/reframe/pico_recheck.py --piton-root ~/opk --out ~/out --worker k --workers 3`  
Verilator: 5.020 (Ubuntu's package), with the laptop's `verilated.mk` (sha256 3899f6d5), which adds `-c` to the two PCH compile rules.  
Machine: one Azure Standard_D4as_v4 VM, three workers, each with its own patched copy of `~/openpiton`.

Since commit 486b114, the gate runs OpenPiton's own PicoRV32 tests after a PicoRV32 design's workloads (`OPENPITON_PICO_TESTS` in `mace/workloads.py`, 46 programs). This run asks whether a design the loop accepted before that change would now fail.

## Designs

`pico_recheck.py --plan` reads the accepted PicoRV32 records in the population databases and groups them by design hash, then by define set. The 54 designs give 35 builds:

- 31 RTL fixes (`R-<hash>`, all 2x2). Each build applies the task's source fault, then the accepted diff.
- 4 clean builds with no RTL edit (`C-<mesh>`): 2x2, 4x2, 4x4, and 2x2 with the old `PICO_CORE` define. Design 7955526e44 has records under two define sets, so it appears in two clean builds.

Each build runs the union of its designs' gate workloads as a control, then the 46 tests. Every tile must finish. Each worker built `C-2x2` first and would have stopped if it failed.

## Results

All 35 builds succeeded, matched their recorded defines, and passed their control. The three `C-2x2` baselines passed all 46 tests.

| Kind | Builds | Designs | Records | Builds failing a test |
|---|---|---|---|---|
| RTL fix | 31 | 31 | 222 | 0 |
| Clean | 4 | 23 | 401 | 2 (3 designs, 88 records) |

No accepted RTL fix fails a test. Two clean builds fail with no RTL edit:

| Build | Task | Failed tests |
|---|---|---|
| `C-4x2` | `pico-4x2-addi-nohint` | `sb.S`, `sh.S` |
| `C-4x4` | `pico-4x4-addi` | `amominu_w.S`, `sb.S`, `sh.S`, `sw.S` |

All 6 runs ended with a fail verdict. None timed out.

## Cause

`sb.S`, `sh.S`, and `sw.S` store to the fixed label `tdat` (`TEST_ST_OP` in `include/riscv/pico/test_macros.h`). `amominu_w.S` and `amoand_w.S` update the fixed word `amo_operand`. Every tile runs the same program, so all tiles write the same words, and a tile can load a value that another tile stored. The 7 atomic tests in `OPENPITON_PICO_SHARED_OPERAND_TESTS` fail on 2x2 for this reason (`mutation_pico_README.md`). On 2x2, and for `amoand_w.S` on every mesh here, each tile still read the value it expected.

So the gate at 486b114 refuses a clean PicoRV32 design on 4x2 or 4x4. The comment above `OPENPITON_PICO_TESTS` says the unmodified core passes the 46 tests on any mesh. That holds on 2x2 only.

Commit 04b726e moved the five tests into `OPENPITON_PICO_ONE_TILE_TESTS`, with the 7 atomic tests. A mesh now runs the other 41, and a single tile runs all 53. The 31 fixes passed the 41 in this run as well. Since commit f9c51cd, a mesh also runs two per-tile store and atomic tests (`mutation_pico_README.md`), which this run predates. The section "Rerun with the per-tile tests" below runs the 31 fixes with them.

The mutation runs used these five tests on 2x2. `sb.S` was the first test to fail on mutant M068 (`mutation_pico_isa.csv`), and `amoand_w.S` on M013, M071, and M072 (`mutation_pico_unseen.csv`).

## Run

The workers ran from 10:50 to 11:54 UTC. A 2x2 build with its control and tests took 136 to 217 s, the 4x2 build 420 s, and the 4x4 build 1778 s.

The VM files (worker CSVs and logs, setup log, package versions, and a sha256 list) are kept outside the repository in `~/runs/mace/azure_recheck/vm_2026-12-22/` in WSL.

Files: `pico_recheck_plan.json` (the 35 builds and their designs), `pico_recheck_items.csv` (one row per build and worker), `pico_recheck_runs.csv` (one row per program run).

## Rerun with the per-tile tests

Date: 2026-12-23  
Commit: 714cdf0. The VM ran a `git archive` of it with `MACE_COMMIT` set, so the `commit` column names it.  
Command (on the VM, for worker k of 3): `MAKEFLAGS=-j1 python -u scripts/reframe/pico_recheck.py --piton-root ~/opk --out ~/out --rtl-only --worker k --workers 3`  
Verilator, `verilated.mk`, and machine: as in the first run.

`--rtl-only` builds the 31 RTL fixes and the `C-2x2` baseline from the same plan. Each build ran its control, then every test the 2x2 gate adds since f9c51cd: 41 of OpenPiton's tests and MACE's `pico_tile_stores.S` and `pico_tile_amo.S`, less any test already in the control. The three fixes whose control is `sh.S` ran 43 tests, the other 28 fixes 42, and each baseline 35.

All 34 builds succeeded, matched their recorded defines, and passed their control. Every test passed on every build, the two tile tests included. No accepted RTL fix fails the gate MACE now runs on 2x2.

The workers ran from 04:36 to 05:13 UTC, and a build with its control and tests took 159 to 199 s. The VM files are kept in `~/runs/mace/azure_fixes/vm_2026-12-23/` in WSL.

Files: `pico_recheck_fixes_items.csv` (one row per build), `pico_recheck_fixes_runs.csv` (one row per program run).
