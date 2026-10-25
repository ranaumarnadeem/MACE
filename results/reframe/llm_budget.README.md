# LLM requests per run

Date: 2026-10-25  
Commit: a8a5d8f  
Command: `python scripts/reframe/llm_budget.py` (in WSL, from the repo root)

Inputs: the run databases and logs under `runs/eval_backup/` (listed in `requests_source` of each row).

A free-tier request is one `generate_content` request; a call with tools sends one per model turn.
`runs_per_day_*` is 230 divided by the median or 90th-percentile requests per run.
Rows whose source says *estimate* or *projection* are not measured: the generic-tile logs were filtered, and
the minimal loop has not run on the generic tile.
