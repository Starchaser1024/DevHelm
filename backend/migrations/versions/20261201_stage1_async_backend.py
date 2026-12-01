"""stage 1 async backend queue, fencing, singleflight, and resumable sse

Revision ID: a91d3e7c4b21
Revises: fc8204da5558
Create Date: 2026-12-01 18:40:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "a91d3e7c4b21"
down_revision: Union[str, None] = "fc8204da5558"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("workflow_runs", sa.Column("head_sha", sa.String(length=120), nullable=True))
    op.add_column("workflow_runs", sa.Column("pr_number", sa.Integer(), nullable=True))
    op.add_column("workflow_runs", sa.Column("log_object_key", sa.String(length=256), nullable=True))
    op.add_column("workflow_runs", sa.Column("log_size_bytes", sa.Integer(), nullable=True))
    op.add_column("workflow_runs", sa.Column("error_fingerprint", sa.String(length=64), nullable=True))
    op.create_index(op.f("ix_workflow_runs_head_sha"), "workflow_runs", ["head_sha"], unique=False)
    op.create_index(op.f("ix_workflow_runs_pr_number"), "workflow_runs", ["pr_number"], unique=False)
    op.create_index(op.f("ix_workflow_runs_log_object_key"), "workflow_runs", ["log_object_key"], unique=False)
    op.create_index(op.f("ix_workflow_runs_error_fingerprint"), "workflow_runs", ["error_fingerprint"], unique=False)

    op.add_column("analysis_results", sa.Column("head_sha", sa.String(length=120), nullable=True))
    op.add_column("analysis_results", sa.Column("fencing_token", sa.BigInteger(), nullable=True))
    op.add_column("analysis_results", sa.Column("error_fingerprint", sa.String(length=64), nullable=True))
    op.create_index(op.f("ix_analysis_results_head_sha"), "analysis_results", ["head_sha"], unique=False)
    op.create_index(op.f("ix_analysis_results_fencing_token"), "analysis_results", ["fencing_token"], unique=False)
    op.create_index(op.f("ix_analysis_results_error_fingerprint"), "analysis_results", ["error_fingerprint"], unique=False)

    op.add_column("action_drafts", sa.Column("head_sha", sa.String(length=120), nullable=True))
    op.add_column("action_drafts", sa.Column("fencing_token", sa.BigInteger(), nullable=True))
    op.create_index(op.f("ix_action_drafts_head_sha"), "action_drafts", ["head_sha"], unique=False)
    op.create_index(op.f("ix_action_drafts_fencing_token"), "action_drafts", ["fencing_token"], unique=False)

    op.create_table(
        "webhook_deliveries",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("delivery_id", sa.String(length=200), nullable=False),
        sa.Column("event_type", sa.String(length=80), nullable=False),
        sa.Column("repo_id", sa.Uuid(), nullable=True),
        sa.Column("repo_full_name", sa.String(length=400), nullable=False),
        sa.Column("pr_number", sa.Integer(), nullable=True),
        sa.Column("head_sha", sa.String(length=120), nullable=True),
        sa.Column("payload_sha256", sa.String(length=64), nullable=False),
        sa.Column("log_object_key", sa.String(length=256), nullable=True),
        sa.Column("log_size_bytes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("log_summary", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=40), nullable=False, server_default="accepted"),
        sa.Column("job_id", sa.Uuid(), nullable=True),
        sa.Column("received_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["repo_id"], ["repositories.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_webhook_deliveries_delivery_id"), "webhook_deliveries", ["delivery_id"], unique=True)
    op.create_index(op.f("ix_webhook_deliveries_repo_id"), "webhook_deliveries", ["repo_id"], unique=False)
    op.create_index(op.f("ix_webhook_deliveries_job_id"), "webhook_deliveries", ["job_id"], unique=False)

    op.create_table(
        "pr_head_states",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("repo_id", sa.Uuid(), nullable=False),
        sa.Column("pr_number", sa.Integer(), nullable=False),
        sa.Column("latest_head_sha", sa.String(length=120), nullable=False),
        sa.Column("fencing_token", sa.BigInteger(), nullable=False, server_default="1"),
        sa.Column("seen_shas", sa.JSON(), nullable=False, server_default="[]"),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["repo_id"], ["repositories.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("repo_id", "pr_number", name="uq_pr_head_states_repo_pr"),
    )
    op.create_index(op.f("ix_pr_head_states_repo_id"), "pr_head_states", ["repo_id"], unique=False)

    op.create_table(
        "singleflight_groups",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("error_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("window_bucket", sa.BigInteger(), nullable=False),
        sa.Column("normalized_signature", sa.Text(), nullable=False, server_default=""),
        sa.Column("leader_job_id", sa.Uuid(), nullable=True),
        sa.Column("status", sa.String(length=30), nullable=False, server_default="running"),
        sa.Column("hit_count", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("saved_llm_calls", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("result_json", sa.JSON(), nullable=True),
        sa.Column("model_name", sa.String(length=200), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("error_fingerprint", "window_bucket", name="uq_singleflight_fp_bucket"),
    )
    op.create_index(op.f("ix_singleflight_groups_error_fingerprint"), "singleflight_groups", ["error_fingerprint"], unique=False)
    op.create_index(op.f("ix_singleflight_groups_status"), "singleflight_groups", ["status"], unique=False)

    op.create_table(
        "background_jobs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("repo_id", sa.Uuid(), nullable=False),
        sa.Column("job_type", sa.String(length=80), nullable=False),
        sa.Column("delivery_id", sa.String(length=200), nullable=True),
        sa.Column("pr_number", sa.Integer(), nullable=True),
        sa.Column("head_sha", sa.String(length=120), nullable=True),
        sa.Column("fencing_token", sa.BigInteger(), nullable=True),
        sa.Column("workflow_run_id", sa.Uuid(), nullable=True),
        sa.Column("status", sa.String(length=40), nullable=False, server_default="queued"),
        sa.Column("priority", sa.Integer(), nullable=False, server_default="100"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="3"),
        sa.Column("worker_id", sa.String(length=120), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("available_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("error_fingerprint", sa.String(length=64), nullable=True),
        sa.Column("singleflight_group_id", sa.Uuid(), nullable=True),
        sa.Column("singleflight_role", sa.String(length=20), nullable=True),
        sa.Column("log_object_key", sa.String(length=256), nullable=True),
        sa.Column("payload_json", sa.JSON(), nullable=False),
        sa.Column("result_json", sa.JSON(), nullable=True),
        sa.Column("analysis_result_id", sa.Uuid(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("dlq_reason", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["repo_id"], ["repositories.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_background_jobs_repo_id"), "background_jobs", ["repo_id"], unique=False)
    op.create_index(op.f("ix_background_jobs_status"), "background_jobs", ["status"], unique=False)
    op.create_index(op.f("ix_background_jobs_lease_expires_at"), "background_jobs", ["lease_expires_at"], unique=False)
    op.create_index(op.f("ix_background_jobs_available_at"), "background_jobs", ["available_at"], unique=False)
    op.create_index(op.f("ix_background_jobs_singleflight_group_id"), "background_jobs", ["singleflight_group_id"], unique=False)

    op.create_table(
        "stream_events",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("stream_key", sa.String(length=200), nullable=False),
        sa.Column("event_type", sa.String(length=80), nullable=False),
        sa.Column("payload_json", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_stream_events_stream_key"), "stream_events", ["stream_key"], unique=False)


def downgrade() -> None:
    op.drop_table("stream_events")
    op.drop_table("background_jobs")
    op.drop_table("singleflight_groups")
    op.drop_table("pr_head_states")
    op.drop_table("webhook_deliveries")

    op.drop_column("action_drafts", "fencing_token")
    op.drop_column("action_drafts", "head_sha")

    op.drop_column("analysis_results", "error_fingerprint")
    op.drop_column("analysis_results", "fencing_token")
    op.drop_column("analysis_results", "head_sha")

    op.drop_column("workflow_runs", "error_fingerprint")
    op.drop_column("workflow_runs", "log_size_bytes")
    op.drop_column("workflow_runs", "log_object_key")
    op.drop_column("workflow_runs", "pr_number")
    op.drop_column("workflow_runs", "head_sha")
