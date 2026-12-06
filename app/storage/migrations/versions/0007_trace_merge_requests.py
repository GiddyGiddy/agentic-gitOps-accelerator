"""Store merged merge request provenance with ticket references and approval evidence."""

import sqlalchemy as sa
from alembic import op

revision = "0007_trace_merge_requests"
down_revision = "0006_ui_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "trace_merge_requests",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("source", sa.String(512), nullable=False),
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("project_path", sa.String(300), nullable=False),
        sa.Column("event_id", sa.Integer(), nullable=False),
        sa.Column("mr_iid", sa.Integer(), nullable=False),
        sa.Column("source_branch", sa.String(256), nullable=False),
        sa.Column("target_branch", sa.String(256), nullable=False),
        sa.Column("source_commit_sha", sa.String(64), nullable=False),
        sa.Column("merge_commit_sha", sa.String(64)),
        sa.Column("squash_commit_sha", sa.String(64)),
        sa.Column("merged_at", sa.String(64), nullable=False),
        sa.Column("approval_status", sa.String(32), nullable=False),
        sa.Column("approvers", sa.JSON()),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("source", "project_id", "mr_iid"),
    )
    op.create_table(
        "trace_mr_tickets",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("merge_request_id", sa.Integer(), sa.ForeignKey("trace_merge_requests.id"), nullable=False),
        sa.Column("jira_id", sa.String(64), nullable=False),
        sa.Column("location", sa.String(128), nullable=False),
        sa.UniqueConstraint("merge_request_id", "jira_id", "location"),
    )
    op.create_index("ix_trace_mr_tickets_jira_id", "trace_mr_tickets", ["jira_id"])


def downgrade() -> None:
    raise NotImplementedError("Downgrade requires an explicit data retention plan")
