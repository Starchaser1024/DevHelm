from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy.orm import Session

from app.db.models import AnalysisResult, ChatFeedback, PullRequest, RecallEvent
from app.schemas.policy_evolution import TrajectoryRecord
from app.services.agents.pr_review_heuristics import detect_truncated_hunk_guard_removals
from app.services.pr_feedback import PR_FEEDBACK_ANALYSIS_TYPE


def collect_db_feedback_trajectories(
    db: Session,
    *,
    repo_id: UUID | None = None,
) -> list[TrajectoryRecord]:
    """Archive PR human feedback, chat negative feedback, and empty recall events into unified trajectories."""
    trajectories: list[TrajectoryRecord] = []

    pr_query = db.query(AnalysisResult).filter(
        AnalysisResult.target_type == "pull_request",
        AnalysisResult.analysis_type == PR_FEEDBACK_ANALYSIS_TYPE,
    )
    if repo_id is not None:
        pr_ids = [row.id for row in db.query(PullRequest.id).filter(PullRequest.repo_id == repo_id).all()]
        if pr_ids:
            pr_query = pr_query.filter(AnalysisResult.target_id.in_(pr_ids))
        else:
            pr_query = pr_query.filter(False)

    for row in pr_query.order_by(AnalysisResult.created_at.asc()).all():
        snapshot = row.input_snapshot or {}
        feedback = row.result_json or {}
        label = str(feedback.get("label") or "").strip()
        if label not in {"useful", "false_positive", "missed_issue"}:
            continue
        pr_payload = snapshot.get("pull_request") if isinstance(snapshot.get("pull_request"), dict) else {}
        files = pr_payload.get("files") if isinstance(pr_payload.get("files"), list) else []
        truncated_hits = detect_truncated_hunk_guard_removals(files)
        total_lines = sum(
            int(item.get("additions") or 0) + int(item.get("deletions") or 0)
            for item in files
            if isinstance(item, dict)
        )
        outcome = (
            "false_positive_block"
            if label == "false_positive"
            else ("missed_issue" if label == "missed_issue" else "useful")
        )
        trajectories.append(
            TrajectoryRecord(
                trajectory_id=f"pr-fb-{str(row.id)[:12]}",
                split="db_feedback",
                source="pr_human_feedback",
                outcome=outcome,
                signals={
                    "label": label,
                    "truncated_hunk_guard_removals": len(truncated_hits),
                    "total_diff_lines": total_lines,
                    "has_test_files": any(
                        "test" in str(item.get("filename") or "").lower()
                        for item in files
                        if isinstance(item, dict)
                    ),
                    "finding_id": feedback.get("finding_id"),
                    "note": str(feedback.get("note") or "")[:240],
                },
                summary=str(feedback.get("note") or feedback.get("missed_issue_title") or label),
            )
        )

    chat_query = db.query(ChatFeedback).filter(ChatFeedback.rating == "unhelpful")
    if repo_id is not None:
        chat_query = chat_query.filter(ChatFeedback.repo_id == repo_id)
    for row in chat_query.order_by(ChatFeedback.created_at.asc()).all():
        reason = str(row.reason or "other")
        if reason in {"missing_context", "unreliable_citation", "not_relevant"}:
            outcome = "retrieval_miss"
        elif reason == "tool_error":
            outcome = "tool_retry_exhausted"
        else:
            outcome = "evidence_gap"
        trajectories.append(
            TrajectoryRecord(
                trajectory_id=f"chat-fb-{str(row.id)[:12]}",
                split="db_feedback",
                source="chat_human_feedback",
                outcome=outcome,
                signals={
                    "reason": reason,
                    "comment": str(row.comment or "")[:240],
                },
                summary=f"chat feedback ({reason}): {str(row.comment or '')[:160]}",
            )
        )

    recall_query = db.query(RecallEvent).filter(RecallEvent.result_count == 0)
    if repo_id is not None:
        recall_query = recall_query.filter(RecallEvent.repo_id == repo_id)
    for row in recall_query.order_by(RecallEvent.created_at.asc()).limit(50).all():
        trajectories.append(
            TrajectoryRecord(
                trajectory_id=f"recall-miss-{str(row.id)[:12]}",
                split="db_feedback",
                source="retrieval_eval",
                outcome="retrieval_miss",
                signals={
                    "mode": row.mode,
                    "scope": row.scope,
                    "status": row.status,
                },
                summary=f"empty recall in mode={row.mode}",
            )
        )

    return trajectories


def build_eval_trajectory(
    *,
    trajectory_id: str,
    split: str,
    expected_should_block: bool,
    predicted_block: bool,
    changed_files: list[dict[str, Any]],
    blocking_findings: list[dict[str, Any]],
    evidence_gaps: list[dict[str, Any]],
    verification_status: str | None,
    verification_transition: str | None,
    retrieval_rank: int | None,
    stale_hits_in_top5: int,
    retrieval_mode: str,
    stale_policy: str,
) -> list[TrajectoryRecord]:
    """Emit structured failure/verification trajectories for one evaluated case without leaking oracle IDs."""
    records: list[TrajectoryRecord] = []
    truncated_hits = detect_truncated_hunk_guard_removals(changed_files)
    blocking_titles = [str(item.get("title") or "") for item in blocking_findings]

    if not expected_should_block and predicted_block:
        records.append(
            TrajectoryRecord(
                trajectory_id=f"{trajectory_id}:fp-block",
                split=split,  # type: ignore[arg-type]
                source="sandbox_verifier",
                outcome="false_positive_block",
                signals={
                    "truncated_hunk_guard_removals": len(truncated_hits),
                    "truncated_rules": sorted({item["rule"] for item in truncated_hits}),
                    "blocking_count": len(blocking_findings),
                    "blocking_titles": blocking_titles[:4],
                    "verification_status": verification_status,
                    "verification_transition": verification_transition,
                    "total_diff_lines": sum(
                        int(item.get("additions") or 0) + int(item.get("deletions") or 0)
                        for item in changed_files
                    ),
                },
                summary="non-blocking case falsely blocked by static heuristic",
            )
        )
    elif expected_should_block and not predicted_block:
        records.append(
            TrajectoryRecord(
                trajectory_id=f"{trajectory_id}:missed-block",
                split=split,  # type: ignore[arg-type]
                source="sandbox_verifier",
                outcome="missed_issue",
                signals={
                    "verification_status": verification_status,
                    "verification_transition": verification_transition,
                    "evidence_gap_categories": [str(g.get("category") or "") for g in evidence_gaps],
                },
                summary="blocking case was not blocked",
            )
        )
    elif evidence_gaps:
        records.append(
            TrajectoryRecord(
                trajectory_id=f"{trajectory_id}:gap",
                split=split,  # type: ignore[arg-type]
                source="sandbox_verifier",
                outcome="evidence_gap",
                signals={
                    "evidence_gap_categories": [str(g.get("category") or "") for g in evidence_gaps],
                    "verification_transition": verification_transition,
                },
                summary="non-blocking case routed to evidence_gaps",
            )
        )
    else:
        records.append(
            TrajectoryRecord(
                trajectory_id=f"{trajectory_id}:ok",
                split=split,  # type: ignore[arg-type]
                source="sandbox_verifier",
                outcome="useful",
                signals={"verification_transition": verification_transition},
                summary="decision matched expectation",
            )
        )

    if stale_hits_in_top5 > 0:
        records.append(
            TrajectoryRecord(
                trajectory_id=f"{trajectory_id}:stale-top5",
                split=split,  # type: ignore[arg-type]
                source="retrieval_eval",
                outcome="stale_doc_rank_intrusion",
                signals={
                    "stale_hits_in_top5": stale_hits_in_top5,
                    "retrieval_mode": retrieval_mode,
                    "stale_policy": stale_policy,
                    "expected_doc_rank": retrieval_rank,
                },
                summary=f"{stale_hits_in_top5} stale doc(s) appeared in top-5 retrieval results",
            )
        )

    if retrieval_rank is None or retrieval_rank > 1:
        records.append(
            TrajectoryRecord(
                trajectory_id=f"{trajectory_id}:ret-miss",
                split=split,  # type: ignore[arg-type]
                source="retrieval_eval",
                outcome="retrieval_miss",
                signals={
                    "expected_doc_rank": retrieval_rank,
                    "retrieval_mode": retrieval_mode,
                    "stale_policy": stale_policy,
                    "stale_hits_in_top5": stale_hits_in_top5,
                },
                summary=f"expected troubleshooting doc ranked at {retrieval_rank}",
            )
        )

    return records
