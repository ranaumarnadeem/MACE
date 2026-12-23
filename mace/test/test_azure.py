"""Tier-0 tests for mace.azure: the Azure AI Foundry backend of the model comparison.

Run:
    pytest mace/test/test_azure.py -q

No test reaches Azure: the metadata service and CHIA's chat loop are replaced, and the ``openai`` package is not
needed.
"""

from __future__ import annotations

import asyncio
import io
import json
from types import SimpleNamespace

import pytest

from chia.base.llm_call import LLMCallBase, QueryResult
from chia.models.openai_compat import OpenAICompatLLM

import mace.azure as azure
from mace.llm import VertexQueryResult, extract_cost_usd, make_llm

ENDPOINT = "https://mace-test.openai.azure.com/openai/v1/"


@pytest.fixture(autouse=True)
def _endpoint_and_fresh_token(monkeypatch):
    monkeypatch.setenv(azure.ENDPOINT_ENV, ENDPOINT)
    monkeypatch.delenv("MACE_LLM_BACKEND", raising=False)
    monkeypatch.delenv("MACE_LLM_MODEL", raising=False)
    monkeypatch.setattr(azure, "_token", None)


class FakeMetadataService:
    """Answers each token request with the next token, valid for *lifetime_s* from the fake clock."""

    def __init__(self, clock, lifetime_s=3600):
        self.clock = clock
        self.lifetime_s = lifetime_s
        self.requests = []

    def __call__(self, request, timeout):
        self.requests.append(request)
        body = {"access_token": f"token-{len(self.requests)}", "expires_on": str(int(self.clock() + self.lifetime_s))}
        return io.BytesIO(json.dumps(body).encode())


class TestManagedIdentityToken:
    def _service(self, monkeypatch, now):
        clock = {"t": now}
        monkeypatch.setattr(azure, "_clock", lambda: clock["t"])
        service = FakeMetadataService(lambda: clock["t"])
        monkeypatch.setattr(azure, "_urlopen", service)
        return clock, service

    def test_asks_the_metadata_service_for_a_cognitive_services_token(self, monkeypatch):
        _, service = self._service(monkeypatch, 1000.0)
        assert azure.managed_identity_token() == "token-1"
        request = service.requests[0]
        assert request.full_url.startswith(azure.IMDS_TOKEN_URL + "?")
        assert "resource=https%3A%2F%2Fcognitiveservices.azure.com%2F" in request.full_url
        assert request.get_header("Metadata") == "true"

    def test_keeps_the_token_while_it_has_more_than_the_margin_left(self, monkeypatch):
        clock, service = self._service(monkeypatch, 1000.0)
        azure.managed_identity_token()
        clock["t"] += 3600 - azure.REFRESH_MARGIN_S - 1
        assert azure.managed_identity_token() == "token-1"
        assert len(service.requests) == 1

    def test_fetches_a_new_token_inside_the_margin(self, monkeypatch):
        clock, service = self._service(monkeypatch, 1000.0)
        azure.managed_identity_token()
        clock["t"] += 3600 - azure.REFRESH_MARGIN_S + 1
        assert azure.managed_identity_token() == "token-2"
        assert len(service.requests) == 2


class TestCost:
    def test_prices_input_and_output_per_million_tokens(self):
        assert azure.azure_cost_usd("gpt-oss-120b", 1_000_000, 1_000_000) == pytest.approx(0.75)

    def test_an_unpriced_model_costs_nothing(self):
        assert azure.azure_cost_usd("no-such-deployment", 1_000_000, 1_000_000) == 0.0


class TestConstruction:
    def test_make_llm_builds_it_with_the_endpoint_and_the_identity_token(self):
        llm = make_llm("azure", model="gpt-oss-120b")
        assert isinstance(llm, azure.AzureLLM) and isinstance(llm, LLMCallBase)
        assert llm.model == "gpt-oss-120b"
        assert llm.base_url == ENDPOINT
        assert llm.token_provider is azure.managed_identity_token

    def test_calls_need_the_azure_creds_resource(self):
        assert azure.AzureLLM.prompt._chia_options["resources"] == {"azure_creds": 0.01}

    def test_no_endpoint_is_an_error_that_names_the_variable(self, monkeypatch):
        monkeypatch.delenv(azure.ENDPOINT_ENV)
        with pytest.raises(ValueError, match=azure.ENDPOINT_ENV):
            make_llm("azure", model="gpt-oss-120b")

    def test_phi_4_caps_its_output_to_fit_its_context(self):
        assert make_llm("azure", model="Phi-4").max_tokens == azure.MAX_OUTPUT_TOKENS["Phi-4"]

    def test_other_models_keep_chia_s_cap_and_an_explicit_cap_wins(self):
        assert make_llm("azure", model="gpt-oss-120b").max_tokens == 16000
        assert make_llm("azure", model="Phi-4", max_tokens=1000).max_tokens == 1000

    def test_there_is_no_default_model(self):
        with pytest.raises(TypeError):
            make_llm("azure")


class TestReplyUsage:
    def _llm_answering(self, monkeypatch, meta, reply=None):
        reply = reply or QueryResult(result="done", returncode=0, stderr="", stream_result="log", success=True)

        def fake_prompt(self, user_message, tools=[]):
            self._last_metadata = dict(meta)
            return reply

        monkeypatch.setattr(OpenAICompatLLM, "prompt", fake_prompt)
        return azure.AzureLLM(model="gpt-oss-120b")

    def test_the_reply_carries_tokens_turns_and_cost(self, monkeypatch):
        llm = self._llm_answering(monkeypatch, {"input_tokens": 2000, "output_tokens": 500, "num_turns": 3})
        out = azure.AzureLLM.prompt(llm, "hi")
        assert isinstance(out, VertexQueryResult)
        assert out.result == "done" and out.success
        assert out.usage == {
            "model": "gpt-oss-120b", "input_tokens": 2000, "output_tokens": 500, "thinking_tokens": 0,
            "cost_usd": pytest.approx((2000 * 0.15 + 500 * 0.60) / 1e6), "requests": 3,
        }
        assert extract_cost_usd(out) == pytest.approx(0.0006)

    def test_the_usage_names_no_backend_so_no_free_tier_call_log_is_written(self, monkeypatch):
        llm = self._llm_answering(monkeypatch, {"input_tokens": 1, "output_tokens": 1, "num_turns": 1})
        assert "backend" not in azure.AzureLLM.prompt(llm, "hi").usage

    def test_a_call_whose_retries_all_failed_counts_nothing(self, monkeypatch):
        failed = QueryResult(result="", returncode=-1, stderr="", stream_result="", success=False)
        llm = self._llm_answering(monkeypatch, {}, reply=failed)
        out = azure.AzureLLM.prompt(llm, "hi")
        assert not out.success
        assert out.usage["input_tokens"] == 0 and out.usage["cost_usd"] == 0.0


def _response(text="", calls=None, finish="stop", tokens=(10, 5)):
    return SimpleNamespace(
        choices=[SimpleNamespace(finish_reason=finish, message=SimpleNamespace(content=text, tool_calls=calls))],
        usage=SimpleNamespace(prompt_tokens=tokens[0], completion_tokens=tokens[1]),
    )


class TestEmptyReplies:
    """gpt-oss can end a turn with neither text nor a tool call; the backend asks again."""

    def _ask(self, responses, tools=({"type": "function"},)):
        left = list(responses)
        messages = [{"role": "user", "content": "fix it"}]
        sizes = []

        async def create(**kwargs):
            sizes.append(len(kwargs["messages"]))
            return left.pop(0)

        kwargs = {"messages": messages, **({"tools": list(tools)} if tools else {})}
        out = asyncio.run(azure.nudge_empty_replies(create)(**kwargs))
        return out, messages, sizes

    def test_an_empty_reply_gets_the_nudge_and_its_tokens_are_counted(self):
        out, messages, sizes = self._ask([_response(), _response("done", tokens=(20, 7))])
        assert out.choices[0].message.content == "done"
        assert messages[1:] == [{"role": "user", "content": azure.EMPTY_REPLY_NUDGE}]
        assert sizes == [1, 2]
        assert (out.usage.prompt_tokens, out.usage.completion_tokens) == (30, 12)

    def test_it_stops_after_the_last_nudge(self):
        out, messages, sizes = self._ask([_response()] * (azure.MAX_NUDGES + 1))
        assert len(sizes) == azure.MAX_NUDGES + 1
        assert not out.choices[0].message.content

    @pytest.mark.parametrize("reply", [
        _response("done"), _response(calls=["call"], finish="tool_calls"), _response(finish="length"),
    ])
    def test_text_a_tool_call_and_a_cut_off_reply_pass_through(self, reply):
        out, messages, sizes = self._ask([reply])
        assert out is reply and len(messages) == 1 and sizes == [1]

    def test_a_request_without_tools_is_not_asked_again(self):
        _, messages, sizes = self._ask([_response()], tools=())
        assert len(messages) == 1 and sizes == [1]

    def test_the_client_the_tool_loop_uses_has_the_nudge(self, monkeypatch):
        async def create(**kwargs):
            return replies.pop(0)

        replies = [_response(), _response("done")]
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        monkeypatch.setattr(OpenAICompatLLM, "_make_client", lambda self: client)
        made = azure.AzureLLM(model="gpt-oss-120b")._make_client()
        out = asyncio.run(made.chat.completions.create(messages=[], tools=[{}]))
        assert out.choices[0].message.content == "done" and replies == []
