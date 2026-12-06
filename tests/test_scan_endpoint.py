import logging
import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from api.main import _scan_roots_from_env, create_app
from core.api_keys import create_api_key
from db.models import Base


@pytest.fixture
def sf():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False)


@pytest.fixture
def key(sf):
    s = sf()
    _, k = create_api_key(s, "k")
    s.close()
    return k


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "repos"
    r.mkdir()
    return r


def make_client(sf, key, roots, scan_function=None):
    app = create_app(sf, lambda: None, scan_roots=roots, scan_function=scan_function)
    return TestClient(app, headers={"X-API-Key": key}, raise_server_exceptions=False)


class Recorder:
    def __init__(self, result=3):
        self.paths, self.result = [], result

    def __call__(self, path):
        self.paths.append(path)
        return self.result


def post(c, path):
    return c.post("/scan", json={"repo_path": str(path)})


# --- access --------------------------------------------------------------------

def test_scan_needs_an_api_key(sf, root):
    with TestClient(create_app(sf, lambda: None, scan_roots=[root])) as c:
        assert c.post("/scan", json={"repo_path": str(root)}).status_code == 401


def test_scanning_is_disabled_when_no_roots_are_configured(sf, key, root):
    rec = Recorder()
    with make_client(sf, key, [], rec) as c:
        r = post(c, root)
    assert r.status_code == 403 and "SCAN_ROOTS" in r.json()["detail"]
    assert rec.paths == []


def test_disabled_by_default_when_the_env_var_is_unset(sf, key, root, monkeypatch):
    monkeypatch.delenv("SCAN_ROOTS", raising=False)
    rec = Recorder()
    with TestClient(create_app(sf, lambda: None, scan_function=rec), headers={"X-API-Key": key}) as c:
        assert post(c, root).status_code == 403
    assert rec.paths == []


# --- the scan itself -------------------------------------------------------------

def test_returns_the_number_of_files_processed(sf, key, root):
    repo = root / "proj"
    (repo / "pkg").mkdir(parents=True)
    (repo / "a.py").write_text("x = 1\n")
    (repo / "pkg" / "b.js").write_text("let y;\n")
    (repo / "notes.txt").write_text("not code")  # unsupported type
    (repo / "node_modules").mkdir()
    (repo / "node_modules" / "skip.js").write_text("//")  # excluded directory
    with make_client(sf, key, [root]) as c:
        r = post(c, repo)
    assert r.status_code == 200
    assert r.json() == {"repo_path": str(repo.resolve()), "files_processed": 2}


def test_an_empty_directory_has_zero_files(sf, key, root):
    (root / "empty").mkdir()
    with make_client(sf, key, [root]) as c:
        assert post(c, root / "empty").json()["files_processed"] == 0


def test_the_scan_function_gets_the_resolved_path_and_its_count_is_returned(sf, key, root):
    (root / "p").mkdir()
    rec = Recorder(result=42)
    with make_client(sf, key, [root], rec) as c:
        r = post(c, root / "p")
    assert r.json()["files_processed"] == 42
    assert rec.paths == [str((root / "p").resolve())]


def test_the_root_itself_can_be_scanned(sf, key, root):
    rec = Recorder()
    with make_client(sf, key, [root], rec) as c:
        assert post(c, root).status_code == 200


def test_scanning_stores_nothing(sf, key, root):
    from db.models import CodeFile

    (root / "p").mkdir()
    (root / "p" / "a.py").write_text("x")
    with make_client(sf, key, [root]) as c:
        post(c, root / "p")
    assert sf().query(CodeFile).count() == 0


# --- paths outside the allowed roots ------------------------------------------------

def test_a_path_outside_the_roots_is_forbidden(sf, key, root, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    rec = Recorder()
    with make_client(sf, key, [root], rec) as c:
        r = post(c, outside)
    assert r.status_code == 403
    assert str(outside) not in r.text  # the error doesn't echo the path back
    assert rec.paths == []


def test_dot_dot_cannot_escape_the_root(sf, key, root, tmp_path):
    (tmp_path / "secret").mkdir()
    rec = Recorder()
    with make_client(sf, key, [root], rec) as c:
        assert post(c, f"{root}/../secret").status_code == 403
        assert post(c, f"{root}/x/../../secret").status_code == 403
    assert rec.paths == []


def test_a_symlink_cannot_escape_the_root(sf, key, root, tmp_path):
    target = tmp_path / "secret"
    target.mkdir()
    (root / "link").symlink_to(target)
    rec = Recorder()
    with make_client(sf, key, [root], rec) as c:
        assert post(c, root / "link").status_code == 403
    assert rec.paths == []


def test_a_sibling_whose_name_starts_with_the_root_name_is_forbidden(sf, key, root):
    sibling = root.parent / "repos-evil"
    sibling.mkdir()
    rec = Recorder()
    with make_client(sf, key, [root], rec) as c:
        assert post(c, sibling).status_code == 403
    assert rec.paths == []


def test_home_shortcut_is_resolved_before_checking(sf, key, root):
    rec = Recorder()
    with make_client(sf, key, [root], rec) as c:
        assert post(c, "~").status_code == 403
    assert rec.paths == []


def test_existence_outside_the_roots_cannot_be_probed(sf, key, root, tmp_path):
    (tmp_path / "real").mkdir()
    with make_client(sf, key, [root]) as c:
        real, missing = post(c, tmp_path / "real"), post(c, tmp_path / "nope")
    assert real.status_code == missing.status_code == 403
    assert real.json() == missing.json()


def test_several_roots(sf, key, tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir(), b.mkdir()
    with make_client(sf, key, [a, b], Recorder()) as c:
        assert post(c, a).status_code == 200
        assert post(c, b).status_code == 200
        assert post(c, tmp_path).status_code == 403


# --- other bad input -----------------------------------------------------------------

def test_missing_directory_inside_a_root_is_404(sf, key, root):
    with make_client(sf, key, [root], Recorder()) as c:
        assert post(c, root / "nope").status_code == 404


def test_a_file_is_not_a_directory(sf, key, root):
    f = root / "a.py"
    f.write_text("x")
    with make_client(sf, key, [root], Recorder()) as c:
        r = post(c, f)
    assert r.status_code == 400 and "directory" in r.json()["detail"]


@pytest.mark.parametrize("body", [{}, {"repo_path": ""}, {"repo_path": "   "},
                                  {"repo_path": "a\x00b"}, {"repo_path": "x" * 5000}, {"repo_path": 5}])
def test_invalid_bodies_are_422(sf, key, root, body):
    with make_client(sf, key, [root], Recorder()) as c:
        assert c.post("/scan", json=body).status_code == 422


# --- failures become 500 ---------------------------------------------------------------

def test_an_unexpected_error_becomes_a_500_that_does_not_leak_details(sf, key, root, caplog):
    def boom(path):
        raise RuntimeError("secret internal detail /etc/shadow")

    with caplog.at_level(logging.ERROR):
        with make_client(sf, key, [root], boom) as c:
            r = post(c, root)
    assert r.status_code == 500
    assert r.json() == {"detail": "Scan failed"}
    assert "secret internal detail" not in r.text
    assert "secret internal detail" in caplog.text  # but it is in the server log


def test_an_os_error_during_the_scan_is_also_a_500(sf, key, root):
    def denied(path):
        raise PermissionError("denied")

    with make_client(sf, key, [root], denied) as c:
        assert post(c, root).status_code == 500


# --- SCAN_ROOTS parsing ------------------------------------------------------------------

def test_scan_roots_env_is_split_like_path_and_ignores_blanks(tmp_path, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir(), b.mkdir()
    monkeypatch.setenv("SCAN_ROOTS", os.pathsep.join([str(a), "", f" {b} ", "  "]))
    assert _scan_roots_from_env() == [a.resolve(), b.resolve()]


def test_empty_scan_roots_env_means_disabled(monkeypatch):
    monkeypatch.setenv("SCAN_ROOTS", "")
    assert _scan_roots_from_env() == []


@pytest.mark.parametrize("bad", ["repos", ".", "../x", "a b/c"])
def test_relative_scan_roots_are_rejected_at_startup(sf, bad, monkeypatch):
    with pytest.raises(ValueError, match="absolute"):
        create_app(sf, lambda: None, scan_roots=[bad])
    monkeypatch.setenv("SCAN_ROOTS", bad)
    with pytest.raises(ValueError, match="absolute"):
        _scan_roots_from_env()
