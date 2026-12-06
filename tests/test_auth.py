from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import cli
from api.main import create_app
from core.api_keys import (
    KEY_PREFIX,
    authenticate,
    create_api_key,
    hash_key,
    revoke_api_key,
)
from core.worker import Worker
from db.models import ApiKey, Base, Changeset

DIFF = "@@ -1,2 +1,3 @@\n a\n+b\n c\n"
BODY = {"files": [{"path": "a.py", "diff": DIFF}]}


class LLM:
    def review_diff(self, file_path, diff, commit_message=None, context=None):
        return "ok"


@pytest.fixture
def sf():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False)


def new_key(sf, name="k"):
    s = sf()
    row, key = create_api_key(s, name)
    key_id = row.id
    s.close()
    return key_id, key


@pytest.fixture
def app(sf):
    return create_app(sf, lambda: LLM(), embedded_worker=False)


@pytest.fixture
def anon(app):
    with TestClient(app) as c:
        yield c


def with_key(app, key):
    return TestClient(app, headers={"X-API-Key": key})


# --- the API rejects callers without a valid key -----------------------------

@pytest.mark.parametrize(
    "method, path",
    [("post", "/changesets"), ("get", "/changesets"), ("get", "/changesets/1")],
)
def test_protected_endpoints_need_a_key(anon, method, path):
    r = getattr(anon, method)(path, **({"json": BODY} if method == "post" else {}))
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "ApiKey"
    assert r.json()["detail"] == "Invalid or missing API key"


def test_wrong_key_is_rejected_with_the_same_message(anon):
    r = anon.get("/changesets", headers={"X-API-Key": "cra_not-a-real-key"})
    assert r.status_code == 401
    assert r.json()["detail"] == "Invalid or missing API key"


def test_empty_and_oversized_keys_are_rejected(anon):
    assert anon.get("/changesets", headers={"X-API-Key": ""}).status_code == 401
    assert anon.get("/changesets", headers={"X-API-Key": "x" * 5000}).status_code == 401


def test_a_valid_key_works(app, sf):
    _, key = new_key(sf)
    with with_key(app, key) as c:
        assert c.get("/changesets").status_code == 200
        assert c.post("/changesets", json=BODY).status_code == 202


def test_a_revoked_key_stops_working(app, sf):
    key_id, key = new_key(sf)
    with with_key(app, key) as c:
        assert c.get("/changesets").status_code == 200
        s = sf()
        assert revoke_api_key(s, key_id)
        s.close()
        assert c.get("/changesets").status_code == 401


def test_health_root_and_docs_stay_public(anon):
    assert anon.get("/health").status_code == 200
    assert anon.get("/").status_code == 200
    assert anon.get("/docs").status_code == 200


def test_validation_errors_still_need_a_key_first(anon):
    assert anon.post("/changesets", json={}).status_code == 401


# --- isolation between keys ---------------------------------------------------

def test_a_key_cannot_see_another_keys_changesets(app, sf):
    _, key_a = new_key(sf, "a")
    _, key_b = new_key(sf, "b")
    with with_key(app, key_a) as a, with_key(app, key_b) as b:
        cid = a.post("/changesets", json=BODY).json()["id"]
        Worker(sf, lambda: LLM()).drain()

        assert a.get(f"/changesets/{cid}").status_code == 200
        assert b.get(f"/changesets/{cid}").status_code == 404  # same as "doesn't exist"
        assert [c["id"] for c in a.get("/changesets").json()] == [cid]
        assert b.get("/changesets").json() == []


def test_the_limit_on_unfinished_changesets_is_per_key(sf):
    app = create_app(sf, lambda: LLM(), embedded_worker=False, max_active_per_key=1)
    _, key_a = new_key(sf, "a")
    _, key_b = new_key(sf, "b")
    with with_key(app, key_a) as a, with_key(app, key_b) as b:
        assert a.post("/changesets", json=BODY).status_code == 202
        assert a.post("/changesets", json=BODY).status_code == 429
        assert b.post("/changesets", json=BODY).status_code == 202


def test_changesets_without_an_owner_are_invisible(app, sf):
    s = sf()
    s.add(Changeset(status="completed"))  # as created before authentication existed
    s.commit()
    s.close()
    _, key = new_key(sf)
    with with_key(app, key) as c:
        assert c.get("/changesets").json() == []
        assert c.get("/changesets/1").status_code == 404


# --- key storage --------------------------------------------------------------

def test_only_a_hash_is_stored(sf):
    s = sf()
    row, key = create_api_key(s, "svc")
    assert key.startswith(KEY_PREFIX) and len(key) > 40
    stored = s.query(ApiKey).one()
    assert stored.key_hash == hash_key(key) != key
    assert key not in {stored.key_hash, stored.prefix, stored.name}
    assert key.startswith(stored.prefix) and len(stored.prefix) < len(key)


def test_keys_are_unique(sf):
    s = sf()
    assert create_api_key(s, "a")[1] != create_api_key(s, "a")[1]


@pytest.mark.parametrize("name", ["", "   ", None, "x" * 101])
def test_bad_key_names_are_rejected(sf, name):
    with pytest.raises(ValueError):
        create_api_key(sf(), name)


def test_authenticate_records_last_use_at_most_once_a_minute(sf):
    s = sf()
    _, key = create_api_key(s, "svc")
    assert authenticate(s, key).last_used_at is not None
    first = s.query(ApiKey).one().last_used_at
    authenticate(s, key)
    assert s.query(ApiKey).one().last_used_at == first  # throttled
    stale = datetime.now() - timedelta(minutes=5)
    s.query(ApiKey).update({"last_used_at": stale})
    s.commit()
    authenticate(s, key)
    assert s.query(ApiKey).one().last_used_at > stale + timedelta(minutes=4)


def test_revoking_twice_or_an_unknown_id_returns_false(sf):
    s = sf()
    row, _ = create_api_key(s, "svc")
    assert revoke_api_key(s, row.id) is True
    assert revoke_api_key(s, row.id) is False
    assert revoke_api_key(s, 999) is False


# --- CLI ----------------------------------------------------------------------

@pytest.fixture
def cli_db(sf, monkeypatch):
    monkeypatch.setattr(cli, "get_session", sf)
    monkeypatch.setattr(cli, "init_db", lambda: None)
    return sf


def test_cli_create_prints_the_key_once_and_it_works(cli_db, capsys):
    assert cli.main(["api-key", "create", "ci-bot"]) == 0
    out = capsys.readouterr().out
    key = next(w for w in out.split() if w.startswith(KEY_PREFIX))
    assert authenticate(cli_db(), key).name == "ci-bot"

    assert cli.main(["api-key", "list"]) == 0
    listing = capsys.readouterr().out
    assert "ci-bot" in listing and "active" in listing
    assert key not in listing  # the full key is never shown again


def test_cli_revoke(cli_db, capsys):
    cli.main(["api-key", "create", "bot"])
    capsys.readouterr()
    assert cli.main(["api-key", "revoke", "1"]) == 0
    assert cli.main(["api-key", "list"]) == 0
    assert "revoked" in capsys.readouterr().out
    assert cli.main(["api-key", "revoke", "1"]) == 1  # already revoked
    assert cli.main(["api-key", "revoke", "99"]) == 1


def test_cli_rejects_a_blank_name(cli_db, capsys):
    assert cli.main(["api-key", "create", "  "]) == 2
    assert "name" in capsys.readouterr().err


def test_cli_list_with_no_keys(cli_db, capsys):
    assert cli.main(["api-key", "list"]) == 0
    assert "No API keys" in capsys.readouterr().out
