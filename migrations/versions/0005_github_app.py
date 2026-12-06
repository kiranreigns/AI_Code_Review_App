"""add github_installations, repositories and webhook_events.installation_id

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-07
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: Union[str, Sequence[str], None] = "0004"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("github_installations"):
        op.create_table(
            "github_installations",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("installation_id", sa.BigInteger(), nullable=False),
            sa.Column("account_login", sa.String(), nullable=False),
            sa.Column("account_type", sa.String(), nullable=True),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("api_key_id", sa.Integer(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.ForeignKeyConstraint(["api_key_id"], ["api_keys.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("installation_id"),
        )
        with op.batch_alter_table("github_installations") as batch:
            batch.create_index("ix_github_installations_api_key_id", ["api_key_id"], unique=False)
    if not inspector.has_table("repositories"):
        op.create_table(
            "repositories",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("installation_id", sa.Integer(), nullable=False),
            sa.Column("github_id", sa.BigInteger(), nullable=False),
            sa.Column("full_name", sa.String(), nullable=False),
            sa.Column("private", sa.Boolean(), nullable=True),
            sa.Column("removed_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.ForeignKeyConstraint(["installation_id"], ["github_installations.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("github_id"),
        )
        with op.batch_alter_table("repositories") as batch:
            batch.create_index("ix_repositories_installation_id", ["installation_id"], unique=False)
            batch.create_index("ix_repositories_full_name", ["full_name"], unique=False)
    if "installation_id" not in {c["name"] for c in inspector.get_columns("webhook_events")}:
        with op.batch_alter_table("webhook_events") as batch:
            batch.add_column(sa.Column("installation_id", sa.Integer(), nullable=True))
            batch.create_index("ix_webhook_events_installation_id", ["installation_id"], unique=False)
            batch.create_foreign_key(
                "fk_webhook_events_installation_id", "github_installations", ["installation_id"], ["id"]
            )


def downgrade() -> None:
    with op.batch_alter_table("webhook_events") as batch:
        batch.drop_constraint("fk_webhook_events_installation_id", type_="foreignkey")
        batch.drop_index("ix_webhook_events_installation_id")
        batch.drop_column("installation_id")
    op.drop_table("repositories")
    op.drop_table("github_installations")
