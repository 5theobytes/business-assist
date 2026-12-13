"""Exercise provider boundaries without credentials, API traffic or real subprocesses."""

import json
import runpy
import sys
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import pytest

from app import llm
from app.eval import judge, mock_llm as mock
from app.eval.personas import PERSONAS
from app.eval.simulator import simulate, SimulationResult
from scripts import drive_sync


@pytest.mark.parametrize("backend", ["anthropic", "vertex"])
def test_backend_tool_and_unknown_blocks(monkeypatch, backend):
    monkeypatch.setenv("LLM_BACKEND", backend)
    for key in ["VERTEX_PROJECT_ID", "GCP_PROJECT_ID", "ANTHROPIC_API_KEY"]:
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(RuntimeError):
        llm.get_default_llm()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "local")
    monkeypatch.setenv("VERTEX_PROJECT_ID", "local")
    with patch("anthropic.Anthropic"), patch("anthropic.AnthropicVertex"):
        engine = llm.get_default_llm()
    engine.client.messages.create.return_value = NS(
        content=[
            NS(type="text", text=" hi "),
            NS(type="thinking"),
            NS(type="tool_use", name="foo", input={}),
        ]
    )
    r = engine.complete(system="sys", messages=[], tools=[{"name": "foo"}])
    assert (r.text, r.tool_use) == ("hi", {"name": "foo", "input": {}})
    assert engine.client.messages.create.call_args.kwargs["tools"] == [{"name": "foo"}]


@pytest.mark.parametrize(
    "system,expected", [("one", "one"), ([{"text": "a"}, "b"], "a\nb"), (None, None)]
)
def test_gemini_translation(monkeypatch, system, expected):
    monkeypatch.setenv("GCP_PROJECT_ID", "local")
    monkeypatch.delenv("LLM_BACKEND", raising=False)
    with patch("google.genai.Client"):
        engine = llm.get_default_llm()
    generate = engine.client.models.generate_content
    generate.return_value = NS(
        candidates=[
            NS(content=None),
            NS(
                content=NS(
                    parts=[
                        NS(text="answer"),
                        NS(),
                        NS(function_call=NS(name="lookup", args={"id": 9})),
                    ]
                )
            ),
        ]
    )
    r = engine.complete(
        system=system,
        messages=[{"role": "assistant", "content": "previous"}, {}],
        tools=[{"name": "lookup", "input_schema": {"type": "object"}}] if system else None,
    )
    args = generate.call_args.kwargs
    assert args["config"].system_instruction == expected
    assert [c.role for c in args["contents"]] == ["model", "user"]
    assert bool(args["config"].tools) == bool(system)
    assert r.text == "answer" and r.tool_use["input"] == {"id": 9}


@pytest.mark.parametrize("code", [429, 503])
def test_provider_exhaustion(code, monkeypatch):
    from google.genai import errors
    from anthropic import APIStatusError, APITimeoutError

    monkeypatch.setattr(llm, "ANTHROPIC_MAX_RETRIES", 1)
    monkeypatch.setattr(llm.time, "sleep", Mock())
    cls = errors.ClientError if code == 429 else errors.ServerError
    error = cls.__new__(cls)
    error.code = code
    call = Mock(side_effect=error)
    with pytest.raises(cls):
        llm._call_gemini_with_retry(call)
    assert call.call_count == 2
    cls = APITimeoutError if code == 429 else APIStatusError
    error = cls.__new__(cls)
    error.status_code = code
    client = Mock()
    client.messages.create.side_effect = error
    with pytest.raises(cls):
        llm._call_with_retry(client, {})
    assert client.messages.create.call_count == 2


def test_mock_adapters():
    assert llm.MockLLM(lambda *args: {"text": "ok"}).complete(system="", messages=[]).text == "ok"
    assert mock._system_text(None) == ""
    assert mock._last_user_text([{"role": "assistant"}]) == ""
    assert mock._state_from_messages([{}, {"content": "{point_a"}]) == {}
    assert mock._state_from_messages([{"content": '{"point_a":1}'}]) == {"point_a": 1}
    assert mock._state_from_system("## Current state (internal only): bad") == {}
    assert mock._state_from_system('State (только для тебя): {"x":1}\n\nЗадай') == {"x": 1}
    assert mock._state_from_system("состояние (только для тебя): {bad}\n\nЗадай") == {}
    assert mock.mock_responder("Mom Test", [], None).text.endswith(".")
    messages = [
        {"role": "system", "content": "context"},
        {"role": "user", "content": "магазин"},
        {"role": "user", "content": "студия маникюра"},
        {"role": "tool", "content": []},
    ]
    assert mock.mock_responder("Business Assist по фазам", messages, None).text
    for history in [[], messages]:
        assert (
            mock.mock_responder("", history, [{"name": "update_state"}]).tool_use["name"]
            == "update_state"
        )


def test_slots_by_question():
    extract = mock._extract_patch
    for answer, label in [
        ("заявок", "money"),
        ("голову", "sanity"),
        ("удобно", "customer_experience"),
    ]:
        assert extract(answer, "что главное")["point_b"]["primary_value"] == label
    assert not extract("не знаю", "что главное")["point_b"]
    assert extract("поддерживать буду я", "кто поддерживает")["resources"]["maintainer"] == "я"
    assert extract("поддерживать будет Маша")["resources"]["maintainer"] == "маша"
    assert extract("наш техлид")["resources"]["maintainer"] == "наш техлид"
    assert not extract("?", "технически поддерживать")["resources"]
    assert extract("нужно автоматическое письмо")["point_b"]["desired_outcome"]
    assert "сайт" in extract("мы точно не делаем сайт")["point_b"]["out_of_scope"]
    assert "out_of_scope" not in extract("мы точно не делаем ничего")["point_b"]


def test_persona_and_gap_routing():
    p = PERSONAS[0]
    for q, token in [
        ("implementation spec", "спасибо"),
        ("был последний случай", "вчера"),
        ("кто будет следить", "поддерживать"),
        ("сколько в день", "30"),
        ("чем вы занимаетесь", p.intro_message),
    ]:
        assert token in p.respond(q, 5)
    state = simulate("v4", p).final_state
    resources = state["resources"]
    resources.update(
        monthly_budget_rub=0, has_llm_key=False, tech_savviness="basic", maintainer="Ann"
    )
    assert "Сверим" in mock._gap_question(state)
    resources["maintainer"] = None
    assert "поддерживать" in mock._gap_question(state)


def test_simulator_and_fact_scores():
    assert SimulationResult("v1", "test").avg_bot_msg_len == 0
    r = simulate("v4", PERSONAS[0], llm=llm.MockLLM(mock.mock_responder), max_turns=1)
    assert r.avg_bot_msg_len > 0
    assert not json.loads(r.to_json())["completed"]
    assert judge._coverage({}, {}, []) == 1
    assert judge._coverage({"amount": 100}, {"amount": 110}, ["amount", "optional"]) == 1


def test_eval_cli(monkeypatch, tmp_path):
    monkeypatch.delitem(sys.modules, "app.eval.competition", raising=False)
    out = tmp_path / "run" / "report.md"
    argv = ["competition", "--out", str(out)]
    monkeypatch.setattr(sys, "argv", argv + ["--persona", "missing"])
    with pytest.raises(SystemExit, match="no persona"):
        runpy.run_module("app.eval.competition", run_name="__main__")
    for args in [
        ["--workflows", "v1", "v2", "v3", "v4"],
        ["--workflows", "v4", "--persona", "Анна"],
    ]:
        monkeypatch.setattr(sys, "argv", argv + args)
        runpy.run_module("app.eval.competition", run_name="__main__")
        assert "Анна" in out.read_text()
        data = json.loads((out.parent / "raw.json").read_text())
        assert data["results"]["v4"][PERSONAS[0].name]["clarity_doc"]


@pytest.mark.parametrize("live,status", [(True, 1), (False, 0), (True, 0)])
def test_pre_push_isolation(monkeypatch, live, status):
    monkeypatch.delitem(sys.modules, "scripts.pre_push", raising=False)
    monkeypatch.setenv("BIZWARE_RUN_LIVE_TESTS", "1")
    monkeypatch.setattr(sys, "argv", ["pre_push"] + (["--live"] if live else []))
    with patch("subprocess.run", return_value=NS(returncode=status)) as runner:
        with pytest.raises(SystemExit) as ex:
            runpy.run_module("scripts.pre_push", run_name="__main__")
    assert ex.value.code == status
    assert "BIZWARE_RUN_LIVE_TESTS" not in runner.call_args_list[0].kwargs["env"]
    assert runner.call_count == 1 + int(live and not status)
    if runner.call_count == 2:
        assert runner.call_args.kwargs["env"]["BIZWARE_RUN_LIVE_TESTS"] == "1"


def test_drive_client():
    with (
        patch.object(drive_sync.service_account.Credentials, "from_service_account_file") as creds,
        patch.object(drive_sync, "build") as build,
    ):
        assert drive_sync.get_drive_service("fake") is build.return_value
    assert build.call_args.kwargs["credentials"] is creds.return_value
