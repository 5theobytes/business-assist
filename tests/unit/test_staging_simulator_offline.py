"""Run the staging harness against an in-process HTTP transport and scripted replies."""

import asyncio
import json
import random
import runpy
import sys
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app import llm
from scripts import live_load_test as load, llm_personas as actors, pre_push


def test_offline_pre_push_dispatch(monkeypatch):
    monkeypatch.setattr(pre_push, "run_pytest", Mock(return_value=0))
    monkeypatch.setattr(sys, "argv", ["pre_push"])
    assert pre_push.main() == 0
    pre_push.run_pytest.assert_called_once_with(["tests/unit"], live=False)


@pytest.mark.parametrize("text", ["", "not JSON", "bad {a}", "```"])
def test_qa_malformed_responses_logged(text):
    assert actors._parse_qa_json(text)["_parse_error"]


def test_qa_formats_and_regeneration():
    assert actors._parse_qa_json('prefix {"ok":true} end') == {"ok": True}
    assert actors._parse_qa_json('```json\n{"ok":true}\n```') == {"ok": True}
    assert actors.archetype_for("дмитрий из школы") == "confident_techie"
    assert actors.archetype_for("other") == "vague"
    answers = iter(
        ['"Hello"', '{"ok":false,"correction_note":"Russian"}', "«Ответ»", '{"ok":true}']
    )
    model = llm.MockLLM(lambda *a: next(answers))
    actor = actors.LLMPersonaSession("persona", "brief", "company", model)
    reply, notes = actor.respond("Вопрос")
    assert reply == "Ответ" and notes[0]["regenerated"]
    assert "Russian" in model.calls[2]["system"]
    model.responder = lambda *a: '{"ok":false}'
    assert actor.respond("Вопрос")[1][-1]["warning"] == "qa_exhausted"
    model.responder = lambda *a: ""
    text, notes = actor.respond("Вопрос", run_qa=False)
    assert text and notes[0]["qa_verdict"]["skipped"]


def test_local_retry_limits(monkeypatch):
    client = NS(
        post=AsyncMock(
            side_effect=[
                httpx.Response(429),
                httpx.Response(502),
                httpx.Response(503),
                httpx.Response(504, text="gateway"),
                httpx.ConnectError("offline"),
            ]
        )
    )
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    send = lambda: asyncio.run(load._post_with_retry(client, "/local", {}))
    assert send() == (504, None, "gateway")
    assert [c.args[0] for c in sleep.call_args_list] == [65, 8, 16]
    assert "network:" in send()[2]


@pytest.mark.parametrize("case", ["intake", "missing", "chat", "incomplete", "done"])
def test_record_failure_and_success_paths(case, tmp_path):
    def handler(req):
        if req.url.path == "/api/intake":
            return httpx.Response(400 if case == "intake" else 200, json={"session_id": "session"})
        assert req.url.path == "/api/chat"
        text = "a long test response in English that triggers the language warning"
        return httpx.Response(
            400 if case == "chat" else 200, json={"reply": text, "done": case == "done"}
        )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await load.run_one_session(
                client=client,
                base_url="http://offline.invalid",
                persona=load.ALL_PERSONAS[0],
                index=1,
                max_turns=3,
                qa_strictness="lenient",
                persona_llm=None if case == "missing" else llm.MockLLM(lambda *a: "ответ"),
            )

    r = asyncio.run(run())
    assert bool(r.error) == (case in {"intake", "missing", "chat"})
    assert r.done == (case == "done")
    if case == "incomplete":
        assert "уточните" in r.turns[-2].content
    load.write_outputs([r], tmp_path)
    assert list(tmp_path.glob("*.json"))
    assert ("success: 1" in load._format_summary([r])) == r.done


def test_select_load_cases(monkeypatch):
    assert not load._has_significant_latin("")
    pick = lambda name: load._select_personas(NS(case=name, sessions=1, all_cases=False))
    assert len(pick("") + pick("Анна") + pick("технар")) == 3
    for case in ["missing", "скептик"]:
        monkeypatch.setattr(load, "ALL_PERSONAS", [])
        with pytest.raises(SystemExit) as err:
            pick(case)
        assert err.value.code == 2
    monkeypatch.undo()
    with pytest.raises(SystemExit):
        pick("no matching subject")


@pytest.mark.parametrize("no_dotenv", [True, False])
def test_staging_cli_without_external_io(monkeypatch, tmp_path, no_dotenv):
    monkeypatch.chdir(tmp_path)
    if no_dotenv:
        monkeypatch.setitem(sys.modules, "dotenv", None)
    original = httpx.AsyncClient

    def handler(req):
        if req.url.path == "/api/intake":
            return httpx.Response(200, json={"session_id": "local"})
        return httpx.Response(200, json={"reply": "Готово", "done": True})

    monkeypatch.setattr(
        httpx, "AsyncClient", lambda: original(transport=httpx.MockTransport(handler))
    )
    monkeypatch.setattr(llm, "get_default_llm", lambda: llm.MockLLM(lambda *a: "ok"))
    monkeypatch.setattr(random, "seed", Mock())
    monkeypatch.setattr(
        sys,
        "argv",
        ["load", "--base-url", "https://offline.invalid", "--confirm-write"]
        + (["--all-cases", "--seed", "3"] if no_dotenv else []),
    )
    runpy.run_path(load.__file__, run_name="__main__")
    assert json.loads(next(tmp_path.rglob("local.json")).read_text())["done"]
