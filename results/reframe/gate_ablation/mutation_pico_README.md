# Mutation testing of the PicoRV32 gate programs

Date: 2026-12-21  
Commit: c828145  
Command (in WSL, from the repo root): `MAKEFLAGS=-j1 python scripts/reframe/mutation_pico.py --piton-root ~/runs/mace/openpiton-val --limit 60`  
Counts: `python scripts/reframe/mutation_pico.py --summary`  
Verilator: 5.020 (`/usr/bin/verilator_bin`, Ubuntu's package), read from the build's `verFiles.dat` and `VERILATOR_ROOT`

Each mutant changes one operator or constant in PicoRV32's RTL (`picorv32.v`). The mutant is built as a 2x2 mesh with `CONFIG_DISABLE_BIST_CLEAR` and must pass `addi.S`, `lw.S`, `jal.S`, `mul.S`, and `beq.S` on every tile. These are the programs of the main suite's PicoRV32 2x2 tasks. The gate stops at the first program that fails.

The script drew 100 mutants from 580 sites with seed 2026. All 100 would have taken more than 8 hours, so this batch ran a seeded random subset of 60. The unmutated design (M000) passed all five programs.

## Result

| Mutants | Build failures | Built | Killed | Survived | Score (killed / built) | 95% interval |
|---|---|---|---|---|---|---|
| 60 | 0 | 60 | 34 | 26 | 56.7% | 44.1% to 68.4% |

The interval is the Wilson score interval. The draw spreads mutants over regions and operators, so the score describes this mix and is not weighted by code size.

`addi.S` killed 25 mutants, `mul.S` 5, `jal.S` 2, `lw.S` 1, and `beq.S` 1. Of the 34 failing runs, 28 timed out and 6 hit the bad trap.

| Region | Mutants | Killed | Survived |
|---|---|---|---|
| Control | 13 | 10 | 3 |
| Decode | 9 | 5 | 4 |
| Divider | 7 | 0 | 7 |
| Load/store | 7 | 6 | 1 |
| Memory interface | 6 | 2 | 4 |
| Multiplier | 5 | 3 | 2 |
| Register file | 5 | 5 | 0 |
| ALU | 4 | 1 | 3 |
| Branch | 3 | 2 | 1 |
| Shift | 1 | 0 | 1 |

| Operator | Mutants | Killed | Survived |
|---|---|---|---|
| Swap `&` and `\|`, `&&` and `\|\|` | 14 | 9 | 5 |
| Drop `~` or `!` | 14 | 8 | 6 |
| Swap `+` and `-` | 10 | 4 | 6 |
| Invert an `if` condition | 9 | 6 | 3 |
| Flip a comparison | 8 | 4 | 4 |
| Swap a constant 0 and 1 | 5 | 3 | 2 |

The subset holds no mutant of the coprocessor port.

## Survivors

The program counters in the runs' logs show that the five programs run 11 instructions, startup code included: `addi`, `add`, `lui`, `auipc`, `beq`, `bne`, `jal`, `lw`, `lb`, `sw`, and `mul`. The classes below come from that list and from reading the RTL after the batch. `mutation_pico_survivors.csv` gives the reason for each mutant.

| Class | Count | Mutants |
|---|---|---|
| Exercised, not tested | 1 | M068 |
| Not exercised by any gate program | 19 | divider M092, M094, M095, M097, M098, M099, M100; counters M052, M053; branches and compares M022, M023, M041, M042; `sub` M039; `and`/`andi` M044; `xor` M026; shifts M064; `mulh` group M087; `ecall`/`ebreak` M030 |
| Hidden by the simulator | 1 | M011 |
| Cannot change a result in this configuration | 5 | M010, M015, M017, M058, M086 |

- M068 subtracts the store offset where the core should add it. The programs run `sw`, always with offset 0, so the fault never shows.
- M042 breaks `bgeu`, M023 breaks `blt` and `bltu`, and M022 breaks `blt`, `bltu`, and `bgeu`. The programs run only `beq` and `bne`.
- M011 drops a reset. Verilator starts every register at 0, the reset value, so the fault cannot show in these runs.
- M086 makes `mul` two steps longer and changes no result. A step-for-step model of the multiplier gave the right product for 4,121 operand pairs. That is a check by sampling; no equivalence was proved for any mutant.

Without the 5 mutants that cannot change a result, the score is 34 of 55, or 61.8% (48.6% to 73.5%). This figure depends on the classes above, which were assigned after the results were known. The headline score keeps all 60.

## The survivors with OpenPiton's instruction tests

Date: 2026-12-21 and 2026-12-22  
Command: `MAKEFLAGS=-j1 python scripts/reframe/mutation_pico_isa.py --piton-root ~/runs/mace/openpiton-val`  
Counts: `python scripts/reframe/mutation_pico_isa.py --summary`

This run was planned after the 26 survivors were known. It reran them with the rest of `piton/verif/diag/assembly/riscv/pico/`, which holds one short program per RV32IMA instruction. The rule for the set does not look at the mutants: it is every program in that directory, beyond the five, that the unmutated 2x2 design passes. That gives 41 of 49 programs. The 34 mutants killed before keep their result, since the larger gate still holds the five programs.

| Gate | Killed | Survived | Score | 95% interval |
|---|---|---|---|---|
| Five programs | 34 | 26 | 56.7% | 44.1% to 68.4% |
| Five programs and the 41 instruction tests | 51 | 9 | 85.0% | 73.9% to 91.9% |

Without the 5 mutants that cannot change a result, the second score is 51 of 55, or 92.7% (82.7% to 97.1%).

`div.S` killed 7 of the 17, `bgeu.S` 2, and `and.S`, `auipc.S`, `bge.S`, `blt.S`, `divu.S`, `lui.S`, `mulh.S`, and `sb.S` 1 each. 13 runs hit the bad trap and 4 timed out. The gate stops at the first failing program, in alphabetical order, so a later program may catch the same mutant.

| Region | Mutants | Killed by five programs | Killed with the instruction tests |
|---|---|---|---|
| Control | 13 | 10 | 10 |
| Decode | 9 | 5 | 8 |
| Divider | 7 | 0 | 7 |
| Load/store | 7 | 6 | 7 |
| Memory interface | 6 | 2 | 2 |
| Multiplier | 5 | 3 | 4 |
| Register file | 5 | 5 | 5 |
| ALU | 4 | 1 | 4 |
| Branch | 3 | 2 | 3 |
| Shift | 1 | 0 | 1 |

The 9 that still survive:

- M010, M015, M017, M058, and M086 cannot change a result in this configuration.
- M011 is hidden by the simulator.
- M052 and M053 are in the cycle and instruction counters, and M030 is in the `ecall` and `ebreak` decode. No program covers them.

### The 8 programs left out

`python scripts/reframe/pico_left_out.py` ran the 8 on a 1x1 mesh of the unmutated core (`mutation_pico_left_out.csv`).

- The 7 atomic tests (`amoadd`, `amomax`, `amomaxu`, `amomin`, `amoor`, `amoswap`, `amoxor`) fail on 2x2 and pass on 1x1. Every tile runs the same program, and the operand is one word that all tiles write.
- `simple.S` times out on both. `piton/tools/bin/rv32_as` takes the good-trap address from a `pass` label, and `simple.S` has none, so the testbench cannot see it pass.

So the larger gate covers 2 of the 9 atomic operations on this mesh: `amoand_w.S` and `amominu_w.S` are among the 41. The batch of 60 holds no mutant of the atomic code. The list of 100 has one, M024, and the batch did not draw it.

## The 40 mutants that were never run

Date: 2026-12-22  
Machine: one Azure `Standard_D4as_v4` VM, Ubuntu 24.04, three workers with `MAKEFLAGS=-j1`, one OpenPiton checkout each, with the laptop's Verilator 5.020 (`verilated.mk` with the same fix) and Ubuntu's `gcc-riscv64-unknown-elf` 13.2.0  
Command: `MAKEFLAGS=-j1 python scripts/reframe/mutation_pico_unseen.py --piton-root ~/op0 --out ~/out --worker 0 --workers 3`  
Counts: `python scripts/reframe/mutation_pico_unseen.py --summary --out <directory of the worker files>`

The 41 instruction tests were added after the survivors of the 60 were known, so the 60 cannot measure them fairly. The list of 100 holds 40 more mutants, ranks 61 to 100, which neither the tests nor the rule that chose them had seen. Each ran one gate: the five programs in suite order, then the 41 tests in alphabetical order. A mutant that one of the five kills stops there, so one run gives both scores.

Each worker first ran the unmutated design through all 46 programs (row M000). All three passed.

| Gate | Killed | Survived | Score | 95% interval |
|---|---|---|---|---|
| Five programs | 12 | 28 | 30.0% | 18.1% to 45.4% |
| Five programs and the 41 instruction tests | 26 | 14 | 65.0% | 49.5% to 77.9% |

All 40 built. `addi.S` killed 7 and `mul.S` 5; of the 41 tests, `lui.S` killed 4, `amoand_w.S` 3, `div.S` 2, and `slli.S`, `mulh.S`, `mulhu.S`, `remu.S`, and `xor.S` 1 each. 14 runs timed out and 12 hit the bad trap.

| Region | Mutants | Killed by five programs | Killed with the instruction tests |
|---|---|---|---|
| Decode | 11 | 3 | 4 |
| Memory interface | 5 | 1 | 2 |
| Control | 4 | 2 | 2 |
| Multiplier | 4 | 2 | 4 |
| Shift | 4 | 0 | 4 |
| Coprocessor port | 3 | 1 | 1 |
| Divider | 3 | 0 | 3 |
| Load/store | 3 | 1 | 3 |
| Branch | 2 | 2 | 2 |
| ALU | 1 | 0 | 1 |

The 14 survivors, by reading the RTL after the run:

| Class | Count | Mutants |
|---|---|---|
| Cannot change a result in this configuration | 9 | M004, M006 (coprocessor-port values the core reads only when a unit is ready); M008, M009 (registers of the compressed-ISA logic, which is off); M033, M034, M035, M036, M037 (reset values of decode flags, which the first decode overwrites) |
| Hidden by the simulator | 1 | M012 (drops the reset of `mem_valid`; Verilator starts it at 0) |
| Not exercised by any program | 4 | M002 (the reset that a write to address 0xffffffff triggers); M027, M028 (counter reads); M077 (the misaligned-access trap; every program's accesses are aligned) |

Without the 9 that cannot change a result, the scores are 12 of 31 (38.7%, 23.7% to 56.2%) and 26 of 31 (83.9%, 67.4% to 92.9%). These classes were assigned after the results were known; the headline scores keep all 40.

The 40 hold more constant swaps than the 60 (15 against 5), and 7 of the 9 are constant swaps. On all 100 mutants the scores are 46 of 100 (46.0%, 36.6% to 55.7%) with the five programs and 77 of 100 (77.0%, 67.8% to 84.2%) with the 46, but the 60 among them are the ones the tests were chosen after.

### Run notes

- The first start failed its control. For PicoRV32, MACE compiles with Ubuntu's `riscv64-unknown-elf-gcc` from `/usr/bin`, and the VM did not have it. `rv32_as` wrote an empty image, and the testbench reported a timeout on every tile. Installing the laptop's package versions fixed it, and the VM then assembled `addi.S` into the laptop's image byte for byte. The failed control rows are kept with the VM's files.
- A mutant took 115 to 217 s.
- The VM's files (worker CSVs and logs, `sims.log`, the setup scripts, package versions, and a sha256 list) are kept outside the repository in `~/runs/mace/azure_mut/vm_2026-12-22/` in WSL.

## Tile 0 alone

A tile-0 finish mask (R2) would also have rejected all 34 killed mutants. Every tile has the same core and runs the same program, so a fault in the core shows on every tile. This experiment therefore measures how much of the core the gate programs test. The stalled-tile sweep (`tile_sweep_README.md`) measures what checking every tile adds.

The tile-0 verdicts come from the transcripts of the full-mask runs; no tile-0 run was made. In the 28 timeouts no tile finished. In 5 of the 6 bad-trap runs tile 0 hit the bad trap. In the sixth, M083, tile 1 hit it first; the testbench fails a run on any tile's bad trap, whatever the finish mask, and tile 0's own result was not seen.

## Run notes

- A mutant took 2 to 23 minutes, 5.5 at the median. Other jobs used the laptop at the same time.
- The batch was paused after 9 mutants and resumed. M083's first build was cut off by the pause; it has one row, from its rerun.
- The laptop slept for about an hour during M099. The recorded times leave the sleep out.
- No fault touched `piton/verif/` or a gate program, and `picorv32.v` was restored after each mutant.

## The gate with the store tests on one tile

Date: 2026-12-22  
Commit: 770d651  
Command (in WSL, from the repo root): `MAKEFLAGS=-j1 python scripts/reframe/mutation_pico_one_tile.py --piton-root ~/runs/mace/openpiton-val`  
Counts: `python scripts/reframe/mutation_pico_one_tile.py --summary`

The re-check of the accepted designs (`pico_recheck_README.md`) found that `sb.S`, `sh.S`, `sw.S`, `amoand_w.S`, and `amominu_w.S` store to words that every tile shares. Commit 04b726e moved them into `OPENPITON_PICO_ONE_TILE_TESTS`, so a 2x2 gate now runs the five programs and 36 of the 41 tests. The rest keep their order, so a mutant that another program failed first keeps its result. One of the moved tests had failed four mutants first: M068 (`sb.S`, among the 60) and M013, M071, and M072 (`amoand_w.S`, among the 40). This run sent each through MACE's own gate path with the new 2x2 gate.

Two controls passed first: the unmutated design on 2x2 with its 41 programs, and on 1x1 with all 53, the 12 one-tile tests among them.

All four mutants survived.

| Mutants | Killed with the 41 tests | Killed with the 36 | Score now | 95% interval now |
|---|---|---|---|---|
| The 60 | 51 | 50 | 83.3% | 72.0% to 90.7% |
| The 40 | 26 | 23 | 57.5% | 42.2% to 71.5% |
| All 100 | 77 | 73 | 73.0% | 63.6% to 80.7% |

Without the mutants that cannot change a result, the scores are 50 of 55 (90.9%, 80.4% to 96.1%) on the 60 and 23 of 31 (74.2%, 56.8% to 86.3%) on the 40. The five-program scores do not change.

M068 subtracts the immediate from a store's address (line 1944, `cpu_state_stmem`). M071 and M072 invert two conditions of the atomic state (lines 1961 and 1970, `cpu_state_amo`). M013 inverts the condition under which the memory interface latches a look-ahead address (line 593). None of the 41 programs a 2x2 gate now runs checks a value it stored or runs an atomic instruction. Each test's pass macro writes to the console address, and no test reads that address back. A 1x1 gate still runs all 12 one-tile tests.

- The laptop slept for about 1 h 40 min during M013. The recorded times leave the sleep out.
- Other jobs used the laptop at the same time. A mutant took 313 to 656 s.

## Per-tile store and atomic tests

Date: 2026-12-23  
Commit: 51c14a6  
Machine: one Azure `Standard_D4as_v4` VM, set up as for the 40 above, three workers with `MAKEFLAGS=-j1`  
Command: `MAKEFLAGS=-j1 python scripts/reframe/mutation_pico_tile_tests.py --piton-root ~/op0 --out ~/out --worker 0 --workers 3`  
Counts: `python scripts/reframe/mutation_pico_tile_tests.py --summary`

Commit f9c51cd ends a mesh's gate with two tests of MACE's own, `pico_tile_stores.S` and `pico_tile_amo.S` in `mace/workloads/`. A PicoRV32 tile has no ID register, so each tile takes a slot number from a shared counter with `amoadd.w` and works only in its own 64-byte slot. The stores test stores bytes, halfwords, and words at offsets across the slot and loads each back, and checks that a narrow store changes only its own bytes. The atomic test runs the nine RV32A operations, checks each old value and new value, and checks that no two tiles drew the same slot. A 2x2 gate is now 43 programs.

The unmutated design passed every gate it ran: 43 of 43 programs on 2x2 (once per worker), 4x2, and 4x4, where OpenPiton's store tests fail, and on 1x1 the 53 programs with the two tile tests.

All four mutants that the gate missed without OpenPiton's store and atomic tests failed `pico_tile_stores.S`. M068 and M013 hit the bad trap. M071 and M072 timed out: they change only the atomic state, and the stores test's only atomic instruction is its `amoadd.w`.

| Mutants | Killed with the 41 tests | Killed with the 36 | Killed with the 36 and the tile tests | Score now | 95% interval now |
|---|---|---|---|---|---|
| The 60 | 51 | 50 | 51 | 85.0% | 73.9% to 91.9% |
| The 40 | 26 | 23 | 26 | 65.0% | 49.5% to 77.9% |
| All 100 | 77 | 73 | 77 | 77.0% | 67.8% to 84.2% |

The other 23 survivors did not run the tile tests. By their classes above, each one cannot change a result, is hidden by the simulator, or sits in the counters, the misaligned-access trap, `ecall` and `ebreak`, or the reset that a write to 0xffffffff triggers.

- The 4x4 run took 1384 s, its build 407 s. Every other row took 84 to 398 s.
- The VM's files (worker CSVs and logs, setup log, package versions, and a sha256 list) are kept outside the repository in `~/runs/mace/azure_tile/vm_2026-12-23/` in WSL.

Files: `mutation_pico_mutants.csv` (all 100 mutants: file, line, original, mutated, rank), `mutation_pico.csv` (one row per mutant run), `mutation_pico_summary.csv` (counts, scores, and intervals per region and operator), `mutation_pico_survivors.csv` (class and reason per survivor), `mutation_pico_isa.csv` (one row per survivor rerun with the instruction tests), `mutation_pico_isa_programs.json` (the programs and their verdicts on the unmutated design), `mutation_pico_left_out.csv` (the 8 programs left out, on one tile), `mutation_pico_unseen.csv` (the 40 unseen mutants and the three controls), `mutation_pico_one_tile.csv` (the four mutants rerun with the store tests on one tile, and the two controls), `mutation_pico_tile_tests.csv` (the four mutants and the controls with the per-tile tests).
