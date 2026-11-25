from db.models import CodeFile, Commit, FileCommit


def store_code_files(files, session):
    """
    Store a list of code files in the database.

    Args:
        files: List of file objects with file_path, content, language, and last_updated attributes
        session: SQLAlchemy database session

    Returns:
        int: Number of files stored in the database
    """

    for file in files:
        existing = session.query(CodeFile).filter_by(file_path=file.file_path).first()
        if existing:
            existing.content = file.content
            existing.last_updated = file.last_updated
        else:
            db_file = CodeFile(
                file_path=file.file_path,
                content=file.content,
                language=file.language,
                last_updated=file.last_updated
            )
            session.add(db_file)
    session.commit()

    return len(files)


def store_file_commits(file_changes, session):
    """
    Store the per-file diffs of commits in the file_commits table.

    A change is stored only when both its file (in code_files) and its commit
    (in commits) are already in the database. Changes to files that aren't
    tracked, for example deleted, renamed or non-code files, are skipped.
    Existing (file, commit) pairs are left untouched, so this is safe to re-run.

    Args:
        file_changes: List of objects with file_path, commit_hash and diff_content
        session: SQLAlchemy database session

    Returns:
        dict: Counts of 'added', 'existing' and 'skipped' changes
    """
    file_ids = {f.file_path: f.id for f in session.query(CodeFile)}
    commit_ids = {c.hash: c.id for c in session.query(Commit)}
    seen = {(fc.file_id, fc.commit_id) for fc in session.query(FileCommit)}

    stats = {'added': 0, 'existing': 0, 'skipped': 0}
    for change in file_changes:
        file_id = file_ids.get(change.file_path)
        commit_id = commit_ids.get(change.commit_hash)
        if file_id is None or commit_id is None:
            stats['skipped'] += 1
        elif (file_id, commit_id) in seen:
            stats['existing'] += 1
        else:
            session.add(FileCommit(
                file_id=file_id, commit_id=commit_id, diff_text=change.diff_content
            ))
            seen.add((file_id, commit_id))
            stats['added'] += 1
    session.commit()
    return stats
