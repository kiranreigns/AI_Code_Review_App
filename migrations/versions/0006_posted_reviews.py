"""track reviews posted to GitHub on webhook_events

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-07
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: Union[str, Sequence[str], None] = "0005"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

COLUMNS = (
    ("review_status", sa.String()),
    ("review_error", sa.Text()),
    ("github_review_id", sa.BigInteger()),
    ("review_url", sa.String()),
    ("check_run_id", sa.BigInteger()),
    ("posted_at", sa.DateTime()),
)


def upgrade() -> None:
    existing = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("webhook_events")}
    with op.batch_alter_table("webhook_events") as batch:
        for name, column_type in COLUMNS:
            if name not in existing:
                batch.add_column(sa.Column(name, column_type, nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("webhook_events") as batch:
        for name, _ in reversed(COLUMNS):
            batch.drop_column(name)
