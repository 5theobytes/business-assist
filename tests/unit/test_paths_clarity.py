"""Offline contracts for Clarity-specific extraction and guided replies."""

import json
from types import SimpleNamespace

import pytest

from app.llm import LLMResponse, MockLLM, _parse_response
from app.state import Phase
from app.workflows.v4_clarity import ClarityWorkflow


def _tool(name, data):
    return SimpleNamespace(type="tool_use", name=name, input=data)


@pytest.mark.parametrize("raw_only", [False, True])
def test_multiple_tool_blocks_apply_once_and_in_order(raw_only):
    raw = SimpleNamespace(
        content=[
            SimpleNamespace(type="text", text=""),
            _tool("update_state", {"point_a": {"business_type": "Cafe"}}),
            _tool("log_decision", {"question": "When?", "answer": "Monday"}),
            _tool("update_state", {"point_a": {"channels": ["Telegram"]}}),
            _tool("log_decision", {"question": "Where?", "answer": "Telegram"}),
        ]
    )
    response = LLMResponse(raw=raw) if raw_only else _parse_response(raw)
    wf = ClarityWorkflow(MockLLM(lambda *_: response))
    s = wf.new_session()
    wf._extract(s)
    assert s.state.point_a.business_type == "Cafe"
    assert s.state.point_a.channels == ["Telegram"]
    decisions = s.state.solution.decision_log
    assert [d["answer"] for d in decisions] == ["Monday", "Telegram"]
    assert s.state.solution.clarity_score["point_a"] == int(s.state.coverage_a() * 100)


@pytest.mark.parametrize(
    "response",
    [
        LLMResponse(text="nothing"),
        LLMResponse(tool_use={"name": "unknown"}),
        LLMResponse(tool_use={"name": "log_decision", "input": {"answer": "Monday"}}),
    ],
)
def test_invalid_tool_output_has_no_effect(response):
    wf = ClarityWorkflow(MockLLM(lambda *_: response))
    s = wf.new_session()
    wf._extract(s)
    assert s.state.solution.decision_log == []
    assert s.state.point_a.business_type is None


@pytest.mark.parametrize(
    "lang, message, instruction",
    [
        ("ru", "сложно сказать", "Пользователь выразил неуверенность"),
        ("en", "Hard to say", "The user expressed uncertainty"),
    ],
)
def test_uncertainty_triggers_examples_and_four_nonempty_suggestions(lang, message, instruction):
    responses = iter(["", "", '{"options":[null, " ", 123, "  A ", "B", "C", "D", "E"]}'])
    wf = ClarityWorkflow(MockLLM(lambda *_: next(responses)))
    s = wf.new_session()
    s.state.conversation.language = lang
    wf.start(s)
    reply = wf.respond(s, message)
    assert instruction in wf.llm.calls[1]["system"]
    assert reply in wf.llm.calls[2]["messages"][0]["content"]
    assert s.transcript[-1]["meta"]["suggested_options"] == ["A", "B", "C", "D"]
    assert s.state.conversation.phase == Phase.POINT_A


@pytest.mark.parametrize("result", ['{"options":"wrong"}', "bad response", TimeoutError()])
def test_suggestions_fail_silently(result):
    def respond(*_):
        if isinstance(result, Exception):
            raise result
        return result

    wf = ClarityWorkflow(MockLLM(respond))
    assert wf._generate_suggested_options(wf.new_session(), "When?") == []


@pytest.mark.parametrize(
    "lang, prefix",
    [
        ("ru", "Понял, убрал «Excel» из списка."),
        ("en", "Got it — removed 'Excel'."),
    ],
)
def test_retraction_ack_precedes_next_question(lang, prefix):
    responses = iter(["", '{"retractions":[{"type":"tool","value":"Excel"}]}', "CRM?", "{}"])
    wf = ClarityWorkflow(MockLLM(lambda *_: next(responses)))
    s = wf.new_session()
    s.state.conversation.language = lang
    s.state.point_a.tools_in_use = ["Excel"]
    wf.start(s)
    reply = wf.respond(s, "уберите Excel" if lang == "ru" else "remove Excel")
    assert s.state.point_a.tools_in_use == []
    assert reply == f"{prefix} CRM?"


@pytest.mark.parametrize(
    "options, index",
    [
        ([{"shape": "A"}, {"shape": "B"}], 0),
        (
            [
                {"shape": "A"},
                {"shape": "B", "recommended": True},
                {"shape": "C", "recommended": True},
            ],
            1,
        ),
    ],
)
def test_recommendation_defaults_to_first_or_keeps_first_explicit_choice(options, index):
    wf = ClarityWorkflow(MockLLM(lambda *_: json.dumps({"options": options})))
    s = wf.new_session()
    reply = wf._generate_and_emit_options(s)
    assert reply.count("⭐") == 1
    options = s.state.solution.offered_options
    assert [i for i, option in enumerate(options) if option.get("recommended")] == [index]
