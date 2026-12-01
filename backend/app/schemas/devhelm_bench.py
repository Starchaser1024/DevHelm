from __future__ import annotations

from pathlib import PurePosixPath
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from app.schemas.verifier import SandboxPolicy, VerificationTransition
from app.services.evals.recall_ablation import RecallAblationReport
from app.services.rag.troubleshooting_retrieval import TroubleshootingDocument


class BenchVerificationSpec(BaseModel):
    kind: Literal["sandbox_command", "http_behavioral"] = "sandbox_command"
    name: str = Field(min_length=1)
    harness_rel_dir: str | None = None
    staged_files: dict[str, str] = Field(default_factory=dict)
    baseline_command: list[str] | None = None
    candidate_command: list[str] | None = None
    policy: SandboxPolicy = Field(default_factory=SandboxPolicy)
    http_report: dict[str, Any] | None = None

    @field_validator("harness_rel_dir")
    @classmethod
    def _validate_harness_rel_dir(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.replace("\\", "/").strip()
        if not normalized:
            return None
        pure = PurePosixPath(normalized)
        if pure.is_absolute() or ".." in pure.parts or (len(normalized) >= 2 and normalized[1] == ":"):
            raise ValueError(f"Unsafe harness_rel_dir path: {value!r}")
        return pure.as_posix()


class BenchCaseInput(BaseModel):
    """Blind observable payload passed to retrievers, verifiers, and agents."""

    case_id: str = Field(min_length=1)
    repo: str = Field(min_length=1)
    pr_number: int | None = None
    issue_number: int | None = None
    source_url: str = ""
    title: str = Field(min_length=1)
    body: str = ""
    changed_files: list[dict[str, Any]] = Field(default_factory=list)
    raw_ci_log: str = ""
    ci_conclusion: Literal["failure", "success", "timed_out", "neutral"] = "failure"
    ci_failed_runs: int = Field(default=1, ge=0)
    project_documents: list[dict[str, Any]] = Field(default_factory=list)
    verification_spec: BenchVerificationSpec | None = None


class BenchCaseGroundTruth(BaseModel):
    """Held-out evaluation labels; never exposed to agent or retriever inputs."""

    root_cause_category: str = Field(min_length=1)
    pr_introduced: bool
    should_block: bool
    expected_doc_ids: list[str] = Field(default_factory=list)
    expected_transition: VerificationTransition | None = None


class BenchCase(BaseModel):
    case_id: str = Field(min_length=1)
    repo: str = Field(min_length=1)
    pr_number: int | None = None
    issue_number: int | None = None
    source_url: str = ""
    title: str = Field(min_length=1)
    body: str = ""
    changed_files: list[dict[str, Any]] = Field(default_factory=list)
    raw_ci_log: str = ""
    ci_conclusion: Literal["failure", "success", "timed_out", "neutral"] = "failure"
    ci_failed_runs: int = Field(default=1, ge=0)
    project_documents: list[dict[str, Any]] = Field(default_factory=list)
    verification_spec: BenchVerificationSpec | None = None
    ground_truth: BenchCaseGroundTruth

    def to_blind_input(self) -> BenchCaseInput:
        return BenchCaseInput(
            case_id=self.case_id,
            repo=self.repo,
            pr_number=self.pr_number,
            issue_number=self.issue_number,
            source_url=self.source_url,
            title=self.title,
            body=self.body,
            changed_files=[dict(item) for item in self.changed_files],
            raw_ci_log=self.raw_ci_log,
            ci_conclusion=self.ci_conclusion,
            ci_failed_runs=self.ci_failed_runs,
            project_documents=[dict(item) for item in self.project_documents],
            verification_spec=self.verification_spec.model_copy(deep=True) if self.verification_spec else None,
        )


class BenchDataset(BaseModel):
    schema_version: int = 1
    dataset_name: str = Field(min_length=1)
    created_at: str = ""
    description: str = ""
    knowledge_base: list[TroubleshootingDocument] = Field(default_factory=list)
    cases: list[BenchCase] = Field(min_length=1)


class BenchCaseResult(BaseModel):
    case_id: str
    repo: str
    root_cause_expected: str
    root_cause_predicted_top3: list[str]
    root_cause_hit_top1: bool
    root_cause_hit_top3: bool
    expected_should_block: bool
    baseline_predicted_block: bool
    gated_predicted_block: bool
    sandbox_executed: bool
    sandbox_transition: str | None = None
    sandbox_expected_transition: str | None = None
    sandbox_transition_matched: bool | None = None
    sandbox_receipt_sha256: str | None = None
    sandbox_network_mode: str | None = None
    raw_input_tokens: int
    scrubbed_input_tokens: int
    e2e_latency_ms: float


class BenchBlockingSummary(BaseModel):
    predicted_blocks: int
    true_positive_blocks: int
    false_positive_blocks: int
    non_blocking_ground_truth: int
    blocking_precision: float
    false_blocking_rate: float


class BenchMetricsReport(BaseModel):
    dataset_name: str
    dataset_sha256: str
    evaluation_mode: Literal["deterministic_offline"] = "deterministic_offline"
    model_config_summary: str = "deterministic offline (no external LLM API calls)"
    case_count: int
    repos_covered: list[str]
    redaction_violations: int
    root_cause_top1_rate: float
    root_cause_top3_rate: float
    baseline_blocking: BenchBlockingSummary
    gated_blocking: BenchBlockingSummary
    false_blocking_rate_delta: float
    sandbox_total_cases: int
    sandbox_red_to_green_total: int
    sandbox_red_to_green_pass_at_1: float
    sandbox_transition_match_rate: float
    recall_ablation: RecallAblationReport
    e2e_latency_p50_ms: float
    e2e_latency_p95_ms: float
    e2e_latency_mean_ms: float
    avg_raw_input_tokens: float
    avg_scrubbed_input_tokens: float
    log_token_reduction_rate: float
    estimated_api_cost_usd: float = 0.0
    limitations: list[str] = Field(default_factory=list)
    cases: list[BenchCaseResult] = Field(default_factory=list)
