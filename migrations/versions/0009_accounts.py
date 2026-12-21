"""accounts: users, sessions and who can see which repository

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-21
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: Union[str, Sequence[str], None] = "0008"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _tables() -> set:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _columns(table: str) -> set:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    if "users" not in _tables():
        op.create_table(
            "users",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("github_id", sa.BigInteger(), nullable=False, unique=True),
            sa.Column("login", sa.String(), nullable=False),
            sa.Column("name", sa.String(), nullable=True),
            sa.Column("avatar_url", sa.String(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("last_login_at", sa.DateTime(), nullable=True),
        )
    if "user_sessions" not in _tables():
        op.create_table(
            "user_sessions",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("token_hash", sa.String(), nullable=False, unique=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("last_used_at", sa.DateTime(), nullable=True),
            sa.Column("revoked_at", sa.DateTime(), nullable=True),
        )
        op.create_index("ix_user_sessions_user_id", "user_sessions", ["user_id"])
    if "repository_access" not in _tables():
        op.create_table(
            "repository_access",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("repository_id", sa.Integer(), sa.ForeignKey("repositories.id"), nullable=False),
            sa.Column("admin", sa.Boolean(), nullable=False),
            sa.UniqueConstraint("user_id", "repository_id", name="uq_repository_access"),
        )
        op.create_index("ix_repository_access_user_id", "repository_access", ["user_id"])
        op.create_index("ix_repository_access_repository_id", "repository_access", ["repository_id"])

    if "auto_review" not in _columns("repositories"):
        with op.batch_alter_table("repositories") as batch:
            batch.add_column(sa.Column("auto_review", sa.Boolean(), nullable=False, server_default=sa.true()))
    if "repository_id" not in _columns("webhook_events"):
        with op.batch_alter_table("webhook_events") as batch:
            batch.add_column(sa.Column("repository_id", sa.Integer(), nullable=True))
            batch.create_foreign_key("fk_webhook_events_repository_id", "repositories", ["repository_id"], ["id"])
            batch.create_index("ix_webhook_events_repository_id", ["repository_id"])
        # Reviews made before this column existed: find their repository by name.
        op.execute(
            "UPDATE webhook_events SET repository_id = ("
            "SELECT r.id FROM repositories r WHERE r.installation_id = webhook_events.installation_id "
            "AND r.full_name = webhook_events.repo) WHERE installation_id IS NOT NULL"
        )


def downgrade() -> None:
    with op.batch_alter_table("webhook_events") as batch:
        batch.drop_index("ix_webhook_events_repository_id")
        batch.drop_constraint("fk_webhook_events_repository_id", type_="foreignkey")
        batch.drop_column("repository_id")
    with op.batch_alter_table("repositories") as batch:
        batch.drop_column("auto_review")
    op.drop_table("repository_access")
    op.drop_table("user_sessions")
    op.drop_table("users")
