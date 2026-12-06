"""repository config: per-file instructions and the minimum severity to post

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-07
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: Union[str, Sequence[str], None] = "0007"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _columns(table: str) -> set:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    if "instructions" not in _columns("changeset_files"):
        with op.batch_alter_table("changeset_files") as batch:
            batch.add_column(sa.Column("instructions", sa.Text(), nullable=True))
    if "min_severity" not in _columns("webhook_events"):
        with op.batch_alter_table("webhook_events") as batch:
            batch.add_column(sa.Column("min_severity", sa.String(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("webhook_events") as batch:
        batch.drop_column("min_severity")
    with op.batch_alter_table("changeset_files") as batch:
        batch.drop_column("instructions")
