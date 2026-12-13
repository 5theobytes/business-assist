"""Test the Sheets export, including the CLI, without remote credentials or requests."""

import runpy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from scripts import sync_to_sheets as sync


@pytest.mark.parametrize("access, expected", [(True, "да"), (False, "нет")])
def test_summary_translates_booleans_legacy_channels_and_offsets(access, expected):
    row = sync.summary_row(
        "old",
        {
            "updated_at": "2025-03-02T00:30:00+03:00",
            "state": {
                "point_a": {"channels": "Telegram"},
                "resources": {"has_llm_key": access},
                "conversation": {"phase": "done", "started_at": "2025-03-01T19:23:00Z"},
            },
        },
    )
    summary = dict(zip(sync.SUMMARY_HEADERS, row, strict=True))
    assert summary["есть подписка ИИ"] == expected
    assert summary["каналы"] == "Telegram"
    assert summary["last_update"] == summary["ended_at"] == "2025-03-01 21:30"
    assert summary["duration"] == "2ч 07м"


@pytest.mark.parametrize("raw, display", [("bad date", "bad date"), (42, "42"), ("", "")])
def test_unknown_dates_have_no_effect_on_time_metrics(raw, display):
    assert sync._ts(raw) == display
    assert sync._to_dt(raw) is None
    docs = [("old", {"updated_at": raw})]
    assert sync.build_daily_rows(docs) == [sync.DAILY_HEADERS]
    metrics = dict(sync.build_analytics_rows(docs))
    assert metrics["sessions_in_phase_unknown"] == "1"
    assert metrics["completed_sessions"] == metrics["last_7d_new_sessions"] == "0"


def test_inverted_dates_do_not_produce_negative_durations():
    start = datetime(2025, 1, 1, tzinfo=timezone.utc)
    assert sync._format_duration(start, start - timedelta(seconds=1)) == ""


@pytest.mark.parametrize("screened", [True, False])
def test_dialogs_attach_first_rationale_and_comments_to_the_correct_turn(screened):
    transcript = [{"role": "assistant", "content": "Вступление"}]
    questions = ["Имя?", "Возраст?", "Сфера?", "Опыт?"] if screened else []
    for question in [*questions, "Задача?"]:
        transcript.extend(
            [
                {"role": "assistant", "content": question},
                {"role": "user", "content": "Ответ"},
            ]
        )
    data = {
        "state": {"conversation": {"screening_step": 4 if screened else 0}},
        "transcript": transcript,
        "classifications": [
            {"turn": 1, "type": "answer", "rationale": "screening: name"},
            {"turn": 2, "type": "answer", "rationale": "screening: age"},
            {"turn": 1, "type": "answer", "rationale": "discovery"},
            {"turn": 1, "type": "answer", "rationale": "duplicate"},
            {"turn": 1, "type": "comment", "text": "one"},
            {"turn": 1, "type": "comment", "text": "two"},
            {"turn": 2, "type": "comment", "text": "later"},
        ],
    }
    incomplete, _ = sync.format_qac_split([("case", data)])
    header, *rows = incomplete.rows
    assert len(rows) == len(questions) + 1
    last = dict(zip(header, rows[-1], strict=True))
    assert last["question"] == "Задача?"
    assert last["classifier_rationale"] == "discovery"
    assert last["comment"] == "one\ntwo"
    if screened:
        first = dict(zip(header, rows[0], strict=True))
        assert first["classifier_rationale"] == "screening: name"
        assert first["comment"] == ""


def test_funnel_empty_and_legacy_phases_do_not_divide_by_zero():
    assert sync.build_funnel_rows([]) == [sync.FUNNEL_HEADERS]
    rows = sync.build_funnel_rows([("old", {"state": {"conversation": {"phase": "legacy"}}})])
    assert rows[1][1:] == ["1", "—", "100.0%"]
    assert rows[-1][1:] == ["0", "—", "0.0%"]


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [[], ["id", "status"]],
        [["session_id", "email"], ["id", ""]],
        [["session_id", "статус"]],
    ],
)
def test_status_lookup_requires_a_status_header_and_data(rows):
    sheet = Mock()
    sheet.worksheet.return_value.get_all_values.return_value = rows
    assert sync._read_existing_leads_statuses(sheet) == {}


@pytest.mark.parametrize("missing_tab", [True, False])
def test_status_lookup_handles_missing_or_unreadable_sheet(missing_tab):
    sheet = Mock()
    if missing_tab:
        sheet.worksheet.side_effect = LookupError()
    else:
        sheet.worksheet.return_value.get_all_values.side_effect = TimeoutError()
    assert sync._read_existing_leads_statuses(sheet) == {}


def test_wide_separator_range_uses_multiple_letters():
    ws = Mock()
    sync.apply_gray_separators(ws, [7, 16], 28)
    (formats,) = ws.batch_format.call_args.args
    assert [fmt["range"] for fmt in formats] == ["A7:AB7", "A16:AB16"]


def test_format_error_logs_warning_without_blocking_cleanup(caplog):
    sheet = Mock()
    ws = sheet.worksheet.return_value
    ws.format.side_effect = TimeoutError("retry")
    assert sync.write_sheet(sheet, "Data", [["one", "two"]]) is ws
    ws.update.assert_called_once_with(values=[["one", "two"]], range_name="A1")
    ws.batch_clear.assert_called_once_with(["A2:B5000"])
    assert "formatting reset failed" in caplog.text and "Data" in caplog.text


def test_full_sheet_has_no_trailing_range_to_clear():
    sheet = Mock()
    rows = [[str(i)] for i in range(5000)]
    ws = sync.write_sheet(sheet, "Data", rows)
    ws.update.assert_called_once_with(values=rows, range_name="A1")
    ws.batch_clear.assert_not_called()


def test_failed_update_keeps_previous_sheet_intact():
    sheet = Mock()
    ws = sheet.worksheet.return_value
    ws.update.side_effect = TimeoutError("no write")
    with pytest.raises(TimeoutError, match="no write"):
        sync.write_sheet(sheet, "Data", [["new"]])
    ws.format.assert_not_called()
    ws.clear.assert_not_called()
    ws.batch_clear.assert_not_called()


@pytest.mark.parametrize("missing", [True, False])
def test_legacy_cleanup_is_optional(missing):
    sheet = Mock()
    if missing:
        sheet.worksheet.side_effect = LookupError()
    else:
        sheet.del_worksheet.side_effect = PermissionError()
    sync.maybe_drop_legacy_dialogs_sheet(sheet)
    sheet.worksheet.assert_called_once_with(sync.LEGACY_DIALOGS_SHEET)
    if missing:
        sheet.del_worksheet.assert_not_called()
    else:
        sheet.del_worksheet.assert_called_once_with(sheet.worksheet.return_value)


def test_unconfigured_background_job_skips_but_cli_exits(monkeypatch):
    monkeypatch.delenv("GOOGLE_SHEETS_ID", raising=False)
    monkeypatch.setattr(sync, "fetch_all_sessions", lambda: pytest.fail("unexpected read"))
    assert sync.run_full_sync() == {"sessions": 0, "sheet_url": None}
    with pytest.raises(SystemExit, match="GOOGLE_SHEETS_ID"):
        sync.main()


@pytest.mark.parametrize("cli", [False, True], ids=["background", "cli"])
def test_sync_reads_firestore_and_writes_all_tabs_preserving_manual_lead_status(
    monkeypatch,
    tmp_path,
    capsys,
    cli,
):
    # Stub both SDK entry points before invoking the command or importing it as __main__.
    firestore_client = Mock()
    authorize = Mock()
    monkeypatch.setattr("google.cloud.firestore.Client", firestore_client)
    monkeypatch.setattr("gspread.service_account_from_dict", authorize)
    credentials = tmp_path / "offline.json"
    credentials.write_text('{"offline": true}', encoding="utf-8")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(credentials))
    monkeypatch.setenv("GOOGLE_SHEETS_ID", "local-sheet")
    if cli:
        monkeypatch.setenv("FIRESTORE_DATABASE", "test-db")
        monkeypatch.setenv("FIRESTORE_COLLECTION", "test-sessions")
    else:
        monkeypatch.delenv("FIRESTORE_DATABASE", raising=False)
        monkeypatch.delenv("FIRESTORE_COLLECTION", raising=False)

    completed = {
        "state": {"conversation": {"phase": "done"}},
        "business_spec": "brief",
        "dev_spec": "technical",
    }
    db = firestore_client.return_value
    db.collection.return_value.stream.return_value = iter(
        [
            SimpleNamespace(id="done", to_dict=lambda: completed),
            SimpleNamespace(id="empty", to_dict=lambda: None),
        ]
    )
    titles = [
        sync.SUMMARY_SHEET,
        sync.INCOMPLETE_SHEET,
        sync.COMPLETED_SHEET,
        sync.SPECS_SHEET,
        sync.PROFILES_SHEET,
        sync.LEADS_SHEET,
        sync.FUNNEL_SHEET,
        sync.COMMENTS_SHEET,
        sync.DAILY_SHEET,
        sync.ANALYTICS_SHEET,
    ]
    tabs = {title: Mock() for title in [*titles, sync.LEGACY_DIALOGS_SHEET]}
    sheet = authorize.return_value.open_by_key.return_value
    sheet.worksheet.side_effect = tabs.__getitem__
    leads = tabs[sync.LEADS_SHEET]
    leads.get_all_values.return_value = [
        ["session_id", "статус", "email"],
        [],
        ["short"],
        ["", "ignored"],
        ["done", "связались", "offline"],
        ["other", "", "skip"],
    ]
    url = "https://docs.google.com/spreadsheets/d/local-sheet/edit"
    if cli:
        runpy.run_path(sync.__file__, run_name="__main__")
        output = capsys.readouterr().out
        assert "Прочитано из Firestore: 2" in output and url in output
    else:
        assert sync.run_full_sync() == {"sessions": 2, "sheet_url": url}
        assert not capsys.readouterr().out

    firestore_client.assert_called_once_with(database="test-db" if cli else "(default)")
    db.collection.assert_called_once_with("test-sessions" if cli else "sessions")
    authorize.assert_called_once_with({"offline": True})
    authorize.return_value.open_by_key.assert_called_once_with("local-sheet")
    for title in titles:
        tabs[title].update.assert_called_once()
        assert tabs[title].update.call_args.kwargs["range_name"] == "A1"
    assert leads.method_calls[0] == call.get_all_values()
    header, row = leads.update.call_args.kwargs["values"]
    lead = dict(zip(header, row, strict=True))
    assert lead["session_id"] == "done" and lead["статус"] == "связались"
    summary = tabs[sync.SUMMARY_SHEET].update.call_args.kwargs["values"]
    assert [row[0] for row in summary[1:]] == ["done", "empty"]
    specs = tabs[sync.SPECS_SHEET].update.call_args.kwargs["values"]
    assert specs[1][-2:] == ["brief", "technical"]
    sheet.del_worksheet.assert_called_once_with(tabs[sync.LEGACY_DIALOGS_SHEET])
