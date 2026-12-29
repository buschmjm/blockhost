import io
import os
import urllib.error
from pathlib import Path

import pytest

from blockhost import bds
from conftest import install_fake_server, needs_posix
from conftest import server_zip as _server_zip
from conftest import zip_bytes as _zip_bytes


def test_properties_update_keeps_comments(tmp_path):
    p = tmp_path / "server.properties"
    p.write_text("# hello\nlevel-name=level\ngamemode=survival\n")
    props = bds.Properties(str(tmp_path))
    props.update({"gamemode": "creative", "level-seed": "42"})
    text = p.read_text()
    assert "# hello" in text and "gamemode=creative" in text and "level-seed=42" in text
    assert props.read()["gamemode"] == "creative"


def test_properties_reject_newlines(tmp_path):
    with pytest.raises(ValueError):
        bds.Properties(str(tmp_path)).update({"server-name": "a\nallow-cheats=true"})


class ZipResponse(io.BytesIO):
    def __init__(self, archive, length=None):
        super().__init__(archive)
        self.headers = {"Content-Length": str(len(archive) if length is None else length)}


class TimedOutResponse(ZipResponse):
    def read(self, size=-1):
        if self.tell():
            raise TimeoutError("https://user:secret@example.test/bedrock.zip?token=secret")
        return super().read(16)


def test_install_preserves_user_data(tmp_path, monkeypatch):
    server = tmp_path / "server"
    archive = _server_zip({
        "worlds/level/db.txt": "fresh world", "behavior_packs/vanilla/x.json": "{}",
        "allowlist.json": "default allowlist", "config/server.json": "default config",
    })
    monkeypatch.setattr(bds, "_get", lambda url, timeout=30: ZipResponse(archive))
    bds.install(str(server), "https://example/x.zip", "1.0")
    assert (server / "server.properties").read_text().count("level-name=level") == 1
    (server / "worlds/level/db.txt").write_text("my world")
    (server / "allowlist.json").write_text("my allowlist")
    (server / "config/server.json").write_text("my config")
    (server / "behavior_packs/my_pack").mkdir()
    (server / "behavior_packs/my_pack/manifest.json").write_text("my pack")
    bds.Properties(str(server)).update({"gamemode": "creative"})
    bds.install(str(server), "https://example/x.zip", "1.1")
    assert (server / "worlds/level/db.txt").read_text() == "my world"
    assert (server / "allowlist.json").read_text() == "my allowlist"
    assert (server / "config/server.json").read_text() == "my config"
    assert (server / "behavior_packs/my_pack/manifest.json").read_text() == "my pack"
    assert "gamemode=creative" in (server / "server.properties").read_text()
    assert bds.installed_version(str(server)) == "1.1"


def test_install_preserves_existing_world_without_server_properties(tmp_path):
    server = tmp_path / "server"
    world = server / "worlds/level/db.txt"
    world.parent.mkdir(parents=True)
    world.write_text("existing world")
    archive = tmp_path / "test.zip"
    archive.write_bytes(_server_zip({"worlds/level/db.txt": "default world"}))
    bds.install_zip(str(server), archive, "1.0")
    assert world.read_text() == "existing world"
    assert bds.Properties(str(server)).read()["level-name"] == "level"


def test_mid_download_timeout_retries_from_the_beginning(tmp_path, monkeypatch, caplog):
    archive = _server_zip()
    responses = iter([TimedOutResponse(archive), ZipResponse(archive)])
    timeouts, delays, messages = [], [], []

    def get(url, timeout):
        timeouts.append(timeout)
        return next(responses)

    monkeypatch.setattr(bds, "_get", get)
    monkeypatch.setattr(bds.time, "sleep", delays.append)
    server = tmp_path / "server"
    bds.install(str(server), "https://user:secret@example.test/bedrock.zip?token=secret", "1.2.3.4",
                lambda pct, message: messages.append(message))
    assert timeouts == [180, 180]
    assert delays == [2]
    assert any("Retrying" in message and "2/3" in message for message in messages)
    assert (server / bds.EXE).read_text() == "new-binary"
    assert bds.Properties(str(server)).read() == {"level-name": "level", "server-name": "Blockhost server",
                                                  "content-log-console-output-enabled": "true", "allow-list": "false"}
    assert bds.installed_version(str(server)) == "1.2.3.4"
    assert list(tmp_path.iterdir()) == [server]
    assert "example.test" in caplog.text and "/bedrock.zip" in caplog.text
    assert "TimeoutError" in caplog.text and "received=16" in caplog.text
    assert "secret" not in caplog.text


@pytest.mark.parametrize("failure, attempts, message", [
    ("timeout", 3, "timed out"), ("short", 3, "expected bytes"),
    (503, 3, "HTTP 503"), (404, 1, "HTTP 404"),
])
def test_unsuccessful_download_cleans_up(tmp_path, monkeypatch, failure, attempts, message):
    archive = _server_zip()
    delays, requests = [], []

    def get(url, timeout):
        requests.append(url)
        if failure == "timeout":
            return TimedOutResponse(archive)
        if failure == "short":
            return ZipResponse(archive[:-4], len(archive))
        raise urllib.error.HTTPError(url, failure, "server response", {}, None)

    monkeypatch.setattr(bds, "_get", get)
    monkeypatch.setattr(bds.time, "sleep", delays.append)
    with pytest.raises(bds.InstallError, match=message):
        bds.install(str(tmp_path / "server"), "https://example.test/bedrock.zip", "1.2.3.4")
    assert len(requests) == attempts
    assert delays == [2, 4][:attempts - 1]
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("contents, message", [
    (lambda: _server_zip()[:-20], "corrupt"),
    (lambda: _server_zip().replace(b"new-binary", b"bad-binary"), "corrupt"),
    (lambda: _server_zip({"../evil.txt": "nope"}), "unsafe path"),
    (lambda: _server_zip({"some/evil.txt": "nope"}).replace(b"some/evil.txt", b"some\\evil.txt"), "unsafe"),
    (lambda: _zip_bytes({"server.properties": "level-name=default"}), "for this platform"),
])
def test_invalid_archives_never_reach_the_live_server(tmp_path, contents, message):
    archive = tmp_path / "test.zip"
    server = tmp_path / "server"
    archive.write_bytes(contents())
    with pytest.raises(bds.InstallError, match=message):
        bds.install_zip(str(server), archive, "1.2.3.4", before_apply=lambda: pytest.fail("touched the live server"))
    assert list(tmp_path.iterdir()) == [archive]


def test_windows_archive_validation(tmp_path, monkeypatch):
    monkeypatch.setattr(bds, "IS_WINDOWS", True)
    monkeypatch.setattr(bds, "EXE", "bedrock_server.exe")
    archive = tmp_path / "test.zip"
    server = tmp_path / "server"
    archive.write_bytes(_zip_bytes({"bedrock_server": "linux", "server.properties": "level-name=old"}))
    with pytest.raises(bds.InstallError, match="bedrock_server.exe"):
        bds.install_zip(str(server), archive, "1.2.3.4")
    archive.write_bytes(_server_zip({"Pack/x.json": "a", "pack/y.json": "b"}))
    with pytest.raises(bds.InstallError, match="conflicting Windows paths"):
        bds.install_zip(str(server), archive, "1.2.3.4")
    archive.write_bytes(_server_zip())
    bds.install_zip(str(server), archive, "1.2.3.04")
    assert bds.is_installed(str(server))
    assert bds.installed_version(str(server)) == "1.2.3.04"


@pytest.mark.parametrize("existing", [False, True])
def test_failed_apply_restores_previous_files(tmp_path, monkeypatch, existing):
    archive = tmp_path / "test.zip"
    server = tmp_path / "server"
    if existing:
        archive.write_bytes(_zip_bytes({bds.EXE: "old-binary", "server.properties": "level-name=old\n",
                                       "worlds/level/file": "old-world", "behavior_packs/base": "old-pack"}))
        bds.install_zip(str(server), archive, "1.0")
        bds.Properties(str(server)).update({"level-name": "my-world"})
    archive.write_bytes(_server_zip({"worlds/level/file": "new-world", "behavior_packs/base": "new-pack",
                                     "resource_packs/new": "new"}))
    original_replace = os.replace

    def replace(src, dest):
        if Path(src).name == bds.VERSION_FILE and Path(src).parent.name.startswith(".blockhost-stage-"):
            raise PermissionError("simulated version write failure")
        original_replace(src, dest)

    monkeypatch.setattr(bds.os, "replace", replace)
    with pytest.raises(bds.InstallError, match="could not write the Bedrock server files"):
        bds.install_zip(str(server), archive, "1.1")
    assert bds.is_installed(str(server)) is existing
    assert bds.installed_version(str(server)) == ("1.0" if existing else "")
    assert not (server / "resource_packs").exists()
    assert not list(tmp_path.glob(".blockhost-*"))
    if existing:
        assert (server / bds.EXE).read_text() == "old-binary"
        assert (server / "worlds/level/file").read_text() == "old-world"
        assert (server / "behavior_packs/base").read_text() == "old-pack"
        assert bds.Properties(str(server)).read()["level-name"] == "my-world"


@needs_posix
def test_process_start_command_stop(tmp_path):
    install_fake_server(str(tmp_path))
    proc = bds.BedrockProcess(str(tmp_path), str(tmp_path / "log.txt"))
    assert proc.start(wait_seconds=10) is None
    mark = proc.seq
    assert proc.send("say hi") is None
    import time
    time.sleep(0.5)
    assert any("ran: say hi" in ln for ln in proc.since(mark))
    assert proc.send("two\ncommands")
    assert proc.stop() is None and not proc.running()
    assert os.path.exists(tmp_path / "log.txt")
