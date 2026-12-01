from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app.db.models import BackgroundJob, JobStatus
from app.db.session import SessionLocal, get_db
from app.services.job_queue import get_queue_metrics
from app.services.permissions import require_permission
from app.services.singleflight import get_singleflight_metrics
from app.services.sse_stream import iter_resumable_sse, parse_last_event_id

router = APIRouter()


def _serialize_job(job: BackgroundJob) -> dict:
    return {
        "id": str(job.id),
        "repo_id": str(job.repo_id),
        "job_type": job.job_type,
        "delivery_id": job.delivery_id,
        "pr_number": job.pr_number,
        "head_sha": job.head_sha,
        "fencing_token": job.fencing_token,
        "workflow_run_id": str(job.workflow_run_id) if job.workflow_run_id else None,
        "status": job.status,
        "attempts": job.attempts,
        "max_attempts": job.max_attempts,
        "worker_id": job.worker_id,
        "lease_expires_at": job.lease_expires_at.isoformat() if job.lease_expires_at else None,
        "heartbeat_at": job.heartbeat_at.isoformat() if job.heartbeat_at else None,
        "error_fingerprint": job.error_fingerprint,
        "singleflight_group_id": str(job.singleflight_group_id) if job.singleflight_group_id else None,
        "singleflight_role": job.singleflight_role,
        "log_object_key": job.log_object_key,
        "analysis_result_id": str(job.analysis_result_id) if job.analysis_result_id else None,
        "result": job.result_json,
        "last_error": job.last_error,
        "dlq_reason": job.dlq_reason,
        "created_at": job.created_at.isoformat() if job.created_at else None,
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "completed_at": job.completed_at.isoformat() if job.completed_at else None,
    }


@router.get("", dependencies=[Depends(require_permission("repo:read"))])
async def list_jobs(
    repo_id: UUID | None = Query(default=None),
    job_status: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=500),
    db: Session = Depends(get_db),
) -> list[dict]:
    query = db.query(BackgroundJob)
    if repo_id is not None:
        query = query.filter(BackgroundJob.repo_id == repo_id)
    if job_status is not None:
        query = query.filter(BackgroundJob.status == job_status)
    rows = query.order_by(BackgroundJob.created_at.desc()).limit(limit).all()
    return [_serialize_job(item) for item in rows]


@router.get("/metrics/queue", dependencies=[Depends(require_permission("repo:read"))])
async def queue_metrics(db: Session = Depends(get_db)) -> dict:
    return get_queue_metrics(db)


@router.get("/metrics/singleflight", dependencies=[Depends(require_permission("repo:read"))])
async def singleflight_metrics(db: Session = Depends(get_db)) -> dict:
    return get_singleflight_metrics(db)


@router.get("/{job_id}", dependencies=[Depends(require_permission("repo:read"))])
async def get_job(job_id: UUID, db: Session = Depends(get_db)) -> dict:
    job = db.get(BackgroundJob, job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
    return _serialize_job(job)


@router.post("/{job_id}/requeue", dependencies=[Depends(require_permission("repo:sync"))])
async def requeue_dlq_job(job_id: UUID, db: Session = Depends(get_db)) -> dict:
    job = db.get(BackgroundJob, job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found")
    if job.status != JobStatus.DLQ:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Only DLQ jobs can be requeued")
    now = datetime.now(timezone.utc)
    job.status = JobStatus.QUEUED
    job.attempts = 0
    job.worker_id = None
    job.lease_expires_at = None
    job.dlq_reason = None
    job.completed_at = None
    job.available_at = now
    db.commit()
    db.refresh(job)
    return _serialize_job(job)


@router.get("/{job_id}/events", dependencies=[Depends(require_permission("repo:read"))])
async def stream_job_events(
    job_id: UUID,
    last_event_id_header: str | None = Header(default=None, alias="Last-Event-ID"),
    last_event_id_query: int | None = Query(default=None, alias="last_event_id"),
    max_idle_seconds: float = Query(default=10.0, ge=0.1, le=60.0),
) -> StreamingResponse:
    cursor = parse_last_event_id(last_event_id_header, last_event_id_query)
    return StreamingResponse(
        iter_resumable_sse(
            SessionLocal,
            stream_key=f"job:{job_id}",
            last_event_id=cursor,
            max_idle_seconds=max_idle_seconds,
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
