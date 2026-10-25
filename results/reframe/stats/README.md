# Pass-rate statistics

Date: 2026-10-25  
Commit: e1af9b1  
Command: `python scripts/reframe/stats.py` (in WSL, from the repo root)

Inputs: the run databases under `runs/eval_backup/`, chosen as `findings_tables_v5.py` chooses them (the latest run of each job; runs still going left out).

`cells.csv`: every pass-rate cell with its Wilson 95% interval. `comparisons.csv`: every comparison of MACE with the minimal loop (the retry agent), with a two-sided Fisher exact test; two rows compare one method with itself (the close-names fix) and say so. No Wilcoxon test.

Checks: Fisher 24/25 against 16/25 gives 0.011 and 25/25 against 10/25 gives 3e-6, the values in the paper.
