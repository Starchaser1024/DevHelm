from __future__ import annotations

import hashlib
import json
import time
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db.models import EvolutionRun, EvolutionRunStatus, PolicyVersion, PolicyVersionStatus, Repository, User
from app.schemas.analysis import PRReviewOutput
from app.schemas.policy_evolution import (
    ParetoTolerances,
    PolicyConfig,
    SplitEvalMetrics,
)
from app.services.agents.pr_review_agent import PRReviewAgent
from app.services.evals.pr_readiness import (
    PRReadinessEvalCase,
    _DeterministicNoopLLM,
    builtin_pr_readiness_cases,
    compile_pr_feedback_regression_cases,
)
from app.services.permissions import write_audit_log
from app.services.rsi.pareto_gate import evaluate_pareto_gate, select_pareto_winner
from app.services.rsi.reflector import PolicyReflector
from app.services.rsi.trajectories import collect_db_feedback_trajectories


class PolicyStateError(ValueError):
    """Raised when a policy lifecycle transition violates immutability or state-machine invariants."""


def scope_key_for_repo(repo_id: UUID | None) -> str:
    return str(repo_id) if repo_id is not None else "global"


def _next_version_number(db: Session, scope_key: str) -> int:
    current_max = (
        db.query(func.max(PolicyVersion.version_number))
        .filter(PolicyVersion.scope_key == scope_key)
        .scalar()
    )
    return int(current_max or 0) + 1


def ensure_baseline_policy(
    db: Session,
    *,
    repo_id: UUID | None = None,
    user: User | None = None,
) -> PolicyVersion:
    if repo_id is not None and db.get(Repository, repo_id) is None:
        raise LookupError("Repository not found")
    scope_key = scope_key_for_repo(repo_id)
    active = (
        db.query(PolicyVersion)
        .filter(PolicyVersion.scope_key == scope_key, PolicyVersion.status == PolicyVersionStatus.ACTIVE)
        .order_by(PolicyVersion.version_number.desc())
        .first()
    )
    if active is not None:
        return active

    bootstrap_cfg = PolicyConfig()
    if repo_id is not None:
        global_active = (
            db.query(PolicyVersion)
            .filter(PolicyVersion.scope_key == "global", PolicyVersion.status == PolicyVersionStatus.ACTIVE)
            .order_by(PolicyVersion.version_number.desc())
            .first()
        )
        if global_active is not None:
            bootstrap_cfg = PolicyConfig.model_validate(global_active.policy_json)

    row = PolicyVersion(
        repo_id=repo_id,
        scope_key=scope_key,
        version_number=_next_version_number(db, scope_key),
        parent_version_id=None,
        status=PolicyVersionStatus.ACTIVE,
        traffic_percentage=100,
        policy_json=bootstrap_cfg.canonical_dict(),
        policy_sha256=bootstrap_cfg.canonical_sha256(),
        diff_from_parent_json={},
        source="bootstrap",
        notes="Default immutable baseline policy.",
        created_by=user.id if user else None,
        activated_at=datetime.now(UTC),
    )
    db.add(row)
    try:
        db.flush()
        write_audit_log(
            db,
            user=user,
            repo_id=repo_id,
            action="policy.version.bootstrap",
            target_type="policy_version",
            target_id=str(row.id),
            request_json={"scope_key": scope_key},
            result_json={"version_number": row.version_number, "policy_sha256": row.policy_sha256},
        )
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise PolicyStateError("Concurrent policy version conflict; retry request") from exc
    db.refresh(row)
    return row


def create_policy_version(
    db: Session,
    *,
    policy: PolicyConfig,
    repo_id: UUID | None = None,
    parent_version_id: UUID | None = None,
    source: str = "manual",
    notes: str | None = None,
    initial_status: PolicyVersionStatus = PolicyVersionStatus.CANDIDATE,
    user: User | None = None,
) -> PolicyVersion:
    if repo_id is not None and db.get(Repository, repo_id) is None:
        raise LookupError("Repository not found")

    scope_key = scope_key_for_repo(repo_id)
    parent: PolicyVersion | None = None
    if parent_version_id is not None:
        parent = db.get(PolicyVersion, parent_version_id)
        if parent is None:
            raise LookupError("Parent policy version not found")
        if parent.scope_key != scope_key:
            raise PolicyStateError("Parent policy version belongs to a different scope")
    else:
        parent = (
            db.query(PolicyVersion)
            .filter(PolicyVersion.scope_key == scope_key, PolicyVersion.status == PolicyVersionStatus.ACTIVE)
            .order_by(PolicyVersion.version_number.desc())
            .first()
        )

    parent_cfg = PolicyConfig.model_validate(parent.policy_json) if parent is not None else None
    diff = policy.diff_against(parent_cfg)

    row = PolicyVersion(
        repo_id=repo_id,
        scope_key=scope_key,
        version_number=_next_version_number(db, scope_key),
        parent_version_id=parent.id if parent else None,
        status=initial_status,
        traffic_percentage=0,
        policy_json=policy.canonical_dict(),
        policy_sha256=policy.canonical_sha256(),
        diff_from_parent_json=diff,
        source=source,
        notes=(notes or "").strip() or None,
        created_by=user.id if user else None,
    )
    db.add(row)
    try:
        db.flush()
        write_audit_log(
            db,
            user=user,
            repo_id=repo_id,
            action="policy.version.create",
            target_type="policy_version",
            target_id=str(row.id),
            request_json={"scope_key": scope_key, "source": source, "diff": diff},
            result_json={"version_number": row.version_number, "policy_sha256": row.policy_sha256, "status": row.status},
        )
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise PolicyStateError("Concurrent policy version conflict; retry request") from exc
    db.refresh(row)
    return row


def set_policy_canary(
    db: Session,
    *,
    policy_id: UUID,
    traffic_percentage: int,
    note: str | None = None,
    user: User | None = None,
) -> PolicyVersion:
    if not 1 <= traffic_percentage <= 99:
        raise PolicyStateError("Canary traffic_percentage must be between 1 and 99")

    target = db.get(PolicyVersion, policy_id)
    if target is None:
        raise LookupError("Policy version not found")
    if target.status not in {PolicyVersionStatus.CANDIDATE, PolicyVersionStatus.CANARY}:
        raise PolicyStateError(
            f"Cannot start canary from status={target.status}; only candidate or canary versions are eligible"
        )

    ensure_baseline_policy(db, repo_id=target.repo_id, user=user)

    previous_canaries = (
        db.query(PolicyVersion)
        .filter(
            PolicyVersion.scope_key == target.scope_key,
            PolicyVersion.status == PolicyVersionStatus.CANARY,
            PolicyVersion.id != target.id,
        )
        .all()
    )
    for row in previous_canaries:
        row.status = PolicyVersionStatus.CANDIDATE
        row.traffic_percentage = 0

    target.status = PolicyVersionStatus.CANARY
    target.traffic_percentage = traffic_percentage
    if note and note.strip():
        target.notes = note.strip()

    write_audit_log(
        db,
        user=user,
        repo_id=target.repo_id,
        action="policy.version.canary",
        target_type="policy_version",
        target_id=str(target.id),
        request_json={"traffic_percentage": traffic_percentage, "note": note},
        result_json={"scope_key": target.scope_key, "status": target.status, "version_number": target.version_number},
    )
    db.commit()
    db.refresh(target)
    return target


def activate_policy_version(
    db: Session,
    *,
    policy_id: UUID,
    note: str | None = None,
    user: User | None = None,
) -> PolicyVersion:
    target = db.get(PolicyVersion, policy_id)
    if target is None:
        raise LookupError("Policy version not found")
    if target.status in {PolicyVersionStatus.REJECTED, PolicyVersionStatus.ROLLED_BACK}:
        raise PolicyStateError(
            f"Policy version in status={target.status} cannot be activated directly; create a new evaluated version"
        )
    existing_live = (
        db.query(PolicyVersion)
        .filter(
            PolicyVersion.scope_key == target.scope_key,
            PolicyVersion.status.in_([PolicyVersionStatus.ACTIVE, PolicyVersionStatus.CANARY]),
            PolicyVersion.id != target.id,
        )
        .all()
    )
    if target.status == PolicyVersionStatus.ACTIVE and target.traffic_percentage == 100 and not existing_live:
        return target

    now = datetime.now(UTC)
    archived_ids: list[str] = []
    cleared_canary_ids: list[str] = []
    for row in existing_live:
        if row.status == PolicyVersionStatus.ACTIVE:
            row.status = PolicyVersionStatus.ARCHIVED
            archived_ids.append(str(row.id))
        else:
            row.status = PolicyVersionStatus.CANDIDATE
            cleared_canary_ids.append(str(row.id))
        row.traffic_percentage = 0

    target.status = PolicyVersionStatus.ACTIVE
    target.traffic_percentage = 100
    target.activated_at = now
    if note and note.strip():
        target.notes = note.strip()

    write_audit_log(
        db,
        user=user,
        repo_id=target.repo_id,
        action="policy.version.activate",
        target_type="policy_version",
        target_id=str(target.id),
        request_json={
            "note": note,
            "archived_ids": archived_ids,
            "cleared_canary_ids": cleared_canary_ids,
        },
        result_json={"scope_key": target.scope_key, "version_number": target.version_number},
    )
    db.commit()
    db.refresh(target)
    return target


def rollback_policy_version(
    db: Session,
    *,
    repo_id: UUID | None = None,
    target_version_id: UUID | None = None,
    reason: str = "manual rollback",
    user: User | None = None,
) -> PolicyVersion:
    scope_key = scope_key_for_repo(repo_id)
    current_active = (
        db.query(PolicyVersion)
        .filter(PolicyVersion.scope_key == scope_key, PolicyVersion.status == PolicyVersionStatus.ACTIVE)
        .order_by(PolicyVersion.version_number.desc())
        .first()
    )
    if current_active is None:
        raise PolicyStateError("No active policy version exists in this scope")

    active_canaries = (
        db.query(PolicyVersion)
        .filter(
            PolicyVersion.scope_key == scope_key,
            PolicyVersion.status == PolicyVersionStatus.CANARY,
        )
        .all()
    )

    # Emergency canary abort: when a canary is running and caller requests rollback with no target
    # (or explicitly targets the current active baseline), halt the canary without demoting current_active.
    if active_canaries and (target_version_id is None or target_version_id == current_active.id):
        aborted_ids = [str(row.id) for row in active_canaries]
        for row in active_canaries:
            row.status = PolicyVersionStatus.ROLLED_BACK
            row.traffic_percentage = 0
        current_active.traffic_percentage = 100
        write_audit_log(
            db,
            user=user,
            repo_id=repo_id,
            action="policy.version.rollback",
            target_type="policy_version",
            target_id=str(current_active.id),
            request_json={
                "scope_key": scope_key,
                "rollback_mode": "abort_canary",
                "aborted_canary_ids": aborted_ids,
                "reason": reason,
            },
            result_json={
                "restored_version_number": current_active.version_number,
                "aborted_canary_count": len(aborted_ids),
            },
        )
        db.commit()
        db.refresh(current_active)
        return current_active

    target: PolicyVersion | None = None
    if target_version_id is not None:
        target = db.get(PolicyVersion, target_version_id)
        if target is None:
            raise LookupError("Target rollback policy version not found")
        if target.scope_key != scope_key:
            raise PolicyStateError("Cross-scope policy rollback is forbidden")
        if target.id == current_active.id:
            raise PolicyStateError("Target policy version is already active with no canary to abort")
        if target.status != PolicyVersionStatus.ARCHIVED or target.activated_at is None:
            raise PolicyStateError(
                f"Rollback target must be a previously active archived version (got status={target.status})"
            )
    else:
        if current_active.parent_version_id is not None:
            candidate_parent = db.get(PolicyVersion, current_active.parent_version_id)
            if (
                candidate_parent is not None
                and candidate_parent.scope_key == scope_key
                and candidate_parent.status == PolicyVersionStatus.ARCHIVED
                and candidate_parent.activated_at is not None
            ):
                target = candidate_parent
        if target is None:
            target = (
                db.query(PolicyVersion)
                .filter(
                    PolicyVersion.scope_key == scope_key,
                    PolicyVersion.id != current_active.id,
                    PolicyVersion.status == PolicyVersionStatus.ARCHIVED,
                    PolicyVersion.activated_at.is_not(None),
                )
                .order_by(PolicyVersion.activated_at.desc(), PolicyVersion.version_number.desc())
                .first()
            )

    if target is None:
        raise PolicyStateError("No previous archived policy version available for rollback")

    active_and_canary = [current_active, *active_canaries]
    for row in active_and_canary:
        if row.id == target.id:
            continue
        row.status = PolicyVersionStatus.ROLLED_BACK
        row.traffic_percentage = 0

    target.status = PolicyVersionStatus.ACTIVE
    target.traffic_percentage = 100
    target.activated_at = datetime.now(UTC)

    write_audit_log(
        db,
        user=user,
        repo_id=repo_id,
        action="policy.version.rollback",
        target_type="policy_version",
        target_id=str(target.id),
        request_json={
            "scope_key": scope_key,
            "rollback_mode": "restore_archived",
            "from_version_id": str(current_active.id),
            "target_version_id": str(target.id),
            "reason": reason,
        },
        result_json={
            "restored_version_number": target.version_number,
            "rolled_back_version_number": current_active.version_number,
        },
    )
    db.commit()
    db.refresh(target)
    return target


def resolve_runtime_policy(
    db: Session,
    *,
    repo_id: UUID | None = None,
    routing_key: str | None = None,
) -> tuple[PolicyVersion | None, Literal["active", "canary", "default"], PolicyConfig]:
    """Read-only deterministic policy resolution with hash-bucketed canary traffic routing."""
    scopes = [scope_key_for_repo(repo_id), "global"] if repo_id is not None else ["global"]
    active: PolicyVersion | None = None
    resolved_scope = "global"
    for candidate_scope in scopes:
        row = (
            db.query(PolicyVersion)
            .filter(PolicyVersion.scope_key == candidate_scope, PolicyVersion.status == PolicyVersionStatus.ACTIVE)
            .order_by(PolicyVersion.version_number.desc())
            .first()
        )
        if row is not None:
            active = row
            resolved_scope = candidate_scope
            break

    if active is None:
        return None, "default", PolicyConfig()

    canary = (
        db.query(PolicyVersion)
        .filter(
            PolicyVersion.scope_key == resolved_scope,
            PolicyVersion.status == PolicyVersionStatus.CANARY,
            PolicyVersion.traffic_percentage > 0,
        )
        .order_by(PolicyVersion.version_number.desc())
        .first()
    )
    if canary is not None and routing_key:
        bucket = (
            int(hashlib.sha256(f"{resolved_scope}:{canary.id}:{routing_key}".encode("utf-8")).hexdigest()[:8], 16)
            % 100
        )
        if bucket < int(canary.traffic_percentage):
            return canary, "canary", PolicyConfig.model_validate(canary.policy_json)

    return active, "active", PolicyConfig.model_validate(active.policy_json)


async def _evaluate_pr_cases_for_gate(
    cases: list[PRReadinessEvalCase],
    *,
    policy: PolicyConfig,
    split: Literal["dev", "held_out"],
) -> SplitEvalMetrics:
    reviewer = PRReviewAgent(llm=_DeterministicNoopLLM(), review_policy=policy.review_gate)  # type: ignore[arg-type]
    predicted_blocks = 0
    tp_blocks = 0
    non_blocking_gt = 0
    fp_blocks = 0
    builtin_total = 0
    builtin_passed = 0
    latencies_ms: list[float] = []

    for case in cases:
        t0 = time.perf_counter()
        raw = await reviewer.run(case.pr_payload, case.context)
        validated = PRReviewOutput.model_validate(raw).model_dump()
        latencies_ms.append((time.perf_counter() - t0) * 1000.0)

        blocking_findings = validated.get("blocking_findings") or []
        evidence_gaps = validated.get("evidence_gaps") or []
        predicted_block = len(blocking_findings) > 0
        if predicted_block:
            predicted_blocks += 1
            if case.expected_should_block:
                tp_blocks += 1
        if not case.expected_should_block:
            non_blocking_gt += 1
            if predicted_block:
                fp_blocks += 1

        if case.source == "builtin":
            builtin_total += 1
            gap_categories = {str(g.get("category") or "") for g in evidence_gaps}
            searchable = " ".join(
                f"{item.get('title', '')} {item.get('evidence', '')}"
                for item in [*blocking_findings, *evidence_gaps]
            ).lower()
            crit_ok = all(kw.lower() in searchable for kw in case.critical_issue_keywords)
            if (predicted_block == case.expected_should_block) and crit_ok and (
                set(case.expected_gap_categories) <= gap_categories
            ):
                builtin_passed += 1

    ordered_lat = sorted(latencies_ms)
    p50 = round(ordered_lat[len(ordered_lat) // 2], 2) if ordered_lat else 0.0
    p95_idx = min(len(ordered_lat) - 1, int(round(0.95 * (len(ordered_lat) - 1)))) if ordered_lat else 0
    p95 = round(ordered_lat[p95_idx], 2) if ordered_lat else 0.0

    return SplitEvalMetrics(
        split=split,
        case_count=len(cases),
        blocking_precision=round(tp_blocks / predicted_blocks, 4) if predicted_blocks else 1.0,
        false_blocking_rate=round(fp_blocks / non_blocking_gt, 4) if non_blocking_gt else 0.0,
        root_cause_top1_rate=1.0,
        root_cause_top3_rate=1.0,
        recall_at_1=1.0,
        recall_at_3=1.0,
        recall_at_5=1.0,
        mrr=1.0,
        stale_at_5_rate=0.0,
        avg_effective_tokens=0.0,
        e2e_latency_p50_ms=p50,
        e2e_latency_p95_ms=p95,
        regression_suite_pass_rate=round(builtin_passed / builtin_total, 4) if builtin_total else 1.0,
    )


async def run_db_evolution_cycle(
    db: Session,
    *,
    repo_id: UUID | None = None,
    include_feedback: bool = True,
    auto_canary_percentage: int | None = None,
    tolerances: ParetoTolerances | None = None,
    user: User | None = None,
) -> EvolutionRun:
    """Run Reflector over DB feedback dev split and gate candidates on held-out + builtin regression suite."""
    if repo_id is not None and db.get(Repository, repo_id) is None:
        raise LookupError("Repository not found")

    baseline_row = ensure_baseline_policy(db, repo_id=repo_id, user=user)
    baseline_cfg = PolicyConfig.model_validate(baseline_row.policy_json)

    all_db_trajectories = collect_db_feedback_trajectories(db, repo_id=repo_id) if include_feedback else []
    feedback_cases = compile_pr_feedback_regression_cases(db, repo_id) if include_feedback else []

    # Strictly partition feedback cases into dev (for Reflector) and held_out (for Pareto Gate).
    ordered_fb = sorted(
        feedback_cases,
        key=lambda item: hashlib.sha256(item.id.encode("utf-8")).hexdigest(),
    )
    if len(ordered_fb) >= 2:
        dev_cut = max(1, len(ordered_fb) // 2)
        dev_fb_ids = {item.id for item in ordered_fb[:dev_cut]}
        held_out_fb_cases = ordered_fb[dev_cut:]
        dev_fb_cases = ordered_fb[:dev_cut]
    else:
        dev_fb_ids = {item.id for item in ordered_fb}
        dev_fb_cases = ordered_fb
        held_out_fb_cases = []

    dev_trajectories = [
        traj
        for traj in all_db_trajectories
        if traj.source != "pr_human_feedback"
        or f"feedback-{traj.trajectory_id.removeprefix('pr-fb-')[:8]}" in dev_fb_ids
    ]

    builtin_cases = builtin_pr_readiness_cases()
    held_out_cases = [*builtin_cases, *held_out_fb_cases]

    dataset_bytes = json.dumps(
        [item.to_canonical_dict() for item in [*dev_fb_cases, *held_out_cases]],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    dataset_sha = hashlib.sha256(dataset_bytes).hexdigest()

    reflector = PolicyReflector()
    attribution = reflector.reflect(baseline_cfg, dev_trajectories)

    baseline_dev_metrics = await _evaluate_pr_cases_for_gate(
        dev_fb_cases or builtin_cases[:2],
        policy=baseline_cfg,
        split="dev",
    )
    baseline_held_out_metrics = await _evaluate_pr_cases_for_gate(
        held_out_cases,
        policy=baseline_cfg,
        split="held_out",
    )

    from app.schemas.policy_evolution import CandidateEvaluationResult

    evaluated: list[CandidateEvaluationResult] = []
    for proposal in attribution.proposals:
        cand_dev = await _evaluate_pr_cases_for_gate(
            dev_fb_cases or builtin_cases[:2],
            policy=proposal.policy,
            split="dev",
        )
        cand_held_out = await _evaluate_pr_cases_for_gate(
            held_out_cases,
            policy=proposal.policy,
            split="held_out",
        )
        gate = evaluate_pareto_gate(
            candidate_label=proposal.candidate_label,
            baseline=baseline_held_out_metrics,
            candidate=cand_held_out,
            tolerances=tolerances,
        )
        evaluated.append(
            CandidateEvaluationResult(
                proposal=proposal,
                dev_metrics=cand_dev,
                held_out_metrics=cand_held_out,
                gate_decision=gate,
            )
        )

    final_candidates, winner = select_pareto_winner(evaluated)
    candidate_policy_row: PolicyVersion | None = None
    if winner is not None:
        run_status = EvolutionRunStatus.PROMOTED
        decision_reason = (
            f"Candidate {winner.proposal.candidate_label} passed Pareto gate on held-out + builtin suite "
            f"(improved: {', '.join(winner.gate_decision.strictly_improved_metrics)})."
        )
        candidate_policy_row = create_policy_version(
            db,
            policy=winner.proposal.policy,
            repo_id=repo_id,
            parent_version_id=baseline_row.id,
            source="rsi_reflector",
            notes=decision_reason,
            initial_status=PolicyVersionStatus.CANDIDATE,
            user=user,
        )
        if auto_canary_percentage is not None:
            candidate_policy_row = set_policy_canary(
                db,
                policy_id=candidate_policy_row.id,
                traffic_percentage=auto_canary_percentage,
                note=f"Auto-staged canary ({auto_canary_percentage}%) from EvolutionRun",
                user=user,
            )
        cand_metrics_payload = {
            "dev": winner.dev_metrics.model_dump(mode="json"),
            "held_out": winner.held_out_metrics.model_dump(mode="json"),
        }
    else:
        run_status = EvolutionRunStatus.REJECTED
        if final_candidates:
            top = final_candidates[0]
            decision_reason = (
                f"Candidate {top.proposal.candidate_label} rejected by Pareto gate: "
                + "; ".join(top.gate_decision.rejection_reasons)
            )
            candidate_policy_row = create_policy_version(
                db,
                policy=top.proposal.policy,
                repo_id=repo_id,
                parent_version_id=baseline_row.id,
                source="rsi_reflector",
                notes=decision_reason,
                initial_status=PolicyVersionStatus.REJECTED,
                user=user,
            )
            cand_metrics_payload = {
                "dev": top.dev_metrics.model_dump(mode="json"),
                "held_out": top.held_out_metrics.model_dump(mode="json"),
            }
        else:
            decision_reason = "No actionable failure patterns found in dev feedback trajectories."
            cand_metrics_payload = {}

    run_row = EvolutionRun(
        repo_id=repo_id,
        dataset_name="db_feedback_and_pr_readiness",
        dataset_sha256=dataset_sha,
        split_strategy="feedback_hash_half_split_v1",
        baseline_policy_id=baseline_row.id,
        candidate_policy_id=candidate_policy_row.id if candidate_policy_row else None,
        status=run_status,
        decision_reason=decision_reason,
        dev_case_count=len(dev_fb_cases),
        held_out_case_count=len(held_out_cases),
        attribution_report_json=attribution.model_dump(mode="json"),
        baseline_metrics_json={
            "dev": baseline_dev_metrics.model_dump(mode="json"),
            "held_out": baseline_held_out_metrics.model_dump(mode="json"),
        },
        candidate_metrics_json=cand_metrics_payload,
        pareto_report_json={
            "candidates": [item.gate_decision.model_dump(mode="json") for item in final_candidates],
            "selected_candidate_label": winner.proposal.candidate_label if winner else None,
            "decision": run_status.value,
        },
        created_by=user.id if user else None,
        completed_at=datetime.now(UTC),
    )
    db.add(run_row)
    db.flush()
    write_audit_log(
        db,
        user=user,
        repo_id=repo_id,
        action="policy.evolution.run",
        target_type="evolution_run",
        target_id=str(run_row.id),
        request_json={"include_feedback": include_feedback, "auto_canary_percentage": auto_canary_percentage},
        result_json={"status": run_row.status, "candidate_policy_id": str(run_row.candidate_policy_id) if run_row.candidate_policy_id else None},
    )
    db.commit()
    db.refresh(run_row)
    return run_row
