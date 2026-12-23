"""mace.azure -- models other than Gemini through Azure AI Foundry, for the model comparison.

``make_llm("azure", model=<deployment>)`` sends each call to the OpenAI-compatible endpoint of an Azure AI Services
resource, which ``MACE_AZURE_ENDPOINT`` names (``https://<resource>.openai.azure.com/openai/v1/``). The model is the
name of a deployment in that resource; the deployments here carry their model's name. CHIA's
:class:`~chia.models.openai_compat.OpenAICompatLLM` runs the tool loop over the same MCP tool servers as the Vertex
backend, and needs the ``openai`` package (``pip install -e ".[azure]"``).

The backend signs in with the managed identity of the Azure VM it runs on: each client asks the instance metadata
service for a Cognitive Services token, so no key is stored. A token is kept until five minutes before it expires.

Each reply is a :class:`~mace.llm.VertexQueryResult`, whose ``usage`` sums the input and output tokens of every model
turn and prices them at :data:`AZURE_USD_PER_M_TOKENS`. Azure counts reasoning tokens in the output tokens, so
``thinking_tokens`` is 0. As with Vertex, a call that raises records nothing.

gpt-oss-120b sometimes writes a tool call into its reasoning text, and Azure then returns neither text nor a call, which
would end CHIA's tool loop. The backend answers such a reply with :data:`EMPTY_REPLY_NUDGE` and asks again.

Two of the deployments cannot run ``rtl`` tasks, whose agent has four tools: Phi-4's takes no tools, and
Llama-3.3-70B-Instruct's takes one tool per request.
"""

from __future__ import annotations

import json
import os
import threading
import time
import urllib.parse
import urllib.request
from typing import TYPE_CHECKING, List, Optional

from chia.base.ChiaFunction import ChiaFunction
from chia.models.openai_compat import OpenAICompatLLM

from mace.llm import VertexQueryResult

if TYPE_CHECKING:
    from chia.base.tools.ChiaTool import ChiaTool

ENDPOINT_ENV = "MACE_AZURE_ENDPOINT"
TOKEN_RESOURCE = "https://cognitiveservices.azure.com/"
IMDS_TOKEN_URL = "http://169.254.169.254/metadata/identity/oauth2/token"
REFRESH_MARGIN_S = 300

# Azure list prices in US dollars per million tokens, as (input, output), for global deployments, from the Azure
# retail prices API on 2026-12-23. A model missing here costs 0.0 while its tokens are still counted.
AZURE_USD_PER_M_TOKENS: dict[str, tuple[float, float]] = {
    "gpt-oss-120b": (0.15, 0.60),
    "gpt-4.1-mini": (0.40, 1.60),
    "Llama-3.3-70B-Instruct": (0.71, 0.71),
    "Phi-4": (0.125, 0.50),
}

# The output-token cap of each call, where CHIA's default of 16000 does not fit: Phi-4's context holds 16384 tokens,
# prompt and reply together.
MAX_OUTPUT_TOKENS: dict[str, int] = {"Phi-4": 4096}

# Sent after a reply that holds neither text nor a tool call, at most MAX_NUDGES times for each model turn.
EMPTY_REPLY_NUDGE = "Your last reply held no tool call and no text. Call a tool, or give your final answer as text."
MAX_NUDGES = 3

# Replaced by tests.
_clock = time.time
_urlopen = urllib.request.urlopen

_token_lock = threading.Lock()
_token: Optional[tuple[str, float]] = None


def azure_cost_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    """Dollar cost of one call at :data:`AZURE_USD_PER_M_TOKENS`."""
    prices = AZURE_USD_PER_M_TOKENS.get(model)
    if prices is None:
        return 0.0
    return (input_tokens * prices[0] + output_tokens * prices[1]) / 1e6


def managed_identity_token() -> str:
    """A Cognitive Services token for this VM's managed identity, from the instance metadata service.

    The token is kept in the process and fetched again once it has less than :data:`REFRESH_MARGIN_S` left.
    """
    global _token
    with _token_lock:
        if _token is not None and _token[1] - REFRESH_MARGIN_S > _clock():
            return _token[0]
        query = urllib.parse.urlencode({"api-version": "2018-02-01", "resource": TOKEN_RESOURCE})
        request = urllib.request.Request(f"{IMDS_TOKEN_URL}?{query}", headers={"Metadata": "true"})
        with _urlopen(request, timeout=10) as response:
            data = json.load(response)
        _token = (data["access_token"], float(data["expires_on"]))
        return _token[0]


def _is_empty(response) -> bool:
    """Whether *response* ended normally with neither text nor a tool call."""
    choice = response.choices[0]
    return choice.finish_reason == "stop" and not choice.message.content and not choice.message.tool_calls


def nudge_empty_replies(create):
    """Wrap a chat-completions *create* so that an empty reply to a request with tools is asked again.

    The nudge joins the caller's own ``messages`` list, so later turns see it too. The tokens of the empty replies are
    added to the usage of the reply that is returned.
    """

    async def create_with_nudges(**kwargs):
        response = await create(**kwargs)
        for _ in range(MAX_NUDGES):
            if not kwargs.get("tools") or not _is_empty(response):
                break
            kwargs["messages"].append({"role": "user", "content": EMPTY_REPLY_NUDGE})
            empty, response = response, await create(**kwargs)
            if empty.usage is not None and response.usage is not None:
                response.usage.prompt_tokens += empty.usage.prompt_tokens
                response.usage.completion_tokens += empty.usage.completion_tokens
        return response

    return create_with_nudges


class AzureLLM(OpenAICompatLLM):
    """:class:`OpenAICompatLLM` on an Azure AI Foundry endpoint, signed in with the VM's managed identity."""

    def __init__(self, model: str, base_url: Optional[str] = None, **kwargs):
        base_url = base_url or os.environ.get(ENDPOINT_ENV)
        if not base_url:
            raise ValueError(f"the azure backend needs {ENDPOINT_ENV}, the resource's /openai/v1/ endpoint")
        kwargs.setdefault("token_provider", managed_identity_token)
        kwargs.setdefault("logging_name", "azure")
        if model in MAX_OUTPUT_TOKENS:
            kwargs.setdefault("max_tokens", MAX_OUTPUT_TOKENS[model])
        super().__init__(model=model, base_url=base_url, **kwargs)

    def _make_client(self):
        client = super()._make_client()
        client.chat.completions.create = nudge_empty_replies(client.chat.completions.create)
        return client

    @ChiaFunction(resources={"azure_creds": 0.01})
    def prompt(self, user_message: str, tools: Optional[List["ChiaTool"]] = []) -> VertexQueryResult:
        reply = OpenAICompatLLM.prompt(self, user_message, tools)
        meta = self._last_metadata or {}
        input_tokens = int(meta.get("input_tokens", 0) or 0)
        output_tokens = int(meta.get("output_tokens", 0) or 0)
        return VertexQueryResult(
            result=reply.result,
            returncode=reply.returncode,
            stderr=reply.stderr,
            stream_result=reply.stream_result,
            success=reply.success,
            usage={
                "model": self.model,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "thinking_tokens": 0,
                "cost_usd": azure_cost_usd(self.model, input_tokens, output_tokens),
                "requests": int(meta.get("num_turns", 0) or 0),
            },
        )
