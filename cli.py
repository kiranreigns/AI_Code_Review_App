"""Command line interface.

    python main.py scan [PATH] [--max-commits N] [--reset]
    python main.py review COMMIT [--format markdown] [--output FILE]
    python main.py review --last N [--workers N] [--max-files N]

Reviews are stored, so repeating a review of unchanged input makes no API
call. Use --refresh to regenerate.
"""

import argparse
import logging
import os
import sys
from collections import Counter

from git.exc import InvalidGitRepositoryError, NoSuchPathError

from core.db_population import populate_database
from core.review_engine import (
    CommitNotFoundError,
    ReviewEngine,
    format_review,
    format_review_markdown,
)
from db.database import get_session, init_db, reset_db
from db.models import CodeFile, Commit, FileCommit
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="code-review", description="AI code review assistant")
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
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
