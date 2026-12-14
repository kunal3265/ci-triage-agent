"""The live diagnoser must talk to the configured endpoint in a way it serves.

A custom base URL points at an OpenAI-compatible server (Ollama, vLLM, a
gateway, a hosted catalogue). Those servers generally implement chat completions
but not the Responses API, so the model type must change with the base URL.

Their model ids also contain a slash (``nvidia/nemotron-...``). The SDK reads
the part before the first slash as a provider name and raises ``Unknown prefix``
for anything it does not know, so the id must reach the server unchanged.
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


class _ChatModel:
    """Stand-in for ``agents.OpenAIChatCompletionsModel``."""

    def __init__(self, model: str, openai_client: object) -> None:
        self.model = model
        self.client = openai_client


class _TextResult:
    """A run that ended in JSON text, as a model without structured output does."""

    context_wrapper = types.SimpleNamespace(usage=_Usage())
    final_output = 'Done:\n```json\n{"summary": "Round the amount.", "category": "logic_bug", "confidence": 0.7}\n```'

    def final_output_as(self, _type: object) -> str:
        # The SDK returns the raw text here when no output type was requested; it
        # does not raise. The diagnoser must notice and parse the text.
        return self.final_output


class MaxTurnsExceeded(Exception):
    """Same name as the SDK error the diagnoser has to turn into a report."""


def _fake_agents_module(
    agents: list[types.SimpleNamespace],
    *,
    result: object | None = None,
    prompts: list[str] | None = None,
    error: BaseException | None = None,
) -> types.ModuleType:
    module = types.ModuleType("agents")
    module.set_tracing_disabled = lambda flag: None
    module.function_tool = lambda function: function
    module.OpenAIChatCompletionsModel = _ChatModel
    module.Agent = lambda **kwargs: agents.append(types.SimpleNamespace(**kwargs)) or agents[-1]

    def run_sync(_agent, prompt, **_kwargs):
        if prompts is not None:
            prompts.append(prompt)
        if error is not None:
            raise error
        return result if result is not None else _Result()

    module.Runner = types.SimpleNamespace(run_sync=run_sync)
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


def test_a_custom_base_url_uses_chat_completions_and_keeps_the_model_id(monkeypatch) -> None:
    agents: list[types.SimpleNamespace] = []
    monkeypatch.setitem(sys.modules, "agents", _fake_agents_module(agents))
    settings = Settings(
        _env_file=None,
        openai_api_key="local",
        openai_base_url="http://127.0.0.1:11434/v1",
        model="nvidia/nemotron-3.5-super-vl-120b-a12b",
    )

    diagnosis = LLMDiagnoser(settings).diagnose(_Toolbox())

    assert len(agents) == 1
    model = agents[0].model
    assert isinstance(model, _ChatModel)
    # The slash survives: the SDK never sees "nvidia" as a provider name.
    assert model.model == "nvidia/nemotron-3.5-super-vl-120b-a12b"
    assert str(model.client.base_url).startswith("http://127.0.0.1:11434/v1")
    assert diagnosis.verdict.category == "logic_bug"
    assert diagnosis.input_tokens == 120
    assert diagnosis.output_tokens == 30


def test_a_model_that_cannot_do_tools_and_a_schema_can_switch_the_schema_off(monkeypatch) -> None:
    agents: list[types.SimpleNamespace] = []
    prompts: list[str] = []
    monkeypatch.setitem(
        sys.modules, "agents", _fake_agents_module(agents, result=_TextResult(), prompts=prompts)
    )
    settings = Settings(
        _env_file=None,
        openai_api_key="nvapi-test",
        openai_base_url="https://integrate.api.nvidia.com/v1",
        model="nvidia/nemotron-3.5-super-vl-120b-a12b",
        verdict_json_schema=False,
    )

    diagnosis = LLMDiagnoser(settings).diagnose(_Toolbox())

    # No schema, so the model is free to call tools; the verdict comes from the text.
    assert agents[0].output_type is None
    assert '"summary"' in prompts[0]
    assert diagnosis.verdict.summary == "Round the amount."
    assert diagnosis.verdict.confidence == 0.7


def test_a_model_that_runs_out_of_turns_produces_a_report_not_a_crash(monkeypatch) -> None:
    monkeypatch.setitem(
        sys.modules, "agents", _fake_agents_module([], error=MaxTurnsExceeded("Max turns (12) exceeded"))
    )
    settings = Settings(_env_file=None, openai_api_key="sk-test", model="gpt-4.1-mini")

    diagnosis = LLMDiagnoser(settings).diagnose(_Toolbox())

    assert diagnosis.verdict.category == "unknown"
    assert diagnosis.verdict.confidence == 0.0
    assert "12 turns" in diagnosis.verdict.summary
    assert any("turn limit" in note for note in diagnosis.notes)


def test_other_sdk_failures_are_not_hidden(monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "agents", _fake_agents_module([], error=RuntimeError("boom")))
    settings = Settings(_env_file=None, openai_api_key="sk-test")

    with pytest.raises(RuntimeError, match="boom"):
        LLMDiagnoser(settings).diagnose(_Toolbox())


def test_the_default_endpoint_passes_the_model_name_through(monkeypatch) -> None:
    agents: list[types.SimpleNamespace] = []
    monkeypatch.setitem(sys.modules, "agents", _fake_agents_module(agents))
    settings = Settings(_env_file=None, openai_api_key="sk-test", model="gpt-4.1-mini")

    LLMDiagnoser(settings).diagnose(_Toolbox())

    assert len(agents) == 1
    # No custom endpoint: the SDK keeps its own default (Responses API for OpenAI).
    assert agents[0].model == "gpt-4.1-mini"
