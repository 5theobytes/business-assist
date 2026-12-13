"""Offline turn sequences shared by the adaptive and clarity workflows."""

import json
from datetime import datetime, timezone

import pytest

from app.llm import MockLLM
from app.state import Phase, WorkflowState
from app.workflows import build, v2_adaptive, v4_clarity


@pytest.fixture(params=[v2_adaptive, v4_clarity], ids=["v2", "v4"])
def version(request):
    return request.param


def conversation(version, phase, *responses, lang="ru"):
    """Script exact replies in order. Unexpected calls, even caught ones, fail the test."""
    queue = iter(responses)

    def responder(system, messages, tools):
        try:
            result = next(queue)
        except StopIteration:
            pytest.fail(f"Unexpected request: {system[:70]}")
        if isinstance(result, Exception):
            raise result
        return json.dumps(result) if isinstance(result, dict) else result

    llm = MockLLM(responder)
    wf = build("v2" if version is v2_adaptive else "v4", llm=llm)
    session = wf.new_session()
    session.state.conversation.phase = phase
    session.state.conversation.language = lang
    return wf, session


def test_screening_resumes_existing_question_without_adding_greeting(version):
    wf, s = conversation(version, Phase.SCREENING)
    assert wf.start(s) == ""
    s.append("assistant", "Какая у вас задача?")
    assert wf.start(s) == "Какая у вас задача?"
    assert len(s.transcript) == 1
    assert s.state.conversation.phase == Phase.SCREENING


def test_extraction_merges_nonempty_facts_and_preserves_old_value(version):
    state = WorkflowState()
    state.point_a.business_type = "кафе"
    state.point_a.channels = ["Telegram"]
    version._merge_patch(
        state,
        {
            "point_a": {
                "business_type": "",
                "channels": [None, "", " telegram ", "телеграм", "WhatsApp"],
            },
            "point_b": {"out_of_scope": ["сайт", "САЙТ", " "]},
            "resources": {"monthly_budget_rub": 2000},
            "user_confirmed_summary": True,
        },
    )
    assert state.point_a.business_type == "кафе"
    assert state.point_a.channels == ["Telegram", "WhatsApp"]
    assert state.point_b.out_of_scope == ["сайт"]
    assert state.resources.monthly_budget_rub == 2000
    assert state.conversation.confirmed_summary is True


@pytest.mark.parametrize(
    "lang, skip, recap, removed, preference",
    [
        ("en", "doesn't need AI", "move to recap", "REMOVED", "PREFERENCE"),
        ("ru", "ИИ не нужен", "переходи к пересказу", "УБРАНО", "ПРЕДПОЧТЕНИЕ"),
    ],
)
def test_questions_respect_memory_and_skip_ai_after_budget(
    version,
    lang,
    skip,
    recap,
    removed,
    preference,
):
    state = WorkflowState()
    state.conversation.phase = Phase.RESOURCES
    assert "`monthly_budget_rub`" in version._asker_system(state, lang)
    state.resources.monthly_budget_rub = 2000
    state.resources.llm_required = False
    memory = state.conversation.session_memory
    memory.retractions = [{"type": "tool", "value": "Excel"}]
    memory.preferences = [{"topic": "cost", "value": "low"}]
    prompt = version._asker_system(state, lang)
    assert skip in prompt
    assert f"{removed} (tool)" in prompt and f"{preference} (cost)" in prompt
    state.conversation.phase = Phase.SPEC_REVIEW
    assert recap in version._asker_system(state, lang)


def test_memory_filters_invalid_entries_and_reconciles_each_entity_type(version):
    response = {
        "retractions": [
            7,
            {"value": "  "},
            {"type": "tool", "value": "нотион"},
            {"type": "channel", "value": "телеграм"},
            {"type": "feature", "value": "Заказ"},
            {"type": "resource", "value": "Zoom"},
            {"type": "resource", "value": "Claude"},
            {"type": "other", "value": "прогноз"},
        ],
        "preferences": [None, {}, {"topic": "cost", "value": " low ", "user_quote": "x" * 300}],
    }
    wf, s = conversation(version, Phase.RESOURCES, response)
    a, b, resources = s.state.point_a, s.state.point_b, s.state.resources
    a.channels = ["Telegram", "WhatsApp"]
    a.tools_in_use = ["Notion", "Excel"]
    resources.integrations_available = ["Notion"]
    b.functional_requirements_owner = ["заказ", "отчёт"]
    b.user_flows = ["Заказ"]
    resources.has_llm_key = True
    resources.llm_provider = "Claude"
    wf._reconcile_retraction(s, {"type": "resource"})
    assert resources.llm_provider == "Claude"
    wf._extract_session_memory(s, "уберите лишнее")
    assert a.channels == ["WhatsApp"]
    assert a.tools_in_use == ["Excel"]
    assert resources.integrations_available == [] and resources.integrations_needed == []
    assert b.functional_requirements_owner == ["отчёт"] and b.user_flows == []
    assert resources.has_llm_key is None and resources.llm_provider is None
    assert resources.llm_required is False
    memory = s.state.conversation.session_memory
    assert len(memory.retractions) == 6
    assert memory.preferences == [
        {"topic": "cost", "value": "low", "user_quote": "x" * 200, "turn": 0}
    ]
    assert wf._postprocess_reply(s, "") == ""
    assert wf._postprocess_reply(s, "Вернуть Telegram?") == "Вернуть Telegram?"
    assert any("session_memory: retracted_entity_returned" in v for v in s.rule_violations)


def test_no_ai_preference_clears_previous_access(version):
    wf, s = conversation(version, Phase.RESOURCES, {"preferences": [{"topic": "no_ai"}]})
    s.state.resources.has_llm_key = True
    s.state.resources.llm_provider = "Claude"
    wf._extract_session_memory(s, "не хочу ИИ")
    assert s.state.resources.llm_required is False
    assert s.state.resources.has_llm_key is None and s.state.resources.llm_provider is None


def test_question_goes_before_next_prompt_unless_empty(version):
    wf, s = conversation(version, Phase.POINT_A, {"has_question": True, "answer": "  Пять дней.  "})
    answer = wf._handle_user_question(s, "Сколько ждать?")
    assert wf._prepend_answer("Куда писать?", answer) == "Пять дней.\n\nКуда писать?"
    assert wf._prepend_answer("Куда писать?", "  ") == "Куда писать?"


def test_optional_llm_calls_fail_without_blocking_the_chat(version):
    wf, s = conversation(version, Phase.POINT_A, TimeoutError(), TimeoutError(), TimeoutError())
    assert wf._handle_user_question(s, "") is None
    assert wf._extract_session_memory(s, " ") is None
    assert not wf.llm.calls
    assert wf._handle_user_question(s, "Стоимость?") is None
    assert wf._extract_session_memory(s, "уберите таблицу") is None
    assert s.state.conversation.session_memory.retractions == []
    assert wf._estimate_duration("{}", lang="en") == "we'll clarify as we go"
    assert len(wf.llm.calls) == 3


def test_failed_ai_detector_retains_the_ai_question_and_existing_access():
    wf, s = conversation(v2_adaptive, Phase.POINT_B, TimeoutError())
    s.state.point_b.desired_outcome = "ответы бота"
    s.state.resources.has_llm_key = True
    wf._maybe_detect_llm_requirement(s)
    assert s.state.resources.llm_required is True
    assert s.state.resources.has_llm_key is True


def test_analysis_asks_then_stores_gap_answers_and_stops_at_cap(version):
    questions = ["Кто отвечает?", "Когда?", "Где?"]
    answers = ["Я", "Утром", "В чате"]
    responses = []
    for question in questions:
        responses.extend(
            [
                {"action": "ask_gap", "gap_question": question},
                {"intent": "gap_answer"},
            ]
        )
    responses.append({"options": [{"shape": "Чат"}]})
    wf, s = conversation(version, Phase.ANALYSIS, *responses)
    s.append("system", "Подготовка")
    s.append("user", "Привет")
    reply = wf.respond(s, "Готово")
    for i, (question, answer) in enumerate(zip(questions, answers), start=1):
        assert reply == question
        assert s.transcript[-1]["meta"]["iteration"] == i
        reply = wf.respond(s, answer)
    assert "Чат" in reply
    assert s.transcript[-1]["meta"]["kind"] == "analysis_options"
    assert s.state.solution.analysis_qa == [
        {"question": q, "answer": a, "gap": ""} for q, a in zip(questions, answers)
    ]
    assert len(wf.llm.calls) == len(responses)


@pytest.mark.parametrize("intent", ["unclear", "pick", "gap_answer"])
def test_no_options_and_no_question_rescans_without_inventing_answers(version, intent):
    wf, s = conversation(
        version,
        Phase.ANALYSIS,
        {"intent": intent, "chosen_index": 1},
        {"action": "ask_gap", "gap_question": " "},
        {"options": [{"shape": "Запись"}]},
    )
    previous = {"question": "Когда?", "answer": "Завтра", "gap": ""}
    s.state.solution.analysis_qa = [previous]
    s.append("user", "Завтра")
    assert "Запись" in wf.respond(s, "Дальше")
    assert s.state.solution.analysis_qa == [previous]
    assert s.state.solution.shape is None


def test_answer_after_unrelated_message_does_not_reuse_stale_question(version):
    wf, s = conversation(
        version,
        Phase.ANALYSIS,
        {"intent": "gap_answer"},
        TimeoutError(),
        TimeoutError(),
    )
    s.state.solution.offered_options = [{"shape": "Чат"}]
    s.append("assistant", "Сколько?", meta={"kind": "analysis_gap_question"})
    s.append("assistant", "Выберите решение", meta={"kind": "analysis_options"})
    assert wf.respond(s, "Один")
    assert s.state.solution.analysis_qa == []
    assert s.transcript[-1]["meta"]["kind"] == "analysis_options_fallback"


@pytest.mark.parametrize(
    "verdict",
    [
        {"intent": "pick", "chosen_index": 2},
        {"intent": "correct", "chosen_index": 1, "correction": " "},
        TimeoutError(),
    ],
)
def test_unresolved_selection_repeats_existing_choices_without_lock(version, verdict):
    wf, s = conversation(version, Phase.ANALYSIS, verdict)
    s.state.solution.offered_options = [{"shape": "Чат"}]
    reply = wf.respond(s, "Второй")
    assert "Чат" in reply
    assert s.transcript[-1]["meta"]["kind"] == "analysis_options_reemit"
    assert s.state.solution.shape is None
    assert s.state.conversation.phase == Phase.ANALYSIS
    assert len(wf.llm.calls) == 1


def test_question_then_request_for_alternatives_replaces_previous_choices(version):
    wf, s = conversation(
        version,
        Phase.ANALYSIS,
        {"intent": "question", "answer": "Три дня."},
        {"intent": "more_options"},
        {"options": [{"shape": "Таблица"}]},
    )
    s.state.solution.offered_options = [{"shape": "Чат"}]
    assert wf.respond(s, "Как долго?").startswith("Три дня.")
    assert s.transcript[-1]["meta"]["kind"] == "analysis_answer"
    assert s.state.solution.offered_options == [{"shape": "Чат"}]
    reply = wf.respond(s, "Хочу другие")
    assert "Таблица" in reply and "Чат" not in reply
    assert [o["shape"] for o in s.state.solution.offered_options] == ["Таблица"]


@pytest.mark.parametrize("description", ["В чате", ""])
def test_corrected_option_locks_description_and_preserves_needed_ai_access(version, description):
    wf, s = conversation(
        version,
        Phase.ANALYSIS,
        {"intent": "correct", "chosen_index": 2, "correction": "После 19 часов"},
    )
    s.state.solution.offered_options = [
        {"shape": "Список"},
        {"shape": "Бот", "description": description, "needs_ai": True},
    ]
    s.state.resources.has_llm_key = True
    assert "Бот" in wf.respond(s, "Второй, после 19 часов")
    sol = s.state.solution
    assert sol.shape == "Бот"
    assert sol.shape_description.startswith(description)
    assert "После 19 часов" in sol.shape_description
    assert sol.shape_description == sol.offered_options[1]["description"]
    assert s.state.resources.llm_required is True and s.state.resources.has_llm_key is True


def test_technical_questions_pair_once_and_advance_to_review_on_failure(version):
    wf, s = conversation(
        version,
        Phase.DEV_COVERAGE,
        "",
        {"complete": False, "question": "Кому писать?", "rationale": "Права"},
        "",
        TimeoutError(),
    )
    s.append("assistant", "Перейдём к деталям")
    assert wf.respond(s, "Хорошо") == "Кому писать?"
    assert s.state.resources.dev_coverage_qa == []
    assert s.transcript[-1]["meta"]["iteration"] == 1
    assert wf.respond(s, "Администратору")
    assert s.state.conversation.phase == Phase.SPEC_REVIEW
    assert s.state.conversation.dev_coverage_complete is True
    assert s.state.conversation.last_summary_turn == 2
    s.append("user", "Повтор")
    wf._record_dev_coverage_answer(s, "Повтор")
    assert len(s.state.resources.dev_coverage_qa) == 1
    entry = s.state.resources.dev_coverage_qa[0]
    assert entry["question"] == "Кому писать?" and entry["answer"] == "Администратору"


def test_technical_cap_skips_further_model_calls(version):
    wf, s = conversation(version, Phase.DEV_COVERAGE)
    s.state.resources.dev_coverage_qa = [
        {"question": f"Вопрос {i}?", "answer": "Да"}
        for i in range(version.DEV_COVERAGE_MAX_ITERATIONS)
    ]
    assert wf._handle_dev_coverage_turn(s)
    assert s.state.conversation.phase == Phase.SPEC_REVIEW
    assert wf.llm.calls == []


def test_review_correction_replaces_lists_and_repeats_summary(version):
    patch = {"point_a": {"business_type": "Салон", "tools_in_use": ["Excel"], "unknown": 2}}
    wf, s = conversation(
        version,
        Phase.SPEC_REVIEW,
        {"intent": "correct", "patch": patch, "ack": "Исправил."},
        {"intent": "correct"},
    )
    s.state.point_a.tools_in_use = ["Notion", "Excel"]
    reply = wf.respond(s, "Салон, только Excel")
    assert reply.startswith("Исправил.") and "Салон" in reply
    assert not hasattr(s.state.point_a, "unknown")
    assert s.state.point_a.tools_in_use == ["Excel"]
    assert "Салон" in wf.respond(s, "Покажи ещё раз")
    assert s.transcript[-1]["meta"]["kind"] == "pm_correction_ack"
    assert s.state.conversation.last_summary_turn == 2
    assert s.state.conversation.phase == Phase.SPEC_REVIEW
    assert not s.state.conversation.confirmed_summary


def test_review_patch_skips_missing_section_and_preserves_confirmation(version):
    state = WorkflowState().model_copy(update={"resources": None})
    version._apply_pm_patch(
        state,
        {
            "resources": {"monthly_budget_rub": 1000},
            "point_b": {"success_metric": "10 заказов"},
            "user_confirmed_summary": True,
        },
    )
    assert state.resources is None
    assert state.point_b.success_metric == "10 заказов"
    assert state.conversation.confirmed_summary is True


def test_review_question_and_classifier_failure_keep_confirmation_pending(version):
    wf, s = conversation(
        version,
        Phase.SPEC_REVIEW,
        {"intent": "question", "answer": "Tomorrow."},
        TimeoutError(),
        lang="en",
    )
    assert wf.respond(s, "When?").startswith("Tomorrow.")
    assert "rephrase" in wf.respond(s, "What?")
    assert s.transcript[-1]["meta"]["kind"] == "pm_answer"
    assert s.state.conversation.phase == Phase.SPEC_REVIEW
    assert s.dev_spec is None and not s.state.conversation.confirmed_summary


def test_confirm_button_retries_only_the_missing_brief(version):
    responses = ["", "Технический план", "Бриф", "Три дня"]
    if version is v4_clarity:
        responses.insert(0, "Обзор")
    wf, s = conversation(version, Phase.SPEC_REVIEW, *responses)
    confirm = f"  {version.CONFIRM_BUTTON_TEXT.upper()}! "
    wf.respond(s, confirm)
    assert s.state.conversation.phase == Phase.SPEC_REVIEW
    assert s.business_spec is None and s.dev_spec == "Технический план"
    assert s.transcript[-1]["meta"]["kind"] == "spec_retry"
    assert "Три дня" in wf.respond(s, confirm)
    assert wf.is_done(s) and s.state.conversation.confirmed_summary
    assert s.dev_spec == "Технический план" and s.business_spec == "Бриф"
    assert len(wf.llm.calls) == len(responses)


def test_repeated_generation_preserves_end_time_and_reports_unresolved_choices(version):
    issue = "Вариант A: Excel"
    replies = (
        ["Бриф", issue, "", "Три дня"]
        if version is v2_adaptive
        else [
            "Обзор",
            "Бриф",
            issue,
            "Три дня",
        ]
    )
    wf, s = conversation(version, Phase.DONE, *replies)
    original = datetime(2024, 6, 1, tzinfo=timezone.utc)
    s.state.conversation.ended_at = original
    wf._emit_specs(s)
    assert s.state.conversation.ended_at == original
    assert s.dev_spec == issue
    assert any("variant_block" in str(v) and issue in str(v) for v in s.rule_violations)


def test_adaptive_retries_ambiguous_technical_plan_with_same_facts_and_stricter_prompt():
    wf, _ = conversation(v2_adaptive, Phase.SPEC_REVIEW, "Option A: Excel", "Use Excel", lang="en")
    text = wf._generate_dev_spec({"state": {"tool": "Excel"}}, "instructions", lang="en")
    assert text == "Use Excel"
    first, retry = wf.llm.calls
    assert retry["messages"] == first["messages"]
    assert retry["system"].startswith(first["system"])
    assert "CRITICAL RULE" in retry["system"]
    assert retry["temperature"] < first["temperature"]
