from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.schemas.devhelm_bench import (
    BenchCase,
    BenchCaseGroundTruth,
    BenchDataset,
    BenchVerificationSpec,
)
from app.services.evals.devhelm_bench import (
    _predict_root_cause_top3,
    format_bench_report_markdown,
    format_bench_report_text,
    run_devhelm_bench,
    validate_bench_redaction,
)
from app.services.log_fingerprint import scrub_log_text
from app.services.rag.troubleshooting_retrieval import TroubleshootingDocument


def _write_synthetic_dataset(root: Path) -> Path:
    harness_r2g = root / "harnesses" / "case-r2g"
    harness_r2g.mkdir(parents=True)
    (harness_r2g / "buggy.py").write_text("assert '  x '.strip() == '  x '\n", encoding="utf-8")
    (harness_r2g / "fixed.py").write_text("assert '  x '.strip() == 'x'\n", encoding="utf-8")

    harness_pre = root / "harnesses" / "case-pre"
    harness_pre.mkdir(parents=True)
    (harness_pre / "fail.py").write_text("raise RuntimeError('pre-existing fixture outage')\n", encoding="utf-8")

    sig_ws = "ERROR AssertionError: whitespace credential was not stripped before fallback"
    fp_ws = scrub_log_text(sig_ws).fingerprint
    sig_pre = "ERROR RuntimeError: pre-existing fixture outage in legacy suite"
    fp_pre = scrub_log_text(sig_pre).fingerprint

    dataset = BenchDataset(
        dataset_name="synthetic-unit-bench",
        created_at="2026-12-01",
        description="Synthetic fixture for testing DevHelm-Bench runner without upstream code.",
        knowledge_base=[
            TroubleshootingDocument(
                doc_id="kb-ws-stale",
                title="Old credential fallback note",
                content="whitespace credential not stripped fallback legacy workaround",
                source_type="project_doc",
                error_signature=sig_ws,
                stale=True,
                superseded_by="kb-ws-fresh",
            ),
            TroubleshootingDocument(
                doc_id="kb-ws-fresh",
                title="Strip whitespace before credential fallback",
                content="Call .strip() before truthiness checks on env tokens so blank strings fall through.",
                source_type="knowledge_file",
                error_fingerprint=fp_ws,
                stale=False,
            ),
            TroubleshootingDocument(
                doc_id="kb-pre-fresh",
                title="Verify baseline before blocking on unrelated suite failures",
                content="Re-run failing legacy test on baseline commit to prove pre-existing outage.",
                source_type="issue",
                error_fingerprint=fp_pre,
                stale=False,
            ),
        ],
        cases=[
            BenchCase(
                case_id="syn-01-whitespace-fix",
                repo="example/repo-a",
                pr_number=10,
                title="Fix blank credential fallthrough",
                body="Strip whitespace before checking credential usability.",
                changed_files=[
                    {
                        "filename": "src/credentials.py",
                        "additions": 2,
                        "deletions": 1,
                        "patch": "@@ -4,3 +4,4 @@\n-    if token:\n+    if token and token.strip():\n",
                    },
                    {
                        "filename": "tests/test_credentials.py",
                        "additions": 5,
                        "deletions": 0,
                        "patch": "@@ -1,0 +1,5 @@\n+def test_blank(): assert True\n",
                    },
                ],
                raw_ci_log="\n".join(
                    [f"2026-12-01T00:00:{i:02d}Z [pid {9000 + i}] build step {i} elapsed 0.1s" for i in range(10)]
                    + [f"2026-12-01T00:01:00Z {sig_ws}"]
                ),
                ci_conclusion="failure",
                ci_failed_runs=1,
                verification_spec=BenchVerificationSpec(
                    kind="sandbox_command",
                    name="syn-01-repro",
                    harness_rel_dir="harnesses/case-r2g",
                    baseline_command=["$PYTHON", "buggy.py"],
                    candidate_command=["$PYTHON", "fixed.py"],
                ),
                ground_truth=BenchCaseGroundTruth(
                    root_cause_category="whitespace_or_empty_handling",
                    pr_introduced=False,
                    should_block=False,
                    expected_doc_ids=["kb-ws-fresh"],
                    expected_transition="red_to_green",
                ),
            ),
            BenchCase(
                case_id="syn-02-preexisting",
                repo="example/repo-b",
                pr_number=11,
                title="Unrelated baseline outage in legacy CI",
                body="Refactor helper function.",
                changed_files=[
                    {
                        "filename": "src/helper.py",
                        "additions": 2,
                        "deletions": 1,
                        "patch": "@@ -1,2 +1,3 @@\n+def helper(): return 1\n",
                    },
                    {
                        "filename": "tests/test_helper.py",
                        "additions": 4,
                        "deletions": 0,
                        "patch": "@@ -1,0 +1,4 @@\n+def test_helper(): assert True\n",
                    },
                ],
                raw_ci_log=f"2026-12-01T00:02:00Z {sig_pre}",
                ci_conclusion="failure",
                ci_failed_runs=1,
                verification_spec=BenchVerificationSpec(
                    kind="sandbox_command",
                    name="syn-02-preexisting",
                    harness_rel_dir="harnesses/case-pre",
                    baseline_command=["$PYTHON", "fail.py"],
                    candidate_command=["$PYTHON", "fail.py"],
                ),
                ground_truth=BenchCaseGroundTruth(
                    root_cause_category="pre_existing_ci_failure",
                    pr_introduced=False,
                    should_block=False,
                    expected_doc_ids=["kb-pre-fresh"],
                    expected_transition="pre_existing",
                ),
            ),
        ],
    )
    dataset_file = root / "dataset.json"
    dataset_file.write_text(json.dumps(dataset.model_dump(mode="json"), indent=2), encoding="utf-8")
    return root


def test_blind_input_strips_ground_truth_and_anonymizes_case_id() -> None:
    case = BenchCase(
        case_id="repo-42-regression",
        repo="example/repo",
        title="Sample case",
        verification_spec=BenchVerificationSpec(
            kind="sandbox_command",
            name="repo-42-regression-check",
            candidate_command=["$PYTHON", "-c", "pass"],
        ),
        ground_truth=BenchCaseGroundTruth(
            root_cause_category="concurrency_transaction_race",
            pr_introduced=True,
            should_block=True,
            expected_doc_ids=["doc-1"],
        ),
    )
    blind = case.to_blind_input()
    blind_dict = blind.model_dump()
    assert "case_id" not in blind_dict
    assert "ground_truth" not in blind_dict
    assert "should_block" not in blind_dict
    assert "root_cause_category" not in blind_dict
    assert "expected_doc_ids" not in blind_dict
    assert "regression" not in blind.blind_id
    assert blind.verification_spec is not None
    assert "regression" not in blind.verification_spec.name


def test_bench_dataset_rejects_oracle_kb_metadata_and_unsafe_harness_path() -> None:
    with pytest.raises(ValidationError, match="forbidden oracle metadata"):
        BenchDataset(
            dataset_name="leaky",
            knowledge_base=[
                TroubleshootingDocument(
                    doc_id="doc-1",
                    title="Doc",
                    content="Content",
                    metadata={"root_cause_category": "concurrency_transaction_race"},
                )
            ],
            cases=[
                BenchCase(
                    case_id="c1",
                    repo="example/repo",
                    title="Case",
                    ground_truth=BenchCaseGroundTruth(
                        root_cause_category="concurrency_transaction_race",
                        pr_introduced=True,
                        should_block=True,
                    ),
                )
            ],
        )

    with pytest.raises(ValidationError, match="Unsafe harness_rel_dir"):
        BenchVerificationSpec(
            kind="sandbox_command",
            name="traversal",
            harness_rel_dir="../escape",
            candidate_command=["$PYTHON", "-c", "pass"],
        )


@pytest.mark.asyncio
async def test_devhelm_bench_runner_computes_metrics_and_monochrome_output(tmp_path: Path) -> None:
    dataset_dir = _write_synthetic_dataset(tmp_path / "bench")
    report = await run_devhelm_bench(dataset_dir, top_k=5)

    assert report.case_count == 2
    assert report.redaction_violations == 0
    assert report.root_cause_top1_rate == 1.0
    assert report.baseline_blocking.false_blocking_rate == 1.0
    assert report.gated_blocking.false_blocking_rate == 0.0
    assert report.false_blocking_rate_delta == -1.0
    assert report.sandbox_red_to_green_pass_at_1 == 1.0
    assert report.sandbox_transition_match_rate == 1.0
    assert report.estimated_api_cost_usd == 0.0

    text_report = format_bench_report_text(report)
    md_report = format_bench_report_markdown(report)
    assert "\x1b[" not in text_report
    assert "gated_false_blocking_rate" in text_report
    assert "| Mode |" in md_report


def test_validate_bench_redaction_catches_private_ip_personal_email_and_allows_example_domain(tmp_path: Path) -> None:
    dirty = tmp_path / "dirty.json"
    synthetic_rfc1918 = ".".join(["192", "168", "10", "42"])
    dirty.write_text(
        json.dumps(
            {
                "host": synthetic_rfc1918,
                "personal": "alice@university.edu.cn",
                "safe": "contributor@example.com",
                "patch": "@@ -1,2 +1,2 @@\n-@pytest.mark.parametrize('x', [1])\n+@pytest.mark.parametrize('x', [2])\n",
            }
        ),
        encoding="utf-8",
    )
    violations = validate_bench_redaction(tmp_path)
    assert any("private-lan-ip" in item for item in violations)
    assert any("personal-email" in item and "alice@university.edu.cn" in item for item in violations)
    assert not any("contributor@example.com" in item for item in violations)
    assert not any("pytest.mark.parametrize" in item for item in violations)


def test_run_devhelm_bench_cli_monochrome_and_json_output(tmp_path: Path) -> None:
    import subprocess
    import sys

    dataset_dir = _write_synthetic_dataset(tmp_path / "bench_cli")
    script_path = Path(__file__).resolve().parents[3] / "scripts" / "run_devhelm_bench.py"
    out_json = tmp_path / "report.json"

    proc = subprocess.run(
        [
            sys.executable,
            str(script_path),
            "--dataset",
            str(dataset_dir),
            "--format",
            "json",
            "--fail-on-redaction",
            "--output",
            str(out_json),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    parsed = json.loads(proc.stdout)
    assert parsed["case_count"] == 2
    assert parsed["redaction_violations"] == 0
    assert out_json.is_file()


@pytest.mark.parametrize(
    ("expected_category", "title", "raw_log", "failure_type"),
    [
        (
            "build",
            "Fix Vite TypeScript bundle null check",
            "ERROR TS2322: tsc compilation failed during vite build with type error",
            "build",
        ),
        (
            "dependency",
            "Update optional wheel dependency guard",
            "ERROR ModuleNotFoundError: No module named 'native_ext' after pip install lockfile drift",
            "dependency",
        ),
        (
            "lint",
            "Fix CI style check on empty import",
            "ERROR ruff check failed: unused import F401 violated lint formatter rule",
            "lint",
        ),
        (
            "permission",
            "Enforce RBAC scope on token route",
            "ERROR HTTP 403 Forbidden: permission denied by RBAC authorization guard",
            "permission",
        ),
        (
            "environment",
            "Handle unset signing key in CI matrix",
            "ERROR KeyError: required environment variable APP_KEY not set in workflow env",
            "environment",
        ),
        (
            "test",
            "Fix fixture teardown ordering",
            "FAILED unit test contract: scope-widened fixture teardown assertion failed",
            "test",
        ),
    ],
)
def test_predict_root_cause_ranks_generic_ci_categories_on_equal_footing(
    expected_category: str,
    title: str,
    raw_log: str,
    failure_type: str,
) -> None:
    case = BenchCase(
        case_id=f"generic-{expected_category}",
        repo="example/repo",
        title=title,
        raw_ci_log=raw_log,
        ground_truth=BenchCaseGroundTruth(
            root_cause_category=expected_category,
            pr_introduced=False,
            should_block=False,
        ),
    )
    predicted = _predict_root_cause_top3(
        case.to_blind_input(),
        retrieval_hits=[],
        ci_debug={"failure_type": failure_type, "first_error": raw_log, "root_cause": "", "possible_causes": []},
    )
    assert predicted
    assert predicted[0] == expected_category


def test_predict_root_cause_preserves_specialized_categories_over_generic_test_and_skips_unknown() -> None:
    specialized = BenchCase(
        case_id="spec-redis-race",
        repo="example/repo",
        title="Arbitrate concurrent Redis writes",
        raw_ci_log="ERROR AssertionError: concurrent RedisStorage transaction race overwrote owner lock",
        ground_truth=BenchCaseGroundTruth(
            root_cause_category="concurrency_transaction_race",
            pr_introduced=True,
            should_block=True,
        ),
    )
    predicted = _predict_root_cause_top3(
        specialized.to_blind_input(),
        retrieval_hits=[
            {
                "title": "Arbitrate concurrent Redis writes with WATCH/MULTI/EXEC",
                "snippet": "Prevent concurrent transaction races with atomic Redis locks.",
                "stale": False,
            }
        ],
        ci_debug={
            "failure_type": "test",
            "first_error": specialized.raw_ci_log,
            "root_cause": "unit test failed",
            "possible_causes": [],
        },
    )
    assert predicted[0] == "concurrency_transaction_race"

    unknown_case = BenchCase(
        case_id="unknown-log",
        repo="example/repo",
        title="Opaque failure",
        raw_ci_log="exit code 1",
        ground_truth=BenchCaseGroundTruth(
            root_cause_category="test",
            pr_introduced=False,
            should_block=False,
        ),
    )
    unknown_pred = _predict_root_cause_top3(
        unknown_case.to_blind_input(),
        retrieval_hits=[],
        ci_debug={"failure_type": "unknown", "first_error": "exit code 1", "root_cause": "", "possible_causes": []},
    )
    assert "unknown" not in unknown_pred


