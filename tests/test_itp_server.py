"""Security tests for the local ITP service."""
import asyncio
import importlib.util
import stat
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def server(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "azpowers_itp_server", REPO_ROOT / "itp-service" / "itp_server.py"
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "azpowers_itp_server", module)
    spec.loader.exec_module(module)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    return module


@pytest.fixture
def client(server):
    with TestClient(server.app, base_url="http://127.0.0.1:8100") as c:
        yield c


def auth(server):
    token = server._history_token_path().read_text(encoding="ascii").strip()
    return {"Authorization": "Bearer " + token}


@pytest.mark.parametrize("origin", ["https://example.com", "http://localhost:3000", "null"])
def test_no_cross_origin_access(client, origin):
    response = client.get("/health", headers={"Origin": origin})
    assert response.status_code == 200
    assert "access-control-allow-origin" not in response.headers

    preflight = client.options(
        "/tools/history",
        headers={
            "Origin": origin,
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "authorization",
        },
    )
    assert "access-control-allow-origin" not in preflight.headers
    assert "access-control-allow-methods" not in preflight.headers


def test_history_requires_token(client, server):
    assert client.post("/tools/encode", json={"message": "analyze and report"}).status_code == 200

    for headers in (
        {},
        {"Authorization": "Bearer incorrect"},
        {"Authorization": "Bearer "},
        {"Authorization": "Basic " + auth(server)["Authorization"].split(" ", 1)[1]},
    ):
        response = client.get("/tools/history", headers=headers)
        assert response.status_code == 401
        assert "items" not in response.json()

    response = client.get("/tools/history?token=incorrect")
    assert response.status_code == 401

    response = client.get("/tools/history", headers=auth(server))
    assert response.status_code == 200
    assert response.json()["items"][0]["original"] == "analyze and report"


def test_history_refuses_when_token_unset(client, server, monkeypatch):
    headers = auth(server)
    for value in (None, ""):
        monkeypatch.setattr(server, "_history_token", value)
        assert client.get("/tools/history", headers=headers).status_code == 401
        assert client.get("/tools/history").status_code == 401


def test_startup_creates_private_rotating_token(server):
    path = server._history_token_path()
    path.parent.mkdir()
    path.write_text("previous")
    path.chmod(0o644)

    with TestClient(server.app, base_url="http://localhost:8100") as c:
        first = path.read_text(encoding="ascii").strip()
        assert len(first) >= 32
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert c.get("/tools/history", headers={"Authorization": "Bearer " + first}).status_code == 200
        assert c.get("/tools/history", headers={"Authorization": "Bearer previous"}).status_code == 401

    assert server._history_token is None

    with TestClient(server.app, base_url="http://localhost:8100") as c:
        second = path.read_text(encoding="ascii").strip()
        assert second != first
        assert c.get("/tools/history", headers={"Authorization": "Bearer " + first}).status_code == 401


def test_startup_replaces_symlink_without_following_it(server, tmp_path):
    target = tmp_path / "target"
    target.write_text("unchanged")
    path = server._history_token_path()
    path.parent.mkdir()
    path.symlink_to(target)

    with TestClient(server.app, base_url="http://localhost:8100"):
        assert not path.is_symlink()
        assert target.read_text() == "unchanged"
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_startup_failure_disables_history(server, monkeypatch):
    def fail(_token):
        raise OSError("cannot write")

    monkeypatch.setattr(server, "_write_history_token", fail)
    with TestClient(server.app, base_url="http://localhost:8100") as c:
        assert c.get("/health").status_code == 200
        assert c.get("/tools/history", headers={"Authorization": "Bearer anything"}).status_code == 401


@pytest.mark.parametrize(
    "host",
    ["127.0.0.1", "127.0.0.1:8100", "localhost", "localhost:8100", "localhost:9000", "LOCALHOST:8100"],
)
def test_local_hosts_accepted(client, host):
    assert client.get("/health", headers={"Host": host}).status_code == 200


@pytest.mark.parametrize(
    "host",
    [
        "example.com",
        "example.com:8100",
        "localhost.example.com",
        "127.0.0.1.example.com:8100",
        "localhost:",
        "localhost:abc",
        "localhost:0",
        "localhost:65536",
        "localhost.",
        "user@localhost",
        "[::1]:8100",
        "0.0.0.0:8100",
        "",
    ],
)
def test_other_hosts_rejected(client, server, host):
    headers = dict(auth(server))
    headers["Host"] = host
    for path in ("/health", "/tools/history"):
        assert client.get(path, headers=headers).status_code == 400


@pytest.mark.parametrize(
    "headers",
    [[], [(b"host", b"localhost"), (b"host", b"example.com")]],
)
def test_missing_or_duplicate_host_rejected(server, headers):
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/health",
        "raw_path": b"/health",
        "query_string": b"",
        "root_path": "",
        "headers": headers + [(b"x-forwarded-host", b"localhost")],
        "client": ("127.0.0.1", 1234),
        "server": ("127.0.0.1", 8100),
    }
    asyncio.run(server.app(scope, receive, send))
    assert sent[0]["status"] == 400


@pytest.mark.parametrize(
    "limit,expected",
    [(-5, 1), (0, 1), (1, 1), (5, 5), (1000, 1000), (1001, 1000), (1000000, 1000)],
)
def test_history_limit_clamped(client, server, limit, expected):
    assert server._history.maxlen == 1000
    server._history.extend({"n": n} for n in range(1000))
    response = client.get("/tools/history", params={"limit": limit}, headers=auth(server))
    assert response.status_code == 200
    items = response.json()["items"]
    assert len(items) == expected
    assert items[-1] == {"n": 999}
    assert items[0] == {"n": 1000 - expected}


def test_history_upper_bound_is_independent_of_buffer(client, server, monkeypatch):
    monkeypatch.setattr(server, "_history", [{"n": n} for n in range(1005)])
    response = client.get("/tools/history", params={"limit": 5000}, headers=auth(server))
    assert len(response.json()["items"]) == 1000


def test_history_default_and_invalid_limit(client, server):
    server._history.extend({"n": n} for n in range(30))
    response = client.get("/tools/history", headers=auth(server))
    assert len(response.json()["items"]) == 20
    assert client.get("/tools/history?limit=abc", headers=auth(server)).status_code == 422
    assert client.get("/tools/history?limit=0").status_code == 401


def test_encode_and_decode_still_work(client):
    encoded = client.post("/tools/encode", json={"message": "analyze and debug the execution"})
    assert encoded.status_code == 200
    decoded = client.post("/tools/decode", json={"message": "ITP:ANL+DBG"})
    assert decoded.status_code == 200
    assert decoded.json()["decoded"] == "analyze debug"
