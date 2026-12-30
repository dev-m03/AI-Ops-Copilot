"""Tests for POST /incidents/{incident_id}/confirm and services/memory_service.py."""
import os

os.environ.setdefault("SUPABASE_URL", "https://fake.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "fake-service-key")

from unittest.mock import MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import routes.incidents as incidents_module
import services.memory_service as memory_module
from db.auth import get_current_user
from routes.incidents import router

_app = FastAPI()
_app.include_router(router)
_client = TestClient(_app, raise_server_exceptions=False)

USER_A = "user-A-uuid"
USER_B = "user-B-uuid"

INCIDENT = {
    "id": "incident-001",
    "project_id": "project-A",
    "service": "auth-service",
    "summary": "Database connection timeout",
    "severity": "high",
}

PROJECT_A = {"id": "project-A"}


def _chain(data):
    m = MagicMock()
    m.select.return_value = m
    m.eq.return_value = m
    m.order.return_value = m
    m.limit.return_value = m
    m.single.return_value = m
    m.insert.return_value = m
    m.execute.return_value = MagicMock(data=data)
    return m


def _make_supabase_mock(*table_results):
    root = MagicMock()
    root.table.side_effect = [_chain(d) for d in table_results]
    return root


def test_confirm_uses_latest_valid_analysis():
    """Owner confirms incident without override → stores latest non-fallback analysis."""
    analysis = [{"root_cause": "DB pool exhausted", "confidence": 0.9, "needs_human": False}]
    _app.dependency_overrides[get_current_user] = lambda: USER_A
    try:
        with (
            patch.object(
                incidents_module, "supabase", _make_supabase_mock(INCIDENT, PROJECT_A, analysis)
            ),
            patch.object(incidents_module, "store_memory") as mock_store,
        ):
            res = _client.post(
                f"/incidents/{INCIDENT['id']}/confirm",
                headers={"Authorization": "Bearer fake"},
            )
    finally:
        _app.dependency_overrides.clear()

    assert res.status_code == 200
    data = res.json()
    assert data["confirmed"] is True
    assert data["root_cause"] == "DB pool exhausted"
    assert "Service: auth-service" in data["content"]
    mock_store.assert_called_once()
    assert mock_store.call_args.kwargs["project_id"] == "project-A"
    assert mock_store.call_args.kwargs["incident_id"] == INCIDENT["id"]
    assert mock_store.call_args.kwargs["embedding"] is None


def test_confirm_with_human_override_and_embedding():
    """Owner supplies root_cause, notes, and embedding → skips analysis lookup."""
    _app.dependency_overrides[get_current_user] = lambda: USER_A
    try:
        with (
            patch.object(incidents_module, "supabase", _make_supabase_mock(INCIDENT, PROJECT_A)),
            patch.object(incidents_module, "store_memory") as mock_store,
        ):
            res = _client.post(
                f"/incidents/{INCIDENT['id']}/confirm",
                headers={"Authorization": "Bearer fake"},
                json={
                    "root_cause": "Misconfigured connection limit",
                    "notes": "Verified via pg_stat_activity",
                    "embedding": [0.1, 0.2, 0.3],
                },
            )
    finally:
        _app.dependency_overrides.clear()

    assert res.status_code == 200
    data = res.json()
    assert data["root_cause"] == "Misconfigured connection limit"
    assert "Notes: Verified via pg_stat_activity" in data["content"]
    mock_store.assert_called_once()
    assert mock_store.call_args.kwargs["embedding"] == [0.1, 0.2, 0.3]


def test_confirm_non_owner_returns_404_and_does_not_store():
    """User B cannot confirm User A's incident → 404 (not 403), nothing stored."""
    _app.dependency_overrides[get_current_user] = lambda: USER_B
    try:
        with (
            patch.object(incidents_module, "supabase", _make_supabase_mock(INCIDENT, None)),
            patch.object(incidents_module, "store_memory") as mock_store,
        ):
            res = _client.post(
                f"/incidents/{INCIDENT['id']}/confirm",
                headers={"Authorization": "Bearer fake"},
            )
    finally:
        _app.dependency_overrides.clear()

    assert res.status_code == 404
    mock_store.assert_not_called()


def test_confirm_nonexistent_incident_returns_404():
    """Nonexistent incident → 404, nothing stored."""
    _app.dependency_overrides[get_current_user] = lambda: USER_A
    try:
        with (
            patch.object(incidents_module, "supabase", _make_supabase_mock(None)),
            patch.object(incidents_module, "store_memory") as mock_store,
        ):
            res = _client.post(
                "/incidents/missing/confirm",
                headers={"Authorization": "Bearer fake"},
            )
    finally:
        _app.dependency_overrides.clear()

    assert res.status_code == 404
    mock_store.assert_not_called()


def test_confirm_rejects_missing_analysis_without_override():
    """No analysis exists and no explicit root_cause → 400, nothing stored."""
    _app.dependency_overrides[get_current_user] = lambda: USER_A
    try:
        with (
            patch.object(incidents_module, "supabase", _make_supabase_mock(INCIDENT, PROJECT_A, [])),
            patch.object(incidents_module, "store_memory") as mock_store,
        ):
            res = _client.post(
                f"/incidents/{INCIDENT['id']}/confirm",
                headers={"Authorization": "Bearer fake"},
            )
    finally:
        _app.dependency_overrides.clear()

    assert res.status_code == 400
    mock_store.assert_not_called()


def test_confirm_rejects_fallback_analysis_without_override():
    """Fallback analysis (confidence 0.0 / needs_human=True) cannot be blindly stored."""
    fallback = [
        {
            "root_cause": "Unable to determine root cause reliably",
            "confidence": 0.0,
            "needs_human": True,
        }
    ]
    _app.dependency_overrides[get_current_user] = lambda: USER_A
    try:
        with (
            patch.object(
                incidents_module, "supabase", _make_supabase_mock(INCIDENT, PROJECT_A, fallback)
            ),
            patch.object(incidents_module, "store_memory") as mock_store,
        ):
            res = _client.post(
                f"/incidents/{INCIDENT['id']}/confirm",
                headers={"Authorization": "Bearer fake"},
            )
    finally:
        _app.dependency_overrides.clear()

    assert res.status_code == 400
    mock_store.assert_not_called()


def test_confirm_returns_500_when_store_memory_fails():
    """Storage failure returns generic 500."""
    _app.dependency_overrides[get_current_user] = lambda: USER_A
    try:
        with (
            patch.object(incidents_module, "supabase", _make_supabase_mock(INCIDENT, PROJECT_A)),
            patch.object(
                incidents_module, "store_memory", side_effect=RuntimeError("db down")
            ),
        ):
            res = _client.post(
                f"/incidents/{INCIDENT['id']}/confirm",
                headers={"Authorization": "Bearer fake"},
                json={"root_cause": "Known issue"},
            )
    finally:
        _app.dependency_overrides.clear()

    assert res.status_code == 500
    assert res.json()["detail"] == "Failed to store confirmed incident memory"


def test_store_memory_omits_embedding_when_none():
    """store_memory inserts into incident_memory cleanly with or without embedding."""
    table_mock = _chain([{"id": "mem-1"}])
    sb_mock = MagicMock()
    sb_mock.table.return_value = table_mock

    with patch.object(memory_module, "supabase", sb_mock):
        memory_module.store_memory("proj-1", "inc-1", "confirmed text")

    sb_mock.table.assert_called_once_with("incident_memory")
    inserted = table_mock.insert.call_args.args[0]
    assert inserted == {
        "project_id": "proj-1",
        "incident_id": "inc-1",
        "content": "confirmed text",
    }

    sb_mock.reset_mock()
    table_mock.reset_mock()
    with patch.object(memory_module, "supabase", sb_mock):
        memory_module.store_memory("proj-1", "inc-1", "confirmed text", embedding=[0.5, 0.25])

    inserted_with_emb = table_mock.insert.call_args.args[0]
    assert inserted_with_emb["embedding"] == [0.5, 0.25]
