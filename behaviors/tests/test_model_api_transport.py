"""How every model API's transport treats a provider that fails, in both of `generate`'s modes.

The transport (`implementations/models/_raw_stream.py`) is shared by the adapters, and reads a
streamed body or a whole body. Each test runs against every adapter, both streaming and not, so
that a rule for one mode also holds for the other.
"""

import dataclasses
import json
from collections.abc import AsyncIterator, Callable

import anyio
import httpx2
import pytest
from anthropic import AsyncAnthropic
from openai import AsyncOpenAI

from behaviors.implementations.dialects.gemini_generate_content import encode_gemini_request
from behaviors.implementations.models.anthropic import AnthropicMessagesAPI
from behaviors.implementations.models.gemini import GeminiClient, GeminiGenerateContentAPI
from behaviors.implementations.models.openai_compatible import OpenAICompatibleAPI
from behaviors.implementations.models.openai_responses import OpenAIResponsesAPI
from behaviors.interfaces.dialect_codecs import CodecError
from behaviors.interfaces.model_apis import ModelAPI
from behaviors.types.content import ContentText
from behaviors.types.dialect import DialectExtras
from behaviors.types.failure import ModelCallFailure
from behaviors.types.message import UserMessage
from behaviors.types.response import ModelRequest, SamplingParams

pytestmark = pytest.mark.anyio

_REQUEST = ModelRequest(
    context=(UserMessage(content=(ContentText(text="hi"),)),),
    tools=(),
    tool_choice=None,
    parallel_tool_calls=None,
    sampling=SamplingParams(max_tokens=16),
)


def _event(name: str | None, data: dict[str, object]) -> bytes:
    prefix = f"event: {name}\n" if name is not None else ""
    return f"{prefix}data: {json.dumps(data)}\n\n".encode()


# A valid first event of each dialect's stream. A whole body's first piece is part of a JSON
# object, which no test lets finish.
_FIRST_EVENTS = {
    "anthropic": _event(
        "message_start",
        {
            "type": "message_start",
            "message": {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": "m",
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 0},
            },
        },
    ),
    "chat": _event(
        None,
        {
            "id": "c1",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "m",
            "choices": [{"index": 0, "delta": {"content": "he"}, "finish_reason": None}],
        },
    ),
    "gemini": _event(
        None,
        {
            "candidates": [{"content": {"role": "model", "parts": [{"text": "he"}]}, "index": 0}],
            "modelVersion": "m",
        },
    ),
    "responses": _event(
        "response.created",
        {
            "type": "response.created",
            "sequence_number": 0,
            "response": {
                "id": "r1",
                "object": "response",
                "created_at": 0,
                "model": "m",
                "output": [],
                "status": "in_progress",
                "parallel_tool_calls": True,
                "tool_choice": "auto",
                "tools": [],
            },
        },
    ),
}
_PARTIAL_BODY = b'{"id": "1", "content": ['

Handler = Callable[[httpx2.Request], httpx2.Response]


def _api(kind: str, streaming: bool, handler: Handler) -> ModelAPI:
    http = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    if kind == "anthropic":
        return AnthropicMessagesAPI(
            "m",
            client=AsyncAnthropic(api_key="k", max_retries=0, http_client=http),
            stream_in_generate=streaming,
        )
    if kind == "gemini":
        return GeminiGenerateContentAPI(
            "m",
            client=GeminiClient(api_key="k", base_url="http://x.test", http_client=http),
            stream_in_generate=streaming,
        )
    client = AsyncOpenAI(api_key="k", base_url="http://x.test/v1", max_retries=0, http_client=http)
    if kind == "chat":
        return OpenAICompatibleAPI("m", client=client, stream_in_generate=streaming)
    return OpenAIResponsesAPI("m", client=client, stream_in_generate=streaming)


def _first_piece(kind: str, streaming: bool) -> bytes:
    return _FIRST_EVENTS[kind] if streaming else _PARTIAL_BODY


def _answer(streaming: bool, body: httpx2.AsyncByteStream) -> httpx2.Response:
    content_type = "text/event-stream" if streaming else "application/json"
    return httpx2.Response(200, headers={"content-type": content_type}, stream=body)


_CASES = pytest.mark.parametrize(
    ("kind", "streaming"),
    [(kind, streaming) for kind in sorted(_FIRST_EVENTS) for streaming in (True, False)],
)


@_CASES
async def test_a_status_error_is_a_failure(kind: str, streaming: bool) -> None:
    body = {"error": {"type": "rate_limit_error", "message": "slow down"}}
    sent: list[httpx2.Request] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return httpx2.Response(429, json=body)

    result = await _api(kind, streaming, answer).generate(_REQUEST)
    assert isinstance(result, ModelCallFailure)
    assert (result.category, result.provider_http_status) == ("rate_limited", 429)
    assert len(sent) == 1  # the caller decides on retries, not the transport


@_CASES
async def test_a_connection_error_is_an_overload_failure(kind: str, streaming: bool) -> None:
    def refuse(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused")

    result = await _api(kind, streaming, refuse).generate(_REQUEST)
    assert isinstance(result, ModelCallFailure)
    assert (result.category, result.provider_http_status) == ("overloaded", None)


class _DyingBody(httpx2.AsyncByteStream):
    """A first piece of the body, then the connection drops."""

    def __init__(self, first: bytes):
        self._first = first

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self._first
        raise httpx2.RemoteProtocolError("peer closed connection without sending complete body")


@_CASES
async def test_a_body_that_stops_partway_is_an_overload_failure(kind: str, streaming: bool) -> None:
    first = _first_piece(kind, streaming)
    api = _api(kind, streaming, lambda request: _answer(streaming, _DyingBody(first)))
    result = await api.generate(_REQUEST)
    assert isinstance(result, ModelCallFailure)
    assert result.category == "overloaded"


class _StalledBody(httpx2.AsyncByteStream):
    """A first piece of the body, then nothing; closing it fails, as a connection's close can."""

    def __init__(self, first: bytes):
        self._first = first

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self._first
        await anyio.sleep_forever()

    async def aclose(self) -> None:
        raise httpx2.ReadError("connection reset while closing")


@_CASES
async def test_a_cancelled_read_stays_cancelled_when_the_close_fails(
    kind: str, streaming: bool
) -> None:
    first = _first_piece(kind, streaming)
    api = _api(kind, streaming, lambda request: _answer(streaming, _StalledBody(first)))
    # A result here would let a caller's timeout pass unnoticed, and be retried as an overload.
    with pytest.raises(TimeoutError):
        with anyio.fail_after(0.2):
            await api.generate(_REQUEST)


def _never_sent(request: httpx2.Request) -> httpx2.Response:
    raise AssertionError("the request was sent")


# Whether the response streams is the transport's choice, which it makes before it reads the
# response. A request setting that changed what the provider sends would have the transport read
# one kind of body as the other.


@pytest.mark.parametrize(
    ("kind", "streaming", "stream"),
    [
        (kind, streaming, stream)
        for kind in ("anthropic", "chat", "responses")
        for streaming in (True, False)
        for stream in (True, False)
    ],
)
async def test_a_request_that_sets_stream_is_refused(
    kind: str, streaming: bool, stream: bool
) -> None:
    request = dataclasses.replace(
        _REQUEST, sampling=SamplingParams(max_tokens=16, extra={"stream": stream})
    )
    with pytest.raises(CodecError, match="stream"):
        await _api(kind, streaming, _never_sent).generate(request)


@pytest.mark.parametrize("streaming", [True, False])
@pytest.mark.parametrize("api_type", [OpenAICompatibleAPI, OpenAIResponsesAPI])
async def test_an_extra_body_that_sets_stream_is_refused(
    api_type: type[OpenAICompatibleAPI] | type[OpenAIResponsesAPI], streaming: bool
) -> None:
    http = httpx2.AsyncClient(transport=httpx2.MockTransport(_never_sent))
    client = AsyncOpenAI(api_key="k", base_url="http://x.test/v1", max_retries=0, http_client=http)
    api = api_type("m", client=client, extra_body={"stream": True}, stream_in_generate=streaming)
    with pytest.raises(CodecError, match="stream"):
        await api.generate(_REQUEST)


@pytest.mark.parametrize("streaming", [True, False])
def test_gemini_extras_that_set_alt_are_refused(streaming: bool) -> None:
    request = dataclasses.replace(
        _REQUEST,
        extras=DialectExtras(dialect="gemini_generate_content", query=(("alt", "json"),)),
    )
    with pytest.raises(CodecError, match="alt"):
        encode_gemini_request("m", request, streaming=streaming)
