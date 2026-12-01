from __future__ import annotations

import hashlib
import hmac
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.db.models import BackgroundJob, Base, Repository, WebhookDelivery, WorkflowRun
from app.main import create_app
from app.services.object_storage import LogObjectStore, store_ci_log_cold_hot
from app.services.webhook_ingest import ingest_webhook_delivery


def _sign(body: bytes, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _make_client_and_session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_file = tmp_path / "webhook_test.db"
    engine = create_engine(f"sqlite:///{db_file.as_posix()}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    monkeypatch.setattr("app.api.routes.webhooks.SessionLocal", session_factory)
    monkeypatch.setattr("app.db.session.SessionLocal", session_factory)
    monkeypatch.setattr("app.db.session.engine", engine)
    monkeypatch.setattr("app.db.bootstrap.SessionLocal", session_factory)
    monkeypatch.setattr("app.db.bootstrap.engine", engine)
    monkeypatch.setattr(settings, "auto_sync_enabled", False)
    monkeypatch.setattr(settings, "milvus_enabled", False)
    monkeypatch.setattr(settings, "object_storage_backend", "local")
    monkeypatch.setattr(settings, "object_storage_dir", str(tmp_path / "objects"))
    monkeypatch.setattr(settings, "ci_log_cold_threshold_bytes", 256)

    with session_factory() as db:
        repo = Repository(owner="acme", name="service", full_name="acme/service")
        db.add(repo)
        db.commit()
        repo_id = repo.id

    app = create_app()
    return app, session_factory, repo_id, engine


def test_webhook_hmac_signature_and_202_nonblocking_enqueue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, session_factory, _repo_id, engine = _make_client_and_session(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "github_webhook_secret", "  test-webhook-secret  ")

    large_log = "2026-12-01T10:00:00Z INFO booting test suite\n" + ("ERROR AssertionError: timeout\n" * 40)
    payload = {
        "repository": {"full_name": "acme/service"},
        "workflow_run": {
            "id": 9001,
            "name": "CI",
            "status": "completed",
            "conclusion": "failure",
            "head_sha": "abc1234567890",
            "pull_requests": [{"number": 42}],
            "logs_text": large_log,
        },
    }
    raw = json.dumps(payload).encode("utf-8")

    try:
        with TestClient(app) as client:
            bad_resp = client.post(
                "/api/webhooks/github",
                content=raw,
                headers={
                    "Content-Type": "application/json",
                    "X-GitHub-Event": "workflow_run",
                    "X-GitHub-Delivery": "deliv-1",
                    "X-Hub-Signature-256": "sha256=deadbeef",
                },
            )
            assert bad_resp.status_code == 401

            ok_resp = client.post(
                "/api/webhooks/github",
                content=raw,
                headers={
                    "Content-Type": "application/json",
                    "X-GitHub-Event": "workflow_run",
                    "X-GitHub-Delivery": "deliv-1",
                    "X-Hub-Signature-256": _sign(raw, "test-webhook-secret"),
                },
            )
            assert ok_resp.status_code == 202
            body = ok_resp.json()
            assert body["accepted"] is True
            assert body["duplicate"] is False
            assert body["action"] == "enqueued"
            assert body["job_id"]
            assert body["log_object_key"].startswith("ci-logs/")
            assert body["log_size_bytes"] == len(large_log.encode("utf-8"))

            dup_resp = client.post(
                "/api/webhooks/github",
                content=raw,
                headers={
                    "Content-Type": "application/json",
                    "X-GitHub-Event": "workflow_run",
                    "X-GitHub-Delivery": "deliv-1",
                    "X-Hub-Signature-256": _sign(raw, "test-webhook-secret"),
                },
            )
            assert dup_resp.status_code == 202
            dup_body = dup_resp.json()
            assert dup_body["duplicate"] is True
            assert dup_body["job_id"] == body["job_id"]

            detail = client.get("/api/webhooks/deliveries/deliv-1")
            assert detail.status_code == 200
            assert detail.json()["log_object_key"] == body["log_object_key"]

        with session_factory() as db:
            assert db.query(WebhookDelivery).count() == 1
            assert db.query(BackgroundJob).count() == 1
            wf = db.query(WorkflowRun).one()
            assert wf.log_object_key == body["log_object_key"]
            assert len(wf.logs_text or "") < len(large_log)
            loaded = LogObjectStore(backend="local", local_dir=tmp_path / "objects").get_text(wf.log_object_key)
            assert loaded == large_log
    finally:
        engine.dispose()


def test_webhook_whitespace_secret_falls_back_to_unsigned_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, _session_factory, _repo_id, engine = _make_client_and_session(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "github_webhook_secret", "   \n  ")
    raw = json.dumps({"repository": {"full_name": "acme/service"}, "action": "opened"}).encode("utf-8")

    try:
        with TestClient(app) as client:
            resp = client.post(
                "/api/webhooks/github",
                content=raw,
                headers={"Content-Type": "application/json", "X-GitHub-Event": "issues", "X-GitHub-Delivery": "ws-1"},
            )
            assert resp.status_code == 202
            assert resp.json()["accepted"] is True
    finally:
        engine.dispose()


def test_concurrent_duplicate_deliveries_enqueue_only_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _app, session_factory, _repo_id, engine = _make_client_and_session(tmp_path, monkeypatch)
    payload = {
        "repository": {"full_name": "acme/service"},
        "workflow_run": {
            "id": 9002,
            "name": "CI",
            "status": "completed",
            "conclusion": "failure",
            "head_sha": "sha-race-1",
            "pull_requests": [{"number": 9}],
            "logs_text": "AssertionError: race test\n" * 30,
        },
    }
    raw = json.dumps(payload).encode("utf-8")
    store = LogObjectStore(backend="local", local_dir=tmp_path / "objects")

    def _call(_idx: int):
        with session_factory() as db:
            return ingest_webhook_delivery(
                db,
                event_type="workflow_run",
                delivery_id="race-delivery-42",
                raw_body=raw,
                payload=payload,
                object_store=store,
            )

    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(_call, range(8)))

        non_dup = [item for item in results if not item.duplicate]
        dups = [item for item in results if item.duplicate]
        assert len(non_dup) == 1
        assert len(dups) == 7
        assert {item.job_id for item in results} == {non_dup[0].job_id}
        with session_factory() as db:
            assert db.query(WebhookDelivery).count() == 1
            assert db.query(BackgroundJob).count() == 1
    finally:
        engine.dispose()


def test_object_store_sha256_dedup_and_minio_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = LogObjectStore(backend="local", local_dir=tmp_path / "objects")
    log_body = "FAIL test_auth.py\n" * 40
    first = store_ci_log_cold_hot(log_body, store=store, cold_threshold_bytes=64)
    second = store_ci_log_cold_hot(log_body, store=store, cold_threshold_bytes=64)

    assert first.object_key == second.object_key
    assert first.deduplicated is False
    assert second.deduplicated is True
    assert store.get_text(first.object_key) == log_body

    # Unreachable MinIO must gracefully degrade to local content-addressed store.
    def _fail_connect(*_args, **_kwargs):
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(httpx.Client, "put", _fail_connect)
    minio_store = LogObjectStore(
        backend="minio",
        local_dir=tmp_path / "fallback-objects",
        minio_endpoint="http://127.0.0.1:19999",
    )
    ref = minio_store.put_text(log_body)
    assert ref.backend == "local"
    assert minio_store.get_text(ref.key) == log_body
