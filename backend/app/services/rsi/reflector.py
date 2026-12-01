from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from app.schemas.policy_evolution import (
    AttributionCategoryLiteral,
    AttributionReport,
    PolicyCandidateProposal,
    PolicyConfig,
    RootCauseAttribution,
    TrajectoryRecord,
)


class PolicyReflector:
    """Deterministic failure-trajectory reflector strictly isolated to dev/feedback splits."""

    def reflect(
        self,
        baseline_policy: PolicyConfig,
        trajectories: Sequence[TrajectoryRecord],
    ) -> AttributionReport:
        leaked = [item.trajectory_id for item in trajectories if item.split == "held_out"]
        if leaked:
            raise ValueError(
                f"Anti-leakage violation: held_out trajectories cannot enter Reflector ({leaked[:3]})"
            )

        failure_outcomes = {
            "false_positive_block",
            "missed_issue",
            "retrieval_miss",
            "stale_doc_rank_intrusion",
            "tool_retry_exhausted",
            "tool_repeat_loop",
        }
        failures = [item for item in trajectories if item.outcome in failure_outcomes]
        attributions: list[RootCauseAttribution] = []

        stale_intrusions = [item for item in failures if item.outcome == "stale_doc_rank_intrusion"]
        retrieval_misses = [item for item in failures if item.outcome == "retrieval_miss"]
        fp_blocks = [item for item in failures if item.outcome == "false_positive_block"]
        tool_retry_failures = [item for item in failures if item.outcome == "tool_retry_exhausted"]
        tool_repeat_loops = [item for item in failures if item.outcome == "tool_repeat_loop"]

        retrieval_updates: dict[str, Any] = {}
        review_updates: dict[str, Any] = {}
        budget_updates: dict[str, Any] = {}

        if stale_intrusions and baseline_policy.retrieval.stale_policy != "filter":
            retrieval_updates["stale_policy"] = "filter"
            if baseline_policy.retrieval.mode != "hybrid_rerank":
                retrieval_updates["mode"] = "hybrid_rerank"
            if baseline_policy.retrieval.stale_score_multiplier > 0.25:
                retrieval_updates["stale_score_multiplier"] = 0.20
            attributions.append(
                RootCauseAttribution(
                    category="retrieval_and_stale_decay",
                    pattern_code="stale_doc_in_top_k",
                    occurrence_count=len(stale_intrusions),
                    evidence_trajectory_ids=[item.trajectory_id for item in stale_intrusions[:8]],
                    root_cause_summary=(
                        "Stale or superseded troubleshooting documents appeared inside top-5 results "
                        "because retrieval ran without strict stale filtering."
                    ),
                    recommended_changes={
                        f"retrieval.{k}": v for k, v in retrieval_updates.items()
                    },
                )
            )

        if retrieval_misses:
            miss_changes: dict[str, Any] = {}
            if baseline_policy.retrieval.mode != "hybrid_rerank":
                retrieval_updates["mode"] = "hybrid_rerank"
                miss_changes["retrieval.mode"] = "hybrid_rerank"
            if baseline_policy.retrieval.stale_policy != "filter":
                retrieval_updates["stale_policy"] = "filter"
                miss_changes["retrieval.stale_policy"] = "filter"
            if baseline_policy.retrieval.rrf_weight_fingerprint < 3.0:
                retrieval_updates["rrf_weight_fingerprint"] = 3.0
                miss_changes["retrieval.rrf_weight_fingerprint"] = 3.0
            if baseline_policy.retrieval.fingerprint_match_bonus < 0.30:
                retrieval_updates["fingerprint_match_bonus"] = 0.30
                miss_changes["retrieval.fingerprint_match_bonus"] = 0.30
            if miss_changes:
                attributions.append(
                    RootCauseAttribution(
                        category="retrieval_and_stale_decay",
                        pattern_code="rank1_troubleshooting_miss",
                        occurrence_count=len(retrieval_misses),
                        evidence_trajectory_ids=[item.trajectory_id for item in retrieval_misses[:8]],
                        root_cause_summary=(
                            "Expected troubleshooting references ranked below top-1 under the active retrieval "
                            "configuration; enabling hybrid reranking and higher error-fingerprint weight "
                            "prioritizes exact normalized failure matches."
                        ),
                        recommended_changes=miss_changes,
                    )
                )

        truncated_fp = [
            item
            for item in fp_blocks
            if int(item.signals.get("truncated_hunk_guard_removals") or 0) > 0
        ]
        if truncated_fp and not baseline_policy.review_gate.suppress_truncated_hunk_removal_fp:
            review_updates["suppress_truncated_hunk_removal_fp"] = True
            review_updates["downgrade_truncated_hunk_to_gap"] = True
            attributions.append(
                RootCauseAttribution(
                    category="review_gate_and_static_fp",
                    pattern_code="truncated_hunk_static_removal_fp",
                    occurrence_count=len(truncated_fp),
                    evidence_trajectory_ids=[item.trajectory_id for item in truncated_fp[:8]],
                    root_cause_summary=(
                        "Static removal heuristics raised a P1 block on a diff hunk truncated mid-deletion "
                        "where replacement '+' lines were unobserved; suppressing unobserved truncated-tail "
                        "removals while preserving complete-hunk removal and explicit bypass checks removes "
                        "the false block without weakening real auth/contract gates."
                    ),
                    recommended_changes={
                        "review_gate.suppress_truncated_hunk_removal_fp": True,
                        "review_gate.downgrade_truncated_hunk_to_gap": True,
                    },
                    skill_boundary_notes=[
                        "pr-review/SKILL.md: treat truncated final-hunk removals without visible replacement '+' lines "
                        "as evidence_gaps unless explicit bypass additions or failing deterministic receipts exist."
                    ],
                )
            )

        large_diff_missing_test_fp = [
            item
            for item in fp_blocks
            if int(item.signals.get("truncated_hunk_guard_removals") or 0) == 0
            and int(item.signals.get("total_diff_lines") or 0)
            > baseline_policy.review_gate.min_missing_test_diff_lines
            and any("缺少测试" in str(t) for t in (item.signals.get("blocking_titles") or []))
        ]
        if large_diff_missing_test_fp and baseline_policy.review_gate.min_missing_test_diff_lines < 400:
            next_threshold = min(600, baseline_policy.review_gate.min_missing_test_diff_lines + 150)
            review_updates["min_missing_test_diff_lines"] = next_threshold
            attributions.append(
                RootCauseAttribution(
                    category="review_gate_and_static_fp",
                    pattern_code="missing_test_diff_line_threshold_fp",
                    occurrence_count=len(large_diff_missing_test_fp),
                    evidence_trajectory_ids=[item.trajectory_id for item in large_diff_missing_test_fp[:8]],
                    root_cause_summary=(
                        "Non-blocking refactors tripped the missing-test diff line threshold; raising the "
                        "line threshold within bounded limits reduces noise while keeping risky-file checks active."
                    ),
                    recommended_changes={"review_gate.min_missing_test_diff_lines": next_threshold},
                )
            )

        if tool_retry_failures:
            retry_changes: dict[str, Any] = {}
            if baseline_policy.tool_budget.upstream_max_retries < 5:
                next_retries = min(5, baseline_policy.tool_budget.upstream_max_retries + 1)
                budget_updates["upstream_max_retries"] = next_retries
                retry_changes["tool_budget.upstream_max_retries"] = next_retries
            if baseline_policy.tool_budget.upstream_backoff_base_seconds < 0.5:
                next_backoff = round(
                    min(1.0, baseline_policy.tool_budget.upstream_backoff_base_seconds * 2.0), 3
                )
                budget_updates["upstream_backoff_base_seconds"] = next_backoff
                retry_changes["tool_budget.upstream_backoff_base_seconds"] = next_backoff
            if retry_changes:
                attributions.append(
                    RootCauseAttribution(
                        category="tool_retry_and_routing_budget",
                        pattern_code="transient_tool_retry_exhausted",
                        occurrence_count=len(tool_retry_failures),
                        evidence_trajectory_ids=[item.trajectory_id for item in tool_retry_failures[:8]],
                        root_cause_summary=(
                            "Transient tool or upstream rate-limit errors exhausted the retry budget; "
                            "incrementing bounded retries and backoff reduces preventable task aborts."
                        ),
                        recommended_changes=retry_changes,
                    )
                )

        if tool_repeat_loops and baseline_policy.tool_budget.tool_repeat_fuse_limit > 1:
            next_fuse = max(1, baseline_policy.tool_budget.tool_repeat_fuse_limit - 1)
            budget_updates["tool_repeat_fuse_limit"] = next_fuse
            attributions.append(
                RootCauseAttribution(
                    category="tool_retry_and_routing_budget",
                    pattern_code="redundant_tool_call_loop",
                    occurrence_count=len(tool_repeat_loops),
                    evidence_trajectory_ids=[item.trajectory_id for item in tool_repeat_loops[:8]],
                    root_cause_summary=(
                        "Repeated identical tool calls inflated latency and token usage; tightening the "
                        "repeat fuse limit stops unproductive loops earlier."
                    ),
                    recommended_changes={"tool_budget.tool_repeat_fuse_limit": next_fuse},
                )
            )

        proposals = self._build_proposals(
            baseline_policy,
            retrieval_updates=retrieval_updates,
            review_updates=review_updates,
            budget_updates=budget_updates,
            attributions=attributions,
        )
        return AttributionReport(
            dev_trajectory_count=len(trajectories),
            failure_trajectory_count=len(failures),
            attributions=attributions,
            proposals=proposals,
        )

    def _build_proposals(
        self,
        baseline: PolicyConfig,
        *,
        retrieval_updates: dict[str, Any],
        review_updates: dict[str, Any],
        budget_updates: dict[str, Any],
        attributions: list[RootCauseAttribution],
    ) -> list[PolicyCandidateProposal]:
        proposals: list[PolicyCandidateProposal] = []
        seen_hashes: set[str] = {baseline.canonical_sha256()}

        def _add(
            label: str,
            categories: list[AttributionCategoryLiteral],
            *,
            ret: dict[str, Any] | None = None,
            rev: dict[str, Any] | None = None,
            bud: dict[str, Any] | None = None,
        ) -> None:
            candidate = PolicyConfig(
                retrieval=baseline.retrieval.model_copy(update=ret or {}),
                review_gate=baseline.review_gate.model_copy(update=rev or {}),
                tool_budget=baseline.tool_budget.model_copy(update=bud or {}),
            )
            sha = candidate.canonical_sha256()
            if sha in seen_hashes:
                return
            seen_hashes.add(sha)
            rationale = [
                attr.root_cause_summary
                for attr in attributions
                if attr.category in categories
            ]
            proposals.append(
                PolicyCandidateProposal(
                    candidate_label=label,
                    categories=categories,
                    policy=candidate,
                    diff=candidate.diff_against(baseline),
                    rationale=rationale,
                )
            )

        if retrieval_updates:
            _add("cand-retrieval-stale-guard", ["retrieval_and_stale_decay"], ret=retrieval_updates)
        if review_updates:
            _add("cand-review-truncated-hunk-guard", ["review_gate_and_static_fp"], rev=review_updates)
        if budget_updates:
            _add("cand-tool-routing-budget", ["tool_retry_and_routing_budget"], bud=budget_updates)

        active_categories: list[AttributionCategoryLiteral] = []
        if retrieval_updates:
            active_categories.append("retrieval_and_stale_decay")
        if review_updates:
            active_categories.append("review_gate_and_static_fp")
        if budget_updates:
            active_categories.append("tool_retry_and_routing_budget")
        if len(active_categories) >= 2:
            _add(
                "cand-combined-pareto",
                active_categories,
                ret=retrieval_updates,
                rev=review_updates,
                bud=budget_updates,
            )

        return proposals
