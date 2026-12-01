from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from app.schemas.devhelm_bench import BenchCase, BenchCaseGroundTruth, BenchDataset
from app.schemas.policy_evolution import (
    CandidateEvaluationResult,
    ParetoTolerances,
    PolicyCandidateProposal,
    PolicyConfig,
    RetrievalPolicyConfig,
    ReviewGatePolicyConfig,
    SplitEvalMetrics,
    TrajectoryRecord,
)
from app.services.agents.pr_review_agent import PRReviewAgent
from app.services.agents.pr_review_heuristics import detect_truncated_hunk_guard_removals
from app.services.evals.pr_readiness import run_pr_merge_readiness_eval
from app.services.rag.troubleshooting_retrieval import TroubleshootingDocument
from app.services.rsi.evolution_engine import run_offline_policy_evolution, split_bench_cases
from app.services.rsi.pareto_gate import evaluate_pareto_gate, select_pareto_winner
from app.services.rsi.reflector import PolicyReflector


class _NoopLLM:
    async def chat_json(self, _system_prompt: str, _user_payload: dict) -> dict:
        return {}


@pytest.mark.asyncio
async def test_truncated_hunk_suppression_preserves_real_auth_and_contract_blocks() -> None:
    policy_on = ReviewGatePolicyConfig(suppress_truncated_hunk_removal_fp=True, downgrade_truncated_hunk_to_gap=True)
    policy_off = ReviewGatePolicyConfig(suppress_truncated_hunk_removal_fp=False)
    agent_on = PRReviewAgent(llm=_NoopLLM(), review_policy=policy_on)  # type: ignore[arg-type]
    agent_off = PRReviewAgent(llm=_NoopLLM(), review_policy=policy_off)  # type: ignore[arg-type]

    # 1. Truncated final hunk ending mid-deletion (replacement '+' lines cut off by size cap).
    truncated_pr = {
        "number": 701,
        "state": "open",
        "author": "alice",
        "title": "Skip unreadable catalog rows",
        "body": "Per-row JSON decode guard.",
        "files": [
            {
                "filename": "backend/app/persistence/catalog.py",
                "additions": 20,
                "deletions": 6,
                "patch": (
                    "@@ -100,45 +101,72 @@ def load_item(session, user_id, name):\n"
                    "+def _decode(raw):\n"
                    "+    return raw or {}\n"
                    " def fetch_row(session, user_id, name):\n"
                    "-    stmt = select(Row).where(Row.user_id == user_id, Row.name == name.lower("
                ),
            },
            {
                "filename": "backend/tests/test_catalog.py",
                "additions": 12,
                "deletions": 0,
                "patch": "@@ -1,0 +1,12 @@\n+def test_bad_row_skipped():\n+    assert True\n",
            },
        ],
        "comments": [],
    }
    ctx_clean = {"ci_summary": {"recent_runs": 1, "failed_runs": 0, "failed": []}}

    assert len(detect_truncated_hunk_guard_removals(truncated_pr["files"])) == 1
    res_off = await agent_off.run(truncated_pr, ctx_clean)
    assert len(res_off["blocking_findings"]) == 1

    res_on = await agent_on.run(truncated_pr, ctx_clean)
    assert res_on["blocking_findings"] == []
    assert any(gap["category"] == "truncated_diff_hunk" for gap in res_on["evidence_gaps"])

    # 2. Complete hunk deleting a guard with explicit '+' replacement STILL blocks as P1.
    real_bypass_pr = {
        "number": 702,
        "state": "open",
        "author": "bob",
        "title": "Simplify route",
        "body": "",
        "files": [
            {
                "filename": "backend/app/api/routes/items.py",
                "additions": 1,
                "deletions": 1,
                "patch": (
                    "@@ -10,3 +10,3 @@\n"
                    "-async def read_item(user=Depends(require_permission('repo:read'))):\n"
                    "+async def read_item():\n"
                    "     return []\n"
                ),
            }
        ],
        "comments": [],
    }
    res_real = await agent_on.run(real_bypass_pr, ctx_clean)
    assert len(res_real["blocking_findings"]) >= 1

    # 3. Complete hunk deleting a guard at EOF (line counts match header) STILL blocks as P1.
    complete_eof_delete_pr = {
        "number": 703,
        "state": "open",
        "author": "carol",
        "title": "Remove guard line at EOF",
        "body": "",
        "files": [
            {
                "filename": "backend/app/services/guard.py",
                "additions": 0,
                "deletions": 1,
                "patch": "@@ -20,2 +20,1 @@\n def check(user):\n-    ensure_authorized(user)\n",
            }
        ],
        "comments": [],
    }
    res_eof = await agent_on.run(complete_eof_delete_pr, ctx_clean)
    assert len(res_eof["blocking_findings"]) >= 1

    # 4. Explicit auth bypass addition ALWAYS blocks even inside a truncated hunk.
    explicit_bypass_pr = {
        "number": 704,
        "state": "open",
        "author": "dave",
        "title": "Add debug bypass",
        "body": "",
        "files": [
            {
                "filename": "backend/app/api/routes/admin.py",
                "additions": 1,
                "deletions": 1,
                "patch": "@@ -10,20 +10,20 @@\n+skip_auth = True\n-require_permission('admin')",
            }
        ],
        "comments": [],
    }
    res_explicit = await agent_on.run(explicit_bypass_pr, ctx_clean)
    assert len(res_explicit["blocking_findings"]) >= 1

    # 5. Complete hunk with a '---'-prefixed removed line (e.g. SQL '--' comment at col 0)
    # must NOT be dropped as a file header and must NOT be misclassified as truncated.
    triple_dash_delete_pr = {
        "number": 705,
        "state": "open",
        "author": "eve",
        "title": "Remove top-level SQL guard line",
        "body": "",
        "files": [
            {
                "filename": "backend/app/services/sql_guard.py",
                "additions": 0,
                "deletions": 1,
                "patch": "@@ -10,2 +10,1 @@\n SELECT 1;\n--- require_permission('admin')\n",
            }
        ],
        "comments": [],
    }
    assert detect_truncated_hunk_guard_removals(triple_dash_delete_pr["files"]) == []
    res_triple_off = await agent_off.run(triple_dash_delete_pr, ctx_clean)
    res_triple_on = await agent_on.run(triple_dash_delete_pr, ctx_clean)
    assert len(res_triple_off["blocking_findings"]) >= 1
    assert len(res_triple_on["blocking_findings"]) >= 1

    # 6. Builtin PR merge-readiness regression suite remains 100% green under evolved policy.
    readiness = await run_pr_merge_readiness_eval(
        db=None,
        include_feedback=False,
        policy=PolicyConfig(review_gate=policy_on),
    )
    assert readiness["passed"] is True
    assert all((c.get("hard_rules") or {}).get("passed") for c in readiness["cases"])


def test_reflector_rejects_held_out_trajectories_and_covers_three_categories() -> None:
    reflector = PolicyReflector()
    baseline = PolicyConfig(
        retrieval=RetrievalPolicyConfig(mode="hybrid_rrf", stale_policy="downweight"),
        review_gate=ReviewGatePolicyConfig(suppress_truncated_hunk_removal_fp=False),
    )

    leaked = [
        TrajectoryRecord(
            trajectory_id="ho-leak-1",
            split="held_out",
            source="sandbox_verifier",
            outcome="false_positive_block",
        )
    ]
    with pytest.raises(ValueError, match="Anti-leakage violation"):
        reflector.reflect(baseline, leaked)

    dev_trajs = [
        TrajectoryRecord(
            trajectory_id="dev-1",
            split="dev",
            source="retrieval_eval",
            outcome="stale_doc_rank_intrusion",
            signals={"stale_hits_in_top5": 2},
        ),
        TrajectoryRecord(
            trajectory_id="dev-2",
            split="dev",
            source="retrieval_eval",
            outcome="retrieval_miss",
            signals={"expected_doc_rank": 3},
        ),
        TrajectoryRecord(
            trajectory_id="dev-3",
            split="dev",
            source="sandbox_verifier",
            outcome="false_positive_block",
            signals={"truncated_hunk_guard_removals": 1},
        ),
        TrajectoryRecord(
            trajectory_id="dev-4",
            split="db_feedback",
            source="chat_human_feedback",
            outcome="tool_retry_exhausted",
            signals={"reason": "tool_error"},
        ),
    ]
    report = reflector.reflect(baseline, dev_trajs)
    categories = {item.category for item in report.attributions}
    assert categories == {
        "retrieval_and_stale_decay",
        "review_gate_and_static_fp",
        "tool_retry_and_routing_budget",
    }
    labels = {p.candidate_label for p in report.proposals}
    assert "cand-retrieval-stale-guard" in labels
    assert "cand-review-truncated-hunk-guard" in labels
    assert "cand-tool-routing-budget" in labels
    assert "cand-combined-pareto" in labels


def test_pareto_gate_promotion_rejection_and_frontier_dominance() -> None:
    base = SplitEvalMetrics(
        split="held_out",
        case_count=10,
        blocking_precision=0.80,
        false_blocking_rate=0.20,
        root_cause_top1_rate=0.90,
        root_cause_top3_rate=1.0,
        recall_at_1=0.70,
        recall_at_3=1.0,
        recall_at_5=1.0,
        mrr=0.85,
        stale_at_5_rate=0.20,
        avg_effective_tokens=200.0,
        e2e_latency_p50_ms=50.0,
        e2e_latency_p95_ms=100.0,
        regression_suite_pass_rate=1.0,
    )

    # Strict gain with no degradation -> PROMOTED
    improved = base.model_copy(update={"mrr": 0.95, "recall_at_1": 0.90, "stale_at_5_rate": 0.0, "e2e_latency_p95_ms": 110.0})
    d_ok = evaluate_pareto_gate(candidate_label="cand-ok", baseline=base, candidate=improved)
    assert d_ok.decision == "promoted"
    assert {"mrr", "recall_at_1", "stale_at_5_rate"} <= set(d_ok.strictly_improved_metrics)

    # Identical metrics (no strict gain) -> REJECTED
    d_tie = evaluate_pareto_gate(candidate_label="cand-tie", baseline=base, candidate=base)
    assert d_tie.decision == "rejected"
    assert any("no primary quality metric strictly improved" in r for r in d_tie.rejection_reasons)

    # Quality regression -> REJECTED
    regressed_q = improved.model_copy(update={"blocking_precision": 0.75})
    d_q = evaluate_pareto_gate(candidate_label="cand-bad-q", baseline=base, candidate=regressed_q)
    assert d_q.decision == "rejected"
    assert "blocking_precision" in d_q.degraded_metrics

    # Latency regression beyond tolerance -> REJECTED
    slow = improved.model_copy(update={"e2e_latency_p95_ms": 180.0})
    d_lat = evaluate_pareto_gate(
        candidate_label="cand-slow",
        baseline=base,
        candidate=slow,
        tolerances=ParetoTolerances(max_latency_regression_ratio=0.15, latency_floor_ms=10.0),
    )
    assert d_lat.decision == "rejected"
    assert "e2e_latency_p95_ms" in d_lat.degraded_metrics

    # Token cost regression -> REJECTED
    verbose = improved.model_copy(update={"avg_effective_tokens": 240.0})
    d_tok = evaluate_pareto_gate(candidate_label="cand-tok", baseline=base, candidate=verbose)
    assert d_tok.decision == "rejected"
    assert "avg_effective_tokens" in d_tok.degraded_metrics

    # Builtin regression suite failure -> REJECTED
    reg_drop = improved.model_copy(update={"regression_suite_pass_rate": 0.90})
    d_reg = evaluate_pareto_gate(candidate_label="cand-reg", baseline=base, candidate=reg_drop)
    assert d_reg.decision == "rejected"
    assert "regression_suite_pass_rate" in d_reg.degraded_metrics

    # Pareto dominance selection: cand-dom strictly dominates cand-weak -> cand-weak marked rejected
    stronger = improved.model_copy(update={"false_blocking_rate": 0.0, "blocking_precision": 1.0})
    d_strong = evaluate_pareto_gate(candidate_label="cand-strong", baseline=base, candidate=stronger)
    items = [
        CandidateEvaluationResult(
            proposal=PolicyCandidateProposal(candidate_label="cand-weak", policy=PolicyConfig()),
            dev_metrics=improved,
            held_out_metrics=improved,
            gate_decision=d_ok,
        ),
        CandidateEvaluationResult(
            proposal=PolicyCandidateProposal(candidate_label="cand-strong", policy=PolicyConfig()),
            dev_metrics=stronger,
            held_out_metrics=stronger,
            gate_decision=d_strong,
        ),
    ]
    updated, winner = select_pareto_winner(items)
    assert winner is not None
    assert winner.proposal.candidate_label == "cand-strong"
    weak_after = next(item for item in updated if item.proposal.candidate_label == "cand-weak")
    assert weak_after.gate_decision.decision == "rejected"


@pytest.mark.asyncio
async def test_split_fold_offline_evolution_and_monochrome_cli(tmp_path: Path) -> None:
    kb = [
        TroubleshootingDocument(
            doc_id="doc-stale-timeout",
            title="Legacy timeout runbook (superseded)",
            content="TimeoutError: connection refused during package fetch timeout old guide",
            source_type="knowledge_file",
            stale=True,
            superseded_by="doc-fresh-timeout",
        ),
        TroubleshootingDocument(
            doc_id="doc-fresh-timeout",
            title="Current timeout troubleshooting guide",
            content="TimeoutError: connection refused during package fetch timeout check proxy",
            source_type="knowledge_file",
            stale=False,
        ),
    ]
    cases = []
    for idx in range(6):
        is_block = idx < 2
        cases.append(
            BenchCase(
                case_id=f"synth-case-{idx}",
                repo="example/service",
                title=f"Fix timeout handling #{idx}",
                body="Synthetic offline evolution case.",
                raw_ci_log="2026-12-01T12:00:00Z ERROR TimeoutError: connection refused during package fetch timeout",
                ci_failed_runs=1 if is_block else 0,
                ci_conclusion="failure" if is_block else "success",
                changed_files=[
                    {
                        "filename": f"backend/app/services/mod_{idx}.py",
                        "additions": 2,
                        "deletions": 1,
                        "patch": "@@ -1,2 +1,3 @@\n-old = 1\n+new = 2\n",
                    },
                    {
                        "filename": f"backend/tests/test_mod_{idx}.py",
                        "additions": 5,
                        "deletions": 0,
                        "patch": "@@ -1,0 +1,5 @@\n+def test_ok():\n+    assert True\n",
                    },
                ],
                ground_truth=BenchCaseGroundTruth(
                    root_cause_category="infra_timeout_unverifiable",
                    pr_introduced=is_block,
                    should_block=is_block,
                    expected_doc_ids=["doc-fresh-timeout"],
                ),
            )
        )

    dev_split, ho_split = split_bench_cases(cases, dev_ratio=0.5, seed=0)
    assert len(dev_split) == 3 and len(ho_split) == 3
    assert {c.case_id for c in dev_split}.isdisjoint({c.case_id for c in ho_split})

    dataset = BenchDataset(dataset_name="synthetic-rsi-unit", knowledge_base=kb, cases=cases)
    dataset_file = tmp_path / "dataset.json"
    dataset_file.write_text(dataset.model_dump_json(indent=2), encoding="utf-8")

    report = await run_offline_policy_evolution(
        dataset_file,
        baseline_profile="stage1_legacy",
        dev_ratio=0.5,
        seed=0,
    )
    assert report.final_decision == "promoted"
    assert report.baseline_held_out_metrics.stale_at_5_rate > 0.0
    assert report.promoted_policy is not None
    assert report.promoted_policy.retrieval.stale_policy == "filter"

    repo_root = Path(__file__).resolve().parents[3]
    proc = subprocess.run(
        [
            sys.executable,
            str(repo_root / "scripts" / "run_policy_evolution.py"),
            "--dataset",
            str(dataset_file),
            "--baseline-profile",
            "stage1_legacy",
            "--format",
            "text",
            "--fail-on-redaction",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "Final Decision: PROMOTED" in proc.stdout
    assert "\x1b[" not in proc.stdout

    json_proc = subprocess.run(
        [
            sys.executable,
            str(repo_root / "scripts" / "run_policy_evolution.py"),
            "--dataset",
            str(dataset_file),
            "--baseline-profile",
            "stage1_legacy",
            "--format",
            "json",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    parsed = json.loads(json_proc.stdout)
    assert parsed["final_decision"] == "promoted"
