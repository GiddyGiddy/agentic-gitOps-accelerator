"""Add declared deployment evidence and runtime observation columns."""

import sqlalchemy as sa
from alembic import op

revision = "0009_deployment_evidence"
down_revision = "0008_trace_images"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("trace_deployments", sa.Column("bundle_fingerprint", sa.String(64)))
    op.add_column("trace_deployments", sa.Column("declared_config_revision", sa.String(64)))
    op.add_column("trace_deployments", sa.Column("declared_chart_digest", sa.String(71)))
    op.add_column("trace_deployments", sa.Column("declared_image_digests", sa.JSON()))
    op.add_column("trace_deployments", sa.Column("evidence_sha256", sa.String(64)))
    op.add_column("trace_deployments", sa.Column("bundle_status", sa.String(32)))
    op.add_column("trace_deployments", sa.Column("config_revision_match", sa.String(16)))
    op.add_column("trace_deployments", sa.Column("runtime_images", sa.JSON()))
    op.add_column("trace_deployments", sa.Column("runtime_image_match", sa.String(16)))


def downgrade() -> None:
    raise NotImplementedError("Downgrade requires an explicit data retention plan")
