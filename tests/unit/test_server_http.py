"""Exercise HTTP responses in-process, with external services unplugged."""

from unittest.mock import Mock

import httpx
import pytest
from anthropic import RateLimitError
from fastapi.testclient import TestClient

from app import agent, main, rate_limit, sheets_sync_runtime
from app.session_store import InMemoryStore
from app.state import Phase
from app.workflows import WorkflowSession


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(rate_limit, "rate_limiter", rate_limit._IPBuckets())
    monkeypatch.setattr(agent, "_store", InMemoryStore())
    monkeypatch.setattr(agent, "_warm_cache", {})
    monkeypatch.setattr(agent, "is_configured", lambda: True)
    return TestClient(main.app)


@pytest.fixture
def session(client):
    session = WorkflowSession(id="abc", workflow_name="v2")
    agent._warm_cache[session.id] = session
    return session


@pytest.mark.parametrize("error", [None, RuntimeError("scheduler unavailable")])
def test_startup_sync_does_not_block_health(monkeypatch, caplog, error):
    scheduler = Mock(side_effect=error)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.setattr(sheets_sync_runtime, "is_enabled", lambda: True)
    monkeypatch.setattr(sheets_sync_runtime, "schedule_sync", scheduler)
    with TestClient(main.app) as web:
        assert web.get("/health").json()["ok"]
    scheduler.assert_called_once_with(debounce_seconds=5)
    assert ("startup sheets sync trigger failed" in caplog.text) == bool(error)


def test_admin_sync_rejects_unauthorized_requests_before_calling_sync(client, monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    sync = Mock(return_value={"synced": 2})
    monkeypatch.setattr(sheets_sync_runtime, "run_sync_inline", sync)
    path = "/telegram/admin/sync"
    assert client.post(path).status_code == 401
    assert client.post(path, headers={"X-Admin-Token": "wrong"}).status_code == 401
    sync.assert_not_called()
    response = client.post(path, headers={"X-Admin-Token": "test-admin"})
    assert response.status_code == 200
    assert response.json() == {"synced": 2}
    sync.assert_called_once_with()


def test_unconfigured_server_shows_fallback_and_refuses_new_messages(client, monkeypatch):
    monkeypatch.setattr(agent, "is_configured", lambda: False)
    headers = {"Accept-Language": "de, ,ru;q=oops,en-GB;foo=bar;q=0.2"}
    start = client.post("/api/session", headers=headers)
    assert start.status_code == 200
    assert start.json()["language"] == "en"
    assert start.json()["session_id"] == "unconfigured"
    assert start.json()["greeting"] == main.GREETING_FALLBACK["en"]
    intake = dict(
        name="A",
        email="a@example.org",
        age_range="<25",
        gender="not_specified",
        sector="goods",
        time_eater="sales",
    )
    assert client.post("/api/intake", json=intake).status_code == 503
    chat = {"session_id": "unconfigured", "message": "Hello"}
    assert client.post("/api/chat", json=chat).status_code == 503


def test_missing_session_returns_404_for_both_read_and_write(client):
    assert client.get("/api/session/unknown").status_code == 404
    result = client.post("/api/chat", json={"session_id": "unknown", "message": "Hello"})
    assert result.status_code == 404
    assert result.json()["detail"] == "Session not found"


@pytest.mark.parametrize("limited,lang", [(True, "en"), (False, "ru")])
def test_chat_failures_are_localized_and_retryable(client, session, monkeypatch, limited, lang):
    session.state.conversation.language = lang
    response = httpx.Response(429, request=httpx.Request("POST", "https://model.invalid/"))
    error = (
        RateLimitError("quota", response=response, body=None)
        if limited
        else RuntimeError("internal detail")
    )
    reply = Mock(side_effect=[error, "OK"])
    monkeypatch.setattr(agent, "reply", reply)
    payload = {"session_id": session.id, "message": "hi", "comment": "feedback"}
    result = client.post("/api/chat", json=payload)
    assert result.status_code == 200
    expected = main.FRIENDLY_RATE_LIMIT if limited else main.FRIENDLY_GENERIC
    assert result.json()["reply"] == expected[lang]
    assert not result.json()["done"]
    reply.assert_called_once_with(session, "hi", external_comment="feedback")
    assert client.post("/api/chat", json=payload).json()["reply"] == "OK"


@pytest.mark.parametrize("kind", ["analysis_options", "analysis_options_reemit", "gap_fill"])
def test_only_fresh_analysis_options_appear_on_chat_buttons(client, session, monkeypatch, kind):
    session.state.conversation.phase = Phase.ANALYSIS
    session.state.solution.offered_options = [{"shape": " Бот "}, {}, {"shape": "CRM"}, {}]
    session.append("assistant", "Выбор", meta={"kind": kind, "phase": "analysis"})
    monkeypatch.setattr(agent, "reply", lambda *args, **kwargs: "Выбор")
    result = client.post("/api/chat", json={"session_id": session.id, "message": "варианты"})
    assert result.status_code == 200
    assert result.json()["phase_marker"] == "analysis"
    expected = [
        {"index": 1, "shape": "Бот"},
        {"index": 2, "shape": "вариант 2"},
        {"index": 3, "shape": "CRM"},
    ]
    assert result.json()["analysis_options"] == ([] if kind == "gap_fill" else expected)


def test_reload_ignores_user_metadata_and_hides_unfinished_documents(client, session):
    session.state.conversation.phase = Phase.POINT_A
    session.business_spec = "draft"
    session.append("user", "Hi", meta={"suggested_options": ["private"]})
    path = f"/api/session/{session.id}"
    initial = client.get(path).json()
    assert initial["last_suggested_options"] == []
    assert initial["phase_marker"] == "point_a"
    assert initial["business_spec"] is None
    session.append("assistant", "Choose", meta={"suggested_options": ["A", "B"]})
    session.append("user", "A")
    updated = client.get(path).json()
    assert updated["last_suggested_options"] == ["A", "B"]
    assert all(set(m) == {"role", "content"} for m in updated["transcript"])


@pytest.mark.parametrize("page", ["chat", "journey", "intake"])
def test_pages_serve_the_corresponding_html(client, page):
    response = client.get(f"/{page}")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert response.content == (main.STATIC_DIR / f"{page}.html").read_bytes()
