"""Build extra context for the AI reviewer.

A bare diff shows what changed but not why or where. For each changed file this
adds:
  - file info and diff stats
  - recent history of the file (earlier commit messages)
  - related files: what it imports, what imports it, what else changed in this
    commit, and what has often changed together with it
  - a short API outline of the files it imports
  - the code around each hunk (only lines the diff doesn't already show)

Sections are listed here in priority order. When the context exceeds its budget
the lowest-priority sections are cut first.

Surrounding code comes from the stored copy of the file, which is its *current*
content, not its content at the time of the commit. It is therefore only
included when the commit is the file's latest stored change, otherwise the
line numbers could point at the wrong code.
"""

from typing import Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from core.diff_parser import FileDiff
from core.import_resolver import ImportGraph, outline
from db.models import CodeFile, Commit, FileCommit

TRUNCATED = "... [context truncated]"
MIN_USEFUL_CHARS = 200  # don't bother adding a section that would be shorter


class ContextGenerator:
    def __init__(
        self,
        session: Session,
        max_chars: int = 4000,
        history_limit: int = 5,
        code_padding: int = 10,
        related_limit: int = 5,
    ):
        """
        Args:
            session: SQLAlchemy session.
            max_chars: Budget for the whole context. Lower-priority sections are
                cut first (surrounding code, then history).
            history_limit: How many earlier commits of the file to list.
            code_padding: Lines of surrounding code before and after each hunk.
            related_limit: Max files listed per kind of relation (0 turns related
                files off).
        """
        if max_chars <= 0 or history_limit < 0 or code_padding < 0 or related_limit < 0:
            raise ValueError(
                "max_chars must be > 0; history_limit, code_padding and "
                "related_limit must be >= 0"
            )
        self.session = session
        self.related_limit = related_limit
        self._graph: Optional[ImportGraph] = None
        self.max_chars = max_chars
        self.history_limit = history_limit
        self.code_padding = code_padding

    def generate(self, file_commit: FileCommit, file_diff: FileDiff) -> str:
        """Return the context text for one changed file ('' if there is none)."""
        sections = [
            self._file_info(file_commit, file_diff),
            self._history(file_commit),
            self._related_files(file_commit),
            self._imported_api(file_commit),
            self._surrounding_code(file_commit, file_diff),
        ]
        return self._fit([s for s in sections if s])

    # --- sections -------------------------------------------------------

    def _file_info(self, fc: FileCommit, file_diff: FileDiff) -> str:
        f = fc.file
        content = f.content or ""
        if not content.strip():
            size = "currently empty (newly created, or all content removed)"
        else:
            size = f"{len(content.splitlines())} lines"
        return (
            f"File info: {f.language or 'Unknown'}, {size}. "
            f"This change: {len(file_diff.hunks)} hunk(s), "
            f"+{file_diff.additions} -{file_diff.deletions}."
        )

    def _history(self, fc: FileCommit) -> str:
        if self.history_limit == 0:
            return ""
        query = (
            self.session.query(Commit)
            .join(FileCommit, FileCommit.commit_id == Commit.id)
            .filter(FileCommit.file_id == fc.file_id, Commit.id != fc.commit_id)
        )
        if fc.commit.date is not None:
            query = query.filter(Commit.date < fc.commit.date)
        commits = query.order_by(Commit.date.desc()).limit(self.history_limit).all()
        if not commits:
            return ""
        lines = ["Recent history of this file (newest first):"]
        for c in commits:
            subject = (c.message or "").splitlines()[0] if c.message else ""
            when = c.date.strftime("%Y-%m-%d") if c.date else "unknown date"
            lines.append(f"- {when} {c.hash[:7]}: {subject}")
        return "\n".join(lines)

    def _related_files(self, fc: FileCommit) -> str:
        if self.related_limit == 0:
            return ""
        path = self._norm(fc.file.file_path)
        graph = self._import_graph()
        n = self.related_limit
        lines = []
        if graph.imports_of(path):
            lines.append("- Imports: " + _join(graph.imports_of(path), n))
        if graph.importers_of(path):
            lines.append("- Imported by: " + _join(graph.importers_of(path), n))
        same_commit = self._same_commit_files(fc)
        if same_commit:
            lines.append("- Also changed in this commit: " + _join(same_commit, n))
        together = self._changed_together(fc)
        if together:
            lines.append("- Often changed together with: " + _join(together, n))
        return "Related files:\n" + "\n".join(lines) if lines else ""

    def _imported_api(self, fc: FileCommit) -> str:
        """Outline of what the files imported by this file expose."""
        if self.related_limit == 0:
            return ""
        graph = self._import_graph()
        content_by_path = {self._norm(f.file_path): f for f in self._all_files()}
        lines = []
        for target in graph.imports_of(self._norm(fc.file.file_path))[: self.related_limit]:
            f = content_by_path[target]
            items = outline(f.language, f.content or "")
            if items:
                lines.append(f"- {target}: " + "; ".join(items))
        return "API of imported files:\n" + "\n".join(lines) if lines else ""

    def _surrounding_code(self, fc: FileCommit, file_diff: FileDiff) -> str:
        if not self._is_latest_change(fc) or not (fc.file.content or "").strip():
            return ""
        code = fc.file.content.splitlines()

        # The diff already shows each hunk's own lines (changes plus a few
        # context lines), so only the padding around the hunks is new
        # information. Showing the hunk again would just spend the budget.
        covered: set[int] = set()
        wanted: set[int] = set()
        for h in file_diff.hunks:
            if h.new_count > 0:
                start, end = h.new_start, h.new_start + h.new_count - 1
            elif h.new_start > 0:
                # Pure deletion: new_start is the line just before the removed
                # code, so the hunk has no lines of its own in the new file.
                start, end = h.new_start + 1, h.new_start
            else:
                continue  # the whole file was removed
            covered.update(range(start, end + 1))
            wanted.update(range(start - self.code_padding, start))
            wanted.update(range(end + 1, end + 1 + self.code_padding))

        shown = sorted(n for n in wanted if 1 <= n <= len(code) and n not in covered)
        windows = self._group_consecutive(shown)
        if not windows:
            return ""
        out = ["Surrounding code in the current version of the file "
               "(only lines the diff does not already show):"]
        for start, end in windows:
            out.append(f"--- lines {start}-{end} ---")
            out.extend(f"{n:>4} | {code[n - 1]}" for n in range(start, end + 1))
        return "\n".join(out)

    # --- helpers --------------------------------------------------------

    def _all_files(self) -> list[CodeFile]:
        return self.session.query(CodeFile).all()

    def _import_graph(self) -> ImportGraph:
        if self._graph is None:  # built once, then reused for every file
            self._graph = ImportGraph(
                {self._norm(f.file_path): (f.language, f.content or "") for f in self._all_files()}
            )
        return self._graph

    @staticmethod
    def _norm(path: str) -> str:
        return path.replace("\\", "/")

    def _same_commit_files(self, fc: FileCommit) -> list[str]:
        rows = (
            self.session.query(CodeFile.file_path)
            .join(FileCommit, FileCommit.file_id == CodeFile.id)
            .filter(FileCommit.commit_id == fc.commit_id, FileCommit.file_id != fc.file_id)
            .order_by(CodeFile.file_path)
            .all()
        )
        return [self._norm(p) for (p,) in rows]

    def _changed_together(self, fc: FileCommit) -> list[str]:
        """Files most often changed in the same earlier commits as this file."""
        mine = self.session.query(FileCommit.commit_id).filter(
            FileCommit.file_id == fc.file_id, FileCommit.commit_id != fc.commit_id
        )
        if fc.commit.date is not None:
            mine = mine.join(Commit, FileCommit.commit_id == Commit.id).filter(
                Commit.date < fc.commit.date
            )
        shared = func.count(FileCommit.commit_id)
        rows = (
            self.session.query(CodeFile.file_path, shared)
            .join(FileCommit, FileCommit.file_id == CodeFile.id)
            .filter(FileCommit.commit_id.in_(mine.scalar_subquery()), FileCommit.file_id != fc.file_id)
            .group_by(CodeFile.file_path)
            .order_by(shared.desc(), CodeFile.file_path)
            .limit(self.related_limit)
            .all()
        )
        return [f"{self._norm(p)} ({n}x)" for p, n in rows]

    def _is_latest_change(self, fc: FileCommit) -> bool:
        """True if no later stored commit touched this file (and dates are known)."""
        if fc.commit.date is None:
            return False
        later = (
            self.session.query(FileCommit.id)
            .join(Commit, FileCommit.commit_id == Commit.id)
            .filter(FileCommit.file_id == fc.file_id, Commit.date > fc.commit.date)
            .first()
        )
        return later is None

    @staticmethod
    def _group_consecutive(numbers: list[int]) -> list[tuple[int, int]]:
        """Turn sorted line numbers into (first, last) runs of consecutive lines."""
        runs: list[list[int]] = []
        for n in numbers:
            if runs and n == runs[-1][1] + 1:
                runs[-1][1] = n
            else:
                runs.append([n, n])
        return [(first, last) for first, last in runs]

    def _fit(self, sections: list[str]) -> str:
        """Join sections in priority order, cutting whatever exceeds the budget."""
        parts: list[str] = []
        used = 0
        for section in sections:
            sep = 2 if parts else 0  # blank line between sections
            remaining = self.max_chars - used - sep
            if len(section) <= remaining:
                parts.append(section)
                used += sep + len(section)
            elif remaining >= MIN_USEFUL_CHARS:
                cut = max(remaining - len(TRUNCATED) - 1, 0)
                parts.append(section[:cut].rstrip() + "\n" + TRUNCATED)
                break
            else:
                break
        return "\n\n".join(parts)


def _join(items: list[str], limit: int) -> str:
    shown = ", ".join(items[:limit])
    return shown + f" (+{len(items) - limit} more)" if len(items) > limit else shown
