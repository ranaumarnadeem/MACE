# Line coverage of PicoRV32 under the gate programs

Date: 2026-12-22  
Commit: c828145  
Command (in WSL, from `scripts/reframe`): `MAKEFLAGS=-j1 python coverage_pico.py --piton-root ~/runs/mace/openpiton-val --keep ~/runs/mace/coverage_pico`  
Verilator: 5.020 (`/usr/bin/verilator_bin`), built with `--coverage-line`; merged with `/usr/bin/verilator_coverage --write-info`

The design is the unmutated 2x2 PicoRV32 mesh of the mutation runs (`mutation_pico_README.md`), with `CONFIG_DISABLE_BIST_CLEAR`. It ran the 46 programs of the unseen-mutant gate: the five gate programs, then the 41 instruction tests. Each program ran on its own and passed. The build and all 46 runs took 226 s. A line counts as covered when any tile ran it.

| Code | Lines | Five programs | All 46 programs |
|---|---|---|---|
| `picorv32.v`, the code this configuration uses | 645 | 471 (73.0%) | 561 (87.0%) |
| `picorv32.v`, every line Verilator instruments | 1,196 | 680 (56.9%) | 780 (65.2%) |
| Whole 2x2 design, every RTL file | 18,896 | 10,739 (56.8%) | 11,607 (61.4%) |

The first row uses the line ranges of `mutation_pico.py` (`REGIONS` minus `DEAD` and `DEAD_TOKENS`), which were fixed before any mutant ran. The second row also counts code that the configuration's parameters turn off, such as the IRQ logic, the PCPI port, and compressed instructions; Verilator instruments it anyway.

The 84 lines of used code that no program runs fall in a few groups:

- the trap state and every path into it: illegal instructions, `ecall` and `ebreak`, misaligned accesses, and the coprocessor timeout;
- the decode of the 7 atomic operations whose tests were left out of the 2x2 gate;
- the cycle and instruction counters;
- the reset that a write to address 0xffffffff triggers;
- the `ld_rs2` state and its branches.

## Coverage and the mutants

`coverage_pico_mutants.csv` joins the 100 mutants of the two mutation runs to these counts. With all 46 programs:

| The mutant's line | Mutants | Killed | Survived |
|---|---|---|---|
| Has a nonzero count | 89 | 71 | 18 |
| Has a zero count, or no count | 11 | 6 | 5 |

Of the 18 that ran and survived, 13 cannot change a result (M004, M006, M008, M009, M010, M015, M017, M033 to M037, M086). The other 5 sit on lines that run while the behavior they change is never checked: the counter decode (M027, M028, M053), the `ecall` and `ebreak` decode (M030), and the misaligned-access check (M077).

Line coverage and the mutation score measure different things. 87% of the used lines ran, and 14 of the 40 unseen mutants still survived.

Two limits of Verilator's line counts affect single mutants:

- Continuous assignments (`assign`, and `wire` with an initial value) get no line count. M007, M038, and M082 sit on such lines and were killed.
- An `if` line can carry the count of its implicit `else` path. Line 586 has a count of 0 while the statement it guards, line 587, ran 18,768 times. A mutant that inverts such a condition makes a path run that never ran before, as M001, M049, and M057 did.

Files: `coverage_pico.csv` (lines covered for the five programs, for all 46, and for each program alone), `coverage_pico_mutants.csv` (per mutant: line, whether Verilator counts it, whether it ran under each gate, and whether the mutant was killed), `coverage_pico_five.info` and `coverage_pico_all.info` (lcov records of `picorv32.v`). The 46 `coverage.dat` files and the whole-design `.info` files are kept outside the repository in `~/runs/mace/coverage_pico/` in WSL.
