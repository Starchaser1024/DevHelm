from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.models import (
    BackgroundJob,
    JobStatus,
    SingleflightGroup,
    SingleflightRole,
    SingleflightStatus,
)
from app.services.fencing import build_ci_action_draft_fields, persist_fenced_job_outcome


@dataclass(frozen=True)
class SingleflightAcquisition:
    role: Literal["leader", "follower_wait", "follower_cached"]
    group_id: uuid.UUID
    result_json: dict[str, Any] | None = None
    model_name: str | None = None


@dataclass(frozen=True)
class FanoutOutcome:
    leader_completed: bool
    leader_superseded: bool
    followers_completed: int
    followers_superseded: int


def _supports_row_locks(db: Session) -> bool:
    bind = db.get_bind()
    return bind is not None and bind.dialect.name == "postgresql"


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def acquire_or_join_singleflight(
    db: Session,
    *,
    job: BackgroundJob,
    fingerprint: str,
    canonical_signature: str,
    window_seconds: int | None = None,
    worker_id: str | None = None,
) -> SingleflightAcquisition:
    window_sec = max(1, int(window_seconds if window_seconds is not None else settings.singleflight_window_seconds))
    now = datetime.now(timezone.utc)
    bucket = int(now.timestamp()) // window_sec
    expires_at = now + timedelta(seconds=window_sec)
    claim_owner = worker_id or job.worker_id or f"sf-worker-{job.id.hex[:8]}"
    lease_expiry = now + timedelta(seconds=max(1.0, float(settings.worker_lease_ttl_seconds)))

    for _attempt in range(3):
        query = (
            db.query(SingleflightGroup)
            .filter(
                SingleflightGroup.error_fingerprint == fingerprint,
                SingleflightGroup.status.in_((SingleflightStatus.RUNNING, SingleflightStatus.COMPLETED)),
                SingleflightGroup.expires_at > now,
            )
            .order_by(SingleflightGroup.created_at.desc())
        )
        if _supports_row_locks(db):
            query = query.with_for_update()
        group = query.first()

        if group is None:
            try:
                with db.begin_nested():
                    group = SingleflightGroup(
                        error_fingerprint=fingerprint,
                        window_bucket=bucket,
                        normalized_signature=canonical_signature[:4000],
                        leader_job_id=job.id,
                        status=SingleflightStatus.RUNNING,
                        hit_count=1,
                        saved_llm_calls=0,
                        expires_at=expires_at,
                    )
                    db.add(group)
                    db.flush()
                job.error_fingerprint = fingerprint
                job.singleflight_group_id = group.id
                job.singleflight_role = SingleflightRole.LEADER
                db.commit()
                return SingleflightAcquisition(role="leader", group_id=group.id)
            except IntegrityError:
                bucket_query = db.query(SingleflightGroup).filter(
                    SingleflightGroup.error_fingerprint == fingerprint,
                    SingleflightGroup.window_bucket == bucket,
                )
                if _supports_row_locks(db):
                    bucket_query = bucket_query.with_for_update()
                existing = bucket_query.one_or_none()
                if existing is None:
                    continue
                if existing.status == SingleflightStatus.FAILED or _as_utc(existing.expires_at) <= now:
                    existing.leader_job_id = job.id
                    existing.status = SingleflightStatus.RUNNING
                    existing.normalized_signature = canonical_signature[:4000]
                    existing.result_json = None
                    existing.model_name = None
                    existing.completed_at = None
                    existing.expires_at = expires_at
                    existing.hit_count = int(existing.hit_count) + 1
                    job.error_fingerprint = fingerprint
                    job.singleflight_group_id = existing.id
                    job.singleflight_role = SingleflightRole.LEADER
                    db.commit()
                    return SingleflightAcquisition(role="leader", group_id=existing.id)
                group = existing

        # A reclaimed leader retrying its own job must continue as leader, never wait on itself.
        if group.status == SingleflightStatus.RUNNING and group.leader_job_id == job.id:
            job.error_fingerprint = fingerprint
            job.singleflight_group_id = group.id
            job.singleflight_role = SingleflightRole.LEADER
            db.commit()
            return SingleflightAcquisition(role="leader", group_id=group.id)

        if group.status == SingleflightStatus.COMPLETED and group.result_json is not None:
            db.query(SingleflightGroup).filter(SingleflightGroup.id == group.id).update(
                {
                    SingleflightGroup.hit_count: SingleflightGroup.hit_count + 1,
                    SingleflightGroup.saved_llm_calls: SingleflightGroup.saved_llm_calls + 1,
                },
                synchronize_session=False,
            )
            job.error_fingerprint = fingerprint
            job.singleflight_group_id = group.id
            job.singleflight_role = SingleflightRole.FOLLOWER
            db.commit()
            return SingleflightAcquisition(
                role="follower_cached",
                group_id=group.id,
                result_json=dict(group.result_json),
                model_name=group.model_name,
            )

        db.query(SingleflightGroup).filter(SingleflightGroup.id == group.id).update(
            {SingleflightGroup.hit_count: SingleflightGroup.hit_count + 1},
            synchronize_session=False,
        )
        job.error_fingerprint = fingerprint
        job.singleflight_group_id = group.id
        job.singleflight_role = SingleflightRole.FOLLOWER
        job.status = JobStatus.WAITING_SINGLEFLIGHT
        job.worker_id = None
        job.lease_expires_at = None
        db.commit()

        # Re-check group state after committing WAITING_SINGLEFLIGHT to close the
        # lost-wakeup window when the leader finishes fanout concurrently.
        refreshed = db.get(SingleflightGroup, group.id)
        if refreshed is not None and refreshed.status == SingleflightStatus.COMPLETED and refreshed.result_json is not None:
            claimed_late = (
                db.query(BackgroundJob)
                .filter(
                    BackgroundJob.id == job.id,
                    BackgroundJob.status == JobStatus.WAITING_SINGLEFLIGHT,
                )
                .update(
                    {
                        BackgroundJob.status: JobStatus.RUNNING,
                        BackgroundJob.worker_id: claim_owner,
                        BackgroundJob.lease_expires_at: lease_expiry,
                        BackgroundJob.heartbeat_at: now,
                    },
                    synchronize_session=False,
                )
            )
            if claimed_late == 1:
                db.query(SingleflightGroup).filter(SingleflightGroup.id == group.id).update(
                    {SingleflightGroup.saved_llm_calls: SingleflightGroup.saved_llm_calls + 1},
                    synchronize_session=False,
                )
                db.commit()
                return SingleflightAcquisition(
                    role="follower_cached",
                    group_id=group.id,
                    result_json=dict(refreshed.result_json),
                    model_name=refreshed.model_name,
                )
            db.commit()
        return SingleflightAcquisition(role="follower_wait", group_id=group.id)

    raise RuntimeError(f"Failed to coordinate singleflight group for fingerprint {fingerprint}")


def complete_singleflight_leader_and_fanout(
    db: Session,
    *,
    leader_job: BackgroundJob,
    group_id: uuid.UUID,
    result_json: dict[str, Any],
    model_name: str | None,
    analysis_type: str = "ci_debug",
    create_draft: bool = False,
    draft_title: str = "",
    draft_content: str = "",
    leader_worker_id: str | None = None,
) -> FanoutOutcome:
    now = datetime.now(timezone.utc)
    group = db.get(SingleflightGroup, group_id)
    if group is not None:
        group.status = SingleflightStatus.COMPLETED
        group.result_json = result_json
        group.model_name = model_name
        group.completed_at = now
        db.commit()

    leader_title, leader_content = build_ci_action_draft_fields(leader_job, result_json)
    leader_analysis, _leader_draft = persist_fenced_job_outcome(
        db,
        job=leader_job,
        result_json=result_json,
        model_name=model_name,
        analysis_type=analysis_type,
        create_draft=create_draft,
        draft_title=draft_title or leader_title,
        draft_content=draft_content or leader_content,
        expected_worker_id=leader_worker_id,
    )

    waiting_followers = (
        db.query(BackgroundJob)
        .filter(
            BackgroundJob.singleflight_group_id == group_id,
            BackgroundJob.status == JobStatus.WAITING_SINGLEFLIGHT,
            BackgroundJob.id != leader_job.id,
        )
        .all()
    )

    fanout_owner = f"sf-fanout-{group_id.hex[:8]}"
    lease_expiry = now + timedelta(seconds=max(1.0, float(settings.worker_lease_ttl_seconds)))
    followers_completed = 0
    followers_superseded = 0
    for follower in waiting_followers:
        # Claim each waiting follower via CAS with a bounded lease so concurrent reaper sweeps
        # cannot double-fanout and a mid-fanout SIGKILL never leaves an infinite-lease running row.
        claimed = (
            db.query(BackgroundJob)
            .filter(
                BackgroundJob.id == follower.id,
                BackgroundJob.status == JobStatus.WAITING_SINGLEFLIGHT,
            )
            .update(
                {
                    BackgroundJob.status: JobStatus.RUNNING,
                    BackgroundJob.worker_id: fanout_owner,
                    BackgroundJob.lease_expires_at: lease_expiry,
                    BackgroundJob.heartbeat_at: now,
                },
                synchronize_session=False,
            )
        )
        db.commit()
        if claimed != 1:
            continue
        follower_create_draft = bool((follower.payload_json or {}).get("create_action_draft", create_draft))
        f_title, f_content = build_ci_action_draft_fields(follower, result_json)
        analysis, _draft = persist_fenced_job_outcome(
            db,
            job=follower,
            result_json=result_json,
            model_name=model_name,
            analysis_type=analysis_type,
            create_draft=follower_create_draft,
            draft_title=f_title,
            draft_content=f_content,
            expected_worker_id=fanout_owner,
        )
        if analysis is not None:
            followers_completed += 1
        else:
            followers_superseded += 1

    if group is not None and followers_completed > 0:
        db.query(SingleflightGroup).filter(SingleflightGroup.id == group_id).update(
            {SingleflightGroup.saved_llm_calls: SingleflightGroup.saved_llm_calls + followers_completed},
            synchronize_session=False,
        )
        db.commit()

    return FanoutOutcome(
        leader_completed=leader_analysis is not None,
        leader_superseded=leader_analysis is None,
        followers_completed=followers_completed,
        followers_superseded=followers_superseded,
    )


def fail_singleflight_leader_and_release_followers(
    db: Session,
    *,
    group_id: uuid.UUID,
    error_message: str,
) -> int:
    now = datetime.now(timezone.utc)
    group = db.get(SingleflightGroup, group_id)
    if group is not None and group.status == SingleflightStatus.RUNNING:
        group.status = SingleflightStatus.FAILED
        group.completed_at = now

    released = (
        db.query(BackgroundJob)
        .filter(
            BackgroundJob.singleflight_group_id == group_id,
            BackgroundJob.status == JobStatus.WAITING_SINGLEFLIGHT,
        )
        .update(
            {
                BackgroundJob.status: JobStatus.QUEUED,
                BackgroundJob.singleflight_group_id: None,
                BackgroundJob.singleflight_role: None,
                BackgroundJob.available_at: now,
                BackgroundJob.last_error: f"Singleflight leader failed: {error_message[:300]}",
            },
            synchronize_session="fetch",
        )
    )
    db.commit()
    return int(released)


def get_singleflight_metrics(db: Session) -> dict[str, Any]:
    total_groups = db.query(func.count(SingleflightGroup.id)).scalar() or 0
    completed_groups = (
        db.query(func.count(SingleflightGroup.id))
        .filter(SingleflightGroup.status == SingleflightStatus.COMPLETED)
        .scalar()
        or 0
    )
    total_hits = db.query(func.coalesce(func.sum(SingleflightGroup.hit_count), 0)).scalar() or 0
    total_saved = db.query(func.coalesce(func.sum(SingleflightGroup.saved_llm_calls), 0)).scalar() or 0
    dedup_ratio = round((total_saved / total_hits), 4) if total_hits > 0 else 0.0
    return {
        "total_groups": int(total_groups),
        "completed_groups": int(completed_groups),
        "total_hits": int(total_hits),
        "saved_llm_calls": int(total_saved),
        "dedup_ratio": dedup_ratio,
    }
