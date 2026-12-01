from __future__ import annotations

import hashlib
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from app.schemas.devhelm_bench import BenchCase
from app.schemas.policy_evolution import (
    CandidateEvaluationResult,
    ParetoTolerances,
    PolicyConfig,
    PolicyEvolutionReport,
    RetrievalPolicyConfig,
    ReviewGatePolicyConfig,
    SplitEvalMetrics,
    TrajectoryRecord,
)
from app.services.agents.ci_debug_agent import CIDebugAgent
from app.services.agents.pr_review_agent import PRReviewAgent
from app.services.evals.devhelm_bench import (
    _OfflineNoopLLM,
    _blocking_summary,
    _percentile,
    _predict_root_cause_top3,
    _run_case_verification,
    load_bench_dataset,
    validate_bench_redaction,
)
from app.services.evals.pr_readiness import run_pr_merge_readiness_eval
from app.services.log_fingerprint import scrub_log_text
from app.services.rag.troubleshooting_retrieval import (
    TroubleshootingDocument,
    TroubleshootingQuery,
    TroubleshootingRetriever,
)
from app.services.rsi.pareto_gate import evaluate_pareto_gate, select_pareto_winner
from app.services.rsi.reflector import PolicyReflector
from app.services.rsi.trajectories import build_eval_trajectory
from app.services.verifiers import HTTPBehavioralVerifier, SandboxCommandVerifier

BaselineProfileLiteral = Literal["stage1_legacy", "stage2_current"]

BASELINE_PROFILES: dict[BaselineProfileLiteral, PolicyConfig] = {
    "stage1_legacy": PolicyConfig(
        retrieval=RetrievalPolicyConfig(
            mode="hybrid_rrf",
            stale_policy="downweight",
            stale_score_multiplier=0.35,
            rrf_weight_fingerprint=2.4,
            fingerprint_match_bonus=0.24,
        ),
        review_gate=ReviewGatePolicyConfig(
            suppress_truncated_hunk_removal_fp=False,
            downgrade_truncated_hunk_to_gap=True,
            min_missing_test_diff_lines=250,
            require_deterministic_receipt_for_ci_block=True,
        ),
    ),
    "stage2_current": PolicyConfig(
        retrieval=RetrievalPolicyConfig(
            mode="hybrid_rerank",
            stale_policy="filter",
            stale_score_multiplier=0.35,
            rrf_weight_fingerprint=2.4,
            fingerprint_match_bonus=0.24,
        ),
        review_gate=ReviewGatePolicyConfig(
            suppress_truncated_hunk_removal_fp=False,
            downgrade_truncated_hunk_to_gap=True,
            min_missing_test_diff_lines=250,
            require_deterministic_receipt_for_ci_block=True,
        ),
    ),
}


def split_bench_cases(
    cases: Sequence[BenchCase],
    *,
    dev_ratio: float = 0.5,
    seed: int = 0,
) -> tuple[list[BenchCase], list[BenchCase]]:
    """Deterministic stratified split by ground_truth.should_block using hash(seed:case_id)."""
    if not 0.1 <= dev_ratio <= 0.9:
        raise ValueError("dev_ratio must be within [0.1, 0.9]")

    blocking_group = [item for item in cases if item.ground_truth.should_block]
    non_blocking_group = [item for item in cases if not item.ground_truth.should_block]

    def _order_key(item: BenchCase) -> str:
        return hashlib.sha256(f"{seed}:{item.case_id}".encode("utf-8")).hexdigest()

    dev_cases: list[BenchCase] = []
    held_out_cases: list[BenchCase] = []
    for stratum in (blocking_group, non_blocking_group):
        ordered = sorted(stratum, key=_order_key)
        if len(ordered) <= 1:
            held_out_cases.extend(ordered)
            continue
        dev_count = max(1, min(len(ordered) - 1, int(round(len(ordered) * dev_ratio))))
        dev_cases.extend(ordered[:dev_count])
        held_out_cases.extend(ordered[dev_count:])

    return dev_cases, held_out_cases


async def evaluate_cases_under_policy(
    *,
    cases: Sequence[BenchCase],
    knowledge_base: Sequence[TroubleshootingDocument],
    dataset_root: Path,
    policy: PolicyConfig,
    split: Literal["dev", "held_out"],
    include_regression_suite: bool = False,
    verification_cache: dict[str, object] | None = None,
) -> tuple[SplitEvalMetrics, list[TrajectoryRecord]]:
    retriever = TroubleshootingRetriever(knowledge_base)
    sandbox_verifier = SandboxCommandVerifier()
    http_verifier = HTTPBehavioralVerifier()
    pr_agent = PRReviewAgent(llm=_OfflineNoopLLM(), review_policy=policy.review_gate)  # type: ignore[arg-type]
    ci_agent = CIDebugAgent(llm=_OfflineNoopLLM())  # type: ignore[arg-type]

    blocking_pairs: list[tuple[bool, bool]] = []
    latencies_ms: list[float] = []
    trajectories: list[TrajectoryRecord] = []

    rc_top1_hits = 0
    rc_top3_hits = 0
    ret_cases = 0
    hits_at_1 = 0
    hits_at_3 = 0
    hits_at_5 = 0
    mrr_sum = 0.0
    stale_slots = 0
    total_slots = 0
    eff_tokens_sum = 0

    top_k = max(policy.retrieval.top_k, 5)
    for case in cases:
        blind = case.to_blind_input()
        gt = case.ground_truth

        if verification_cache is not None and case.case_id in verification_cache:
            receipt, sandbox_ms = verification_cache[case.case_id]  # type: ignore[misc]
        else:
            sb_started = time.perf_counter()
            receipt = _run_case_verification(
                blind.verification_spec,
                dataset_root=dataset_root,
                sandbox_verifier=sandbox_verifier,
                http_verifier=http_verifier,
            )
            sandbox_ms = (time.perf_counter() - sb_started) * 1000.0
            if verification_cache is not None:
                verification_cache[case.case_id] = (receipt, sandbox_ms)

        started = time.perf_counter()
        scrubbed = scrub_log_text(blind.raw_ci_log)
        query = TroubleshootingQuery(
            query_id=f"q-{blind.blind_id}",
            raw_log=blind.raw_ci_log,
            title=blind.title,
            changed_files=[str(f.get("filename") or "") for f in blind.changed_files if f.get("filename")],
            top_k=top_k,
        )
        retrieval = retriever.search(
            query,
            mode=policy.retrieval.mode,
            stale_policy=policy.retrieval.stale_policy,
            rrf_k=policy.retrieval.rrf_k,
            rrf_weight_fingerprint=policy.retrieval.rrf_weight_fingerprint,
            rrf_weight_bm25=policy.retrieval.rrf_weight_bm25,
            rrf_weight_vector=policy.retrieval.rrf_weight_vector,
            stale_score_multiplier=policy.retrieval.stale_score_multiplier,
            fingerprint_match_bonus=policy.retrieval.fingerprint_match_bonus,
        )
        retrieved_dicts = [hit.model_dump() for hit in retrieval.hits]
        eff_tokens_sum += retrieval.effective_query_tokens

        pr_payload = {
            "number": blind.pr_number or 0,
            "state": "open",
            "author": "contributor",
            "head_sha": f"sha-{blind.blind_id}",
            "title": blind.title,
            "body": blind.body,
            "files": blind.changed_files,
            "comments": [],
        }
        ci_summary = {
            "recent_runs": max(1, blind.ci_failed_runs),
            "failed_runs": blind.ci_failed_runs,
            "failed": (
                [
                    {
                        "run_id": f"ci-{blind.blind_id}",
                        "name": f"{blind.repo}-ci",
                        "conclusion": blind.ci_conclusion,
                        "logs_text": scrubbed.first_error_excerpt,
                    }
                ]
                if blind.ci_failed_runs > 0
                else []
            ),
        }
        context = {
            "ci_summary": ci_summary,
            "project_documents": blind.project_documents,
        }
        if receipt is not None:
            context["verification_receipts"] = [receipt.model_dump()]  # type: ignore[union-attr]

        review = await pr_agent.run(pr_payload, context)
        blocking_findings = review.get("blocking_findings") or []
        evidence_gaps = review.get("evidence_gaps") or []
        predicted_block = len(blocking_findings) > 0

        ci_debug = await ci_agent.run(
            {
                "name": f"{blind.repo}-ci",
                "status": "completed",
                "conclusion": blind.ci_conclusion,
                "jobs": (
                    [{"name": "ci", "conclusion": blind.ci_conclusion, "steps": [{"name": "verify", "conclusion": blind.ci_conclusion}]}]
                    if blind.ci_failed_runs > 0
                    else []
                ),
                "logs_text": blind.raw_ci_log,
            },
            {
                "retrieved_knowledge": retrieved_dicts,
                "verification_receipt": receipt.model_dump() if receipt is not None else None,  # type: ignore[union-attr]
            },
        )
        predicted_top3 = _predict_root_cause_top3(
            blind,
            retrieval_hits=retrieved_dicts,
            ci_debug=ci_debug,
        )
        policy_ms = (time.perf_counter() - started) * 1000.0
        elapsed_ms = round(sandbox_ms + policy_ms, 2)
        latencies_ms.append(elapsed_ms)

        if predicted_top3 and predicted_top3[0] == gt.root_cause_category:
            rc_top1_hits += 1
        if gt.root_cause_category in predicted_top3:
            rc_top3_hits += 1

        blocking_pairs.append((gt.should_block, predicted_block))

        exp_rank: int | None = None
        top5_hits = retrieval.hits[:5]
        stale_in_top5 = sum(1 for hit in top5_hits if hit.stale)
        if gt.expected_doc_ids:
            ret_cases += 1
            relevant = set(gt.expected_doc_ids)
            top_ids = [hit.doc_id for hit in retrieval.hits[:top_k]]
            if any(doc_id in relevant for doc_id in top_ids[:1]):
                hits_at_1 += 1
            if any(doc_id in relevant for doc_id in top_ids[:3]):
                hits_at_3 += 1
            if any(doc_id in relevant for doc_id in top_ids[:5]):
                hits_at_5 += 1
            for idx, doc_id in enumerate(top_ids, start=1):
                if doc_id in relevant:
                    exp_rank = idx
                    mrr_sum += 1.0 / idx
                    break
            stale_slots += stale_in_top5
            total_slots += len(top5_hits)

        if split == "dev":
            trajectories.extend(
                build_eval_trajectory(
                    trajectory_id=f"dev-{blind.blind_id}",
                    split="dev",
                    expected_should_block=gt.should_block,
                    predicted_block=predicted_block,
                    changed_files=blind.changed_files,
                    blocking_findings=blocking_findings,
                    evidence_gaps=evidence_gaps,
                    verification_status=getattr(receipt, "status", None),
                    verification_transition=getattr(receipt, "transition", None),
                    retrieval_rank=exp_rank,
                    stale_hits_in_top5=stale_in_top5,
                    retrieval_mode=policy.retrieval.mode,
                    stale_policy=policy.retrieval.stale_policy,
                )
            )

    regression_pass_rate = 1.0
    if include_regression_suite:
        reg_eval = await run_pr_merge_readiness_eval(db=None, include_feedback=False, policy=policy)
        reg_cases = reg_eval.get("cases") or []
        passed_reg = sum(1 for item in reg_cases if (item.get("hard_rules") or {}).get("passed"))
        regression_pass_rate = round(passed_reg / len(reg_cases), 4) if reg_cases else 1.0

    count = len(cases)
    blk = _blocking_summary(blocking_pairs)
    metrics = SplitEvalMetrics(
        split=split,
        case_count=count,
        blocking_precision=blk.blocking_precision,
        false_blocking_rate=blk.false_blocking_rate,
        root_cause_top1_rate=round(rc_top1_hits / count, 4) if count else 0.0,
        root_cause_top3_rate=round(rc_top3_hits / count, 4) if count else 0.0,
        recall_at_1=round(hits_at_1 / ret_cases, 4) if ret_cases else 1.0,
        recall_at_3=round(hits_at_3 / ret_cases, 4) if ret_cases else 1.0,
        recall_at_5=round(hits_at_5 / ret_cases, 4) if ret_cases else 1.0,
        mrr=round(mrr_sum / ret_cases, 4) if ret_cases else 1.0,
        stale_at_5_rate=round(stale_slots / total_slots, 4) if total_slots else 0.0,
        avg_effective_tokens=round(eff_tokens_sum / count, 2) if count else 0.0,
        e2e_latency_p50_ms=_percentile(latencies_ms, 50.0),
        e2e_latency_p95_ms=_percentile(latencies_ms, 95.0),
        regression_suite_pass_rate=regression_pass_rate,
    )
    return metrics, trajectories


async def run_offline_policy_evolution(
    dataset_path: Path,
    *,
    baseline_profile: BaselineProfileLiteral = "stage1_legacy",
    baseline_policy_override: PolicyConfig | None = None,
    dev_ratio: float = 0.5,
    seed: int = 0,
    tolerances: ParetoTolerances | None = None,
    extra_dev_trajectories: Sequence[TrajectoryRecord] = (),
) -> PolicyEvolutionReport:
    dataset, dataset_root, dataset_sha256 = load_bench_dataset(dataset_path)
    redaction_issues = validate_bench_redaction(dataset_root)
    baseline_policy = baseline_policy_override or BASELINE_PROFILES[baseline_profile]
    dev_cases, held_out_cases = split_bench_cases(dataset.cases, dev_ratio=dev_ratio, seed=seed)

    # Cache deterministic sandbox verification receipts across policy evaluations:
    # sandbox tests depend only on the PR harness, not on retrieval/review policy parameters.
    verification_cache: dict[str, object] = {}

    baseline_dev, dev_trajectories = await evaluate_cases_under_policy(
        cases=dev_cases,
        knowledge_base=dataset.knowledge_base,
        dataset_root=dataset_root,
        policy=baseline_policy,
        split="dev",
        include_regression_suite=False,
        verification_cache=verification_cache,
    )
    baseline_held_out, _ = await evaluate_cases_under_policy(
        cases=held_out_cases,
        knowledge_base=dataset.knowledge_base,
        dataset_root=dataset_root,
        policy=baseline_policy,
        split="held_out",
        include_regression_suite=True,
        verification_cache=verification_cache,
    )

    reflector = PolicyReflector()
    attribution_report = reflector.reflect(
        baseline_policy,
        [*dev_trajectories, *extra_dev_trajectories],
    )

    evaluated_candidates: list[CandidateEvaluationResult] = []
    for proposal in attribution_report.proposals:
        cand_dev, _ = await evaluate_cases_under_policy(
            cases=dev_cases,
            knowledge_base=dataset.knowledge_base,
            dataset_root=dataset_root,
            policy=proposal.policy,
            split="dev",
            include_regression_suite=False,
            verification_cache=verification_cache,
        )
        cand_held_out, _ = await evaluate_cases_under_policy(
            cases=held_out_cases,
            knowledge_base=dataset.knowledge_base,
            dataset_root=dataset_root,
            policy=proposal.policy,
            split="held_out",
            include_regression_suite=True,
            verification_cache=verification_cache,
        )
        gate_decision = evaluate_pareto_gate(
            candidate_label=proposal.candidate_label,
            baseline=baseline_held_out,
            candidate=cand_held_out,
            tolerances=tolerances,
        )
        evaluated_candidates.append(
            CandidateEvaluationResult(
                proposal=proposal,
                dev_metrics=cand_dev,
                held_out_metrics=cand_held_out,
                gate_decision=gate_decision,
            )
        )

    final_candidates, winner = select_pareto_winner(evaluated_candidates)
    if winner is not None:
        final_decision: Literal["promoted", "rejected"] = "promoted"
        decision_reason = (
            f"Candidate {winner.proposal.candidate_label} strictly improved held-out metrics "
            f"({', '.join(winner.gate_decision.strictly_improved_metrics)}) with zero degradation "
            f"on quality, builtin regression suite, latency, and token cost."
        )
        promoted_policy = winner.proposal.policy
        promoted_sha = promoted_policy.canonical_sha256()
        selected_label = winner.proposal.candidate_label
    else:
        final_decision = "rejected"
        if not final_candidates:
            decision_reason = "No actionable failure patterns detected on dev split; baseline policy retained."
        else:
            reasons = [
                f"{item.proposal.candidate_label}: {'; '.join(item.gate_decision.rejection_reasons)}"
                for item in final_candidates
            ]
            decision_reason = "All candidates rejected by held-out Pareto gate -> " + " | ".join(reasons)
        promoted_policy = None
        promoted_sha = None
        selected_label = None

    return PolicyEvolutionReport(
        dataset_name=dataset.dataset_name,
        dataset_sha256=dataset_sha256,
        split_strategy=f"stratified_hash_v1(dev_ratio={dev_ratio},seed={seed})",
        baseline_profile=baseline_profile,
        dev_case_count=len(dev_cases),
        held_out_case_count=len(held_out_cases),
        redaction_violations=len(redaction_issues),
        baseline_policy=baseline_policy,
        baseline_policy_sha256=baseline_policy.canonical_sha256(),
        baseline_dev_metrics=baseline_dev,
        baseline_held_out_metrics=baseline_held_out,
        attribution_report=attribution_report,
        candidates=final_candidates,
        selected_candidate_label=selected_label,
        final_decision=final_decision,
        decision_reason=decision_reason,
        promoted_policy=promoted_policy,
        promoted_policy_sha256=promoted_sha,
        limitations=[
            "Reflector receives only dev-split trajectories (and optional DB feedback); held-out cases never enter attribution or proposal generation.",
            "Offline deterministic evaluation uses 128d hash embeddings and NoopLLM rather than live LLM completions.",
            "Small-N held-out folds (e.g., 11 cases) can leave rare single-case failure modes in only one fold; unchanged metrics are reported verbatim.",
        ],
    )


def _metric_rows(base: SplitEvalMetrics, cand: SplitEvalMetrics) -> list[tuple[str, str, str, str]]:
    specs = [
        ("blocking_precision", "{:.4f}", "{:+.4f}"),
        ("false_blocking_rate", "{:.4f}", "{:+.4f}"),
        ("recall_at_1", "{:.4f}", "{:+.4f}"),
        ("recall_at_5", "{:.4f}", "{:+.4f}"),
        ("mrr", "{:.4f}", "{:+.4f}"),
        ("stale_at_5_rate", "{:.4f}", "{:+.4f}"),
        ("root_cause_top1_rate", "{:.4f}", "{:+.4f}"),
        ("regression_suite_pass_rate", "{:.4f}", "{:+.4f}"),
        ("avg_effective_tokens", "{:.1f}", "{:+.1f}"),
        ("e2e_latency_p95_ms", "{:.2f}", "{:+.2f}"),
    ]
    rows: list[tuple[str, str, str, str]] = []
    for name, val_fmt, delta_fmt in specs:
        b = float(getattr(base, name))
        c = float(getattr(cand, name))
        rows.append((name, val_fmt.format(b), val_fmt.format(c), delta_fmt.format(c - b)))
    return rows


def format_evolution_report_text(report: PolicyEvolutionReport) -> str:
    lines = [
        f"DevHelm Offline Policy Evolution Report: {report.dataset_name}",
        f"Dataset SHA256: {report.dataset_sha256[:16]}",
        f"Baseline Profile: {report.baseline_profile} (sha256={report.baseline_policy_sha256[:12]})",
        f"Split: {report.split_strategy} | dev={report.dev_case_count} | held_out={report.held_out_case_count}",
        f"Redaction Violations: {report.redaction_violations}",
        f"Final Decision: {report.final_decision.upper()}"
        + (f" ({report.selected_candidate_label})" if report.selected_candidate_label else ""),
        f"Decision Reason: {report.decision_reason}",
        "",
        f"Dev Attribution Summary (trajectories={report.attribution_report.dev_trajectory_count}, "
        f"failures={report.attribution_report.failure_trajectory_count})",
    ]
    if not report.attribution_report.attributions:
        lines.append("- None")
    else:
        for attr in report.attribution_report.attributions:
            lines.append(
                f"- [{attr.category}] {attr.pattern_code} (count={attr.occurrence_count}): "
                f"{attr.root_cause_summary}"
            )

    for cand in report.candidates:
        lines.extend(
            [
                "",
                f"Candidate: {cand.proposal.candidate_label} | Gate: {cand.gate_decision.decision.upper()}",
                f"Diff: {cand.proposal.diff}",
                "metric                      dev_before  dev_after   dev_delta   ho_before   ho_after    ho_delta",
                "--------------------------  ----------  ----------  ----------  ----------  ----------  ----------",
            ]
        )
        dev_rows = _metric_rows(report.baseline_dev_metrics, cand.dev_metrics)
        ho_rows = _metric_rows(report.baseline_held_out_metrics, cand.held_out_metrics)
        for (name, db, da, dd), (_, hb, ha, hd) in zip(dev_rows, ho_rows):
            lines.append(
                f"{name:26s}  {db:10s}  {da:10s}  {dd:10s}  {hb:10s}  {ha:10s}  {hd:10s}"
            )
        if cand.gate_decision.rejection_reasons:
            lines.append("Rejection Reasons: " + "; ".join(cand.gate_decision.rejection_reasons))

    lines.extend(["", "Limitations", *(f"- {item}" for item in report.limitations)])
    return "\n".join(lines)


def format_evolution_report_markdown(report: PolicyEvolutionReport) -> str:
    lines = [
        f"# DevHelm Offline Policy Evolution Report: {report.dataset_name}",
        "",
        f"- Dataset SHA256: `{report.dataset_sha256[:16]}`",
        f"- Baseline Profile: `{report.baseline_profile}` (`sha256={report.baseline_policy_sha256[:12]}`)",
        f"- Split: `{report.split_strategy}` (`dev={report.dev_case_count}`, `held_out={report.held_out_case_count}`)",
        f"- Redaction Violations: `{report.redaction_violations}`",
        f"- Final Decision: **`{report.final_decision.upper()}`**"
        + (f" (`{report.selected_candidate_label}`)" if report.selected_candidate_label else ""),
        f"- Reason: {report.decision_reason}",
        "",
        "## Dev-Split Attributions",
        "",
    ]
    if not report.attribution_report.attributions:
        lines.append("- None")
    else:
        for attr in report.attribution_report.attributions:
            lines.append(
                f"- `{attr.category}` / `{attr.pattern_code}` (`n={attr.occurrence_count}`): {attr.root_cause_summary}"
            )

    for cand in report.candidates:
        lines.extend(
            [
                "",
                f"## Candidate `{cand.proposal.candidate_label}` (`{cand.gate_decision.decision.upper()}`)",
                "",
                f"- Policy Diff: `{cand.proposal.diff}`",
                "",
                "| Metric | Dev Before | Dev After | Dev Delta | Held-Out Before | Held-Out After | Held-Out Delta |",
                "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        dev_rows = _metric_rows(report.baseline_dev_metrics, cand.dev_metrics)
        ho_rows = _metric_rows(report.baseline_held_out_metrics, cand.held_out_metrics)
        for (name, db, da, dd), (_, hb, ha, hd) in zip(dev_rows, ho_rows):
            lines.append(f"| `{name}` | `{db}` | `{da}` | `{dd}` | `{hb}` | `{ha}` | `{hd}` |")
        if cand.gate_decision.rejection_reasons:
            lines.append("")
            lines.append("- Rejection Reasons: " + "; ".join(cand.gate_decision.rejection_reasons))

    lines.extend(["", "## Limitations", "", *(f"- {item}" for item in report.limitations)])
    return "\n".join(lines) + "\n"
