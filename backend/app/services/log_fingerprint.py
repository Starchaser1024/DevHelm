from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from dataclasses import dataclass


def sanitize_ci_log(text: str) -> str:
    sanitized = re.sub(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
        "[REDACTED_PRIVATE_KEY]",
        text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    sanitized = re.sub(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b", "[REDACTED_GITHUB_TOKEN]", sanitized)
    sanitized = re.sub(r"\bAKIA[A-Z0-9]{16}\b", "[REDACTED_AWS_ACCESS_KEY]", sanitized)
    sanitized = re.sub(
        r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b",
        "[REDACTED_JWT]",
        sanitized,
    )
    sanitized = re.sub(
        r"(?i)\b(authorization\s*:\s*bearer)\s+[^\s,;]+",
        r"\1 [REDACTED]",
        sanitized,
    )
    sanitized = re.sub(r"(?i)(::add-mask::)[^\r\n]+", r"\1[REDACTED]", sanitized)
    return re.sub(
        r"(?i)\b([a-z0-9_]*(?:api[_-]?key|access[_-]?key|access[_-]?token|auth[_-]?token|"
        r"token|secret|password|passwd|private[_-]?key|client[_-]?secret|account[_-]?key)[a-z0-9_]*)"
        r"(\s*[:=]\s*)([^\s,;]+)",
        r"\1\2[REDACTED]",
        sanitized,
    )

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_ISO_TS_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b")
_CLOCK_TS_RE = re.compile(r"\[?\b\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\b\]?")
_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_HEX_ADDR_RE = re.compile(r"\b0x[0-9a-fA-F]{4,16}\b")
_PID_RE = re.compile(r"(?i)\b(?:pid|tid|ppid|worker|runner|job|build|run)[-_:=#\s]+\d+\b")
_PR_REF_RE = re.compile(r"(?i)\b(?:pr|pull request)[-_#\s]+\d+\b")
_RUNNER_PATH_RE = re.compile(
    r"(?:/runner/_work/[^/\s]+/[^/\s]+/|/github/workspace/|/tmp/pytest-of-[^/\s]+/pytest-\d+/|"
    r"/tmp/[A-Za-z0-9._-]+/|/var/folders/[^\s]+/T/|[A-Za-z]:\\Users\\[^\\\s]+\\AppData\\Local\\Temp\\[^\s\\]+\\)"
)
_LOOPBACK_PORT_RE = re.compile(r"\b(127\.0\.0\.1|localhost):\d{2,5}\b")
_DURATION_RE = re.compile(r"(?i)\b\d+(?:\.\d+)?\s*(?:ms|s|sec|secs|seconds|us|µs)\b")
_LONG_HEX_RE = re.compile(r"\b[0-9a-f]{12,64}\b")
_WHITESPACE_RE = re.compile(r"\s+")
_LEADING_TIMESTAMP_RE = re.compile(r"^(?:(?:<TS>|<TIME>)\s*)+")

_ERROR_SIGNALS = (
    "traceback",
    "error",
    "exception",
    "failed",
    "failure",
    "assertionerror",
    "attributeerror",
    "valueerror",
    "keyerror",
    "jsondecodeerror",
    "undefined behavior",
    "shift exponent",
    "static_assert",
    "segmentation fault",
    "fatal",
    "panic",
    "econnrefused",
    "connection refused",
    "oomkilled",
    "exit code",
    "npm err!",
    "modulenotfounderror",
    "importerror",
    "syntaxerror",
    "typeerror",
    "runtimeerror",
    "timeout",
    "status 502",
    "status 503",
    "status 504",
    "cannot resolve",
    'file "',
    "caused by:",
)


@dataclass(frozen=True)
class ScrubbedLogResult:
    fingerprint: str
    canonical_signature: str
    first_error_excerpt: str
    normalized_line_count: int
    raw_line_count: int


def normalize_log_line(line: str) -> str:
    cleaned = _ANSI_ESCAPE_RE.sub("", line)
    cleaned = sanitize_ci_log(cleaned)
    cleaned = _ISO_TS_RE.sub("<TS>", cleaned)
    cleaned = _CLOCK_TS_RE.sub("<TIME>", cleaned)
    cleaned = _UUID_RE.sub("<UUID>", cleaned)
    cleaned = _HEX_ADDR_RE.sub("<ADDR>", cleaned)
    cleaned = _RUNNER_PATH_RE.sub("<WORKDIR>/", cleaned)
    cleaned = _LOOPBACK_PORT_RE.sub(r"\1:<PORT>", cleaned)
    cleaned = _PID_RE.sub("<PROC>", cleaned)
    cleaned = _PR_REF_RE.sub("<PR>", cleaned)
    cleaned = _DURATION_RE.sub("<DUR>", cleaned)
    cleaned = _LONG_HEX_RE.sub("<HEX>", cleaned)
    cleaned = _WHITESPACE_RE.sub(" ", cleaned).strip()
    return _LEADING_TIMESTAMP_RE.sub("", cleaned).strip()


def _is_error_signal(normalized_line: str) -> bool:
    lowered = normalized_line.lower()
    return any(signal in lowered for signal in _ERROR_SIGNALS)


def scrub_log_lines(
    lines: Iterable[str],
    *,
    max_signature_lines: int = 20,
) -> ScrubbedLogResult:
    raw_line_count = 0
    error_lines: list[str] = []
    fallback_lines: list[str] = []
    seen_errors: set[str] = set()
    first_error_raw: list[str] = []
    capturing_excerpt = False

    for raw_line in lines:
        raw_line_count += 1
        stripped = raw_line.strip()
        if not stripped:
            continue
        normalized = normalize_log_line(stripped)
        if not normalized or normalized in {"<TS>", "<TIME>"}:
            continue

        if len(fallback_lines) < max_signature_lines:
            fallback_lines.append(normalized)

        if _is_error_signal(normalized):
            if not capturing_excerpt:
                capturing_excerpt = True
            if len(first_error_raw) < 8:
                first_error_raw.append(sanitize_ci_log(stripped))
            if normalized not in seen_errors and len(error_lines) < max_signature_lines:
                seen_errors.add(normalized)
                error_lines.append(normalized)
        elif capturing_excerpt and len(first_error_raw) < 8:
            first_error_raw.append(sanitize_ci_log(stripped))

    selected = error_lines or fallback_lines
    canonical_signature = "\n".join(selected) if selected else "<EMPTY_LOG>"
    fingerprint = hashlib.sha256(canonical_signature.encode("utf-8")).hexdigest()
    excerpt = "\n".join(first_error_raw)[:900] if first_error_raw else canonical_signature[:900]
    return ScrubbedLogResult(
        fingerprint=fingerprint,
        canonical_signature=canonical_signature,
        first_error_excerpt=excerpt,
        normalized_line_count=len(selected),
        raw_line_count=raw_line_count,
    )


def scrub_log_text(text: str | None, *, max_signature_lines: int = 20) -> ScrubbedLogResult:
    if not text:
        return scrub_log_lines((), max_signature_lines=max_signature_lines)
    return scrub_log_lines(text.splitlines(), max_signature_lines=max_signature_lines)
