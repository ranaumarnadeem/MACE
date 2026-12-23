# MACE's cache search with the set rule on, on two programs

Date: 2026-12-23  
Model: Gemini 2.5 Flash on Vertex AI  
Searches: `python scripts/reframe/codesign_workload_search.py --search --program <program> [--area-ratio 0.95] --run <k>` (in WSL, from the repo root)  
Scores and baselines: the same script with `--summary`

Each search spends 20 simulations, two a round. A simulation is a lookup of a finish time that RTL simulation gave earlier: `sweep.csv` for `matmul.c`, `workload_sweep.csv` for `stream_dot.c`. The prompt names the program in the matrix multiply task's own sentence and says nothing else about it. MACE rejects a design that breaks Ariane's set rule or the area budget, at no cost.

| | `matmul/` | `stream_dot_area95/` |
|---|---|---|
| Program | `matmul.c` | `stream_dot.c` |
| Cache area allowed | all of the default caches' area | 95% of it |
| Feasible designs | 53 | 48 |
| Designs within 1% of the best | 2 | 2 |
| Commit of the searches | 68e782a | 2499460 |
| Finished searches | 7 of 8 | 8 of 8 |

## Results

Best = the searches that simulated the best design. Designs = the median number of designs to reach it, among those. p = two-sided Fisher test against MACE.

| Method | matmul: best | Designs | Within 5 | p at 5 | p at 20 | streaming: best | Designs | Within 5 | p at 5 | p at 20 |
|---|---|---|---|---|---|---|---|---|---|---|
| MACE | 7/7 | 2 | 7/7 | | | 8/8 | 2 | 8/8 | | |
| TPE feasible, start-up 2 | 40/50 | 13 | 4/50 | 1.3e-06 | 0.33 | 40/50 | 14 | 6/50 | 1.6e-06 | 0.33 |
| TPE feasible, start-up 5 | 37/50 | 13 | 2/50 | 1.4e-07 | 0.19 | 36/50 | 12.5 | 11/50 | 3.9e-05 | 0.18 |
| TPE feasible, start-up 10 | 36/50 | 13 | 1/50 | 3.0e-08 | 0.18 | 37/50 | 12 | 3/50 | 8.6e-08 | 0.18 |
| Random | 23/50 | 10 | 5/50 | 3.0e-06 | 0.011 | 22/50 | 13.5 | 3/50 | 8.6e-08 | 0.0047 |
| Rule: largest L1D, then L1.5, then L2 | 1/1 | 1 | 1/1 | | | 1/1 | 19 | 0/1 | | |

MACE reached the best design at design 1, 2, 2, 2, 2, 3, 3 on `matmul.c` and at 1, 1, 1, 2, 2, 2, 3, 4 on `stream_dot.c`. After 20 designs, feasible TPE does not differ significantly from MACE on either program.

`rules.csv` holds the 12 rules that order designs by cache size alone. "Largest L1D first" comes within 1% of the best at its first design on `matmul.c` and after 9 to 19 designs on `stream_dot.c`, depending on the cache it ranks second. "Largest L2, then L1D" does so after 18 designs on `matmul.c` and at its first on `stream_dot.c`. No rule needs fewer than 9 designs on both programs. MACE needed at most 4 on either.

## What limits these results

- A round has two proposals, and the first round's come before any result. The best design was one of them in 5 of the 7 searches on `matmul.c` and 6 of the 8 on streaming, and the very first proposal in 1 and 3. The searches' speed is mostly what the model knows before it simulates. The program's name tells it what kind of program runs, and no search ran with the name hidden.
- The 95% area was chosen after the baselines' results on `stream_dot.c` were known, and before any search ran with it. At the full area, the default design is within 0.15% of that program's best.
- The rules in `rules.csv` were compared after the searches ended.
- Taking designs in turn from "largest L1D, then L2" and "largest L2, then L1D" reaches the best design after 1 to 4 designs on both programs, the same as MACE's slowest search. Each program's best design lies at one end of the trade between a large L2 and large private caches, and in 13 of the 15 searches the first round proposed one design from each end. `scripts/reframe/access_revision.py` computes both counts. This rule was built after the results were known.

## Runs that gave no result

- `stream_dot.c` at the full area, 8 searches at 68e782a: 7 ended on CHIA's limit of 16,000 output tokens, which Gemini's reasoning counts toward. The eighth finished and found the best design. None is scored here, since a search that survived the limit is not a fair sample.
- `matmul.c`, run 6: Ray timed out at start-up, because 16 searches started at once on the laptop. It made no LLM call.
- The 7 finished `matmul.c` searches ran under the same 16,000-token limit. 7 of their calls hit it and passed when CHIA sent them again. The streaming searches at 2499460 allow 65,535 tokens, and no call hit that.

## Cost

Google's token counts give $2.98 for the 8 streaming searches at 95% and $5.65 for the first 16. The first 16 record only $2.8 in their call files, because a call that raises reports no tokens.

Files in each directory: `mace_runs.csv` (one row per proposed design), `mace_calls.csv` (one row per LLM call), `summary.csv` (every method, at 1, 3, 5, 10, and 20 designs), `curves.csv` (regret after each design), `rules.csv`. The per-run files and logs, the failed searches' among them, are in `~/runs/mace/workload_search/` and `~/runs/mace/workload_search_r2/` in WSL.
