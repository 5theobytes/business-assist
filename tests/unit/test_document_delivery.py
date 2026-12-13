import pytest

from app.eval.judge import score_simulation
from app.eval.mock_llm import _extract_patch
from app.eval.personas import PERSONAS
from app.eval.simulator import simulate
from app.llm import MockLLM
from app.session_store import InMemoryStore, _dict_to_session
from app.state import Phase
from app.workflows import build


@pytest.mark.parametrize("version", ["v2", "v4"])
@pytest.mark.parametrize("language", ["en", "ru"])
@pytest.mark.parametrize("empty", ["", "   "])
def test_retry_after_reload_only_generates_missing_documents(version, language, empty):
    llm = MockLLM(lambda *args: empty)
    wf = build(version, llm=llm)
    s = wf.new_session()
    s.state.conversation.language = language
    s.state.conversation.phase = Phase.SPEC_REVIEW
    wf._emit_specs(s)
    assert not wf.is_done(s)
    assert s.transcript[-1]["meta"]["kind"] == "spec_retry"
    assert s.state.conversation.ended_at is None
    replies = iter((["Overview"] if version == "v4" else []) + ["Business", empty])
    llm.responder = lambda *args: next(replies)
    wf._emit_specs(s)
    assert s.business_spec == "Business" and not s.dev_spec and not wf.is_done(s)
    store = InMemoryStore()
    store.save(s)
    s = store.load(s.id)
    llm.calls.clear()
    llm.responder = lambda *args: "Technical"
    wf._emit_specs(s)
    assert len(llm.calls) == 2  # missing spec + estimate
    assert wf.is_done(s)
    store.save(s)
    restored = store.load(s.id)
    assert restored.dev_spec == "Technical"
    assert restored.business_spec == "Business"
    assert restored.clarity_doc == ("Overview" if version == "v4" else None)
    assert restored.draft_inputs is None


def test_legacy_session_and_correction():
    s = _dict_to_session("old", {})
    assert s.clarity_doc is None
    s.begin_specs({"point_a": {"name": "one"}})
    s.dev_spec = "outdated"
    s.begin_specs({"point_a": {"name": "two"}})
    assert s.dev_spec is None


def test_anna_acceptance_checks_the_right_sections():
    assert "success_metric" not in _extract_patch("до 3000 ₽ в месяц")["point_b"]
    p = PERSONAS[0]
    r = simulate("v4", p)
    gt = p.ground_truth
    assert r.clarity_doc and r.completed
    assert f"AC-1: {gt.success_metric}" in r.dev_spec
    assert "сайт" not in r.dev_spec.split("## Out of scope")[0].lower()
    assert score_simulation(r, gt).dev_spec_quality > 0
    original = r.dev_spec
    for term in ["AC-1: " + gt.success_metric, "новый сайт"]:
        r.dev_spec = original.replace(term, "0 ₽ в")
        assert score_simulation(r, gt).dev_spec_quality == 0
    r.dev_spec = original
    r.clarity_doc = None
    assert score_simulation(r, gt).dev_spec_quality == 0
