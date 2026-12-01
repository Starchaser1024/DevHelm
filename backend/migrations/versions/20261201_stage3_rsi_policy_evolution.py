"""stage 3 rsi policy versions and evolution runs

Revision ID: c4e9b2f10a73
Revises: a91d3e7c4b21
Create Date: 2026-12-01 21:25:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "c4e9b2f10a73"
down_revision: Union[str, None] = "a91d3e7c4b21"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "policy_versions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("repo_id", sa.Uuid(), nullable=True),
        sa.Column("scope_key", sa.String(length=64), nullable=False, server_default="global"),
        sa.Column("version_number", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("parent_version_id", sa.Uuid(), nullable=True),
        sa.Column("status", sa.String(length=40), nullable=False, server_default="candidate"),
        sa.Column("traffic_percentage", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("policy_json", sa.JSON(), nullable=False),
        sa.Column("policy_sha256", sa.String(length=64), nullable=False),
        sa.Column("diff_from_parent_json", sa.JSON(), nullable=False),
        sa.Column("source", sa.String(length=60), nullable=False, server_default="manual"),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("activated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "traffic_percentage >= 0 AND traffic_percentage <= 100",
            name="ck_policy_versions_traffic_pct",
        ),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"]),
        sa.ForeignKeyConstraint(["parent_version_id"], ["policy_versions.id"]),
        sa.ForeignKeyConstraint(["repo_id"], ["repositories.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("scope_key", "version_number", name="uq_policy_versions_scope_ver"),
    )
    op.create_index(op.f("ix_policy_versions_repo_id"), "policy_versions", ["repo_id"], unique=False)
    op.create_index(op.f("ix_policy_versions_scope_key"), "policy_versions", ["scope_key"], unique=False)
    op.create_index(op.f("ix_policy_versions_parent_version_id"), "policy_versions", ["parent_version_id"], unique=False)
    op.create_index(op.f("ix_policy_versions_status"), "policy_versions", ["status"], unique=False)
    op.create_index(op.f("ix_policy_versions_policy_sha256"), "policy_versions", ["policy_sha256"], unique=False)
    op.create_index(op.f("ix_policy_versions_source"), "policy_versions", ["source"], unique=False)
    op.create_index(op.f("ix_policy_versions_created_by"), "policy_versions", ["created_by"], unique=False)
    op.create_index(op.f("ix_policy_versions_created_at"), "policy_versions", ["created_at"], unique=False)

    op.create_table(
        "evolution_runs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("repo_id", sa.Uuid(), nullable=True),
        sa.Column("dataset_name", sa.String(length=200), nullable=False),
        sa.Column("dataset_sha256", sa.String(length=64), nullable=False),
        sa.Column("split_strategy", sa.String(length=80), nullable=False, server_default="stratified_hash_v1"),
        sa.Column("baseline_policy_id", sa.Uuid(), nullable=True),
        sa.Column("candidate_policy_id", sa.Uuid(), nullable=True),
        sa.Column("status", sa.String(length=40), nullable=False, server_default="completed"),
        sa.Column("decision_reason", sa.Text(), nullable=False, server_default=""),
        sa.Column("dev_case_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("held_out_case_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("attribution_report_json", sa.JSON(), nullable=False),
        sa.Column("baseline_metrics_json", sa.JSON(), nullable=False),
        sa.Column("candidate_metrics_json", sa.JSON(), nullable=False),
        sa.Column("pareto_report_json", sa.JSON(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["baseline_policy_id"], ["policy_versions.id"]),
        sa.ForeignKeyConstraint(["candidate_policy_id"], ["policy_versions.id"]),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"]),
        sa.ForeignKeyConstraint(["repo_id"], ["repositories.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_evolution_runs_repo_id"), "evolution_runs", ["repo_id"], unique=False)
    op.create_index(op.f("ix_evolution_runs_dataset_name"), "evolution_runs", ["dataset_name"], unique=False)
    op.create_index(op.f("ix_evolution_runs_dataset_sha256"), "evolution_runs", ["dataset_sha256"], unique=False)
    op.create_index(op.f("ix_evolution_runs_baseline_policy_id"), "evolution_runs", ["baseline_policy_id"], unique=False)
    op.create_index(op.f("ix_evolution_runs_candidate_policy_id"), "evolution_runs", ["candidate_policy_id"], unique=False)
    op.create_index(op.f("ix_evolution_runs_status"), "evolution_runs", ["status"], unique=False)
    op.create_index(op.f("ix_evolution_runs_created_by"), "evolution_runs", ["created_by"], unique=False)
    op.create_index(op.f("ix_evolution_runs_created_at"), "evolution_runs", ["created_at"], unique=False)


def downgrade() -> None:
    op.drop_table("evolution_runs")
    op.drop_table("policy_versions")
