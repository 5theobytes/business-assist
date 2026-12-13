"""Multilingual presentation and history recovery with no model access."""

from types import SimpleNamespace as NS
import re

import pytest
from app.eval import competition, mock_llm
from app.state import WorkflowState, Phase
from app.workflows import common_prompts as prompts, postprocess as post


def test_offline_comparison_has_no_shared_state():
    result = competition.run_competition(["v4"], [], max_turns=1)
    assert not result["results"]["v4"]
    assert not mock_llm._state_from_system("unrelated text")


def test_prompt_lookup_and_retractions():
    assert prompts.get_prompt("DEV_SPEC_PROMPT", "en")
    with pytest.raises(KeyError, match="Unknown prompt"):
        prompts.get_prompt("DEV_SPEC_PROMPT", "xx")
    assert not prompts._ai_in_retractions(None)
    memory = NS(
        retractions=[{"type": "tool"}, {"type": "resource", "value": "hosting"}],
        preferences=[{"topic": "async"}],
    )
    assert not prompts._ai_in_retractions(memory)
    memory.retractions.append({"type": "resource", "value": "LLM"})
    assert prompts._ai_in_retractions(memory)
    memory.retractions.extend([{"value": "ТГ"}, {"value": "телеграм"}])
    assert post.check_against_memory("Telegram", memory)


@pytest.mark.parametrize("lang", ["ru", "en"])
@pytest.mark.parametrize("full", [True, False])
def test_optional_sections(lang, full):
    state = WorkflowState()
    render = prompts.SUMMARY_TEMPLATE.render
    assert "CRM" not in render(state, Phase.POINT_A, lang)
    state.point_a.business_type = "Studio"
    state.point_b.desired_outcome = "Book"
    state.solution.shape = "CRM"
    state.resources.llm_required = True
    state.resources.llm_subscription_quote = "local plan"
    if full:
        state.solution.shape_description = "brief"
        state.resources.maintainer = "Alex"
        state.resources.monthly_budget_rub = 2000
    summary = render(state, Phase.SPEC_REVIEW, lang)
    assert "CRM" in summary and "local plan" in summary
    assert ("Alex" in summary) is full
    state.point_a.business_type = state.point_b.desired_outcome = None
    state.point_a.channels = ["Email"]
    state.point_b.out_of_scope = ["Voice"]
    state.resources.llm_required = False
    state.resources.maintainer = "Jo"
    summary = render(state, Phase.POINT_A, lang)
    assert "Voice" in summary and "Jo" in summary and "local plan" not in summary


def test_localization(monkeypatch):
    assert not post.has_english_phrase("") and not post.has_cyrillic_phrase("")
    assert post.find_english_singletons("") == []
    assert post.canonicalize(None) is None
    assert post.canonicalize("телеграм!") == "Telegram!"
    assert "..." in post.check_variant_blocks("Вариант A: " + "длинный " * 20)[0]
    text = "Вот пример ответа клиента"
    translate = lambda **k: NS(text="An example reply")
    assert post.localize_foreign_fragments(text, "en", translate) == "An example reply"
    monkeypatch.delattr(prompts, "LOCALIZE_FRAGMENT_PROMPT_EN")
    assert post.localize_foreign_fragments(text, "en", translate) == text


def test_ai_refusal_and_missing_history():
    assert not post._user_rejected_ai([])
    assert not post._user_rejected_ai([{"role": "user", "content": [1]}])
    s = WorkflowState()
    reject = [{"role": "user", "content": "без ИИ"}]
    for _ in range(2):
        assert post.apply_no_ai_if_rejected(s, reject)
    assert len(s.conversation.session_memory.preferences) == 1
    assert post.apply_no_ai_if_rejected(NS(resources=s.resources, conversation=NS()), reject)
    assert not post.recover_budget_from_history(s, [])
    s.point_a.channels = ["", "Telegram", "VK"]
    assert not post.filter_channels_to_user_history(s, [])
    assert not post.filter_channels_to_user_history(s, [{"role": "user", "content": ""}])
    assert post.filter_channels_to_user_history(s, [{"role": "user", "content": "Telegram"}])
    assert s.point_a.channels == ["Telegram"]


def test_budget_units_and_malformed_amounts():
    s = WorkflowState()
    transcript = [{"role": "user", "content": c} for c in ([], "$1", "$3k")]
    assert post.recover_budget_from_history(s, transcript, lang="en")
    assert s.resources.monthly_budget_rub == 3000
    assert post._parse_budget_amount_ru("?", None) is None
    assert post._parse_budget_amount_ru("2000", "руб") == 2000
    for value in ("", "bad", "1,500"):
        m = re.match(r"(.+)?(a)?(b)?(c)?(d)?", value)
        assert post._parse_budget_amount_en(m) == (1500 if value == "1,500" else None)
