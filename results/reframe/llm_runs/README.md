# Phase 5 runs

Date: 2026-10-27  
Commit: 1432f20  
Command: `python scripts/reframe/p5_collect.py` (in WSL, from the repo root)

Inputs: the databases under `~/runs/p5` (copied to `runs/eval_backup/p5`), one run per (task, method, seed): the latest. Stages: L1 MACE with carried edits on the three two-error RTL tasks; L1b MACE on the five held-out build-error bugs; L2 the minimal loop (`retry_agent_rtl`) on the generic tile, 2x2; L3 the same on 4x4. Every run is on Vertex AI, Gemini 2.5 Flash, the model of the earlier results. `llm_calls` counts the model calls the run recorded (a call with tools sends one request per turn, so requests are at least this many).
