# Two more cache workloads, and the stale-line test

Date: 2026-12-21 and 2026-12-22  
Machine: one Azure `Standard_D4as_v4` VM (4 vCPU, 16 GB), Ubuntu 24.04, two workers with `MAKEFLAGS=-j1`, one OpenPiton checkout each  
Commit: c828145, without the cache-set rule, plus `scripts/reframe/workload_sweep.py`  
Verilator: 5.020 (Ubuntu's package), with the `verilated.mk` fix from the Troubleshooting page  
RISC-V compiler: the release named in `flake.nix`, hash checked  
Analysis: `python scripts/reframe/workload_analysis.py`

The co-design task has 106 feasible designs (`sweep.csv`, `feasible_by_rules`). 53 keep the cache-set rule: the L1D has no more sets than the L1.5. The other 53 break it. Each program ran on its own 2x2 Ariane mesh.

| Group | Programs | Runs | Passed |
|---|---|---|---|
| Keep the rule | `stream_dot.c`, `shared_table.c`, `stale_lines.c` | 159 | 159 |
| Break the rule | `stale_lines.c` | 53 | 0 |

Before the sweep, `matmul.c` ran on the default design and on its optimum. It finished at 136656750 ps and 101149250 ps, the times in `sweep.csv`, to the picosecond.

## The stale-line test

All 53 rule-breaking designs failed `stale_lines.c`. In every run all four harts read stale lines: 2, 4, 6, or 8 per hart. No run lost an update. All 53 rule-keeping designs passed.

## The best design depends on the program

Times are in thousands of clock cycles (500 ps each), over the 53 rule-keeping designs.

| Program | Best | Default | Default over best | Worst over best | Designs within 1% of the best |
|---|---|---|---|---|---|
| `matmul.c` | 202.3 | 273.3 | 1.351 | 1.46 | 2 |
| `stream_dot.c` | 334.5 | 335.0 | 1.001 | 1.44 | 3 |
| `shared_table.c` | 244.9 | 245.1 | 1.001 | 1.02 | 45 |

Each program's best design, timed on all three programs, as a multiple of that program's best time:

| Best for | Design | `matmul.c` | `stream_dot.c` | `shared_table.c` |
|---|---|---|---|---|
| `matmul.c` | L1D 16K/4, L1.5 16K/4, L2 32K/8 | 1.000 | 1.224 | 1.001 |
| `stream_dot.c` | L1D 4K/4, L1.5 4K/4, L2 64K/8 | 1.372 | 1.000 | 1.001 |
| `shared_table.c` | L1D 4K/2, L1.5 16K/4, L2 32K/8 | 1.069 | 1.271 | 1.000 |

- `matmul.c` wants the largest L1D and L1.5. `stream_dot.c` wants a 64 KB L2 and small private caches.
- The Spearman rank correlation of the designs' times is -0.18 for `matmul.c` and `stream_dot.c`, -0.08 for `matmul.c` and `shared_table.c`, and 0.34 for `stream_dot.c` and `shared_table.c`.
- `shared_table.c` changes by 2% across all designs. Its atomic updates make each round's first read of a line miss in every hart, whatever the cache sizes, so it tests correctness more than cache sizing.
- Over the three programs, the design with the lowest geometric-mean slowdown is L1D 16K/4, L1.5 16K/4, L2 32K/4: 1.060, against 1.106 for the default.

## Run notes

- A build took 242 to 257 s. A run took 24 to 70 s for `stale_lines.c`, 110 to 119 s for `shared_table.c`, and 160 to 229 s for `stream_dot.c`. The runs went from 20:23 to 02:56 PKT.
- The laptop changed network at about 22:00 PKT. SSH was cut until the firewall rule took the new address; the workers kept running.
- The VM was deleted after the files were copied. Everything it produced (both workers' CSVs and logs, `sims.log`, the setup scripts, and a sha256 list) is kept outside the repository in `~/runs/mace/azure_sweep_2026-12-21/` in WSL.

Files: `workload_sweep.csv` (one row per run: group, design, program, verdict, `sim_time` in ps, build and run seconds, and the UART output).

The two new programs are `programs/stream_dot.c` and `programs/shared_table.c`. `matmul.c` and `stale_lines.c` are in `mace/workloads/`.
