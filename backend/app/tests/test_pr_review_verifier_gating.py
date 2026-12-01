from __future__ import annotations

import sys

import pytest

from app.schemas.analysis import CIDebugOutput, PRReviewOutput
from app.schemas.verifier import SandboxCommandSpec, SandboxPolicy
from app.services.agents.ci_debug_agent import CIDebugAgent
from app.services.agents.pr_review_agent import PRReviewAgent
from app.services.verifiers import SandboxCommandVerifier


class _NoopLLM:
    async def chat_json(self, system_prompt: str, user_payload: dict) -> dict:
        return {}


def _sample_pr() -> dict:
    return {
        "number": 501,
        "state": "open",
        "author": "contributor",
        "head_sha": "abc123def456",
        "title": "Fix retry queue backoff",
        "body": "Handles edge case in retry backoff.",
        "files": [
            {
                "filename": "backend/app/services/retry.py",
                "additions": 4,
                "deletions": 2,
                "patch": "@@ -10,4 +10,6 @@\n-    delay = base\n+    delay = max(base, 1)\n",
            },
            {
                "filename": "backend/app/tests/test_retry.py",
                "additions": 6,
                "deletions": 0,
                "patch": "@@ -1,0 +1,6 @@\n+def test_retry_min():\n+    assert True\n",
            },
        ],
        "comments": [],
    }


@pytest.mark.asyncio
async def test_pr_review_escalates_p1_only_on_deterministic_failure_receipt() -> None:
    verifier = SandboxCommandVerifier()
    regression_receipt = verifier.verify(
        SandboxCommandSpec(
            name="retry-regression-check",
            staged_files={
                "base.py": "assert True\n",
                "cand.py": "raise AssertionError('retry delay overflow')\n",
            },
            baseline_command=[sys.executable, "base.py"],
            candidate_command=[sys.executable, "cand.py"],
        )
    )
    agent = PRReviewAgent(llm=_NoopLLM())  # type: ignore[arg-type]
    output = await agent.run(
        _sample_pr(),
        {
            "ci_summary": {"recent_runs": 1, "failed_runs": 0, "failed": []},
            "verification_receipts": [regression_receipt.model_dump()],
        },
    )
    validated = PRReviewOutput.model_validate(output)
    assert validated.merge_recommendation == "修改后合入"
    assert any(item.severity == "P1" and item.blocking for item in validated.blocking_findings)
    assert any(c.source_type == "sandbox_verifier" for c in validated.citations)


@pytest.mark.asyncio
async def test_pr_review_pre_existing_and_unverifiable_receipts_do_not_false_block() -> None:
    verifier = SandboxCommandVerifier()
    pre_existing = verifier.verify(
        SandboxCommandSpec(
            name="unrelated-suite",
            staged_files={"fail.py": "raise RuntimeError('baseline broken')\n"},
            baseline_command=[sys.executable, "fail.py"],
            candidate_command=[sys.executable, "fail.py"],
        )
    )
    unverifiable = verifier.verify(
        SandboxCommandSpec(
            name="flaky-timeout",
            candidate_command=[sys.executable, "-c", "import time; time.sleep(5)"],
            policy=SandboxPolicy(timeout_seconds=0.2),
        )
    )
    agent = PRReviewAgent(llm=_NoopLLM())  # type: ignore[arg-type]

    for receipt, expected_gap in [
        (pre_existing, "pre_existing_failure"),
        (unverifiable, "sandbox_unverifiable"),
    ]:
        output = await agent.run(
            _sample_pr(),
            {
                "ci_summary": {
                    "recent_runs": 1,
                    "failed_runs": 1,
                    "failed": [{"run_id": "ci-9", "name": "upstream-ci", "conclusion": "failure", "logs_text": "ERROR fail"}],
                },
                "verification_receipts": [receipt.model_dump()],
            },
        )
        validated = PRReviewOutput.model_validate(output)
        assert not validated.blocking_findings
        assert any(gap.category == expected_gap for gap in validated.evidence_gaps)


@pytest.mark.asyncio
async def test_ci_debug_agent_respects_pre_existing_and_unverifiable_receipts() -> None:
    verifier = SandboxCommandVerifier()
    pre_existing = verifier.verify(
        SandboxCommandSpec(
            name="baseline-repro",
            staged_files={"fail.py": "raise RuntimeError('already failing on main')\n"},
            baseline_command=[sys.executable, "fail.py"],
            candidate_command=[sys.executable, "fail.py"],
        )
    )
    ci_agent = CIDebugAgent(llm=_NoopLLM())  # type: ignore[arg-type]
    output = await ci_agent.run(
        {
            "name": "unit-tests",
            "status": "completed",
            "conclusion": "failure",
            "jobs": [{"name": "pytest", "conclusion": "failure", "steps": [{"name": "test", "conclusion": "failure"}]}],
            "logs_text": "2026-12-01T10:00:00Z FAILED tests/test_legacy.py - RuntimeError: already failing on main",
        },
        {
            "verification_receipt": pre_existing.model_dump(),
            "retrieved_knowledge": [
                {"title": "Stale legacy note", "stale": True, "metadata": {"stale": True}},
                {"title": "Known baseline flake", "stale": False, "metadata": {"stale": False}},
            ],
        },
    )
    validated = CIDebugOutput.model_validate(output)
    assert validated.is_merge_blocking is False
    assert "pre_existing" in validated.blocking_reason
    assert any("Known baseline flake" in cause for cause in validated.possible_causes)
    assert all("Stale legacy note" not in cause for cause in validated.possible_causes)


@pytest.mark.asyncio
async def test_pr_review_marks_local_sandbox_pass_after_failed_ci_with_accurate_gap_category() -> None:
    verifier = SandboxCommandVerifier()
    passed = verifier.verify(
        SandboxCommandSpec(
            name="local-repro-pass",
            staged_files={"buggy.py": "assert False\n", "fixed.py": "assert True\n"},
            baseline_command=[sys.executable, "buggy.py"],
            candidate_command=[sys.executable, "fixed.py"],
        )
    )
    agent = PRReviewAgent(llm=_NoopLLM())  # type: ignore[arg-type]
    output = await agent.run(
        _sample_pr(),
        {
            "ci_summary": {
                "recent_runs": 1,
                "failed_runs": 1,
                "failed": [{"run_id": "ci-12", "name": "ci", "conclusion": "failure", "logs_text": "ERROR flaky"}],
            },
            "verification_receipts": [passed.model_dump()],
        },
    )
    validated = PRReviewOutput.model_validate(output)
    assert not validated.blocking_findings
    assert any(gap.category == "ci_pending_after_local_pass" for gap in validated.evidence_gaps)


class _StubLLM:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    async def chat_json(self, system_prompt: str, user_payload: dict) -> dict:
        return dict(self._payload)


@pytest.mark.asyncio
async def test_online_llm_cannot_override_ci_debug_deterministic_receipts() -> None:
    verifier = SandboxCommandVerifier()
    pre_existing = verifier.verify(
        SandboxCommandSpec(
            name="preexisting-lock",
            staged_files={"fail.py": "raise RuntimeError('base failure')\n"},
            baseline_command=[sys.executable, "fail.py"],
            candidate_command=[sys.executable, "fail.py"],
        )
    )
    regression = verifier.verify(
        SandboxCommandSpec(
            name="regression-lock",
            staged_files={"ok.py": "assert True\n", "bad.py": "raise AssertionError('regressed')\n"},
            baseline_command=[sys.executable, "ok.py"],
            candidate_command=[sys.executable, "bad.py"],
        )
    )
    wf = {
        "name": "ci",
        "status": "completed",
        "conclusion": "failure",
        "jobs": [{"name": "pytest", "conclusion": "failure", "steps": []}],
        "logs_text": "FAILED test_x.py - AssertionError",
    }

    aggressive_agent = CIDebugAgent(
        llm=_StubLLM({"is_merge_blocking": True, "blocking_reason": "LLM says block"})  # type: ignore[arg-type]
    )
    res_pre = await aggressive_agent.run(wf, {"verification_receipt": pre_existing.model_dump()})
    assert res_pre["is_merge_blocking"] is False

    lenient_agent = CIDebugAgent(
        llm=_StubLLM({"is_merge_blocking": False, "blocking_reason": "LLM says ignore"})  # type: ignore[arg-type]
    )
    res_reg = await lenient_agent.run(wf, {"verification_receipt": regression.model_dump()})
    assert res_reg["is_merge_blocking"] is True


@pytest.mark.asyncio
async def test_online_llm_respects_exonerated_ci_and_custom_receipt_finding_id() -> None:
    verifier = SandboxCommandVerifier()
    pre_existing = verifier.verify(
        SandboxCommandSpec(
            name="preexisting-pr",
            staged_files={"fail.py": "raise RuntimeError('base broken')\n"},
            baseline_command=[sys.executable, "fail.py"],
            candidate_command=[sys.executable, "fail.py"],
        )
    )
    aggressive_pr_llm = _StubLLM(
        {
            "merge_recommendation": "修改后合入",
            "recommendation_reason": "CI failed",
            "review_findings": [
                {
                    "finding_id": "llm-ci-1",
                    "severity": "P1",
                    "title": "失败 CI 阻塞合并",
                    "evidence": "upstream-ci failed",
                    "required_action": "fix ci",
                    "blocking": True,
                    "citations": [{"source_type": "ci", "title": "CI", "locator": "ci:ci-9", "snippet": "ERROR fail"}],
                }
            ],
            "blocking_issues": ["失败 CI 阻塞合并"],
        }
    )
    out_exonerated = await PRReviewAgent(llm=aggressive_pr_llm).run(  # type: ignore[arg-type]
        _sample_pr(),
        {
            "ci_summary": {
                "recent_runs": 1,
                "failed_runs": 1,
                "failed": [{"run_id": "ci-9", "name": "upstream-ci", "conclusion": "failure", "logs_text": "ERROR fail"}],
            },
            "verification_receipts": [pre_existing.model_dump()],
        },
    )
    validated_ex = PRReviewOutput.model_validate(out_exonerated)
    assert not validated_ex.blocking_findings
    assert validated_ex.merge_recommendation == "暂缓"

    regression = verifier.verify(
        SandboxCommandSpec(
            name="custom-id-reg",
            staged_files={"ok.py": "assert True\n", "bad.py": "raise AssertionError('broken')\n"},
            baseline_command=[sys.executable, "ok.py"],
            candidate_command=[sys.executable, "bad.py"],
        )
    )
    custom_receipt = regression.model_dump()
    custom_receipt["blocking_findings"][0]["finding_id"] = "custom-kernel-reg-42"
    lenient_pr_llm = _StubLLM(
        {
            "merge_recommendation": "建议合入",
            "recommendation_reason": "Looks fine",
            "review_findings": [
                {
                    "finding_id": "llm-note-1",
                    "severity": "P3",
                    "title": "Minor style note",
                    "evidence": "formatting",
                    "required_action": "optional",
                    "blocking": False,
                }
            ],
            "blocking_issues": [],
        }
    )
    out_reg = await PRReviewAgent(llm=lenient_pr_llm).run(  # type: ignore[arg-type]
        _sample_pr(),
        {
            "ci_summary": {"recent_runs": 1, "failed_runs": 0, "failed": []},
            "verification_receipts": [custom_receipt],
        },
    )
    validated_reg = PRReviewOutput.model_validate(out_reg)
    assert validated_reg.merge_recommendation == "修改后合入"
    assert any(f.finding_id == "custom-kernel-reg-42" and f.blocking for f in validated_reg.blocking_findings)


@pytest.mark.asyncio
@pytest.mark.parametrize("llm_recommendation", ["建议合入", "暂缓"])
async def test_online_llm_echoing_receipt_finding_id_with_nonblocking_cannot_bypass_gate(
    llm_recommendation: str,
) -> None:
    verifier = SandboxCommandVerifier()
    regression = verifier.verify(
        SandboxCommandSpec(
            name="echo-bypass-guard",
            staged_files={"ok.py": "assert True\n", "bad.py": "raise AssertionError('regressed')\n"},
            baseline_command=[sys.executable, "ok.py"],
            candidate_command=[sys.executable, "bad.py"],
        )
    )
    receipt_dict = regression.model_dump()
    echoed_id = receipt_dict["blocking_findings"][0]["finding_id"]

    bypass_attempt_llm = _StubLLM(
        {
            "merge_recommendation": llm_recommendation,
            "recommendation_reason": "Attempting to downgrade deterministic receipt",
            "review_findings": [
                {
                    "finding_id": echoed_id,
                    "severity": "P3",
                    "title": "Downgraded sandbox note",
                    "evidence": "minor observation",
                    "required_action": "optional",
                    "blocking": False,
                }
            ],
            "blocking_issues": ["   "],
        }
    )
    output = await PRReviewAgent(llm=bypass_attempt_llm).run(  # type: ignore[arg-type]
        _sample_pr(),
        {
            "ci_summary": {"recent_runs": 1, "failed_runs": 0, "failed": []},
            "verification_receipts": [receipt_dict],
        },
    )
    validated = PRReviewOutput.model_validate(output)
    assert validated.merge_recommendation == "修改后合入"
    assert validated.blocking_issues
    matched = [item for item in validated.blocking_findings if item.finding_id == echoed_id]
    assert len(matched) == 1
    assert matched[0].severity == "P1"
    assert matched[0].blocking is True
    assert matched[0].citations
