from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api.routes.action_drafts import confirm_action_draft, create_action_draft
from app.api.routes.ci import _ci_analysis_sse
from app.api.routes.repos import delete_repo
from app.core.config import settings
from app.db.models import (
    ActionDraft,
    AnalysisResult,
    BackgroundJob,
    Base,
    JobStatus,
    PRHeadState,
    Repository,
    SingleflightGroup,
    SingleflightStatus,
    StreamEvent,
    User,
    WebhookDelivery,
    WorkflowRun,
)
from app.db.session import configure_sqlite_engine
from app.main import create_app
from app.schemas.action_drafts import ActionDraftCreateRequest
from app.services.fencing import advance_pr_head_and_supersede, persist_fenced_job_outcome
from app.services.github.client import GitHubClient
from app.services.job_queue import FairJobQueue
from app.services.llm.client import LLMClient
from app.services.object_storage import LogObjectStore
from app.services.singleflight import acquire_or_join_singleflight, complete_singleflight_leader_and_fanout
from app.services.sse_stream import append_stream_event
from app.services.webhook_ingest import ingest_webhook_delivery


def _setup_db(tmp_path: Path):
    db_file = tmp_path / "regressions.db"
    engine = create_engine(f"sqlite:///{db_file.as_posix()}", connect_args={"check_same_thread": False, "timeout": 15})
    configure_sqlite_engine(engine)
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    with session_factory() as db:
        repo = Repository(owner="acme", name="svc", full_name="acme/svc")
        user = User(name="owner", role="owner")
        db.add_all([repo, user])
        db.commit()
        repo_id, user_id = repo.id, user.id
    return engine, session_factory, repo_id, user_id


def test_out_of_order_and_cancelled_ci_webhooks_do_not_regress_pr_head(tmp_path: Path) -> None:
    engine, session_factory, repo_id, _user_id = _setup_db(tmp_path)
    store = LogObjectStore(backend="local", local_dir=tmp_path / "objects")
    try:
        with session_factory() as db:
            p1 = {"repository": {"full_name": "acme/svc"}, "action": "opened", "pull_request": {"number": 55, "head": {"sha": "sha_v1"}}}
            p2 = {"repository": {"full_name": "acme/svc"}, "action": "synchronize", "pull_request": {"number": 55, "head": {"sha": "sha_v2"}}}
            r1 = ingest_webhook_delivery(db, event_type="pull_request", delivery_id="ooo-1", raw_body=json.dumps(p1).encode(), payload=p1, object_store=store)
            r2 = ingest_webhook_delivery(db, event_type="pull_request", delivery_id="ooo-2", raw_body=json.dumps(p2).encode(), payload=p2, object_store=store)
            assert r1.fencing_token == 1
            assert r2.fencing_token == 2

            # Late cancelled + late failure CI webhooks for sha_v1 must NOT roll back sha_v2.
            for idx, conclusion in enumerate(("cancelled", "failure"), start=1):
                late_ci = {
                    "repository": {"full_name": "acme/svc"},
                    "workflow_run": {
                        "id": 900 + idx,
                        "name": "CI",
                        "status": "completed",
                        "conclusion": conclusion,
                        "head_sha": "sha_v1",
                        "pull_requests": [{"number": 55}],
                        "logs_text": "ERROR cancelled or late failure",
                    },
                }
                res = ingest_webhook_delivery(
                    db,
                    event_type="workflow_run",
                    delivery_id=f"ooo-late-{conclusion}",
                    raw_body=json.dumps(late_ci).encode(),
                    payload=late_ci,
                    object_store=store,
                )
                assert res.action == "superseded_stale"
                late_job = db.get(BackgroundJob, uuid.UUID(res.job_id))
                assert late_job.status == JobStatus.SUPERSEDED

            state = db.query(PRHeadState).filter(PRHeadState.repo_id == repo_id, PRHeadState.pr_number == 55).one()
            assert state.latest_head_sha == "sha_v2"
            assert state.fencing_token == 2
            v2_job = db.get(BackgroundJob, uuid.UUID(r2.job_id))
            assert v2_job.status == JobStatus.QUEUED
    finally:
        engine.dispose()


def test_superseded_singleflight_leader_releases_waiting_followers_and_reaper_sweeps_expired_groups(tmp_path: Path) -> None:
    engine, session_factory, repo_id, _user_id = _setup_db(tmp_path)
    queue = FairJobQueue(per_repo_max_inflight=4)
    try:
        with session_factory() as db:
            d1 = advance_pr_head_and_supersede(db, repo_id=repo_id, pr_number=101, head_sha="aaaa1111")
            d2 = advance_pr_head_and_supersede(db, repo_id=repo_id, pr_number=102, head_sha="bbbb2222")
            leader = BackgroundJob(
                repo_id=repo_id,
                job_type="ci_failure_triage",
                pr_number=101,
                head_sha="aaaa1111",
                fencing_token=d1.fencing_token,
                status=JobStatus.RUNNING,
                worker_id="w1",
            )
            follower = BackgroundJob(
                repo_id=repo_id,
                job_type="ci_failure_triage",
                pr_number=102,
                head_sha="bbbb2222",
                fencing_token=d2.fencing_token,
                status=JobStatus.RUNNING,
                worker_id="w2",
            )
            db.add_all([leader, follower])
            db.commit()

            acq_l = acquire_or_join_singleflight(db, job=leader, fingerprint="fp-deadlock", canonical_signature="err", worker_id="w1")
            acq_f = acquire_or_join_singleflight(db, job=follower, fingerprint="fp-deadlock", canonical_signature="err", worker_id="w2")
            assert acq_l.role == "leader"
            assert acq_f.role == "follower_wait"

            # Pushing a new SHA to PR #101 supersedes the leader and must release PR #102 immediately.
            advance_pr_head_and_supersede(db, repo_id=repo_id, pr_number=101, head_sha="aaaa2222")
            db.commit()

            db.refresh(follower)
            group = db.get(SingleflightGroup, acq_l.group_id)
            assert group.status == SingleflightStatus.FAILED
            assert follower.status == JobStatus.QUEUED

            # Also verify reaper sweep catches a manually orphaned RUNNING group whose leader is dead.
            follower.status = JobStatus.RUNNING
            follower.worker_id = "w2"
            db.commit()
            acq2 = acquire_or_join_singleflight(db, job=follower, fingerprint="fp-orphan", canonical_signature="err2", worker_id="w2")
            orphan_waiter = BackgroundJob(
                repo_id=repo_id,
                job_type="ci_failure_triage",
                status=JobStatus.WAITING_SINGLEFLIGHT,
                singleflight_group_id=acq2.group_id,
            )
            db.add(orphan_waiter)
            follower.status = JobStatus.CANCELLED
            db.commit()

            report = queue.reclaim_expired_leases(db)
            assert report.released_followers >= 1
            db.refresh(orphan_waiter)
            assert orphan_waiter.status == JobStatus.QUEUED
    finally:
        engine.dispose()


def test_zombie_worker_split_brain_cannot_fail_or_duplicate_reclaimed_job(tmp_path: Path) -> None:
    engine, session_factory, repo_id, _user_id = _setup_db(tmp_path)
    queue = FairJobQueue(per_repo_max_inflight=4)
    try:
        with session_factory() as db:
            job = BackgroundJob(repo_id=repo_id, job_type="ci_failure_triage", max_attempts=3)
            db.add(job)
            db.commit()
            job_id = job.id

            j_a = queue.claim_next_job(db, worker_id="worker-a", lease_ttl_seconds=1.0)
            assert j_a is not None
            j_a.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
            db.commit()

            queue.reclaim_expired_leases(db, retry_backoff_seconds=0.0)
            j_b = queue.claim_next_job(db, worker_id="worker-b", lease_ttl_seconds=30.0)
            assert j_b is not None and j_b.worker_id == "worker-b"

            # Zombie worker-a attempting to fail or persist result must be ignored.
            fail_status = queue.handle_job_failure(
                db,
                job_id=job_id,
                worker_id="worker-a",
                error_message="zombie timeout",
                retry_after_seconds=0.0,
            )
            assert fail_status == "lease_lost"

            stale_analysis, stale_draft = persist_fenced_job_outcome(
                db,
                job=j_a,
                result_json={"root_cause": "zombie output"},
                model_name="mock",
                create_draft=True,
                expected_worker_id="worker-a",
            )
            assert stale_analysis is None
            assert stale_draft is None

            # Active worker-b still owns the job and writes exactly one AnalysisResult.
            ok_analysis, _ok_draft = persist_fenced_job_outcome(
                db,
                job=j_b,
                result_json={"root_cause": "worker-b output"},
                model_name="mock",
                expected_worker_id="worker-b",
            )
            assert ok_analysis is not None
            assert db.query(AnalysisResult).count() == 1

            # Retry-After: 0 must not bypass exponential backoff floor.
            job2 = BackgroundJob(repo_id=repo_id, job_type="ci_failure_triage", max_attempts=3)
            db.add(job2)
            db.commit()
            claimed2 = queue.claim_next_job(db, worker_id="worker-b", lease_ttl_seconds=30.0)
            before = datetime.now(timezone.utc)
            queue.handle_job_failure(
                db,
                job_id=claimed2.id,
                worker_id="worker-b",
                error_message="429 retry-after 0",
                retry_after_seconds=0.0,
            )
            db.refresh(claimed2)
            avail = claimed2.available_at
            if avail.tzinfo is None:
                avail = avail.replace(tzinfo=timezone.utc)
            assert (avail - before).total_seconds() >= settings.upstream_backoff_base_seconds * 0.8
    finally:
        engine.dispose()


def test_singleflight_followers_get_own_sha_action_drafts_on_fanout_and_reaper(tmp_path: Path) -> None:
    engine, session_factory, repo_id, _user_id = _setup_db(tmp_path)
    queue = FairJobQueue(per_repo_max_inflight=4)
    try:
        with session_factory() as db:
            d1 = advance_pr_head_and_supersede(db, repo_id=repo_id, pr_number=1, head_sha="aaaa1111")
            d2 = advance_pr_head_and_supersede(db, repo_id=repo_id, pr_number=2, head_sha="bbbb2222")
            d3 = advance_pr_head_and_supersede(db, repo_id=repo_id, pr_number=3, head_sha="cccc3333")
            j1 = BackgroundJob(
                repo_id=repo_id,
                job_type="ci_failure_triage",
                pr_number=1,
                head_sha="aaaa1111",
                fencing_token=d1.fencing_token,
                status=JobStatus.RUNNING,
                worker_id="w1",
                payload_json={"workflow_name": "CI", "create_action_draft": True},
            )
            j2 = BackgroundJob(
                repo_id=repo_id,
                job_type="ci_failure_triage",
                pr_number=2,
                head_sha="bbbb2222",
                fencing_token=d2.fencing_token,
                status=JobStatus.RUNNING,
                worker_id="w2",
                payload_json={"workflow_name": "CI", "create_action_draft": True},
            )
            db.add_all([j1, j2])
            db.commit()

            acq1 = acquire_or_join_singleflight(db, job=j1, fingerprint="fp-draft", canonical_signature="boom", worker_id="w1")
            acq2 = acquire_or_join_singleflight(db, job=j2, fingerprint="fp-draft", canonical_signature="boom", worker_id="w2")
            assert acq1.role == "leader"
            assert acq2.role == "follower_wait"

            complete_singleflight_leader_and_fanout(
                db,
                leader_job=j1,
                group_id=acq1.group_id,
                result_json={"root_cause": "Mirror 503"},
                model_name="mock",
                create_draft=True,
                leader_worker_id="w1",
            )

            draft2 = db.query(ActionDraft).filter(ActionDraft.head_sha == "bbbb2222").one()
            assert "bbbb2222" in draft2.title
            assert "aaaa1111" not in draft2.title

            # Stranded follower swept by reaper must also generate its own SHA ActionDraft.
            j3 = BackgroundJob(
                repo_id=repo_id,
                job_type="ci_failure_triage",
                pr_number=3,
                head_sha="cccc3333",
                fencing_token=d3.fencing_token,
                status=JobStatus.WAITING_SINGLEFLIGHT,
                singleflight_group_id=acq1.group_id,
                payload_json={"workflow_name": "CI", "create_action_draft": True},
            )
            db.add(j3)
            db.commit()
            queue.reclaim_expired_leases(db)
            draft3 = db.query(ActionDraft).filter(ActionDraft.head_sha == "cccc3333").one()
            assert "cccc3333" in draft3.title
            assert "Mirror 503" in draft3.content
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_ci_stream_resume_at_terminal_event_does_not_rerun_analysis(tmp_path: Path) -> None:
    engine, session_factory, repo_id, _user_id = _setup_db(tmp_path)
    try:
        with session_factory() as db:
            run = WorkflowRun(
                repo_id=repo_id,
                name="CI",
                status="completed",
                conclusion="failure",
                logs_text="ERROR AssertionError: boom",
            )
            db.add(run)
            db.commit()
            run_id = run.id

            e1 = append_stream_event(db, stream_key=f"ci:{run_id}", event_type="trace", payload={"step": 1})
            e2 = append_stream_event(db, stream_key=f"ci:{run_id}", event_type="final", payload={"done": True})

            # Reconnecting at terminal event ID must emit nothing and NOT re-run analysis.
            tail_frames = [frame async for frame in _ci_analysis_sse(run_id, None, db, last_event_id=e2.id, max_idle_seconds=0.2)]
            assert tail_frames == []
            assert db.query(AnalysisResult).count() == 0

            # Reconnecting mid-stream replays remaining events through terminal event without re-running.
            mid_frames = [frame async for frame in _ci_analysis_sse(run_id, None, db, last_event_id=e1.id, max_idle_seconds=0.2)]
            assert len(mid_frames) == 1
            assert f"id: {e2.id}" in mid_frames[0]
            assert "event: final" in mid_frames[0]
            assert db.query(AnalysisResult).count() == 0
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_delete_repo_cleans_stage1_tables_and_rbac_protects_new_routes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, session_factory, repo_id, _user_id = _setup_db(tmp_path)
    store = LogObjectStore(backend="local", local_dir=tmp_path / "objects")
    monkeypatch.setattr("app.api.routes.jobs.SessionLocal", session_factory)
    monkeypatch.setattr("app.api.routes.webhooks.SessionLocal", session_factory)
    monkeypatch.setattr("app.db.session.SessionLocal", session_factory)
    monkeypatch.setattr("app.db.session.engine", engine)
    monkeypatch.setattr("app.db.bootstrap.SessionLocal", session_factory)
    monkeypatch.setattr("app.db.bootstrap.engine", engine)
    monkeypatch.setattr(settings, "auto_sync_enabled", False)
    monkeypatch.setattr(settings, "milvus_enabled", False)

    try:
        with session_factory() as db:
            payload = {
                "repository": {"full_name": "acme/svc"},
                "pull_request": {"number": 88, "head": {"sha": "sha-del-1"}},
            }
            res = ingest_webhook_delivery(
                db,
                event_type="pull_request",
                delivery_id="del-repo-1",
                raw_body=json.dumps(payload).encode(),
                payload=payload,
                object_store=store,
            )
            job = db.get(BackgroundJob, uuid.UUID(res.job_id))
            job.status = JobStatus.RUNNING
            job.worker_id = "w1"
            db.commit()
            persist_fenced_job_outcome(
                db,
                job=job,
                result_json={"summary": "ok"},
                model_name="mock",
                expected_worker_id="w1",
            )

            # DELETE repo must succeed without FK IntegrityError and clean up all Stage 1 rows.
            deleted = await delete_repo(repo_id, db=db)
            assert deleted["deleted"] is True
            assert db.query(WebhookDelivery).count() == 0
            assert db.query(PRHeadState).count() == 0
            assert db.query(BackgroundJob).count() == 0
            assert db.query(AnalysisResult).count() == 0
            assert db.query(StreamEvent).count() == 0

        # In production auth mode, new routes must enforce RBAC token / role checks.
        monkeypatch.setattr(settings, "app_env", "production")
        monkeypatch.setattr(settings, "demo_mode", False)
        monkeypatch.setattr(settings, "auth_demo_fallback_enabled", False)
        monkeypatch.setattr(settings, "api_auth_token", "prod-secret-token")

        app = create_app()
        with TestClient(app) as client:
            assert client.get("/api/jobs").status_code == 401
            assert client.get("/api/jobs/metrics/queue").status_code == 401
            assert client.get("/api/webhooks/deliveries/del-repo-1").status_code == 401
            assert client.post(f"/api/jobs/{uuid.uuid4()}/requeue").status_code == 401
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_whitespace_credentials_and_manual_draft_fencing_guards(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "llm_api_key", "   \n ")
    monkeypatch.setattr(settings, "github_token", "   ")
    assert LLMClient().api_key is None
    assert GitHubClient().token is None

    engine, session_factory, repo_id, user_id = _setup_db(tmp_path)
    try:
        with session_factory() as db:
            user = db.get(User, user_id)
            advance_pr_head_and_supersede(db, repo_id=repo_id, pr_number=19, head_sha="sha-cur")
            db.commit()

            # Omitting fencing_token on a PR that has active PRHeadState must be rejected with 409.
            with pytest.raises(HTTPException) as exc1:
                await create_action_draft(
                    ActionDraftCreateRequest(
                        repo_id=repo_id,
                        draft_type="pr_comment",
                        target_type="pull_request",
                        title="Unfenced",
                        content="Body",
                        metadata={"pr_number": "19"},
                    ),
                    db=db,
                    user=user,
                )
            assert exc1.value.status_code == 409

            # Non-integer pr_number returns 400 rather than 500.
            with pytest.raises(HTTPException) as exc2:
                await create_action_draft(
                    ActionDraftCreateRequest(
                        repo_id=repo_id,
                        draft_type="pr_comment",
                        target_type="pull_request",
                        title="Bad PR",
                        content="Body",
                        metadata={"pr_number": "not-an-int"},
                    ),
                    db=db,
                    user=user,
                )
            assert exc2.value.status_code == 400

            # Confirming a draft whose PR head moved must be rejected with 409.
            valid = await create_action_draft(
                ActionDraftCreateRequest(
                    repo_id=repo_id,
                    draft_type="send_report",
                    target_type="pull_request",
                    title="Current",
                    content="Body",
                    head_sha="sha-cur",
                    fencing_token=1,
                    metadata={"pr_number": 19},
                ),
                db=db,
                user=user,
            )
            state = db.query(PRHeadState).filter(PRHeadState.repo_id == repo_id, PRHeadState.pr_number == 19).one()
            state.latest_head_sha = "sha-next"
            state.fencing_token = 2
            db.commit()

            with pytest.raises(HTTPException) as exc3:
                await confirm_action_draft(valid.id, db=db, user=user)
            assert exc3.value.status_code == 409
            db.refresh(valid)
            assert valid.status == "superseded"
    finally:
        engine.dispose()
