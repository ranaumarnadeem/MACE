# Paper numbers

Date: 2026-10-27  
Commit: 2e7ac56  
Command: `python scripts/reframe/paper_numbers.py` (in WSL, from the repo root)

Inputs: the CSVs under `results/reframe/`, the run databases under `runs/eval_backup/` (`p5/l2.db`, `vm5/local/generic_v6.db`), and the draft's `paper/dac2027/sec/numbers.tex` for the old values. Nothing in `paper/` was edited. The minimal loop is the retry agent of the earlier tables.

## Run notes (read first)

- Venue is IEEE Access (user, 2026-10-26); the DAC 6-page limit no longer applies.
- Phase 5 L3 (the minimal loop on the generic tile at 4x4) was not run (decision 2026-10-27): no matched 4x4 arm.
- 5 minimal-loop attempts ended in an error and were repeated (reply cut off at Vertex's output-token limit); this slightly favours the minimal loop (Table IV caveat).
- All new LLM runs were on Vertex AI Gemini 2.5 Flash, under the user's approval of 2026-10-26 with a hard stop at $10, except one co-design search on the free-tier gemini-3.6-flash, kept out of the pooled row.
- Paid spend for Phase 5 and the replay: l1 $0.66, l1b $0.05, l2 $4.76, replay $2.10; total $7.57 of the $10 limit (`scripts/reframe/spend.py`; error attempts and repeated runs are included, so it is higher than the sum over reported runs).

## Table I. False accepts by rule and failure class

Source: `gate_ablation/summary.csv` (class counts), `designs.csv`, `false_accepts.csv`, `injected.csv`, `resim.csv`.

Population: 3770 design records from 47 run databases, each with a verdict or a failed build (757 distinct designs; `gate_ablation/README.md` lists the records dropped before). R5, the full gate, is the ground truth: it accepts 2025 records (178 designs) and rejects 1745 (579). A cell is records (distinct designs). R5 cannot false-accept against itself, so its column is empty by definition; the evidence that the full gate passed nothing broken is the 40 runs with a planted RTL bug (edits off) or a reverted environment fix, in which MACE passed none (`stats/cells.csv`). The per-class design counts sum to one more than the distinct total because one design appears in two classes.

| failure class (R5 rejects) | R5 rejects | R1 build only | R2 tile 0 only | R3 32-bit mask | R4 no boot check |
|---|---|---|---|---|---|
| build error | 892 (298) | 0 (0) | 0 (0) | 0 (0) | 0 (0) |
| environment fault | 125 (30) | 117 (24) | 0 (0) | 0 (0) | 0 (0) |
| no verdict | 5 (4) | 5 (4) | 0 (0); 5 (4) unscored | 0 (0) | 0 (0) |
| simulation hang or timeout | 585 (220) | 585 (220) | 0 (0); 489 (197) unscored | 0 (0); 2 (2) unscored | 0 (0) |
| wrong result on some tile | 138 (28) | 138 (28) | 0 (0); 3 (3) unscored | 0 (0) | 0 (0) |
| all failure classes | 1745 (580) | 845 (276) | 0 (0); 497 (204) unscored | 0 (0); 2 (2) unscored | 0 (0) |

R1 accepted 845 of the 853 R5-rejected records that built (99.1%), 276 designs, in 400 runs.

R4 equals R5 on every stored record. Reading: the stored verdict is the every-tile verdict, so R4 can only differ from R5 for a design the boot check alone rejected, and none is recorded. The 102 hang records whose evidence lists tiles that never fetched are rejected by the finish mask as well.

R2 and R3 are `unscored` where a failing design built and the databases keep no per-tile finish times. `gate_resim.py` re-ran 20 designs with their own finish masks:

| re-run set | designs | R5 rerun rejects | R2 rejects | R2 accepts | build failed |
|---|---|---|---|---|---|
| natural failures | 18 | 16 | 16 | 0 | 2 |

R3 (first 8 tiles) was scored on 1 natural failure on a mesh above 8 tiles (pico-4x4-addi): reject. Within 8 tiles R3 equals R5 by construction.

Injected fault (`examples/eval/tasks_gate.yaml`: tile.v.pyv resets only the last tile's core, so every tile but one finishes):

| design | R1 | R2 | R3 | R4 | R5 |
|---|---|---|---|---|---|
| pico-2x2-addi-lasttile-stall | accept | accept | same as R5 (mesh within 32 slots) | reject | reject |
| pico-4x4-addi-lasttile-stall | accept | accept | accept | reject | reject |

The injected designs are two, built by us to show what a partial gate misses. They show the failure class R2 and R3 cannot see, not how often it happens; every natural failure that was re-run failed on tile 0 as well.

## Table II. Bring-up: scripted, minimal loop, MACE

Source: `stats/cells.csv` (retry agent = the minimal loop, MACE), `scripted_baseline/scripted_baseline.csv` (the scripted baseline: the known passing configuration built once, no LLM), time and cost rows from `paper/dac2027/sec/numbers.tex`. Cells are passed/runs (Wilson 95% interval).

| suite | scripted (no LLM) | minimal loop | MACE |
|---|---|---|---|
| main suite, 19 tasks | 19/19 (0.83-1.00), 1 run per task | 95/95 (0.96-1.00) | 95/95 (0.96-1.00) |
| OpenSPARC T1, 7 tasks | 7/7 (0.65-1.00), 1 run per task | 35/35 (0.90-1.00) | 35/35 (0.90-1.00) |
| broken first plan, 4 faults | n/a | 30/30 (0.89-1.00) | 30/30 (0.89-1.00) |
| median time to pass, main suite (s) | 237 (laptop, Oct 2) | 459 (other VM) | 447 |
| median time to pass, T1 (s) | 98 | 100 | 99 |
| LLM cost, all runs, main suite ($) | 0 | 0.12 | 0.15 |

Fisher exact, MACE against the minimal loop: main suite p = 1.00, T1 p = 1.00, broken plans p = 1.00 (all equal). Times compare only within a method: the scripted runs are from the laptop at 28d8231 with Verilator 5.020, MACE's from the VM at 666d5e8 with Verilator 5.052 (`scripted_baseline/README.md`).
A suite where every method passes every run does not separate the methods; it is the evidence that the gate, not the agent, decides what is accepted.

## Table III. Repair, with the two-error tasks before and after the carried-edit fix

Source: `stats/comparisons.csv` (the earlier batches, MACE at 666d5e8-era code) and `llm_runs/runs.csv` (Phase 5 L1 and L1b, MACE with carried edits on at e91836d). Fisher exact, two-sided.

### Earlier batches (carried edits off; unchanged)

| experiment | comparison | MACE | minimal loop | Fisher p | note |
|---|---|---|---|---|---|
| RTL bug, edits on | ariane-2x2-hello-rtlfault | 4/5 | 1/5 | 0.206 |  |
| RTL bug, edits on | ariane-2x2-accu-rtlfault | 5/5 | 5/5 | 1 |  |
| RTL bug, edits on | pico-2x2-addi-rtlfault | 5/5 | 5/5 | 1 |  |
| RTL bug, edits on | 3 bugs pooled | 14/15 | 11/15 | 0.33 |  |
| RTL-bug batches | tuning bugs, before the close-names fix | 17/25 | 15/25 | 0.769 |  |
| RTL-bug batches | held-out bugs, without the fix | 16/25 | 10/25 | 0.156 |  |
| RTL-bug batches | held-out bugs, with the fix | 24/25 | 25/25 | 1 |  |
| close-names fix | mace_rtl, held-out bugs: with the fix against without | 24/25 | 16/25 | 0.0106 | within-method comparison, not MACE against minimal |
| close-names fix | retry_agent_rtl, held-out bugs: with the fix against without | 25/25 | 10/25 | 2.9e-06 | within-method comparison, not MACE against minimal |
| hard tasks | no-hint tasks | 0/15 | 0/15 | 1 |  |
| hard tasks | lw two faults | 0/5 | 5/5 | 0.00794 |  |
| hard tasks | other two-error tasks | 0/10 | 0/10 | 1 |  |
| hard tasks | all two-error RTL tasks | 0/15 | 5/15 | 0.0421 |  |

### Two-error tasks, before and after the carried-edit fix (Phase 2, `mace/carry.py`)

| task set | MACE before | MACE after (L1) | minimal loop | p after vs minimal | p before vs after |
|---|---|---|---|---|---|
| pico-2x2-lw-twofault (two misspelled names, two files) | 0/5 | 5/5 (0.57-1.00) | 5/5 (0.57-1.00) | 1.000 | 0.008 |
| ariane-2x2-hello-twofault + pico-2x2-addi-rtlfault-nohint | 0/10 | 4/10 (0.17-0.69) | 0/10 (0.00-0.28) | 0.087 | 0.087 |
|    ariane-2x2-hello-twofault alone | 0/5 | 4/5 (0.38-0.96) | (pooled above) |  |  |
|    pico-2x2-addi-rtlfault-nohint alone | 0/5 | 0/5 (0.00-0.43) | (pooled above) |  |  |
| all three | 0/15 | 9/15 (0.36-0.80) | 5/15 (0.15-0.58) | 0.272 | <0.001 |

Held-out single-error bugs with the closest-names hint and carried edits (L1b): 5/5, one run each. Before: MACE 24/25, minimal loop 25/25. Fisher, 5/5 against 24/25: p = 1.000 (no regression; one run per bug cannot show a small difference).

The before columns are the same three tasks from `next/hard.db`; the retry agent's runs there are older and were not repeated after the fix. The retry agent already accumulates its edits, so the fix removes MACE's disadvantage on these tasks without making the loop better than the minimal one: with p after vs minimal above 0.05 in every row, MACE and the minimal loop are not separated on repair.

Cost (L1, 15 runs): $0.66; L1b (5 runs): $0.05. The no-hint task still fails in 0/5: neither loop finds the RTL define when the objective leaves it out.

## Table IV. Generic tile: both loops

Source: `llm_runs/l2_vs_mace.csv` (2x2, 5 runs per core, Phase 5 L2 for the minimal loop; MACE's `generic_v6.db`), `stats/cells.csv` (MACE 4x4). The minimal-loop 4x4 arm (L3) was not run, by decision on 2026-10-27, so there is no matched 4x4 comparison; MACE's 4x4 numbers stand alone.

| core | MACE 2x2 | minimal loop 2x2 | Fisher p | MACE 4x4 | minimal loop 4x4 |
|---|---|---|---|---|---|
| SERV (OBI) | 2/5 | 3/5 | 1.0 | 0/3 | not run |
| Ibex (OBI) | 3/5 | 3/5 | 1.0 | 0/3 | not run |
| PicoRV32 (Wishbone) | 2/5 | 1/5 | 1.0 | 1/3 | not run |
| VexRiscv (2 Wishbone) | 3/5 | 2/5 | 1.0 | 2/3 | not run |
| all four | 10/20 (Wilson 0.30-0.70) | 9/20 (Wilson 0.26-0.66) | 1.0 | 3/12 | not run |

Median LLM cost per 2x2 run: minimal loop $0.182, MACE $0.209 (Vertex list prices, `llm_calls.usd`). No passing run of either loop edited a file other than the core's wrapper (0 of 9 and 0 of 10; `llm_runs/l2_vs_mace.csv`).

**Caveat that favours the minimal loop.** 5 minimal-loop attempts ended in an error and were repeated (3 on Ibex, 2 on VexRiscv): the model's reply was cut off at Vertex's output-token limit, a `MaxOutputTokensError`, which the minimal loop treats as fatal, so the run ended in `error` and the queue ran it again from scratch. MACE absorbs such a failure inside its RTL agent and continues. The repeats are not counted in the 9/20 (the table uses the latest finished run of each core and repeat), and the reruns were allowed by the protocol's rule that a job stopped by a rate-limit or network error is rerun. A fatal output-limit error is a property of the minimal loop's design, not of the network, so rerunning it gives the minimal loop extra tries MACE did not need. Had the 5 error attempts counted as failures instead of being rerun, the minimal loop's count would be 9 minus the number of those repeats that passed on the rerun.

### Failure taxonomy (runs hit by each class; a run can hit several)

Source: `generic_taxonomy/runs.csv`, `README.md`, `summary.csv`; classes are defined in the docstring of `scripts/reframe/generic_taxonomy.py`.

| loop and mesh | runs | failed | wrapper build error | no core fetched | fetched, never finished |
|---|---|---|---|---|---|
| MACE 2x2 | 20 | 10 | 9 | 5 | 3 |
| minimal loop 2x2 | 20 | 11 | 10 | 11 | 1 |
| MACE 4x4 | 12 | 9 | 7 | 5 | 2 |

Across the 19 failed MACE runs (both meshes) the patterns are in `generic_taxonomy/README.md`. For Ibex, the final wrapper's `fetch_enable_i` value separates the runs: its 4-bit multi-bit input needs a value the core reads as on (`generic_taxonomy/README.md`, Ibex table).

## Co-design: regret and evaluations to the optimum

Source: `codesign/replay_summary.csv`, `replay_comparisons.csv`, `landscape.csv`, `sweep.csv`. Task `ariane-2x2-matmul-codesign`: 106 feasible designs of 216, optimum 101,149,250 cycles (one design; the second best is 101,149,750, within 0.1% there are 2 designs). Regret is (best finish so far - optimum) / optimum. Stochastic strategies: 50 seeds x 20 evaluations.

| strategy | searches | median regret @1 | @5 | @10 | @20 | reached optimum in 20 | median evaluations to optimum (of those that reached) |
|---|---|---|---|---|---|---|---|
| random_feasible | 50 | 0.3643 | 0.04374 | 0.001443 | 0.001083 | 3/50 | 15 |
| tpe_feasible | 50 | 0.3552 | 0.04684 | 0.001083 | 5e-06 | 22/50 | 12.0 |
| tpe_plain | 50 | inf | 0.2428 | 0.04753 | 0.001083 | 10/50 | 16.5 |
| grid18 | 1 | 0.3723 | 0.07978 | 0.07978 | 5e-06 | 0/1 | - |
| largest_capacity | 1 | 0.1922 | 0.1922 | 0.1922 | 0.1922 | 0/1 | - |
| largest_area | 1 | 0.1922 | 0.1922 | 0.1922 | 0.1922 | 0/1 | - |
| recorded_random | 3 | 0.3512 | 0.001443 | 0.001088 | 0.001088 | 0/3 | - |
| recorded_bayes | 3 | 0.331 | 0.001083 | 5e-06 | 0 | 3/3 | 15 |
| recorded_grid | 1 | 0.3723 | 0.07978 | 0.04374 | 5e-06 | 0/1 | - |
| mace | 3 | 0.351 | 0 | 0 | 0 | 3/3 | 2 |
| mace_earlier | 5 | 0.1922 | 0 | 0 | 0 | 5/5 | 3 |
| mace_replay | 8 | 0.3349 | 0 | 0 | 0 | 8/8 | 3.5 |
| mace_pooled | 11 | 0.3349 | 0 | 0 | 0 | 11/11 | 3 |

`mace` = the 3 recorded searches of the paper (codesign_v4.db); `mace_earlier` = 5 older recorded searches; `mace_replay` = 8 searches replayed against the lookup table on Vertex AI Gemini 2.5 Flash (`mace_replay_runs.csv`); `mace_pooled` = the 3 recorded + 8 replayed = 11. `tpe_feasible` is the fair Bayesian baseline (infeasible proposals cost nothing); `tpe_plain` is the repo's BayesianSearch, which spends an evaluation on an infeasible proposal.

MACE against each baseline, searches that reached the optimum within 20 (Fisher, two-sided):

| MACE set | baseline | MACE reached | baseline reached | p | MACE evaluations to optimum |
|---|---|---|---|---|---|
| mace | random_feasible | 3/3 | 3/50 | 0.000854 | 2,2,2 |
| mace | tpe_feasible | 3/3 | 22/50 | 0.0982 | 2,2,2 |
| mace | tpe_plain | 3/3 | 10/50 | 0.0122 | 2,2,2 |
| mace_replay | random_feasible | 8/8 | 3/50 | 8.61e-08 | 3,4,2,5,3,4,4,2 |
| mace_replay | tpe_feasible | 8/8 | 22/50 | 0.00468 | 3,4,2,5,3,4,4,2 |
| mace_replay | tpe_plain | 8/8 | 10/50 | 2.28e-05 | 3,4,2,5,3,4,4,2 |
| mace_pooled | random_feasible | 11/11 | 3/50 | 8.71e-10 | 2,2,2,3,4,2,5,3,4,4,2 |
| mace_pooled | tpe_feasible | 11/11 | 22/50 | 0.000514 | 2,2,2,3,4,2,5,3,4,4,2 |
| mace_pooled | tpe_plain | 11/11 | 10/50 | 8.44e-07 | 2,2,2,3,4,2,5,3,4,4,2 |

Not in the pooled 11: one search on the free-tier gemini-3.6-flash (the free tier allows 20 requests a day per model) reached the optimum at evaluation 15 (`replay_summary.csv`, `mace_replay_gemini-3.6-flash`). It used a different model from the paper's, so it is reported here and left out of the pooled row; with it the row would be 12 of 12 reaching the optimum.

Two readings the paper should not blur. (1) The recorded Bayesian searches reached the optimum in 3 of 3 (after 15, 3 and 19 evaluations), but 50 replayed seeds of the same feasible-aware sampler reached it in 22 of 50, so the 3 of 3 is not the sampler's rate. (2) MACE reached the optimum at evaluation 2 in all three recorded searches; the 8 Vertex replays needed 2 to 5. The one-shot heuristic of simulating the largest feasible capacity ends 19.2% above the optimum, so MACE's result is not that heuristic. The table holds one optimum on one workload and one mesh, and MACE's proposals come from one model.

## Values for the abstract

| symbol | meaning | value | source |
|---|---|---|---|
| N | design records scored under all five rules | 3,770 (757 distinct designs, 47 databases) | `gate_ablation/designs.csv` |
| X | R1 (build only) false accepts | 845 records, 276 designs, in 400 runs; 845 of 853 R5-rejected records that built | `gate_ablation/false_accepts.csv` |
| Y | R2 (tile 0 only) | 0 of 16 re-simulated natural failures; accepted 2 of 2 injected last-tile-stall designs | `gate_ablation/resim.csv`, `injected.csv` |
| Z | R3 (32-bit finish mask) | 0 of 1 re-simulated natural 16-tile failure; accepted 1 of 1 injected 4x4 design (equals R5 within 8 tiles) | `gate_ablation/resim.csv`, `injected.csv` |
| K | generic-tile passes, best loop | MACE 13 of 32 over 2x2 and 4x4; at 2x2, MACE 10 of 20 and the minimal loop 9 of 20 (p = 1.0) | `llm_runs/l2_vs_mace.csv`, `stats/cells.csv` |

Y and Z are two designs' worth of evidence about a failure class, not a rate: say "accepted the injected last-tile stall" and "rejected none of the natural failures", not a percentage.

## Numbers that changed (draft value, new value)

Draft values are the macros in `paper/dac2027/sec/numbers.tex` (the 2026-10-17 rerun). Numbers not listed (main suite 95/95, T1 35/35, broken plans 30/30, edits-off 0/15, reverted 0/25, generic MACE 13/32, RTL bugs 14/15 against 11/15, held-out 24/25 against 25/25) are unchanged.

| where | name | draft | new | source |
|---|---|---|---|---|
| abstract, co-design | `\vCdMaceSimsRange` / `\vCdBayesSimsRange` | 2 to 2 / 3 to 19 | MACE 2 to 5 evaluations over 11 searches (median 3), 11/11 reach the optimum; feasible-aware TPE reaches it in 22/50 (median 12.0 among those); random 3/50 | `codesign/replay_summary.csv` |
| RQ6 / Fig. 4 search counts | `\vCdMaceSearches`, `\vCdBayesSearches`, `\vCdRandomSearches` | 3, 3, 3 | 11 MACE (3 + 8), 53 Bayesian (3 recorded + 50 replayed), 53 random; the figure's median curves need recomputing from `codesign/replay_curves.csv` | `codesign/replay_curves.csv` |
| RQ4 hard tasks, all two-error tasks | `\vHdRtlMace` / `\vHdRtlRetry` / `\vHdRtlP` | 0/15 / 5/15 / p 0.04 | 9/15 / 5/15 / p 0.272 | `llm_runs/runs.csv`, `stats/comparisons.csv` |
| RQ4 two build errors, lw task | `\vHdLwMace` / `\vHdLwP` | 0/5 / p 0.008 | 5/5 / p 1.000 | `llm_runs/runs.csv` |
| RQ4 other two-error tasks | `\vHdOtherMace` | 0/10 | 4/10 (ariane 4/5, no-hint 0/5) | `llm_runs/runs.csv` |
| RQ4 / Limitations / Future / Conclusion prose | text | "MACE drops the first fix", "retry agent did better with two build errors" | obsolete: with carried edits MACE passes 9/15 and no row separates it from the minimal loop | Phase 2, `mace/carry.py` |
| held-out bugs with the fix | `\vNxFixMace` | 24/25 | 5/5 in L1b (one run per bug, carried edits on); keep 24/25 as the 5-repeat result | `llm_runs/runs.csv` |
| abstract / intro, build-only false accepts | `\vBuildCheckFalseRuns` | 3 of 57 | keep as the run-level ablation figure; add 845 of 853 built-but-failing design records (276 designs) accepted by build-only across all 3,770 records | `gate_ablation/false_accepts.csv` |
| generic tile, minimal loop | (new) | no number in the draft | minimal loop 9/20 at 2x2 against MACE 10/20 | `llm_runs/l2_vs_mace.csv` |
| Section 5 setup, tests | text | "exact two-sided Wilcoxon signed-rank tests over tasks" | no Wilcoxon test was run; delete the clause (Fisher exact and Wilson intervals are the tests used) | `stats/README.md` |
| DAC abstract form | `abstract_form.txt` | 94 of 95, 75, 13 of 57, 28 of 30, 1 to 6 vs 3 to 19 | stale against the draft's own macros (95/95, 3 of 57, 30/30, 2 to 2); the form is moot after the venue change | `paper/dac2027/abstract_form.txt` |

## Inconsistencies in the draft, with causes and fixes

No paper text was changed. Wording below is proposed.

1. **"2 to 2 simulations" (abstract, `\vCdMaceSimsRange`).** The three recorded MACE searches all reached the optimum at evaluation 2, and the macro prints `min to max`. Fix in `findings_tables_v5.py` (print one value when min = max) and use the pooled 11 searches, "2 to 5".
2. **"2.4 to 2.4 minutes" (Section V-A, `\vPicoTwoMinutes`).** The five PicoRV32 2x2 tasks have medians of 145.9 to 146.6 s, so min and max both round to 2.4 min. Write "about 2.4 minutes" (146 s) and print one value when the range collapses.
3. **PicoRV32 bug location.** The planted bug is in `piton/design/chip/tile/pico/rtl/picorv32.v`, the core file, on its memory handshake (`mem_xfer`: `mem_ready` misspelled `mem_readyx`; `examples/eval/tasks_rtl.yaml`). Both labels are true. Use one term in both places: "PicoRV32 core (memory handshake)" in Table III, and "PicoRV32's core" in Section IV.
4. **"fast path" is never defined (`setup.tex`, ablations).** Definition from `mace/fast_path.py`: when every task of a plan resolves to the same build flags, MACE keeps only the last of them, builds the design once and simulates it once, as the retry agent does (in the recorded main comparison 75 of 123 iterations planned one design). Define it in Section IV or at first use in the ablations.
5. **"task calls off" is undefined (`results.tex`, RQ1).** It means the orchestrator skips the LLM call each `config` or `workload` task would make (the call's reply changes nothing that is built; in the recorded runs these calls were $2.66 of the loop's $3.37 over 95 passing runs, `mace/fast_path.py` docstring, not re-measured here); an `rtl` task still calls its agent. That is why a median main-suite run makes 1 LLM call, the planner's. Define it with the fast path.
6. **55/57 for "without ending a run at its first gate pass" (`vAblNoGatePassEndsRunPass`).** Cause found in `runs/eval_backup/vm5/big/abl_v4a.db` (the 2 failed runs of 57, `method = no_gate_pass_ends_run`):
   - With the option off, an iteration runs every task of its plan instead of stopping at the first pass. The two failed runs each had a single iteration: 7 tasks (ariane-4x4-barrier, run 41b2629f7dbc) and 10 tasks (ariane-2x2-accu, run f44b4c2b6868).
   - Tasks 1 to 6 (barrier) and 1 to 9 (accu) passed. The last task's simulation was cut at 101 s and at 26 s, against 113 to 143 s and 216 to 227 s for the passing simulations of the same program, and its log ends at `Reset complete` with no status line.
   - The task wall times add up to the run's wall budget: 7191 s of 7200 s (the 16-tile task) and 3590 s of 3600 s, and the iteration's `wall_s` is 7199 s and 3599 s. The last simulation was killed by the budget, scored a timeout, the iteration failed (6 of 7, 9 of 10 passed) and no budget remained for another one.
   - So 55/57 is a budget effect of running a long plan to its end, not evidence that the gate rejected a good design; whether the last design would have passed is not known (the databases store a log tail only for failed tasks). With the default, the run ends at the first pass, long before the budget. Say this in one sentence in the ablations paragraph, or report the 2 as budget cut-offs.

7. **The loop description is out of date (`mace.tex`, RTL edits).** "After a failed iteration, the edits of the last task that built carry into every task of the next one" does not describe the carried-edit rule (`mace/carry.py`): a failed task's edits also carry when its build error moved to a new place, and the planner is told not to redo them. Section IV, RQ4, Limitations, Future Directions and the Conclusion all need the new rule.
8. **A Wilcoxon test is promised and never used (`setup.tex`).** See the changed-numbers table.
9. **`abstract_form.txt` disagrees with the draft's numbers** (94 of 95, 75, 13 of 57, 28 of 30, 1 to 6): see the changed-numbers table. The form is a DAC artefact and not needed for IEEE Access.
