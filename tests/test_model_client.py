"""The model client must wait when the server asks, and then say so clearly."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from ci_triage import model_client
from ci_triage.model_client import ModelQuotaError, PatientClient, retry_after_seconds


COMPLETION = {
    "id": "chatcmpl-test",
    "object": "chat.completion",
    "created": 0,
    "model": "test-model",
    "choices": [
        {"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}
    ],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}


def _rate_limit_error(body: str, headers: dict | None = None) -> Exception:
    request = httpx.Request("POST", "https://example.test/v1/chat/completions")
    response = httpx.Response(429, text=body, headers=headers or {}, request=request)
    return model_client.openai.RateLimitError("rate limited", response=response, body=None)


def test_reads_the_wait_from_the_error_body() -> None:
    error = _rate_limit_error(
        '{"error":{"message":"Quota exceeded. Please retry in 22.672251704s."}}'
    )
    assert retry_after_seconds(error) == pytest.approx(22.672251704)


def test_reads_the_retry_delay_field() -> None:
    error = _rate_limit_error('{"error":{"details":[{"retryDelay":"12s"}]}}')
    assert retry_after_seconds(error) == 12.0


def test_prefers_the_retry_after_header() -> None:
    error = _rate_limit_error("no hint here", headers={"retry-after": "30"})
    assert retry_after_seconds(error) == 30.0


def test_returns_the_default_when_the_server_says_nothing() -> None:
    error = _rate_limit_error("plain 429")
    assert retry_after_seconds(error, default=5.0) == 5.0
    assert retry_after_seconds(error) is None


def _client(handler, waits: list[float]) -> PatientClient:
    transport = httpx.MockTransport(handler)

    async def _sleep(seconds: float) -> None:
        waits.append(seconds)

    return PatientClient(
        api_key="test",
        base_url="https://example.test/v1",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=transport),
    )


def test_waits_the_time_the_server_asked_then_succeeds(monkeypatch) -> None:
    waits: list[float] = []
    seen: list[str] = []

    async def _sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(model_client.asyncio, "sleep", _sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if len(seen) < 3:
            return httpx.Response(429, text='{"error":{"message":"Please retry in 7s."}}')
        return httpx.Response(200, json=COMPLETION)

    client = _client(handler, waits)

    async def go() -> str:
        response = await client.chat.completions.create(
            model="test-model", messages=[{"role": "user", "content": "hi"}]
        )
        return response.choices[0].message.content or ""

    assert asyncio.run(go()) == "ok"
    assert waits == [7.0, 7.0]
    assert len(seen) == 3


def test_gives_up_with_a_clear_error_when_the_quota_is_gone(monkeypatch) -> None:
    waits: list[float] = []
    calls: list[str] = []

    async def _sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(model_client.asyncio, "sleep", _sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(429, text='{"error":{"message":"Please retry in 1s."}}')

    client = _client(handler, waits)

    async def go() -> None:
        await client.chat.completions.create(
            model="test-model", messages=[{"role": "user", "content": "hi"}]
        )

    with pytest.raises(ModelQuotaError) as caught:
        asyncio.run(go())

    assert len(calls) == PatientClient.attempts
    assert len(waits) == PatientClient.attempts - 1
    assert "429" in str(caught.value)
    assert "per minute" in str(caught.value)
