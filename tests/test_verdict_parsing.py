"""A verdict that arrives as text must still be read, not discarded."""

from __future__ import annotations

from ci_triage.diagnoser import _json_object_from_text, _verdict_from_output


def test_reads_a_fenced_json_object() -> None:
    text = 'Here is the answer:\n```json\n{"summary": "truncates", "category": "logic_bug"}\n```'
    assert _json_object_from_text(text) == {"summary": "truncates", "category": "logic_bug"}


def test_reads_a_bare_json_object_around_prose() -> None:
    text = 'The fix is simple. {"summary": "truncates", "category": "logic_bug"} That is all.'
    assert _json_object_from_text(text) == {"summary": "truncates", "category": "logic_bug"}


def test_ignores_an_object_that_is_not_a_verdict() -> None:
    assert _json_object_from_text('{"other": 1}') is None
    assert _json_object_from_text("no json here") is None


def test_turns_text_into_a_verdict() -> None:
    verdict = _verdict_from_output('{"summary": "truncates", "category": "logic_bug", "confidence": 0.6}')
    assert verdict.summary == "truncates"
    assert verdict.category == "logic_bug"
    assert verdict.confidence == 0.6


def test_a_category_the_model_invented_is_mapped() -> None:
    verdict = _verdict_from_output('{"summary": "truncates", "category": "bug", "confidence": 0.98}')
    assert verdict.category == "logic_bug"
    assert verdict.confidence == 0.98


def test_a_percentage_confidence_is_scaled() -> None:
    verdict = _verdict_from_output('{"summary": "truncates", "category": "Bug", "confidence": 90}')
    assert verdict.category == "logic_bug"
    assert verdict.confidence == 0.9


def test_an_unparseable_answer_still_reads_as_words() -> None:
    verdict = _verdict_from_output('```json\n{"category": "bug"}\n```')
    assert verdict.category == "unknown"
    assert "\n" not in verdict.summary


def test_bad_text_becomes_an_unknown_verdict() -> None:
    verdict = _verdict_from_output("I could not tell.")
    assert verdict.category == "unknown"
    assert verdict.confidence == 0.0
