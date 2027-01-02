"""Command line interface.

    python main.py scan [PATH] [--max-commits N] [--reset]
    python main.py review COMMIT [--format markdown] [--output FILE]
    python main.py review --last N [--workers N] [--max-files N]
    python main.py api-key create NAME | list | revoke ID
    python main.py worker [--once] [--poll-interval S]
    python main.py db upgrade | current
    python main.py github check | installations | link INSTALLATION_ID KEY_ID

Reviews are stored, so repeating a review of unchanged input makes no API
call. Use --refresh to regenerate.
"""

import argparse
import logging
import os
import signal
import sys
from collections import Counter

from git.exc import InvalidGitRepositoryError, NoSuchPathError

from core.api_keys import create_api_key, revoke_api_key
from core.db_population import populate_database
from core.review_engine import (
    CommitNotFoundError,
    ReviewEngine,
    format_review,
    format_review_markdown,
)
from db import migrate
from db.database import engine, get_session, init_db, reset_db
from core.worker import Worker
from db.models import ApiKey, CodeFile, Commit, FileCommit
from services.llm_client import LLMClient, LLMError


def cmd_scan(args) -> int:
    path = args.path
    if not os.path.isdir(path):
        print(f"Error: not a directory: {path}", file=sys.stderr)
        return 1

    if args.reset:
        reset_db()
    else:
        init_db()

    session = get_session()
    try:
        try:
            populate_database(path, session, max_commits=args.max_commits)
        except (InvalidGitRepositoryError, NoSuchPathError):
            print(f"Error: not a git repository: {path}", file=sys.stderr)
            return 1

        languages = Counter(lang or "Unknown" for (lang,) in session.query(CodeFile.language))
        print("\nStored in database:")
        print(f"  Files:      {session.query(CodeFile).count()}")
        print(f"  Commits:    {session.query(Commit).count()}")
        print(f"  File diffs: {session.query(FileCommit).count()}")
        if languages:
            print("  Languages:  " + ", ".join(f"{k} ({v})" for k, v in languages.most_common()))
    finally:
        session.close()
    return 0


def cmd_review(args) -> int:
    if args.commit and args.last:
        print("Error: give a commit or --last, not both.", file=sys.stderr)
        return 2
    if not args.commit and not args.last:
        print("Error: give a commit hash or --last N.", file=sys.stderr)
        return 2
    if args.last is not None and args.last < 1:
        print("Error: --last must be at least 1.", file=sys.stderr)
        return 2
    if args.workers < 1:
        print("Error: --workers must be at least 1.", file=sys.stderr)
        return 2
    if args.max_files is not None and args.max_files < 1:
        print("Error: --max-files must be at least 1.", file=sys.stderr)
        return 2
    if not os.getenv("OPENAI_API_KEY"):
        print("Error: OPENAI_API_KEY is not set (add it to .env).", file=sys.stderr)
        return 1

    def show_progress(done, total, file_review):
        status = "ok" if file_review.review else "failed"
        print(f"[{done}/{total}] {file_review.file_path}: {status}", file=sys.stderr)

    init_db()
    session = get_session()
    try:
        engine = ReviewEngine(
            session,
            LLMClient(),
            refresh=args.refresh,
            max_workers=args.workers,
            max_files=args.max_files,
            progress=show_progress,
        )
        if args.last:
            hashes = engine.latest_commit_hashes(args.last)
            if not hashes:
                print("Error: no commits stored. Run `scan` first.", file=sys.stderr)
                return 1
        else:
            hashes = [args.commit]

        render = format_review_markdown if args.format == "markdown" else format_review
        sections = [render(r) for r in engine.review_commits(hashes)]
        stats = engine.stats
    except (CommitNotFoundError, LLMError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    finally:
        session.close()

    output = "\n\n---\n\n".join(sections)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(output + "\n")
        print(f"Wrote review to {args.output}", file=sys.stderr)
    else:
        print(output)

    print(
        f"Done: {stats.reviewed} reviewed, {stats.cached} stored, "
        f"{stats.skipped} skipped, {stats.failed} failed.",
        file=sys.stderr,
    )
    if stats.aborted_reason:
        print(f"Run stopped early: {stats.aborted_reason}.", file=sys.stderr)
    return 1 if stats.failed or stats.aborted_reason else 0


def cmd_api_key(args) -> int:
    init_db()
    session = get_session()
    try:
        if args.action == "create":
            try:
                row, key = create_api_key(session, args.name)
            except ValueError as e:
                print(f"Error: {e}", file=sys.stderr)
                return 2
            print(f"Created API key {row.id} ({row.name}).")
            print("Copy it now. It is stored only as a hash and can't be shown again:\n")
            print(f"  {key}\n")
            print("Send it in the X-API-Key header.")
        elif args.action == "list":
            rows = session.query(ApiKey).order_by(ApiKey.id).all()
            if not rows:
                print("No API keys. Create one with: python main.py api-key create NAME")
            for r in rows:
                state = "revoked" if r.revoked_at else "active"
                used = r.last_used_at.strftime("%Y-%m-%d %H:%M") if r.last_used_at else "never"
                print(f"{r.id:>4}  {state:<8} {r.prefix}...  {r.name}  (last used: {used})")
        else:  # revoke
            if revoke_api_key(session, args.key_id):
                print(f"Revoked API key {args.key_id}.")
            else:
                print(f"Error: no active API key with id {args.key_id}", file=sys.stderr)
                return 1
    finally:
        session.close()
    return 0


def cmd_worker(args) -> int:
    if not os.getenv("OPENAI_API_KEY"):
        # A worker without a key would take jobs off the queue only to fail them.
        print("Error: OPENAI_API_KEY is not set (put it in .env).", file=sys.stderr)
        return 1
    from services.review_generator import get_default_client

    try:
        migrate.require_current(engine)  # workers never change the schema themselves
    except migrate.SchemaOutOfDate as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    from core.chat import build_chat_handler
    from core.github_pipeline import build_github_hooks_from_env

    try:
        preparer, publisher = build_github_hooks_from_env()
    except ValueError as e:  # the GitHub App settings are incomplete or the key is unusable
        print(f"Error: {e}", file=sys.stderr)
        return 2
    if preparer.app is None and preparer.client is None:
        print("Note: neither a GitHub App (GITHUB_APP_ID) nor GITHUB_TOKEN is set, "
              "so reviews triggered by GitHub webhooks will fail.", file=sys.stderr)
    try:
        worker = Worker(
            get_session, get_default_client,
            poll_interval=args.poll_interval, lease_seconds=args.lease_seconds,
            prepare=preparer, publish=publisher,
            chat=build_chat_handler(preparer.app, os.getenv("GITHUB_APP_SLUG"),
                                    int(os.getenv("MAX_ACTIVE_PER_KEY") or 10)),
        )
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2

    if args.once:
        print(f"Ran {worker.drain()} job(s).")
        return 0

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: worker.stop())  # finish the current job, then exit
    print(f"Worker {worker.worker_id} running. Press Ctrl+C to stop.", file=sys.stderr)
    worker.run_forever()
    return 0


def cmd_github(args) -> int:
    if args.action == "check":
        return _github_check()
    try:
        migrate.require_current(engine)
    except migrate.SchemaOutOfDate as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    from core.github_installations import get_installation, link_installation
    from db.models import GitHubInstallation

    session = get_session()
    try:
        if args.action == "installations":
            rows = session.query(GitHubInstallation).order_by(GitHubInstallation.id).all()
            if not rows:
                print("No installations yet. They appear when someone installs the GitHub App.")
            for row in rows:
                repos = sum(r.removed_at is None for r in row.repositories)
                key = f"key {row.api_key_id}" if row.api_key_id else "no key linked"
                print(f"{row.installation_id}  {row.account_login}  {row.status}  {repos} repo(s)  {key}")
            return 0

        installation = get_installation(session, args.installation_id)
        if installation is None:
            print(f"Error: no installation with id {args.installation_id} "
                  "(see: python main.py github installations)", file=sys.stderr)
            return 1
        key = session.get(ApiKey, args.key_id)
        if key is None or key.revoked_at is not None:
            print(f"Error: no active API key with id {args.key_id}", file=sys.stderr)
            return 1
        moved = link_installation(session, installation, key)
        session.commit()
        print(f"Key {key.id} ({key.name}) can now read reviews for {installation.account_login}. "
              f"{moved} existing review(s) were handed over.")
        return 0
    finally:
        session.close()


def _github_check() -> int:
    """Ask GitHub whether the App credentials in the environment work."""
    from services.github_app import build_app_from_env
    from services.github_client import GitHubError, GitHubTransientError

    try:
        app = build_app_from_env()
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2
    if app is None:
        print("Error: GITHUB_APP_ID is not set.", file=sys.stderr)
        return 2
    try:
        info = app.describe()
    except (GitHubError, GitHubTransientError) as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1
    print(f"OK: authenticated as GitHub App '{info.get('slug') or info.get('name')}' (id {info.get('id')}).")
    slug = info.get("slug")
    if slug and os.getenv("GITHUB_APP_SLUG", "").strip().lstrip("@").lower() != str(slug).lower():
        print(f"To let people talk to the bot in pull request comments, set GITHUB_APP_SLUG={slug}")
    return 0


def cmd_db(args) -> int:
    if args.action == "upgrade":
        migrate.upgrade(engine)
        print(f"Database is at revision {migrate.current_revision(engine)}.")
        return 0
    current, head = migrate.current_revision(engine), migrate.head_revision()
    print(f"Database revision: {current or 'none (never migrated)'}")
    print(f"Latest revision:   {head}")
    if current == head:
        print("Up to date.")
        return 0
    print("Needs an upgrade: python main.py db upgrade")
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="code-review", description="CodeHorse: AI code review assistant")
    parser.add_argument("-v", "--verbose", action="store_true", help="Show log messages")
    sub = parser.add_subparsers(dest="command", required=True)

    scan = sub.add_parser("scan", help="Scan a repository and store its files, commits and diffs")
    scan.add_argument("path", nargs="?", default=".", help="Repository path (default: .)")
    scan.add_argument("--max-commits", type=int, default=50, help="Recent commits to extract (default: 50)")
    scan.add_argument("--reset", action="store_true", help="Delete all stored data first")
    scan.set_defaults(func=cmd_scan)

    review = sub.add_parser("review", help="Review a stored commit with the LLM")
    review.add_argument("commit", nargs="?", help="Commit hash (full or unique prefix)")
    review.add_argument("--last", type=int, metavar="N", help="Review the N most recent stored commits")
    review.add_argument("--format", choices=["text", "markdown"], default="text")
    review.add_argument("--workers", type=int, default=4,
                        help="Parallel model calls (default: 4)")
    review.add_argument("--max-files", type=int, metavar="N",
                        help="Send at most N files to the model in this run (limits cost)")
    review.add_argument("--refresh", action="store_true",
                        help="Ignore stored reviews and call the model again")
    review.add_argument("-o", "--output", help="Write the review to this file")
    review.set_defaults(func=cmd_review)

    keys = sub.add_parser("api-key", help="Manage API keys for the HTTP API")
    key_sub = keys.add_subparsers(dest="action", required=True)
    create = key_sub.add_parser("create", help="Create a key (shown once)")
    create.add_argument("name", help="Who or what the key is for")
    key_sub.add_parser("list", help="List keys")
    revoke = key_sub.add_parser("revoke", help="Revoke a key")
    revoke.add_argument("key_id", type=int)
    keys.set_defaults(func=cmd_api_key)

    worker = sub.add_parser("worker", help="Run a queue worker that reviews submitted changesets")
    worker.add_argument("--once", action="store_true", help="Process queued jobs, then exit")
    worker.add_argument("--poll-interval", type=float, default=2.0, metavar="S",
                        help="Seconds between checks when idle (default: 2)")
    worker.add_argument("--lease-seconds", type=float, default=600, metavar="S",
                        help="How long a job stays claimed without a heartbeat (default: 600)")
    worker.set_defaults(func=cmd_worker)

    github = sub.add_parser("github", help="Check the GitHub App and manage its installations")
    github_sub = github.add_subparsers(dest="action", required=True)
    github_sub.add_parser("check", help="Check that the App's id and private key work")
    github_sub.add_parser("installations", help="List the accounts that installed the App")
    link = github_sub.add_parser("link", help="Let an API key read an installation's reviews")
    link.add_argument("installation_id", type=int, help="GitHub's installation id (see: github installations)")
    link.add_argument("key_id", type=int, help="API key id (see: api-key list)")
    github.set_defaults(func=cmd_github)

    db = sub.add_parser("db", help="Manage the database schema (migrations)")
    db_sub = db.add_subparsers(dest="action", required=True)
    db_sub.add_parser("upgrade", help="Apply all pending migrations")
    db_sub.add_parser("current", help="Show whether the schema is up to date")
    db.set_defaults(func=cmd_db)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
