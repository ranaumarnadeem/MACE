# Gate ablation: cluster-aware intervals

Date: 2026-12-20  
Commit: c828145  
Command: `python scripts/reframe/gate_cluster.py` (in WSL, from the repo root; numpy 2.2.6)

Inputs: `designs.csv`, 3,770 records with an R5 verdict, 757 distinct designs, 1616 runs, 43 database file names (43 database files), 60 tasks. Runs with no start time: 0. The statistics, the clusters, and the bootstrap are defined in the docstring of `scripts/reframe/gate_cluster.py`.

Share of R1 accepts that R5 rejects. Bootstrap: 10,000 resamples of whole clusters, seed 20261220, 95% percentile interval. Wilson: the units taken as independent.

| Statistic | Cluster | Clusters | False accepts | Share | Bootstrap 95% | Wilson 95% | Design effect |
|---|---|---|---|---|---|---|---|
| record | run | 1439 | 845/2870 | 29.4% | 26.7% to 32.3% | 27.8% to 31.1% | 2.8 |
| record | database | 38 | 845/2870 | 29.4% | 16.7% to 46.3% | 27.8% to 31.1% | 78.6 |
| record | task | 60 | 845/2870 | 29.4% | 20.9% to 37.7% | 27.8% to 31.1% | 25.8 |
| design | run | 321 | 276/454 | 60.8% | 54.0% to 67.2% | 56.2% to 65.2% | 2.2 |
| design | database | 33 | 276/454 | 60.8% | 48.4% to 72.6% | 56.2% to 65.2% | 7.0 |
| design | task | 60 | 276/454 | 60.8% | 49.1% to 70.7% | 56.2% to 65.2% | 6.0 |
| first_record | run | 321 | 276/454 | 60.8% | 54.0% to 67.2% | 56.2% to 65.2% | 2.2 |
| first_record | database | 33 | 276/454 | 60.8% | 48.4% to 72.6% | 56.2% to 65.2% | 7.0 |
| first_record | task | 60 | 276/454 | 60.8% | 49.1% to 70.7% | 56.2% to 65.2% | 6.0 |
| first_record_file_order | run | 320 | 276/454 | 60.8% | 54.4% to 67.0% | 56.2% to 65.2% | 2.0 |
| first_record_file_order | database | 34 | 276/454 | 60.8% | 47.2% to 73.2% | 56.2% to 65.2% | 8.3 |
| first_record_file_order | task | 60 | 276/454 | 60.8% | 49.1% to 70.7% | 56.2% to 65.2% | 6.0 |
