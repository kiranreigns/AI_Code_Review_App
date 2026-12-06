"""add title and author to changesets

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-06
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: Union[str, Sequence[str], None] = "0001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

COLUMNS = ("title", "author")


def upgrade() -> None:
    existing = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("changesets")}
    missing = [name for name in COLUMNS if name not in existing]
    if not missing:
        return
    with op.batch_alter_table("changesets") as batch:
        for name in missing:
            batch.add_column(sa.Column(name, sa.String(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("changesets") as batch:
        for name in COLUMNS:
            batch.drop_column(name)
