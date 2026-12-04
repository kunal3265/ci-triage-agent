"""Secret redaction applied to anything that leaves the process.

Workflow logs are the worst place to leak credentials: a failing test that
echoes ``os.environ`` will happily print a deployment token. Everything that is
sent to the model, written to ``reports/`` or posted back to GitHub goes through
:func:`redact` first.
"""

from __future__ import annotations

import os
import re

REDACTED = "[REDACTED]"

# Patterns are ordered; longer/more specific tokens come first so that the
# generic key/value rule below cannot chop a token into a partial match.
_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("github_pat", re.compile(r"github_pat_[A-Za-z0-9_]{20,}")),
    ("github_token", re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}")),
    ("openai_key", re.compile(r"sk-[A-Za-z0-9_\-]{16,}")),
    ("anthropic_key", re.compile(r"sk-ant-[A-Za-z0-9_\-]{16,}")),
    ("aws_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("slack_token", re.compile(r"xox[baprs]-[A-Za-z0-9\-]{10,}")),
    ("google_key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}")),
    ("bearer", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{12,}")),
    (
        "private_key",
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
            re.DOTALL,
        ),
    ),
    (
        "key_value",
        re.compile(
            r"(?i)\b(password|passwd|secret|token|api[_-]?key|access[_-]?key|client[_-]?secret)"
            r"(\s*[:=]\s*)([\"']?)([^\s\"',;]{6,})",
        ),
    ),
    ("url_credentials", re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://)[^:/@\s]+:[^@\s]+@")),
)

_SENSITIVE_ENV = re.compile(r"(?i)(TOKEN|SECRET|PASSWORD|API_KEY|CREDENTIAL|PRIVATE_KEY)")


def _replacement(match: re.Match[str]) -> str:
    if match.re is _PATTERNS[-2][1]:  # key/value rule: keep the key, drop the value
        return f"{match.group(1)}{match.group(2)}{match.group(3)}{REDACTED}"
    if match.re is _PATTERNS[-1][1]:  # url credentials: keep the scheme
        return f"{match.group(1)}{REDACTED}@"
    return REDACTED


def redact(text: str, extra_secrets: list[str] | None = None) -> str:
    """Return ``text`` with credentials replaced by ``[REDACTED]``.

    ``extra_secrets`` lets a caller scrub literal values it knows about, such as
    the active token, before the regex pass runs.
    """
    if not text:
        return text

    result = text
    for secret in extra_secrets or ():
        if secret and len(secret) >= 8:
            result = result.replace(secret, REDACTED)

    for _, pattern in _PATTERNS:
        result = pattern.sub(_replacement, result)
    return result


def env_secrets() -> list[str]:
    """Collect values of sensitive environment variables for literal redaction."""
    values: list[str] = []
    for name, value in os.environ.items():
        if not value or len(value) < 8:
            continue
        if name.startswith(("GITHUB_", "OPENAI_")) or _SENSITIVE_ENV.search(name):
            values.append(value)
    return values


def redact_with_env(text: str) -> str:
    """Redact literal environment secrets and known credential patterns."""
    return redact(text, extra_secrets=env_secrets())
