# Co-design baselines

Date: 2026-12-22  
Commit: 6843145 (codesign_replay.tpe takes a new `n_startup_trials` argument; its default keeps Optuna's)  
Command: `python scripts/reframe/codesign_baselines.py --set-rule` (in WSL, from the repo root; Python 3.10.19, optuna 5.0.0)

Inputs: `sweep.csv` (53 feasible designs, optimum 101149250), `mace_replay_runs.csv`, `runs/eval_backup/vm5/small/codesign_v4.db`. Methods and scoring are defined in the docstring of `scripts/reframe/codesign_baselines.py`. A band is regret at most 0, 1, 2, or 5%.

Set rule: a design whose L1D has more sets than its L1.5 is infeasible, and the MACE searches leave out the ones they simulated.

MACE groups. `mace_live` is the 3 runs of method `codesign_mace` on `ariane-2x2-matmul-codesign` in `codesign_v4.db` (backend/model in the run meta: vertex/gemini-2.5-flash); they simulated every design with Verilator. `mace_replayed` is runs 1 to 8 of `mace_replay_runs.csv` (vertex, gemini-2.5-flash), which queried `sweep.csv`. Left out: run 0 (aistudio, gemini-3.6-flash). `codesign_replay.py` builds `mace_pooled` the same way, by model.

Checks:

- `mace_live` against `replay_curves.csv` `mace`: identical
- `mace_replayed` against `replay_curves.csv` `mace_replay`: identical
- `mace_pooled` against `replay_curves.csv` `mace_pooled`: identical
- `random_feasible` against `replay_curves.csv` `random_feasible`: identical
- `grid18` against `replay_curves.csv` `grid18`: identical
- `tpe_feasible_s10` against `replay_curves.csv` `tpe_feasible`: identical
- `tpe_plain_s10` against `replay_curves.csv` `tpe_plain`: identical

## Searches (20 simulated designs)

Opt = the exact optimum; 1% = a design within 1% of it. Designs = median simulated designs among the searches that reached it. Share@k = share of searches within 1% after k designs. p = two-sided Fisher test of MACE's 11 searches against the method, on reaching the optimum within 20 designs.

| Method | Runs | Opt | Designs | 1% | Designs | Share@3 | Share@5 | Share@10 | Share@20 | p |
|---|---|---|---|---|---|---|---|---|---|---|
| mace_live | 3 | 3/3 | 2 | 3/3 | 2 | 1.000 | 1.000 | 1.000 | 1.000 |  |
| mace_replayed | 8 | 8/8 | 2 | 8/8 | 2 | 1.000 | 1.000 | 1.000 | 1.000 |  |
| mace_pooled | 11 | 11/11 | 2 | 11/11 | 2 | 1.000 | 1.000 | 1.000 | 1.000 |  |
| random_feasible | 50 | 23/50 | 10 | 38/50 | 9 | 0.080 | 0.140 | 0.400 | 0.760 | 0.000715 |
| tpe_feasible_s2 | 50 | 40/50 | 13 | 45/50 | 10 | 0.100 | 0.120 | 0.480 | 0.900 | 0.184 |
| tpe_plain_s2 | 50 | 11/50 | 15 | 19/50 | 17 | 0.000 | 0.020 | 0.120 | 0.380 | 1.69e-06 |
| tpe_feasible_s5 | 50 | 37/50 | 13 | 43/50 | 11 | 0.000 | 0.080 | 0.420 | 0.860 | 0.0997 |
| tpe_plain_s5 | 50 | 7/50 | 15 | 9/50 | 14 | 0.000 | 0.000 | 0.020 | 0.180 | 7.61e-08 |
| tpe_feasible_s10 | 50 | 36/50 | 13 | 43/50 | 11 | 0.040 | 0.040 | 0.300 | 0.860 | 0.0543 |
| tpe_plain_s10 | 50 | 4/50 | 17 | 8/50 | 17 | 0.000 | 0.000 | 0.040 | 0.160 | 3.26e-09 |
| grid18 | 1 | 0/1 | -- | 1/1 | 17 | 0.000 | 0.000 | 0.000 | 1.000 | 0.0833 |

## Ordering rules (all 53 feasible designs)

Designs simulated in the rule's order until the band is reached. First = regret of the first design. In brackets: the range over every order of the designs that tie before the tie-break (the same three cache sizes for rule_l1d_first, the same cache bytes for rule_most_bytes).

| Rule | First | Opt | 1% | 2% | 5% |
|---|---|---|---|---|---|
| rule_l1d_first | 0.000000 (0.000000-0.000005) | 1 (1-2) | 1 (1-1) | 1 (1-1) | 1 (1-1) |
| rule_most_bytes | 0.351041 (0.351041-0.351041) | 18 (18-19) | 18 (18-18) | 18 (18-18) | 18 (18-18) |

`baselines_summary.csv` has every band (opt, 1pct, 2pct, 5pct) with the share of searches in it after 3, 5, 10, and 20 designs, the median designs to reach it (among searches that did, and over all searches with a miss counted as infinite), and Fisher tests at 5 and 20 designs. `baselines_curves.csv` has each search's regret after every design.
