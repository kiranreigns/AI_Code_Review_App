import pytest

from core.import_resolver import ImportGraph, extract_imports, outline, resolve_import


def test_python_imports_extracted():
    code = "import os\nimport a.b\nfrom pkg import mod, Thing\nfrom . import sib\nfrom ..up import x\n"
    specs = extract_imports("Python", code)
    for expected in ["os", "a.b", "pkg", "pkg.mod", ".sib", "..up", "..up.x"]:
        assert expected in specs


def test_python_syntax_error_gives_no_imports():
    assert extract_imports("Python", "def broken(:\n") == []


def test_js_imports_extracted():
    code = """
import a from './a';
import { b } from "../b";
import './side';
export { c } from './c';
const d = require('./d');
import react from 'react';
"""
    assert set(extract_imports("TypeScript", code)) == {"./a", "../b", "./side", "./c", "./d", "react"}


def test_java_imports_extracted():
    code = "import a.b.C;\nimport static x.y.Z.helper;\nimport w.*;\n"
    assert extract_imports("Java", code) == ["a.b.C", "x.y.Z"]


def test_unknown_language_and_empty_content():
    assert extract_imports("Unknown", "import x") == []
    assert extract_imports("Python", "") == []


KNOWN = {"core/scanner.py", "core/__init__.py", "db/models.py", "app/main.py", "app/util.py",
         "web/a.ts", "web/lib/index.js", "src/com/acme/Foo.java"}


@pytest.mark.parametrize("lang,spec,from_path,expected", [
    ("Python", "core.scanner", "cli.py", "core/scanner.py"),
    ("Python", "core", "cli.py", "core/__init__.py"),
    ("Python", "db.models", "core/scanner.py", "db/models.py"),
    ("Python", "util", "app/main.py", "app/util.py"),          # sibling import
    ("Python", ".util", "app/main.py", "app/util.py"),         # relative
    ("Python", "..db.models", "core/scanner.py", "db/models.py"),
    ("Python", "os", "cli.py", None),                          # stdlib
    ("Python", "core.scanner", "core/scanner.py", None),       # never itself
    ("TypeScript", "./a", "web/b.ts", "web/a.ts"),
    ("JavaScript", "./lib", "web/b.js", "web/lib/index.js"),
    ("JavaScript", "react", "web/b.js", None),                 # package
    ("Java", "com.acme.Foo", "src/Bar.java", "src/com/acme/Foo.java"),
    ("Java", "other.Missing", "src/Bar.java", None),
    ("Go", "x", "a.go", None),
])
def test_resolve_import(lang, spec, from_path, expected):
    assert resolve_import(lang, spec, from_path, KNOWN) == expected


def test_import_graph_both_directions():
    files = {
        "a.py": ("Python", "import b\nimport c\nimport os"),
        "b.py": ("Python", "import c"),
        "c.py": ("Python", ""),
    }
    g = ImportGraph(files)
    assert g.imports_of("a.py") == ["b.py", "c.py"]
    assert g.importers_of("c.py") == ["a.py", "b.py"]
    assert g.imports_of("c.py") == [] and g.importers_of("a.py") == []
    assert g.imports_of("missing.py") == []


def test_import_graph_ignores_duplicate_imports():
    g = ImportGraph({"a.py": ("Python", "import b\nimport b\nfrom b import x"), "b.py": ("Python", "")})
    assert g.imports_of("a.py") == ["b.py"] and g.importers_of("b.py") == ["a.py"]


def test_python_outline():
    code = "def f(a, b=1): pass\nasync def g(): pass\nclass C:\n    def m(self): pass\nx = 1\n"
    assert outline("Python", code) == ["def f(a, b=1)", "async def g()", "class C"]


def test_js_outline():
    code = "export function foo() {}\nexport default class Bar {}\nexport const baz = 1\nfunction hidden() {}\n"
    assert outline("JavaScript", code) == ["export function foo", "export class Bar", "export const baz"]


def test_outline_limit_and_empty():
    code = "\n".join(f"def f{i}(): pass" for i in range(20))
    assert len(outline("Python", code, max_items=3)) == 3
    assert outline("Python", "") == [] and outline("Python", "def broken(:") == []
