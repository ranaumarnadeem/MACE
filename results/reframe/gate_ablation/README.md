# Gate ablation

Date: 2026-10-26  
Commit: 20ba7ae  
Command: `python scripts/reframe/gate_ablation.py` (in WSL, from the repo root)

Inputs: 47 run databases under `runs/eval_backup/` (patterns in `POPULATION`), 3863 design records after removing repeats of the same (run, iteration, task), 3770 of them with a gate verdict or a failed build. Re-simulation results, when present: `resim.csv` (20 designs).

Rules: R1 build only; R2 tile 0 only; R3 the upstream monitor's 32-bit finish mask; R4 every tile without the first-fetch check; R5 the full gate, the stored verdict.

The databases hold no per-tile finish times, so R2 and R3 are `unscored` for a failing design that built until it is run again with another finish mask.

Files: `designs.csv` (one row per design record), `false_accepts.csv` (a rule accepts, R5 rejects), `summary.csv` (rule by failure class), `unparsable.csv`.
