"""Response formats seen in fenced, truncated and malformed model output."""

import json

import pytest

from app.workflows import v2_adaptive as adaptive
from app.workflows.v4_clarity import _parse_json_verdict


@pytest.mark.parametrize(
    "parse, payload",
    [
        (adaptive._parse_pm_verdict, {"intent": "correct", "ack": "Done"}),
        (adaptive._parse_question_verdict, {"has_question": True, "answer": "5 days"}),
        (adaptive._parse_llm_requirement, {"llm_required": False}),
        (adaptive._parse_memory_verdict, {"preferences": [{"topic": "no_ai"}]}),
        (adaptive._parse_scan_verdict, {"complete": False, "question": "Which channel?"}),
        (adaptive._extract_json_object, {"action": "ask_gap"}),
        (_parse_json_verdict, {"options": ["one", "two"]}),
    ],
)
@pytest.mark.parametrize("template", ["```json\n%s\n```", "```%s", "Reply: %s."])
def test_parse_wrapped_object_even_with_unclosed_fence(parse, payload, template):
    assert parse(template % json.dumps(payload)) == payload


@pytest.mark.parametrize(
    "parse, expected",
    [
        (adaptive._parse_question_verdict, {"has_question": False}),
        (adaptive._parse_memory_verdict, {"retractions": [], "preferences": []}),
        (adaptive._parse_llm_requirement, {"llm_required": True, "_error": "empty response"}),
        (adaptive._parse_scan_verdict, {"complete": True, "_error": "empty scanner response"}),
        (adaptive._extract_json_object, None),
        (_parse_json_verdict, None),
    ],
)
def test_empty_output_uses_task_specific_default(parse, expected):
    assert parse("") == expected


@pytest.mark.parametrize("bad", ["not an object", "{bad}"])
def test_bad_output_does_not_invent_facts_or_options(bad):
    assert _parse_json_verdict(bad) is None
    assert adaptive._parse_analysis_pm_verdict(bad)["intent"] == "unclear"
    assert adaptive._parse_analysis_options_verdict(bad)["options"] == []
    assert adaptive._parse_analysis_scanner_verdict(bad)["action"] == "propose_options"
    assert adaptive._parse_memory_verdict(bad) == {
        "retractions": [],
        "preferences": [],
        "_parse_error": True,
    }
    assert adaptive._parse_question_verdict(bad) == {"has_question": False, "_parse_error": True}
    assert adaptive._parse_llm_requirement(bad) == {"llm_required": True, "_parse_error": True}
    assert adaptive._parse_scan_verdict(bad)["complete"] is True


def test_unknown_intent_or_incomplete_review_never_confirms():
    assert adaptive._parse_analysis_pm_verdict('{"intent":"send"}')["intent"] == "unclear"
    verdict = adaptive._parse_analysis_scanner_verdict('{"action":"skip"}')
    assert verdict["action"] == "propose_options"
    assert adaptive._parse_pm_verdict("")["intent"] == "question"
    assert adaptive._parse_pm_verdict('{"ack":"yes"}')["_parse_error"] is True
    assert adaptive._parse_pm_verdict('{"intent":"correct",}') == {
        "intent": "correct",
        "_recovered": True,
    }
    assert adaptive._parse_pm_verdict('{"intent":"question","answer":"Tomorrow"') == {
        "intent": "question",
        "answer": "Tomorrow",
        "_recovered": True,
    }


def test_recover_boolean_or_answer_from_partial_json():
    assert adaptive._parse_question_verdict('{"answer":"5 days",') == {
        "has_question": True,
        "answer": "5 days",
    }
    assert adaptive._parse_question_verdict('{"has_question":FALSE,"answer":"ignored"}') == {
        "has_question": False,
    }
    assert adaptive._parse_llm_requirement('{"llm_required":TRUE}') == {"llm_required": True}
    assert adaptive._parse_llm_requirement('{"llm_required":false') == {"llm_required": False}
    assert adaptive._parse_llm_requirement('{"llm_required":"no"}')["_parse_error"] is True


def test_scan_preserves_question_if_response_truncated_in_rationale():
    assert adaptive._parse_scan_verdict('{"complete":true,') == {"complete": True}
    assert adaptive._parse_scan_verdict('{"question":"Which channel?","rationale":"routing') == {
        "complete": False,
        "question": "Which channel?",
        "rationale": "routing",
        "_recovered_from_truncation": True,
    }
    assert adaptive._parse_scan_verdict('{"question":"When?"')["rationale"] == "truncated"


def test_analysis_rejects_malformed_options_and_caps_list_after_filtering():
    assert adaptive._parse_analysis_options_verdict('{"options":"bad"}')["options"] == []
    raw = {"options": [None, {"shape": " A "}, {"shape": "B"}, {"shape": "C"}, {"shape": "D"}]}
    parsed = adaptive._parse_analysis_options_verdict(json.dumps(raw))
    assert [opt["shape"] for opt in parsed["options"]] == ["A", "B", "C"]
