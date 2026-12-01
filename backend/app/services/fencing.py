from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import or_, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import ActionDraft, AnalysisResult, BackgroundJob, JobStatus, PRHeadState
from app.services.sse_stream import append_stream_event

ACTIVE_FENCEABLE_STATUSES = (
    JobStatus.QUEUED,
    JobStatus.RUNNING,
    JobStatus.WAITING_SINGLEFLIGHT,
)


class StaleFencingError(Exception):
    pass


@dataclass(frozen=True)
class FencingDecision:
    pr_number: int
    head_sha: str
    fencing_token: int
    superseded_jobs: int
    superseded_drafts: int


def _supports_row_locks(db: Session) -> bool:
    bind = db.get_bind()
    return bind is not None and bind.dialect.name == "postgresql"


def _load_pr_head_state(
    db: Session,
    *,
    repo_id: uuid.UUID,
    pr_number: int,
    lock_row: bool,
) -> PRHeadState | None:
    query = db.query(PRHeadState).filter(
        PRHeadState.repo_id == repo_id,
        PRHeadState.pr_number == pr_number,
    )
    if lock_row and _supports_row_locks(db):
        query = query.with_for_update()
    return query.one_or_none()


def advance_pr_head_and_supersede(
    db: Session,
    *,
    repo_id: uuid.UUID,
    pr_number: int,
    head_sha: str,
) -> FencingDecision:
    normalized_sha = head_sha.strip()
    now = datetime.now(timezone.utc)

    if _supports_row_locks(db):
        # Single atomic upsert avoids PostgreSQL SAVEPOINT subtransaction contention under burst load.
        row = db.execute(
            text(
                """
                INSERT INTO pr_head_states (id, repo_id, pr_number, latest_head_sha, fencing_token, updated_at)
                VALUES (:id, :repo_id, :pr_number, :sha, 1, :now)
                ON CONFLICT (repo_id, pr_number) DO UPDATE
                SET fencing_token = CASE
                        WHEN pr_head_states.latest_head_sha = EXCLUDED.latest_head_sha
                        THEN pr_head_states.fencing_token
                        ELSE pr_head_states.fencing_token + 1
                    END,
                    latest_head_sha = EXCLUDED.latest_head_sha,
                    updated_at = EXCLUDED.updated_at
                RETURNING fencing_token, (xmax = 0) AS inserted,
                          (SELECT count(*) FROM background_jobs
                           WHERE repo_id = :repo_id
                             AND pr_number = :pr_number
                             AND status IN ('queued', 'running', 'waiting_singleflight')
                             AND (head_sha IS DISTINCT FROM :sha)) AS stale_candidates
                """
            ),
            {
                "id": uuid.uuid4(),
                "repo_id": repo_id,
                "pr_number": pr_number,
                "sha": normalized_sha,
                "now": now,
            },
        ).one()
        new_token = int(row.fencing_token)
        inserted = bool(row.inserted)
        stale_candidates = int(row.stale_candidates)
        if inserted or (new_token == 1 and stale_candidates == 0):
            return FencingDecision(
                pr_number=pr_number,
                head_sha=normalized_sha,
                fencing_token=new_token,
                superseded_jobs=0,
                superseded_drafts=0,
            )
    else:
        state = _load_pr_head_state(db, repo_id=repo_id, pr_number=pr_number, lock_row=True)
        if state is None:
            try:
                with db.begin_nested():
                    state = PRHeadState(
                        repo_id=repo_id,
                        pr_number=pr_number,
                        latest_head_sha=normalized_sha,
                        fencing_token=1,
                        updated_at=now,
                    )
                    db.add(state)
                    db.flush()
                return FencingDecision(
                    pr_number=pr_number,
                    head_sha=normalized_sha,
                    fencing_token=state.fencing_token,
                    superseded_jobs=0,
                    superseded_drafts=0,
                )
            except IntegrityError:
                state = _load_pr_head_state(db, repo_id=repo_id, pr_number=pr_number, lock_row=True)
                if state is None:
                    raise

        if state.latest_head_sha == normalized_sha:
            return FencingDecision(
                pr_number=pr_number,
                head_sha=normalized_sha,
                fencing_token=state.fencing_token,
                superseded_jobs=0,
                superseded_drafts=0,
            )

        new_token = int(state.fencing_token) + 1
        state.latest_head_sha = normalized_sha
        state.fencing_token = new_token
        state.updated_at = now
        db.flush()

    stale_jobs = (
        db.query(BackgroundJob)
        .filter(
            BackgroundJob.repo_id == repo_id,
            BackgroundJob.pr_number == pr_number,
            BackgroundJob.status.in_(ACTIVE_FENCEABLE_STATUSES),
            or_(
                BackgroundJob.fencing_token.is_(None),
                BackgroundJob.fencing_token < new_token,
                BackgroundJob.head_sha != normalized_sha,
            ),
        )
        .all()
    )
    reason = f"Superseded by head_sha {normalized_sha} (token {new_token})"
    for stale_job in stale_jobs:
        stale_job.status = JobStatus.SUPERSEDED
        stale_job.worker_id = None
        stale_job.lease_expires_at = None
        stale_job.completed_at = now
        stale_job.last_error = reason
        append_stream_event(
            db,
            stream_key=f"job:{stale_job.id}",
            event_type="job.superseded",
            payload={
                "job_id": str(stale_job.id),
                "status": JobStatus.SUPERSEDED,
                "pr_number": pr_number,
                "superseded_by_sha": normalized_sha,
                "new_fencing_token": new_token,
            },
            commit=False,
        )
    superseded_jobs = len(stale_jobs)

    superseded_drafts = 0
    stale_drafts = (
        db.query(ActionDraft)
        .filter(
            ActionDraft.repo_id == repo_id,
            ActionDraft.status == "pending_confirmation",
            ActionDraft.fencing_token.is_not(None),
            ActionDraft.fencing_token < new_token,
        )
        .all()
    )
    for draft in stale_drafts:
        meta = draft.meta or {}
        if meta.get("pr_number") == pr_number:
            draft.status = "superseded"
            draft.error_message = f"Superseded by head_sha {normalized_sha} (token {new_token})"
            superseded_drafts += 1

    db.flush()
    return FencingDecision(
        pr_number=pr_number,
        head_sha=normalized_sha,
        fencing_token=new_token,
        superseded_jobs=int(superseded_jobs),
        superseded_drafts=superseded_drafts,
    )


def assert_fencing_current(
    db: Session,
    *,
    repo_id: uuid.UUID,
    pr_number: int | None,
    head_sha: str | None,
    fencing_token: int | None,
    lock_row: bool = True,
) -> None:
    if pr_number is None or not head_sha or fencing_token is None:
        return
    state = _load_pr_head_state(db, repo_id=repo_id, pr_number=pr_number, lock_row=lock_row)
    if state is None:
        raise StaleFencingError(f"No PRHeadState found for PR #{pr_number}")
    if int(state.fencing_token) != int(fencing_token) or state.latest_head_sha != head_sha:
        raise StaleFencingError(
            f"Stale PR #{pr_number} write blocked: job sha={head_sha} token={fencing_token}, "
            f"current sha={state.latest_head_sha} token={state.fencing_token}"
        )


def persist_fenced_job_outcome(
    db: Session,
    *,
    job: BackgroundJob,
    result_json: dict[str, Any],
    model_name: str | None,
    analysis_type: str = "ci_debug",
    create_draft: bool = False,
    draft_title: str = "",
    draft_content: str = "",
) -> tuple[AnalysisResult | None, ActionDraft | None]:
    now = datetime.now(timezone.utc)
    db.refresh(job)

    try:
        if job.status == JobStatus.SUPERSEDED:
            raise StaleFencingError(f"Job {job.id} was already superseded")
        assert_fencing_current(
            db,
            repo_id=job.repo_id,
            pr_number=job.pr_number,
            head_sha=job.head_sha,
            fencing_token=job.fencing_token,
            lock_row=True,
        )
    except StaleFencingError as exc:
        job.status = JobStatus.SUPERSEDED
        job.worker_id = None
        job.lease_expires_at = None
        job.completed_at = now
        job.last_error = str(exc)
        append_stream_event(
            db,
            stream_key=f"job:{job.id}",
            event_type="job.superseded",
            payload={
                "job_id": str(job.id),
                "status": JobStatus.SUPERSEDED,
                "pr_number": job.pr_number,
                "head_sha": job.head_sha,
                "fencing_token": job.fencing_token,
                "reason": str(exc),
            },
            commit=False,
        )
        db.commit()
        return None, None

    target_type = "workflow_run" if job.workflow_run_id else "pull_request"
    target_id = job.workflow_run_id or job.id
    analysis = AnalysisResult(
        target_type=target_type,
        target_id=target_id,
        analysis_type=analysis_type,
        input_snapshot={
            "job_id": str(job.id),
            "delivery_id": job.delivery_id,
            "pr_number": job.pr_number,
            "head_sha": job.head_sha,
            "fencing_token": job.fencing_token,
            "error_fingerprint": job.error_fingerprint,
            "singleflight_role": job.singleflight_role,
        },
        result_json=result_json,
        model_name=model_name,
        head_sha=job.head_sha,
        fencing_token=job.fencing_token,
        error_fingerprint=job.error_fingerprint,
    )
    db.add(analysis)
    db.flush()

    draft: ActionDraft | None = None
    if create_draft and draft_content.strip():
        draft = ActionDraft(
            repo_id=job.repo_id,
            draft_type="pr_comment",
            target_type="pull_request",
            target_id=job.workflow_run_id,
            title=draft_title or f"PR #{job.pr_number} CI Triage",
            content=draft_content,
            risk_level="medium",
            status="pending_confirmation",
            head_sha=job.head_sha,
            fencing_token=job.fencing_token,
            meta={
                "pr_number": job.pr_number,
                "head_sha": job.head_sha,
                "job_id": str(job.id),
                "analysis_id": str(analysis.id),
            },
        )
        db.add(draft)
        db.flush()

    job.status = JobStatus.COMPLETED
    job.result_json = result_json
    job.analysis_result_id = analysis.id
    job.worker_id = None
    job.lease_expires_at = None
    job.completed_at = now
    append_stream_event(
        db,
        stream_key=f"job:{job.id}",
        event_type="job.completed",
        payload={
            "job_id": str(job.id),
            "status": JobStatus.COMPLETED,
            "analysis_id": str(analysis.id),
            "draft_id": str(draft.id) if draft is not None else None,
            "pr_number": job.pr_number,
            "head_sha": job.head_sha,
            "fencing_token": job.fencing_token,
            "error_fingerprint": job.error_fingerprint,
            "singleflight_role": job.singleflight_role,
        },
        commit=False,
    )
    db.commit()
    db.refresh(analysis)
    if draft is not None:
        db.refresh(draft)
    return analysis, draft
