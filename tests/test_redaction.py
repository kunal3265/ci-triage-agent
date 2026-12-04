"""Everything that leaves the process goes through the redactor."""

from __future__ import annotations

import pytest

from ci_triage.redaction import REDACTED, redact


@pytest.mark.parametrize(
    "secret",
    [
        "ghp_FAKE0000FAKE0000FAKE0000FAKE0000FAKE",
        "github_pat_11ABCDEFG0abcdefghijklmnopqrstuvwxyz0123456789",
        "sk-proj-AbCdEfGhIjKlMnOpQrStUvWx",
        "AKIAFAKEFAKEFAKEFAKE",
        "xoxb-NOT-A-REAL-TOKEN",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
    ],
)
def test_known_token_formats_are_redacted(secret: str) -> None:
    result = redact(f"token value is {secret} in the log")
    assert secret not in result
    assert REDACTED in result


def test_key_value_pairs_keep_the_key_and_drop_the_value() -> None:
    result = redact("PASSWORD=hunter2sword and api_key: abcdef123456")
    assert "hunter2sword" not in result
    assert "abcdef123456" not in result
    assert "PASSWORD=" in result
    assert "api_key:" in result


def test_credentials_in_urls_are_redacted() -> None:
    result = redact("Cloning https://bot:sup3rs3cret@github.com/acme/app.git")
    assert "sup3rs3cret" not in result
    assert "https://" in result


def test_private_key_blocks_are_redacted() -> None:
    block = (
        "-----BEGIN RSA PRIVATE KEY-----\n"
        "MIIEpAIBAAKCAQEA1234567890abcdef\n"
        "-----END RSA PRIVATE KEY-----"
    )
    assert "MIIEpAIBAAKCAQEA" not in redact(f"key:\n{block}\n")


def test_bearear_header_is_redacted() -> None:
    assert "abcdef1234567890" not in redact("Authorization: Bearer abcdef1234567890")


def test_literal_secrets_are_removed_before_patterns() -> None:
    assert "my-literal-secret-value" not in redact(
        "value: my-literal-secret-value", extra_secrets=["my-literal-secret-value"]
    )


def test_short_extra_secrets_are_ignored_to_avoid_mangling_text() -> None:
    assert redact("the value abc is short", extra_secrets=["abc"]) == "the value abc is short"


def test_ordinary_text_is_untouched() -> None:
    text = "assert apply_discount(1001, 10) == 901\n1 failed, 9 passed in 0.21s"
    assert redact(text) == text


def test_empty_input_is_returned_unchanged() -> None:
    assert redact("") == ""
