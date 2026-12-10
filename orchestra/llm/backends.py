"""Concrete LLM backends.

OllamaClient  -> runs on the TARGET machine (Linux Mint + Ollama).
LlamaCppClient -> llama.cpp `llama-server` (OpenAI-compatible HTTP API).
MockLLM       -> runs anywhere; scripted replies for deterministic tests.

factory() picks the backend from config — the rest of the codebase
never knows which one it got.
"""
from __future__ import annotations

import inspect
import json
import logging
import time
from collections import deque
from typing import Any, Callable

from ..core.config import settings
from .adapter import (LLMClient, LLMReply, ToolCall, recover_tool_calls,
                      with_retries)

logger = logging.getLogger(__name__)


# ── Real backend (lazy import: langchain_ollama only needed at runtime) ──
class OllamaClient(LLMClient):
    def __init__(self, model: str):
        self.model = model

    def chat(self, messages, *, tools=None, json_mode=False,
             temperature=0.0) -> LLMReply:
        from langchain_ollama import ChatOllama  # imported here on purpose

        def _call() -> LLMReply:
            llm = ChatOllama(
                model=self.model,
                base_url=settings.ollama_base_url,
                temperature=temperature,
                format="json" if json_mode else None,
                timeout=settings.request_timeout_s,
            )
            if tools:
                llm = llm.bind_tools(tools)
            t0 = time.perf_counter()
            resp = llm.invoke(_to_langchain(messages))
            latency = time.perf_counter() - t0
            calls = tuple(
                ToolCall(tc.get("name", ""), tc.get("args", {}), tc.get("id", ""))
                for tc in (getattr(resp, "tool_calls", None) or [])
            )
            if not calls and tools:
                allowed = {getattr(t, "__name__", "") for t in tools}
                calls = recover_tool_calls(resp.content or "", allowed)
                if calls:
                    logger.warning(
                        "ollama:%s | recovered %d tool call(s) printed as text",
                        self.model, len(calls))
            return LLMReply(text=resp.content or "", tool_calls=calls,
                            model=self.model, latency_s=latency)

        return with_retries(_call, max_retries=settings.max_retries,
                            backoff_s=settings.retry_backoff_s,
                            label=f"ollama:{self.model}")


# ── llama.cpp backend (llama-server, OpenAI-compatible API) ────────
_JSON_TYPES = {int: "integer", float: "number", bool: "boolean",
               str: "string", list: "array", dict: "object"}


def _tool_schema(fn: Callable) -> dict[str, Any]:
    """OpenAI tool schema from a registered tool's signature + docstring."""
    props: dict[str, Any] = {}
    required: list[str] = []
    for name, p in inspect.signature(fn).parameters.items():
        ann = p.annotation if p.annotation is not inspect.Parameter.empty else str
        props[name] = {"type": _JSON_TYPES.get(ann, "string")}
        if p.default is inspect.Parameter.empty:
            required.append(name)
    return {"type": "function", "function": {
        "name": fn.__name__,
        "description": inspect.getdoc(fn) or "",
        "parameters": {"type": "object", "properties": props,
                       "required": required}}}


def _to_openai(messages: list[dict[str, str]]) -> list[dict[str, str]]:
    """Orchestra keeps flat transcripts (an assistant stub followed by tool
    results). Strict chat templates reject a `tool` turn that has no matching
    assistant tool_calls, so tool output is replayed as a user turn."""
    out = []
    for m in messages:
        if m["role"] == "tool":
            out.append({"role": "user",
                        "content": f"[tool result]\n{m['content']}"})
        else:
            out.append({"role": m["role"], "content": m["content"]})
    return out


class LlamaCppClient(LLMClient):
    """Talks to `llama-server` over /v1/chat/completions.

    Start the server with `--jinja` so native tool calling works; if the
    model prints a tool call as text instead, recover_tool_calls() catches it.
    """

    def __init__(self, model: str):
        self.model = model

    def chat(self, messages, *, tools=None, json_mode=False,
             temperature=0.0) -> LLMReply:
        import httpx  # already a dependency (FastAPI stack)

        payload: dict[str, Any] = {
            "model": self.model,
            "messages": _to_openai(messages),
            "temperature": temperature,
            "stream": False,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        if tools:
            payload["tools"] = [_tool_schema(t) for t in tools]
        headers = {}
        if settings.llamacpp_api_key:
            headers["Authorization"] = f"Bearer {settings.llamacpp_api_key}"
        url = settings.llamacpp_base_url.rstrip("/") + "/v1/chat/completions"

        def _call() -> LLMReply:
            t0 = time.perf_counter()
            r = httpx.post(url, json=payload, headers=headers,
                           timeout=settings.request_timeout_s)
            r.raise_for_status()
            latency = time.perf_counter() - t0
            msg = r.json()["choices"][0]["message"]
            calls = []
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function", {})
                raw = fn.get("arguments", {})
                try:
                    args = json.loads(raw) if isinstance(raw, str) else dict(raw)
                except (json.JSONDecodeError, TypeError, ValueError):
                    args = {}
                calls.append(ToolCall(fn.get("name", ""), args, tc.get("id", "")))
            text = msg.get("content") or ""
            calls = tuple(calls)
            if not calls and tools:
                allowed = {getattr(t, "__name__", "") for t in tools}
                calls = recover_tool_calls(text, allowed)
                if calls:
                    logger.warning(
                        "llamacpp:%s | recovered %d tool call(s) printed as text",
                        self.model, len(calls))
            return LLMReply(text=text, tool_calls=calls,
                            model=self.model, latency_s=latency)

        return with_retries(_call, max_retries=settings.max_retries,
                            backoff_s=settings.retry_backoff_s,
                            label=f"llamacpp:{self.model}")


def _to_langchain(messages: list[dict[str, str]]):
    from langchain_core.messages import (AIMessage, HumanMessage,
                                         SystemMessage, ToolMessage)
    role_map = {"system": SystemMessage, "user": HumanMessage,
                "assistant": AIMessage}
    out = []
    for m in messages:
        if m["role"] == "tool":
            out.append(ToolMessage(content=m["content"],
                                   tool_call_id=m.get("tool_call_id", "")))
        else:
            out.append(role_map[m["role"]](content=m["content"]))
    return out


# ── Mock backend (tests / dev on weak machines) ────────────────────
class MockLLM(LLMClient):
    """Deterministic scripted backend.

    queue(reply_or_text, ...) enqueues replies; chat() pops them in order.
    If the queue is empty, echoes a canned reply — tests stay predictable.
    """

    def __init__(self, model: str = "mock"):
        self.model = model
        self._script: deque[LLMReply] = deque()
        self.calls: list[dict[str, Any]] = []  # spy: every request recorded

    def queue(self, *replies: LLMReply | str) -> "MockLLM":
        for r in replies:
            self._script.append(
                r if isinstance(r, LLMReply) else LLMReply(text=r, model=self.model)
            )
        return self

    def chat(self, messages, *, tools=None, json_mode=False,
             temperature=0.0) -> LLMReply:
        self.calls.append({
            "messages": messages,
            "tools": [getattr(t, "__name__", str(t)) for t in (tools or [])],
            "json_mode": json_mode,
            "temperature": temperature,
        })
        if self._script:
            return self._script.popleft()
        return LLMReply(text='{"tasks": []}' if json_mode else "mock-reply",
                        model=self.model)


# ── Factory ────────────────────────────────────────────────────────
_mock_singletons: dict[str, MockLLM] = {}


def get_llm(tier: str = "main") -> LLMClient:
    """tier: 'main' (reasoning) or 'fast' (classification/extraction)."""
    model = settings.main_model if tier == "main" else settings.fast_model
    if settings.llm_backend == "mock":
        return _mock_singletons.setdefault(tier, MockLLM(f"mock-{tier}"))
    if settings.llm_backend == "llamacpp":
        return LlamaCppClient(model)
    return OllamaClient(model)
