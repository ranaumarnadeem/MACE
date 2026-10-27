# Generic-tile failure taxonomy

Date: 2026-10-27  
Commit: 2e7ac56  
Command: `python scripts/reframe/generic_taxonomy.py` (in WSL, from the repo root)

Inputs: `runs/eval_backup/vm5/small/generic_v4.db`, `generic_v5.db`, `vm5/local/generic_v6.db` and `p5/l2.db` (the minimal loop, `retry_agent_rtl`); the latest run of each (task, method, repeat).

`generic_v6.db`, method `mace`: 32 runs, 19 failed (status `budget_exceeded`).

| failed-run pattern | runs |
|---|---|
| mixed: wrapper build error, no core fetched | 6 |
| every iteration: wrapper build error | 5 |
| every iteration: no core fetched | 2 |
| mixed: wrapper build error, fetched, never finished | 2 |
| mixed: wrapper build error, no core fetched, build timeout | 1 |
| mixed: fetched, never finished, wrapper build error | 1 |
| mixed: wrapper build error, no core fetched, fetched, never finished | 1 |
| every iteration: fetched, never finished | 1 |

`l2.db`, method `retry_agent_rtl` (the minimal loop, 2x2): 20 runs, 11 failed.

| failed-run pattern | runs |
|---|---|
| mixed: no core fetched, wrapper build error | 8 |
| mixed: wrapper build error, no core fetched | 2 |
| mixed: no core fetched, fetched, never finished | 1 |

Runs longer than the 3-hour budget (the laptop was asleep; they are in the tables as they ended): v6 integrate-ibex-4x4 #3 (63459 s), v6 integrate-picorv32_wb-2x2 #5 (11159 s).

## Ibex: the value given to `fetch_enable_i`

Ibex's `fetch_enable_i` is a 4-bit multi-bit boolean. The final wrapper of each Ibex run:

| db | mesh | repeat | status | `fetch_enable_i` |
|---|---|---|---|---|
| v4 | 2x2 | 1 | passed | `fetch_enable_ibex` |
| v4 | 2x2 | 2 | passed | `ibex_pkg::IbexMuBiOn` |
| v4 | 2x2 | 3 | budget_exceeded | `ibex_pkg::mu_bi_e::IbexMuBiOn` |
| v4 | 2x2 | 4 | budget_exceeded | `(not set)` |
| v4 | 2x2 | 5 | budget_exceeded | `(not set)` |
| v4 | 4x4 | 1 | budget_exceeded | `Mubi4True` |
| v4 | 4x4 | 2 | budget_exceeded | `IBEX_MUBI_ON` |
| v4 | 4x4 | 3 | budget_exceeded | `ibex_pkg::IbexMuBiTrue` |
| v5 | 2x2 | 1 | budget_exceeded | `4'h9` |
| v5 | 2x2 | 2 | budget_exceeded | `wake` |
| v5 | 2x2 | 3 | passed | `2'b01` |
| v5 | 2x2 | 4 | budget_exceeded | `ibex_pkg::IbexMuBi4True` |
| v5 | 2x2 | 5 | passed | `2'b01` |
| v6 | 2x2 | 1 | budget_exceeded | `2'b10` |
| v6 | 2x2 | 2 | passed | `4'b1111` |
| v6 | 2x2 | 3 | budget_exceeded | `(not set)` |
| v6 | 2x2 | 4 | passed | `2'b01` |
| v6 | 2x2 | 5 | passed | `2'b01` |
| v6 | 4x4 | 1 | budget_exceeded | `(not set)` |
| v6 | 4x4 | 2 | budget_exceeded | `2'b10` |
| v6 | 4x4 | 3 | budget_exceeded | `(not set)` |

## SERV: how close a passing simulation runs to the timeout

Median simulation seconds of the passing and the timed-out simulations (method `mace`, `run_s`):

| db | mesh | outcome | simulations | median s | max s |
|---|---|---|---|---|---|
| v4 | 2x2 | pass | 12 | 15 | 15 |
| v4 | 2x2 | timeout | 14 | 79 | 80 |
| v4 | 4x4 | pass | 15 | 246 | 311 |
| v4 | 4x4 | timeout | 5 | 434 | 437 |
| v5 | 2x2 | pass | 10 | 14 | 16 |
| v5 | 2x2 | timeout | 17 | 70 | 101 |
| v5 | 4x4 | pass | 10 | 226 | 253 |
| v5 | 4x4 | timeout | 8 | 400 | 515 |
| v6 | 2x2 | pass | 10 | 7 | 7 |
| v6 | 2x2 | timeout | 8 | 32 | 35 |
| v6 | 4x4 | timeout | 8 | 305 | 331 |

See `summary.csv` for iterations by class, `iterations.csv` for each failed task row with Verilator's first error, and `runs.csv` for each run.
