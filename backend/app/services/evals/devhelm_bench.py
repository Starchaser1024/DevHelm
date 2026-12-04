from __future__ import annotations

import hashlib
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

from app.schemas.devhelm_bench import (
    BenchBlockingSummary,
    BenchCaseInput,
    BenchCaseResult,
    BenchDataset,
    BenchMetricsReport,
    BenchVerificationSpec,
)
from app.schemas.policy_evolution import PolicyConfig
from app.schemas.verifier import SandboxCommandSpec, VerificationReceipt
from app.services.agents.ci_debug_agent import CIDebugAgent
from app.services.agents.pr_review_agent import PRReviewAgent
from app.services.context_compression import estimate_tokens
from app.services.evals.recall_ablation import (
    RecallAblationCase,
    format_ablation_table,
    run_recall_ablation,
)
from app.services.log_fingerprint import scrub_log_text
from app.services.rag.troubleshooting_retrieval import (
    TroubleshootingQuery,
    TroubleshootingRetriever,
)
from app.services.verifiers import HTTPBehavioralVerifier, SandboxCommandVerifier

_SAFE_EMAIL_DOMAINS: frozenset[str] = frozenset(
    {
        "example.com",
        "example.org",
        "example.net",
        "localhost",
        "users.noreply.github.com",
    }
)
_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])"
    r"([A-Za-z0-9](?:[A-Za-z0-9._%+-]{0,62}[A-Za-z0-9])?)"
    r"@([A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*\.[A-Za-z]{2,10})\b"
)

_LOCAL_PATH_PATTERN = re.compile(
    r"(?:/home/[A-Za-z0-9_.-]+|/Users/[A-Za-z0-9_.-]+|"
    + r"/data/" + r"llm-local|"
    + r"\b[A-Za-z]:\\(?:Users|Projects|data|work|dev)\\)"
)
_ORCH_TRACE_PATTERN = re.compile(
    "(?:" + "|".join(
        [
            "orca_" + "session_id",
            r"\bbot-" + r"5\b",
            "总控" + "管家",
            r"\bvault-" + r"ctl\b",
            r"\bdispatch" + r":[A-Za-z0-9_-]+",
            r"\.workbuddy-" + "ai",
        ]
    ) + ")"
)

_REDACTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "secret-material",
        re.compile(
            r"(?:\bgh[pousr]_[A-Za-z0-9]{20,}\b"
            r"|\bsk-[A-Za-z0-9_-]{20,}\b"
            r"|\bAIza[0-9A-Za-z_-]{20,}\b"
            r"|\bAKIA[A-Z0-9]{16}\b"
            r"|-----BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY-----)"
        ),
    ),
    (
        "private-lan-ip",
        re.compile(
            r"\b(?:192\.168\.\d{1,3}\.\d{1,3}|10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b"
        ),
    ),
    ("local-abs-path", _LOCAL_PATH_PATTERN),
    ("internal-orchestration-trace", _ORCH_TRACE_PATTERN),
)

_ROOT_CAUSE_SIGNAL_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("rocm_wave64_bitmask_or_shuffle", ("wave64", "wave-64", "warp", "ballot", "shfl", "shift exponent", "undefined behavior", "bitmask", "rocm")),
    ("concurrency_transaction_race", ("race", "concurrent", "transaction", "atomic", "watch", "lock", "deadlock")),
    ("whitespace_or_empty_handling", ("whitespace", "strip", "blank", "empty", "null", "hyphen")),
    ("mutable_default_state", ("mutable default", "shared default", "shared instance", "deepcopy")),
    ("async_sync_fallback", ("asyncio", "to_thread", "async", "attributeerror", "event loop")),
    ("cross_platform_metadata", ("windows", "stale", "metadata", "stat", "package", "file version")),
    ("serialization_or_parsing_boundary", ("serializ", "jsondecodeerror", "non-json", "corrupt", "unreadable", "bytes", "decode")),
    ("token_or_input_budget_bounds", ("token", "truncat", "budget", "offset", "limit", "cap")),
    ("secret_or_config_precedence", ("secret", "credential", "precedence", "duplicate", "override")),
    ("pre_existing_ci_failure", ("pre-existing", "baseline", "already failing", "unrelated")),
    ("infra_timeout_unverifiable", ("timeout", "timed out", "connection refused", "unreachable")),
    ("build", ("build failed", "compilation", "compile error", "nvcc", "tsc", "webpack", "vite", "rollup", "bundler", "type error", "static_assert", "mypy")),
    ("dependency", ("dependency", "modulenotfounderror", "importerror", "cannot find module", "pip install", "npm err", "lockfile", "wheel", "no matching distribution")),
    ("lint", ("ruff", "eslint", "flake8", "biome", "lint", "formatter", "unused import")),
    ("permission", ("permission", "forbidden", "eacces", "unauthorized", "rbac", "403")),
    ("environment", ("environment variable", "missing env", "not set", "env var", "workflow env")),
    ("test", ("unit test", "fixture", "contract", "teardown", "test failed", "tests failed", "failed tests")),
)

# Corroborating prior weight for CIDebugAgent's generic failure_type classification.
# Narrower CI classes get a stronger boost; "test" stays modest so specialized fault categories win when evidenced.
_CI_FAILURE_TYPE_BONUS: dict[str, float] = {
    "build": 1.5,
    "dependency": 1.5,
    "lint": 1.5,
    "permission": 1.5,
    "environment": 1.5,
    "test": 0.75,
}


class _OfflineNoopLLM:
    async def chat_json(self, system_prompt: str, user_payload: dict[str, Any]) -> dict[str, Any]:
        return {}


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return round(ordered[index], 2)


def validate_bench_redaction(dataset_dir: Path) -> list[str]:
    violations: list[str] = []
    if not dataset_dir.exists():
        return [f"dataset path does not exist: {dataset_dir}"]
    targets = [dataset_dir] if dataset_dir.is_file() else sorted(p for p in dataset_dir.rglob("*") if p.is_file())
    for file_path in targets:
        if file_path.suffix.lower() in {".pyc", ".png", ".jpg", ".pdf", ".sqlite", ".db", ".gz"}:
            continue
        try:
            text = file_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        rel = file_path.name if dataset_dir.is_file() else file_path.relative_to(dataset_dir).as_posix()
        for line_no, line in enumerate(text.splitlines(), start=1):
            for rule_id, pattern in _REDACTION_PATTERNS:
                match = pattern.search(line)
                if match:
                    violations.append(f"{rel}:{line_no}: [{rule_id}] matched {match.group(0)!r}")
            for email_match in _EMAIL_RE.finditer(line):
                domain = email_match.group(2).lower()
                if domain not in _SAFE_EMAIL_DOMAINS and not any(
                    domain.endswith(f".{safe}") for safe in _SAFE_EMAIL_DOMAINS
                ):
                    violations.append(f"{rel}:{line_no}: [personal-email] matched {email_match.group(0)!r}")
    return violations


def load_bench_dataset(dataset_path: Path) -> tuple[BenchDataset, Path, str]:
    resolved = dataset_path.resolve()
    manifest_file = resolved / "dataset.json" if resolved.is_dir() else resolved
    dataset_root = manifest_file.parent
    raw_bytes = manifest_file.read_bytes()
    dataset_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    dataset = BenchDataset.model_validate(json.loads(raw_bytes.decode("utf-8")))
    return dataset, dataset_root, dataset_sha256


def _resolve_command(command: list[str] | None) -> list[str] | None:
    if command is None:
        return None
    return [sys.executable if token == "$PYTHON" else token for token in command]


def _run_case_verification(
    spec: BenchVerificationSpec | None,
    *,
    dataset_root: Path,
    sandbox_verifier: SandboxCommandVerifier,
    http_verifier: HTTPBehavioralVerifier,
) -> VerificationReceipt | None:
    if spec is None:
        return None
    if spec.kind == "http_behavioral":
        if not spec.http_report:
            return None
        return http_verifier.verify(spec.http_report)

    if not spec.candidate_command:
        return None
    source_dir: str | None = None
    if spec.harness_rel_dir:
        candidate_dir = (dataset_root / spec.harness_rel_dir).resolve()
        candidate_dir.relative_to(dataset_root.resolve())
        source_dir = str(candidate_dir)

    sandbox_spec = SandboxCommandSpec(
        name=spec.name,
        candidate_command=_resolve_command(spec.candidate_command) or [],
        baseline_command=_resolve_command(spec.baseline_command),
        source_dir=source_dir,
        staged_files=dict(spec.staged_files),
        policy=spec.policy,
    )
    return sandbox_verifier.verify(sandbox_spec)


def _predict_root_cause_top3(
    blind: BenchCaseInput,
    *,
    retrieval_hits: list[dict[str, Any]],
    ci_debug: dict[str, Any],
) -> list[str]:
    """Infer ranked root-cause categories strictly from unlabeled text and CIDebugAgent output."""
    scrubbed = scrub_log_text(blind.raw_ci_log)
    non_stale_hits = [hit for hit in retrieval_hits if not hit.get("stale")]
    primary_text = " ".join(
        [
            str(ci_debug.get("first_error") or ""),
            str(ci_debug.get("root_cause") or ""),
            " ".join(str(x) for x in ci_debug.get("possible_causes") or []),
            scrubbed.canonical_signature,
        ]
    ).lower()
    kb_top1_text = (
        f"{non_stale_hits[0].get('title', '')} {non_stale_hits[0].get('snippet', '')}".lower()
        if non_stale_hits
        else ""
    )
    kb_rest_text = " ".join(
        f"{hit.get('title', '')} {hit.get('snippet', '')}" for hit in non_stale_hits[1:3]
    ).lower()
    context_text = " ".join(
        [
            blind.title,
            " ".join(str(item.get("filename") or "") for item in blind.changed_files),
        ]
    ).lower()

    fallback_type = str(ci_debug.get("failure_type") or "").strip().lower()
    scored_rules: list[tuple[float, str]] = []
    for category, keywords in _ROOT_CAUSE_SIGNAL_RULES:
        score = (
            2.5 * sum(1 for kw in keywords if kw in primary_text)
            + 2.0 * sum(1 for kw in keywords if kw in kb_top1_text)
            + 0.75 * sum(1 for kw in keywords if kw in kb_rest_text)
            + 1.0 * sum(1 for kw in keywords if kw in context_text)
        )
        if category == fallback_type:
            score += _CI_FAILURE_TYPE_BONUS.get(category, 0.0)
        if score > 0.0:
            scored_rules.append((score, category))
    scored_rules.sort(key=lambda pair: (pair[0], pair[1]), reverse=True)

    ranked_categories = [category for _score, category in scored_rules[:3]]
    if fallback_type and fallback_type != "unknown" and fallback_type not in ranked_categories and len(ranked_categories) < 3:
        ranked_categories.append(fallback_type)
    return ranked_categories[:3]


def _blocking_summary(pairs: list[tuple[bool, bool]]) -> BenchBlockingSummary:
    predicted_blocks = sum(1 for _expected, pred in pairs if pred)
    true_positives = sum(1 for expected, pred in pairs if expected and pred)
    non_blocking_gt = sum(1 for expected, _pred in pairs if not expected)
    false_positives = sum(1 for expected, pred in pairs if not expected and pred)
    precision = round(true_positives / predicted_blocks, 4) if predicted_blocks else 1.0
    false_block_rate = round(false_positives / non_blocking_gt, 4) if non_blocking_gt else 0.0
    return BenchBlockingSummary(
        predicted_blocks=predicted_blocks,
        true_positive_blocks=true_positives,
        false_positive_blocks=false_positives,
        non_blocking_ground_truth=non_blocking_gt,
        blocking_precision=precision,
        false_blocking_rate=false_block_rate,
    )


async def run_devhelm_bench(
    dataset_path: Path,
    *,
    top_k: int = 5,
    policy: PolicyConfig | None = None,
) -> BenchMetricsReport:
    dataset, dataset_root, dataset_sha256 = load_bench_dataset(dataset_path)
    redaction_issues = validate_bench_redaction(dataset_root)
    effective_policy = policy or PolicyConfig()
    effective_top_k = max(top_k, effective_policy.retrieval.top_k, 5)

    retriever = TroubleshootingRetriever(dataset.knowledge_base)
    sandbox_verifier = SandboxCommandVerifier()
    http_verifier = HTTPBehavioralVerifier()
    pr_agent = PRReviewAgent(
        llm=_OfflineNoopLLM(),  # type: ignore[arg-type]
        review_policy=effective_policy.review_gate,
    )
    ci_agent = CIDebugAgent(llm=_OfflineNoopLLM())  # type: ignore[arg-type]

    ablation_cases: list[RecallAblationCase] = []
    for case in dataset.cases:
        if not case.ground_truth.expected_doc_ids:
            continue
        blind = case.to_blind_input()
        ablation_cases.append(
            RecallAblationCase(
                query=TroubleshootingQuery(
                    query_id=f"q-{blind.blind_id}",
                    raw_log=blind.raw_ci_log,
                    title=blind.title,
                    changed_files=[str(f.get("filename") or "") for f in blind.changed_files if f.get("filename")],
                    top_k=max(top_k, 5),
                ),
                relevant_doc_ids=list(case.ground_truth.expected_doc_ids),
            )
        )
    recall_ablation = run_recall_ablation(dataset.knowledge_base, ablation_cases, top_k=max(top_k, 5))

    case_results: list[BenchCaseResult] = []
    baseline_pairs: list[tuple[bool, bool]] = []
    gated_pairs: list[tuple[bool, bool]] = []
    latencies_ms: list[float] = []

    raw_tokens_total = 0
    scrubbed_tokens_total = 0
    root_cause_top1_hits = 0
    root_cause_top3_hits = 0
    sandbox_total = 0
    sandbox_r2g_total = 0
    sandbox_r2g_passed = 0
    sandbox_transition_checked = 0
    sandbox_transition_matched = 0

    for case in dataset.cases:
        blind = case.to_blind_input()
        gt = case.ground_truth

        started = time.perf_counter()
        scrubbed = scrub_log_text(blind.raw_ci_log)
        raw_tok = estimate_tokens(blind.raw_ci_log)
        scrubbed_tok = estimate_tokens(
            scrubbed.canonical_signature if scrubbed.canonical_signature != "<EMPTY_LOG>" else ""
        )
        raw_tokens_total += raw_tok
        scrubbed_tokens_total += scrubbed_tok

        query = TroubleshootingQuery(
            query_id=f"q-{blind.blind_id}",
            raw_log=blind.raw_ci_log,
            title=blind.title,
            changed_files=[str(f.get("filename") or "") for f in blind.changed_files if f.get("filename")],
            top_k=effective_top_k,
        )
        retrieval = retriever.search(
            query,
            mode=effective_policy.retrieval.mode,
            stale_policy=effective_policy.retrieval.stale_policy,
            rrf_k=effective_policy.retrieval.rrf_k,
            rrf_weight_fingerprint=effective_policy.retrieval.rrf_weight_fingerprint,
            rrf_weight_bm25=effective_policy.retrieval.rrf_weight_bm25,
            rrf_weight_vector=effective_policy.retrieval.rrf_weight_vector,
            stale_score_multiplier=effective_policy.retrieval.stale_score_multiplier,
            fingerprint_match_bonus=effective_policy.retrieval.fingerprint_match_bonus,
        )
        retrieved_dicts = [hit.model_dump() for hit in retrieval.hits]

        receipt = _run_case_verification(
            blind.verification_spec,
            dataset_root=dataset_root,
            sandbox_verifier=sandbox_verifier,
            http_verifier=http_verifier,
        )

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
        base_context = {
            "ci_summary": ci_summary,
            "project_documents": blind.project_documents,
        }
        baseline_review = await pr_agent.run(pr_payload, base_context)
        baseline_block = len(baseline_review.get("blocking_findings") or []) > 0

        gated_context = dict(base_context)
        if receipt is not None:
            gated_context["verification_receipts"] = [receipt.model_dump()]
        gated_review = await pr_agent.run(pr_payload, gated_context)
        gated_block = len(gated_review.get("blocking_findings") or []) > 0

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
                "verification_receipt": receipt.model_dump() if receipt is not None else None,
            },
        )
        predicted_top3 = _predict_root_cause_top3(
            blind,
            retrieval_hits=retrieved_dicts,
            ci_debug=ci_debug,
        )
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        latencies_ms.append(elapsed_ms)

        hit_top1 = bool(predicted_top3) and predicted_top3[0] == gt.root_cause_category
        hit_top3 = gt.root_cause_category in predicted_top3
        if hit_top1:
            root_cause_top1_hits += 1
        if hit_top3:
            root_cause_top3_hits += 1

        baseline_pairs.append((gt.should_block, baseline_block))
        gated_pairs.append((gt.should_block, gated_block))

        sandbox_executed = receipt is not None and receipt.verifier_kind == "sandbox_command"
        transition_matched: bool | None = None
        if sandbox_executed and receipt is not None:
            sandbox_total += 1
            if gt.expected_transition == "red_to_green":
                sandbox_r2g_total += 1
                if receipt.transition == "red_to_green":
                    sandbox_r2g_passed += 1
            if gt.expected_transition is not None:
                sandbox_transition_checked += 1
                transition_matched = receipt.transition == gt.expected_transition
                if transition_matched:
                    sandbox_transition_matched += 1

        case_results.append(
            BenchCaseResult(
                case_id=case.case_id,
                repo=blind.repo,
                root_cause_expected=gt.root_cause_category,
                root_cause_predicted_top3=predicted_top3,
                root_cause_hit_top1=hit_top1,
                root_cause_hit_top3=hit_top3,
                expected_should_block=gt.should_block,
                baseline_predicted_block=baseline_block,
                gated_predicted_block=gated_block,
                sandbox_executed=sandbox_executed,
                sandbox_transition=receipt.transition if receipt else None,
                sandbox_expected_transition=gt.expected_transition,
                sandbox_transition_matched=transition_matched,
                sandbox_receipt_sha256=receipt.receipt_sha256 if receipt else None,
                sandbox_network_mode=(
                    receipt.candidate_receipt.network_isolation_mode
                    if receipt and receipt.candidate_receipt
                    else None
                ),
                raw_input_tokens=raw_tok,
                scrubbed_input_tokens=scrubbed_tok,
                e2e_latency_ms=elapsed_ms,
            )
        )

    total_cases = len(dataset.cases)
    baseline_blocking = _blocking_summary(baseline_pairs)
    gated_blocking = _blocking_summary(gated_pairs)
    avg_raw_tok = round(raw_tokens_total / total_cases, 2) if total_cases else 0.0
    avg_scrubbed_tok = round(scrubbed_tokens_total / total_cases, 2) if total_cases else 0.0
    log_reduction = round(max(0.0, 1.0 - (avg_scrubbed_tok / avg_raw_tok)), 4) if avg_raw_tok > 0 else 0.0

    return BenchMetricsReport(
        dataset_name=dataset.dataset_name,
        dataset_sha256=dataset_sha256,
        evaluation_mode="deterministic_offline",
        model_config_summary="deterministic offline (deterministic_embedding=128d, NoopLLM, real isolated SandboxCommandVerifier)",
        case_count=total_cases,
        repos_covered=sorted({case.repo for case in dataset.cases}),
        redaction_violations=len(redaction_issues),
        root_cause_top1_rate=round(root_cause_top1_hits / total_cases, 4) if total_cases else 0.0,
        root_cause_top3_rate=round(root_cause_top3_hits / total_cases, 4) if total_cases else 0.0,
        baseline_blocking=baseline_blocking,
        gated_blocking=gated_blocking,
        false_blocking_rate_delta=round(
            gated_blocking.false_blocking_rate - baseline_blocking.false_blocking_rate, 4
        ),
        sandbox_total_cases=sandbox_total,
        sandbox_red_to_green_total=sandbox_r2g_total,
        sandbox_red_to_green_pass_at_1=round(sandbox_r2g_passed / sandbox_r2g_total, 4) if sandbox_r2g_total else 0.0,
        sandbox_transition_match_rate=(
            round(sandbox_transition_matched / sandbox_transition_checked, 4) if sandbox_transition_checked else 0.0
        ),
        recall_ablation=recall_ablation,
        e2e_latency_p50_ms=_percentile(latencies_ms, 50.0),
        e2e_latency_p95_ms=_percentile(latencies_ms, 95.0),
        e2e_latency_mean_ms=round(sum(latencies_ms) / len(latencies_ms), 2) if latencies_ms else 0.0,
        avg_raw_input_tokens=avg_raw_tok,
        avg_scrubbed_input_tokens=avg_scrubbed_tok,
        log_token_reduction_rate=log_reduction,
        estimated_api_cost_usd=0.0,
        limitations=[
            "Offline deterministic mode evaluates scrubber, BM25/RRF/heuristic rerank, PRReviewAgent/CIDebugAgent rules, and real SandboxCommandVerifier without external LLM generation.",
            "Vector channel uses deterministic 128d hash embeddings rather than dense neural embeddings; absolute Recall@5/MRR with neural embeddings should be measured separately.",
            "Sandbox verification executes self-contained local reproductions rather than full upstream GPU/CUDA CI clusters.",
        ],
        cases=case_results,
    )


def format_bench_report_text(report: BenchMetricsReport) -> str:
    lines = [
        f"DevHelm-Bench Report: {report.dataset_name}",
        f"Dataset SHA256: {report.dataset_sha256[:16]}",
        f"Mode: {report.evaluation_mode}",
        f"Config: {report.model_config_summary}",
        f"Cases: {report.case_count} | Repos: {', '.join(report.repos_covered)}",
        f"Redaction Violations: {report.redaction_violations}",
        "",
        "Summary Metrics",
        "metric                              value",
        "----------------------------------  --------------------------------",
        f"root_cause_hit_top1                 {report.root_cause_top1_rate:.4f}",
        f"root_cause_hit_top3                 {report.root_cause_top3_rate:.4f}",
        f"baseline_blocking_precision         {report.baseline_blocking.blocking_precision:.4f}",
        f"baseline_false_blocking_rate        {report.baseline_blocking.false_blocking_rate:.4f}",
        f"gated_blocking_precision            {report.gated_blocking.blocking_precision:.4f}",
        f"gated_false_blocking_rate           {report.gated_blocking.false_blocking_rate:.4f}",
        f"false_blocking_rate_delta           {report.false_blocking_rate_delta:+.4f}",
        f"sandbox_red_to_green_pass_at_1      {report.sandbox_red_to_green_pass_at_1:.4f} ({report.sandbox_red_to_green_total} cases)",
        f"sandbox_transition_match_rate       {report.sandbox_transition_match_rate:.4f} ({report.sandbox_total_cases} cases)",
        f"avg_raw_log_tokens                  {report.avg_raw_input_tokens:.1f}",
        f"avg_scrubbed_log_tokens             {report.avg_scrubbed_input_tokens:.1f}",
        f"log_token_reduction_rate            {report.log_token_reduction_rate * 100:.1f}%",
        f"e2e_latency_p50_ms                  {report.e2e_latency_p50_ms:.2f}",
        f"e2e_latency_p95_ms                  {report.e2e_latency_p95_ms:.2f}",
        f"e2e_latency_mean_ms                 {report.e2e_latency_mean_ms:.2f}",
        f"estimated_api_cost_usd              ${report.estimated_api_cost_usd:.4f}",
        "",
        "Recall Ablation",
        format_ablation_table(report.recall_ablation),
        "",
        "Limitations",
        *(f"- {item}" for item in report.limitations),
    ]
    return "\n".join(lines)


def format_bench_report_markdown(report: BenchMetricsReport) -> str:
    lines = [
        f"# DevHelm-Bench Report: {report.dataset_name}",
        "",
        f"- Dataset SHA256: `{report.dataset_sha256[:16]}`",
        f"- Evaluation mode: `{report.evaluation_mode}` ({report.model_config_summary})",
        f"- Cases: `{report.case_count}` across `{len(report.repos_covered)}` repos ({', '.join(report.repos_covered)})",
        f"- Redaction violations: `{report.redaction_violations}`",
        "",
        "## Core Metrics",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Root-Cause Hit@1 | {report.root_cause_top1_rate:.4f} |",
        f"| Root-Cause Hit@3 | {report.root_cause_top3_rate:.4f} |",
        f"| Baseline Blocking Precision | {report.baseline_blocking.blocking_precision:.4f} |",
        f"| Baseline False Blocking Rate | {report.baseline_blocking.false_blocking_rate:.4f} |",
        f"| Verifier-Gated Blocking Precision | {report.gated_blocking.blocking_precision:.4f} |",
        f"| Verifier-Gated False Blocking Rate | {report.gated_blocking.false_blocking_rate:.4f} ({report.false_blocking_rate_delta:+.4f}) |",
        f"| Sandbox RED->GREEN Pass@1 | {report.sandbox_red_to_green_pass_at_1:.4f} ({report.sandbox_red_to_green_total} cases) |",
        f"| Sandbox Transition Match Rate | {report.sandbox_transition_match_rate:.4f} ({report.sandbox_total_cases} cases) |",
        f"| Avg Raw / Scrubbed Log Tokens | {report.avg_raw_input_tokens:.1f} -> {report.avg_scrubbed_input_tokens:.1f} (-{report.log_token_reduction_rate * 100:.1f}%) |",
        f"| E2E Latency P50 / P95 (ms) | {report.e2e_latency_p50_ms:.2f} / {report.e2e_latency_p95_ms:.2f} |",
        f"| Estimated API Cost (USD) | ${report.estimated_api_cost_usd:.4f} |",
        "",
        "## Recall Ablation",
        "",
        "| Mode | Recall@1 | Recall@3 | Recall@5 | MRR | Stale@5 | Raw Tokens | Eff Tokens | Token Reduction | P95 (ms) |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for mode in report.recall_ablation.modes:
        lines.append(
            f"| {mode.mode} | {mode.recall_at_1:.4f} | {mode.recall_at_3:.4f} | {mode.recall_at_5:.4f} "
            f"| {mode.mrr:.4f} | {mode.stale_at_5_rate:.4f} | {mode.avg_raw_tokens:.1f} "
            f"| {mode.avg_effective_tokens:.1f} | {mode.token_reduction_rate * 100:.1f}% | {mode.p95_latency_ms:.2f} |"
        )
    lines.extend(["", "## Limitations", "", *(f"- {item}" for item in report.limitations)])
    return "\n".join(lines) + "\n"
