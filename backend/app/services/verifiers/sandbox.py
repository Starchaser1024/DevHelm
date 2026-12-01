from __future__ import annotations

import hashlib
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from functools import lru_cache
from pathlib import Path
from typing import IO, Any, Literal

from app.schemas.verifier import (
    CommandExecutionReceipt,
    EvidenceAnchor,
    NetworkIsolationMode,
    SandboxCommandSpec,
    SandboxPolicy,
    VerificationReceipt,
    VerificationStatus,
    VerificationTransition,
)
from app.services.log_fingerprint import scrub_log_text
from app.services.rag.indexing import sanitize_ci_log
from app.services.verifiers.base import canonical_sha256

_PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)


@lru_cache(maxsize=1)
def linux_unshare_net_supported() -> bool:
    if os.name != "posix" or shutil.which("unshare") is None:
        return False
    try:
        # Use --map-current-user instead of -r so the child stays unprivileged and
        # does not gain CAP_DAC_OVERRIDE that would bypass 0o444/0o555 readonly inputs.
        probe = subprocess.run(
            ["unshare", "--user", "--map-current-user", "--net", "--", "true"],
            capture_output=True,
            timeout=3.0,
            check=False,
        )
        return probe.returncode == 0
    except OSError:
        return False


def _chmod_tree_readonly(root: Path) -> None:
    for dirpath, dirnames, filenames in os.walk(root, topdown=False):
        current = Path(dirpath)
        for fname in filenames:
            target = current / fname
            if target.is_file() and not target.is_symlink():
                os.chmod(target, 0o444)
        for dname in dirnames:
            target = current / dname
            if target.is_dir() and not target.is_symlink():
                os.chmod(target, 0o555)
    os.chmod(root, 0o555)


def _chmod_tree_writable(root: Path) -> None:
    if not root.exists():
        return
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    for dirpath, dirnames, filenames in os.walk(root, topdown=True):
        current = Path(dirpath)
        for dname in dirnames:
            target = current / dname
            if not target.is_symlink():
                try:
                    os.chmod(target, 0o700)
                except OSError:
                    pass
        for fname in filenames:
            target = current / fname
            if not target.is_symlink():
                try:
                    os.chmod(target, 0o600)
                except OSError:
                    pass


def _copy_source_dir_safely(source_dir: Path, dest_dir: Path) -> None:
    resolved_src = source_dir.resolve()
    for dirpath, dirnames, filenames in os.walk(resolved_src, followlinks=False):
        dirnames[:] = [d for d in dirnames if d not in {".git", "__pycache__", ".pytest_cache"}]
        rel_dir = Path(dirpath).relative_to(resolved_src)
        target_dir = dest_dir / rel_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        for fname in filenames:
            src_file = Path(dirpath) / fname
            if src_file.is_symlink():
                continue
            shutil.copy2(src_file, target_dir / fname)


def _stage_sandbox_workspace(
    sandbox_root: Path,
    *,
    source_dir: str | None,
    staged_files: dict[str, str],
    readonly_inputs: bool,
) -> tuple[Path, Path]:
    inputs_dir = sandbox_root / "inputs"
    scratch_tmp = sandbox_root / "tmp"
    inputs_dir.mkdir(parents=True, exist_ok=True)
    scratch_tmp.mkdir(parents=True, exist_ok=True)

    if source_dir:
        src_path = Path(source_dir)
        if not src_path.is_dir():
            raise FileNotFoundError(f"Sandbox source_dir does not exist: {source_dir}")
        _copy_source_dir_safely(src_path, inputs_dir)

    resolved_inputs = inputs_dir.resolve()
    for rel_path, content in staged_files.items():
        target = (inputs_dir / rel_path).resolve()
        target.relative_to(resolved_inputs)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            os.chmod(target, 0o600)
        target.write_text(content, encoding="utf-8")

    if readonly_inputs:
        _chmod_tree_readonly(inputs_dir)
    return inputs_dir, scratch_tmp


def _drain_stream_bounded(stream: IO[bytes] | None, max_bytes: int, sink: bytearray) -> None:
    if stream is None:
        return
    try:
        while True:
            chunk = stream.read(8192)
            if not chunk:
                break
            remaining = max_bytes - len(sink)
            if remaining > 0:
                sink.extend(chunk[:remaining])
    except OSError:
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


def _build_sandbox_env(policy: SandboxPolicy, scratch_tmp: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    for key in policy.env_allowlist:
        value = os.environ.get(key)
        if value is not None:
            env[key] = value
    env.setdefault("PATH", os.defpath)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["TMPDIR"] = str(scratch_tmp)
    env["HOME"] = str(scratch_tmp)
    for key, value in policy.extra_env.items():
        env[key] = value
    if policy.network_isolated:
        for proxy_key in _PROXY_ENV_KEYS:
            env.pop(proxy_key, None)
    return env


def _make_rlimit_preexec(memory_limit_mb: int | None):
    if memory_limit_mb is None or os.name != "posix":
        return None
    import resource

    limit_bytes = int(memory_limit_mb) * 1024 * 1024

    def _apply() -> None:
        resource.setrlimit(resource.RLIMIT_AS, (limit_bytes, limit_bytes))

    return _apply


class SandboxCommandVerifier:
    """Executes unit tests or deterministic checks in an isolated local subprocess sandbox."""

    verifier_kind: Literal["sandbox_command"] = "sandbox_command"
    verifier_name: str = "sandbox_command_verifier"

    def _run_phase(
        self,
        *,
        phase: Literal["baseline", "candidate"],
        command: list[str],
        cwd: Path,
        scratch_tmp: Path,
        policy: SandboxPolicy,
    ) -> CommandExecutionReceipt:
        env = _build_sandbox_env(policy, scratch_tmp)
        if not policy.network_isolated:
            net_mode: NetworkIsolationMode = "disabled"
            exec_argv = list(command)
        elif linux_unshare_net_supported():
            net_mode = "linux_unshare_net"
            exec_argv = ["unshare", "--user", "--map-current-user", "--net", "--", *command]
        else:
            net_mode = "env_blocked_fallback"
            exec_argv = list(command)

        started = time.perf_counter()
        timed_out = False
        launch_error: str | None = None
        exit_code: int | None = None
        stdout_buf = bytearray()
        stderr_buf = bytearray()

        try:
            proc = subprocess.Popen(
                exec_argv,
                cwd=str(cwd),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=False,
                start_new_session=True,
                preexec_fn=_make_rlimit_preexec(policy.memory_limit_mb),
            )
            out_thread = threading.Thread(
                target=_drain_stream_bounded,
                args=(proc.stdout, policy.max_output_bytes, stdout_buf),
                daemon=True,
            )
            err_thread = threading.Thread(
                target=_drain_stream_bounded,
                args=(proc.stderr, policy.max_output_bytes, stderr_buf),
                daemon=True,
            )
            out_thread.start()
            err_thread.start()
            try:
                exit_code = proc.wait(timeout=policy.timeout_seconds)
            except subprocess.TimeoutExpired:
                timed_out = True
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
            out_thread.join(timeout=2.0)
            err_thread.join(timeout=2.0)
        except OSError as exc:
            launch_error = f"{type(exc).__name__}: {exc}"

        duration_ms = round((time.perf_counter() - started) * 1000.0, 2)
        clean_stdout = sanitize_ci_log(bytes(stdout_buf).decode("utf-8", errors="replace"))
        clean_stderr = sanitize_ci_log(bytes(stderr_buf).decode("utf-8", errors="replace"))

        stdout_sha256 = hashlib.sha256(clean_stdout.encode("utf-8")).hexdigest()
        stderr_sha256 = hashlib.sha256(clean_stderr.encode("utf-8")).hexdigest()

        combined_err = "\n".join(part for part in (clean_stderr, clean_stdout) if part.strip())
        error_fp = scrub_log_text(combined_err).fingerprint if (exit_code not in (None, 0) and combined_err) else None

        receipt_payload = {
            "phase": phase,
            "command": command,
            "exit_code": exit_code,
            "timed_out": timed_out,
            "launch_error": launch_error,
            "stdout_sha256": stdout_sha256,
            "stderr_sha256": stderr_sha256,
            "network_isolation_mode": net_mode,
            "readonly_inputs_enforced": policy.readonly_inputs,
        }
        return CommandExecutionReceipt(
            phase=phase,
            command=list(command),
            exit_code=exit_code,
            timed_out=timed_out,
            launch_error=launch_error,
            duration_ms=duration_ms,
            stdout_excerpt=clean_stdout[:900],
            stderr_excerpt=clean_stderr[:900],
            stdout_sha256=stdout_sha256,
            stderr_sha256=stderr_sha256,
            receipt_sha256=canonical_sha256(receipt_payload),
            network_isolation_mode=net_mode,
            readonly_inputs_enforced=policy.readonly_inputs,
            isolated_workdir=True,
            error_fingerprint=error_fp,
        )

    def verify(self, spec: SandboxCommandSpec | dict[str, Any]) -> VerificationReceipt:
        parsed = spec if isinstance(spec, SandboxCommandSpec) else SandboxCommandSpec.model_validate(spec)
        raw_tmp = tempfile.mkdtemp(prefix="devhelm-sandbox-")
        sandbox_root = Path(raw_tmp)
        try:
            # Stage baseline and candidate in separate sandboxes so TMPDIR/HOME or writable
            # file mutations during baseline can never contaminate the candidate phase.
            try:
                baseline_dirs = (
                    _stage_sandbox_workspace(
                        sandbox_root / "baseline",
                        source_dir=parsed.source_dir,
                        staged_files=parsed.staged_files,
                        readonly_inputs=parsed.policy.readonly_inputs,
                    )
                    if parsed.baseline_command is not None
                    else None
                )
                candidate_inputs_dir, candidate_tmp = _stage_sandbox_workspace(
                    sandbox_root / "candidate",
                    source_dir=parsed.source_dir,
                    staged_files=parsed.staged_files,
                    readonly_inputs=parsed.policy.readonly_inputs,
                )
            except Exception as exc:
                gap_sha = canonical_sha256({"check": parsed.name, "staging_error": str(exc)})
                anchor = EvidenceAnchor(
                    source_type="sandbox_verifier",
                    locator=f"sandbox:{parsed.name}:staging",
                    title=f"Sandbox staging failed: {parsed.name}",
                    snippet=str(exc)[:240],
                    sha256=gap_sha,
                )
                return VerificationReceipt(
                    verifier_kind=self.verifier_kind,
                    verifier_name=self.verifier_name,
                    check_name=parsed.name,
                    status="unverifiable",
                    transition="unverifiable",
                    deterministic=False,
                    should_block_p1=False,
                    receipt_sha256=gap_sha,
                    summary=f"Sandbox setup failed for {parsed.name}: {exc}",
                    evidence_anchors=[anchor],
                    evidence_gaps=[
                        {
                            "gap_id": f"gap-sandbox-stage-{gap_sha[:8]}",
                            "category": "sandbox_unverifiable",
                            "title": f"沙盒环境准备失败：{parsed.name}",
                            "description": str(exc),
                            "required_evidence": "修复沙盒输入夹具或检查源目录后重新运行验证。",
                            "locator": anchor.locator,
                            "citations": [anchor.to_pr_citation_dict()],
                        }
                    ],
                )

            baseline_receipt = (
                self._run_phase(
                    phase="baseline",
                    command=parsed.baseline_command,
                    cwd=baseline_dirs[0],
                    scratch_tmp=baseline_dirs[1],
                    policy=parsed.policy,
                )
                if parsed.baseline_command is not None and baseline_dirs is not None
                else None
            )
            candidate_receipt = self._run_phase(
                phase="candidate",
                command=parsed.candidate_command,
                cwd=candidate_inputs_dir,
                scratch_tmp=candidate_tmp,
                policy=parsed.policy,
            )
            return self._classify_receipts(parsed, baseline_receipt, candidate_receipt)
        finally:
            _chmod_tree_writable(sandbox_root)
            shutil.rmtree(sandbox_root, ignore_errors=True)

    def _classify_receipts(
        self,
        spec: SandboxCommandSpec,
        baseline: CommandExecutionReceipt | None,
        candidate: CommandExecutionReceipt,
    ) -> VerificationReceipt:
        anchors: list[EvidenceAnchor] = []
        for phase_receipt in (baseline, candidate):
            if phase_receipt is None:
                continue
            excerpt = phase_receipt.stderr_excerpt or phase_receipt.stdout_excerpt or f"exit_code={phase_receipt.exit_code}"
            anchors.append(
                EvidenceAnchor(
                    source_type="sandbox_verifier",
                    locator=f"sandbox:{spec.name}:{phase_receipt.phase}@sha256:{phase_receipt.receipt_sha256[:12]}",
                    title=f"Sandbox {phase_receipt.phase}: {spec.name} (exit={phase_receipt.exit_code})",
                    snippet=excerpt[:240],
                    sha256=phase_receipt.receipt_sha256,
                    version_ref=f"sha256:{phase_receipt.receipt_sha256[:12]}",
                )
            )

        receipt_sha = canonical_sha256(
            {
                "verifier": self.verifier_name,
                "check_name": spec.name,
                "baseline_sha": baseline.receipt_sha256 if baseline else None,
                "candidate_sha": candidate.receipt_sha256,
            }
        )

        unverifiable_phase = next(
            (r for r in (baseline, candidate) if r is not None and (r.timed_out or r.launch_error or r.exit_code is None)),
            None,
        )
        if unverifiable_phase is not None:
            reason = (
                f"timeout after {spec.policy.timeout_seconds}s"
                if unverifiable_phase.timed_out
                else unverifiable_phase.launch_error or "missing exit code"
            )
            anchor = anchors[-1]
            return VerificationReceipt(
                verifier_kind=self.verifier_kind,
                verifier_name=self.verifier_name,
                check_name=spec.name,
                status="unverifiable",
                transition="unverifiable",
                deterministic=False,
                should_block_p1=False,
                receipt_sha256=receipt_sha,
                summary=f"Sandbox verification unverifiable in {unverifiable_phase.phase} phase: {reason}",
                baseline_receipt=baseline,
                candidate_receipt=candidate,
                evidence_anchors=anchors,
                evidence_gaps=[
                    {
                        "gap_id": f"gap-sandbox-{receipt_sha[:8]}",
                        "category": "sandbox_unverifiable",
                        "title": f"沙盒验证未能完成：{spec.name}",
                        "description": f"{unverifiable_phase.phase} 阶段无法判定（{reason}），不升格为 P1 阻塞。",
                        "required_evidence": "排除超时或缺失依赖后重新执行沙盒验证命令。",
                        "locator": anchor.locator,
                        "citations": [anchor.to_pr_citation_dict()],
                    }
                ],
                metadata={"network_isolation_mode": candidate.network_isolation_mode},
            )

        blocking_findings: list[dict[str, Any]] = []
        evidence_gaps: list[dict[str, Any]] = []

        if baseline is not None:
            if baseline.exit_code != 0 and candidate.exit_code == 0:
                status: VerificationStatus = "passed"
                transition: VerificationTransition = "red_to_green"
                should_block_p1 = False
                summary = f"Deterministic RED -> GREEN verified (baseline exit={baseline.exit_code}, candidate exit=0)."
            elif baseline.exit_code == 0 and candidate.exit_code == 0:
                status = "passed"
                transition = "green"
                should_block_p1 = False
                summary = "Deterministic baseline and candidate checks both passed (exit=0)."
            elif baseline.exit_code == 0 and candidate.exit_code != 0:
                status = "failed"
                transition = "regression"
                should_block_p1 = True
                summary = f"Deterministic regression detected (baseline exit=0, candidate exit={candidate.exit_code})."
                blocking_findings.append(
                    {
                        "finding_id": f"sandbox-regression-{receipt_sha[:8]}",
                        "severity": "P1",
                        "title": f"沙盒验证检出确定性回归：{spec.name}",
                        "evidence": (
                            f"baseline 退出码 0，candidate 退出码 {candidate.exit_code}，"
                            f"receipt sha256={candidate.receipt_sha256[:12]}。"
                            f"{(candidate.stderr_excerpt or candidate.stdout_excerpt)[:180]}"
                        ),
                        "required_action": f"修复 `{spec.name}` 引入的回归并重新运行沙盒验证直至退出码为 0。",
                        "blocking": True,
                        "citations": [a.to_pr_citation_dict() for a in anchors],
                    }
                )
            else:
                status = "failed"
                transition = "pre_existing"
                should_block_p1 = False
                summary = (
                    f"Pre-existing baseline failure reproduced (baseline exit={baseline.exit_code}, "
                    f"candidate exit={candidate.exit_code}); not attributed to PR."
                )
                evidence_gaps.append(
                    {
                        "gap_id": f"gap-preexisting-{receipt_sha[:8]}",
                        "category": "pre_existing_failure",
                        "title": f"基线已存在同类失败：{spec.name}",
                        "description": summary,
                        "required_evidence": "与基线维护者确认既有失败，无需作为本 PR 阻断项。",
                        "locator": anchors[-1].locator,
                        "citations": [a.to_pr_citation_dict() for a in anchors],
                    }
                )
        else:
            if candidate.exit_code == 0:
                status = "passed"
                transition = "green"
                should_block_p1 = False
                summary = f"Deterministic candidate check passed (exit=0, sha256={candidate.receipt_sha256[:12]})."
            else:
                status = "failed"
                transition = "still_red"
                should_block_p1 = True
                summary = f"Deterministic candidate check failed (exit={candidate.exit_code})."
                blocking_findings.append(
                    {
                        "finding_id": f"sandbox-fail-{receipt_sha[:8]}",
                        "severity": "P1",
                        "title": f"沙盒验证确定性失败：{spec.name}",
                        "evidence": (
                            f"candidate 退出码 {candidate.exit_code}，receipt sha256={candidate.receipt_sha256[:12]}。"
                            f"{(candidate.stderr_excerpt or candidate.stdout_excerpt)[:180]}"
                        ),
                        "required_action": f"修复 `{spec.name}` 失败断言并重新运行沙盒验证。",
                        "blocking": True,
                        "citations": [a.to_pr_citation_dict() for a in anchors],
                    }
                )

        return VerificationReceipt(
            verifier_kind=self.verifier_kind,
            verifier_name=self.verifier_name,
            check_name=spec.name,
            status=status,
            transition=transition,
            deterministic=True,
            should_block_p1=should_block_p1,
            receipt_sha256=receipt_sha,
            summary=summary,
            baseline_receipt=baseline,
            candidate_receipt=candidate,
            evidence_anchors=anchors,
            blocking_findings=blocking_findings,
            evidence_gaps=evidence_gaps,
            metadata={
                "network_isolation_mode": candidate.network_isolation_mode,
                "readonly_inputs": spec.policy.readonly_inputs,
            },
        )
