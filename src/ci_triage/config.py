"""Runtime configuration, loaded from environment variables or a .env file."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Validated application settings.

    Every field maps to an upper-case environment variable of the same name, so
    ``SANDBOX_MODE=local`` in the environment sets :attr:`sandbox_mode`.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # GitHub access
    github_token: str | None = None
    github_webhook_secret: str | None = None
    github_api_url: str = "https://api.github.com"
    allowed_repositories: str = ""
    # Secure by default: an instance that accepts unsigned payloads will triage (and
    # spend tokens on) whatever anyone posts to it. Local experiments can set
    # WEBHOOK_SECRET_REQUIRED=false, which logs a warning at startup.
    webhook_secret_required: bool = True

    # Model access
    openai_api_key: str | None = None
    openai_base_url: str | None = None
    model: str = "gpt-4.1-mini"
    max_agent_turns: int = Field(default=12, ge=2, le=40)
    # Triages allowed to run at once. Each one starts containers and spends model
    # tokens, so a delivery flood must not fan out without a bound.
    max_concurrent_triages: int = Field(default=2, ge=1, le=32)
    # Ask the endpoint for a JSON schema of the verdict. Some OpenAI-compatible
    # models answer with JSON instead of calling a tool when a schema is attached
    # (NVIDIA's catalogue does this), which stops the loop dead. Turn it off for
    # those: the agent then asks for the verdict as JSON text and parses it.
    verdict_json_schema: bool = True

    # Sandbox
    sandbox_mode: Literal["docker", "local"] = "docker"
    sandbox_image: str = "ci-triage-sandbox:latest"
    sandbox_node_image: str = "ci-triage-sandbox-node:latest"
    sandbox_timeout_seconds: int = Field(default=300, ge=10, le=3600)
    sandbox_memory_limit: str = "1g"
    sandbox_cpus: float = Field(default=1.0, gt=0, le=8)
    # Empty means "work it out from the repository" (requirements.txt, pyproject.toml,
    # package.json). Set them to pin the commands for a repository the detector gets
    # wrong. Installation runs before the patch is applied, with network access; the
    # suite itself runs with none.
    install_command: str | None = None
    test_command: str | None = None
    install_timeout_seconds: int = Field(default=600, ge=60, le=3600)
    sandbox_install_network: bool = True
    # Run the unpatched suite first. A failure that does not reproduce cannot be
    # fixed, and without this check a flaky test would be "fixed" by any patch that
    # happened to pass in the sandbox.
    baseline_check: bool = True

    # Behaviour and limits
    post_comments: bool = True
    max_log_chars: int = Field(default=12_000, ge=2_000, le=200_000)
    max_patch_lines: int = Field(default=250, ge=10, le=2_000)
    max_file_reads: int = Field(default=6, ge=1, le=50)
    max_verify_attempts: int = Field(default=2, ge=1, le=5)
    # A patch may not silence the failing test. Editing a test file is rejected unless
    # this is switched on, because weakening an assertion also turns the suite green and
    # would otherwise be reported as a verified fix.
    allow_test_edits: bool = False
    report_dir: str = "reports"
    log_level: str = "INFO"

    @field_validator("allowed_repositories")
    @classmethod
    def _normalise_allowlist(cls, value: str) -> str:
        return ",".join(part.strip() for part in value.split(",") if part.strip())

    @field_validator("test_command", "install_command", mode="before")
    @classmethod
    def _blank_means_auto(cls, value: object) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    @property
    def repository_allowlist(self) -> tuple[str, ...]:
        """Return the allowlist as ``owner/repo`` strings, lower-cased."""
        return tuple(part.lower() for part in self.allowed_repositories.split(",") if part)

    def is_repository_allowed(self, full_name: str) -> bool:
        """Allow every repository when no allowlist is configured."""
        allowlist = self.repository_allowlist
        if not allowlist:
            return True
        return full_name.lower() in allowlist


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide settings singleton."""
    return Settings()
