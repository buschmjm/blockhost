"""Bedrock Dedicated Server (BDS): download, install/update, and run as a child process.

Blockhost never ships the server binary (Mojang's EULA forbids redistribution).
It downloads the official build from minecraft.net after the user accepts the
Minecraft EULA, and keeps worlds and settings across updates.
"""
from __future__ import annotations

import collections
import errno
import http.client
import json
import logging
import os
import platform
import re
import shutil
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
import zlib
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

LINKS_API = "https://net-secondary.web.minecraft-services.net/api/v1.0/download/links"
EULA_URL = "https://www.minecraft.net/eula"
PRIVACY_URL = "https://go.microsoft.com/fwlink/?LinkId=521839"
DOWNLOAD_PAGE = "https://www.minecraft.net/en-us/download/server/bedrock"
UA = "Mozilla/5.0 (compatible; Blockhost; +https://github.com/buschmjm/blockhost)"
DOWNLOAD_TIMEOUT = 180
RETRY_DELAYS = (2, 4)
RETRY_HTTP = {408, 429, 500, 502, 503, 504}
CHUNK_SIZE = 1 << 20
MAX_EXTRACTED_SIZE = 2 << 30
VERSION_FILE = "blockhost-version.txt"
ARCHIVE_NAME = re.compile(r"bedrock-server-([0-9]+(?:\.[0-9]+)+)\.zip", re.ASCII)
LOG = logging.getLogger(__name__)

# Files and folders that belong to the user and survive an update.
KEEP_ON_UPDATE = {
    "server.properties", "allowlist.json", "permissions.json", "worlds", "config",
    "development_behavior_packs", "development_resource_packs", "development_skin_packs",
    VERSION_FILE,
}
IS_WINDOWS = sys.platform == "win32"
EXE = "bedrock_server.exe" if IS_WINDOWS else "bedrock_server"
LEVEL_NAME = "level"


def platform_supported() -> str | None:
    """None if BDS can run here, else a human reason."""
    machine = platform.machine().lower()
    if sys.platform not in ("win32", "linux"):
        return "Mojang only publishes the Bedrock server for Windows and Linux."
    if machine not in ("x86_64", "amd64"):
        return f"Mojang only publishes the Bedrock server for 64-bit x86 CPUs (this machine is {machine})."
    return None


def _get(url: str, timeout: int = 30):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    return urllib.request.urlopen(req, timeout=timeout)  # noqa: S310 (fixed https URLs)


def latest_download(preview: bool = False) -> tuple[str, str]:
    """(version, url) of the newest official BDS build for this OS."""
    with _get(LINKS_API) as resp:
        links = json.load(resp)["result"]["links"]
    want = ("serverBedrockPreview" if preview else "serverBedrock") + ("Windows" if IS_WINDOWS else "Linux")
    for link in links:
        if link.get("downloadType") == want:
            url = link["downloadUrl"]
            return archive_version(urlsplit(url).path.rsplit("/", 1)[-1]) or "unknown", url
    raise InstallError("Version lookup", f"Minecraft is currently offering no {want} download")


def installed_version(server_dir: str) -> str:
    try:
        with open(os.path.join(server_dir, VERSION_FILE), encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def is_installed(server_dir: str) -> bool:
    return os.path.isfile(os.path.join(server_dir, EXE))


class InstallError(RuntimeError):
    def __init__(self, stage: str, message: str, *, rollback_failed: bool = False):
        super().__init__(f"{stage}: {message}")
        self.rollback_failed = rollback_failed


def archive_version(filename: str) -> str | None:
    match = ARCHIVE_NAME.fullmatch(filename)
    return match[1] if match else None


def _content_length(headers) -> int | None:
    try:
        length = int(headers.get("Content-Length", ""))
    except (TypeError, ValueError):
        return None
    return length if length >= 0 else None


def network_error(exc: Exception) -> tuple[bool, str]:
    """Classify transport errors without passing URLs or upstream messages through."""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in RETRY_HTTP, f"HTTP {exc.code}"
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(reason, TimeoutError):
        return True, "the connection or read timed out"
    if isinstance(reason, ssl.SSLCertVerificationError):
        return False, "the server certificate could not be verified"
    if isinstance(reason, ssl.SSLEOFError):
        return True, "the TLS connection closed before the response was complete"
    if isinstance(reason, ssl.SSLError):
        return False, f"TLS error ({type(reason).__name__})"
    if isinstance(reason, socket.gaierror):
        return reason.errno == socket.EAI_AGAIN, "the download host could not be resolved"
    if isinstance(reason, http.client.IncompleteRead):
        return True, "the response ended before the complete ZIP arrived"
    temporary = {errno.ENETDOWN, errno.ENETUNREACH, errno.ENETRESET, errno.EHOSTUNREACH, errno.ETIMEDOUT}
    retry = isinstance(reason, ConnectionError) or (isinstance(reason, OSError) and reason.errno in temporary)
    return retry, f"connection failed ({type(reason).__name__})"


def _download_zip(path: Path, url: str, progress) -> None:
    source = urlsplit(url)
    attempts = len(RETRY_DELAYS) + 1
    for attempt in range(1, attempts + 1):
        label = f"Downloading ZIP (attempt {attempt}/{attempts})"
        progress(0, label)
        started = time.monotonic()
        received, expected = 0, None
        with path.open("wb") as out:
            try:
                response = _get(url, timeout=DOWNLOAD_TIMEOUT)
            except (OSError, http.client.HTTPException, ValueError) as exc:
                if isinstance(exc, urllib.error.HTTPError):
                    exc.close()
                retry, message = network_error(exc)
                error_type = type(exc).__name__
            else:
                with response:
                    expected = _content_length(response.headers)
                    while True:
                        try:
                            chunk = response.read(CHUNK_SIZE)
                        except (OSError, http.client.HTTPException) as exc:
                            retry, message = network_error(exc)
                            error_type = type(exc).__name__
                            break
                        if not chunk:
                            if expected is None or received == expected:
                                return
                            retry = received < expected
                            message = f"received {received} of {expected} expected bytes"
                            error_type = "ContentLengthMismatch"
                            break
                        out.write(chunk)
                        received += len(chunk)
                        pct = min(90, received * 90 // expected) if expected else 0
                        progress(pct, f"{label} · {received / CHUNK_SIZE:.1f} MiB received")
        LOG.warning("Bedrock ZIP download host=%r path=%r attempt=%d/%d elapsed=%.1fs received=%d expected=%s error=%s: %s",
                    source.hostname, source.path, attempt, attempts, time.monotonic() - started, received,
                    expected if expected is not None else "unknown", error_type, message)
        if not retry or attempt == attempts:
            raise InstallError("ZIP download", f"{message} after {attempt} of {attempts} attempts")
        delay = RETRY_DELAYS[attempt - 1]
        progress(0, f"ZIP download interrupted. Retrying in {delay}s (attempt {attempt + 1}/{attempts})")
        time.sleep(delay)


def _member_path(member: zipfile.ZipInfo) -> tuple[str, ...]:
    parts = tuple(member.filename.removesuffix("/").split("/"))
    mode = stat.S_IFMT(member.external_attr >> 16)
    if (member.orig_filename != member.filename or mode not in (0, stat.S_IFREG, stat.S_IFDIR)
            or (member.is_dir() and member.file_size)):
        raise InstallError("ZIP validation", "the archive contains an unsafe file entry")
    for part in parts:
        if (part in ("", ".", "..") or part.rstrip(" .") != part
                or any(ch in '\\:<>|*?"' or ord(ch) < 32 for ch in part)
                or (IS_WINDOWS and part.split(".", 1)[0].rstrip(" ").upper() in _WINDOWS_DEVICES)):
            raise InstallError("ZIP validation", "the archive contains an unsafe path")
    return parts


_WINDOWS_DEVICES = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"} | {
    device + number for device in ("COM", "LPT") for number in "123456789¹²³"
}


def _stage_zip(archive: str | Path, staged: Path) -> None:
    try:
        with zipfile.ZipFile(archive) as zf:
            members = zf.infolist()
            if sum(member.file_size for member in members) > MAX_EXTRACTED_SIZE:
                raise InstallError("ZIP validation", "the uncompressed archive is too large")
            seen = set()
            windows_paths: dict[str, str] = {}
            for member in members:
                parts = _member_path(member)
                relative = "/".join(parts)
                key = relative.casefold() if IS_WINDOWS else relative
                if key in seen:
                    raise InstallError("ZIP validation", "the archive contains duplicate paths")
                seen.add(key)
                if IS_WINDOWS:
                    for index in range(1, len(parts) + 1):
                        prefix = "/".join(parts[:index])
                        if windows_paths.setdefault(prefix.casefold(), prefix) != prefix:
                            raise InstallError("ZIP validation", "the archive contains conflicting Windows paths")
                if parts[0].casefold() in {VERSION_FILE, "blockhost-server.pid"}:
                    raise InstallError("ZIP validation", "the archive contains a Blockhost state file")
                target = staged.joinpath(*parts)
                if member.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(member) as src, target.open("xb") as dest:
                        shutil.copyfileobj(src, dest, CHUNK_SIZE)
    except InstallError:
        raise
    except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, ValueError) as exc:
        raise InstallError("ZIP validation", "invalid, corrupt, or unsupported Bedrock ZIP") from exc
    except (FileExistsError, NotADirectoryError, IsADirectoryError) as exc:
        raise InstallError("ZIP validation", "the archive contains conflicting file and directory paths") from exc
    if EXE not in seen or not (staged / EXE).is_file() or not (staged / EXE).stat().st_size:
        raise InstallError("ZIP validation", f"expected {EXE} at the root of the archive for this platform")
    if "server.properties" not in seen or not (staged / "server.properties").is_file():
        raise InstallError("ZIP validation", "expected server.properties at the root of the archive")


def _apply_staged(staged: Path, server: Path, fresh: bool) -> None:
    """Overlay the staged files and keep overwritten files until the commit succeeds."""
    protected = KEEP_ON_UPDATE - {VERSION_FILE}
    if fresh:
        protected = {name for name in protected if (server / name).exists()}
    backup = Path(tempfile.mkdtemp(prefix=".blockhost-backup-", dir=server.parent))
    changes: list[tuple[Path, Path | None]] = []
    created_dirs: list[Path] = []
    keep_backup = False
    try:
        # Parents first, then the root executable and version marker after the rest of the payload.
        entries = sorted(staged.rglob("*"))
        tail = [staged / EXE, staged / VERSION_FILE]
        for src in [path for path in entries if path not in tail] + tail:
            rel = src.relative_to(staged)
            top = rel.parts[0].casefold() if IS_WINDOWS else rel.parts[0]
            if top in protected:
                continue
            dest = server / rel
            # Never follow symlinks or Windows junctions already present in the live directory.
            if (dest.is_symlink() or dest.resolve() != dest or getattr(dest, "is_junction", lambda: False)()):
                raise OSError("a destination points outside its staged path")
            if src.is_dir():
                if not dest.is_dir():
                    dest.mkdir()
                    created_dirs.append(dest)
                continue
            prior = None
            if dest.exists():
                if not dest.is_file():
                    raise OSError("a destination is not a regular file")
                prior = backup / rel
                prior.parent.mkdir(parents=True, exist_ok=True)
                os.replace(dest, prior)
            changes.append((dest, prior))
            os.replace(src, dest)
    except (OSError, RuntimeError) as exc:
        for dest, prior in reversed(changes):
            try:
                if prior is None:
                    dest.unlink(missing_ok=True)
                else:
                    os.replace(prior, dest)
            except OSError:
                keep_backup = True
                LOG.exception("Could not restore Bedrock installation file %s", dest)
        for dest in reversed(created_dirs):
            try:
                dest.rmdir()
            except OSError:
                LOG.warning("Could not remove an empty Bedrock installation directory: %s", dest)
        if keep_backup:
            LOG.error("Bedrock install recovery files are in %s", backup)
            raise InstallError("Installation", "could not restore all previous files. Check Blockhost's console for recovery files.",
                               rollback_failed=True) from exc
        LOG.warning("Could not apply staged Bedrock files: %s", exc)
        raise InstallError("Installation", "could not write the Bedrock server files. Check disk space and permissions.") from exc
    finally:
        if not keep_backup:
            shutil.rmtree(backup, ignore_errors=True)


def install_zip(server_dir: str, archive: str | Path, version: str, progress=lambda pct, msg: None, *, before_apply=None) -> None:
    """Validate and install a local archive without changing live files until it is fully staged."""
    server = Path(server_dir).resolve()
    try:
        server.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".blockhost-stage-", dir=server.parent, ignore_cleanup_errors=True) as directory:
            staged = Path(directory)
            progress(92, "Validating and unpacking Bedrock ZIP")
            _stage_zip(archive, staged)
            if not IS_WINDOWS:
                (staged / EXE).chmod(0o755)
            fresh = not (server / "server.properties").is_file()
            if fresh:
                Properties(directory).update({"level-name": LEVEL_NAME, "server-name": "Blockhost server",
                                              "content-log-console-output-enabled": "true", "allow-list": "false"})
            (staged / VERSION_FILE).write_text(version, encoding="utf-8")
            if before_apply is not None:
                before_apply()
            progress(97, "Installing Bedrock server files")
            server.mkdir(exist_ok=True)
            _apply_staged(staged, server, fresh)
            progress(100, "Bedrock files installed")
    except (OSError, UnicodeError) as exc:
        raise InstallError("Installation", "could not prepare or write the Bedrock server files. Check disk space and permissions.") from exc


def install(server_dir: str, url: str, version: str, progress=lambda pct, msg: None, *, before_apply=None) -> None:
    """Download the official ZIP, then use the same installer as a manual import."""
    parent = Path(server_dir).resolve().parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".blockhost-download-", dir=parent, ignore_cleanup_errors=True) as directory:
            archive = Path(directory) / "server.zip"
            _download_zip(archive, url, progress)
            install_zip(server_dir, archive, version, progress, before_apply=before_apply)
    except OSError as exc:
        raise InstallError("ZIP download", "could not write the temporary ZIP. Check disk space and permissions.") from exc


# ------------------------------------------------------------ properties ---

class Properties:
    """Read/modify server.properties while keeping comments and order."""

    def __init__(self, server_dir: str):
        self.path = os.path.join(server_dir, "server.properties")

    def read(self) -> dict[str, str]:
        out: dict[str, str] = {}
        try:
            with open(self.path, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        out[k.strip()] = v.strip()
        except OSError:
            pass
        return out

    def update(self, values: dict[str, str | None]) -> None:
        values = {k: ("" if v is None else str(v)) for k, v in values.items()}
        for v in values.values():
            if "\n" in v or "\r" in v:
                raise ValueError("property values must be one line")
        try:
            with open(self.path, encoding="utf-8") as fh:
                lines = fh.read().splitlines()
        except OSError:
            lines = []
        seen = set()
        for i, line in enumerate(lines):
            s = line.strip()
            if s and not s.startswith("#") and "=" in s:
                k = s.split("=", 1)[0].strip()
                if k in values:
                    lines[i] = f"{k}={values[k]}"
                    seen.add(k)
        lines += [f"{k}={v}" for k, v in values.items() if k not in seen]
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        os.replace(tmp, self.path)


# --------------------------------------------------------------- process ---

def _pid_alive_in(pid: int, server_dir: str) -> bool:
    """True if pid is a bedrock_server running from server_dir (Linux; best effort elsewhere)."""
    if sys.platform == "linux":
        try:
            return os.path.realpath(f"/proc/{pid}/cwd") == os.path.realpath(server_dir)
        except OSError:
            return False
    return False


def _windows_kill_with_parent(proc: subprocess.Popen):
    """Windows: put the server in a job object that dies when Blockhost exits, so closing
    the console window never leaves an orphaned server holding the game port."""
    import ctypes
    from ctypes import wintypes

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [(n, ctypes.c_ulonglong) for n in ("ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                                                      "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class BASIC(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]

    class EXTENDED(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", BASIC), ("IoInfo", IO_COUNTERS), ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateJobObjectW.restype = wintypes.HANDLE
    job = k32.CreateJobObjectW(None, None)
    if not job:
        return None
    info = EXTENDED()
    info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    k32.SetInformationJobObject(wintypes.HANDLE(job), 9, ctypes.byref(info), ctypes.sizeof(info))
    k32.AssignProcessToJobObject(wintypes.HANDLE(job), wintypes.HANDLE(int(proc._handle)))  # noqa: SLF001
    return job  # keep a reference: the handle closing is what kills the server


class BedrockProcess:
    """Supervises one bedrock_server child: start/stop, stdin commands, log ring buffer."""

    def __init__(self, server_dir: str, log_path: str | None = None, *, max_lines: int = 5000):
        self.server_dir = server_dir
        self.log_path = log_path
        self.lines: collections.deque[str] = collections.deque(maxlen=max_lines)
        self.proc: subprocess.Popen | None = None
        self.want_running = False
        self.started_at: float | None = None
        self.ready = False
        self.restarts = 0
        self.seq = 0  # total lines ever logged; lets callers read "lines since"
        self._crashes: list[float] = []
        self._lock = threading.RLock()
        self._stdin_lock = threading.Lock()
        self._log_fh = None
        self.listeners: list = []  # callables fed every server output line
        if log_path:
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            self._rotate(log_path)
            self._log_fh = open(log_path, "a", encoding="utf-8", errors="replace")  # noqa: SIM115

    @staticmethod
    def _rotate(path: str, keep_bytes: int = 20 << 20) -> None:
        try:
            if os.path.getsize(path) > keep_bytes:
                os.replace(path, path + ".1")
        except OSError:
            pass

    def _log(self, line: str) -> None:
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        entry = f"{stamp} {line}"
        self.lines.append(entry)
        self.seq += 1
        if self._log_fh:
            self._log_fh.write(entry + "\n")
            self._log_fh.flush()

    # -- lifecycle -------------------------------------------------------

    @property
    def _pid_path(self) -> str:
        return os.path.join(self.server_dir, "blockhost-server.pid")

    def _write_pid(self, pid: int | None) -> None:
        try:
            if pid is None:
                os.unlink(self._pid_path)
            else:
                with open(self._pid_path, "w") as fh:
                    fh.write(str(pid))
        except OSError:
            pass

    def reap_orphan(self) -> None:
        """A server left running by a Blockhost that was killed: ask it to stop, then force it."""
        try:
            with open(self._pid_path) as fh:
                pid = int(fh.read().strip())
        except (OSError, ValueError):
            return
        if _pid_alive_in(pid, self.server_dir):
            import signal
            self._log(f"[Blockhost] stopping a server left running from last time (pid {pid})")
            os.kill(pid, signal.SIGINT)
            for _ in range(60):
                time.sleep(0.5)
                if not _pid_alive_in(pid, self.server_dir):
                    break
            else:
                os.kill(pid, signal.SIGKILL)
        self._write_pid(None)

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def status(self) -> dict:
        """Same shape the UI already understands (want/pods/ready/restarts)."""
        up = self.running()
        return {"want": 1 if self.want_running else 0, "pods": 1 if up else 0,
                "ready": 1 if up and self.ready else 0, "restarts": self.restarts,
                "installed": is_installed(self.server_dir)}

    def start(self, wait_seconds: int = 180) -> str | None:
        with self._lock:
            self.want_running = True
            if self.running():
                return None
            if not is_installed(self.server_dir):
                return "the Bedrock server is not installed yet"
            env = dict(os.environ)
            if not IS_WINDOWS:
                env["LD_LIBRARY_PATH"] = "."
            # Own process group: a Ctrl+C or SIGTERM aimed at Blockhost must not kill the server
            # mid-save; Blockhost sends "stop" instead. On Linux the server also dies with us.
            extra: dict = {}
            if IS_WINDOWS:
                extra["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
            else:
                extra["start_new_session"] = True
            self.ready = False
            self.proc = subprocess.Popen(  # noqa: S603 (fixed binary path in our own dir)
                [os.path.join(self.server_dir, EXE)], cwd=self.server_dir, env=env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                bufsize=0, **extra)
            self.started_at = time.time()
            if IS_WINDOWS:
                try:
                    self._job = _windows_kill_with_parent(self.proc)
                except (OSError, AttributeError):
                    self._job = None
            self._write_pid(self.proc.pid)
            self._log("[Blockhost] server process started")
            threading.Thread(target=self._pump, args=(self.proc,), daemon=True).start()
        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline:
            if self.ready:
                return None
            if not self.running():
                return "server exited during startup. Check the Problems list on the Activity tab"
            time.sleep(0.5)
        return "server started but is not healthy. Check the Problems list on the Activity tab for pack or script errors"

    def stop(self, wait_seconds: int = 60) -> str | None:
        with self._lock:
            self.want_running = False
            proc = self.proc
            if proc is None or proc.poll() is not None:
                return None
            self.send("stop")
        try:
            proc.wait(timeout=wait_seconds)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
        self.ready = False
        time.sleep(1)  # let file handles close before world files are touched
        return None

    def send(self, cmd: str) -> str | None:
        if "\n" in cmd or "\r" in cmd:
            return "one command at a time"
        proc = self.proc
        if proc is None or proc.poll() is not None or proc.stdin is None:
            return "server is not running"
        try:
            with self._stdin_lock:
                proc.stdin.write((cmd + "\n").encode())
                proc.stdin.flush()
        except OSError as exc:
            return f"command failed: {exc}"
        return None

    def _pump(self, proc: subprocess.Popen) -> None:
        assert proc.stdout is not None
        for raw in iter(proc.stdout.readline, b""):
            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            if not line:
                continue
            self._log(line)
            for fn in list(self.listeners):
                try:
                    fn(line)
                except Exception:  # noqa: BLE001 - a listener must never stop the log pump
                    pass
            if "Server started." in line:
                self.ready = True
        code = proc.wait()
        if proc is self.proc:
            self._write_pid(None)
        self._log(f"[Blockhost] server process exited with code {code}")
        self.ready = False
        if self.want_running and proc is self.proc:
            now = time.time()
            self._crashes = [t for t in self._crashes if now - t < 600] + [now]
            if len(self._crashes) > 5:
                self._log("[Blockhost] ERROR] server crashed 5 times in 10 minutes; not restarting it again")
                self.want_running = False
                return
            self.restarts += 1
            time.sleep(5)
            if self.want_running and not self.running():
                self._log("[Blockhost] restarting server after a crash")
                threading.Thread(target=self.start, daemon=True).start()

    # -- logs ------------------------------------------------------------

    def tail(self, n: int) -> list[str]:
        lines = list(self.lines)
        return lines[-n:] if n else lines

    def since(self, seq: int) -> list[str]:
        n = self.seq - seq
        return self.tail(n) if n > 0 else []

    def tail_text(self, n: int, *, timestamps: bool = False) -> str:
        lines = self.tail(n)
        if not timestamps:
            lines = [ln.split(" ", 1)[1] if " " in ln else ln for ln in lines]
        return "\n".join(lines)

    # -- metrics ---------------------------------------------------------

    def metrics(self) -> dict:
        """Best effort CPU/memory for the server process and machine (Linux /proc only)."""
        out: dict = {"pod": {}, "node": {}}
        if sys.platform != "linux":
            return out
        try:
            pid = self.proc.pid if self.running() else None
            hz = os.sysconf("SC_CLK_TCK")
            if pid:
                with open(f"/proc/{pid}/stat") as fh:
                    f = fh.read().rsplit(")", 1)[1].split()
                cpu_s = (int(f[11]) + int(f[12])) / hz
                with open(f"/proc/{pid}/status") as fh:
                    rss = next((int(ln.split()[1]) for ln in fh if ln.startswith("VmRSS:")), 0)
                prev = getattr(self, "_cpu_prev", None)
                now = time.monotonic()
                self._cpu_prev = (now, cpu_s)
                cores = ""
                if prev and now > prev[0]:
                    cores = f"{int((cpu_s - prev[1]) / (now - prev[0]) * 1000)}m"
                out["pod"] = {"cpu": cores, "mem": f"{rss // 1024}Mi", "mem_limit": ""}
            mem = {}
            with open("/proc/meminfo") as fh:
                for ln in fh:
                    k, v = ln.split(":", 1)
                    mem[k] = int(v.split()[0])
            total, avail = mem.get("MemTotal", 0), mem.get("MemAvailable", 0)
            load1 = os.getloadavg()[0]
            ncpu = os.cpu_count() or 1
            out["node"] = {"name": platform.node(), "cpu": f"{load1:.1f} load",
                           "cpu_pct": f"{int(load1 * 100 / ncpu)}%",
                           "mem": f"{(total - avail) // 1024}Mi",
                           "mem_pct": f"{int((total - avail) * 100 / total) if total else 0}%"}
        except (OSError, ValueError, IndexError, StopIteration):
            pass
        return out

