"""Regression tests for the linear and interview-based workflows."""

from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from app.llm import MockLLM
from app.session_store import InMemoryStore
from app.state import Phase, WorkflowState
from app.workflows import build
from app.workflows import v3_momtest as interview


@pytest.mark.parametrize(
    "bad_reply",
    [
        "# Implementation Spec\nAPI\n# Что мы делаем — простыми словами\nБот",
        "Что мы делаем — простыми словами\nБот\nImplementation Spec",
        "# Что мы делаем — простыми словами\nБот\n# Implementation Spec\n  ",
        "# Что мы делаем — простыми словами\n---\n# Implementation Spec\nТехплан",
    ],
)
def test_linear_does_not_finish_until_it_can_split_the_documents(bad_reply):
    biz = "# Что мы делаем — простыми словами\nБот для записи"
    dev = "# Implementation Spec\nPOST /booking"
    valid = f"{biz}\n\n---\n\n{dev}"
    wf = build("v1", llm=MockLLM(Mock(side_effect=[bad_reply, valid])))
    session = wf.new_session()
    wf.respond(session, "Подтверждаю")
    assert not wf.is_done(session)
    assert session.business_spec is session.dev_spec is None
    wf.respond(session, "Повторите оба документа по порядку")
    assert wf.is_done(session)
    assert (session.business_spec, session.dev_spec) == (biz, dev)


@pytest.mark.parametrize(
    "answers,expected",
    [
        (
            ("до 25", "ж", "салон", "не знаю", "клиенты"),
            ("<25", "female", "services", None, "client_comms"),
        ),
        (("25–35", "мужской", "магазин", "2–5", "звонки"), ("25-35", "male", "goods", 3, "sales")),
        (
            ("35–45", "не уточняю", "онлайн-курсы", "6–15", "заказы"),
            ("35-45", "not_specified", "online_education", 10, "production"),
        ),
        (
            ("45–55", "пропуск", "производство", "16–50", "документы"),
            ("45-55", None, "production", 30, "admin"),
        ),
        (
            ("старше 55", "женский", "B2B", "больше 50", "контент"),
            ("55+", "female", "b2b", 75, "marketing"),
        ),
        (
            ("пропуск", "М", "другое", "я один", "подбор персонала"),
            (None, "male", "other", 1, "other"),
        ),
    ],
)
def test_interview_screening_populates_profile_before_first_extraction(answers, expected):
    llm = MockLLM(lambda *args: "Нет новых данных")
    wf = build("v3", llm=llm)
    session = wf.new_session()
    wf.start(session)
    for answer in answers:
        assert not llm.calls
        reply = wf.respond(session, answer)
    profile = session.state.profile
    assert (
        profile.age_range,
        profile.gender,
        profile.sector,
        session.state.point_a.team_size,
        profile.time_eater,
    ) == expected
    assert reply.startswith(interview.JTBD_TRANSITION)
    assert len(llm.calls) == 1
    assert llm.calls[0]["tools"][0]["name"] == "update_state"


def test_interview_does_not_overwrite_detailed_business_type_or_parse_later_turns():
    state = WorkflowState()
    state.point_a.business_type = "Пекарня"
    interview._apply_screening_answer(state, 3, "производство")
    assert state.profile.sector == "production"
    assert state.point_a.business_type == "Пекарня"
    interview._apply_screening_answer(state, 6, "звонки")
    assert state.profile.time_eater is None


def test_interview_probe_only_forwards_last_six_messages_without_metadata():
    llm = MockLLM(lambda *args: "Сколько обращений в день?")
    wf = build("v3", llm=llm)
    session = wf.new_session()
    for i in range(4):
        session.append("assistant", f"Вопрос {i}", meta={"internal_rationale": "private"})
        session.append("user", f"Ответ {i}")
    assert wf._mom_test_probe(session) == "Сколько обращений в день?"
    assert llm.calls[0]["messages"] == [
        {"role": msg["role"], "content": msg["content"]} for msg in session.transcript[-6:]
    ]


def _confirm():
    return {"tool_use": {"name": "update_state", "input": {"user_confirmed_summary": True}}}


@pytest.mark.parametrize("first_pair", [("Бриф", " "), ("", "Техплан")])
def test_interview_retries_only_missing_spec_after_confirmation_and_reload(first_pair):
    missing = "Бриф" if not first_pair[0] else "Техплан"
    model = Mock(side_effect=[_confirm(), *first_pair, _confirm(), missing, TimeoutError()])
    wf = build("v3", llm=MockLLM(model))
    session = wf.new_session()
    session.state.conversation.phase = Phase.SPEC_REVIEW
    session.state.conversation.turn_count = 12
    wf.respond(session, "Подтверждаю")
    assert session.state.conversation.phase == Phase.SPEC_REVIEW
    assert session.transcript[-1]["meta"]["kind"] == "spec_retry"
    assert not session.state.conversation.confirmed_summary
    assert session.state.conversation.ended_at is None
    assert model.call_count == 3
    store = InMemoryStore()
    store.save(session)
    restored = store.load(session.id)
    reply = wf.respond(restored, "Да, ещё раз")
    assert wf.is_done(restored)
    assert (restored.business_spec, restored.dev_spec) == ("Бриф", "Техплан")
    assert restored.state.conversation.ended_at is not None
    assert restored.draft_inputs is None
    assert model.call_count == 6
    assert "уточним по ходу" in reply


def test_interview_reissuing_documents_preserves_completion_timestamp():
    wf = build("v3", llm=MockLLM(Mock(side_effect=["Бриф", "Техплан", "«3 недели»."])))
    session = wf.new_session()
    end = datetime(2024, 1, 1, tzinfo=timezone.utc)
    session.state.conversation.ended_at = end
    assert "3 недели" in wf._emit_specs(session)
    assert session.state.conversation.ended_at == end


def test_interview_generation_failure_does_not_leave_session_done():
    wf = build("v3", llm=MockLLM(Mock(side_effect=[_confirm(), "Бриф", TimeoutError()])))
    session = wf.new_session()
    session.state.conversation.phase = Phase.SPEC_REVIEW
    session.state.conversation.turn_count = 8
    with pytest.raises(TimeoutError):
        wf.respond(session, "Да")
    assert session.state.conversation.phase == Phase.SPEC_REVIEW
    assert session.business_spec == "Бриф"
    assert session.dev_spec is None
    wf.llm.responder = Mock(side_effect=[_confirm(), "Техплан", "2 недели"])
    wf.respond(session, "Повторите")
    assert wf.is_done(session)
    assert (session.business_spec, session.dev_spec) == ("Бриф", "Техплан")
