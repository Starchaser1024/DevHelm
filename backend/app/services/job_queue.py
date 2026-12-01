from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.models import BackgroundJob, JobStatus, SingleflightGroup, SingleflightRole, SingleflightStatus
from app.services.fencing import build_ci_action_draft_fields, persist_fenced_job_outcome
from app.services.singleflight import fail_singleflight_leader_and_release_followers
from app.services.sse_stream import append_stream_event


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass(frozen=True)
class ReapReport:
    requeued: int
    moved_to_dlq: int
    released_followers: int


def _supports_skip_locked(db: Session) -> bool:
    bind = db.get_bind()
    return bind is not None and bind.dialect.name == "postgresql"


class FairJobQueue:
    """Stateless multi-worker queue with per-repo fair scheduling, leases, and DLQ."""

    def __init__(self, *, per_repo_max_inflight: int | None = None) -> None:
        self.per_repo_max_inflight = max(
            1,
            int(per_repo_max_inflight if per_repo_max_inflight is not None else settings.worker_per_repo_max_inflight),
        )
        self._dispatch_seq = 0
        self._repo_last_seq: dict[uuid.UUID, int] = {}

    def _select_fair_repo_order(self, db: Session, now: datetime) -> list[uuid.UUID]:
        queued_repos = [
            row[0]
            for row in db.query(BackgroundJob.repo_id)
            .filter(
                BackgroundJob.status == JobStatus.QUEUED,
                BackgroundJob.available_at <= now,
            )
            .distinct()
            .all()
        ]
        if not queued_repos:
            return []

        inflight_rows = (
            db.query(BackgroundJob.repo_id, func.count(BackgroundJob.id))
            .filter(BackgroundJob.status == JobStatus.RUNNING)
            .group_by(BackgroundJob.repo_id)
            .all()
        )
        inflight_map = {repo_id: int(count) for repo_id, count in inflight_rows}

        eligible = [
            repo_id for repo_id in queued_repos if inflight_map.get(repo_id, 0) < self.per_repo_max_inflight
        ]
        # Prefer repos with fewer active jobs first, then least-recently-dispatched repo.
        eligible.sort(key=lambda rid: (inflight_map.get(rid, 0), self._repo_last_seq.get(rid, 0), str(rid)))
        return eligible

    def claim_next_job(
        self,
        db: Session,
        *,
        worker_id: str,
        lease_ttl_seconds: float | None = None,
    ) -> BackgroundJob | None:
        ttl = max(1.0, float(lease_ttl_seconds if lease_ttl_seconds is not None else settings.worker_lease_ttl_seconds))
        now = datetime.now(timezone.utc)
        lease_expires_at = now + timedelta(seconds=ttl)

        repo_order = self._select_fair_repo_order(db, now)
        if not repo_order:
            return None

        use_skip_locked = _supports_skip_locked(db)

        for repo_id in repo_order:
            if use_skip_locked:
                candidate = (
                    db.query(BackgroundJob)
                    .filter(
                        BackgroundJob.repo_id == repo_id,
                        BackgroundJob.status == JobStatus.QUEUED,
                        BackgroundJob.available_at <= now,
                    )
                    .order_by(BackgroundJob.priority.asc(), BackgroundJob.created_at.asc())
                    .with_for_update(skip_locked=True)
                    .first()
                )
                if candidate is None:
                    continue
                candidate.status = JobStatus.RUNNING
                candidate.worker_id = worker_id
                candidate.attempts = int(candidate.attempts) + 1
                candidate.lease_expires_at = lease_expires_at
                candidate.heartbeat_at = now
                if candidate.started_at is None:
                    candidate.started_at = now
                db.commit()
                db.refresh(candidate)
                self._mark_dispatched(repo_id)
                return candidate

            candidates = (
                db.query(BackgroundJob.id)
                .filter(
                    BackgroundJob.repo_id == repo_id,
                    BackgroundJob.status == JobStatus.QUEUED,
                    BackgroundJob.available_at <= now,
                )
                .order_by(BackgroundJob.priority.asc(), BackgroundJob.created_at.asc())
                .limit(5)
                .all()
            )
            for (job_id,) in candidates:
                updated = (
                    db.query(BackgroundJob)
                    .filter(
                        BackgroundJob.id == job_id,
                        BackgroundJob.status == JobStatus.QUEUED,
                        BackgroundJob.available_at <= now,
                    )
                    .update(
                        {
                            BackgroundJob.status: JobStatus.RUNNING,
                            BackgroundJob.worker_id: worker_id,
                            BackgroundJob.attempts: BackgroundJob.attempts + 1,
                            BackgroundJob.lease_expires_at: lease_expires_at,
                            BackgroundJob.heartbeat_at: now,
                            BackgroundJob.started_at: func.coalesce(BackgroundJob.started_at, now),
                        },
                        synchronize_session=False,
                    )
                )
                db.commit()
                if updated == 1:
                    claimed = db.get(BackgroundJob, job_id)
                    if claimed is not None:
                        self._mark_dispatched(repo_id)
                        return claimed

        return None

    def _mark_dispatched(self, repo_id: uuid.UUID) -> None:
        self._dispatch_seq += 1
        self._repo_last_seq[repo_id] = self._dispatch_seq

    def renew_lease(
        self,
        db: Session,
        *,
        job_id: uuid.UUID,
        worker_id: str,
        lease_ttl_seconds: float | None = None,
    ) -> bool:
        ttl = max(1.0, float(lease_ttl_seconds if lease_ttl_seconds is not None else settings.worker_lease_ttl_seconds))
        now = datetime.now(timezone.utc)
        new_expiry = now + timedelta(seconds=ttl)
        updated = (
            db.query(BackgroundJob)
            .filter(
                BackgroundJob.id == job_id,
                BackgroundJob.status == JobStatus.RUNNING,
                BackgroundJob.worker_id == worker_id,
            )
            .update(
                {
                    BackgroundJob.lease_expires_at: new_expiry,
                    BackgroundJob.heartbeat_at: now,
                },
                synchronize_session=False,
            )
        )
        db.commit()
        return updated == 1

    def reclaim_expired_leases(
        self,
        db: Session,
        *,
        retry_backoff_seconds: float = 0.25,
    ) -> ReapReport:
        now = datetime.now(timezone.utc)
        expired_jobs = (
            db.query(BackgroundJob)
            .filter(
                BackgroundJob.status == JobStatus.RUNNING,
                BackgroundJob.lease_expires_at.is_not(None),
                BackgroundJob.lease_expires_at < now,
            )
            .all()
        )
        requeued = 0
        moved_to_dlq = 0
        released_followers = 0

        # Sweep WAITING_SINGLEFLIGHT followers whose group completed, failed, expired,
        # or lost its leader to a terminal state (e.g. PR SHA supersede / cancellation).
        stranded_followers = (
            db.query(BackgroundJob)
            .filter(
                BackgroundJob.status == JobStatus.WAITING_SINGLEFLIGHT,
                BackgroundJob.singleflight_group_id.is_not(None),
            )
            .limit(100)
            .all()
        )
        reaper_lease_expiry = now + timedelta(seconds=max(1.0, float(settings.worker_lease_ttl_seconds)))
        for follower in stranded_followers:
            group = db.get(SingleflightGroup, follower.singleflight_group_id)
            if group is None or group.status == SingleflightStatus.FAILED:
                follower.status = JobStatus.QUEUED
                follower.singleflight_group_id = None
                follower.singleflight_role = None
                follower.available_at = now
                db.commit()
                released_followers += 1
            elif group.status == SingleflightStatus.RUNNING:
                leader = db.get(BackgroundJob, group.leader_job_id) if group.leader_job_id else None
                leader_dead = leader is None or leader.status in {
                    JobStatus.SUPERSEDED,
                    JobStatus.CANCELLED,
                    JobStatus.DLQ,
                    JobStatus.COMPLETED,
                }
                if leader_dead or _as_utc(group.expires_at) <= now:
                    released_followers += fail_singleflight_leader_and_release_followers(
                        db,
                        group_id=group.id,
                        error_message="Singleflight leader terminated or window expired",
                    )
            elif group.status == SingleflightStatus.COMPLETED and group.result_json is not None:
                reaper_owner = f"sf-reaper-{group.id.hex[:8]}"
                claimed = (
                    db.query(BackgroundJob)
                    .filter(
                        BackgroundJob.id == follower.id,
                        BackgroundJob.status == JobStatus.WAITING_SINGLEFLIGHT,
                    )
                    .update(
                        {
                            BackgroundJob.status: JobStatus.RUNNING,
                            BackgroundJob.worker_id: reaper_owner,
                            BackgroundJob.lease_expires_at: reaper_lease_expiry,
                            BackgroundJob.heartbeat_at: now,
                        },
                        synchronize_session=False,
                    )
                )
                db.commit()
                if claimed != 1:
                    continue
                result_copy = dict(group.result_json)
                f_title, f_content = build_ci_action_draft_fields(follower, result_copy)
                analysis, _draft = persist_fenced_job_outcome(
                    db,
                    job=follower,
                    result_json=result_copy,
                    model_name=group.model_name,
                    create_draft=bool((follower.payload_json or {}).get("create_action_draft", False)),
                    draft_title=f_title,
                    draft_content=f_content,
                    expected_worker_id=reaper_owner,
                )
                if analysis is not None:
                    db.query(SingleflightGroup).filter(SingleflightGroup.id == group.id).update(
                        {SingleflightGroup.saved_llm_calls: SingleflightGroup.saved_llm_calls + 1},
                        synchronize_session=False,
                    )
                    db.commit()

        if not expired_jobs:
            return ReapReport(requeued=requeued, moved_to_dlq=moved_to_dlq, released_followers=released_followers)

        for job in expired_jobs:
            stale_worker = job.worker_id
            if int(job.attempts) < int(job.max_attempts):
                delay = retry_backoff_seconds * (2 ** max(0, int(job.attempts) - 1))
                updated = (
                    db.query(BackgroundJob)
                    .filter(
                        BackgroundJob.id == job.id,
                        BackgroundJob.status == JobStatus.RUNNING,
                        BackgroundJob.lease_expires_at < now,
                    )
                    .update(
                        {
                            BackgroundJob.status: JobStatus.QUEUED,
                            BackgroundJob.worker_id: None,
                            BackgroundJob.lease_expires_at: None,
                            BackgroundJob.available_at: now + timedelta(seconds=delay),
                            BackgroundJob.last_error: f"Lease expired on worker {stale_worker}; requeued",
                        },
                        synchronize_session=False,
                    )
                )
                if updated == 1:
                    append_stream_event(
                        db,
                        stream_key=f"job:{job.id}",
                        event_type="job.reclaimed",
                        payload={
                            "job_id": str(job.id),
                            "stale_worker": stale_worker,
                            "attempts": int(job.attempts),
                            "max_attempts": int(job.max_attempts),
                        },
                        commit=False,
                    )
                    db.commit()
                    requeued += 1
            else:
                reason = f"Lease expired on worker {stale_worker} after {job.attempts}/{job.max_attempts} attempts"
                updated = (
                    db.query(BackgroundJob)
                    .filter(
                        BackgroundJob.id == job.id,
                        BackgroundJob.status == JobStatus.RUNNING,
                        BackgroundJob.lease_expires_at < now,
                    )
                    .update(
                        {
                            BackgroundJob.status: JobStatus.DLQ,
                            BackgroundJob.worker_id: None,
                            BackgroundJob.lease_expires_at: None,
                            BackgroundJob.completed_at: now,
                            BackgroundJob.last_error: reason,
                            BackgroundJob.dlq_reason: reason,
                        },
                        synchronize_session=False,
                    )
                )
                if updated == 1:
                    append_stream_event(
                        db,
                        stream_key=f"job:{job.id}",
                        event_type="job.dlq",
                        payload={"job_id": str(job.id), "reason": reason},
                        commit=False,
                    )
                    db.commit()
                    moved_to_dlq += 1
                    if job.singleflight_role == SingleflightRole.LEADER and job.singleflight_group_id is not None:
                        released_followers += fail_singleflight_leader_and_release_followers(
                            db,
                            group_id=job.singleflight_group_id,
                            error_message=reason,
                        )

        return ReapReport(requeued=requeued, moved_to_dlq=moved_to_dlq, released_followers=released_followers)

    def handle_job_failure(
        self,
        db: Session,
        *,
        job_id: uuid.UUID,
        worker_id: str,
        error_message: str,
        retry_after_seconds: float | None = None,
    ) -> str:
        now = datetime.now(timezone.utc)
        job = db.get(BackgroundJob, job_id)
        if job is None:
            return "missing"
        if job.status != JobStatus.RUNNING or job.worker_id != worker_id:
            # Ignore stale failures from zombie workers whose lease was already reclaimed or superseded.
            return "lease_lost"

        if int(job.attempts) < int(job.max_attempts):
            exp_delay = settings.upstream_backoff_base_seconds * (2 ** max(0, int(job.attempts) - 1))
            delay = max(float(retry_after_seconds or 0.0), exp_delay, 0.05)
            updated = (
                db.query(BackgroundJob)
                .filter(
                    BackgroundJob.id == job.id,
                    BackgroundJob.status == JobStatus.RUNNING,
                    BackgroundJob.worker_id == worker_id,
                )
                .update(
                    {
                        BackgroundJob.status: JobStatus.QUEUED,
                        BackgroundJob.worker_id: None,
                        BackgroundJob.lease_expires_at: None,
                        BackgroundJob.available_at: now + timedelta(seconds=delay),
                        BackgroundJob.last_error: error_message[:1000],
                    },
                    synchronize_session=False,
                )
            )
            if updated != 1:
                db.rollback()
                return "lease_lost"
            append_stream_event(
                db,
                stream_key=f"job:{job.id}",
                event_type="job.retry_scheduled",
                payload={
                    "job_id": str(job.id),
                    "worker_id": worker_id,
                    "attempts": int(job.attempts),
                    "max_attempts": int(job.max_attempts),
                    "retry_delay_seconds": round(delay, 3),
                    "error": error_message[:300],
                },
                commit=False,
            )
            db.commit()
            return JobStatus.QUEUED

        reason = f"Exhausted {job.attempts}/{job.max_attempts} attempts: {error_message[:600]}"
        updated = (
            db.query(BackgroundJob)
            .filter(
                BackgroundJob.id == job.id,
                BackgroundJob.status == JobStatus.RUNNING,
                BackgroundJob.worker_id == worker_id,
            )
            .update(
                {
                    BackgroundJob.status: JobStatus.DLQ,
                    BackgroundJob.worker_id: None,
                    BackgroundJob.lease_expires_at: None,
                    BackgroundJob.completed_at: now,
                    BackgroundJob.last_error: error_message[:1000],
                    BackgroundJob.dlq_reason: reason,
                },
                synchronize_session=False,
            )
        )
        if updated != 1:
            db.rollback()
            return "lease_lost"
        append_stream_event(
            db,
            stream_key=f"job:{job.id}",
            event_type="job.dlq",
            payload={"job_id": str(job.id), "reason": reason},
            commit=False,
        )
        db.commit()

        if job.singleflight_role == SingleflightRole.LEADER and job.singleflight_group_id is not None:
            fail_singleflight_leader_and_release_followers(
                db,
                group_id=job.singleflight_group_id,
                error_message=reason,
            )
        return JobStatus.DLQ


def get_queue_metrics(db: Session) -> dict[str, Any]:
    rows = db.query(BackgroundJob.status, func.count(BackgroundJob.id)).group_by(BackgroundJob.status).all()
    counts = {str(status_val): int(cnt) for status_val, cnt in rows}
    return {
        "total": sum(counts.values()),
        "queued": counts.get(JobStatus.QUEUED, 0),
        "running": counts.get(JobStatus.RUNNING, 0),
        "waiting_singleflight": counts.get(JobStatus.WAITING_SINGLEFLIGHT, 0),
        "completed": counts.get(JobStatus.COMPLETED, 0),
        "superseded": counts.get(JobStatus.SUPERSEDED, 0),
        "dlq": counts.get(JobStatus.DLQ, 0),
        "cancelled": counts.get(JobStatus.CANCELLED, 0),
    }
