# Co-design replay

Date: 2026-12-22  
Commit: 6843145  
Command: `python scripts/reframe/codesign_replay.py --set-rule` (in WSL, from the repo root)

Inputs: `sweep.csv` (53 feasible designs with a finish time) and the recorded searches under `runs/eval_backup/`. Optimum: 101149250 at l15=16384,4 l1d=16384,4 l1i=16384,4 l2=32768,8 network=2dmesh_config.

Set rule: a design whose L1D has more sets than its L1.5 is infeasible, and the recorded and replayed MACE searches and the recorded baselines leave out the ones they simulated (see the script's docstring).

Each stochastic strategy: 50 seeds x 20 evaluations. Strategies and regret are defined in the docstring of `scripts/reframe/codesign_replay.py`. `replay_summary.csv`: median and quartiles of regret after 1, 5, 10 and 20 evaluations, how many runs reach the optimum, and the evaluation at which they do.
