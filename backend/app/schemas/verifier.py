from __future__ import annotations

from pathlib import PurePosixPath
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

VerifierKind = Literal["sandbox_command", "http_behavioral"]
VerificationStatus = Literal["passed", "failed", "unverifiable"]
VerificationTransition = Literal[
    "red_to_green",
    "green",
    "regression",
    "pre_existing",
    "still_red",
    "unverifiable",
]
NetworkIsolationMode = Literal["linux_unshare_net", "env_blocked_fallback", "disabled"]

_SENSITIVE_ENV_FRAGMENTS = (
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "PASSWD",
    "API_KEY",
    "PRIVATE_KEY",
    "CREDENTIAL",
    "COOKIE",
    "AUTH",
)

DEFAULT_ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH",
    "LANG",
    "LC_ALL",
    "TERM",
    "PYTHONIOENCODING",
    "PYTHONDONTWRITEBYTECODE",
)


class EvidenceAnchor(BaseModel):
    source_type: Literal["sandbox_verifier", "acceptance_report"]
    locator: str = Field(min_length=1)
    title: str = Field(min_length=1)
    snippet: str = Field(min_length=1)
    sha256: str = Field(min_length=16, max_length=64)
    version_ref: str | None = None
    stale: bool = False

    def to_pr_citation_dict(self) -> dict[str, Any]:
        return {
            "source_type": self.source_type,
            "title": self.title,
            "locator": self.locator,
            "snippet": self.snippet[:260],
            "version_ref": self.version_ref or f"sha256:{self.sha256[:12]}",
            "stale": self.stale,
        }


class SandboxPolicy(BaseModel):
    timeout_seconds: float = Field(default=15.0, gt=0.0, le=300.0)
    network_isolated: bool = True
    readonly_inputs: bool = True
    env_allowlist: list[str] = Field(default_factory=lambda: list(DEFAULT_ENV_ALLOWLIST))
    extra_env: dict[str, str] = Field(default_factory=dict)
    max_output_bytes: int = Field(default=65536, ge=1024, le=1_048_576)
    memory_limit_mb: int | None = Field(default=None, ge=64, le=8192)

    @field_validator("env_allowlist")
    @classmethod
    def _reject_sensitive_allowlist_keys(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        for key in values:
            upper = key.strip().upper()
            if not upper:
                continue
            if any(frag in upper for frag in _SENSITIVE_ENV_FRAGMENTS):
                raise ValueError(f"Sensitive environment variable cannot be allowlisted: {key}")
            cleaned.append(key.strip())
        return cleaned

    @field_validator("extra_env")
    @classmethod
    def _reject_sensitive_extra_env(cls, mapping: dict[str, str]) -> dict[str, str]:
        for key in mapping:
            upper = key.strip().upper()
            if any(frag in upper for frag in _SENSITIVE_ENV_FRAGMENTS):
                raise ValueError(f"Sensitive environment variable cannot be passed to sandbox: {key}")
        return mapping


class SandboxCommandSpec(BaseModel):
    name: str = Field(min_length=1)
    candidate_command: list[str] = Field(min_length=1)
    baseline_command: list[str] | None = None
    source_dir: str | None = None
    staged_files: dict[str, str] = Field(default_factory=dict)
    policy: SandboxPolicy = Field(default_factory=SandboxPolicy)

    @field_validator("candidate_command", "baseline_command")
    @classmethod
    def _validate_command(cls, cmd: list[str] | None) -> list[str] | None:
        if cmd is None:
            return None
        if not cmd or not str(cmd[0]).strip():
            raise ValueError("command must contain a non-empty executable")
        return [str(part) for part in cmd]

    @field_validator("staged_files")
    @classmethod
    def _validate_staged_paths(cls, files: dict[str, str]) -> dict[str, str]:
        validated: dict[str, str] = {}
        for rel_path, content in files.items():
            normalized = rel_path.replace("\\", "/").strip()
            pure = PurePosixPath(normalized)
            if not normalized or pure.is_absolute() or ".." in pure.parts:
                raise ValueError(f"Unsafe staged file path: {rel_path!r}")
            validated[pure.as_posix()] = content
        return validated


class CommandExecutionReceipt(BaseModel):
    phase: Literal["baseline", "candidate"]
    command: list[str]
    exit_code: int | None
    timed_out: bool = False
    launch_error: str | None = None
    duration_ms: float = Field(ge=0.0)
    stdout_excerpt: str = ""
    stderr_excerpt: str = ""
    stdout_sha256: str = Field(min_length=64, max_length=64)
    stderr_sha256: str = Field(min_length=64, max_length=64)
    receipt_sha256: str = Field(min_length=64, max_length=64)
    network_isolation_mode: NetworkIsolationMode
    readonly_inputs_enforced: bool
    isolated_workdir: bool = True
    error_fingerprint: str | None = None


class VerificationReceipt(BaseModel):
    verifier_kind: VerifierKind
    verifier_name: str = Field(min_length=1)
    check_name: str = Field(min_length=1)
    status: VerificationStatus
    transition: VerificationTransition
    deterministic: bool
    should_block_p1: bool
    receipt_sha256: str = Field(min_length=64, max_length=64)
    summary: str
    baseline_receipt: CommandExecutionReceipt | None = None
    candidate_receipt: CommandExecutionReceipt | None = None
    evidence_anchors: list[EvidenceAnchor] = Field(default_factory=list)
    blocking_findings: list[dict[str, Any]] = Field(default_factory=list)
    evidence_gaps: list[dict[str, Any]] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
