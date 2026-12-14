"""Two ways to diagnose a failure behind one interface.

``LLMDiagnoser`` runs the agent: the model drives the toolbox with tool calls and
returns a structured verdict. ``ReplayDiagnoser`` replays a recorded diagnosis so
the pipeline, patch guard and sandbox can be exercised in CI and in the demo
without model credentials. Both go through exactly the same tool surface, so the
offline path tests the real plumbing rather than a shortcut.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Protocol, get_args

from .log_parser import extract_error_locations, summarise_errors, to_repo_relative
from .model_client import PatientClient
from .models import AgentVerdict, FailureContext, PatchProposal, VerificationResult
from .toolbox import TriageToolbox

# USD per 1M tokens: (input, output). Unknown models report 0 rather than guess.
PRICES_PER_MILLION: dict[str, tuple[float, float]] = {
    "gpt-4.1": (2.00, 8.00),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4.1-nano": (0.10, 0.40),
    "gpt-4o": (2.50, 10.00),
    "gpt-4o-mini": (0.15, 0.60),
}


class ConfigurationError(RuntimeError):
    """Required configuration (usually a credential) is missing."""


def estimate_cost(model: str | None, input_tokens: int, output_tokens: int) -> float:
    """Estimate spend for one run; 0.0 when the model is not in the price table."""
    if not model:
        return 0.0
    key = model.split("/")[-1]
    price = PRICES_PER_MILLION.get(key)
    if price is None:
        return 0.0
    return round((input_tokens * price[0] + output_tokens * price[1]) / 1_000_000, 6)


@dataclass
class Diagnosis:
    """What a diagnoser produced, before the report is assembled."""

    verdict: AgentVerdict
    patch: PatchProposal | None = None
    verification: VerificationResult | None = None
    model: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    notes: list[str] = field(default_factory=list)


class Diagnoser(Protocol):
    name: str

    def diagnose(self, toolbox: TriageToolbox) -> Diagnosis: ...


INSTRUCTIONS = """You triage failing GitHub Actions runs so a developer does not have to read the log.

Method:
1. Read the log excerpt you were given. Find the FIRST real failure; later errors are usually cascade noise.
2. Read the source file involved with read_repository_file. Use search_repository when the path is unclear.
3. State the root cause in one or two sentences, naming the file and the line.
4. Propose the smallest patch that fixes the cause. No refactoring, renaming, formatting or drive-by changes.
5. Call verify_patch. If it fails, read the output and try a different minimal patch, up to the attempt limit.
6. Finish with the structured verdict.

Turns are limited. Every tool result stays in the conversation, so never call the same
tool with the same arguments twice. After you have read the file that holds the
failing line, write the patch and verify it; do not keep exploring.

Hard rules:
- Never edit .github/workflows, .env files, dependency manifests or test files to make the suite pass.
- Never add a skip, xfail or ignore marker, and never loosen an assertion. A skipped test is not a fix.
- If the log is inconclusive, say so, set a low confidence and propose no patch. A wrong patch costs more than no patch.
- Base every claim on something you actually read in the log or the file. Do not invent line numbers."""


VERDICT_JSON_HINT = """

When you are done, reply with one JSON object and nothing else, with the keys
"summary" (string), "category" (string) and "confidence" (number from 0 to 1).
Read the source file with a tool before you answer. Do not guess at file contents."""


def _json_object_from_text(text: str) -> dict | None:
    """Return the first JSON object in ``text`` that looks like a verdict."""
    candidates: list[str] = []
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if fenced:
        candidates.append(fenced.group(1))
    start = text.find("{")
    if start != -1:
        depth = 0
        for index in range(start, len(text)):
            if text[index] == "{":
                depth += 1
            elif text[index] == "}":
                depth -= 1
                if depth == 0:
                    candidates.append(text[start : index + 1])
                    break
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and "summary" in data:
            return data
    return None


def _render_prompt(context: FailureContext, *, json_verdict: bool = False) -> str:
    files = "\n".join(f"- {item.filename} ({item.status}, +{item.additions}/-{item.deletions})"
                      for item in context.changed_files) or "- (no pull request file list)"
    return f"""Failing workflow run to triage.

Repository: {context.repo}
Workflow: {context.workflow_name} ({context.conclusion})
Branch: {context.branch}
Commit: {context.head_sha}
Pull request: #{context.pr_number} {context.pr_title or ''}
Failed jobs: {', '.join(context.failed_jobs) or 'unknown'}

Files changed by the pull request:
{files}

Trimmed log excerpt:
```text
{context.log_excerpt}
```

Diagnose this failure and propose a verified fix.""" + (VERDICT_JSON_HINT if json_verdict else "")


# Models invent their own category names ("bug", "deps", "assertion"). Map the
# common ones onto the vocabulary the report uses instead of losing the whole
# verdict to a validation error.
CATEGORY_ALIASES: dict[str, str] = {
    "bug": "logic_bug",
    "logic_error": "logic_bug",
    "code_bug": "logic_bug",
    "rounding_bug": "logic_bug",
    "test": "test_failure",
    "tests": "test_failure",
    "assertion": "test_failure",
    "assertion_failure": "test_failure",
    "flaky": "flaky_test",
    "deps": "dependency",
    "dependencies": "dependency",
    "config": "configuration",
    "env": "configuration",
    "infra": "infrastructure",
}


def _verdict_from_mapping(data: dict) -> AgentVerdict | None:
    """Build a verdict from a model's JSON, repairing the parts it got wrong."""
    if not isinstance(data.get("summary"), str) or not data["summary"].strip():
        return None
    cleaned = {key: value for key, value in data.items() if key in AgentVerdict.model_fields}
    allowed = set(get_args(AgentVerdict.model_fields["category"].annotation))
    category = str(cleaned.get("category", "")).strip().lower().replace(" ", "_").replace("-", "_")
    cleaned["category"] = category if category in allowed else CATEGORY_ALIASES.get(category, "unknown")
    # A model may answer 0-100 where 0-1 is expected.
    confidence = cleaned.get("confidence")
    if isinstance(confidence, (int, float)) and not isinstance(confidence, bool) and confidence > 1:
        cleaned["confidence"] = min(float(confidence) / 100.0, 1.0)
    try:
        return AgentVerdict(**cleaned)
    except Exception:  # noqa: BLE001 - an unrepairable verdict is reported as unknown
        return None


def _verdict_from_output(output: object) -> AgentVerdict:
    if isinstance(output, AgentVerdict):
        return output
    if isinstance(output, str):
        text = output
    elif output is None:
        text = ""
    else:
        text = str(output)
    data = _json_object_from_text(text)
    if data is not None:
        verdict = _verdict_from_mapping(data)
        if verdict is not None:
            return verdict
    if isinstance(output, dict):
        verdict = _verdict_from_mapping(output)
        if verdict is not None:
            return verdict
    # Keep the words, drop the layout, so a report never shows a wall of JSON.
    readable = " ".join(text.split())[:2_000]
    return AgentVerdict(
        summary=readable or "The agent returned no verdict.",
        category="unknown",
        confidence=0.0,
    )


class LLMDiagnoser:
    """Run the agent loop with the model configured in settings."""

    name = "llm"

    def __init__(self, settings) -> None:
        self.settings = settings

    def _ensure_client(self) -> None:
        if not self.settings.openai_api_key:
            raise ConfigurationError(
                "OPENAI_API_KEY is not set. Use --offline for a recorded demo run."
            )
        os.environ.setdefault("OPENAI_API_KEY", self.settings.openai_api_key)
        if self.settings.openai_base_url:
            os.environ.setdefault("OPENAI_BASE_URL", self.settings.openai_base_url)

    def _model(self, chat_model_class):
        """Return what to pass as ``Agent(model=...)``.

        A custom base URL means an OpenAI-compatible server: it serves chat
        completions, not the Responses API, so name the model type instead of
        letting the SDK choose. Building the model here also keeps model ids
        that contain a slash (``nvidia/...``, ``meta-llama/...``) intact: the
        SDK reads the part before the slash as a provider name and rejects it.
        """
        if not self.settings.openai_base_url:
            return self.settings.model
        # Small quotas answer 429 with a "retry in Ns" body; the stock client
        # ignores it and gives up inside a second.
        return chat_model_class(
            model=self.settings.model,
            openai_client=PatientClient(
                api_key=self.settings.openai_api_key,
                base_url=self.settings.openai_base_url,
            ),
        )

    def diagnose(self, toolbox: TriageToolbox) -> Diagnosis:
        self._ensure_client()

        from agents import Agent, OpenAIChatCompletionsModel, Runner, function_tool, set_tracing_disabled

        set_tracing_disabled(True)

        agent = Agent(
            name="ci-triage",
            instructions=INSTRUCTIONS,
            model=self._model(OpenAIChatCompletionsModel),
            tools=[function_tool(tool) for tool in toolbox.as_tools()],
            output_type=AgentVerdict if self.settings.verdict_json_schema else None,
        )
        prompt = _render_prompt(toolbox.context, json_verdict=not self.settings.verdict_json_schema)

        runner = getattr(Runner, "run_sync", None)
        try:
            if runner is None:  # pragma: no cover - older SDKs
                import asyncio

                result = asyncio.run(Runner.run(agent, prompt,
                                                max_turns=self.settings.max_agent_turns))
            else:
                result = runner(agent, prompt,
                                max_turns=self.settings.max_agent_turns)
        except Exception as error:  # noqa: BLE001 - one SDK failure has a report form
            # The SDK raises MaxTurnsExceeded and discards the partial run, so there
            # is no verdict to parse. A model that loops must still end in a report:
            # a run the agent could not finish is a "no patch" answer, not a crash.
            if type(error).__name__ != "MaxTurnsExceeded":
                raise
            return Diagnosis(
                verdict=AgentVerdict(
                    summary=(
                        f"The agent used all {self.settings.max_agent_turns} turns without "
                        "reaching a verdict, so it reported no patch."
                    ),
                    category="unknown",
                    confidence=0.0,
                ),
                patch=getattr(toolbox, "patch", None),
                verification=getattr(toolbox, "verification", None),
                model=self.settings.model,
                notes=[
                    f"the model reached the turn limit ({self.settings.max_agent_turns}) "
                    "without a final answer"
                ],
            )

        try:
            verdict = result.final_output_as(AgentVerdict)
            # Without a structured output type the SDK hands back the raw text
            # instead of raising, so check the type rather than trusting the cast.
            if not isinstance(verdict, AgentVerdict):
                raise TypeError("the run did not end in a structured verdict")
        except Exception:  # noqa: BLE001 - fall back to whatever came back
            verdict = _verdict_from_output(getattr(result, "final_output", None))

        usage = getattr(getattr(result, "context_wrapper", None), "usage", None)
        input_tokens = int(getattr(usage, "input_tokens", 0) or 0)
        output_tokens = int(getattr(usage, "output_tokens", 0) or 0)

        return Diagnosis(
            verdict=verdict,
            patch=toolbox.patch,
            verification=toolbox.verification,
            model=self.settings.model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=estimate_cost(self.settings.model, input_tokens, output_tokens),
        )


class ReplayDiagnoser:
    """Replay a recorded diagnosis through the real tool surface.

    Exists for two reasons: CI can test the pipeline end to end without spending
    tokens, and ``python main.py --offline`` demonstrates the full flow on a
    machine with no credentials. It is not a fallback diagnoser for real runs.
    """

    name = "replay"

    def __init__(
        self,
        recorded_patch: str | None,
        *,
        target_file: str | None = None,
        note: str = "",
    ) -> None:
        self.recorded_patch = recorded_patch
        self.target_file = target_file
        self.note = note

    def diagnose(self, toolbox: TriageToolbox) -> Diagnosis:
        context = toolbox.context

        toolbox.fetch_failed_logs()
        errors = summarise_errors(context.log_excerpt, limit=4)
        locations = extract_error_locations(context.log_excerpt)

        target_file = self.target_file
        target_line = None
        if target_file is None:
            for path, line in locations:
                relative = to_repo_relative(path)
                if relative.startswith(("tests/", "test_")):
                    continue
                target_file, target_line = relative, line
                break
            if target_file is None and locations:
                target_file, target_line = to_repo_relative(locations[0][0]), locations[0][1]

        if target_file:
            try:
                toolbox.read_repository_file(target_file)
            except Exception:  # noqa: BLE001 - recorded run may reference a missing file
                pass

        if self.recorded_patch:
            accepted = toolbox.draft_patch(
                self.recorded_patch,
                explanation="Replayed fix for the recorded failure.",
            )
            if '"accepted": true' in accepted:
                toolbox.verify_patch()

        summary = errors[0] if errors else "The recorded log did not contain a recognisable failure."
        verdict = AgentVerdict(
            summary=summary,
            suspected_file=target_file,
            suspected_line=target_line,
            category="logic_bug" if self.recorded_patch else "unknown",
            confidence=0.9 if self.recorded_patch else 0.2,
            evidence=errors[:3],
            next_step="Review the patch and apply it." if self.recorded_patch else "Inspect the log manually.",
        )

        return Diagnosis(
            verdict=verdict,
            patch=toolbox.patch,
            verification=toolbox.verification,
            model="offline-replay",
            notes=[self.note] if self.note else [],
        )
