from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.db.models import BackgroundJob, Base, JobStatus, Repository, StreamEvent
from app.db.session import configure_sqlite_engine
from app.main import create_app
from app.services.job_queue import FairJobQueue
from app.services.object_storage import LogObjectStore
from app.services.rate_limiter import CircuitOpenError, DependencyGuard, UpstreamRateLimitError
from app.services.sse_stream import append_stream_event
from app.services.webhook_ingest import ingest_webhook_delivery
from app.services.worker_runtime import StatelessWorker


def _setup_sqlite(tmp_path: Path):
    db_file = tmp_path / "worker_test.db"
    engine = create_engine(f"sqlite:///{db_file.as_posix()}", connect_args={"check_same_thread": False, "timeout": 15})
    configure_sqlite_engine(engine)
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    return engine, session_factory


def test_fair_scheduling_prevents_large_repo_from_starving_small_repo(tmp_path: Path) -> None:
    engine, session_factory = _setup_sqlite(tmp_path)
    queue = FairJobQueue(per_repo_max_inflight=2)
    try:
        with session_factory() as db:
            noisy = Repository(owner="acme", name="monorepo", full_name="acme/monorepo")
            quiet = Repository(owner="acme", name="small-lib", full_name="acme/small-lib")
            db.add_all([noisy, quiet])
            db.flush()

            for i in range(10):
                db.add(BackgroundJob(repo_id=noisy.id, job_type="repo_sync", delivery_id=f"noisy-{i}"))
            db.add(BackgroundJob(repo_id=quiet.id, job_type="repo_sync", delivery_id="quiet-0"))
            db.commit()

            first = queue.claim_next_job(db, worker_id="w1")
            second = queue.claim_next_job(db, worker_id="w2")
            assert first is not None and second is not None
            # Both repos must get a slot before the noisy repo can take a second slot.
            assert {first.repo_id, second.repo_id} == {noisy.id, quiet.id}

            # Mark quiet done; noisy can hold at most per_repo_max_inflight=2 concurrent running jobs.
            third = queue.claim_next_job(db, worker_id="w3")
            fourth = queue.claim_next_job(db, worker_id="w4")
            assert third is not None and third.repo_id == noisy.id
            assert fourth is None
    finally:
        engine.dispose()


def test_lease_renewal_reaper_requeue_and_dlq_transition(tmp_path: Path) -> None:
    engine, session_factory = _setup_sqlite(tmp_path)
    queue = FairJobQueue(per_repo_max_inflight=4)
    try:
        with session_factory() as db:
            repo = Repository(owner="acme", name="svc", full_name="acme/svc")
            db.add(repo)
            db.flush()
            job = BackgroundJob(repo_id=repo.id, job_type="repo_sync", max_attempts=2)
            db.add(job)
            db.commit()
            job_id = job.id

            claimed = queue.claim_next_job(db, worker_id="dead-worker-1", lease_ttl_seconds=10.0)
            assert claimed is not None
            assert claimed.attempts == 1
            assert queue.renew_lease(db, job_id=job_id, worker_id="dead-worker-1", lease_ttl_seconds=15.0) is True
            assert queue.renew_lease(db, job_id=job_id, worker_id="wrong-worker", lease_ttl_seconds=15.0) is False

            # Simulate worker crash by expiring lease in the past.
            claimed.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
            db.commit()

            reap1 = queue.reclaim_expired_leases(db, retry_backoff_seconds=0.0)
            assert reap1.requeued == 1
            assert reap1.moved_to_dlq == 0

            claimed2 = queue.claim_next_job(db, worker_id="dead-worker-2", lease_ttl_seconds=10.0)
            assert claimed2 is not None
            assert claimed2.attempts == 2

            # Second crash exhausts max_attempts=2 -> DLQ.
            claimed2.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
            db.commit()
            reap2 = queue.reclaim_expired_leases(db, retry_backoff_seconds=0.0)
            assert reap2.requeued == 0
            assert reap2.moved_to_dlq == 1

            final_job = db.get(BackgroundJob, job_id)
            assert final_job.status == JobStatus.DLQ
            assert "Lease expired" in (final_job.dlq_reason or "")
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_dependency_guard_handles_429_backoff_and_circuit_breaker() -> None:
    guard = DependencyGuard(
        "llm",
        rate_per_second=100.0,
        burst_capacity=10,
        max_retries=2,
        backoff_base_seconds=0.01,
        failure_threshold=2,
        cooldown_seconds=0.1,
    )

    attempts = {"count": 0}

    async def _flaky_call() -> str:
        attempts["count"] += 1
        if attempts["count"] == 1:
            req = httpx.Request("POST", "http://127.0.0.1/chat/completions")
            resp = httpx.Response(429, headers={"Retry-After": "0.01"}, request=req)
            raise httpx.HTTPStatusError("rate limited", request=req, response=resp)
        return "ok"

    result = await guard.execute(_flaky_call)
    assert result == "ok"
    assert attempts["count"] == 2
    assert guard.breaker.state_name == "closed"

    async def _always_429() -> str:
        req = httpx.Request("POST", "http://127.0.0.1/chat/completions")
        resp = httpx.Response(429, headers={"Retry-After": "0.01"}, request=req)
        raise httpx.HTTPStatusError("rate limited", request=req, response=resp)

    with pytest.raises(UpstreamRateLimitError):
        await guard.execute(_always_429)
    assert guard.breaker.state_name == "open"

    with pytest.raises(CircuitOpenError):
        await guard.execute(_always_429)

    await asyncio.sleep(0.12)
    assert guard.breaker.state_name == "half_open"


def test_resumable_sse_replays_missed_events_using_last_event_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine, session_factory = _setup_sqlite(tmp_path)
    monkeypatch.setattr("app.api.routes.jobs.SessionLocal", session_factory)
    monkeypatch.setattr("app.db.session.SessionLocal", session_factory)
    monkeypatch.setattr("app.db.session.engine", engine)
    monkeypatch.setattr("app.db.bootstrap.SessionLocal", session_factory)
    monkeypatch.setattr("app.db.bootstrap.engine", engine)
    monkeypatch.setattr(settings, "auto_sync_enabled", False)
    monkeypatch.setattr(settings, "milvus_enabled", False)

    job_id = uuid.uuid4()
    with session_factory() as db:
        e1 = append_stream_event(db, stream_key=f"job:{job_id}", event_type="job.started", payload={"step": 1})
        e2 = append_stream_event(db, stream_key=f"job:{job_id}", event_type="job.progress", payload={"step": 2})
        e3 = append_stream_event(db, stream_key=f"job:{job_id}", event_type="job.completed", payload={"step": 3})
        assert e1.id < e2.id < e3.id

    app = create_app()
    try:
        with TestClient(app) as client:
            full_resp = client.get(f"/api/jobs/{job_id}/events?max_idle_seconds=0.5")
            assert full_resp.status_code == 200
            assert f"id: {e1.id}" in full_resp.text
            assert f"id: {e2.id}" in full_resp.text
            assert f"id: {e3.id}" in full_resp.text

            resumed_resp = client.get(
                f"/api/jobs/{job_id}/events?max_idle_seconds=0.5",
                headers={"Last-Event-ID": str(e1.id)},
            )
            assert resumed_resp.status_code == 200
            assert f"id: {e1.id}" not in resumed_resp.text
            assert f"id: {e2.id}" in resumed_resp.text
            assert f"id: {e3.id}" in resumed_resp.text
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_stateless_worker_end_to_end_singleflight_and_sse_events(tmp_path: Path) -> None:
    engine, session_factory = _setup_sqlite(tmp_path)
    store = LogObjectStore(backend="local", local_dir=tmp_path / "objects")
    llm_calls = {"count": 0}

    class _CountingAgent:
        class _LLM:
            model = "counting-mock-llm"

        llm = _LLM()

        async def run(self, input_data, context, *, raise_on_rate_limit: bool = False):
            llm_calls["count"] += 1
            await asyncio.sleep(0.03)
            return {
                "failure_summary": "Registry timeout",
                "failure_type": "dependency",
                "root_cause": "Upstream registry mirror 503",
                "is_merge_blocking": True,
            }

    try:
        with session_factory() as db:
            repo = Repository(owner="acme", name="svc", full_name="acme/svc")
            db.add(repo)
            db.commit()

            job_ids: list[str] = []
            for pr_num in range(1, 6):
                payload = {
                    "repository": {"full_name": "acme/svc"},
                    "workflow_run": {
                        "id": 1000 + pr_num,
                        "name": "CI",
                        "status": "completed",
                        "conclusion": "failure",
                        "head_sha": f"sha-{pr_num}",
                        "pull_requests": [{"number": pr_num}],
                        "logs_text": (
                            f"2026-12-01T10:00:0{pr_num}Z [pid {5000 + pr_num}] ERROR "
                            "RuntimeError: upstream registry mirror status 503\n"
                        )
                        * 20,
                    },
                }
                res = ingest_webhook_delivery(
                    db,
                    event_type="workflow_run",
                    delivery_id=f"sf-e2e-{pr_num}",
                    raw_body=json.dumps(payload).encode("utf-8"),
                    payload=payload,
                    object_store=store,
                )
                job_ids.append(res.job_id)

        worker = StatelessWorker(
            session_factory=session_factory,
            worker_id="test-worker-1",
            concurrency=5,
            lease_ttl_seconds=10.0,
            heartbeat_interval_seconds=2.0,
            poll_interval_seconds=0.02,
            per_repo_max_inflight=5,
            singleflight_enabled=True,
            object_store=store,
            ci_agent_factory=_CountingAgent,
        )
        run_task = asyncio.create_task(worker.run_forever())
        try:
            for _ in range(100):
                await asyncio.sleep(0.05)
                with session_factory() as db:
                    done = db.query(BackgroundJob).filter(BackgroundJob.status == JobStatus.COMPLETED).count()
                if done == 5:
                    break
        finally:
            worker.stop()
            await run_task

        assert llm_calls["count"] == 1
        with session_factory() as db:
            jobs = db.query(BackgroundJob).all()
            assert len(jobs) == 5
            assert all(j.status == JobStatus.COMPLETED for j in jobs)
            assert all(j.analysis_result_id is not None for j in jobs)
            for jid in job_ids:
                events = db.query(StreamEvent).filter(StreamEvent.stream_key == f"job:{jid}").all()
                assert any(ev.event_type == "job.completed" for ev in events)
    finally:
        engine.dispose()
