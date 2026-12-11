"""The live diagnoser must talk to the configured endpoint in a way it serves.

A custom base URL points at an OpenAI-compatible server (Ollama, vLLM, a
gateway). Those servers generally implement chat completions but not the
Responses API, so the default API must change with the base URL.
"""

from __future__ import annotations

import sys
import types

import pytest

from ci_triage.config import Settings
from ci_triage.diagnoser import LLMDiagnoser
from ci_triage.models import AgentVerdict


@pytest.fixture(autouse=True)
def _clean_model_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The diagnoser exports its client settings, so keep each test isolated."""
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)


class _Usage:
    input_tokens = 120
    output_tokens = 30


class _Result:
    context_wrapper = types.SimpleNamespace(usage=_Usage())

    def final_output_as(self, _type: object) -> AgentVerdict:
        return AgentVerdict(summary="Round the amount, do not truncate it.", category="logic_bug", confidence=0.8)


def _fake_agents_module(calls: list[str]) -> types.ModuleType:
    module = types.ModuleType("agents")
    module.set_tracing_disabled = lambda flag: None
    module.set_default_openai_api = calls.append
    module.function_tool = lambda function: function
    module.Agent = lambda **kwargs: object()
    module.Runner = types.SimpleNamespace(run_sync=lambda *args, **kwargs: _Result())
    return module


class _Toolbox:
    """Just enough of TriageToolbox for the agent prompt and result handling."""

    context = types.SimpleNamespace(
        repo="kunal3265/ci-triage-agent",
        workflow_name="CI",
        conclusion="failure",
        branch="demo/failing-rounding",
        head_sha="f466ea4",
        pr_number=1,
        pr_title="Round scaled cent amounts to the nearest unit",
        changed_files=[],
        failed_jobs=["test"],
        log_excerpt="assert 900 == 901",
    )
    patch = None
    verification = None

    def as_tools(self) -> list:
        return []


def test_a_custom_base_url_switches_to_chat_completions(monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setitem(sys.modules, "agents", _fake_agents_module(calls))
    settings = Settings(
        openai_api_key="local",
        openai_base_url="http://127.0.0.1:11434/v1",
        model="qwen2.5:3b",
    )

    diagnosis = LLMDiagnoser(settings).diagnose(_Toolbox())

    assert calls == ["chat_completions"]
    assert diagnosis.verdict.category == "logic_bug"
    assert diagnosis.input_tokens == 120
    assert diagnosis.output_tokens == 30


def test_the_default_endpoint_keeps_the_responses_api(monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setitem(sys.modules, "agents", _fake_agents_module(calls))
    settings = Settings(openai_api_key="sk-test", model="gpt-4.1-mini")

    LLMDiagnoser(settings).diagnose(_Toolbox())

    assert calls == []
