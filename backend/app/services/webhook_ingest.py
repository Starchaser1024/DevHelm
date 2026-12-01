from __future__ import annotations

import hashlib
import hmac
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.models import BackgroundJob, JobStatus, Repository, WebhookDelivery, WorkflowRun
from app.services.fencing import advance_pr_head_and_supersede, parse_optional_int
from app.services.object_storage import ColdHotLogResult, LogObjectStore, store_ci_log_cold_hot

SUPPORTED_WEBHOOK_EVENTS = frozenset(
    {"issues", "pull_request", "workflow_run", "push", "check_suite", "check_run"}
)


class WebhookSignatureError(Exception):
    pass


@dataclass(frozen=True)
class WebhookIngestResult:
    accepted: bool
    duplicate: bool
    delivery_id: str
    event: str
    action: str
    repo_id: str | None = None
    job_id: str | None = None
    workflow_run_id: str | None = None
    pr_number: int | None = None
    head_sha: str | None = None
    fencing_token: int | None = None
    superseded_jobs: int = 0
    log_object_key: str | None = None
    log_size_bytes: int = 0
    log_deduplicated: bool = False
    reason: str | None = None

    def to_response(self) -> dict[str, Any]:
        body: dict[str, Any] = {
            "accepted": self.accepted,
            "duplicate": self.duplicate,
            "delivery_id": self.delivery_id,
            "event": self.event,
            "action": self.action,
        }
        if self.repo_id is not None:
            body["repo_id"] = self.repo_id
        if self.job_id is not None:
            body["job_id"] = self.job_id
        if self.workflow_run_id is not None:
            body["workflow_run_id"] = self.workflow_run_id
        if self.pr_number is not None:
            body["pr_number"] = self.pr_number
        if self.head_sha is not None:
            body["head_sha"] = self.head_sha
        if self.fencing_token is not None:
            body["fencing_token"] = self.fencing_token
        if self.superseded_jobs:
            body["superseded_jobs"] = self.superseded_jobs
        if self.log_object_key is not None:
            body["log_object_key"] = self.log_object_key
        if self.log_size_bytes:
            body["log_size_bytes"] = self.log_size_bytes
            body["log_deduplicated"] = self.log_deduplicated
        if self.reason is not None:
            body["reason"] = self.reason
        return body


def verify_webhook_signature(body: bytes, signature: str | None, secret: str | None = None) -> None:
    configured = (settings.github_webhook_secret if secret is None else secret) or ""
    normalized_secret = configured.strip()
    if not normalized_secret:
        return
    if not signature or not signature.strip().startswith("sha256="):
        raise WebhookSignatureError("Missing X-Hub-Signature-256 header")
    expected = hmac.new(normalized_secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    actual = signature.strip().removeprefix("sha256=")
    if not hmac.compare_digest(expected, actual):
        raise WebhookSignatureError("Invalid X-Hub-Signature-256 signature")


def resolve_delivery_id(delivery_header: str | None, event_type: str, body: bytes) -> str:
    if delivery_header and delivery_header.strip():
        return delivery_header.strip()[:200]
    digest = hashlib.sha256(event_type.encode("utf-8") + b":" + body).hexdigest()
    return f"derived-{digest[:40]}"


def extract_pr_and_sha(event_type: str, payload: dict[str, Any]) -> tuple[int | None, str | None]:
    pr_number: int | None = None
    head_sha: str | None = None

    if event_type == "pull_request":
        pr_obj = payload.get("pull_request") or {}
        raw_num = payload.get("number") if payload.get("number") is not None else pr_obj.get("number")
        pr_number = parse_optional_int(raw_num)
        head = pr_obj.get("head") or {}
        raw_sha = head.get("sha") or payload.get("head_sha")
        head_sha = str(raw_sha).strip() if raw_sha else None
    elif event_type in {"workflow_run", "check_suite", "check_run"}:
        container = payload.get(event_type) or {}
        prs = container.get("pull_requests") or payload.get("pull_requests") or []
        if prs and isinstance(prs, list) and isinstance(prs[0], dict):
            pr_number = parse_optional_int(prs[0].get("number"))
        if pr_number is None:
            pr_number = parse_optional_int(payload.get("pr_number"))
        raw_sha = container.get("head_sha") or payload.get("head_sha")
        head_sha = str(raw_sha).strip() if raw_sha else None
    elif event_type == "push":
        raw_sha = payload.get("after") or payload.get("head_sha")
        head_sha = str(raw_sha).strip() if raw_sha else None
        pr_number = parse_optional_int(payload.get("pr_number"))

    return pr_number, head_sha or None


def is_authoritative_head_event(event_type: str, payload: dict[str, Any]) -> bool:
    if event_type == "push":
        return True
    if event_type == "pull_request":
        action = str(payload.get("action") or "").strip().lower()
        return action in {"", "opened", "synchronize", "reopened"}
    return False


def is_cancelled_ci_event(event_type: str, payload: dict[str, Any]) -> bool:
    if event_type not in {"workflow_run", "check_suite", "check_run"}:
        return False
    container = payload.get(event_type) or {}
    conclusion = str(container.get("conclusion") or payload.get("conclusion") or "").strip().lower()
    return conclusion == "cancelled"


def extract_ci_log_text(payload: dict[str, Any]) -> str | None:
    if isinstance(payload.get("logs_text"), str) and payload["logs_text"]:
        return payload["logs_text"]
    workflow_run = payload.get("workflow_run") or {}
    if isinstance(workflow_run.get("logs_text"), str) and workflow_run["logs_text"]:
        return workflow_run["logs_text"]
    check_run = payload.get("check_run") or {}
    output = check_run.get("output") or {}
    if isinstance(output.get("text"), str) and output["text"]:
        return output["text"]
    return None


def classify_job_type(event_type: str, payload: dict[str, Any], has_log: bool) -> str:
    if event_type in {"workflow_run", "check_run", "check_suite"}:
        container = payload.get(event_type) or {}
        conclusion = str(container.get("conclusion") or payload.get("conclusion") or "").lower()
        if conclusion == "failure" or has_log:
            return "ci_failure_triage"
    if event_type == "pull_request":
        return "pr_review"
    return "repo_sync"


def ingest_webhook_delivery(
    db: Session,
    *,
    event_type: str,
    delivery_id: str,
    raw_body: bytes,
    payload: dict[str, Any],
    object_store: LogObjectStore | None = None,
    fencing_hook: Any | None = None,
) -> WebhookIngestResult:
    repository_payload = payload.get("repository") or {}
    full_name = str(repository_payload.get("full_name") or "").strip()
    if not full_name:
        return WebhookIngestResult(
            accepted=False,
            duplicate=False,
            delivery_id=delivery_id,
            event=event_type,
            action="rejected",
            reason="payload.repository.full_name is missing",
        )

    existing = db.query(WebhookDelivery).filter(WebhookDelivery.delivery_id == delivery_id).one_or_none()
    if existing is not None:
        return WebhookIngestResult(
            accepted=True,
            duplicate=True,
            delivery_id=delivery_id,
            event=existing.event_type,
            action="duplicate_ignored",
            repo_id=str(existing.repo_id) if existing.repo_id else None,
            job_id=str(existing.job_id) if existing.job_id else None,
            pr_number=existing.pr_number,
            head_sha=existing.head_sha,
            log_object_key=existing.log_object_key,
            log_size_bytes=existing.log_size_bytes,
        )

    repo_row = db.query(Repository.id).filter(Repository.full_name == full_name).one_or_none()
    if repo_row is None:
        return WebhookIngestResult(
            accepted=False,
            duplicate=False,
            delivery_id=delivery_id,
            event=event_type,
            action="rejected",
            reason=f"{full_name} is not connected",
        )
    repo_id = repo_row[0]

    pr_number, head_sha = extract_pr_and_sha(event_type, payload)
    raw_log = extract_ci_log_text(payload)
    log_result: ColdHotLogResult = store_ci_log_cold_hot(raw_log, store=object_store)
    payload_sha256 = hashlib.sha256(raw_body).hexdigest()

    if event_type not in SUPPORTED_WEBHOOK_EVENTS:
        delivery = WebhookDelivery(
            delivery_id=delivery_id,
            event_type=event_type,
            repo_id=repo_id,
            repo_full_name=full_name,
            pr_number=pr_number,
            head_sha=head_sha,
            payload_sha256=payload_sha256,
            status="ignored",
        )
        db.add(delivery)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            existing = db.query(WebhookDelivery).filter(WebhookDelivery.delivery_id == delivery_id).one()
            return WebhookIngestResult(
                accepted=True,
                duplicate=True,
                delivery_id=delivery_id,
                event=existing.event_type,
                action="duplicate_ignored",
                repo_id=str(existing.repo_id) if existing.repo_id else None,
                job_id=str(existing.job_id) if existing.job_id else None,
            )
        return WebhookIngestResult(
            accepted=True,
            duplicate=False,
            delivery_id=delivery_id,
            event=event_type,
            action="ignored",
            repo_id=str(repo_id),
        )

    job_type = classify_job_type(event_type, payload, has_log=bool(raw_log))
    job_id = uuid.uuid4()
    delivery = WebhookDelivery(
        delivery_id=delivery_id,
        event_type=event_type,
        repo_id=repo_id,
        repo_full_name=full_name,
        pr_number=pr_number,
        head_sha=head_sha,
        payload_sha256=payload_sha256,
        log_object_key=log_result.object_key,
        log_size_bytes=log_result.size_bytes,
        log_summary=log_result.summary or None,
        status="accepted",
        job_id=job_id,
    )
    db.add(delivery)
    try:
        # Flush delivery_id first so concurrent duplicates abort on the unique constraint
        # before creating WorkflowRun/BackgroundJob rows or advancing PR fencing state.
        db.flush()
    except IntegrityError:
        db.rollback()
        existing = db.query(WebhookDelivery).filter(WebhookDelivery.delivery_id == delivery_id).one()
        return WebhookIngestResult(
            accepted=True,
            duplicate=True,
            delivery_id=delivery_id,
            event=existing.event_type,
            action="duplicate_ignored",
            repo_id=str(existing.repo_id) if existing.repo_id else None,
            job_id=str(existing.job_id) if existing.job_id else None,
            pr_number=existing.pr_number,
            head_sha=existing.head_sha,
            log_object_key=existing.log_object_key,
            log_size_bytes=existing.log_size_bytes,
        )

    fencing_token: int | None = None
    superseded_jobs = 0
    stale_incoming = False
    latest_sha_on_stale: str | None = None
    effective_fencing_hook = advance_pr_head_and_supersede if fencing_hook is None else fencing_hook
    if effective_fencing_hook is not None and pr_number is not None and head_sha:
        if fencing_hook is None:
            decision = effective_fencing_hook(
                db,
                repo_id=repo_id,
                pr_number=pr_number,
                head_sha=head_sha,
                authoritative=is_authoritative_head_event(event_type, payload),
                cancelled=is_cancelled_ci_event(event_type, payload),
            )
        else:
            decision = effective_fencing_hook(db, repo_id=repo_id, pr_number=pr_number, head_sha=head_sha)
        fencing_token = decision.fencing_token
        superseded_jobs = decision.superseded_jobs
        stale_incoming = bool(getattr(decision, "stale_incoming", False))
        if stale_incoming:
            latest_sha_on_stale = getattr(decision, "head_sha", None)

    workflow_run_id: uuid.UUID | None = None
    if job_type == "ci_failure_triage":
        wf_payload = payload.get("workflow_run") or payload.get("check_run") or {}
        now = datetime.now(timezone.utc)
        workflow_run_id = uuid.uuid4()
        run = WorkflowRun(
            id=workflow_run_id,
            repo_id=repo_id,
            github_run_id=wf_payload.get("id") if isinstance(wf_payload.get("id"), int) else None,
            name=str(wf_payload.get("name") or payload.get("workflow_name") or "CI"),
            status=str(wf_payload.get("status") or "completed"),
            conclusion=str(wf_payload.get("conclusion") or payload.get("conclusion") or "failure"),
            html_url=wf_payload.get("html_url"),
            jobs=wf_payload.get("jobs") if isinstance(wf_payload.get("jobs"), list) else [],
            logs_text=log_result.inline_text if log_result.object_key is None else log_result.summary,
            head_sha=head_sha,
            pr_number=pr_number,
            log_object_key=log_result.object_key,
            log_size_bytes=log_result.size_bytes,
            created_at=now,
            updated_at=now,
        )
        db.add(run)

    job_payload: dict[str, Any] = {
        "event": event_type,
        "action": payload.get("action"),
        "repo_full_name": full_name,
        "pr_number": pr_number,
        "head_sha": head_sha,
        "log_summary": log_result.summary,
        "log_size_bytes": log_result.size_bytes,
        "log_backend": log_result.backend,
        "create_action_draft": bool(payload.get("create_action_draft", False)),
    }
    if log_result.object_key is None and log_result.inline_text is not None:
        job_payload["inline_logs_text"] = log_result.inline_text
    if payload.get("workflow_run"):
        wf = payload["workflow_run"]
        job_payload["workflow_name"] = wf.get("name") or "CI"
        job_payload["conclusion"] = wf.get("conclusion") or "failure"
        job_payload["jobs"] = wf.get("jobs") if isinstance(wf.get("jobs"), list) else []

    now = datetime.now(timezone.utc)
    job = BackgroundJob(
        id=job_id,
        repo_id=repo_id,
        job_type=job_type,
        delivery_id=delivery_id,
        pr_number=pr_number,
        head_sha=head_sha,
        fencing_token=fencing_token,
        workflow_run_id=workflow_run_id,
        status=JobStatus.SUPERSEDED if stale_incoming else JobStatus.QUEUED,
        max_attempts=settings.worker_max_attempts,
        log_object_key=log_result.object_key,
        payload_json=job_payload,
        completed_at=now if stale_incoming else None,
        last_error=(
            f"Stale or cancelled incoming head_sha {head_sha} (current head: {latest_sha_on_stale})"
            if stale_incoming
            else None
        ),
    )
    if stale_incoming:
        delivery.status = "superseded"
    db.add(job)
    db.commit()

    return WebhookIngestResult(
        accepted=True,
        duplicate=False,
        delivery_id=delivery_id,
        event=event_type,
        action="superseded_stale" if stale_incoming else "enqueued",
        repo_id=str(repo_id),
        job_id=str(job.id),
        workflow_run_id=str(workflow_run_id) if workflow_run_id else None,
        pr_number=pr_number,
        head_sha=head_sha,
        fencing_token=fencing_token,
        superseded_jobs=superseded_jobs,
        log_object_key=log_result.object_key,
        log_size_bytes=log_result.size_bytes,
        log_deduplicated=log_result.deduplicated,
    )
