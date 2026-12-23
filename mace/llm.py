"""mace.llm -- pick an LLM backend by env var, one call site for all of them.

``MACE_LLM`` selects which real chia.models backend the loop talks to:
``vertex`` (default, the same default as every CLI), ``opencode``,
``claude``, ``antigravity``, or ``aistudio`` (Gemini on AI Studio's free
tier; see mace.aistudio). ``MACE_LLM_BACKEND`` names the same choices and
wins over ``MACE_LLM`` and over a backend argument. Model and other per-backend knobs are
separate (``MACE_LLM_MODEL`` env var, or keyword overrides), so switching
backends is a config change, not a call-site change -- mace.loop and
mace.planner only ever see an LLMCallBase, never a specific class.

Each backend module is imported lazily, inside its own builder function:
their SDKs (anthropic, google-genai, ...) are optional dependencies this
project does not otherwise need, matching chia.models.vertex's own lazy
import of google-genai.
"""

from __future__ import annotations

import contextvars
import os
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator, Optional

from chia.base.llm_call import LLMCallBase, QueryResult


class UnknownLLMBackendError(ValueError):
    """MACE_LLM (or the backend argument) named something not recognized."""


# The most thinking tokens the Vertex calls made in the current context may spend; None leaves the amount to
# the model. CHIA builds each request's config itself, so mace.vertex reads this when it makes the request.
_THINKING_BUDGET: contextvars.ContextVar[Optional[int]] = contextvars.ContextVar("mace_thinking_budget", default=None)


def current_thinking_budget() -> Optional[int]:
    """The thinking-token cap in force for Vertex calls made now, or ``None``."""
    return _THINKING_BUDGET.get()


@contextmanager
def thinking_budget(tokens: Optional[int]) -> Iterator[None]:
    """Cap the thinking tokens of every Vertex call made in this block at
    *tokens*; ``None`` leaves the model's own choice. A backend that cannot
    cap thinking ignores it, and the previous cap returns on exit."""
    token = _THINKING_BUDGET.set(tokens)
    try:
        yield
    finally:
        _THINKING_BUDGET.reset(token)


# Vertex list prices in US dollars per million tokens, as (input, output),
# for prompts up to 200k tokens, as Google listed them on 2026-10-07.
# Gemini bills thinking tokens at the output price. The 2.5 Flash prices are
# the ones the hackathon paper used; gemini-3.8-flash's are its introductory
# prices, which end on 2026-12-31. A model missing here costs 0.0 while its
# tokens are still counted.
VERTEX_USD_PER_M_TOKENS: dict[str, tuple[float, float]] = {
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-2.5-pro": (1.25, 10.00),
    "gemini-3.1-pro-preview": (2.00, 12.00),
    "gemini-3-flash-preview": (0.50, 3.00),
    "gemini-3.8-flash": (0.75, 3.75),
}


def vertex_cost_usd(model: str, input_tokens: int, output_tokens: int, thinking_tokens: int) -> float:
    """Dollar cost of one Vertex call at :data:`VERTEX_USD_PER_M_TOKENS`."""
    prices = VERTEX_USD_PER_M_TOKENS.get(model)
    if prices is None:
        return 0.0
    input_price, output_price = prices
    return (input_tokens * input_price + (output_tokens + thinking_tokens) * output_price) / 1e6


@dataclass
class VertexQueryResult(QueryResult):
    """:class:`QueryResult` that carries one Vertex call's token counts.

    ``usage`` holds ``model``, ``input_tokens``, ``output_tokens``,
    ``thinking_tokens``, and ``cost_usd``, summed over every model turn of
    the call. It rides on the reply, so it survives a ``.chia_remote(...)``
    round-trip, as ``OpenCodeQueryResult.usage`` does.
    """

    usage: Optional[dict] = None


# This project's only funded backend -- confirmed reachable on its GCP
# project as of 2026-09-19. Only vertex gets a hardcoded default: forcing
# it onto opencode/claude/antigravity fed a vertex-only model id straight
# into their constructors regardless of --backend (a real regression --
# see default_model_for_backend's docstring).
DEFAULT_VERTEX_MODEL = "gemini-2.5-flash"


def default_model_for_backend(model: str | None, backend: str) -> str | None:
    """*model* if given; otherwise :data:`DEFAULT_VERTEX_MODEL` for
    ``backend == "vertex"``, or ``None`` for any other backend so it falls
    back to its own default instead.

    Every call site that wants a zero-flag default for vertex used to
    default its own ``--model``/``model`` value to ``DEFAULT_VERTEX_MODEL``
    unconditionally, which then got forced onto every backend regardless of
    which one was actually selected. Centralized here so the
    backend-conditional part of the logic exists in exactly one place.
    """
    if model is not None:
        return model
    return DEFAULT_VERTEX_MODEL if backend in ("vertex", "aistudio") else None


def creds_resource(backend: str) -> str:
    """The Ray resource a run must provide for *backend*'s calls: ``<backend>_creds``, except that the AI Studio
    backend inherits Vertex's ``prompt`` method, which asks for ``vertex_creds``."""
    return "vertex_creds" if backend == "aistudio" else f"{backend}_creds"


def extract_cost_usd(query: QueryResult) -> float:
    """Best-effort $ cost of one LLM call, from whatever its backend reports.

    Only backends whose QueryResult subclass carries usage data on the
    result itself survive a ``.chia_remote(...)`` round-trip:
    ``OpenCodeQueryResult.usage``, ``AntigravityQueryResult.usage``, and
    :class:`VertexQueryResult` ``.usage`` (from :mod:`mace.vertex`) do.
    Claude's cost tracking lives on the ``LLMCallBase`` instance's own
    ``_last_metadata`` instead (chia.models.claude), which is a different
    copy on the remote worker after dispatch and never visible back here,
    so this returns ``0.0`` for that backend.
    """
    usage = getattr(query, "usage", None)
    if not usage:
        return 0.0
    return float(usage.get("cost_usd", 0.0) or 0.0)


def _build_opencode(model, overrides):
    from chia.models.opencode import OpenCodeLLM

    kwargs = {"model": model} if model else {}
    kwargs.update(overrides)
    return OpenCodeLLM(**kwargs)


def _build_claude(model, overrides):
    from chia.models.claude import ClaudeCodeLLM

    kwargs = {"model": model} if model else {}
    kwargs.update(overrides)
    return ClaudeCodeLLM(**kwargs)


def _build_antigravity(model, overrides):
    from chia.models.antigravity import AntigravityLLM

    kwargs = {"model": model} if model else {}
    kwargs.update(overrides)
    return AntigravityLLM(**kwargs)


def _build_vertex(model, overrides):
    from mace.vertex import UsageVertexLLM

    kwargs = {"model": model} if model else {}
    kwargs.update(overrides)
    return UsageVertexLLM(**kwargs)  # raises TypeError if no model ends up set


def _build_aistudio(model, overrides):
    from mace.aistudio import AIStudioLLM

    kwargs = {"model": model} if model else {}
    kwargs.update(overrides)
    return AIStudioLLM(**kwargs)  # the key comes from GEMINI_API_KEY, read in the worker at call time


def _build_azure(model, overrides):
    from mace.azure import AzureLLM

    kwargs = {"model": model} if model else {}
    kwargs.update(overrides)
    return AzureLLM(**kwargs)  # the model is a deployment name; there is no default


_BACKENDS = {
    "opencode": _build_opencode,
    "claude": _build_claude,
    "antigravity": _build_antigravity,
    "vertex": _build_vertex,
    "aistudio": _build_aistudio,
    "azure": _build_azure,
}


def make_llm(backend: str | None = None, **overrides) -> LLMCallBase:
    """Construct the backend named by the ``MACE_LLM_BACKEND`` env var, else *backend*, else ``MACE_LLM``.

    With none set, the backend is ``vertex``. ``MACE_LLM_BACKEND`` comes first, over an explicit *backend*,
    because every script passes ``--backend vertex`` by default and the variable must still switch a run to
    ``aistudio``; the two differ only in who pays and in the quota (see :mod:`mace.aistudio`).
    ``MACE_LLM_MODEL`` (if set) becomes the backend's ``model``, and vertex and aistudio fall back to
    :data:`DEFAULT_VERTEX_MODEL`; *overrides* are forwarded to the backend's constructor verbatim and take
    precedence over both, so ``make_llm(model="...")`` always wins.

    Raises:
        UnknownLLMBackendError: the backend name isn't one of opencode/
            claude/antigravity/vertex/aistudio/azure.
    """
    backend = (
        os.environ.get("MACE_LLM_BACKEND") or backend or os.environ.get("MACE_LLM", "vertex")
    ).lower()
    builder = _BACKENDS.get(backend)
    if builder is None:
        raise UnknownLLMBackendError(
            f"MACE_LLM must be one of {sorted(_BACKENDS)}, got {backend!r}"
        )
    model = default_model_for_backend(os.environ.get("MACE_LLM_MODEL"), backend)
    return builder(model, overrides)
