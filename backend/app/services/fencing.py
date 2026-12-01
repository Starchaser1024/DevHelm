from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import or_, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import (
    ActionDraft,
    AnalysisResult,
    BackgroundJob,
    JobStatus,
    PRHeadState,
    SingleflightGroup,
    SingleflightRole,
    SingleflightStatus,
)
from app.services.sse_stream import append_stream_event

ACTIVE_FENCEABLE_STATUSES = (
    JobStatus.QUEUED,
    JobStatus.RUNNING,
    JobStatus.WAITING_SINGLEFLIGHT,
)
_MAX_SEEN_SHAS = 64


class StaleFencingError(Exception):
    pass


@dataclass(frozen=True)
class FencingDecision:
    pr_number: int
    head_sha: str
    fencing_token: int
    superseded_jobs: int
    superseded_drafts: int
    stale_incoming: bool = False


def parse_optional_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def build_ci_action_draft_fields(job: BackgroundJob, result_json: dict[str, Any]) -> tuple[str, str]:
    payload = job.payload_json or {}
    workflow_name = str(payload.get("workflow_name") or "CI")
    sha_suffix = f" ({job.head_sha[:8]})" if job.head_sha else ""
    pr_prefix = f"PR #{job.pr_number} " if job.pr_number is not None else ""
    title = f"{pr_prefix}CI Triage: {workflow_name}{sha_suffix}"
    content = str(result_json.get("root_cause") or result_json.get("failure_summary") or "").strip()
    return title, content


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


def _release_superseded_singleflight_groups(db: Session, group_ids: set[uuid.UUID], reason: str, now: datetime) -> None:
    for group_id in group_ids:
        group = db.get(SingleflightGroup, group_id)
        if group is None or group.status != SingleflightStatus.RUNNING:
            continue
        group.status = SingleflightStatus.FAILED
        group.completed_at = now
        db.query(BackgroundJob).filter(
            BackgroundJob.singleflight_group_id == group_id,
            BackgroundJob.status == JobStatus.WAITING_SINGLEFLIGHT,
        ).update(
            {
                BackgroundJob.status: JobStatus.QUEUED,
                BackgroundJob.singleflight_group_id: None,
                BackgroundJob.singleflight_role: None,
                BackgroundJob.available_at: now,
                BackgroundJob.last_error: f"Singleflight leader superseded: {reason[:240]}",
            },
            synchronize_session="fetch",
        )


def _append_seen_sha(existing: list[str] | None, previous_sha: str) -> list[str]:
    updated = [sha for sha in (existing or []) if sha != previous_sha]
    updated.append(previous_sha)
    if len(updated) > _MAX_SEEN_SHAS:
        updated = updated[-_MAX_SEEN_SHAS:]
    return updated


def advance_pr_head_and_supersede(
    db: Session,
    *,
    repo_id: uuid.UUID,
    pr_number: int,
    head_sha: str,
    authoritative: bool = True,
    cancelled: bool = False,
) -> FencingDecision:
    normalized_sha = head_sha.strip()
    now = datetime.now(timezone.utc)

    if _supports_row_locks(db):
        # Fast path for unseen PRs avoids PostgreSQL SAVEPOINT subtransaction contention under burst load.
        inserted_row = db.execute(
            text(
                """
                INSERT INTO pr_head_states (id, repo_id, pr_number, latest_head_sha, fencing_token, seen_shas, updated_at)
                VALUES (:id, :repo_id, :pr_number, :sha, 1, CAST(:seen_shas AS JSON), :now)
                ON CONFLICT (repo_id, pr_number) DO NOTHING
                RETURNING fencing_token
                """
            ),
            {
                "id": uuid.uuid4(),
                "repo_id": repo_id,
                "pr_number": pr_number,
                "sha": normalized_sha,
                "seen_shas": json.dumps([]),
                "now": now,
            },
        ).one_or_none()
        if inserted_row is not None:
            return FencingDecision(
                pr_number=pr_number,
                head_sha=normalized_sha,
                fencing_token=int(inserted_row.fencing_token),
                superseded_jobs=0,
                superseded_drafts=0,
                stale_incoming=cancelled,
            )

    state = _load_pr_head_state(db, repo_id=repo_id, pr_number=pr_number, lock_row=True)
    if state is None:
        try:
            with db.begin_nested():
                state = PRHeadState(
                    repo_id=repo_id,
                    pr_number=pr_number,
                    latest_head_sha=normalized_sha,
                    fencing_token=1,
                    seen_shas=[],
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
                stale_incoming=cancelled,
            )
        except IntegrityError:
            state = _load_pr_head_state(db, repo_id=repo_id, pr_number=pr_number, lock_row=True)
            if state is None:
                raise

    if state.latest_head_sha == normalized_sha:
        return FencingDecision(
            pr_number=pr_number,
            head_sha=normalized_sha,
            fencing_token=int(state.fencing_token),
            superseded_jobs=0,
            superseded_drafts=0,
            stale_incoming=cancelled,
        )

    prior_shas = list(state.seen_shas or [])
    if cancelled or (not authoritative and normalized_sha in prior_shas):
        # Never regress latest_head_sha on cancelled CI runs or out-of-order stale SHAs.
        return FencingDecision(
            pr_number=pr_number,
            head_sha=state.latest_head_sha,
            fencing_token=int(state.fencing_token),
            superseded_jobs=0,
            superseded_drafts=0,
            stale_incoming=True,
        )

    previous_sha = state.latest_head_sha
    new_token = int(state.fencing_token) + 1
    state.seen_shas = _append_seen_sha(prior_shas, previous_sha)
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
    aborted_leader_groups: set[uuid.UUID] = set()
    for stale_job in stale_jobs:
        if stale_job.singleflight_role == SingleflightRole.LEADER and stale_job.singleflight_group_id is not None:
            aborted_leader_groups.add(stale_job.singleflight_group_id)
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

    if aborted_leader_groups:
        _release_superseded_singleflight_groups(db, aborted_leader_groups, reason, now)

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
        if parse_optional_int(meta.get("pr_number")) == pr_number:
            draft.status = "superseded"
            draft.error_message = reason
            superseded_drafts += 1

    db.flush()
    return FencingDecision(
        pr_number=pr_number,
        head_sha=normalized_sha,
        fencing_token=new_token,
        superseded_jobs=superseded_jobs,
        superseded_drafts=superseded_drafts,
        stale_incoming=False,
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
    if pr_number is None:
        return
    state = _load_pr_head_state(db, repo_id=repo_id, pr_number=pr_number, lock_row=lock_row)
    if state is None:
        if head_sha and fencing_token is not None:
            raise StaleFencingError(f"No PRHeadState found for PR #{pr_number}")
        return
    if head_sha is None or fencing_token is None:
        raise StaleFencingError(
            f"PR #{pr_number} requires current head_sha={state.latest_head_sha} and fencing_token={state.fencing_token}"
        )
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
    expected_worker_id: str | None = None,
) -> tuple[AnalysisResult | None, ActionDraft | None]:
    now = datetime.now(timezone.utc)
    job_query = db.query(BackgroundJob).filter(BackgroundJob.id == job.id)
    if _supports_row_locks(db):
        job_query = job_query.with_for_update()
    current_job = job_query.one_or_none()
    if current_job is None:
        return None, None

    if current_job.status == JobStatus.SUPERSEDED:
        return None, None

    # Enforce active lease ownership when a worker/fanout owner is specified so a
    # zombie worker after lease reclaim cannot write duplicate results or clobber a new owner.
    if current_job.status != JobStatus.RUNNING:
        if expected_worker_id is not None:
            return None, None
        if current_job.status in {JobStatus.COMPLETED, JobStatus.DLQ, JobStatus.CANCELLED}:
            return None, None
    if expected_worker_id is not None and current_job.worker_id != expected_worker_id:
        return None, None

    try:
        if current_job.pr_number is not None and current_job.head_sha and current_job.fencing_token is not None:
            assert_fencing_current(
                db,
                repo_id=current_job.repo_id,
                pr_number=current_job.pr_number,
                head_sha=current_job.head_sha,
                fencing_token=current_job.fencing_token,
                lock_row=True,
            )
    except StaleFencingError as exc:
        stale_filters = [BackgroundJob.id == current_job.id, BackgroundJob.status == current_job.status]
        if expected_worker_id is not None:
            stale_filters.append(BackgroundJob.worker_id == expected_worker_id)
        updated = (
            db.query(BackgroundJob)
            .filter(*stale_filters)
            .update(
                {
                    BackgroundJob.status: JobStatus.SUPERSEDED,
                    BackgroundJob.worker_id: None,
                    BackgroundJob.lease_expires_at: None,
                    BackgroundJob.completed_at: now,
                    BackgroundJob.last_error: str(exc),
                },
                synchronize_session=False,
            )
        )
        if updated == 1:
            append_stream_event(
                db,
                stream_key=f"job:{current_job.id}",
                event_type="job.superseded",
                payload={
                    "job_id": str(current_job.id),
                    "status": JobStatus.SUPERSEDED,
                    "pr_number": current_job.pr_number,
                    "head_sha": current_job.head_sha,
                    "fencing_token": current_job.fencing_token,
                    "reason": str(exc),
                },
                commit=False,
            )
            db.commit()
            db.refresh(job)
        else:
            db.rollback()
        return None, None

    target_type = "workflow_run" if current_job.workflow_run_id else "pull_request"
    target_id = current_job.workflow_run_id or current_job.id
    analysis = AnalysisResult(
        target_type=target_type,
        target_id=target_id,
        analysis_type=analysis_type,
        input_snapshot={
            "job_id": str(current_job.id),
            "delivery_id": current_job.delivery_id,
            "pr_number": current_job.pr_number,
            "head_sha": current_job.head_sha,
            "fencing_token": current_job.fencing_token,
            "error_fingerprint": current_job.error_fingerprint,
            "singleflight_role": current_job.singleflight_role,
        },
        result_json=result_json,
        model_name=model_name,
        head_sha=current_job.head_sha,
        fencing_token=current_job.fencing_token,
        error_fingerprint=current_job.error_fingerprint,
    )
    db.add(analysis)
    db.flush()

    default_title, default_content = build_ci_action_draft_fields(current_job, result_json)
    final_title = draft_title.strip() or default_title
    final_content = draft_content.strip() or default_content

    draft: ActionDraft | None = None
    if create_draft and final_content:
        draft = ActionDraft(
            repo_id=current_job.repo_id,
            draft_type="pr_comment",
            target_type="pull_request",
            target_id=current_job.workflow_run_id,
            title=final_title,
            content=final_content,
            risk_level="medium",
            status="pending_confirmation",
            head_sha=current_job.head_sha,
            fencing_token=current_job.fencing_token,
            meta={
                "pr_number": current_job.pr_number,
                "head_sha": current_job.head_sha,
                "job_id": str(current_job.id),
                "analysis_id": str(analysis.id),
            },
        )
        db.add(draft)
        db.flush()

    cas_filters = [BackgroundJob.id == current_job.id, BackgroundJob.status == current_job.status]
    if expected_worker_id is not None:
        cas_filters.append(BackgroundJob.worker_id == expected_worker_id)
    updated = (
        db.query(BackgroundJob)
        .filter(*cas_filters)
        .update(
            {
                BackgroundJob.status: JobStatus.COMPLETED,
                BackgroundJob.result_json: result_json,
                BackgroundJob.analysis_result_id: analysis.id,
                BackgroundJob.worker_id: None,
                BackgroundJob.lease_expires_at: None,
                BackgroundJob.completed_at: now,
            },
            synchronize_session=False,
        )
    )
    if updated != 1:
        # Another worker won ownership or a new SHA superseded this job mid-flight.
        db.rollback()
        return None, None

    append_stream_event(
        db,
        stream_key=f"job:{current_job.id}",
        event_type="job.completed",
        payload={
            "job_id": str(current_job.id),
            "status": JobStatus.COMPLETED,
            "analysis_id": str(analysis.id),
            "draft_id": str(draft.id) if draft is not None else None,
            "pr_number": current_job.pr_number,
            "head_sha": current_job.head_sha,
            "fencing_token": current_job.fencing_token,
            "error_fingerprint": current_job.error_fingerprint,
            "singleflight_role": current_job.singleflight_role,
        },
        commit=False,
    )
    db.commit()
    db.refresh(analysis)
    db.refresh(job)
    if draft is not None:
        db.refresh(draft)
    return analysis, draft
