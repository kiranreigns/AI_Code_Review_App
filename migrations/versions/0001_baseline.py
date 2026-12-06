"""baseline

The schema as it stood when migrations were introduced.

Before Alembic, tables were created with ``create_all``, so many databases
already hold some or all of these tables. This migration therefore creates only
the tables that are missing and leaves existing ones (and their data) alone, so
an existing database can be adopted with a plain ``upgrade``.

It also repairs the one older shape that is known to exist: a ``changesets``
table created before it had ``api_key_id``.

Revision ID: 0001
Revises:
Create Date: 2026-12-06
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0001"
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_table(name: str) -> bool:
    return sa.inspect(op.get_bind()).has_table(name)


def upgrade() -> None:
    if not _has_table("api_keys"):
        op.create_table(
            "api_keys",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("name", sa.String(), nullable=False),
            sa.Column("key_hash", sa.String(), nullable=False),
            sa.Column("prefix", sa.String(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("last_used_at", sa.DateTime(), nullable=True),
            sa.Column("revoked_at", sa.DateTime(), nullable=True),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("key_hash"),
        )

    if not _has_table("code_files"):
        op.create_table(
            "code_files",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("file_path", sa.String(), nullable=False),
            sa.Column("content", sa.Text(), nullable=False),
            sa.Column("language", sa.String(), nullable=True),
            sa.Column("last_updated", sa.DateTime(), nullable=True),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("file_path"),
        )

    if not _has_table("commits"):
        op.create_table(
            "commits",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("hash", sa.String(), nullable=False),
            sa.Column("message", sa.Text(), nullable=True),
            sa.Column("author", sa.String(), nullable=True),
            sa.Column("date", sa.DateTime(), nullable=True),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("hash"),
        )

    if not _has_table("file_commits"):
        op.create_table(
            "file_commits",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("file_id", sa.Integer(), nullable=True),
            sa.Column("commit_id", sa.Integer(), nullable=True),
            sa.Column("diff_text", sa.Text(), nullable=True),
            sa.ForeignKeyConstraint(["commit_id"], ["commits.id"]),
            sa.ForeignKeyConstraint(["file_id"], ["code_files.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("file_id", "commit_id", name="uq_file_commit"),
        )

    if not _has_table("reviews"):
        op.create_table(
            "reviews",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("file_commit_id", sa.Integer(), nullable=False),
            sa.Column("input_hash", sa.String(), nullable=False),
            sa.Column("model", sa.String(), nullable=True),
            sa.Column("review_text", sa.Text(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.ForeignKeyConstraint(["file_commit_id"], ["file_commits.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("file_commit_id"),
        )

    if not _has_table("changesets"):
        op.create_table(
            "changesets",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("commit_message", sa.Text(), nullable=True),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("error", sa.Text(), nullable=True),
            sa.Column("api_key_id", sa.Integer(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("completed_at", sa.DateTime(), nullable=True),
            sa.ForeignKeyConstraint(["api_key_id"], ["api_keys.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        with op.batch_alter_table("changesets") as batch:
            batch.create_index("ix_changesets_api_key_id", ["api_key_id"], unique=False)
            batch.create_index("ix_changesets_status", ["status"], unique=False)
    elif "api_key_id" not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("changesets")}:
        # A changesets table from before API keys existed. Existing rows keep a
        # null owner, which means no key can see them.
        with op.batch_alter_table("changesets") as batch:
            batch.add_column(sa.Column("api_key_id", sa.Integer(), nullable=True))
            batch.create_index("ix_changesets_api_key_id", ["api_key_id"], unique=False)
            batch.create_foreign_key("fk_changesets_api_key_id", "api_keys", ["api_key_id"], ["id"])

    if not _has_table("changeset_files"):
        op.create_table(
            "changeset_files",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("changeset_id", sa.Integer(), nullable=False),
            sa.Column("path", sa.String(), nullable=False),
            sa.Column("diff_text", sa.Text(), nullable=False),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("review_text", sa.Text(), nullable=True),
            sa.Column("error", sa.Text(), nullable=True),
            sa.ForeignKeyConstraint(["changeset_id"], ["changesets.id"]),
            sa.PrimaryKeyConstraint("id"),
        )
        with op.batch_alter_table("changeset_files") as batch:
            batch.create_index("ix_changeset_files_changeset_id", ["changeset_id"], unique=False)

    if not _has_table("jobs"):
        op.create_table(
            "jobs",
            sa.Column("id", sa.Integer(), nullable=False),
            sa.Column("changeset_id", sa.Integer(), nullable=False),
            sa.Column("status", sa.String(), nullable=False),
            sa.Column("attempts", sa.Integer(), nullable=False),
            sa.Column("max_attempts", sa.Integer(), nullable=False),
            sa.Column("locked_by", sa.String(), nullable=True),
            sa.Column("lease_expires_at", sa.DateTime(), nullable=True),
            sa.Column("run_after", sa.DateTime(), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.Column("finished_at", sa.DateTime(), nullable=True),
            sa.ForeignKeyConstraint(["changeset_id"], ["changesets.id"]),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("changeset_id"),
        )
        with op.batch_alter_table("jobs") as batch:
            batch.create_index("ix_jobs_status", ["status"], unique=False)


def downgrade() -> None:
    """Drop every table. This deletes all data."""
    for table in ("jobs", "changeset_files", "changesets", "reviews",
                  "file_commits", "commits", "code_files", "api_keys"):
        op.drop_table(table)
