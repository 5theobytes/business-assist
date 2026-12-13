"""Offline orchestration across screening, storage, and the conversation workflow."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import agent, classifier, screening, spec_manifest
from app.llm import MockLLM
from app.session_store import InMemoryStore
from app.state import Phase, WorkflowState
from app.workflows import build


@pytest.fixture
def pipeline(monkeypatch):
    store = InMemoryStore()
    llm = MockLLM(lambda *args: "Дальше?")
    workflow = build("v1", llm=llm)
    monkeypatch.setattr(agent, "_workflow", workflow)
    monkeypatch.setattr(agent, "_llm", llm)
    monkeypatch.setattr(agent, "_warm_cache", {})
    monkeypatch.setattr(agent, "_store", store)
    monkeypatch.setattr(agent.sheets_sync_runtime, "schedule_sync", Mock())
    return store, llm


def test_english_intake_survives_sync_failure_and_cold_cache(pipeline, caplog):
    _, llm = pipeline
    agent.sheets_sync_runtime.schedule_sync.side_effect = OSError("offline")
    session = agent.create_session(
        language="en",
        prefilled_profile={"name": "Ada", "time_eater": "other", "unknown": "x"},
        telegram_chat_id=17,
        telegram_username="ada",
    )
    assert "schedule_sync failed" in caplog.text
    assert session.transcript[0]["content"].startswith("Hi, Ada!")
    assert session.transcript[0]["meta"]["suggested_options"][0].startswith("I'll tell")
    assert not hasattr(session.state.profile, "unknown")
    assert not llm.calls
    agent._warm_cache.clear()
    assert agent.get_session("missing") is None
    assert agent.get_session_by_telegram_chat(18) is None
    loaded = agent.get_session(session.id)
    assert loaded == session
    assert loaded is not session
    assert agent.get_session(session.id) is loaded
    agent._warm_cache.clear()
    by_chat = agent.get_session_by_telegram_chat(17)
    assert by_chat.state.profile.telegram_username == "ada"
    assert agent.get_session(session.id) is by_chat


def test_screening_classifies_freeform_answers_and_retries_email(pipeline):
    store, llm = pipeline
    session = agent.create_session()
    agent.reply(session, "Аня", telegram_username="anna")
    agent.reply(session, "пропускаю")
    agent.reply(session, "2 уточню позже")
    assert session.state.profile.gender is None
    assert session.state.profile.age_range == "25-35"
    assert "опечатка" in agent.reply(session, "a@bad", telegram_username="new")
    assert session.transcript[-1]["meta"]["kind"] == "screening_question_retry"
    assert session.state.conversation.screening_step == 3
    assert session.state.profile.email is None
    agent.reply(session, "a@example.org")
    assert store.load(session.id).state.profile.telegram_username == "anna"
    assert session.state.conversation.screening_step == 4
    assert [(c["turn"], c["type"], c["text"]) for c in store._classifications[session.id]] == [
        (1, "answer", "Аня"),
        (2, "comment", "пропускаю"),
        (3, "comment", "уточню позже"),
        (3, "answer", "25-35"),
        (4, "comment", "a@bad"),
        (4, "answer", "a@example.org"),
    ]
    assert llm.calls == []


def test_screening_empty_email_reasks_without_a_classification(pipeline):
    store, _ = pipeline
    session = agent.create_session(language="en")
    session.state.conversation.screening_step = 3
    retry = agent._handle_screening_turn(session, " ")
    assert "Try again?" in retry
    assert session.state.conversation.screening_step == 3
    assert session.id not in store._classifications


def test_legacy_screening_indexes_return_russian_text():
    assert screening.SCREENING_QUESTIONS[0]["question"] == screening.format_question(0, "ru")
    assert screening.SCREENING_INTRO[:12] == screening.SCREENING_INTRO["ru"][:12]


def test_splitter_keeps_feedback_separate_and_uses_last_question(pipeline):
    store, llm = pipeline
    session = agent.create_session(prefilled_profile={"name": "Аня"})
    question = session.transcript[0]["content"]
    session.append("user", "Минуту")
    llm.responder = Mock(
        side_effect=[
            {
                "tool_use": {
                    "name": "split_user_message",
                    "input": {
                        "answer_text": "Магазин",
                        "comment_text": "Зачем?",
                        "rationale": "split",
                    },
                }
            },
            "Что продаёте?",
        ]
    )
    assert agent.reply(session, "Магазин. Зачем?") == "Что продаёте?"
    assert question in llm.calls[0]["messages"][0]["content"]
    assert llm.calls[1]["messages"][-1] == {"role": "user", "content": "Магазин"}
    assert [(c["type"], c["text"]) for c in store._classifications[session.id]] == [
        ("answer", "Магазин"),
        ("comment", "Зачем?"),
    ]


@pytest.mark.parametrize("split_failure", [True, False])
def test_splitter_failure_or_missing_spans_preserve_original_answer(pipeline, split_failure):
    store, llm = pipeline
    session = agent._workflow.new_session()
    session.state.conversation.phase = Phase.POINT_A
    result = {
        "tool_use": {
            "name": "split_user_message",
            "input": {
                "answer_text": "  ",
                "comment_text": None,
                "rationale": "unclear",
            },
        }
    }
    llm.responder = Mock(side_effect=[TimeoutError() if split_failure else result, "Дальше?"])
    agent.reply(session, "Пекарня")
    assert "(пусто)" in llm.calls[0]["messages"][0]["content"]
    assert store._classifications[session.id][0]["text"] == "Пекарня"
    assert llm.calls[1]["messages"][-1]["content"] == "Пекарня"


def test_empty_answer_span_is_not_saved_as_an_answer(pipeline, monkeypatch):
    """Defensively handle a splitter returning an empty span instead of None."""
    store, _ = pipeline
    session = agent.create_session(prefilled_profile={"name": "Аня"})
    split = {"answer_text": "", "comment_text": "Непонятно", "rationale": "feedback"}
    monkeypatch.setattr(classifier, "split", lambda *args, **kwargs: split)
    agent.reply(session, "Непонятно")
    assert [row["type"] for row in store._classifications[session.id]] == ["comment"]


def test_undo_legacy_unknown_phase_keeps_phase_and_resets_confirmation(pipeline):
    store, _ = pipeline
    session = agent._workflow.new_session()
    session.state.conversation.phase = Phase.RESOURCES
    session.state.conversation.confirmed_summary = True
    session.transcript = [
        {"role": "assistant", "content": "Бюджет?", "meta": {"phase": "old_phase"}},
        {"role": "user", "content": "100"},
    ]
    assert agent.undo(session, 1) == "Бюджет?"
    conversation = store.load(session.id).state.conversation
    assert conversation.phase == Phase.RESOURCES
    assert not conversation.confirmed_summary
    assert conversation.turn_count == 1


@pytest.mark.parametrize(
    "backend,project,expected",
    [
        ("gemini", "GCP_PROJECT_ID", True),
        ("vertex", None, False),
        ("", "VERTEX_PROJECT_ID", True),
        ("", None, False),
    ],
)
def test_configured_project_detection(monkeypatch, backend, project, expected):
    for key in ["GCP_PROJECT_ID", "VERTEX_PROJECT_ID", "ANTHROPIC_API_KEY"]:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("LLM_BACKEND", backend)
    if project:
        monkeypatch.setenv(project, "test")
    assert agent.is_configured() is expected


def test_non_question_phase_has_no_fillable_fields_or_coverage_threshold():
    state = WorkflowState()
    assert state.open_gaps(Phase.SPEC_REVIEW) == []
    assert not state.is_phase_complete(Phase.SPEC_REVIEW)


def test_legacy_state_without_solution_keeps_resource_questions():
    assert spec_manifest.field_relevant_for_solution("has_llm_key", SimpleNamespace())


def test_optional_and_inapplicable_resources_do_not_block_completion(monkeypatch):
    state = WorkflowState()
    state.solution.needs_ai = False
    state.solution.needs_chat_ui = False
    state.resources.monthly_budget_rub = 0
    state.resources.tech_savviness = "basic"
    state.resources.maintainer = "владелец"
    state.resources.deployment_constraints = ["без платного сервера"]
    extra = replace(
        spec_manifest.MANIFEST[0],
        name="freeform",
        phase=Phase.RESOURCES,
        classification="MIXED",
        state_path=None,
    )
    monkeypatch.setattr(spec_manifest, "MANIFEST", [extra, *spec_manifest.MANIFEST])
    assert spec_manifest.is_phase_complete(state, Phase.RESOURCES)
    assert {f.name for f in spec_manifest.owner_gaps(state, Phase.RESOURCES)} == {
        "integrations_available",
        "integrations_needed",
    }
    state.solution.needs_ai = True
    assert not spec_manifest.is_phase_complete(state, Phase.RESOURCES)


@pytest.mark.parametrize("lang", ["ru", "en"])
def test_classifier_feedback_only_keeps_question(pipeline, lang):
    store, llm = pipeline
    session = agent._workflow.new_session()
    session.state.conversation.phase = Phase.POINT_A
    session.state.conversation.language = lang
    session.append("assistant", "Question?")
    llm.responder = lambda *args: {
        "tool_use": {
            "name": "split_user_message",
            "input": {
                "answer_text": None,
                "comment_text": "Unclear",
                "rationale": "feedback",
            },
        }
    }
    text = agent.reply(session, "Unclear")
    assert [row["type"] for row in store._classifications[session.id]] == ["comment"]
    assert text.endswith("Question?")
    assert session.state.conversation.turn_count == 0
    assert len(llm.calls) == 1
