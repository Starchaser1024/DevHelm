from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.services.rag.rerank import StalePolicy
from app.services.rag.troubleshooting_retrieval import TroubleshootingRetrievalMode

PolicyStatusLiteral = Literal["candidate", "canary", "active", "rolled_back", "rejected", "archived"]
EvolutionStatusLiteral = Literal["completed", "promoted", "rejected", "failed"]
TrajectorySplitLiteral = Literal["dev", "held_out", "db_feedback"]
TrajectorySourceLiteral = Literal[
    "pr_human_feedback",
    "chat_human_feedback",
    "sandbox_verifier",
    "retrieval_eval",
    "tool_runtime",
]
AttributionCategoryLiteral = Literal[
    "retrieval_and_stale_decay",
    "review_gate_and_static_fp",
    "tool_retry_and_routing_budget",
]


class RetrievalPolicyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: TroubleshootingRetrievalMode = "hybrid_rerank"
    stale_policy: StalePolicy = "filter"
    stale_score_multiplier: float = Field(default=0.35, ge=0.05, le=1.0)
    rrf_k: float = Field(default=60.0, ge=1.0, le=200.0)
    rrf_weight_fingerprint: float = Field(default=2.4, ge=0.1, le=10.0)
    rrf_weight_bm25: float = Field(default=1.0, ge=0.1, le=10.0)
    rrf_weight_vector: float = Field(default=1.0, ge=0.0, le=10.0)
    fingerprint_match_bonus: float = Field(default=0.24, ge=0.0, le=0.6)
    top_k: int = Field(default=5, ge=1, le=20)


class ReviewGatePolicyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    suppress_truncated_hunk_removal_fp: bool = False
    downgrade_truncated_hunk_to_gap: bool = True
    min_missing_test_diff_lines: int = Field(default=250, ge=20, le=2000)
    require_deterministic_receipt_for_ci_block: bool = True


class ToolRoutingBudgetPolicyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    upstream_max_retries: int = Field(default=3, ge=0, le=8)
    upstream_backoff_base_seconds: float = Field(default=0.25, ge=0.05, le=5.0)
    workflow_max_replan_rounds: int = Field(default=2, ge=0, le=5)
    tool_repeat_fuse_limit: int = Field(default=2, ge=1, le=6)


class PolicyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    retrieval: RetrievalPolicyConfig = Field(default_factory=RetrievalPolicyConfig)
    review_gate: ReviewGatePolicyConfig = Field(default_factory=ReviewGatePolicyConfig)
    tool_budget: ToolRoutingBudgetPolicyConfig = Field(default_factory=ToolRoutingBudgetPolicyConfig)

    def canonical_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")

    def canonical_sha256(self) -> str:
        encoded = json.dumps(
            self.canonical_dict(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def diff_against(self, parent: PolicyConfig | None) -> dict[str, dict[str, Any]]:
        if parent is None:
            return {}
        before = parent.canonical_dict()
        after = self.canonical_dict()
        changes: dict[str, dict[str, Any]] = {}
        for section in ("retrieval", "review_gate", "tool_budget"):
            left = before.get(section) or {}
            right = after.get(section) or {}
            for key in sorted(set(left) | set(right)):
                if left.get(key) != right.get(key):
                    changes[f"{section}.{key}"] = {"before": left.get(key), "after": right.get(key)}
        return changes


class TrajectoryRecord(BaseModel):
    trajectory_id: str = Field(min_length=1)
    split: TrajectorySplitLiteral
    source: TrajectorySourceLiteral
    outcome: Literal[
        "useful",
        "false_positive_block",
        "missed_issue",
        "evidence_gap",
        "retrieval_miss",
        "stale_doc_rank_intrusion",
        "tool_retry_exhausted",
        "tool_repeat_loop",
    ]
    signals: dict[str, Any] = Field(default_factory=dict)
    summary: str = ""


class RootCauseAttribution(BaseModel):
    category: AttributionCategoryLiteral
    pattern_code: str = Field(min_length=1)
    occurrence_count: int = Field(ge=1)
    evidence_trajectory_ids: list[str] = Field(default_factory=list)
    root_cause_summary: str
    recommended_changes: dict[str, Any] = Field(default_factory=dict)
    skill_boundary_notes: list[str] = Field(default_factory=list)


class PolicyCandidateProposal(BaseModel):
    candidate_label: str = Field(min_length=1)
    categories: list[AttributionCategoryLiteral] = Field(default_factory=list)
    policy: PolicyConfig
    diff: dict[str, dict[str, Any]] = Field(default_factory=dict)
    rationale: list[str] = Field(default_factory=list)


class AttributionReport(BaseModel):
    dev_trajectory_count: int = Field(ge=0)
    failure_trajectory_count: int = Field(ge=0)
    attributions: list[RootCauseAttribution] = Field(default_factory=list)
    proposals: list[PolicyCandidateProposal] = Field(default_factory=list)


class SplitEvalMetrics(BaseModel):
    split: Literal["dev", "held_out", "regression_suite"]
    case_count: int = Field(ge=0)
    blocking_precision: float = Field(ge=0.0, le=1.0)
    false_blocking_rate: float = Field(ge=0.0, le=1.0)
    root_cause_top1_rate: float = Field(ge=0.0, le=1.0)
    root_cause_top3_rate: float = Field(ge=0.0, le=1.0)
    recall_at_1: float = Field(ge=0.0, le=1.0)
    recall_at_3: float = Field(ge=0.0, le=1.0)
    recall_at_5: float = Field(ge=0.0, le=1.0)
    mrr: float = Field(ge=0.0, le=1.0)
    stale_at_5_rate: float = Field(ge=0.0, le=1.0)
    avg_effective_tokens: float = Field(ge=0.0)
    e2e_latency_p50_ms: float = Field(ge=0.0)
    e2e_latency_p95_ms: float = Field(ge=0.0)
    regression_suite_pass_rate: float = Field(default=1.0, ge=0.0, le=1.0)


class ParetoTolerances(BaseModel):
    quality_epsilon: float = Field(default=1e-6, ge=0.0, le=0.05)
    min_improvement_delta: float = Field(default=1e-4, ge=0.0, le=0.2)
    max_latency_regression_ratio: float = Field(default=0.20, ge=0.0, le=2.0)
    latency_floor_ms: float = Field(default=25.0, ge=0.0, le=500.0)
    max_token_regression_ratio: float = Field(default=0.05, ge=0.0, le=1.0)


class ParetoGateDecision(BaseModel):
    candidate_label: str
    decision: Literal["promoted", "rejected"]
    strictly_improved_metrics: list[str] = Field(default_factory=list)
    degraded_metrics: list[str] = Field(default_factory=list)
    unchanged_metrics: list[str] = Field(default_factory=list)
    metric_deltas: dict[str, float] = Field(default_factory=dict)
    rejection_reasons: list[str] = Field(default_factory=list)
    pareto_non_dominated: bool = False


class CandidateEvaluationResult(BaseModel):
    proposal: PolicyCandidateProposal
    dev_metrics: SplitEvalMetrics
    held_out_metrics: SplitEvalMetrics
    gate_decision: ParetoGateDecision


class PolicyEvolutionReport(BaseModel):
    dataset_name: str
    dataset_sha256: str
    split_strategy: str
    baseline_profile: str
    dev_case_count: int
    held_out_case_count: int
    redaction_violations: int
    baseline_policy: PolicyConfig
    baseline_policy_sha256: str
    baseline_dev_metrics: SplitEvalMetrics
    baseline_held_out_metrics: SplitEvalMetrics
    attribution_report: AttributionReport
    candidates: list[CandidateEvaluationResult] = Field(default_factory=list)
    selected_candidate_label: str | None = None
    final_decision: Literal["promoted", "rejected"]
    decision_reason: str
    promoted_policy: PolicyConfig | None = None
    promoted_policy_sha256: str | None = None
    limitations: list[str] = Field(default_factory=list)


class PolicyVersionCreateRequest(BaseModel):
    repo_id: UUID | None = None
    parent_version_id: UUID | None = None
    policy: PolicyConfig
    source: Literal["manual", "rsi_reflector"] = "manual"
    notes: str | None = Field(default=None, max_length=2000)


class PolicyCanaryRequest(BaseModel):
    traffic_percentage: int = Field(ge=1, le=99)
    note: str | None = Field(default=None, max_length=1000)


class PolicyActivateRequest(BaseModel):
    note: str | None = Field(default=None, max_length=1000)


class PolicyRollbackRequest(BaseModel):
    repo_id: UUID | None = None
    target_version_id: UUID | None = None
    reason: str = Field(default="manual rollback", min_length=1, max_length=1000)


class PolicyVersionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    repo_id: UUID | None = None
    scope_key: str
    version_number: int
    parent_version_id: UUID | None = None
    status: PolicyStatusLiteral
    traffic_percentage: int
    policy_json: dict[str, Any]
    policy_sha256: str
    diff_from_parent_json: dict[str, Any]
    source: str
    notes: str | None = None
    created_by: UUID | None = None
    activated_at: datetime | None = None
    created_at: datetime


class ActivePolicyResolutionResponse(BaseModel):
    scope_key: str
    active_policy: PolicyVersionResponse | None = None
    canary_policy: PolicyVersionResponse | None = None
    resolved_policy_id: UUID | None = None
    resolved_source: Literal["active", "canary", "default"]
    resolved_policy: PolicyConfig


class EvolutionRunCreateRequest(BaseModel):
    repo_id: UUID | None = None
    include_feedback: bool = True
    auto_canary_percentage: int | None = Field(default=None, ge=1, le=99)
    tolerances: ParetoTolerances = Field(default_factory=ParetoTolerances)

    @model_validator(mode="after")
    def _validate_request(self) -> EvolutionRunCreateRequest:
        return self


class EvolutionRunResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    repo_id: UUID | None = None
    dataset_name: str
    dataset_sha256: str
    split_strategy: str
    baseline_policy_id: UUID | None = None
    candidate_policy_id: UUID | None = None
    status: EvolutionStatusLiteral
    decision_reason: str
    dev_case_count: int
    held_out_case_count: int
    attribution_report_json: dict[str, Any]
    baseline_metrics_json: dict[str, Any]
    candidate_metrics_json: dict[str, Any]
    pareto_report_json: dict[str, Any]
    created_by: UUID | None = None
    created_at: datetime
    completed_at: datetime | None = None
