"""pull request chat: chat requests, preferences, paused pull requests, and chat jobs

Revision ID: 0010
Revises: 0009
Create Date: 2027-01-02
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0010"
down_revision: Union[str, Sequence[str], None] = "0009"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _tables() -> set:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _columns(table: str) -> set:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    if "chat_requests" not in _tables():
        op.create_table(
            "chat_requests",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("delivery_id", sa.String(), nullable=False, unique=True),
            sa.Column("kind", sa.String(), nullable=False),
            sa.Column("installation_id", sa.Integer(), sa.ForeignKey("github_installations.id"), nullable=False),
            sa.Column("repository_id", sa.Integer(), sa.ForeignKey("repositories.id"), nullable=True),
            sa.Column("repo", sa.String(), nullable=False),
            sa.Column("pr_number", sa.Integer(), nullable=False),
            sa.Column("comment_id", sa.BigInteger(), nullable=False),
            sa.Column("in_reply_to_id", sa.BigInteger(), nullable=True),
            sa.Column("author", sa.String(), nullable=False),
            sa.Column("author_association", sa.String(), nullable=True),
            sa.Column("is_pr_author", sa.Boolean(), nullable=False),
            sa.Column("mentioned", sa.Boolean(), nullable=False),
            sa.Column("body", sa.Text(), nullable=False),
            sa.Column("path", sa.String(), nullable=True),
            sa.Column("line", sa.Integer(), nullable=True),
            sa.Column("diff_hunk", sa.Text(), nullable=True),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("command", sa.String(), nullable=True),
            sa.Column("outcome", sa.Text(), nullable=True),
            sa.Column("reply_comment_id", sa.BigInteger(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("finished_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("kind", "comment_id", name="uq_chat_request_comment"),
        )
        op.create_index("ix_chat_requests_installation_id", "chat_requests", ["installation_id"])
        op.create_index("ix_chat_requests_repository_id", "chat_requests", ["repository_id"])
        op.create_index("ix_chat_requests_status", "chat_requests", ["status"])
    if "repository_preferences" not in _tables():
        op.create_table(
            "repository_preferences",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("repository_id", sa.Integer(), sa.ForeignKey("repositories.id"), nullable=False),
            sa.Column("text", sa.String(), nullable=False),
            sa.Column("created_by", sa.String(), nullable=False),
            sa.Column("source_comment_id", sa.BigInteger(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("removed_at", sa.DateTime(), nullable=True),
        )
        op.create_index("ix_repository_preferences_repository_id", "repository_preferences", ["repository_id"])
    if "paused_pull_requests" not in _tables():
        op.create_table(
            "paused_pull_requests",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("repository_id", sa.Integer(), sa.ForeignKey("repositories.id"), nullable=False),
            sa.Column("pr_number", sa.Integer(), nullable=False),
            sa.Column("paused_by", sa.String(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("repository_id", "pr_number", name="uq_paused_pull_request"),
        )
        op.create_index("ix_paused_pull_requests_repository_id", "paused_pull_requests", ["repository_id"])

    columns = _columns("jobs")
    if "kind" not in columns or "chat_request_id" not in columns:
        with op.batch_alter_table("jobs") as batch:
            if "kind" not in columns:
                batch.add_column(sa.Column("kind", sa.String(), nullable=False, server_default="review"))
            if "chat_request_id" not in columns:
                batch.add_column(sa.Column("chat_request_id", sa.Integer(), nullable=True))
                batch.create_foreign_key("fk_jobs_chat_request_id", "chat_requests", ["chat_request_id"], ["id"])
                batch.create_unique_constraint("uq_jobs_chat_request_id", ["chat_request_id"])
            batch.alter_column("changeset_id", existing_type=sa.Integer(), nullable=True)


def downgrade() -> None:
    # Chat jobs have no changeset, so they can't exist in the old shape.
    op.execute("DELETE FROM jobs WHERE changeset_id IS NULL")
    with op.batch_alter_table("jobs") as batch:
        batch.alter_column("changeset_id", existing_type=sa.Integer(), nullable=False)
        batch.drop_constraint("uq_jobs_chat_request_id", type_="unique")
        batch.drop_constraint("fk_jobs_chat_request_id", type_="foreignkey")
        batch.drop_column("chat_request_id")
        batch.drop_column("kind")
    op.drop_table("paused_pull_requests")
    op.drop_table("repository_preferences")
    op.drop_table("chat_requests")
