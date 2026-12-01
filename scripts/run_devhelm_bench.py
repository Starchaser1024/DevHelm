#!/usr/bin/env python3
"""Plain monochrome CLI runner for external DevHelm-Bench evaluation datasets."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "backend"
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.services.evals.devhelm_bench import (  # noqa: E402
    format_bench_report_markdown,
    format_bench_report_text,
    run_devhelm_bench,
    validate_bench_redaction,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run DevHelm-Bench offline deterministic evaluation against an external dataset directory."
    )
    parser.add_argument(
        "--dataset",
        default=os.environ.get("DEVHELM_BENCH_DIR", ""),
        help="Path to external DevHelm-Bench directory or dataset.json (or set DEVHELM_BENCH_DIR).",
    )
    parser.add_argument(
        "--format",
        choices=("text", "json", "markdown"),
        default="text",
        help="Output format (plain monochrome text, json, or markdown).",
    )
    parser.add_argument(
        "--top-k",
        type=int,
        default=5,
        help="Top-K retrieval depth for ablation metrics (default: 5).",
    )
    parser.add_argument(
        "--output",
        default="",
        help="Optional output file path to persist the rendered report.",
    )
    parser.add_argument(
        "--fail-on-redaction",
        action="store_true",
        help="Exit non-zero if any redaction violation is detected in the external dataset.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.dataset:
        print("Error: --dataset path or DEVHELM_BENCH_DIR environment variable is required.", file=sys.stderr)
        return 2

    dataset_path = Path(args.dataset).expanduser().resolve()
    if not dataset_path.exists():
        print(f"Error: dataset path not found: {dataset_path}", file=sys.stderr)
        return 2

    redaction_target = dataset_path if dataset_path.is_dir() else dataset_path.parent
    violations = validate_bench_redaction(redaction_target)
    if violations and args.fail_on_redaction:
        for item in violations:
            print(f"REDACTION VIOLATION: {item}", file=sys.stderr)
        return 1

    report = asyncio.run(run_devhelm_bench(dataset_path, top_k=max(1, args.top_k)))
    if args.format == "json":
        rendered = json.dumps(report.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n"
    elif args.format == "markdown":
        rendered = format_bench_report_markdown(report)
    else:
        rendered = format_bench_report_text(report) + "\n"

    if args.output:
        out_path = Path(args.output).expanduser().resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
