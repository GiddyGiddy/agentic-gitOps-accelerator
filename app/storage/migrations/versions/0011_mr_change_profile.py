"""Record a change profile (size and file areas, no diff text) for indexed merge requests."""

import sqlalchemy as sa
from alembic import op

revision = "0011_mr_change_profile"
down_revision = "0010_artifact_retention"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("trace_merge_requests", sa.Column("change_profile", sa.JSON(), nullable=True))


def downgrade() -> None:
    raise NotImplementedError("Downgrade requires an explicit data retention plan")
