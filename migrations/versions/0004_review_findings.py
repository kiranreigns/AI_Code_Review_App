"""add review_findings and changeset_files.summary

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-07
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: Union[str, Sequence[str], None] = "0003"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "summary" not in {c["name"] for c in inspector.get_columns("changeset_files")}:
        with op.batch_alter_table("changeset_files") as batch:
            batch.add_column(sa.Column("summary", sa.Text(), nullable=True))
    if inspector.has_table("review_findings"):
        return
    op.create_table(
        "review_findings",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("changeset_file_id", sa.Integer(), nullable=False),
        sa.Column("line", sa.Integer(), nullable=True),
        sa.Column("end_line", sa.Integer(), nullable=True),
        sa.Column("severity", sa.String(), nullable=False),
        sa.Column("category", sa.String(), nullable=False),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("suggestion", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(["changeset_file_id"], ["changeset_files.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    with op.batch_alter_table("review_findings") as batch:
        batch.create_index("ix_review_findings_changeset_file_id", ["changeset_file_id"], unique=False)


def downgrade() -> None:
    op.drop_table("review_findings")
    with op.batch_alter_table("changeset_files") as batch:
        batch.drop_column("summary")
