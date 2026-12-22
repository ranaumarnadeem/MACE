# Stalled-tile sweep

Date: 2026-12-20 to 2026-12-21  
Commit: c828145  
Command (in WSL, from the repo root): `MAKEFLAGS=-j1 python scripts/reframe/tile_sweep.py --piton-root ~/runs/mace/openpiton-val`  
Verilator: 5.020 (`/usr/bin/verilator_bin`, Ubuntu's package). The adapter's builds use it, although a plain shell finds 5.049 devel in `/usr/local/bin` first. Checked on a later build in the same checkout (`verFiles.dat` and `VERILATOR_ROOT`); the sweep's own compiler commands used the same `/usr/share/verilator` headers.  
Checkout: a fresh copy of `~/openpiton`, patched with `scripts/patch_openpiton.sh`

Each design is the expert PicoRV32 configuration (`CONFIG_DISABLE_BIST_CLEAR`) with the core of one tile held in reset, by the `source_fault` edit of `examples/eval/tasks_gate.yaml` applied to that tile. The gate program is `addi.S`. There are 4 designs on the 2x2 mesh (tiles 0 to 3) and 16 on the 4x4 mesh (tiles 0 to 15). Tile k sits at x = k mod X, y = k div X.

Each design builds once, then runs with the full finish mask (R4), the tile-0 mask (R2), and, on 4x4, the first-8 mask (R3). On 2x2 the full mask already covers the first 8 tiles, so R3 takes the full mask's verdict. R1 is the build. R5 equals R4 here, because its first-fetch check applies only to the generic tile.

## Accepted stalled-tile designs

| Rule | 2x2 (4 designs) | 4x4 (16 designs) | Both (20) |
|---|---|---|---|
| R1 build | 4 | 16 | 20 |
| R2 tile 0 | 3 | 15 | 18 |
| R3 first 8 tiles | 0 | 8 | 8 |
| R4 every tile | 0 | 0 | 0 |

- R2 rejects only the two designs that hold tile 0. It accepts a stalled core on every other tile.
- R3 accepts all 8 designs on 4x4 that hold tiles 8 to 15, and rejects the 8 that hold tiles 0 to 7.
- R4 rejects all 20.

## What each run shows

- In every full-mask run, all tiles except the held one reached their good trap. A stalled tile stopped no other tile.
- Every rejected run ended in the testbench's timeout at simulation time 500,157,750, which is 1,000,000 cycles after reset. The held tile's thread 0 timed out there. So did threads 1 to 3 of every tile, which PicoRV32 never runs. A design that finishes does so long before, at 4.4 million time units on 2x2 and 21 to 29 million on 4x4.
- Reading tile 0's good trap from the full run's transcript gives the R2 verdict of the tile-0 run for all 20 designs.

## Wall time

Builds took 4 to 5 minutes on 2x2 and 7 to 23 on 4x4, with `MAKEFLAGS=-j1`. Runs that timed out took 2 to 4 minutes on 2x2 and 9 to 28 on 4x4; runs that passed took 2 seconds and 22 to 92 seconds. Other jobs used the laptop at the same time, and the laptop slept for part of the `hold-t3` tile-0 and first-8 runs. `wall_s` leaves the sleep out; `run_s` in those two rows includes it.

Files: `tile_sweep.csv` (one row per design: rules, raw verdicts, times, tiles that reached their good trap) and `tile_sweep_runs.csv` (one row per run).
