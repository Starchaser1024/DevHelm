from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.db.models import WebhookDelivery
from app.db.session import SessionLocal, get_db
from app.services.permissions import require_permission
from app.services.webhook_ingest import (
    WebhookSignatureError,
    ingest_webhook_delivery,
    resolve_delivery_id,
    verify_webhook_signature,
)

router = APIRouter()


def _ingest_sync(
    *,
    event_type: str,
    delivery_id: str,
    raw_body: bytes,
    payload: dict,
) -> dict:
    db: Session = SessionLocal()
    try:
        result = ingest_webhook_delivery(
            db,
            event_type=event_type,
            delivery_id=delivery_id,
            raw_body=raw_body,
            payload=payload,
        )
        return result.to_response()
    finally:
        db.close()


@router.post("/github", status_code=status.HTTP_202_ACCEPTED)
async def github_webhook(
    request: Request,
    x_github_event: str | None = Header(default=None),
    x_github_delivery: str | None = Header(default=None),
    x_hub_signature_256: str | None = Header(default=None),
) -> dict:
    body = await request.body()
    try:
        verify_webhook_signature(body, x_hub_signature_256)
    except WebhookSignatureError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc

    try:
        payload = json.loads(body.decode("utf-8")) if body else {}
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON webhook payload") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Webhook payload must be a JSON object")

    event_type = (x_github_event or "unknown").strip()
    delivery_id = resolve_delivery_id(x_github_delivery, event_type, body)
    return await asyncio.to_thread(
        _ingest_sync,
        event_type=event_type,
        delivery_id=delivery_id,
        raw_body=body,
        payload=payload,
    )


@router.get("/deliveries/{delivery_id}", dependencies=[Depends(require_permission("repo:read"))])
async def get_webhook_delivery(delivery_id: str, db: Session = Depends(get_db)) -> dict:
    delivery = db.query(WebhookDelivery).filter(WebhookDelivery.delivery_id == delivery_id).one_or_none()
    if delivery is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Webhook delivery not found")
    return {
        "delivery_id": delivery.delivery_id,
        "event_type": delivery.event_type,
        "repo_id": str(delivery.repo_id) if delivery.repo_id else None,
        "repo_full_name": delivery.repo_full_name,
        "pr_number": delivery.pr_number,
        "head_sha": delivery.head_sha,
        "status": delivery.status,
        "job_id": str(delivery.job_id) if delivery.job_id else None,
        "log_object_key": delivery.log_object_key,
        "log_size_bytes": delivery.log_size_bytes,
        "log_summary": delivery.log_summary,
        "received_at": delivery.received_at.isoformat() if delivery.received_at else None,
    }
