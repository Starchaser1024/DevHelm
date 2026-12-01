#!/usr/bin/env python3
"""Deterministic repository hygiene gate for public-repo safety and anti-slop checks."""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent

ALLOWLISTED_FILES: frozenset[str] = frozenset(
    {
        "scripts/check_repo_hygiene.py",
    }
)

SKIP_SUFFIXES: frozenset[str] = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".ico",
        ".pdf",
        ".zip",
        ".gz",
        ".tar",
        ".woff",
        ".woff2",
        ".ttf",
        ".eot",
        ".svg",
        ".pyc",
        ".db",
        ".sqlite",
        ".sqlite3",
    }
)

SKIP_BASENAMES: frozenset[str] = frozenset(
    {
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "uv.lock",
    }
)


@dataclass(frozen=True)
class HygieneRule:
    rule_id: str
    pattern: re.Pattern[str]
    reason: str
    fix_hint: str


@dataclass(frozen=True)
class HygieneViolation:
    path: str
    line_no: int
    rule_id: str
    matched: str
    reason: str
    fix_hint: str

    def format(self) -> str:
        return (
            f"{self.path}:{self.line_no}: [{self.rule_id}] {self.reason} "
            f"(matched: {self.matched!r}) | Fix: {self.fix_hint}"
        )


HYGIENE_RULES: tuple[HygieneRule, ...] = (
    HygieneRule(
        rule_id="local-abs-path",
        pattern=re.compile(
            r"(?:/home/[A-Za-z0-9_.-]+|/Users/[A-Za-z0-9_.-]+|/data/llm-local|\b[A-Za-z]:\\(?:Users|Projects|data|work|dev)\\)"
        ),
        reason="Hardcoded local filesystem path leaks workstation details",
        fix_hint="Replace with a repo-relative path, pathlib expression, or env var / tmp_path fixture.",
    ),
    HygieneRule(
        rule_id="private-lan-ip",
        pattern=re.compile(
            r"\b(?:192\.168\.\d{1,3}\.\d{1,3}|10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b"
        ),
        reason="Private RFC 1918 LAN IP address committed to public repository",
        fix_hint="Use 127.0.0.1, localhost, or RFC 5737 documentation IPs (192.0.2.x, 198.51.100.x, 203.0.113.x).",
    ),
    HygieneRule(
        rule_id="secret-material",
        pattern=re.compile(
            r"(?:\bgh[pousr]_[A-Za-z0-9]{20,}\b"
            r"|\bsk-[A-Za-z0-9_-]{20,}\b"
            r"|\bAIza[0-9A-Za-z_-]{20,}\b"
            r"|\bAKIA[A-Z0-9]{16}\b"
            r"|-----BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY-----)"
        ),
        reason="Potential credential, API token, or private key header detected",
        fix_hint="Remove the secret immediately, rotate it if real, and load credentials via environment variables.",
    ),
    HygieneRule(
        rule_id="internal-orchestration-trace",
        pattern=re.compile(
            r"(?:orca_session_id|\bbot-5\b|总控管家|\bvault-ctl\b|\bdispatch:[A-Za-z0-9_-]+|\.workbuddy-ai)"
        ),
        reason="Internal agent orchestration or private tooling reference leaked into repository",
        fix_hint="Delete internal scheduling/bot identifiers and keep only repository-native terminology.",
    ),
    HygieneRule(
        rule_id="ai-marketing-slop",
        pattern=re.compile(
            r"(?:赋能|全链路闭环|颠覆性|无缝集成|极致体验|全面升级|工业级打造"
            r"|let['’]s dive in|seamless integration|cutting-edge|robust and scalable|lightning-fast|comprehensive solution)",
            re.IGNORECASE,
        ),
        reason="Promotional AI filler phrase found in repository text",
        fix_hint="Rewrite with concrete technical facts, boundaries, or verified metrics.",
    ),
)


def _should_skip_path(rel_path: str) -> bool:
    normalized = rel_path.replace("\\", "/").lstrip("./")
    if normalized in ALLOWLISTED_FILES:
        return True
    path_obj = Path(normalized)
    if path_obj.name in SKIP_BASENAMES:
        return True
    if path_obj.suffix.lower() in SKIP_SUFFIXES:
        return True
    return False


def scan_file(file_path: Path, display_path: str | None = None) -> list[HygieneViolation]:
    label = display_path or str(file_path)
    if _should_skip_path(label):
        return []
    try:
        raw = file_path.read_bytes()
    except OSError:
        return []
    if b"\x00" in raw[:8192]:
        return []
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return []

    violations: list[HygieneViolation] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        for rule in HYGIENE_RULES:
            match = rule.pattern.search(line)
            if match:
                violations.append(
                    HygieneViolation(
                        path=label,
                        line_no=line_no,
                        rule_id=rule.rule_id,
                        matched=match.group(0),
                        reason=rule.reason,
                        fix_hint=rule.fix_hint,
                    )
                )
    return violations


def collect_repo_files(repo_root: Path) -> list[Path]:
    result = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=repo_root,
        capture_output=True,
        check=True,
    )
    files: list[Path] = []
    for entry in result.stdout.decode("utf-8", errors="ignore").split("\x00"):
        if not entry:
            continue
        candidate = repo_root / entry
        if candidate.is_file():
            files.append(candidate)
    return files


def scan_targets(targets: list[Path], *, base_dir: Path | None = None) -> list[HygieneViolation]:
    violations: list[HygieneViolation] = []
    for target in targets:
        if target.is_dir():
            for child in sorted(target.rglob("*")):
                if child.is_file():
                    label = _relative_label(child, base_dir)
                    violations.extend(scan_file(child, display_path=label))
        elif target.is_file():
            label = _relative_label(target, base_dir)
            violations.extend(scan_file(target, display_path=label))
    return violations


def _relative_label(path: Path, base_dir: Path | None) -> str:
    if base_dir is not None:
        try:
            return path.resolve().relative_to(base_dir.resolve()).as_posix()
        except ValueError:
            pass
    return path.as_posix()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Check repository files for local paths, private IPs, secrets, internal traces, and AI fluff."
    )
    parser.add_argument(
        "paths",
        nargs="*",
        help="Optional file or directory paths to scan (defaults to git-tracked and untracked non-ignored files).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.paths:
        targets = [Path(item).resolve() for item in args.paths]
        resolved_root = REPO_ROOT.resolve()
        base_dir = resolved_root if all(p.is_relative_to(resolved_root) for p in targets) else None
        violations = scan_targets(targets, base_dir=base_dir)
    else:
        targets = collect_repo_files(REPO_ROOT)
        violations = scan_targets(targets, base_dir=REPO_ROOT)

    if violations:
        for item in violations:
            print(item.format(), file=sys.stderr)
        print(
            f"\nHygiene gate failed with {len(violations)} violation(s). "
            "Fix each line above before committing.",
            file=sys.stderr,
        )
        return 1

    print(f"Hygiene gate passed ({len(targets)} target(s) scanned, 0 violations).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
