"""mace.aistudio -- Gemini through Google AI Studio's free tier, under a quota every worker process shares.

``MACE_LLM_BACKEND=aistudio`` (or ``make_llm("aistudio")``) sends the same requests as the Vertex backend --
same model, same request config, same tool loop, same token accounting -- to the AI Studio endpoint with the key
in ``GEMINI_API_KEY``. Nothing is billed, so every reply carries ``cost_usd`` of 0.

The free tier limits requests per minute and per day, and a ``generate_content`` request is what counts, not an
LLM call: a call with tools sends one request per model turn. The LLM calls of a batch run in several Ray worker
processes, so the limiter keeps its state in a file that a lock protects:

* at most :data:`REQUESTS_PER_MINUTE` requests start in any 60 seconds, across all processes;
* a day's count is kept in ``llm_quota.json`` under :func:`quota_dir`, and a batch starts no new run once the
  count reaches :data:`DAILY_RUN_LIMIT` (:func:`may_start_run`); a run that has begun always finishes;
* a 429 is tried again up to :data:`MAX_RETRIES` times with a doubling wait, and then ends the call with
  :class:`AIStudioRateLimited`, which the run records as ``rate_limited``, not ``error``. A 429 for the daily
  quota is not tried again, since waiting minutes cannot help.

Every call is also appended to ``llm_calls.csv`` beside the quota file (:func:`log_calls`).
"""

from __future__ import annotations

import contextlib
import csv
import fcntl
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

from chia.models.vertex import AuthenticationError, RateLimitError

from mace.vertex import UsageVertexLLM

REQUESTS_PER_MINUTE = 9
DAILY_RUN_LIMIT = 230  # the free tier allowed 250 a day for gemini-2.5-flash; 20 stay free for the runs under way
LIMIT_ENV = "MACE_FREE_TIER_DAILY_LIMIT"  # newer models allow far fewer: gemini-3.6-flash, 20 a day (2026-10-26)
MAX_RETRIES = 5
BACKOFF_BASE_S = 10  # waits of 10, 20, 40, 80 and 160 seconds
REQUEST_TIMEOUT_MS = 120_000  # a request the server never answers fails after this, instead of hanging the run
TRANSIENT_CODES = (500, 502, 503, 504)  # "high demand", "deadline expired": sent again like a 429, after the same waits

CALL_LOG_FIELDS = (
    "utc", "run_id", "iteration", "phase", "request_index", "requests", "input_tokens", "output_tokens",
    "thinking_tokens", "latency_s", "backend", "ok",
)

# Replaced by tests; the limiter reads the time and waits through these.
_clock = time.time
_sleep = time.sleep


def quota_dir() -> Path:
    """Where the quota state and the call log live: ``MACE_QUOTA_DIR``, else ``results/reframe`` in the repo."""
    return Path(os.environ.get("MACE_QUOTA_DIR") or Path(__file__).resolve().parents[1] / "results" / "reframe")


@contextlib.contextmanager
def _locked() -> Iterator[Path]:
    """Hold the quota lock, shared by every process on this machine; yields the quota directory."""
    directory = quota_dir()
    directory.mkdir(parents=True, exist_ok=True)
    with open(directory / "llm_quota.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield directory
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def _today(now: float) -> str:
    return datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%d")


def _load(directory: Path, now: float) -> dict:
    """The quota state as of *now*: a new UTC day starts the count again, and only the last minute's requests stay."""
    try:
        state = json.loads((directory / "llm_quota.json").read_text())
    except (OSError, ValueError):
        state = {}
    if state.get("date") != _today(now):
        state = {"date": _today(now), "count": 0, "recent": []}
    state["recent"] = [t for t in state.get("recent", []) if now - t < 60.0]
    return state


def _save(directory: Path, state: dict) -> None:
    temp = directory / "llm_quota.json.tmp"
    temp.write_text(json.dumps(state))
    os.replace(temp, directory / "llm_quota.json")


def daily_count() -> int:
    """Requests made so far in the current UTC day, by all processes."""
    with _locked() as directory:
        return int(_load(directory, _clock())["count"])


def may_start_run() -> bool:
    """Whether a batch may start another run: the day's count is under the limit, :data:`DAILY_RUN_LIMIT` unless
    ``MACE_FREE_TIER_DAILY_LIMIT`` names another. The count is for every model together, while Google counts each
    model apart, so a limit for a model with a small quota is only a stop and a model with its own quota is not tracked."""
    return daily_count() < int(os.environ.get(LIMIT_ENV) or DAILY_RUN_LIMIT)


def seconds_until_reset() -> float:
    """Seconds from now to 00:00 UTC, when the day's count starts again."""
    now = datetime.fromtimestamp(_clock(), timezone.utc)
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return (tomorrow - now).total_seconds()


def reserve_request() -> int:
    """Wait until a request may start, count it, and return its number in the UTC day (the first is 1).

    The wait is for the last :data:`REQUESTS_PER_MINUTE` request starts to be 60 seconds old; the lock is not
    held while waiting.
    """
    while True:
        with _locked() as directory:
            now = _clock()
            state = _load(directory, now)
            if len(state["recent"]) < REQUESTS_PER_MINUTE:
                state["recent"].append(now)
                state["count"] += 1
                _save(directory, state)
                return int(state["count"])
            wait = state["recent"][0] + 60.0 - now
        _sleep(max(wait, 0.0) + 0.05)


class AIStudioRateLimited(RateLimitError):
    """A request still answered 429 after :data:`MAX_RETRIES` retries, or 429 for the daily quota.

    Its ``error_type`` is ``"rate_limited"``, not ``"rate_limit"``: :func:`mace.usage.prompt_retrying` waits and
    asks again only for the second, and here the retries are already spent. The run ends ``rate_limited`` and a
    later batch runs it again from scratch.
    """

    def __init__(self, node_id, reset_time, raw_message="", status_code=None):
        super().__init__(node_id, reset_time, raw_message, status_code)
        self.error_type = "rate_limited"


class AIStudioLLM(UsageVertexLLM):
    """:class:`~mace.vertex.UsageVertexLLM` that sends its requests to AI Studio under the shared quota."""

    backend = "aistudio"
    # A batch checks this before it starts a run (see mace.eval.runner.run_batch).
    daily_run_limit = DAILY_RUN_LIMIT

    def __init__(self, model: str, **kwargs):
        super().__init__(model, **kwargs)
        self._requests: list[dict] = []

    def _run_generate(self, user_message, tools=None):
        self._requests = []
        return super()._run_generate(user_message, tools)

    @contextlib.contextmanager
    def _client_patch(self):
        """CHIA makes its client for Vertex; swap in one that holds the AI Studio key for this call.

        The key is read from the environment here, in the worker, and kept in no attribute, so it is never
        pickled to another process or written to a log.
        """
        from google import genai

        key = os.environ.get("GEMINI_API_KEY")
        if not key:
            raise AuthenticationError(self._get_node_id(), status_code=401, raw_message="GEMINI_API_KEY is not set")
        original = genai.Client

        def client(*args, **kwargs):
            for name in ("vertexai", "project", "location"):
                kwargs.pop(name, None)
            kwargs["api_key"] = key
            options = kwargs.get("http_options")
            if options is None:
                kwargs["http_options"] = {"timeout": REQUEST_TIMEOUT_MS}
            elif isinstance(options, dict):
                options.setdefault("timeout", REQUEST_TIMEOUT_MS)
            elif getattr(options, "timeout", None) is None:
                options.timeout = REQUEST_TIMEOUT_MS
            return original(*args, **kwargs)

        genai.Client = client
        try:
            yield
        finally:
            genai.Client = original

    def _issue(self, original, models_self, *args, **kwargs):
        """One request under the limiter; a 429, a transient server error (:data:`TRANSIENT_CODES`) or a client
        timeout waits and sends it again, up to :data:`MAX_RETRIES` times. After the last wait a 429 ends the call
        with :class:`AIStudioRateLimited` and the other errors are raised as they came."""
        import httpx
        from google.genai import errors as genai_errors

        for attempt in range(MAX_RETRIES + 1):
            index = reserve_request()
            started = time.monotonic()
            try:
                response = original(models_self, *args, **kwargs)
            except (httpx.TimeoutException, genai_errors.APIError) as exc:
                self._requests.append({"index": index, "latency_s": time.monotonic() - started, "ok": False})
                code = getattr(exc, "code", None)
                if isinstance(exc, httpx.TimeoutException) or code in TRANSIENT_CODES:
                    if attempt == MAX_RETRIES:
                        raise
                    self.logger.warning("AI Studio %s on attempt %d/%d; waiting", code or "timeout", attempt + 1,
                                        MAX_RETRIES + 1)
                    _sleep(BACKOFF_BASE_S * 2 ** attempt)
                    continue
                if code != 429:
                    raise
                message = (getattr(exc, "message", None) or str(exc))[:300]
                if "PerDay" in str(exc) or attempt == MAX_RETRIES:
                    raise AIStudioRateLimited(
                        self._get_node_id(), datetime.now(timezone.utc) + timedelta(seconds=60), message, 429
                    ) from exc
                self.logger.warning("AI Studio 429 on attempt %d/%d; waiting", attempt + 1, MAX_RETRIES + 1)
                _sleep(BACKOFF_BASE_S * 2 ** attempt)
                continue
            self._requests.append({"index": index, "latency_s": time.monotonic() - started, "ok": True})
            return response

    def _usage_extra(self) -> dict:
        requests = self._requests
        return {
            "backend": self.backend,
            "cost_usd": 0.0,
            "requests": len(requests),
            "request_index": requests[0]["index"] if requests else 0,
            "latency_s": round(sum(r["latency_s"] for r in requests), 3),
        }


def log_calls(run_id: str, iteration: int | None, calls) -> None:
    """Append one row to ``llm_calls.csv`` for each call in *calls* that went through a free-tier backend."""
    rows = [c for c in calls if getattr(c, "backend", "")]
    if not rows:
        return
    with _locked() as directory:
        path = directory / "llm_calls.csv"
        new = not path.exists() or path.stat().st_size == 0
        with open(path, "a", newline="") as fh:
            writer = csv.writer(fh)
            if new:
                writer.writerow(CALL_LOG_FIELDS)
            for c in rows:
                writer.writerow((
                    datetime.fromtimestamp(_clock(), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), run_id,
                    "" if iteration is None else iteration, c.phase, c.request_index, c.requests, c.input_tokens,
                    c.output_tokens, c.thinking_tokens, c.latency_s, c.backend, int(c.ok),
                ))
