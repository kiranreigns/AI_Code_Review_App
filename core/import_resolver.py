"""Find which stored files a source file imports, and the reverse.

Supports Python, JavaScript/TypeScript (relative imports only) and Java. Only
imports that resolve to a file in the given set of known paths are reported, so
third-party and standard-library imports are ignored. This is a heuristic, not
a full module resolver.
"""

import ast
import posixpath
import re
from typing import Iterable, Optional

JS_IMPORT_PATTERNS = [
    re.compile(r"""import\s+(?:[^'"]*?\s+from\s+)?['"]([^'"]+)['"]"""),
    re.compile(r"""export\s+[^'"]*?\s+from\s+['"]([^'"]+)['"]"""),
    re.compile(r"""require\(\s*['"]([^'"]+)['"]\s*\)"""),
]
JAVA_IMPORT = re.compile(r"^\s*import\s+(static\s+)?([\w.]+)\s*;", re.MULTILINE)
JS_EXPORT = re.compile(
    r"^export\s+(?:default\s+)?(?:async\s+)?(function\*?|class|const|let|var)\s+(\w+)",
    re.MULTILINE,
)

JS_LANGUAGES = {"JavaScript", "TypeScript"}
MAX_SIGNATURE_CHARS = 100


def extract_imports(language: Optional[str], content: str) -> list[str]:
    """Return the raw import specifiers found in a file (unresolved)."""
    if not content:
        return []
    if language == "Python":
        return _python_imports(content)
    if language in JS_LANGUAGES:
        return [m for pattern in JS_IMPORT_PATTERNS for m in pattern.findall(content)]
    if language == "Java":
        return [
            _java_class(match.group(2), bool(match.group(1)))
            for match in JAVA_IMPORT.finditer(content)
        ]
    return []


def resolve_import(
    language: Optional[str], spec: str, from_path: str, known_paths: set[str]
) -> Optional[str]:
    """Map an import specifier to a known file path, or None if it isn't one."""
    if language == "Python":
        candidates = _python_candidates(spec, from_path)
    elif language in JS_LANGUAGES:
        if not spec.startswith("."):
            return None  # package import, not a file in this repo
        base = posixpath.normpath(posixpath.join(posixpath.dirname(from_path), spec))
        candidates = [base, f"{base}.ts", f"{base}.js", f"{base}/index.ts", f"{base}/index.js"]
    elif language == "Java":
        suffix = spec.replace(".", "/") + ".java"
        return next((p for p in sorted(known_paths) if p == suffix or p.endswith("/" + suffix)), None)
    else:
        return None
    return next((c for c in candidates if c in known_paths and c != from_path), None)


class ImportGraph:
    """Import relationships between stored files."""

    def __init__(self, files: dict[str, tuple[Optional[str], str]]):
        """files maps path -> (language, content). Paths must use '/' separators."""
        known = set(files)
        self.imports: dict[str, list[str]] = {}
        self.imported_by: dict[str, list[str]] = {path: [] for path in files}
        for path, (language, content) in files.items():
            resolved: list[str] = []
            for spec in extract_imports(language, content):
                target = resolve_import(language, spec, path, known)
                if target and target not in resolved:
                    resolved.append(target)
            self.imports[path] = resolved
            for target in resolved:
                self.imported_by[target].append(path)
        for dependents in self.imported_by.values():
            dependents.sort()

    def imports_of(self, path: str) -> list[str]:
        return self.imports.get(path, [])

    def importers_of(self, path: str) -> list[str]:
        return self.imported_by.get(path, [])


def outline(language: Optional[str], content: str, max_items: int = 8) -> list[str]:
    """Short public-API outline of a file: its top-level functions and classes."""
    if not content:
        return []
    items: list[str] = []
    if language == "Python":
        try:
            tree = ast.parse(content)
        except (SyntaxError, ValueError):
            return []
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
                items.append(_clip(f"{prefix} {node.name}({ast.unparse(node.args)})"))
            elif isinstance(node, ast.ClassDef):
                items.append(f"class {node.name}")
    elif language in JS_LANGUAGES:
        items = [f"export {kind} {name}" for kind, name in JS_EXPORT.findall(content)]
    return items[:max_items]


# --- helpers ------------------------------------------------------------

def _python_imports(content: str) -> list[str]:
    try:
        tree = ast.parse(content)
    except (SyntaxError, ValueError):
        return []
    specs: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            specs.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = "." * node.level + (node.module or "")
            specs.append(base)
            for alias in node.names:  # "from pkg import mod" may import a module
                specs.append(base + alias.name if base.endswith(".") else f"{base}.{alias.name}")
    return specs


def _python_candidates(spec: str, from_path: str) -> list[str]:
    from_dir = posixpath.dirname(from_path)
    if spec.startswith("."):
        level = len(spec) - len(spec.lstrip("."))
        base_dir = from_dir
        for _ in range(level - 1):
            base_dir = posixpath.dirname(base_dir)
        parts = [p for p in spec[level:].split(".") if p]
        roots = [base_dir]
    else:
        parts = spec.split(".")
        roots = [""] if not from_dir else ["", from_dir]  # repo root, then sibling files
    candidates = []
    for root in roots:
        joined = posixpath.normpath(posixpath.join(root, *parts)) if parts else root
        if not parts:
            candidates.append(posixpath.join(joined, "__init__.py"))
        else:
            candidates += [f"{joined}.py", f"{joined}/__init__.py"]
    return candidates


def _java_class(name: str, is_static: bool) -> str:
    # "import static a.b.C.method" -> the class is a.b.C
    return name.rsplit(".", 1)[0] if is_static and "." in name else name


def _clip(text: str) -> str:
    return text if len(text) <= MAX_SIGNATURE_CHARS else text[: MAX_SIGNATURE_CHARS - 3] + "..."
