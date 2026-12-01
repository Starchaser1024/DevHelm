from __future__ import annotations

from collections.abc import Sequence

from app.schemas.policy_evolution import (
    CandidateEvaluationResult,
    ParetoGateDecision,
    ParetoTolerances,
    SplitEvalMetrics,
)

# (metric_name, direction): +1 means higher is better, -1 means lower is better
_PRIMARY_QUALITY_METRICS: tuple[tuple[str, int], ...] = (
    ("blocking_precision", 1),
    ("false_blocking_rate", -1),
    ("mrr", 1),
    ("recall_at_1", 1),
    ("recall_at_5", 1),
    ("stale_at_5_rate", -1),
    ("root_cause_top1_rate", 1),
)


def evaluate_pareto_gate(
    *,
    candidate_label: str,
    baseline: SplitEvalMetrics,
    candidate: SplitEvalMetrics,
    tolerances: ParetoTolerances | None = None,
) -> ParetoGateDecision:
    """Enforce strict Pareto promotion: at least one primary metric improves with zero core regression."""
    tol = tolerances or ParetoTolerances()
    improved: list[str] = []
    degraded: list[str] = []
    unchanged: list[str] = []
    deltas: dict[str, float] = {}
    rejection_reasons: list[str] = []

    for metric_name, direction in _PRIMARY_QUALITY_METRICS:
        base_val = float(getattr(baseline, metric_name))
        cand_val = float(getattr(candidate, metric_name))
        raw_delta = round(cand_val - base_val, 6)
        deltas[metric_name] = raw_delta
        signed_gain = direction * (cand_val - base_val)
        if signed_gain > tol.min_improvement_delta:
            improved.append(metric_name)
        elif signed_gain < -tol.quality_epsilon:
            degraded.append(metric_name)
            rejection_reasons.append(
                f"quality regression on {metric_name}: {base_val:.4f} -> {cand_val:.4f} (delta={raw_delta:+.4f})"
            )
        else:
            unchanged.append(metric_name)

    reg_delta = round(candidate.regression_suite_pass_rate - baseline.regression_suite_pass_rate, 6)
    deltas["regression_suite_pass_rate"] = reg_delta
    if candidate.regression_suite_pass_rate + tol.quality_epsilon < baseline.regression_suite_pass_rate:
        degraded.append("regression_suite_pass_rate")
        rejection_reasons.append(
            f"builtin regression suite degraded: {baseline.regression_suite_pass_rate:.4f} -> "
            f"{candidate.regression_suite_pass_rate:.4f}"
        )

    latency_delta = round(candidate.e2e_latency_p95_ms - baseline.e2e_latency_p95_ms, 2)
    deltas["e2e_latency_p95_ms"] = latency_delta
    max_allowed_p95 = max(
        baseline.e2e_latency_p95_ms * (1.0 + tol.max_latency_regression_ratio),
        baseline.e2e_latency_p95_ms + tol.latency_floor_ms,
    )
    if candidate.e2e_latency_p95_ms > max_allowed_p95:
        degraded.append("e2e_latency_p95_ms")
        rejection_reasons.append(
            f"P95 latency regressed beyond tolerance: {baseline.e2e_latency_p95_ms:.2f}ms -> "
            f"{candidate.e2e_latency_p95_ms:.2f}ms (cap={max_allowed_p95:.2f}ms)"
        )

    token_delta = round(candidate.avg_effective_tokens - baseline.avg_effective_tokens, 2)
    deltas["avg_effective_tokens"] = token_delta
    max_allowed_tokens = baseline.avg_effective_tokens * (1.0 + tol.max_token_regression_ratio)
    if baseline.avg_effective_tokens > 0 and candidate.avg_effective_tokens > max_allowed_tokens + 1e-6:
        degraded.append("avg_effective_tokens")
        rejection_reasons.append(
            f"effective token cost regressed beyond tolerance: {baseline.avg_effective_tokens:.1f} -> "
            f"{candidate.avg_effective_tokens:.1f} (cap={max_allowed_tokens:.1f})"
        )

    if not improved and not rejection_reasons:
        rejection_reasons.append(
            "no primary quality metric strictly improved on held-out split; candidate rejected to prevent churn"
        )

    promoted = bool(improved) and not rejection_reasons
    return ParetoGateDecision(
        candidate_label=candidate_label,
        decision="promoted" if promoted else "rejected",
        strictly_improved_metrics=improved,
        degraded_metrics=degraded,
        unchanged_metrics=unchanged,
        metric_deltas=deltas,
        rejection_reasons=rejection_reasons,
        pareto_non_dominated=promoted,
    )


def _dominates(left: SplitEvalMetrics, right: SplitEvalMetrics, eps: float = 1e-6) -> bool:
    no_worse = True
    strictly_better = False
    for metric_name, direction in _PRIMARY_QUALITY_METRICS:
        diff = direction * (float(getattr(left, metric_name)) - float(getattr(right, metric_name)))
        if diff < -eps:
            no_worse = False
            break
        if diff > eps:
            strictly_better = True
    if not no_worse:
        return False
    if left.avg_effective_tokens > right.avg_effective_tokens + 1.0:
        return False
    return strictly_better


def select_pareto_winner(
    candidates: Sequence[CandidateEvaluationResult],
) -> tuple[list[CandidateEvaluationResult], CandidateEvaluationResult | None]:
    """Filter eligible candidates to the Pareto frontier and pick the top non-dominated winner."""
    eligible = [item for item in candidates if item.gate_decision.decision == "promoted"]
    if not eligible:
        return list(candidates), None

    non_dominated_labels: set[str] = set()
    for item in eligible:
        dominated = any(
            other.proposal.candidate_label != item.proposal.candidate_label
            and _dominates(other.held_out_metrics, item.held_out_metrics)
            for other in eligible
        )
        if not dominated:
            non_dominated_labels.add(item.proposal.candidate_label)

    updated: list[CandidateEvaluationResult] = []
    frontier_items: list[CandidateEvaluationResult] = []
    for item in candidates:
        if item.gate_decision.decision == "promoted" and item.proposal.candidate_label not in non_dominated_labels:
            gate = item.gate_decision.model_copy(
                update={
                    "decision": "rejected",
                    "pareto_non_dominated": False,
                    "rejection_reasons": [
                        *item.gate_decision.rejection_reasons,
                        "Pareto-dominated by another candidate on held-out split",
                    ],
                }
            )
            updated.append(item.model_copy(update={"gate_decision": gate}))
        else:
            updated.append(item)
            if item.proposal.candidate_label in non_dominated_labels:
                frontier_items.append(item)

    if not frontier_items:
        return updated, None

    frontier_items.sort(
        key=lambda item: (
            len(item.gate_decision.strictly_improved_metrics),
            round(item.held_out_metrics.blocking_precision - item.held_out_metrics.false_blocking_rate, 6),
            item.held_out_metrics.mrr,
            -item.held_out_metrics.stale_at_5_rate,
            -item.held_out_metrics.avg_effective_tokens,
            -len(item.proposal.diff),
        ),
        reverse=True,
    )
    winner = frontier_items[0]
    return updated, winner
