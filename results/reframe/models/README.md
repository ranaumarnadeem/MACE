# Nine models on the PicoRV32 tasks and one planted bug

Date: 2026-12-23. Code: commit e152865, and 6f1330b for gpt-oss-120b's planted-bug runs.

Each model ran the seven PicoRV32 tasks of the main suite and `pico-2x2-addi-rtlfault`, in one shot (one attempt, no feedback) and as the retry agent, five times each. The gate was each task's own programs (`--no-openpiton-tests`). The four newer Gemini models ran in October 2026, and Gemini 2.5 Flash ran again as the reference on this commit.

| Model | Served by | Tasks, one shot | Tasks, retry | Bug, one shot | Bug, retry | LLM cost |
|---|---|---|---|---|---|---|
| Gemini 2.5 Flash | Vertex AI | 35/35 | 35/35 | 0/5 | 5/5 | $0.19 |
| Gemini 2.5 Pro | Vertex AI | 31/35 | 35/35 | 0/5 | 5/5 | $2.84 |
| Gemini 3 Flash | Vertex AI | 35/35 | 35/35 | 0/5 | 5/5 | $1.14 |
| Gemini 3.1 Pro | Vertex AI | 35/35 | 35/35 | 0/5 | 5/5 | $2.11 |
| Gemini 3.8 Flash | Vertex AI | 35/35 | 35/35 | 0/5 | 5/5 | $0.58 |
| gpt-oss-120b | Azure | 35/35 | 35/35 | 0/5 | 5/5 | $0.09 |
| GPT-4.1 mini | Azure | 35/35 | 35/35 | 0/5 | 1/5 | $0.07 |
| Llama 3.3 70B | Azure | 35/35 | 35/35 | not run | not run | $0.03 |
| Phi-4 | Azure | 35/35 | 35/35 | not run | not run | $0.01 |

`python scripts/reframe/access_revision.py` prints these counts from the databases in `runs/eval_backup/`, which the repository does not hold.

## Reading the planted-bug column

- One shot cannot pass: the first attempt has not seen the build error.
- GPT-4.1 mini corrected the misspelled name in all five runs. In four of them no repaired design requested `CONFIG_DISABLE_BIST_CLEAR`, which the objective names, so the design built and timed out.
- gpt-oss-120b passed 2 of 5 in a first batch. Azure sometimes returned a reply with neither text nor a tool call, because the model had written the call into its reasoning text, and CHIA's loop then stopped. Commit 6f1330b asks again after such a reply, and the batch that ran with it passed 5 of 5. The table counts the second batch.
- Llama 3.3 70B ran the bug in a first batch and passed 0 of 5. Azure refused all nine of its edit calls with "This model does not support more than one tool call at this time". A probe that offered it several tools got the same error on every request that was not rate-limited, with `parallel_tool_calls` off and with `tool_choice` set. The RTL agent has four tools, so the table does not count that batch.
- Phi-4's deployment takes no tool calls. One pass of its PicoRV32 jobs ended five one-shot jobs with that error, and they passed when rerun.

The two batches that the table leaves out are in `runs/eval_backup/azure_models/not_counted/`.
