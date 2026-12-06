"""Store verified image publication provenance linked to merge requests."""

import sqlalchemy as sa
from alembic import op

revision = "0008_trace_images"
down_revision = "0007_trace_merge_requests"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "trace_images",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("source", sa.String(512), nullable=False),
        sa.Column("project_id", sa.Integer(), nullable=False),
        sa.Column("project_path", sa.String(300), nullable=False),
        sa.Column("job_id", sa.Integer(), nullable=False),
        sa.Column("pipeline_id", sa.Integer(), nullable=False),
        sa.Column("job_name", sa.String(256), nullable=False),
        sa.Column("commit_sha", sa.String(64), nullable=False),
        sa.Column("ref", sa.String(256), nullable=False),
        sa.Column("github_repository", sa.String(300), nullable=False),
        sa.Column("github_run_id", sa.BigInteger(), nullable=False),
        sa.Column("github_run_attempt", sa.Integer(), nullable=False),
        sa.Column("image_source", sa.String(512), nullable=False),
        sa.Column("image_destination", sa.String(512), nullable=False),
        sa.Column("image_tag", sa.String(256), nullable=False),
        sa.Column("digest", sa.String(71), nullable=False),
        sa.Column("provenance_path", sa.String(512), nullable=False),
        sa.Column("manifest_sha256", sa.String(64), nullable=False),
        sa.Column("merge_request_id", sa.Integer(), sa.ForeignKey("trace_merge_requests.id")),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("source", "project_id", "job_id"),
    )
    op.create_index("ix_trace_images_commit_sha", "trace_images", ["commit_sha"])


def downgrade() -> None:
    raise NotImplementedError("Downgrade requires an explicit data retention plan")
