"""llama.cpp backend tests. A tiny in-process HTTP server plays llama-server,
so the real HTTP path (payload, parsing, retries) is exercised with no model."""
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

os.environ.setdefault("ORCHESTRA_LLM_BACKEND", "mock")
os.environ.setdefault("ORCHESTRA_DATA_DIR", "/tmp/orchestra-test")

import pytest

from orchestra.core.config import settings
from orchestra.llm.adapter import LLMError
from orchestra.llm.backends import (LlamaCppClient, MockLLM, _tool_schema,
                                    _to_openai, get_llm)


class _Handler(BaseHTTPRequestHandler):
    replies: list = []          # queue of (status, body-dict)
    seen: list = []             # every request payload + headers

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).seen.append((self.path, body, dict(self.headers)))
        status, payload = type(self).replies.pop(0)
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


def _msg(content="", tool_calls=None):
    m = {"role": "assistant", "content": content}
    if tool_calls:
        m["tool_calls"] = tool_calls
    return 200, {"choices": [{"message": m}]}


@pytest.fixture
def server(monkeypatch):
    _Handler.replies, _Handler.seen = [], []
    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setattr(settings, "llamacpp_base_url",
                        f"http://127.0.0.1:{srv.server_port}")
    monkeypatch.setattr(settings, "retry_backoff_s", 0.0)
    yield _Handler
    srv.shutdown()


def add(a: int, b: int) -> str:
    """Add two integers."""
    return str(a + b)


def test_factory_selects_llamacpp(monkeypatch):
    monkeypatch.setattr(settings, "llm_backend", "llamacpp")
    assert isinstance(get_llm("main"), LlamaCppClient)
    monkeypatch.setattr(settings, "llm_backend", "mock")
    assert isinstance(get_llm("main"), MockLLM)


def test_ollama_remains_default():
    assert type(settings).model_fields["llm_backend"].default == "ollama"


def test_plain_reply(server):
    server.replies.append(_msg("hello"))
    r = LlamaCppClient("qwen").chat([{"role": "user", "content": "hi"}])
    assert r.text == "hello" and not r.tool_calls and r.model == "qwen"
    path, body, _ = server.seen[0]
    assert path == "/v1/chat/completions"
    assert body["model"] == "qwen" and body["stream"] is False
    assert "tools" not in body and "response_format" not in body


def test_json_mode_sets_response_format(server):
    server.replies.append(_msg('{"tasks": []}'))
    LlamaCppClient("m").chat([{"role": "user", "content": "x"}], json_mode=True)
    assert server.seen[0][1]["response_format"] == {"type": "json_object"}


def test_native_tool_call_is_parsed(server):
    server.replies.append(_msg("", [{"id": "c1", "type": "function", "function": {
        "name": "add", "arguments": json.dumps({"a": 6, "b": 7})}}]))
    r = LlamaCppClient("m").chat([{"role": "user", "content": "6+7"}], tools=[add])
    assert r.wants_tools
    assert (r.tool_calls[0].name, r.tool_calls[0].args, r.tool_calls[0].id) == (
        "add", {"a": 6, "b": 7}, "c1")
    sent = server.seen[0][1]["tools"][0]["function"]
    assert sent["name"] == "add" and sent["parameters"]["required"] == ["a", "b"]


def test_tool_call_printed_as_text_is_recovered(server):
    server.replies.append(_msg('{"name": "add", "arguments": {"a": 1, "b": 2}}'))
    r = LlamaCppClient("m").chat([{"role": "user", "content": "x"}], tools=[add])
    assert r.tool_calls and r.tool_calls[0].args == {"a": 1, "b": 2}


def test_hallucinated_tool_is_not_recovered(server):
    server.replies.append(_msg('{"name": "rm_rf", "arguments": {}}'))
    r = LlamaCppClient("m").chat([{"role": "user", "content": "x"}], tools=[add])
    assert not r.tool_calls


def test_bad_argument_json_does_not_crash(server):
    server.replies.append(_msg("", [{"id": "c", "function": {
        "name": "add", "arguments": "{not json"}}]))
    r = LlamaCppClient("m").chat([{"role": "user", "content": "x"}], tools=[add])
    assert r.tool_calls[0].args == {}


def test_retries_then_succeeds(server):
    server.replies += [(500, {"error": "busy"}), _msg("ok")]
    r = LlamaCppClient("m").chat([{"role": "user", "content": "x"}])
    assert r.text == "ok" and len(server.seen) == 2


def test_raises_after_retries(server, monkeypatch):
    monkeypatch.setattr(settings, "max_retries", 1)
    server.replies += [(500, {}), (500, {})]
    with pytest.raises(LLMError):
        LlamaCppClient("m").chat([{"role": "user", "content": "x"}])


def test_api_key_sent_when_configured(server, monkeypatch):
    monkeypatch.setattr(settings, "llamacpp_api_key", "sekret")
    server.replies.append(_msg("ok"))
    LlamaCppClient("m").chat([{"role": "user", "content": "x"}])
    assert server.seen[0][2]["Authorization"] == "Bearer sekret"


def test_tool_turns_replayed_as_user_turns():
    out = _to_openai([{"role": "assistant", "content": "[tool calls]"},
                      {"role": "tool", "content": "42", "tool_call_id": "c1"}])
    assert out[1] == {"role": "user", "content": "[tool result]\n42"}
    assert all("tool_call_id" not in m for m in out)


def test_tool_schema_types_and_defaults():
    def f(path: str, n: int = 3, flag: bool = False):
        """Doc."""
    s = _tool_schema(f)["function"]
    assert s["description"] == "Doc."
    assert s["parameters"]["properties"] == {
        "path": {"type": "string"}, "n": {"type": "integer"},
        "flag": {"type": "boolean"}}
    assert s["parameters"]["required"] == ["path"]
