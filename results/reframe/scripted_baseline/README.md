# Scripted baseline

Date: 2026-10-25  
Commit: e1af9b1  
Command: `python scripts/reframe/scripted_baseline.py` (in WSL, from the repo root)

Inputs: `runs/eval_backup/expert.db` and `runs/eval_backup/vm5/small/t1_expert_v4b.db`.

- main suite: 19 of 19 tasks pass, with no LLM call; median wall 237 s.
- T1: 7 of 7 tasks pass, with no LLM call; median wall 98 s.

Tasks with no expert run: none.

The main-suite runs are from 2026-10-02 at the commit and Verilator shown in the CSV, on the laptop; MACE's main-suite runs are from the VM at 666d5e8 with Verilator 5.052. The pass column compares; the time columns do not. `t1_expert_v4.db` holds the first T1 attempt, which ended in `budget_exceeded` for a missing Perl module (an environment fault, not a failure of the configuration); the table uses the rerun.
