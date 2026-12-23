% Copyright (c) 2026 Rana Umar Nadeem, Samrah Mumtaz, Muhammad Imran

# LLM Backends

MACE calls LLMs through CHIA's model classes.
`mace/llm.py` maps each backend name to one of them.
The planner, task execution, triage, and post-mortem see only an `LLMCallBase`, so switching backends needs no code change.

## Backends

| Backend | CHIA class | Credential | Default model | Cost reported |
|---|---|---|---|---|
| `vertex` | `mace.vertex.UsageVertexLLM`, a subclass of `chia.models.vertex.VertexGeminiLLM` | Google Application Default Credentials and `GOOGLE_CLOUD_PROJECT` | `gemini-2.5-flash` | Yes |
| `aistudio` | `mace.aistudio.AIStudioLLM`, a subclass of `UsageVertexLLM` | `GEMINI_API_KEY` | `gemini-2.5-flash` | Yes, always 0 |
| `azure` | `mace.azure.AzureLLM`, a subclass of `chia.models.openai_compat.OpenAICompatLLM` | the Azure VM's managed identity and `MACE_AZURE_ENDPOINT` | none | Yes |
| `opencode` | `chia.models.opencode.OpenCodeLLM` | `OPENCODE_API_KEY` | the class's own | Yes |
| `claude` | `chia.models.claude.ClaudeCodeLLM` | `ANTHROPIC_API_KEY` | the class's own | No |
| `antigravity` | `chia.models.antigravity.AntigravityLLM` | `ANTIGRAVITY_API_KEY` | the class's own | Yes |

`vertex` is the default backend of `mace init`, `mace shell`, `examples/mace_end_to_end.py`, and `examples/baseline_one_shot_llm.py`.
For the three key-based backends, the table lists the variable `mace init` writes.
For `vertex`, `mace init` writes no file and only checks for Application Default Credentials.
`BACKEND_ENV_VARS` in `mace/cli/config.py` holds this mapping on a best-effort basis.
`init` prints the name it used, so you can check it against what the backend reads.

## Selecting a backend and model

`make_llm(backend=None, **overrides)` builds the backend named by the `MACE_LLM_BACKEND` environment variable, else by `backend`, else by the `MACE_LLM` environment variable.
With none set, it builds `vertex`.
`MACE_LLM_MODEL`, when set, becomes the model, and a `model=` override takes precedence over it.
With neither, `vertex` uses `gemini-2.5-flash`.
An unknown name raises `UnknownLLMBackendError`.

`default_model_for_backend(model, backend)` returns `model` when one is given, `gemini-2.5-flash` for `vertex`, and `None` for any other backend, which then uses its own default.
`mace shell` and the two scripts above apply it to `--model`.
When the result is not `None`, the shell writes it to `MACE_LLM_MODEL`.
It also sets `MACE_LLM` to the backend if `MACE_LLM` is unset.

The drivers declare a `<backend>_creds` Ray resource next to `openpiton`, such as `vertex_creds`.
Declare the same resource in your own driver.

## Vertex Gemini

Vertex authenticates with Application Default Credentials and needs no key file:

```bash
gcloud auth application-default login
export GOOGLE_CLOUD_PROJECT=<your-gcp-project>
mace shell --piton-root ~/openpiton --backend vertex
```

The Vertex backend reads the project from `GOOGLE_CLOUD_PROJECT`.
`mace shell` exits when it is unset.
The scripts also take `--project`, which overrides it, and stop when neither is given.
To authenticate with a service account instead, put `GOOGLE_APPLICATION_CREDENTIALS=<path>` in an env file and pass it with `--api`.
With `--backend vertex`, the shell exits if that file does not set this variable.

## Gemini on AI Studio's free tier

`aistudio` sends the requests of the `vertex` backend, with the same model, request settings, tool loop, and token counts, to the AI Studio endpoint.
It reads the key from `GEMINI_API_KEY` and fails with an authentication error that names the variable when it is unset.

```bash
export GEMINI_API_KEY=<your-key>
MACE_LLM_BACKEND=aistudio python examples/eval_batch.py --piton-root ~/openpiton --methods mace --backend aistudio
```

The free tier counts `generate_content` requests, and a call with tools sends one for each model turn.
The Ray workers share one limiter through a lock file in `results/reframe/`, or in `MACE_QUOTA_DIR` when that is set:

- No more than 9 requests start in any 60 seconds.
- `llm_quota.json` holds the count of the current UTC day.
  Once it reaches 230, a batch starts no new run, and a run that has begun finishes.
  Google sets the daily quota for each model: `gemini-2.5-flash` allowed 250, and `gemini-3.6-flash` allows 20 (checked on 2026-10-26).
  `MACE_FREE_TIER_DAILY_LIMIT` replaces the 230 for a model with a smaller quota. A new key can no longer use `gemini-2.5-flash`.
- A request that the server does not answer within 120 seconds fails.
- A 429, a 500, 502, 503, or 504 (such as "high demand"), and a timeout are each tried again up to 5 times, after waits of 10, 20, 40, 80, and 160 seconds.
  A 429 for the daily quota is not tried again.
  A call that is still rate-limited after the last wait ends the run with status `rate_limited`, which a batch runs again from the start; any other error that lasts is raised as it came.
- `llm_calls.csv` in the same directory gets one row per call: run, iteration, request number, tokens, latency, and backend.

## Other models on Azure AI Foundry

`azure` sends each call to the OpenAI-compatible endpoint of an Azure AI Services resource, `https://<resource>.openai.azure.com/openai/v1/`, which `MACE_AZURE_ENDPOINT` names.
The model is a deployment name in that resource, and the backend has no default.
CHIA's `OpenAICompatLLM` runs the tool loop, over the same MCP tool servers as `vertex`, and needs the `openai` package: `pip install -e ".[azure]"`.

The backend runs on an Azure VM and signs in with the VM's managed identity, which needs the Cognitive Services OpenAI User role on the resource.
Each client asks the instance metadata service for a token, so no key is stored, and a token is fetched again five minutes before it expires.

```bash
export MACE_AZURE_ENDPOINT=https://<resource>.openai.azure.com/openai/v1/
python examples/eval_batch.py --piton-root ~/openpiton --methods one_shot,retry_agent --backend azure --model gpt-oss-120b
```

`mace.azure.AZURE_USD_PER_M_TOKENS` holds Azure's list prices of `gpt-oss-120b`, `gpt-4.1-mini`, `Llama-3.3-70B-Instruct`, and `Phi-4`.
Azure counts reasoning tokens in the output tokens, so a reply's `thinking_tokens` is 0.
A call may write up to 16000 tokens, the CHIA default, except on `Phi-4`, whose 16384-token context holds the prompt and the reply: `mace.azure.MAX_OUTPUT_TOKENS` caps it at 4096.
Azure's `Phi-4` deployment does not accept tool calls, so it cannot run an `rtl` task or the `_rtl` methods.

## Key-based backends

```bash
mace init --backend opencode --api-key <key> --env-file .env.mace
mace shell --piton-root ~/openpiton --backend opencode --api .env.mace --model opencode/big-pickle
```

The shell requires `--api` for these backends.
`--model` is optional; without it, `MACE_LLM_MODEL` or the class's own default applies.
The prerequisites of the `opencode`, `claude`, and `antigravity` classes are documented in CHIA.

## Cost reporting

`extract_cost_usd()` reads `usage["cost_usd"]` from a call's result.
OpenCode, Antigravity, Vertex, and Azure results carry it.
Claude keeps its cost on the LLM instance, which a remote call does not return, so its calls count as 0.

Each reply of `UsageVertexLLM` is a `mace.llm.VertexQueryResult`.
Its `usage` holds the input, output, and thinking tokens of every model turn of the call, summed, and their cost at the prices in `mace.llm.VERTEX_USD_PER_M_TOKENS`.
Gemini bills thinking tokens at the output price.
The loop caps the thinking of each planner call at 512 tokens (`LoopOptions.planner_thinking`; see [Planner](../03_mace_design/planner.md)), and no other call is capped.
The table holds the prices, for prompts up to 200k tokens, of `gemini-2.5-flash`, `gemini-2.5-pro`, `gemini-3.1-pro-preview`, `gemini-3-flash-preview`, and `gemini-3.8-flash`.
A model missing from that table costs 0, and its tokens are still counted.
The Gemini 3 models above answer only through Vertex's `global` endpoint; set `GOOGLE_CLOUD_LOCATION=global` to use them.
A call that raises, for example on a reply cut off at the output limit, records no tokens.

When the backend rate-limits a call (Vertex's HTTP 429), `mace.usage.prompt_retrying()` waits 30, 60, and then 120 seconds, trying the call again after each wait.
The planner, triage, the post-mortem, the retry agent, an `rtl` task's agent, and a directed-test agent call through it.
A rate limit that lasts past the last wait ends the run with status `error`, which a batch runs again.

The loop records every planner, task, triage, and post-mortem call in the `llm_calls` table, and `Budget.max_usd` counts all of them but the post-mortem; see [Results and Metrics](Results_and_Metrics.md).
[Cost](../06_mace_evaluation/cost.md) gives the per-run costs of the evaluation runs.
