import http.client
import json
import os
import socket
import time
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from blockhost import bds

from conftest import needs_posix, server_zip

IMPORT_PATH = "/server/install-zip?filename=bedrock-server-1.2.3.04.zip"
ACCEPT_EULA = {"X-Blockhost-Accept-Eula": "true"}


def _sign_in(app, client):
    assert client.req("POST", "/auth/setup", {"code": app.AUTH.setup_token, "password": "longenough"})[0] == 200


def _finished_op(client):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        code, state = client.req("GET", "/api/state")
        assert code == 200
        if not state["op"]["running"]:
            return state["op"]
        time.sleep(0.01)
    pytest.fail("the install operation did not finish")


def test_zip_import_requires_login_csrf_and_eula(setup_app):
    app, client, cfg = setup_app
    archive = server_zip()
    assert client.req("PUT", IMPORT_PATH, archive, headers=ACCEPT_EULA)[0] == 401
    _sign_in(app, client)
    assert client.req("PUT", IMPORT_PATH, archive, header=False, headers=ACCEPT_EULA)[0] == 401
    code, body = client.req("PUT", IMPORT_PATH, archive)
    assert code == 400 and "EULA" in body["error"]
    assert client.req("POST", "/server/update", {"accept_eula": True})[0] == 409
    assert not cfg.get("eula_accepted")
    assert not bds.is_installed(cfg.server_dir)
    assert not app.OP["running"]


def test_zip_import_works_without_version_lookup(setup_app, monkeypatch):
    app, client, cfg = setup_app
    _sign_in(app, client)
    lookup = []

    def offline():
        lookup.append(True)
        raise TimeoutError("version lookup is offline")

    monkeypatch.setattr(bds, "latest_download", offline)
    state = client.req("GET", "/api/install")[1]
    assert state["installed"] is False and state["latest_error"] == ""
    assert state["download_url"] == bds.DOWNLOAD_PAGE
    assert not lookup
    assert client.req("PUT", IMPORT_PATH, server_zip(), headers=ACCEPT_EULA)[0] == 200
    assert _finished_op(client)["error"] == ""
    assert not lookup
    assert bds.installed_version(cfg.server_dir) == "1.2.3.04"
    assert bds.Properties(cfg.server_dir).read()["level-name"] == "level"
    assert cfg.get("eula_accepted") is True
    assert not list(Path(cfg.data_dir).glob(".blockhost-*"))
    code, state = client.req("GET", "/api/install")
    assert code == 200 and state["installed"]
    assert client.req("PUT", IMPORT_PATH, server_zip())[0] == 409


def test_zip_import_rejects_bad_uploads_without_reserving_operation(setup_app, monkeypatch):
    app, client, cfg = setup_app
    _sign_in(app, client)
    assert client.req("PUT", "/server/install-zip?filename=renamed.zip", b"123", headers=ACCEPT_EULA)[0] == 400
    assert client.req("PUT", IMPORT_PATH, b"", headers=ACCEPT_EULA)[0] == 400
    assert client.req("PUT", IMPORT_PATH, b"123", headers={**ACCEPT_EULA, "Content-Length": "bad"})[0] == 400
    monkeypatch.setattr(app, "MAX_SERVER_ZIP_UPLOAD", 2)
    assert client.req("PUT", IMPORT_PATH, b"123", headers=ACCEPT_EULA)[0] == 413
    assert app.op_start("another operation")
    assert client.req("PUT", IMPORT_PATH, b"1", headers=ACCEPT_EULA)[0] == 409
    app.op_finish()
    assert not cfg.get("eula_accepted")
    assert not list(Path(cfg.data_dir).glob(".blockhost-*"))


@pytest.mark.parametrize("stall", [False, True])
def test_zip_import_cleans_up_an_interrupted_upload(setup_app, monkeypatch, stall):
    app, client, cfg = setup_app
    _sign_in(app, client)
    monkeypatch.setattr(app, "SERVER_ZIP_UPLOAD_TIMEOUT", 0.2)
    url = urlsplit(client.base)
    conn = http.client.HTTPConnection(url.hostname, url.port, timeout=5)
    try:
        conn.putrequest("PUT", IMPORT_PATH)
        conn.putheader("Content-Length", "50")
        conn.putheader("X-Blockhost", "1")
        conn.putheader("Cookie", client.cookie)
        conn.putheader("X-Blockhost-Accept-Eula", "true")
        conn.endheaders(b"partial ZIP")
        if not stall:
            conn.sock.shutdown(socket.SHUT_WR)
        response = conn.getresponse()
        body = json.loads(response.read())
    finally:
        conn.close()
    assert response.status == (408 if stall else 400)
    assert ("timed out" if stall else "complete file") in body["error"]
    assert not app.OP["running"]
    assert not cfg.get("eula_accepted")
    assert not list(Path(cfg.data_dir).glob(".blockhost-*"))


def test_invalid_zip_import_can_be_retried_with_recorded_eula(setup_app):
    app, client, cfg = setup_app
    _sign_in(app, client)
    assert client.req("PUT", IMPORT_PATH, b"invalid archive", headers=ACCEPT_EULA)[0] == 200
    assert _finished_op(client)["error"].startswith("ZIP validation:")
    assert not bds.is_installed(cfg.server_dir)
    assert not list(Path(cfg.data_dir).glob(".blockhost-*"))
    assert client.req("PUT", IMPORT_PATH, server_zip())[0] == 200
    assert _finished_op(client)["error"] == ""


def test_automatic_install_distinguishes_lookup_and_startup_errors(setup_app, monkeypatch):
    app, client, cfg = setup_app
    _sign_in(app, client)
    assert client.req("POST", "/server/install", {"accept_eula": True})[0] == 200
    assert _finished_op(client)["error"].startswith("Version lookup:")
    assert not bds.is_installed(cfg.server_dir)
    monkeypatch.setattr(bds, "latest_download", lambda: ("1.2.3.4", "https://example.test/bedrock.zip"))

    def fake_install(server, url, version, progress, *, before_apply):
        archive = Path(cfg.data_dir) / "test.zip"
        archive.write_bytes(server_zip())
        bds.install_zip(server, archive, version, progress, before_apply=before_apply)

    monkeypatch.setattr(bds, "install", fake_install)
    monkeypatch.setattr(app.SERVER, "start", lambda wait_seconds: "server exited during startup")
    assert client.req("POST", "/server/install", {})[0] == 200
    assert _finished_op(client)["error"] == "Server startup: server exited during startup"
    assert bds.installed_version(cfg.server_dir) == "1.2.3.4"


def test_update_stops_only_after_validation_and_restarts_after_rollback(setup_app, monkeypatch):
    app, client, cfg = setup_app
    _sign_in(app, client)
    archive = Path(cfg.data_dir) / "update.zip"
    archive.write_bytes(server_zip())
    bds.install_zip(cfg.server_dir, archive, "1.0")
    actions = []
    monkeypatch.setattr(app.SERVER, "running", lambda: True)
    monkeypatch.setattr(app.SERVER, "stop", lambda: actions.append("stop"))
    monkeypatch.setattr(app.SERVER, "start", lambda wait_seconds: actions.append("start"))
    monkeypatch.setattr(bds, "latest_download", lambda: ("1.1", "https://example.test/bedrock.zip"))
    monkeypatch.setattr(bds, "_download_zip", lambda dest, url, progress: dest.write_bytes(archive.read_bytes()))

    archive.write_bytes(b"invalid ZIP")
    assert client.req("POST", "/server/update", {})[0] == 200
    assert _finished_op(client)["error"].startswith("ZIP validation:")
    assert actions == []

    archive.write_bytes(server_zip())
    apply_replace = os.replace

    def replace(src, dest):
        if Path(src).name == bds.VERSION_FILE and Path(src).parent.name.startswith(".blockhost-stage-"):
            raise OSError("simulated apply failure")
        apply_replace(src, dest)

    monkeypatch.setattr(bds.os, "replace", replace)
    assert client.req("POST", "/server/update", {})[0] == 200
    assert _finished_op(client)["error"].startswith("Installation:")
    assert actions == ["stop", "start"]
    assert bds.installed_version(cfg.server_dir) == "1.0"


@needs_posix
def test_auth_gate_and_csrf(running_app):
    app, c, cfg = running_app
    assert c.req("GET", "/auth/status")[1]["needs_setup"] is True
    assert c.req("GET", "/api/state")[0] == 401
    assert c.req("POST", "/auth/setup", {"code": app.AUTH.setup_token, "password": "longenough"}, header=False)[0] == 403
    assert c.req("POST", "/auth/setup", {"code": "wrong", "password": "longenough"})[0] == 400
    assert c.req("POST", "/auth/setup", {"code": app.AUTH.setup_token, "password": "longenough"})[0] == 200
    status, state = c.req("GET", "/api/state")
    assert status == 200 and state["server"]["ready"] == 1
    # authenticated but missing the CSRF header
    assert c.req("POST", "/world/console", {"cmd": "say hi"}, header=False)[0] == 403


@needs_posix
def test_console_allowlist_and_settings(running_app):
    app, c, cfg = running_app
    c.req("POST", "/auth/setup", {"code": app.AUTH.setup_token, "password": "longenough"})
    status, out = c.req("POST", "/world/console", {"cmd": "say hi"})
    assert status == 200 and "ran: say hi" in out["lines"]
    assert c.req("POST", "/world/console", {"cmd": "stop"})[0] == 400
    assert c.req("POST", "/allowlist/add", {"name": "Alex"})[0] == 200
    assert "Alex" in c.req("GET", "/api/state")[1]["allowlist"]
    assert c.req("POST", "/allowlist/add", {"name": "bad;name"})[0] == 400
    assert c.req("POST", "/world/gamemode", {"value": "creative"})[0] == 200
    assert "gamemode=creative" in open(cfg.server_dir + "/server.properties").read()
    dash = c.req("GET", "/api/dashboard")[1]
    assert dash["player_count"] == 1 and dash["players"] == ["Steve"]
