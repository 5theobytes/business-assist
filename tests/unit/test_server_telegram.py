"""Telegram transport and callback contracts exercised entirely in-process."""

import json
import logging
from unittest.mock import Mock, call

import httpx
import pytest
from anthropic import RateLimitError
from google.cloud import speech

from app import agent
from app import telegram_bot as bot
from app.state import Phase
from app.workflows import WorkflowSession


@pytest.fixture
def transport(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test")
    handler = Mock()
    monkeypatch.setattr(
        bot, "_client_factory", lambda: httpx.Client(transport=httpx.MockTransport(handler))
    )
    return handler


def test_voice_fetches_metadata_then_file_and_transcribes_best_alternatives(transport, monkeypatch):
    transport.side_effect = [
        httpx.Response(200, json={"result": {"file_path": "voice/memo.ogg"}}),
        httpx.Response(200, content=b"audio"),
    ]
    client = Mock()
    monkeypatch.setattr(speech, "SpeechClient", lambda: client)
    client.recognize.return_value = speech.RecognizeResponse(
        results=[
            {"alternatives": [{"transcript": "Мой"}, {"transcript": "Твой"}]},
            {"alternatives": []},
            {"alternatives": [{"transcript": "бизнес"}]},
        ]
    )
    result = bot._extract_user_text({"voice": {"file_id": "memo"}})
    assert result == ("Мой бизнес", True)
    assert [c.args[0].url.path for c in transport.call_args_list] == [
        "/bottest/getFile",
        "/file/bottest/voice/memo.ogg",
    ]
    assert transport.call_args_list[0].args[0].url.params["file_id"] == "memo"
    request = client.recognize.call_args.kwargs
    assert request["audio"].content == b"audio"
    config = request["config"]
    assert config.encoding == speech.RecognitionConfig.AudioEncoding.OGG_OPUS
    assert config.language_code == "ru-RU"
    assert config.sample_rate_hertz == 48000
    assert config.enable_automatic_punctuation


def test_bad_transport_responses_do_not_crash_conversation(transport, caplog):
    transport.side_effect = [httpx.Response(200, text="not json"), httpx.ReadTimeout("slow")]
    assert bot.send_message(7, "hey") is None
    with caplog.at_level(logging.INFO, logger="telegram_bot"):
        bot.answer_callback_query("tap")
    assert "answerCallbackQuery failed" in caplog.text


def test_webhook_omits_unset_optional_secret(transport):
    transport.return_value = httpx.Response(200, json={"ok": True})
    url = "https://example.invalid/telegram/webhook"
    assert bot.set_webhook(url) == {"ok": True}
    request = transport.call_args.args[0]
    assert request.url.path.endswith("/setWebhook")
    assert json.loads(request.content) == {"url": url}


@pytest.fixture
def chat(monkeypatch):
    session = WorkflowSession("s", "v4")
    session.state.conversation.phase = Phase.POINT_A
    monkeypatch.setattr(agent, "get_session_by_telegram_chat", Mock(return_value=session))
    monkeypatch.setattr(agent, "reply", Mock(return_value="Готово"))
    monkeypatch.setattr(bot, "send_chat_action", Mock())
    monkeypatch.setattr(bot, "send_message", Mock(return_value=72))
    monkeypatch.setattr(bot, "edit_message_text", Mock(return_value=True))
    monkeypatch.setattr(bot, "delete_message", Mock())
    monkeypatch.setattr(bot, "answer_callback_query", Mock())
    return session


def _tap(data):
    bot.handle_update(
        {
            "callback_query": {
                "id": "cb",
                "data": data,
                "message": {"chat": {"id": 7}},
                "from": {"username": "anna"},
            }
        }
    )


def test_callback_missing_chat_or_callback_id(chat):
    bot.handle_update({"callback_query": {"data": "confirm_spec"}})
    bot.answer_callback_query.assert_not_called()
    agent.get_session_by_telegram_chat.assert_not_called()
    bot.send_message.assert_not_called()


@pytest.mark.parametrize("data", ["confirm_checkpoint", "analysis_pick:2"])
def test_expired_callback_acknowledged_before_restart_prompt(chat, data):
    agent.get_session_by_telegram_chat.return_value = None
    _tap(data)
    bot.answer_callback_query.assert_called_once_with("cb")
    assert "/start" in bot.send_message.call_args.args[1]
    agent.reply.assert_not_called()


@pytest.mark.parametrize("data", ["confirm_spec", "analysis_pick:1"])
def test_callback_failure_sends_retry_and_never_deletes_edited_placeholder(chat, data):
    agent.reply.side_effect = RuntimeError("offline")
    _tap(data)
    bot.answer_callback_query.assert_called_once_with("cb")
    bot.edit_message_text.assert_called_once()
    bot.delete_message.assert_not_called()
    assert "через минуту" in bot.send_message.call_args.args[1]


def test_option_pick_translates_to_user_text_and_edits_placeholder(chat):
    _tap("analysis_pick:3")
    agent.reply.assert_called_once_with(
        chat,
        "выбираю вариант 3",
        telegram_chat_id=7,
        telegram_username="anna",
        from_voice=False,
    )
    bot.send_message.assert_called_once_with(7, bot.TYPING_PLACEHOLDER_TEXT)
    bot.edit_message_text.assert_called_once_with(7, 72, "Готово", reply_markup=None)
    bot.delete_message.assert_not_called()


def test_platform_rate_limit_when_no_placeholder_was_sent(chat):
    chat.state.conversation.phase = Phase.SCREENING
    response = httpx.Response(429, request=httpx.Request("POST", "https://provider.invalid"))
    agent.reply.side_effect = RateLimitError("busy", response=response, body=None)
    bot.handle_update({"message": {"chat": {"id": 7}, "text": "Анна"}})
    bot.edit_message_text.assert_not_called()
    bot.send_message.assert_called_once()
    assert "слишком много запросов" in bot.send_message.call_args.args[1]


def test_double_failure_is_logged_when_crash_notification_also_fails(chat, caplog):
    agent.get_session_by_telegram_chat.side_effect = OSError("offline")
    bot.send_message.side_effect = httpx.ConnectError("unreachable")
    bot.handle_update({"message": {"chat": {"id": 7}, "text": "Hi"}})
    assert "failed to notify user about crash" in caplog.text


def test_analysis_keyboard_is_removed_between_offers_and_replaced_at_checkpoint(chat):
    chat.state.conversation.phase = Phase.ANALYSIS
    chat.state.solution.offered_options = [{"shape": "Бот"}]
    chat.append("assistant", "Выбор", meta={"kind": "analysis_options_reemit"})
    keyboard = bot._determine_reply_keyboard(chat)
    assert keyboard["inline_keyboard"][0][0]["callback_data"] == "analysis_pick:1"
    chat.append("assistant", "Уточнение", meta={"kind": "gap_fill"})
    assert bot._determine_reply_keyboard(chat) is None
    chat.append("assistant", "Подтвердите", meta={"kind": "clarity_checkpoint"})
    assert bot._determine_reply_keyboard(chat) == bot.CHECKPOINT_CONFIRM_KEYBOARD


def test_completed_chat_edits_reply_and_sends_only_available_documents_in_order(chat):
    def finish(session, message, **kwargs):
        session.state.conversation.phase = Phase.DONE
        session.business_spec = "Бриф"
        session.dev_spec = "Техплан"
        return "Готово"

    agent.reply.side_effect = finish
    bot.handle_update({"message": {"chat": {"id": 7}, "text": "Подтверждаю"}})
    bot.edit_message_text.assert_called_once_with(7, 72, "Готово", reply_markup=None)
    assert bot.send_message.call_args_list == [
        call(7, bot.TYPING_PLACEHOLDER_TEXT),
        call(7, "📄 **Бриф для разработчика** (Документ 2 из 3)\n\nБриф"),
        call(7, "🔧 **Техническая спецификация** (Документ 3 из 3)\n\nТехплан"),
    ]
