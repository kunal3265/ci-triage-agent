"""Webhook authentication, filtering, de-duplication and dispatch."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from ci_triage.config import Settings
from ci_triage.models import TriageStatus
from ci_triage import webhook as webhook_module
from ci_triage.webhook import (
    ConcurrencyGuard,
    DeliveryStore,
    PayloadTooLarge,
    create_app,
    read_limited_body,
    verify_signature,
)

SECRET = "a-test-webhook-secret"


class RecordingService:
    """Stand-in for TriageService that records which runs were triaged."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []

    def run(self, repo: str, run_id: int, **_: object) -> SimpleNamespace:
        self.calls.append((repo, run_id))
        return SimpleNamespace(
            status=TriageStatus.VERIFIED, total_tokens=0, estimated_cost_usd=0.0
        )


def _payload(*, conclusion: str = "failure", action: str = "completed") -> dict:
    return {
        "action": action,
        "repository": {"full_name": "acme/pricing-service"},
        "workflow_run": {"id": 4821, "conclusion": conclusion, "name": "ci"},
    }


def _sign(body: bytes, secret: str = SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


@pytest.fixture
def service() -> RecordingService:
    return RecordingService()


@pytest.fixture
def client(service: RecordingService) -> TestClient:
    settings = Settings(
        github_webhook_secret=SECRET,
        allowed_repositories="acme/pricing-service",
        sandbox_mode="local",
        post_comments=False,
    )
    return TestClient(create_app(settings, service_factory=lambda: service))


def _post(client: TestClient, payload: dict, *, event: str = "workflow_run", delivery: str = "d-1"):
    body = json.dumps(payload).encode()
    return client.post(
        "/webhook/github",
        content=body,
        headers={
            "X-GitHub-Event": event,
            "X-GitHub-Delivery": delivery,
            "X-Hub-Signature-256": _sign(body),
            "Content-Type": "application/json",
        },
    )


def test_healthz_is_a_bare_liveness_probe(client: TestClient) -> None:
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}, (
        "an unauthenticated probe must not describe the model, the allowlist or which "
        "credentials are configured"
    )


def test_the_api_schema_is_not_published(client: TestClient) -> None:
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404, path


def test_signature_verification_accepts_only_the_real_digest() -> None:
    body = b'{"hello":"world"}'
    assert verify_signature(SECRET, body, _sign(body))
    assert not verify_signature(SECRET, body, _sign(b'{"hello":"other"}'))
    assert not verify_signature(SECRET, body, None)
    assert not verify_signature(SECRET, body, "sha1=deadbeef")
    assert not verify_signature("", body, _sign(body))


def test_bad_signature_is_rejected_before_triage(client: TestClient, service) -> None:
    body = json.dumps(_payload()).encode()
    response = client.post(
        "/webhook/github",
        content=body,
        headers={"X-GitHub-Event": "workflow_run", "X-Hub-Signature-256": "sha256=" + "0" * 64},
    )
    assert response.status_code == 401
    assert service.calls == []


def test_missing_signature_is_rejected(client: TestClient) -> None:
    response = client.post("/webhook/github", json=_payload(), headers={"X-GitHub-Event": "workflow_run"})
    assert response.status_code == 401


def test_failed_run_is_accepted_and_triaged(client: TestClient, service) -> None:
    response = _post(client, _payload())
    assert response.status_code == 202
    assert response.json() == {"status": "accepted", "repo": "acme/pricing-service", "run_id": 4821}
    assert service.calls == [("acme/pricing-service", 4821)]


@pytest.mark.parametrize(
    ("payload", "event", "reason"),
    [
        (_payload(), "pull_request", "not handled"),
        (_payload(action="requested"), "workflow_run", "has not completed"),
        (_payload(conclusion="success"), "workflow_run", "is not a failure"),
        (_payload(conclusion="cancelled"), "workflow_run", "is not a failure"),
    ],
)
def test_irrelevant_events_are_acknowledged_and_ignored(
    client: TestClient, service, payload: dict, event: str, reason: str
) -> None:
    response = _post(client, payload, event=event, delivery=f"d-{event}-{reason}")
    assert response.status_code == 200
    assert response.json()["status"] == "ignored"
    assert reason in response.json()["reason"]
    assert service.calls == []


def test_repository_outside_the_allowlist_is_forbidden(client: TestClient, service) -> None:
    payload = _payload()
    payload["repository"]["full_name"] = "someone-else/private-repo"
    response = _post(client, payload, delivery="d-2")
    assert response.status_code == 403
    assert service.calls == []


def test_duplicate_delivery_is_not_triaged_twice(client: TestClient, service) -> None:
    first = _post(client, _payload(), delivery="same-delivery")
    second = _post(client, _payload(), delivery="same-delivery")
    assert first.status_code == 202
    assert second.status_code == 200
    assert second.json()["status"] == "duplicate"
    assert service.calls == [("acme/pricing-service", 4821)]


def test_payload_without_a_run_id_is_rejected(client: TestClient, service) -> None:
    payload = _payload()
    del payload["workflow_run"]["id"]
    response = _post(client, payload, delivery="d-3")
    assert response.status_code == 400
    assert service.calls == []


def test_invalid_json_is_rejected(client: TestClient) -> None:
    body = b"not json"
    response = client.post(
        "/webhook/github",
        content=body,
        headers={"X-GitHub-Event": "workflow_run", "X-Hub-Signature-256": _sign(body)},
    )
    assert response.status_code == 400


def test_service_failure_returns_503_instead_of_crashing(service) -> None:
    def broken() -> RecordingService:
        raise RuntimeError("no GitHub token")

    settings = Settings(github_webhook_secret=SECRET, sandbox_mode="local")
    client = TestClient(create_app(settings, service_factory=broken))
    response = _post(client, _payload(), delivery="d-4")
    assert response.status_code == 503


def test_secret_required_but_missing_is_a_startup_error() -> None:
    with pytest.raises(RuntimeError, match="GITHUB_WEBHOOK_SECRET"):
        create_app(Settings(webhook_secret_required=True, github_webhook_secret=None))


def test_a_secret_is_required_by_default() -> None:
    settings = Settings()
    assert settings.webhook_secret_required is True, "secure by default"

    with pytest.raises(RuntimeError, match="GITHUB_WEBHOOK_SECRET"):
        create_app(settings.model_copy(update={"github_webhook_secret": None}))


def test_unsigned_deliveries_are_rejected_when_a_secret_is_configured(
    client: TestClient, service: RecordingService
) -> None:
    response = client.post("/webhook/github", json=_payload(), headers={"X-GitHub-Event": "workflow_run"})
    assert response.status_code == 401
    assert service.calls == []


def test_oversized_body_is_rejected_before_it_is_buffered(
    client: TestClient, service: RecordingService, monkeypatch
) -> None:
    monkeypatch.setattr(webhook_module, "MAX_PAYLOAD_BYTES", 512)
    body = b'{"zen":"' + b"x" * 4096 + b'"}'

    response = client.post(
        "/webhook/github",
        content=body,
        headers={"X-GitHub-Event": "workflow_run", "X-Hub-Signature-256": _sign(body)},
    )

    assert response.status_code == 413
    assert service.calls == []


class _ChunkedRequest:
    """Minimal stand-in for starlette's Request streaming interface."""

    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = chunks
        self.consumed = 0

    async def stream(self):
        for chunk in self.chunks:
            self.consumed += 1
            yield chunk


def test_streaming_reader_stops_at_the_cap() -> None:
    request = _ChunkedRequest([b"a" * 400 for _ in range(5)])

    with pytest.raises(PayloadTooLarge):
        asyncio.run(read_limited_body(request, 1000))  # type: ignore[arg-type]

    assert request.consumed == 3, "the remaining chunks must never be pulled into memory"


def test_a_body_exactly_at_the_cap_is_accepted() -> None:
    request = _ChunkedRequest([b"a" * 500, b"b" * 500])

    body = asyncio.run(read_limited_body(request, 1000))  # type: ignore[arg-type]

    assert len(body) == 1000


def test_the_concurrency_guard_caps_running_triages() -> None:
    guard = ConcurrencyGuard(2)
    assert guard.try_acquire() is True
    assert guard.try_acquire() is True
    assert guard.try_acquire() is False, "a third triage must be refused, not queued"
    assert guard.active == 2
    guard.release()
    assert guard.try_acquire() is True
    guard.release()
    guard.release()
    assert guard.active == 0


def test_a_failed_triage_does_not_leak_its_slot() -> None:
    class Broken:
        def run(self, repo: str, run_id: int, **_: object):
            raise RuntimeError("model call failed")

    settings = Settings(
        github_webhook_secret=SECRET,
        sandbox_mode="local",
        max_concurrent_triages=1,
    )
    client = TestClient(create_app(settings, service_factory=lambda: Broken()))

    # With the slot leaked, the second delivery would be answered 429.
    for delivery in ("d-x", "d-y", "d-z"):
        response = _post(client, _payload(), delivery=delivery)
        assert response.status_code == 202, response.json()


def test_delivery_store_expires_and_forgets() -> None:
    store = DeliveryStore(ttl_seconds=60, capacity=2)
    assert store.seen("a") is False
    assert store.seen("a") is True
    assert store.seen("") is False, "an empty id is never treated as a duplicate"
    store.seen("b")
    store.seen("c")  # capacity reached: "a" is evicted
    assert store.seen("a") is False
