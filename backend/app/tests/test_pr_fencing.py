from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.api.routes.action_drafts import create_action_draft
from app.db.models import ActionDraft, AnalysisResult, BackgroundJob, Base, JobStatus, PRHeadState, Repository, User
from app.schemas.action_drafts import ActionDraftCreateRequest
from app.services.fencing import advance_pr_head_and_supersede, persist_fenced_job_outcome
from app.services.object_storage import LogObjectStore
from app.services.webhook_ingest import ingest_webhook_delivery


def _make_session():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    repo = Repository(owner="acme", name="core", full_name="acme/core")
    user = User(name="reviewer", role="owner")
    db.add_all([repo, user])
    db.commit()
    return db, engine, repo, user


def test_same_sha_preserves_token_and_new_sha_supersedes_queued_and_running_jobs(tmp_path: Path) -> None:
    db, engine, repo, _user = _make_session()
    store = LogObjectStore(backend="local", local_dir=tmp_path / "objects")
    try:
        p1 = {
            "repository": {"full_name": "acme/core"},
            "pull_request": {"number": 101, "head": {"sha": "sha_v1"}},
        }
        r1 = ingest_webhook_delivery(
            db,
            event_type="pull_request",
            delivery_id="d-v1-pr",
            raw_body=json.dumps(p1).encode("utf-8"),
            payload=p1,
            object_store=store,
        )
        assert r1.fencing_token == 1
        assert r1.superseded_jobs == 0

        # Same SHA arriving on a workflow_run must share token=1 and not supersede PR job.
        p1_ci = {
            "repository": {"full_name": "acme/core"},
            "workflow_run": {
                "id": 11,
                "name": "CI",
                "status": "completed",
                "conclusion": "failure",
                "head_sha": "sha_v1",
                "pull_requests": [{"number": 101}],
                "logs_text": "AssertionError: boom",
            },
        }
        r1_ci = ingest_webhook_delivery(
            db,
            event_type="workflow_run",
            delivery_id="d-v1-ci",
            raw_body=json.dumps(p1_ci).encode("utf-8"),
            payload=p1_ci,
            object_store=store,
        )
        assert r1_ci.fencing_token == 1
        assert r1_ci.superseded_jobs == 0

        # Simulate one job already running and one still queued for sha_v1.
        job_running = db.get(BackgroundJob, uuid.UUID(r1.job_id))
        job_running.status = JobStatus.RUNNING
        job_running.worker_id = "worker-a"
        db.commit()

        # New push sha_v2 arrives for the same PR #101.
        p2_ci = {
            "repository": {"full_name": "acme/core"},
            "workflow_run": {
                "id": 12,
                "name": "CI",
                "status": "completed",
                "conclusion": "failure",
                "head_sha": "sha_v2",
                "pull_requests": [{"number": 101}],
                "logs_text": "AssertionError: new failure",
            },
        }
        r2 = ingest_webhook_delivery(
            db,
            event_type="workflow_run",
            delivery_id="d-v2-ci",
            raw_body=json.dumps(p2_ci).encode("utf-8"),
            payload=p2_ci,
            object_store=store,
        )
        assert r2.fencing_token == 2
        assert r2.superseded_jobs == 2

        old_pr_job = db.get(BackgroundJob, uuid.UUID(r1.job_id))
        old_ci_job = db.get(BackgroundJob, uuid.UUID(r1_ci.job_id))
        new_job = db.get(BackgroundJob, uuid.UUID(r2.job_id))
        assert old_pr_job.status == JobStatus.SUPERSEDED
        assert old_ci_job.status == JobStatus.SUPERSEDED
        assert new_job.status == JobStatus.QUEUED

        # Stale worker finishing sha_v1 must be fenced off from writing AnalysisResult or ActionDraft.
        analysis_stale, draft_stale = persist_fenced_job_outcome(
            db,
            job=old_ci_job,
            result_json={"root_cause": "stale analysis"},
            model_name="mock-llm",
            create_draft=True,
            draft_title="Stale comment",
            draft_content="Should never be persisted",
        )
        assert analysis_stale is None
        assert draft_stale is None
        assert db.query(AnalysisResult).count() == 0
        assert db.query(ActionDraft).count() == 0

        # Current sha_v2 job writes cleanly.
        analysis_ok, draft_ok = persist_fenced_job_outcome(
            db,
            job=new_job,
            result_json={"root_cause": "current analysis"},
            model_name="mock-llm",
            create_draft=True,
            draft_title="Current comment",
            draft_content="Valid draft for sha_v2",
        )
        assert analysis_ok is not None
        assert analysis_ok.head_sha == "sha_v2"
        assert analysis_ok.fencing_token == 2
        assert draft_ok is not None
        assert draft_ok.head_sha == "sha_v2"
        assert draft_ok.fencing_token == 2

        # A third push sha_v3 supersedes the pending sha_v2 draft.
        d3 = advance_pr_head_and_supersede(db, repo_id=repo.id, pr_number=101, head_sha="sha_v3")
        db.commit()
        assert d3.fencing_token == 3
        assert d3.superseded_drafts == 1
        db.refresh(draft_ok)
        assert draft_ok.status == "superseded"
        state = db.query(PRHeadState).filter(PRHeadState.repo_id == repo.id, PRHeadState.pr_number == 101).one()
        assert state.latest_head_sha == "sha_v3"
        assert state.fencing_token == 3
    finally:
        db.close()
        engine.dispose()


@pytest.mark.asyncio
async def test_action_draft_api_rejects_stale_fencing_token() -> None:
    db, engine, repo, user = _make_session()
    try:
        advance_pr_head_and_supersede(db, repo_id=repo.id, pr_number=77, head_sha="sha_1")
        advance_pr_head_and_supersede(db, repo_id=repo.id, pr_number=77, head_sha="sha_2")
        db.commit()

        with pytest.raises(HTTPException) as exc_info:
            await create_action_draft(
                ActionDraftCreateRequest(
                    repo_id=repo.id,
                    draft_type="pr_comment",
                    target_type="pull_request",
                    title="Stale draft",
                    content="Old findings",
                    head_sha="sha_1",
                    fencing_token=1,
                    metadata={"pr_number": 77},
                ),
                db=db,
                user=user,
            )
        assert exc_info.value.status_code == 409

        valid = await create_action_draft(
            ActionDraftCreateRequest(
                repo_id=repo.id,
                draft_type="pr_comment",
                target_type="pull_request",
                title="Current draft",
                content="Fresh findings",
                head_sha="sha_2",
                fencing_token=2,
                metadata={"pr_number": 77},
            ),
            db=db,
            user=user,
        )
        assert valid.fencing_token == 2
        assert valid.head_sha == "sha_2"
    finally:
        db.close()
        engine.dispose()
