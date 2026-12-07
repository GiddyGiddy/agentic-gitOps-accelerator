"""Record artifact retention expiry for provenance re-verification planning."""

import sqlalchemy as sa
from alembic import op

revision = "0010_artifact_retention"
down_revision = "0009_deployment_evidence"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("trace_builds", sa.Column("artifacts_expire_at", sa.String(64)))
    op.add_column("trace_images", sa.Column("artifacts_expire_at", sa.String(64)))


def downgrade() -> None:
    raise NotImplementedError("Downgrade requires an explicit data retention plan")
