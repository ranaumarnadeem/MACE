# Co-design lookup table

Date: 2026-10-26  
Commit: 6893eb3  
Command: `python scripts/reframe/codesign_sweep.py --piton-root <checkout>` (in WSL, from the repo root)

Task `ariane-2x2-matmul-codesign`: 216 cache geometries on a 2x2 Ariane mesh running matmul.c. A design is feasible when its cache area (analytical model) is within the default caches' area and it keeps the way rule.

`sweep.csv` has one row per design. `sim_time` comes from an earlier search's simulation (`prior runs`, 82 distinct designs; 0 of them have more than one distinct finish time) or from this script's own simulation (`sweep`, listed in `sweep_runs.csv`). Feasible designs still without a finish time: 0.
