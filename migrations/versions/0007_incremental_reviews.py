"""incremental reviews: base_sha, pr_diff_text and finding fingerprints

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-07
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: Union[str, Sequence[str], None] = "0006"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _columns(table: str) -> set:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    if "base_sha" not in _columns("webhook_events"):
        with op.batch_alter_table("webhook_events") as batch:
            batch.add_column(sa.Column("base_sha", sa.String(), nullable=True))
    if "pr_diff_text" not in _columns("changeset_files"):
        with op.batch_alter_table("changeset_files") as batch:
            batch.add_column(sa.Column("pr_diff_text", sa.Text(), nullable=True))
    if "fingerprint" not in _columns("review_findings"):
        with op.batch_alter_table("review_findings") as batch:
            batch.add_column(sa.Column("fingerprint", sa.String(), nullable=True))
            batch.create_index("ix_review_findings_fingerprint", ["fingerprint"], unique=False)


def downgrade() -> None:
    with op.batch_alter_table("review_findings") as batch:
        batch.drop_index("ix_review_findings_fingerprint")
        batch.drop_column("fingerprint")
    with op.batch_alter_table("changeset_files") as batch:
        batch.drop_column("pr_diff_text")
    with op.batch_alter_table("webhook_events") as batch:
        batch.drop_column("base_sha")
