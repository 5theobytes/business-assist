"""Check the persistence contract at the Google SDK boundary, without network access."""

import json
from unittest.mock import Mock

import pytest
from google.cloud import firestore

from app import bootstrap
from app.session_store import FirestoreStore, get_default_store
from app.state import Phase
from app.workflows import WorkflowSession


def test_optional_key_id_is_included_in_temporary_credentials(monkeypatch, tmp_path):
    monkeypatch.setattr(bootstrap, "_MATERIALISED", None)
    monkeypatch.setattr(bootstrap.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "")
    monkeypatch.setenv("GCP_PROJECT_ID", "test")
    monkeypatch.setenv("GCP_CLIENT_EMAIL", "test@example.org")
    monkeypatch.setenv("GCP_PRIVATE_KEY", "dummy")
    monkeypatch.setenv("GCP_PRIVATE_KEY_ID", "key-2")
    path = bootstrap.materialise_gcp_credentials()
    assert path.parent == tmp_path
    assert json.loads(path.read_text())["private_key_id"] == "key-2"


@pytest.fixture
def db(monkeypatch):
    client = Mock(spec=firestore.Client)
    monkeypatch.setattr(firestore, "Client", client)
    monkeypatch.setenv("SESSION_STORE", "firestore")
    monkeypatch.setenv("FIRESTORE_COLLECTION", "conversations")
    monkeypatch.setenv("FIRESTORE_DATABASE", "offline")
    store = get_default_store()
    assert isinstance(store, FirestoreStore)
    client.assert_called_once_with(database="offline")
    return store, client.return_value.collection.return_value


def test_firestore_save_and_reload_with_partial_documents(db):
    store, collection = db
    session = WorkflowSession("case", "v4")
    session.state.conversation.phase = Phase.SPEC_REVIEW
    session.state.point_a.team_size = 3
    session.begin_specs(session.state.model_dump(mode="json"))
    session.clarity_doc = "Overview"
    session.business_spec = "Business"
    session.append("assistant", "Ready?")
    store.save(session, telegram_chat_id=17)
    store.client.collection.assert_called_once_with("conversations")
    collection.document.assert_called_once_with("case")
    doc = collection.document.return_value
    payload = doc.set.call_args.args[0]
    assert doc.set.call_args.kwargs == {"merge": True}
    assert payload["telegram_chat_id"] == 17
    assert payload["updated_at"] is firestore.SERVER_TIMESTAMP
    assert payload["state"]["conversation"]["phase"] == "spec_review"
    assert "classifications" not in payload
    doc.get.return_value.exists = True
    doc.get.return_value.to_dict.return_value = payload
    restored = store.load(session.id)
    assert restored == session
    assert restored.state is not session.state
    doc.get.return_value.exists = False
    assert store.load("missing") is None
    collection.document.assert_called_with("missing")


def test_firestore_appends_classification_with_atomic_array_union(db):
    store, collection = db
    store.append_classification("s", turn=2, kind="answer", text="42", rationale="count")
    collection.document.assert_called_once_with("s")
    write = collection.document.return_value.set
    payload = write.call_args.args[0]
    assert write.call_args.kwargs == {"merge": True}
    assert payload["updated_at"] is firestore.SERVER_TIMESTAMP
    assert isinstance(payload["classifications"], firestore.ArrayUnion)
    assert payload["classifications"].values == [
        {"turn": 2, "type": "answer", "text": "42", "rationale": "count"}
    ]


@pytest.mark.parametrize(
    "candidates,expected",
    [
        ([], None),
        ([("old", 10), ("new", 20), ("legacy", None)], "new"),
        ([("z", None), ("a", None)], "a"),
    ],
)
def test_chat_lookup_prefers_latest_then_uses_deterministic_legacy_order(db, candidates, expected):
    store, collection = db
    docs = []
    for sid, timestamp in candidates:
        doc = Mock(id=sid)
        doc.to_dict.return_value = {"updated_at": timestamp, "business_spec": f"brief-{sid}"}
        docs.append(doc)
    collection.where.return_value.stream.return_value = iter(docs)
    session = store.find_by_telegram_chat(123)
    predicate = collection.where.call_args.kwargs["filter"]
    assert isinstance(predicate, firestore.FieldFilter)
    assert (predicate.field_path, predicate.op_string, predicate.value) == (
        "telegram_chat_id",
        "==",
        123,
    )
    if expected is None:
        assert session is None
    else:
        assert session.id == expected
        assert session.business_spec == f"brief-{expected}"
