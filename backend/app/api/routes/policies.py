from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.db.models import EvolutionRun, PolicyVersion, PolicyVersionStatus, Repository, User
from app.db.session import get_db
from app.schemas.policy_evolution import (
    ActivePolicyResolutionResponse,
    EvolutionRunCreateRequest,
    EvolutionRunResponse,
    PolicyActivateRequest,
    PolicyCanaryRequest,
    PolicyRollbackRequest,
    PolicyVersionCreateRequest,
    PolicyVersionResponse,
)
from app.services.permissions import require_permission
from app.services.rsi.policy_store import (
    PolicyStateError,
    activate_policy_version,
    create_policy_version,
    resolve_runtime_policy,
    rollback_policy_version,
    run_db_evolution_cycle,
    scope_key_for_repo,
    set_policy_canary,
)

router = APIRouter()


@router.get("", response_model=list[PolicyVersionResponse])
async def list_policy_versions(
    repo_id: UUID | None = Query(default=None),
    status: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
    _user: User = Depends(require_permission("eval:read")),
) -> list[PolicyVersion]:
    scope_key = scope_key_for_repo(repo_id)
    query = db.query(PolicyVersion).filter(PolicyVersion.scope_key == scope_key)
    if status:
        query = query.filter(PolicyVersion.status == status)
    return query.order_by(PolicyVersion.version_number.desc()).limit(limit).all()


@router.get("/active", response_model=ActivePolicyResolutionResponse)
async def get_active_policy(
    repo_id: UUID | None = Query(default=None),
    routing_key: str | None = Query(default=None),
    db: Session = Depends(get_db),
    _user: User = Depends(require_permission("eval:read")),
) -> ActivePolicyResolutionResponse:
    if repo_id is not None and db.get(Repository, repo_id) is None:
        raise HTTPException(status_code=404, detail="Repository not found")
    requested_scope = scope_key_for_repo(repo_id)
    resolved_row, resolved_source, resolved_cfg = resolve_runtime_policy(
        db,
        repo_id=repo_id,
        routing_key=routing_key,
    )
    effective_scope = resolved_row.scope_key if resolved_row is not None else requested_scope
    active_row = (
        db.query(PolicyVersion)
        .filter(PolicyVersion.scope_key == effective_scope, PolicyVersion.status == PolicyVersionStatus.ACTIVE)
        .order_by(PolicyVersion.version_number.desc())
        .first()
    )
    canary_row = (
        db.query(PolicyVersion)
        .filter(PolicyVersion.scope_key == effective_scope, PolicyVersion.status == PolicyVersionStatus.CANARY)
        .order_by(PolicyVersion.version_number.desc())
        .first()
    )
    return ActivePolicyResolutionResponse(
        scope_key=effective_scope,
        active_policy=PolicyVersionResponse.model_validate(active_row) if active_row else None,
        canary_policy=PolicyVersionResponse.model_validate(canary_row) if canary_row else None,
        resolved_policy_id=resolved_row.id if resolved_row else None,
        resolved_source=resolved_source,
        resolved_policy=resolved_cfg,
    )


@router.post("", response_model=PolicyVersionResponse, status_code=201)
async def create_policy(
    payload: PolicyVersionCreateRequest,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("settings:manage")),
) -> PolicyVersion:
    try:
        return create_policy_version(
            db,
            policy=payload.policy,
            repo_id=payload.repo_id,
            parent_version_id=payload.parent_version_id,
            source=payload.source,
            notes=payload.notes,
            user=user,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PolicyStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/rollback", response_model=PolicyVersionResponse)
async def rollback_policy(
    payload: PolicyRollbackRequest,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("settings:manage")),
) -> PolicyVersion:
    try:
        return rollback_policy_version(
            db,
            repo_id=payload.repo_id,
            target_version_id=payload.target_version_id,
            reason=payload.reason,
            user=user,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PolicyStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/evolution-runs", response_model=EvolutionRunResponse, status_code=201)
async def trigger_evolution_run(
    payload: EvolutionRunCreateRequest,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("settings:manage")),
) -> EvolutionRun:
    try:
        return await run_db_evolution_cycle(
            db,
            repo_id=payload.repo_id,
            include_feedback=payload.include_feedback,
            auto_canary_percentage=payload.auto_canary_percentage,
            tolerances=payload.tolerances,
            user=user,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PolicyStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/evolution-runs", response_model=list[EvolutionRunResponse])
async def list_evolution_runs(
    repo_id: UUID | None = Query(default=None),
    limit: int = Query(default=30, ge=1, le=200),
    db: Session = Depends(get_db),
    _user: User = Depends(require_permission("eval:read")),
) -> list[EvolutionRun]:
    query = db.query(EvolutionRun)
    if repo_id is not None:
        query = query.filter(EvolutionRun.repo_id == repo_id)
    return query.order_by(EvolutionRun.created_at.desc()).limit(limit).all()


@router.get("/evolution-runs/{run_id}", response_model=EvolutionRunResponse)
async def get_evolution_run(
    run_id: UUID,
    db: Session = Depends(get_db),
    _user: User = Depends(require_permission("eval:read")),
) -> EvolutionRun:
    row = db.get(EvolutionRun, run_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Evolution run not found")
    return row


@router.get("/{policy_id}", response_model=PolicyVersionResponse)
async def get_policy_version(
    policy_id: UUID,
    db: Session = Depends(get_db),
    _user: User = Depends(require_permission("eval:read")),
) -> PolicyVersion:
    row = db.get(PolicyVersion, policy_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Policy version not found")
    return row


@router.post("/{policy_id}/canary", response_model=PolicyVersionResponse)
async def configure_policy_canary(
    policy_id: UUID,
    payload: PolicyCanaryRequest,
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("settings:manage")),
) -> PolicyVersion:
    try:
        return set_policy_canary(
            db,
            policy_id=policy_id,
            traffic_percentage=payload.traffic_percentage,
            note=payload.note,
            user=user,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PolicyStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/{policy_id}/activate", response_model=PolicyVersionResponse)
async def promote_policy_active(
    policy_id: UUID,
    payload: PolicyActivateRequest = PolicyActivateRequest(),
    db: Session = Depends(get_db),
    user: User = Depends(require_permission("settings:manage")),
) -> PolicyVersion:
    try:
        return activate_policy_version(
            db,
            policy_id=policy_id,
            note=payload.note,
            user=user,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PolicyStateError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
