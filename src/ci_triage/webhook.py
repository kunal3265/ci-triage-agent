"""GitHub webhook receiver.

Delivery guarantees that matter here:

* signatures are verified with the raw body and compared in constant time,
* delivery ids are de-duplicated so a GitHub retry does not triage twice,
* every event that is not a failed ``workflow_run`` is acknowledged and ignored,
* triage runs in the background so GitHub gets its 2xx inside the timeout.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import threading
import time
from collections import OrderedDict

from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.responses import JSONResponse

from . import __version__
from .config import Settings, get_settings
from .triage import TRIAGEABLE_CONCLUSIONS, TriageService

LOGGER = logging.getLogger("ci_triage.webhook")
MAX_PAYLOAD_BYTES = 5 * 1024 * 1024


class PayloadTooLarge(Exception):
    """The request body exceeded MAX_PAYLOAD_BYTES."""


async def read_limited_body(request: Request, limit: int | None = None) -> bytes:
    """Read the body in chunks and stop as soon as the cap is crossed.

    ``await request.body()`` buffers everything first, so a large POST would be
    resident in memory before the size check could reject it. Streaming means an
    oversized delivery costs one chunk beyond the limit, not the whole payload.
    """
    cap = MAX_PAYLOAD_BYTES if limit is None else limit
    buffer = bytearray()
    async for chunk in request.stream():
        buffer.extend(chunk)
        if len(buffer) > cap:
            raise PayloadTooLarge(f"payload exceeded {cap} bytes")
    return bytes(buffer)


class DeliveryStore:
    """Bounded, thread-safe record of processed webhook deliveries."""

    def __init__(self, ttl_seconds: int = 6 * 3600, capacity: int = 2048) -> None:
        self.ttl_seconds = ttl_seconds
        self.capacity = capacity
        self._entries: OrderedDict[str, float] = OrderedDict()
        self._lock = threading.Lock()

    def seen(self, delivery_id: str) -> bool:
        """Return True when this delivery was already handled."""
        if not delivery_id:
            return False
        now = time.time()
        with self._lock:
            while self._entries:
                oldest_id, stamp = next(iter(self._entries.items()))
                if now - stamp <= self.ttl_seconds and len(self._entries) <= self.capacity:
                    break
                self._entries.popitem(last=False)
            if delivery_id in self._entries:
                return True
            self._entries[delivery_id] = now
            return False


def verify_signature(secret: str, body: bytes, signature: str | None) -> bool:
    """Validate ``X-Hub-Signature-256`` against the raw request body."""
    if not secret or not signature:
        return False
    if not signature.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    provided = signature.split("=", 1)[1].strip()
    return hmac.compare_digest(expected, provided)


def _build_service(settings: Settings) -> TriageService:
    from .github_gateway import GitHubService

    if not settings.github_token:
        raise RuntimeError("GITHUB_TOKEN is required to serve webhooks")
    return TriageService(settings, GitHubService(settings.github_token, settings.github_api_url))


class ConcurrencyGuard:
    """Cap on triages running at once.

    Each triage starts containers, calls a model and can take minutes. Without a
    cap, a burst of deliveries (or anyone who knows the secret) fans out into
    unbounded containers and unbounded model spend.
    """

    def __init__(self, limit: int) -> None:
        self.limit = max(1, int(limit))
        self._active = 0
        self._lock = threading.Lock()

    def try_acquire(self) -> bool:
        with self._lock:
            if self._active >= self.limit:
                return False
            self._active += 1
            return True

    def release(self) -> None:
        with self._lock:
            self._active = max(0, self._active - 1)

    @property
    def active(self) -> int:
        with self._lock:
            return self._active


def _run_in_background(
    service: TriageService, repo: str, run_id: int, guard: ConcurrencyGuard
) -> None:
    try:
        report = service.run(repo, run_id)
        LOGGER.info(
            "triage finished repo=%s run=%s status=%s tokens=%s cost=%.4f",
            repo, run_id, report.status.value, report.total_tokens, report.estimated_cost_usd,
        )
    except Exception:  # noqa: BLE001 - a background failure must not crash the worker
        LOGGER.exception("triage failed repo=%s run=%s", repo, run_id)
    finally:
        guard.release()


def create_app(
    settings: Settings | None = None,
    service_factory=None,
) -> FastAPI:
    """Build the FastAPI application."""
    settings = settings or get_settings()

    if settings.webhook_secret_required and not settings.github_webhook_secret:
        raise RuntimeError(
            "GITHUB_WEBHOOK_SECRET must be set when WEBHOOK_SECRET_REQUIRED=true"
        )
    if not settings.github_webhook_secret:
        LOGGER.warning(
            "WEBHOOK_SECRET_REQUIRED=false: unsigned payloads are accepted and will "
            "trigger triage for anyone who can reach this port"
        )

    app = FastAPI(
        title="ci-triage-agent",
        version=__version__,
        description="Diagnoses failed GitHub Actions runs and comments verified fixes.",
        # There is one endpoint, authenticated by an HMAC of the body. Publishing
        # /docs and /openapi.json adds an unauthenticated schema to a service that
        # holds a GitHub token; there is nothing for a browser to gain from it.
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    deliveries = DeliveryStore()
    guard = ConcurrencyGuard(settings.max_concurrent_triages)
    factory = service_factory or (lambda: _build_service(settings))

    @app.get("/healthz")
    def healthz() -> dict[str, object]:
        # A liveness probe, not a status page: the port is reachable from outside,
        # so it says nothing about which repositories, model or credentials are
        # configured.
        return {"status": "ok"}

    @app.post("/webhook/github")
    async def github_webhook(request: Request, background: BackgroundTasks):
        try:
            raw = await read_limited_body(request)
        except PayloadTooLarge:
            return JSONResponse({"status": "rejected", "reason": "payload too large"}, status_code=413)

        if settings.github_webhook_secret:
            if not verify_signature(
                settings.github_webhook_secret, raw, request.headers.get("X-Hub-Signature-256")
            ):
                return JSONResponse({"status": "rejected", "reason": "bad signature"}, status_code=401)

        event = request.headers.get("X-GitHub-Event", "")
        delivery = request.headers.get("X-GitHub-Delivery", "")

        try:
            payload = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return JSONResponse({"status": "rejected", "reason": "invalid json"}, status_code=400)

        if event != "workflow_run":
            return {"status": "ignored", "reason": f"event {event or 'unknown'} is not handled"}

        if payload.get("action") != "completed":
            return {"status": "ignored", "reason": "run has not completed"}

        run = payload.get("workflow_run") or {}
        conclusion = run.get("conclusion")
        if conclusion not in TRIAGEABLE_CONCLUSIONS:
            return {"status": "ignored", "reason": f"conclusion {conclusion} is not a failure"}

        repo = (payload.get("repository") or {}).get("full_name", "")
        run_id = run.get("id")
        if not repo or not isinstance(run_id, int):
            return JSONResponse({"status": "rejected", "reason": "missing repository or run id"}, status_code=400)

        if not settings.is_repository_allowed(repo):
            return JSONResponse({"status": "rejected", "reason": "repository not allowed"}, status_code=403)

        if deliveries.seen(delivery):
            return {"status": "duplicate", "delivery": delivery}

        if not guard.try_acquire():
            LOGGER.warning(
                "rejecting repo=%s run=%s: %s triage(s) already running",
                repo, run_id, guard.limit,
            )
            return JSONResponse(
                {"status": "rejected", "reason": "too many triages in flight"}, status_code=429
            )

        try:
            service = factory()
        except Exception:  # noqa: BLE001
            guard.release()
            LOGGER.exception("service construction failed")
            return JSONResponse({"status": "error", "reason": "service unavailable"}, status_code=503)

        background.add_task(_run_in_background, service, repo, run_id, guard)
        LOGGER.info("accepted repo=%s run=%s delivery=%s", repo, run_id, delivery)
        return JSONResponse(
            {"status": "accepted", "repo": repo, "run_id": run_id}, status_code=202
        )

    return app


def get_app() -> FastAPI:
    """Uvicorn factory target: ``uvicorn ci_triage.webhook:get_app --factory``."""
    return create_app()
