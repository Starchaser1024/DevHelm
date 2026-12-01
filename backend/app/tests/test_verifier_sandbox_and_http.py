from __future__ import annotations

import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.schemas.verifier import SandboxCommandSpec, SandboxPolicy
from app.services.verifiers import (
    HTTPBehavioralVerifier,
    SandboxCommandVerifier,
    Verifier,
    linux_unshare_net_supported,
)


def test_verifiers_conform_to_unified_protocol() -> None:
    assert isinstance(SandboxCommandVerifier(), Verifier)
    assert isinstance(HTTPBehavioralVerifier(), Verifier)


def test_sandbox_red_to_green_produces_deterministic_sha256_receipt() -> None:
    verifier = SandboxCommandVerifier()
    spec = SandboxCommandSpec(
        name="strip-whitespace-fix",
        staged_files={
            "buggy.py": "def normalize(v): return v\nassert normalize('  abc ') == 'abc'\n",
            "fixed.py": "def normalize(v): return v.strip()\nassert normalize('  abc ') == 'abc'\n",
        },
        baseline_command=[sys.executable, "buggy.py"],
        candidate_command=[sys.executable, "fixed.py"],
    )

    receipt = verifier.verify(spec)
    assert receipt.status == "passed"
    assert receipt.transition == "red_to_green"
    assert receipt.deterministic is True
    assert receipt.should_block_p1 is False
    assert receipt.baseline_receipt is not None and receipt.baseline_receipt.exit_code != 0
    assert receipt.candidate_receipt is not None and receipt.candidate_receipt.exit_code == 0
    assert len(receipt.receipt_sha256) == 64
    assert len(receipt.evidence_anchors) == 2
    assert all(anchor.source_type == "sandbox_verifier" for anchor in receipt.evidence_anchors)


def test_sandbox_regression_escalates_to_p1_and_pre_existing_does_not() -> None:
    verifier = SandboxCommandVerifier()

    regression_receipt = verifier.verify(
        SandboxCommandSpec(
            name="contract-regression",
            staged_files={
                "baseline_ok.py": "assert 1 + 1 == 2\n",
                "candidate_bad.py": "raise AssertionError('broken contract')\n",
            },
            baseline_command=[sys.executable, "baseline_ok.py"],
            candidate_command=[sys.executable, "candidate_bad.py"],
        )
    )
    assert regression_receipt.status == "failed"
    assert regression_receipt.transition == "regression"
    assert regression_receipt.should_block_p1 is True
    assert len(regression_receipt.blocking_findings) == 1
    assert regression_receipt.blocking_findings[0]["severity"] == "P1"

    pre_existing_receipt = verifier.verify(
        SandboxCommandSpec(
            name="unrelated-baseline-fail",
            staged_files={
                "both_fail.py": "raise RuntimeError('pre-existing fixture outage')\n",
            },
            baseline_command=[sys.executable, "both_fail.py"],
            candidate_command=[sys.executable, "both_fail.py"],
        )
    )
    assert pre_existing_receipt.status == "failed"
    assert pre_existing_receipt.transition == "pre_existing"
    assert pre_existing_receipt.should_block_p1 is False
    assert not pre_existing_receipt.blocking_findings
    assert len(pre_existing_receipt.evidence_gaps) == 1


def test_sandbox_enforces_env_allowlist_readonly_inputs_and_timeout(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "unit-test-redacted-gh-value")
    monkeypatch.setenv("OPENAI_API_KEY", "unit-test-redacted-llm-value")

    source_dir = tmp_path / "fixture_src"
    source_dir.mkdir()
    (source_dir / "data.txt").write_text("immutable-content", encoding="utf-8")

    verifier = SandboxCommandVerifier()
    env_and_ro_receipt = verifier.verify(
        SandboxCommandSpec(
            name="isolation-boundary",
            source_dir=str(source_dir),
            candidate_command=[
                sys.executable,
                "-c",
                (
                    "import os; "
                    "assert 'GITHUB_TOKEN' not in os.environ; "
                    "assert 'OPENAI_API_KEY' not in os.environ; "
                    "written = False\n"
                    "try:\n"
                    "    open('data.txt', 'w').write('mutated')\n"
                    "    written = True\n"
                    "except PermissionError:\n"
                    "    pass\n"
                    "assert not written, 'readonly input was writable'"
                ),
            ],
            policy=SandboxPolicy(timeout_seconds=5.0, readonly_inputs=True, network_isolated=True),
        )
    )
    assert env_and_ro_receipt.status == "passed"
    assert (source_dir / "data.txt").read_text(encoding="utf-8") == "immutable-content"

    timeout_receipt = verifier.verify(
        SandboxCommandSpec(
            name="hanging-test",
            candidate_command=[sys.executable, "-c", "import time; time.sleep(5)"],
            policy=SandboxPolicy(timeout_seconds=0.25),
        )
    )
    assert timeout_receipt.status == "unverifiable"
    assert timeout_receipt.transition == "unverifiable"
    assert timeout_receipt.deterministic is False
    assert timeout_receipt.should_block_p1 is False
    assert timeout_receipt.candidate_receipt is not None and timeout_receipt.candidate_receipt.timed_out is True
    assert len(timeout_receipt.evidence_gaps) == 1


@pytest.mark.skipif(not linux_unshare_net_supported(), reason="unprivileged unshare -rn unavailable")
def test_sandbox_network_isolation_blocks_outbound_connect() -> None:
    verifier = SandboxCommandVerifier()
    receipt = verifier.verify(
        SandboxCommandSpec(
            name="network-isolated-check",
            candidate_command=[
                sys.executable,
                "-c",
                (
                    "import socket\n"
                    "s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
                    "s.settimeout(1.0)\n"
                    "blocked = False\n"
                    "try:\n"
                    "    s.connect(('192.0.2.1', 80))\n"
                    "except OSError:\n"
                    "    blocked = True\n"
                    "assert blocked\n"
                ),
            ],
            policy=SandboxPolicy(timeout_seconds=5.0, network_isolated=True),
        )
    )
    assert receipt.status == "passed"
    assert receipt.candidate_receipt is not None
    assert receipt.candidate_receipt.network_isolation_mode == "linux_unshare_net"


def test_sandbox_spec_rejects_path_traversal_and_secret_env() -> None:
    with pytest.raises(ValidationError):
        SandboxCommandSpec(
            name="bad-path",
            staged_files={"../escape.py": "print(1)"},
            candidate_command=[sys.executable, "-c", "pass"],
        )
    with pytest.raises(ValidationError):
        SandboxPolicy(extra_env={"API_KEY": "forbidden"})


def test_http_behavioral_verifier_adapts_change_verifier_v1_report() -> None:
    verifier = HTTPBehavioralVerifier()
    base_report = {
        "report_version": 1,
        "generated_at": "2026-12-01T10:00:00+08:00",
        "task": {
            "id": 7,
            "name": "Orders API behavioral check",
            "requirement": "Enforce tenant isolation",
            "baseline_url": "http://127.0.0.1:18001",
            "candidate_url": "http://127.0.0.1:18002",
        },
        "rule_version": {"id": 1, "version": 2, "status": "confirmed", "note": "v2"},
        "run": {"id": 9, "status": "completed", "started_at": "2026-12-01T10:00:00+08:00"},
        "summary": {"headline": "1 regression detected", "total_checks": 1, "executed_checks": 1},
        "checks": [
            {
                "id": "tenant-acl",
                "name": "Cross-tenant GET returns 403",
                "category": "existing_behavior",
                "classification": {"code": "regression", "label": "回归", "reason": "403 -> 200"},
                "diff_summary": "HTTP 403 -> HTTP 200",
            }
        ],
    }

    regression = verifier.verify(base_report)
    assert regression.verifier_kind == "http_behavioral"
    assert regression.status == "failed"
    assert regression.transition == "regression"
    assert regression.deterministic is True
    assert regression.should_block_p1 is True
    assert regression.evidence_anchors[0].source_type == "acceptance_report"

    draft_report = {**base_report, "rule_version": {"id": 1, "version": 2, "status": "draft", "note": "draft"}}
    draft_receipt = verifier.verify(draft_report)
    assert draft_receipt.status == "unverifiable"
    assert draft_receipt.should_block_p1 is False
    assert not draft_receipt.blocking_findings
    assert len(draft_receipt.evidence_gaps) == 1

    mixed_report = {
        **base_report,
        "checks": [
            {
                "id": "kept-endpoint",
                "name": "Existing endpoint unchanged",
                "category": "existing_behavior",
                "classification": {"code": "kept", "label": "保持一致", "reason": "both passed"},
                "diff_summary": "HTTP 200 -> HTTP 200",
            },
            {
                "id": "legacy-broken",
                "name": "Legacy pre-existing failure",
                "category": "existing_behavior",
                "classification": {"code": "pre_existing", "label": "原有问题", "reason": "both failed"},
                "diff_summary": "HTTP 500 -> HTTP 500",
            },
        ],
    }
    mixed_receipt = verifier.verify(mixed_report)
    assert mixed_receipt.should_block_p1 is False
    assert any(gap["category"] == "pre_existing_failure" for gap in mixed_receipt.evidence_gaps)


def test_sandbox_isolates_baseline_and_candidate_tmp_and_overwrites_readonly_source(tmp_path: Path) -> None:
    source_dir = tmp_path / "ro_src"
    source_dir.mkdir()
    ro_file = source_dir / "config.txt"
    ro_file.write_text("old", encoding="utf-8")
    ro_file.chmod(0o444)

    verifier = SandboxCommandVerifier()
    # Script writes a marker into TMPDIR on first run and exits 1; if baseline and candidate
    # shared TMPDIR, candidate would see the marker and falsely report red_to_green.
    stateful_script = (
        "import os, pathlib, sys\n"
        "marker = pathlib.Path(os.environ['TMPDIR']) / 'seen.flag'\n"
        "assert pathlib.Path('config.txt').read_text() == 'overridden'\n"
        "if marker.exists(): sys.exit(0)\n"
        "marker.write_text('1')\n"
        "sys.exit(1)\n"
    )
    try:
        receipt = verifier.verify(
            SandboxCommandSpec(
                name="cross-phase-isolation",
                source_dir=str(source_dir),
                staged_files={"config.txt": "overridden", "check.py": stateful_script},
                baseline_command=[sys.executable, "check.py"],
                candidate_command=[sys.executable, "check.py"],
                policy=SandboxPolicy(timeout_seconds=5.0, readonly_inputs=True),
            )
        )
        assert receipt.transition == "pre_existing"
        assert receipt.should_block_p1 is False
    finally:
        ro_file.chmod(0o600)


def test_sandbox_bounds_child_stdout_memory_capture() -> None:
    verifier = SandboxCommandVerifier()
    receipt = verifier.verify(
        SandboxCommandSpec(
            name="bounded-stdout",
            candidate_command=[sys.executable, "-c", "print('A' * 200000)"],
            policy=SandboxPolicy(timeout_seconds=5.0, max_output_bytes=2048),
        )
    )
    assert receipt.status == "passed"
    assert receipt.candidate_receipt is not None
    assert len(receipt.candidate_receipt.stdout_excerpt) <= 900
