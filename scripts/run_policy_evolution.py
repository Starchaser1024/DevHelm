#!/usr/bin/env python3
"""Plain monochrome CLI runner for split-fold offline RSI policy evolution."""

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

from app.schemas.policy_evolution import TrajectoryRecord  # noqa: E402
from app.services.evals.devhelm_bench import validate_bench_redaction  # noqa: E402
from app.services.rsi.evolution_engine import (  # noqa: E402
    format_evolution_report_markdown,
    format_evolution_report_text,
    run_offline_policy_evolution,
)


def _synthetic_db_feedback_trajectory() -> TrajectoryRecord:
    """Generic unrelated-repo human false_positive trajectory for testing feedback-driven generalization."""
    return TrajectoryRecord(
        trajectory_id="db-feedback-truncated-hunk-demo",
        split="db_feedback",
        source="pr_human_feedback",
        outcome="false_positive_block",
        signals={
            "label": "false_positive",
            "truncated_hunk_guard_removals": 1,
            "truncated_rules": ["auth_guard"],
            "total_diff_lines": 48,
        },
        summary="Reviewer marked a static guard-removal block on a truncated diff hunk as false_positive.",
    )


def _load_extra_trajectories(path: Path) -> list[TrajectoryRecord]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError("feedback trajectories file must contain a JSON list")
    records = [TrajectoryRecord.model_validate(item) for item in raw]
    for record in records:
        if record.split == "held_out":
            raise ValueError(f"Refusing held_out trajectory in external feedback file: {record.trajectory_id}")
    return records


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run strict dev/held-out offline policy evolution with Pareto gate verification."
    )
    parser.add_argument(
        "--dataset",
        default=os.environ.get("DEVHELM_BENCH_DIR", ""),
        help="Path to external DevHelm-Bench directory or dataset.json (or set DEVHELM_BENCH_DIR).",
    )
    parser.add_argument(
        "--baseline-profile",
        choices=("stage1_legacy", "stage2_current"),
        default="stage1_legacy",
        help="Starting baseline policy profile (default: stage1_legacy).",
    )
    parser.add_argument(
        "--dev-ratio",
        type=float,
        default=0.5,
        help="Stratified dev-split ratio within [0.1, 0.9] (default: 0.5).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=0,
        help="Deterministic hash split seed (default: 0).",
    )
    parser.add_argument(
        "--feedback-trajectories",
        default="",
        help="Optional JSON file containing extra db_feedback trajectories (held_out rejected).",
    )
    parser.add_argument(
        "--with-synthetic-feedback-demo",
        action="store_true",
        help="Include one generic unrelated-repo truncated-hunk human feedback trajectory in the dev input.",
    )
    parser.add_argument(
        "--format",
        choices=("text", "json", "markdown"),
        default="text",
        help="Output format (plain monochrome text, json, or markdown).",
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

    extra_trajectories: list[TrajectoryRecord] = []
    if args.feedback_trajectories:
        extra_trajectories.extend(
            _load_extra_trajectories(Path(args.feedback_trajectories).expanduser().resolve())
        )
    if args.with_synthetic_feedback_demo:
        extra_trajectories.append(_synthetic_db_feedback_trajectory())

    report = asyncio.run(
        run_offline_policy_evolution(
            dataset_path,
            baseline_profile=args.baseline_profile,
            dev_ratio=args.dev_ratio,
            seed=args.seed,
            extra_dev_trajectories=extra_trajectories,
        )
    )
    if args.format == "json":
        rendered = json.dumps(report.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n"
    elif args.format == "markdown":
        rendered = format_evolution_report_markdown(report)
    else:
        rendered = format_evolution_report_text(report) + "\n"

    if args.output:
        out_path = Path(args.output).expanduser().resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered, encoding="utf-8")
    sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
