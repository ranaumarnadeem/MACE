"""Tier-0 tests for mace.aistudio, the free-tier backend and its shared quota.

Run:
    pytest mace/test/test_aistudio.py -q

No network and no Ray: google-genai's requests are replaced, the clock and the waits are fakes, and the quota
files live in a temporary directory.
"""

from __future__ import annotations

import csv
import multiprocessing
import pickle
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from chia.models.vertex import AuthenticationError, RateLimitError
from google import genai
from google.genai import errors as genai_errors

from mace import aistudio, metrics
from mace.aistudio import AIStudioLLM, AIStudioRateLimited
from mace.eval import runner
from mace.llm import creds_resource, default_model_for_backend, make_llm
from mace.spec import MaceSpec
from mace.usage import LLMCall, call_from, is_rate_limit
from mace.vertex import UsageVertexLLM


class FakeClock:
    """Time that only moves when something waits."""

    def __init__(self, start: float = 1_793_000_000.0):  # 2026-10-26 in UTC, early in the day
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def quota(tmp_path, monkeypatch):
    monkeypatch.setenv("MACE_QUOTA_DIR", str(tmp_path / "quota"))
    clock = FakeClock()
    monkeypatch.setattr(aistudio, "_clock", clock)
    monkeypatch.setattr(aistudio, "_sleep", clock.sleep)
    return clock


@pytest.fixture(autouse=True)
def _no_ray_for_node_id(monkeypatch):
    """An error from the backend carries the Ray node id, and asking for it would start Ray in the test process."""
    monkeypatch.setattr(UsageVertexLLM, "_get_node_id", lambda self: "test-node")


def response(prompt=10, candidates=5, thoughts=0):
    return SimpleNamespace(
        usage_metadata=SimpleNamespace(
            prompt_token_count=prompt, candidates_token_count=candidates, thoughts_token_count=thoughts
        )
    )


def api_error(code=429, message="quota"):
    return genai_errors.ClientError(code, {"error": {"code": code, "message": message, "status": "RESOURCE_EXHAUSTED"}})


class TestLimiter:
    def test_the_first_requests_are_numbered_from_one_without_waiting(self, quota):
        assert [aistudio.reserve_request() for _ in range(aistudio.REQUESTS_PER_MINUTE)] == list(range(1, 10))
        assert quota.sleeps == []

    def test_no_minute_holds_more_than_nine_request_starts(self, quota):
        starts = []
        for _ in range(40):
            aistudio.reserve_request()
            starts.append(quota.now)
        for t in starts:
            assert sum(1 for s in starts if t <= s < t + 60.0) <= aistudio.REQUESTS_PER_MINUTE
        assert quota.sleeps  # the tenth request did wait

    def test_a_new_utc_day_starts_the_count_again(self, quota):
        for _ in range(3):
            aistudio.reserve_request()
        assert aistudio.daily_count() == 3
        quota.now += 86_400
        assert aistudio.daily_count() == 0
        assert aistudio.reserve_request() == 1

    def test_no_new_run_starts_at_the_daily_limit(self, quota):
        directory = aistudio.quota_dir()
        directory.mkdir(parents=True)
        today = datetime.fromtimestamp(quota.now, timezone.utc).strftime("%Y-%m-%d")
        (directory / "llm_quota.json").write_text(f'{{"date": "{today}", "count": 229, "recent": []}}')
        assert aistudio.may_start_run() is True
        aistudio.reserve_request()
        assert aistudio.daily_count() == 230
        assert aistudio.may_start_run() is False

    def test_the_limit_can_be_set_for_a_model_with_a_small_free_quota(self, quota, monkeypatch):
        monkeypatch.setenv(aistudio.LIMIT_ENV, "3")
        assert [aistudio.reserve_request() for _ in range(3)] == [1, 2, 3]
        assert aistudio.may_start_run() is False

    def test_seconds_until_reset_counts_to_midnight_utc(self, quota):
        quota.now = datetime(2026, 10, 26, 23, 0, 0, tzinfo=timezone.utc).timestamp()
        assert aistudio.seconds_until_reset() == pytest.approx(3600.0)


def _reserve_three(directory, queue):
    import os

    os.environ["MACE_QUOTA_DIR"] = directory
    queue.put([aistudio.reserve_request() for _ in range(3)])


class TestSharedAcrossProcesses:
    def test_three_processes_never_get_the_same_request_number(self, tmp_path):
        queue = multiprocessing.Queue()
        procs = [multiprocessing.Process(target=_reserve_three, args=(str(tmp_path / "q"), queue)) for _ in range(3)]
        for p in procs:
            p.start()
        numbers = [n for _ in procs for n in queue.get(timeout=60)]
        for p in procs:
            p.join(timeout=60)
        assert sorted(numbers) == list(range(1, 10))


class TestRateLimitedError:
    def error(self):
        return AIStudioRateLimited("node", datetime.now(timezone.utc), "quota", 429)

    def test_it_is_a_rate_limit_error_that_the_outer_retry_leaves_alone(self):
        error = self.error()
        assert isinstance(error, RateLimitError)  # CHIA's prompt() lets it through without trying again
        assert error.error_type == "rate_limited"
        assert not is_rate_limit(error)  # so mace.usage.prompt_retrying does not wait and ask again

    def test_it_survives_the_trip_between_processes(self):
        copy = pickle.loads(pickle.dumps(self.error()))
        assert isinstance(copy, AIStudioRateLimited) and copy.error_type == "rate_limited"

    def test_a_run_it_ends_is_recorded_as_rate_limited(self):
        assert metrics.error_status(self.error()) == "rate_limited"
        assert metrics.error_status(RuntimeError("boom")) == "error"


class TestIssue:
    @pytest.fixture
    def llm(self):
        return AIStudioLLM(model="gemini-2.5-flash", project="p")

    @staticmethod
    def flaky(failures, error):
        calls = []

        def original(models_self, **kwargs):
            calls.append(kwargs)
            if len(calls) <= failures:
                raise error
            return response()

        return original, calls

    def test_a_429_is_sent_again_after_a_doubling_wait(self, llm, quota):
        original, calls = self.flaky(4, api_error())
        assert llm._issue(original, None, model="m") is not None
        assert len(calls) == 5
        assert quota.sleeps == [10, 20, 40, 80]  # the waits double
        assert [r["ok"] for r in llm._requests] == [False] * 4 + [True]

    def test_five_retries_is_the_most_and_then_the_call_ends_rate_limited(self, llm, quota):
        original, calls = self.flaky(99, api_error())
        with pytest.raises(AIStudioRateLimited):
            llm._issue(original, None, model="m")
        assert len(calls) == aistudio.MAX_RETRIES + 1
        assert quota.sleeps == [10, 20, 40, 80, 160]

    def test_a_daily_quota_429_is_not_waited_on(self, llm, quota):
        original, calls = self.flaky(99, api_error(message="GenerateRequestsPerDayPerProjectPerModel-FreeTier"))
        with pytest.raises(AIStudioRateLimited):
            llm._issue(original, None, model="m")
        assert len(calls) == 1 and quota.sleeps == []

    def test_a_503_high_demand_is_sent_again_after_the_same_waits(self, llm, quota):
        original, calls = self.flaky(2, genai_errors.ServerError(503, {"error": {"code": 503, "message": "high demand"}}))
        assert llm._issue(original, None, model="m") is not None
        assert len(calls) == 3 and quota.sleeps == [10, 20]

    def test_a_503_that_lasts_is_raised_as_it_came_after_the_last_wait(self, llm, quota):
        original, calls = self.flaky(99, genai_errors.ServerError(503, {"error": {"code": 503, "message": "high demand"}}))
        with pytest.raises(genai_errors.ServerError):
            llm._issue(original, None, model="m")
        assert len(calls) == aistudio.MAX_RETRIES + 1

    def test_a_client_timeout_is_sent_again(self, llm, quota):
        import httpx

        original, calls = self.flaky(1, httpx.ReadTimeout("slow"))
        assert llm._issue(original, None, model="m") is not None
        assert len(calls) == 2 and quota.sleeps == [10]

    def test_any_other_error_goes_through_unchanged(self, llm, quota):
        original, calls = self.flaky(99, genai_errors.ClientError(400, {"error": {"code": 400, "message": "bad request"}}))
        with pytest.raises(genai_errors.ClientError):
            llm._issue(original, None, model="m")
        assert len(calls) == 1

    def test_every_request_is_counted_against_the_day(self, llm, quota):
        original, _ = self.flaky(2, api_error())
        llm._issue(original, None, model="m")
        assert aistudio.daily_count() == 3


class TestClientAndUsage:
    @pytest.fixture
    def llm(self):
        return AIStudioLLM(model="gemini-2.5-flash", project="p")

    def test_the_vertex_client_arguments_chia_passes_become_an_api_key(self, llm, monkeypatch):
        monkeypatch.setenv("GEMINI_API_KEY", "test-key")
        before = genai.Client
        with llm._client_patch():
            client = genai.Client(vertexai=True, project="p", location="l")  # as CHIA calls it
        assert client._api_client.api_key == "test-key"
        assert genai.Client is before  # put back when the call ends

    def test_a_request_the_server_never_answers_times_out(self, llm, monkeypatch):
        monkeypatch.setenv("GEMINI_API_KEY", "test-key")
        with llm._client_patch():
            client = genai.Client(vertexai=True, project="p", location="l")
            with_options = genai.Client(vertexai=True, project="p", http_options={"api_version": "v1"})
        assert client._api_client._http_options.timeout == aistudio.REQUEST_TIMEOUT_MS
        assert with_options._api_client._http_options.timeout == aistudio.REQUEST_TIMEOUT_MS

    def test_the_client_is_put_back_when_the_call_raises(self, llm, monkeypatch):
        monkeypatch.setenv("GEMINI_API_KEY", "test-key")
        before = genai.Client
        with pytest.raises(RuntimeError):
            with llm._client_patch():
                raise RuntimeError("boom")
        assert genai.Client is before

    def test_a_missing_key_is_an_authentication_error_that_names_the_variable_not_a_value(self, llm, monkeypatch):
        monkeypatch.delenv("GEMINI_API_KEY", raising=False)
        with pytest.raises(AuthenticationError) as raised:
            with llm._client_patch():
                pass
        assert "GEMINI_API_KEY" in str(raised.value)

    def test_the_key_is_kept_in_no_attribute(self, llm, monkeypatch):
        monkeypatch.setenv("GEMINI_API_KEY", "secret-value-123")
        with llm._client_patch():
            pass
        assert "secret-value-123" not in repr(vars(llm)) and "secret-value-123" not in repr(pickle.dumps(llm))

    def test_the_reply_carries_the_tokens_the_requests_and_a_cost_of_zero(self, llm, quota, monkeypatch):
        monkeypatch.setenv("GEMINI_API_KEY", "test-key")
        from chia.base.llm_call import QueryResult
        from chia.models.vertex import VertexGeminiLLM
        from google.genai import models as genai_models

        monkeypatch.setattr(genai_models.Models, "generate_content", lambda self, **kw: response(100, 10, 40))

        def one_request(self, message, tools=None):
            genai_models.Models.generate_content(None, model=self.model, contents=message)
            return QueryResult(result="done", returncode=0, stderr="", stream_result="log")

        monkeypatch.setattr(VertexGeminiLLM, "_run_generate", one_request)
        reply = llm._run_generate("hello")
        usage = reply.usage
        assert (usage["input_tokens"], usage["output_tokens"], usage["thinking_tokens"]) == (100, 10, 40)
        assert (usage["backend"], usage["cost_usd"], usage["requests"], usage["request_index"]) == ("aistudio", 0.0, 1, 1)
        assert usage["latency_s"] >= 0.0

    def test_call_from_keeps_the_free_tier_fields(self):
        query = SimpleNamespace(
            success=True, result="r",
            usage={"input_tokens": 1, "backend": "aistudio", "requests": 3, "request_index": 7, "latency_s": 2.5},
        )
        call = call_from("plan", query, 1.0)
        assert (call.backend, call.requests, call.request_index, call.latency_s) == ("aistudio", 3, 7, 2.5)
        assert call_from("plan", SimpleNamespace(success=True, result=""), 1.0).backend == ""


class TestCallLog:
    def test_recording_calls_appends_a_row_per_free_tier_call_with_the_run_and_iteration(self, tmp_path, quota):
        db = metrics.open_db(str(tmp_path / "m.db"), ray_placement=False)
        run_id = metrics.start_run(db, MaceSpec(workloads=("a.c",), objective="o"))
        calls = (
            LLMCall(phase="plan", input_tokens=5, output_tokens=2, backend="aistudio", requests=2, request_index=4,
                    latency_s=1.5),
            LLMCall(phase="triage", backend=""),
        )
        metrics.record_llm_calls(db, run_id, 1, calls)
        with open(aistudio.quota_dir() / "llm_calls.csv") as fh:
            rows = list(csv.DictReader(fh))
        assert len(rows) == 1  # the call with no backend is not logged here
        assert (rows[0]["run_id"], rows[0]["iteration"], rows[0]["phase"]) == (run_id, "1", "plan")
        assert (rows[0]["request_index"], rows[0]["requests"], rows[0]["backend"]) == ("4", "2", "aistudio")
        assert db.query("SELECT COUNT(*) AS n FROM llm_calls", ())[0]["n"] == 2  # both are in the database

    def test_a_vertex_run_writes_no_log(self, tmp_path, quota):
        db = metrics.open_db(str(tmp_path / "m.db"), ray_placement=False)
        run_id = metrics.start_run(db, MaceSpec(workloads=("a.c",), objective="o"))
        metrics.record_llm_calls(db, run_id, 0, (LLMCall(phase="plan", usd=0.01),))
        assert not (aistudio.quota_dir() / "llm_calls.csv").exists()


class TestSelection:
    def test_the_variable_picks_the_backend_over_the_argument(self, monkeypatch):
        monkeypatch.setenv("MACE_LLM_BACKEND", "aistudio")
        llm = make_llm("vertex")  # every script passes --backend vertex by default
        assert isinstance(llm, AIStudioLLM) and llm.model == "gemini-2.5-flash"

    def test_without_the_variable_vertex_stays_the_default(self, monkeypatch):
        monkeypatch.delenv("MACE_LLM_BACKEND", raising=False)
        monkeypatch.delenv("MACE_LLM", raising=False)
        llm = make_llm(model="gemini-2.5-flash", project="p")
        assert isinstance(llm, UsageVertexLLM) and not isinstance(llm, AIStudioLLM)

    def test_the_name_works_as_an_argument_too(self, monkeypatch):
        monkeypatch.delenv("MACE_LLM_BACKEND", raising=False)
        assert isinstance(make_llm("aistudio"), AIStudioLLM)

    def test_the_default_model_and_the_ray_resource(self):
        assert default_model_for_backend(None, "aistudio") == "gemini-2.5-flash"
        assert creds_resource("aistudio") == "vertex_creds"  # the inherited prompt() asks for this one
        assert creds_resource("vertex") == "vertex_creds" and creds_resource("opencode") == "opencode_creds"


class TestBatchGate:
    @staticmethod
    def env(tmp_path, llm):
        from mace.test.test_eval_runner import make_env

        env = make_env(tmp_path)
        return runner.dataclasses.replace(env, llm=llm)

    def test_no_new_run_starts_once_the_day_s_quota_is_used(self, tmp_path, monkeypatch):
        from mace.test.test_eval_runner import suite_task

        monkeypatch.setattr("mace.aistudio.may_start_run", lambda: False)
        started = []
        monkeypatch.setattr("mace.eval.runner.run_job", lambda job, env: started.append(job.key))
        env = self.env(tmp_path, SimpleNamespace(daily_run_limit=230))
        counts = runner.run_batch(runner.plan_jobs((suite_task(),), ("mace",), repeats=2), env)
        assert started == [] and counts["quota_stopped"] == 1

    def test_a_backend_without_a_daily_limit_is_never_stopped(self, tmp_path, monkeypatch):
        from mace.spec import LoopResult
        from mace.test.test_eval_runner import suite_task

        monkeypatch.setattr("mace.aistudio.may_start_run", lambda: False)
        monkeypatch.setattr(
            "mace.eval.runner.run_job", lambda job, env: LoopResult(run_id="r", status="passed", iterations=())
        )
        env = self.env(tmp_path, SimpleNamespace())
        counts = runner.run_batch(runner.plan_jobs((suite_task(),), ("mace",), repeats=2), env)
        assert counts == {"skipped": 0, "ran": 2, "errors": 0}

    def test_a_final_rate_limit_counts_apart_from_an_error(self, tmp_path, monkeypatch):
        from mace.test.test_eval_runner import suite_task

        def run_job(job, env):
            raise AIStudioRateLimited("n", datetime.now(timezone.utc), "q", 429)

        monkeypatch.setattr("mace.eval.runner.run_job", run_job)
        env = self.env(tmp_path, SimpleNamespace())
        counts = runner.run_batch(runner.plan_jobs((suite_task(),), ("mace",), repeats=2), env)
        assert counts["rate_limited"] == 2 and counts["errors"] == 0

    def test_a_rate_limited_run_is_not_finished_so_a_later_batch_runs_it_again(self):
        assert "rate_limited" not in runner.FINISHED
