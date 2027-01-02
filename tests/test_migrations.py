import subprocess
import sys
from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import cli
from api.main import create_app
from db import migrate
from db.database import init_db, reset_db
from db.migrate import SchemaOutOfDate, current_revision, head_revision, is_current, require_current, upgrade
from db.models import ApiKey, Base, Changeset, CodeFile

ROOT = Path(__file__).resolve().parent.parent
APP_TABLES = {
    "api_keys", "changeset_files", "changesets", "chat_requests", "code_files", "commits", "file_commits",
    "paused_pull_requests", "repository_preferences",
    "github_installations", "jobs", "repositories", "repository_access", "review_findings", "reviews",
    "user_sessions", "users", "webhook_events",
}


def memory_engine():
    return create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)


@pytest.fixture
def engine():
    return memory_engine()


def tables(engine):
    return set(inspect(engine).get_table_names())


def index_names(engine, table):
    return {i["name"] for i in inspect(engine).get_indexes(table)}


# --- a fresh database ---------------------------------------------------------

def test_upgrade_creates_every_table(engine):
    upgrade(engine)
    assert tables(engine) == APP_TABLES | {"alembic_version"}
    assert current_revision(engine) == head_revision()
    assert is_current(engine)


def test_migrations_match_the_models(engine):
    """If this fails, a model changed without a migration: run alembic revision --autogenerate."""
    upgrade(engine)
    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn, opts={"compare_type": True}), Base.metadata)
    assert diff == []


def test_there_is_a_single_head():
    from alembic.script import ScriptDirectory

    assert len(ScriptDirectory.from_config(migrate._config()).get_heads()) == 1


def test_upgrading_twice_is_harmless(engine):
    upgrade(engine)
    upgrade(engine)
    assert is_current(engine)


def test_indexes_are_created(engine):
    upgrade(engine)
    assert {"ix_changesets_status", "ix_changesets_api_key_id"} <= index_names(engine, "changesets")
    assert "ix_jobs_status" in index_names(engine, "jobs")
    assert "ix_changeset_files_changeset_id" in index_names(engine, "changeset_files")


def test_downgrade_removes_the_tables(engine):
    from alembic import command

    upgrade(engine)
    config = migrate._config()
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, "base")
    assert tables(engine) == {"alembic_version"}
    assert current_revision(engine) is None


# --- adopting databases built before migrations existed ------------------------

def test_a_database_made_by_create_all_is_adopted_without_losing_data(engine):
    Base.metadata.create_all(engine)
    s = sessionmaker(bind=engine)()
    s.add(CodeFile(file_path="a.py", content="x", language="Python"))
    s.add(ApiKey(name="k", key_hash="h"))
    s.commit()
    assert current_revision(engine) is None and not is_current(engine)

    upgrade(engine)

    assert is_current(engine)
    s = sessionmaker(bind=engine)()
    assert s.query(CodeFile).one().file_path == "a.py"
    assert s.query(ApiKey).one().name == "k"


def test_a_partial_database_gets_only_the_missing_tables(engine):
    for name in ("code_files", "commits", "file_commits"):  # a scan-only database
        Base.metadata.tables[name].create(engine)
    s = sessionmaker(bind=engine)()
    s.add(CodeFile(file_path="a.py", content="x", language="Python"))
    s.commit()

    upgrade(engine)

    assert tables(engine) == APP_TABLES | {"alembic_version"}
    assert sessionmaker(bind=engine)().query(CodeFile).count() == 1


def test_a_changesets_table_from_before_api_keys_is_repaired(engine):
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE changesets (id INTEGER NOT NULL, commit_message TEXT, "
            "status VARCHAR NOT NULL, error TEXT, created_at DATETIME, completed_at DATETIME, "
            "PRIMARY KEY (id))"
        ))
        conn.execute(text("CREATE INDEX ix_changesets_status ON changesets (status)"))
        conn.execute(text("INSERT INTO changesets (id, status, commit_message) VALUES (7, 'completed', 'old')"))
    Base.metadata.tables["changeset_files"].create(engine)
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO changeset_files (changeset_id, path, diff_text, status) "
            "VALUES (7, 'a.py', 'd', 'completed')"
        ))

    upgrade(engine)

    assert is_current(engine)
    assert "api_key_id" in {c["name"] for c in inspect(engine).get_columns("changesets")}
    assert "ix_changesets_api_key_id" in index_names(engine, "changesets")
    assert any(fk["referred_table"] == "api_keys" for fk in inspect(engine).get_foreign_keys("changesets"))
    s = sessionmaker(bind=engine)()
    old = s.query(Changeset).one()
    assert (old.id, old.commit_message, old.api_key_id) == (7, "old", None)  # unowned: no key can see it
    assert [f.path for f in old.files] == ["a.py"]  # related rows survive the table rebuild


def test_the_repaired_database_matches_the_models(engine):
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE changesets (id INTEGER NOT NULL, commit_message TEXT, "
            "status VARCHAR NOT NULL, error TEXT, created_at DATETIME, completed_at DATETIME, "
            "PRIMARY KEY (id))"
        ))
        conn.execute(text("CREATE INDEX ix_changesets_status ON changesets (status)"))
    upgrade(engine)
    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn, opts={"compare_type": True}), Base.metadata)
    assert diff == []


def test_title_and_author_are_added_without_touching_existing_changesets(engine):
    upgrade(engine, "0001")
    cols = {c["name"] for c in inspect(engine).get_columns("changesets")}
    assert "title" not in cols and "author" not in cols
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO changesets (id, status, commit_message) VALUES (4, 'completed', 'old')"))

    upgrade(engine)

    cols = {c["name"] for c in inspect(engine).get_columns("changesets")}
    assert {"title", "author"} <= cols
    row = sessionmaker(bind=engine)().query(Changeset).one()
    assert (row.id, row.commit_message, row.title, row.author) == (4, "old", None, None)
    assert is_current(engine)


def test_the_title_author_migration_can_be_undone(engine):
    from alembic import command

    upgrade(engine)
    config = migrate._config()
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, "0001")
    cols = {c["name"] for c in inspect(engine).get_columns("changesets")}
    assert "title" not in cols and "author" not in cols and "status" in cols


def test_the_migration_is_a_no_op_if_the_columns_already_exist(engine):
    Base.metadata.create_all(engine)  # a database built straight from the current models
    upgrade(engine)
    assert is_current(engine)


def test_findings_are_added_without_touching_existing_reviews(engine):
    upgrade(engine, "0003")
    assert "review_findings" not in tables(engine)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO changesets (id, status) VALUES (4, 'completed')"))
        conn.execute(text(
            "INSERT INTO changeset_files (id, changeset_id, path, diff_text, status, review_text) "
            "VALUES (9, 4, 'a.py', 'd', 'completed', 'an old text review')"
        ))

    upgrade(engine)

    assert "review_findings" in tables(engine)
    assert "ix_review_findings_changeset_file_id" in index_names(engine, "review_findings")
    session = sessionmaker(bind=engine)()
    row = session.query(Changeset).one().files[0]
    assert (row.review_text, row.summary, row.findings) == ("an old text review", None, [])
    session.close()
    assert is_current(engine)


def test_the_findings_migration_can_be_undone(engine):
    from alembic import command

    upgrade(engine)
    config = migrate._config()
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, "0003")
    assert "review_findings" not in tables(engine)
    cols = {c["name"] for c in inspect(engine).get_columns("changeset_files")}
    assert "summary" not in cols and "review_text" in cols


def test_the_github_app_tables_are_added_without_touching_existing_events(engine):
    upgrade(engine, "0004")
    assert not {"github_installations", "repositories"} & tables(engine)
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO webhook_events (id, delivery_id, event, repo, status) "
            "VALUES (3, 'delivery-0001', 'pull_request', 'octo/app', 'fetched')"
        ))

    upgrade(engine)

    assert {"github_installations", "repositories"} <= tables(engine)
    assert "ix_webhook_events_installation_id" in index_names(engine, "webhook_events")
    with engine.connect() as conn:
        row = conn.execute(text("SELECT delivery_id, status, installation_id FROM webhook_events")).one()
    assert tuple(row) == ("delivery-0001", "fetched", None)
    assert is_current(engine)


def test_the_github_app_migration_can_be_undone(engine):
    from alembic import command

    upgrade(engine)
    config = migrate._config()
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, "0004")
    assert not {"github_installations", "repositories"} & tables(engine)
    cols = {c["name"] for c in inspect(engine).get_columns("webhook_events")}
    assert "installation_id" not in cols and "delivery_id" in cols


def test_the_posted_review_columns_are_added_and_can_be_removed(engine):
    from alembic import command

    upgrade(engine, "0005")
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO webhook_events (id, delivery_id, event, repo, status) "
            "VALUES (3, 'delivery-0001', 'pull_request', 'octo/app', 'fetched')"
        ))
    upgrade(engine)
    new = {"review_status", "review_error", "github_review_id", "review_url", "check_run_id", "posted_at"}
    assert new <= {c["name"] for c in inspect(engine).get_columns("webhook_events")}
    with engine.connect() as conn:
        assert tuple(conn.execute(text("SELECT status, review_status FROM webhook_events")).one()) == ("fetched", None)

    config = migrate._config()
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, "0005")
    cols = {c["name"] for c in inspect(engine).get_columns("webhook_events")}
    assert not new & cols and "installation_id" in cols


def test_the_incremental_review_columns_are_added_and_can_be_removed(engine):
    from alembic import command

    def has(table, column):
        return column in {c["name"] for c in inspect(engine).get_columns(table)}

    added = [("webhook_events", "base_sha"), ("changeset_files", "pr_diff_text"), ("review_findings", "fingerprint")]
    upgrade(engine, "0006")
    assert not any(has(t, c) for t, c in added)
    upgrade(engine)
    assert all(has(t, c) for t, c in added)
    assert "ix_review_findings_fingerprint" in index_names(engine, "review_findings")

    config = migrate._config()
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, "0006")
    assert not any(has(t, c) for t, c in added) and has("review_findings", "title")


def test_the_repo_config_columns_are_added_and_can_be_removed(engine):
    from alembic import command

    def has(table, column):
        return column in {c["name"] for c in inspect(engine).get_columns(table)}

    added = [("changeset_files", "instructions"), ("webhook_events", "min_severity")]
    upgrade(engine, "0007")
    assert not any(has(t, c) for t, c in added)
    upgrade(engine)
    assert all(has(t, c) for t, c in added)

    config = migrate._config()
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, "0007")
    assert not any(has(t, c) for t, c in added) and has("webhook_events", "base_sha")


def test_the_accounts_migration_links_old_reviews_to_their_repositories_and_can_be_removed(engine):
    from alembic import command

    def has(table, column):
        return column in {c["name"] for c in inspect(engine).get_columns(table)}

    upgrade(engine, "0008")
    assert not has("webhook_events", "repository_id") and not {"users", "user_sessions"} & tables(engine)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO github_installations (id, installation_id, account_login, status) "
                          "VALUES (1, 100, 'acme', 'active'), (2, 200, 'other', 'active')"))
        conn.execute(text("INSERT INTO repositories (id, installation_id, github_id, full_name) "
                          "VALUES (1, 1, 11, 'acme/web'), (2, 2, 22, 'other/web')"))
        conn.execute(text(
            "INSERT INTO webhook_events (id, delivery_id, event, repo, status, installation_id) VALUES "
            "(1, 'd1', 'pull_request', 'acme/web', 'fetched', 1),"      # matches repository 1
            "(2, 'd2', 'pull_request', 'acme/web', 'fetched', 2),"      # same name, another installation
            "(3, 'd3', 'pull_request', 'acme/web', 'fetched', NULL),"   # a single-repository webhook
            "(4, 'd4', 'pull_request', 'acme/gone', 'fetched', 1)"      # a repository we have no record of
        ))
    upgrade(engine)
    with engine.connect() as conn:
        linked = dict(conn.execute(text("SELECT id, repository_id FROM webhook_events")).all())
        assert linked == {1: 1, 2: None, 3: None, 4: None}
        assert conn.execute(text("SELECT auto_review FROM repositories WHERE id = 1")).scalar() in (1, True)

    config = migrate._config()
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, "0008")
    assert not has("webhook_events", "repository_id") and not has("repositories", "auto_review")
    assert not {"users", "user_sessions", "repository_access"} & tables(engine)


def test_the_chat_migration_keeps_review_jobs_and_can_be_removed(engine):
    from alembic import command

    new_tables = {"chat_requests", "repository_preferences", "paused_pull_requests"}
    upgrade(engine, "0009")
    assert not new_tables & tables(engine)
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO changesets (id, title, status) VALUES (1, 'old', 'pending')"))
        conn.execute(text("INSERT INTO jobs (id, changeset_id, status, attempts, max_attempts) "
                          "VALUES (1, 1, 'queued', 0, 3)"))
    upgrade(engine)
    assert new_tables <= tables(engine)
    with engine.begin() as conn:
        assert conn.execute(text("SELECT kind, changeset_id FROM jobs")).all() == [("review", 1)]
        conn.execute(text("INSERT INTO jobs (id, kind, status, attempts, max_attempts) "
                          "VALUES (2, 'chat', 'queued', 0, 3)"))

    config = migrate._config()
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, "0009")
    assert not new_tables & tables(engine)
    assert "kind" not in {c["name"] for c in inspect(engine).get_columns("jobs")}
    with engine.connect() as conn:
        assert conn.execute(text("SELECT id FROM jobs")).all() == [(1,)]  # the chat job is gone


# --- schema checks -------------------------------------------------------------

def test_require_current_explains_how_to_fix_it(engine):
    with pytest.raises(SchemaOutOfDate, match="python main.py db upgrade"):
        require_current(engine)
    Base.metadata.create_all(engine)  # tables but no migration history
    with pytest.raises(SchemaOutOfDate):
        require_current(engine)
    upgrade(engine)
    require_current(engine)


def test_init_db_runs_the_migrations(engine):
    init_db(engine)
    assert is_current(engine)


def test_reset_db_wipes_data_and_starts_over(engine):
    init_db(engine)
    s = sessionmaker(bind=engine)()
    s.add(CodeFile(file_path="a.py", content="x", language="Python"))
    s.commit()
    s.close()

    reset_db(engine)

    assert is_current(engine)
    assert tables(engine) == APP_TABLES | {"alembic_version"}
    assert sessionmaker(bind=engine)().query(CodeFile).count() == 0


# --- API and worker refuse to run on an unmigrated database --------------------

def test_the_api_refuses_to_start_on_an_unmigrated_database(engine):
    app = create_app(sessionmaker(bind=engine), lambda: None, verify_schema=True)
    with pytest.raises(SchemaOutOfDate):
        with TestClient(app):
            pass


def test_the_api_starts_on_a_migrated_database(engine):
    upgrade(engine)
    app = create_app(sessionmaker(bind=engine), lambda: None, verify_schema=True)
    with TestClient(app) as c:
        assert c.get("/health").status_code == 200


def test_the_api_never_creates_tables_itself(engine):
    app = create_app(sessionmaker(bind=engine), lambda: None)
    with TestClient(app):
        pass
    assert tables(engine) == set()


def test_cli_db_commands(engine, monkeypatch, capsys):
    monkeypatch.setattr(cli, "engine", engine)
    assert cli.main(["db", "current"]) == 1
    assert "Needs an upgrade" in capsys.readouterr().out
    assert cli.main(["db", "upgrade"]) == 0
    assert head_revision() in capsys.readouterr().out
    assert cli.main(["db", "current"]) == 0
    assert "Up to date" in capsys.readouterr().out


def test_worker_refuses_to_run_on_an_unmigrated_database(engine, monkeypatch, capsys):
    monkeypatch.setattr(cli, "engine", engine)
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    assert cli.main(["worker", "--once"]) == 1
    assert "db upgrade" in capsys.readouterr().err
    assert tables(engine) == set()  # and it didn't touch the schema


def test_worker_runs_on_a_migrated_database(engine, monkeypatch, capsys):
    upgrade(engine)
    monkeypatch.setattr(cli, "engine", engine)
    monkeypatch.setattr(cli, "get_session", sessionmaker(bind=engine))
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    assert cli.main(["worker", "--once"]) == 0
    assert "Ran 0 job(s)" in capsys.readouterr().out


# --- the alembic command line --------------------------------------------------

def run_alembic(tmp_path, *args):
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=ROOT,
        env={**__import__("os").environ, "DATABASE_URL": f"sqlite:///{tmp_path / 'cli.db'}"},
        capture_output=True,
        text=True,
    )


def test_alembic_command_line_upgrades_and_reports_no_drift(tmp_path):
    up = run_alembic(tmp_path, "upgrade", "head")
    assert up.returncode == 0, up.stderr
    cur = run_alembic(tmp_path, "current")
    assert head_revision() in cur.stderr + cur.stdout
    check = run_alembic(tmp_path, "check")  # fails if the models and migrations disagree
    assert check.returncode == 0, check.stderr + check.stdout


def test_the_organizations_migration_keeps_users_and_can_be_removed(engine):
    from alembic import command

    def columns():
        return {c["name"] for c in inspect(engine).get_columns("users")}

    upgrade(engine, "0010")
    assert "organizations" not in columns()
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO users (id, github_id, login) VALUES (1, 5, 'alice')"))
    upgrade(engine)
    with engine.connect() as conn:
        assert conn.execute(text("SELECT login, organizations FROM users")).one() == ("alice", None)
    config = migrate._config()
    with engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, "0010")
        assert conn.execute(text("SELECT login FROM users")).scalar() == "alice"
    assert "organizations" not in columns()
