"""A model client that waits when the server says to wait.

Small tiers, and free tiers in particular, allow only a few requests per minute.
The server answers ``429`` and puts the number of seconds to wait in the body
(``Please retry in 22.6s``), which the stock client does not read: it makes two
retries in under a second and gives up, so the whole triage dies after a few
turns. This client reads that number and waits for it.
"""

from __future__ import annotations

import asyncio
import re

import openai
from openai import AsyncOpenAI

# "Please retry in 22.672251704s" and {"retryDelay": "12s"} cover the two shapes
# seen in practice; the Retry-After header is checked first because it is cheap.
RETRY_IN_BODY = re.compile(r"retry in ([\d.]+)\s*s", re.IGNORECASE)
RETRY_DELAY_FIELD = re.compile(r'"retryDelay"\s*:\s*"([\d.]+)s"', re.IGNORECASE)


class ModelQuotaError(RuntimeError):
    """The server refused the request, even after waiting as it asked."""


def retry_after_seconds(error: Exception, default: float | None = None) -> float | None:
    """Return the wait the server asked for, or ``default`` when it said nothing."""
    response = getattr(error, "response", None)
    body = ""
    if response is not None:
        header = None
        try:
            header = response.headers.get("retry-after")
        except Exception:  # noqa: BLE001 - a stub response may have no headers
            header = None
        if header:
            try:
                return float(header)
            except ValueError:
                pass
        try:
            body = response.text or ""
        except Exception:  # noqa: BLE001
            body = ""
    for pattern in (RETRY_IN_BODY, RETRY_DELAY_FIELD):
        match = pattern.search(body) or pattern.search(str(error))
        if match:
            return float(match.group(1))
    return default


class PatientClient(AsyncOpenAI):
    """``AsyncOpenAI`` with a back-off long enough for a small request quota."""

    attempts: int = 4
    max_wait: float = 120.0

    async def request(self, *args, **kwargs):
        for attempt in range(1, self.attempts + 1):
            try:
                return await super().request(*args, **kwargs)
            except openai.RateLimitError as error:
                if attempt >= self.attempts:
                    raise ModelQuotaError(
                        "the model server kept refusing requests (HTTP 429) after "
                        f"{self.attempts} waits. A free tier allows only a few requests "
                        "per minute; wait a minute and run again, or use a key with a "
                        "higher limit."
                    ) from error
                # No hint from the server: back off so a burst still has a chance.
                delay = retry_after_seconds(error) or min(2.0**attempt, 30.0)
                await asyncio.sleep(min(delay, self.max_wait))
