"""Tests for the Obscura local browser provider plugin.

Obscura is the only *local* browser backend: ``create_session`` spawns a real
``obscura serve`` subprocess and returns its CDP endpoint. These tests follow
the repo rule of using real objects, not mocks: a tiny fake ``obscura`` binary
(a real Python script that serves ``/json/version`` over HTTP, exactly like the
real engine) stands in for the Rust binary, so the full spawn / poll / teardown
path is exercised for real without depending on the binary being installed.
"""

from __future__ import annotations

import json
import os
import re
import socket
import stat
import sys
import time

import pytest
import requests

from provider import ObscuraBrowserProvider

# A real Python program that mimics ``obscura serve --port N``: it serves the
# ``/json/version`` document the provider polls for, then runs until killed.
# When FAKE_ARGV_FILE is set it records its argv so a test can assert the CLI
# shape (e.g. that ``--stealth`` was forwarded).
# On Windows the fake runs through a .bat shim, so the provider's Popen process
# is cmd.exe: TerminateProcess on it would orphan the python grandchild and
# leave the port serving. This snippet makes the fake exit as soon as its
# parent disappears (pure stdlib: poll the parent process handle).
_WATCHDOG = """
import os as _os
if _os.name == "nt":
    import threading as _threading
    import ctypes as _ctypes
    import time as _time

    def _parent_watchdog():
        # Open a handle to the parent (the cmd.exe shim) ONCE and wait on it.
        # Polling OpenProcess is unreliable: while any handle to the parent
        # remains open (Popen holds one until its object is collected) the
        # exited process object stays alive, so OpenProcess keeps succeeding
        # and the watchdog never fires; the PID can also be recycled. A single
        # handle plus WaitForSingleObject signals exactly when the parent
        # terminates, with no such race.
        #
        # The restype/argtypes matter: ctypes defaults to a 32-bit c_int, which
        # truncates the 64-bit HANDLE, so WaitForSingleObject would receive a
        # garbage handle and never signal (the fake then outlives the shim).
        kernel32 = _ctypes.windll.kernel32
        kernel32.OpenProcess.restype = _ctypes.c_void_p
        kernel32.OpenProcess.argtypes = [
            _ctypes.c_uint32, _ctypes.c_int, _ctypes.c_uint32]
        kernel32.WaitForSingleObject.restype = _ctypes.c_uint32
        kernel32.WaitForSingleObject.argtypes = [_ctypes.c_void_p, _ctypes.c_uint32]
        SYNCHRONIZE = 0x00100000
        INFINITE = 0xFFFFFFFF
        ppid = _os.getppid()
        handle = None
        for _ in range(50):  # retry ~5s if the handle is momentarily unavailable
            handle = kernel32.OpenProcess(SYNCHRONIZE, False, ppid)
            if handle:
                break
            _time.sleep(0.1)
        if not handle:
            return  # cannot watch the parent; leave the fake running
        kernel32.WaitForSingleObject(handle, INFINITE)
        _os._exit(0)  # parent (cmd.exe shim) is gone

    _threading.Thread(target=_parent_watchdog, daemon=True).start()
"""

_FAKE_OBSCURA = "#!/usr/bin/env python3\n" + _WATCHDOG + """
import sys, os, json, http.server, socketserver

args = sys.argv[1:]
argv_file = os.environ.get("FAKE_ARGV_FILE")
if argv_file:
    with open(argv_file, "w") as f:
        f.write(" ".join(args))

if not args or args[0] != "serve":
    sys.exit(2)
port = None
for i, a in enumerate(args):
    if a == "--port" and i + 1 < len(args):
        port = int(args[i + 1])
if port is None:
    sys.exit(2)

ws = "ws://127.0.0.1:%d/devtools/browser" % port


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/json/version":
            body = json.dumps(
                {"Browser": "Obscura/fake", "webSocketDebuggerUrl": ws}
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *a):
        pass


with socketserver.TCPServer(("127.0.0.1", port), Handler) as srv:
    srv.serve_forever()
"""

# A fake that never serves anything: it just sleeps, so the provider's readiness
# poll times out and create_session raises.
_FAKE_OBSCURA_NEVER_READY = "#!/usr/bin/env python3\n" + _WATCHDOG + """
import time
time.sleep(60)
"""


def _write_fake(path, body: str) -> str:
    if sys.platform == "win32":
        # shutil.which cannot resolve an extensionless script on Windows, and
        # CreateProcess cannot execute a shebang script directly. Ship the
        # same script as a .py plus a .bat shim that runs it; shutil.which
        # resolves the .bat and CreateProcess runs it.
        py = path.with_suffix(".py")
        py.write_text(body)
        # Invoke the *base* interpreter, not a venv's python.exe: the venv
        # executable is itself a launcher stub that spawns the real
        # interpreter, so the chain would be cmd.exe -> launcher -> python.
        # The parent watchdog (one level up) cannot cover two indirections,
        # and terminating the shim would orphan both descendants.
        exe = getattr(sys, "_base_executable", None)
        if not exe or not os.path.exists(exe):
            exe = sys.executable
        bat = path.with_suffix(".bat")
        bat.write_text('"' + exe + '" "' + str(py) + '" %*' + chr(13) + chr(10))
        return str(bat)
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(path)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for k in (
        "OBSCURA_BIN",
        "OBSCURA_STEALTH",
        "OBSCURA_PERSIST_SESSION",
        "OBSCURA_PORT",
        "OBSCURA_STARTUP_TIMEOUT",
        "OBSCURA_CDP_URL",
        "HERMES_HOME",
    ):
        monkeypatch.delenv(k, raising=False)


@pytest.fixture
def fake_obscura(tmp_path, monkeypatch: pytest.MonkeyPatch) -> str:
    path = _write_fake(tmp_path / "obscura", _FAKE_OBSCURA)
    monkeypatch.setenv("OBSCURA_BIN", path)
    return path


# ---------------------------------------------------------------------------
# is_available
# ---------------------------------------------------------------------------


def test_is_available_false_when_binary_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OBSCURA_BIN", "/nonexistent/path/to/obscura")
    assert ObscuraBrowserProvider().is_available() is False


def test_is_available_true_with_resolvable_binary(fake_obscura: str) -> None:
    assert ObscuraBrowserProvider().is_available() is True


def test_identity() -> None:
    p = ObscuraBrowserProvider()
    assert p.name == "obscura"
    assert p.display_name == "Obscura"
    schema = p.get_setup_schema()
    assert schema["post_setup"] == "browserbase"
    assert schema["env_vars"] == []


# ---------------------------------------------------------------------------
# create_session / close_session lifecycle (real subprocess)
# ---------------------------------------------------------------------------


def test_create_session_spawns_and_returns_live_cdp_url(
    fake_obscura: str, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    argv_file = tmp_path / "argv.txt"
    monkeypatch.setenv("FAKE_ARGV_FILE", str(argv_file))
    provider = ObscuraBrowserProvider()
    session = provider.create_session("task-abc")
    try:
        assert session["session_name"].startswith("hermes_task-abc_")
        assert session["bb_session_id"]
        assert session["features"] == {"stealth": False, "local": True}

        cdp_url = session["cdp_url"]
        port = int(re.search(r":(\d+)/", cdp_url).group(1))
        assert cdp_url == f"ws://127.0.0.1:{port}/devtools/browser"

        # The endpoint the provider returned is actually reachable.
        resp = requests.get(f"http://127.0.0.1:{port}/json/version", timeout=3)
        assert resp.ok
        assert resp.json()["webSocketDebuggerUrl"] == cdp_url
        assert "--storage-dir" not in argv_file.read_text().split()
    finally:
        assert provider.close_session(session["bb_session_id"]) is True

    # After close the process is gone, so the port stops serving. On Windows the
    # fake runs through a cmd.exe shim, so the python grandchild can briefly
    # outlive the handle the provider terminates; poll instead of a fixed sleep
    # so the check is not racy.
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            requests.get(f"http://127.0.0.1:{port}/json/version", timeout=1)
        except requests.RequestException:
            break
        time.sleep(0.1)
    else:
        pytest.fail(f"port {port} still served after close_session")


def test_close_unknown_session_returns_false(fake_obscura: str) -> None:
    assert ObscuraBrowserProvider().close_session("nope") is False


def test_create_session_raises_when_binary_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OBSCURA_BIN", "/nonexistent/path/to/obscura")
    with pytest.raises(ValueError, match="Obscura binary not found"):
        ObscuraBrowserProvider().create_session("task-1")


def test_create_session_raises_when_cdp_never_ready(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _write_fake(tmp_path / "obscura", _FAKE_OBSCURA_NEVER_READY)
    monkeypatch.setenv("OBSCURA_BIN", path)
    monkeypatch.setenv("OBSCURA_STARTUP_TIMEOUT", "0.5")
    with pytest.raises(RuntimeError, match="did not become ready"):
        ObscuraBrowserProvider().create_session("task-2")


def test_stealth_flag_forwarded(
    fake_obscura: str, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    argv_file = tmp_path / "argv.txt"
    monkeypatch.setenv("FAKE_ARGV_FILE", str(argv_file))
    monkeypatch.setenv("OBSCURA_STEALTH", "true")
    provider = ObscuraBrowserProvider()
    session = provider.create_session("task-3")
    try:
        assert session["features"]["stealth"] is True
        assert "--stealth" in argv_file.read_text().split()
    finally:
        provider.close_session(session["bb_session_id"])


def test_session_persistence_uses_the_hermes_profile_cache(
    fake_obscura: str, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    argv_file = tmp_path / "argv.txt"
    hermes_home = tmp_path / "profile"
    storage_dir = hermes_home / "cache" / "obscura"
    monkeypatch.setenv("FAKE_ARGV_FILE", str(argv_file))
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.setenv("OBSCURA_PERSIST_SESSION", "true")

    provider = ObscuraBrowserProvider()
    session = provider.create_session("task-persistent")
    try:
        args = argv_file.read_text().split()
        assert args[args.index("--storage-dir") + 1] == str(storage_dir)
        assert storage_dir.is_dir()
    finally:
        provider.close_session(session["bb_session_id"])


def test_port_override_is_honored(
    fake_obscura: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    port = _free_port()
    monkeypatch.setenv("OBSCURA_PORT", str(port))
    provider = ObscuraBrowserProvider()
    session = provider.create_session("task-4")
    try:
        assert session["cdp_url"] == f"ws://127.0.0.1:{port}/devtools/browser"
    finally:
        provider.close_session(session["bb_session_id"])


# ---------------------------------------------------------------------------
# Remote mode (OBSCURA_CDP_URL): connect to an already-running server
# (e.g. obscura in Docker) instead of spawning a local process.
# ---------------------------------------------------------------------------


import threading  # noqa: E402
import http.server  # noqa: E402


class _FakeRemoteServer:
    """A real HTTP server that answers /json/version like a running obscura."""

    def __init__(self, port: int):
        ws = "ws://127.0.0.1:%d/devtools/browser" % port
        payload = json.dumps(
            {"Browser": "Obscura/fake-remote", "webSocketDebuggerUrl": ws}
        ).encode()

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/json/version":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, *a):
                pass

        self._httpd = http.server.HTTPServer(("127.0.0.1", port), Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self.ws = ws

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._httpd.shutdown()


def test_remote_mode_is_available_without_binary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No local binary, but a server URL is set: still available.
    monkeypatch.setenv("OBSCURA_BIN", "/nonexistent/obscura")
    monkeypatch.setenv("OBSCURA_CDP_URL", "http://127.0.0.1:9222")
    assert ObscuraBrowserProvider().is_available() is True


def test_remote_mode_connects_without_spawning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No OBSCURA_BIN at all: prove create_session never tries to spawn.
    monkeypatch.setenv("OBSCURA_BIN", "/nonexistent/obscura")
    port = _free_port()
    with _FakeRemoteServer(port) as server:
        monkeypatch.setenv("OBSCURA_CDP_URL", f"http://127.0.0.1:{port}")
        provider = ObscuraBrowserProvider()
        session = provider.create_session("task-remote")
        assert session["cdp_url"] == server.ws
        assert session["features"]["remote"] is True
        assert session["features"]["local"] is False
        # No process was tracked; close is a no-op that reports success.
        assert provider._procs == {}
        assert provider.close_session(session["bb_session_id"]) is True


def test_remote_mode_normalizes_ws_and_trailing_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = _free_port()
    with _FakeRemoteServer(port):
        # ws:// scheme and a /devtools/... path should both be tolerated.
        monkeypatch.setenv("OBSCURA_CDP_URL", f"ws://127.0.0.1:{port}/devtools/browser")
        session = ObscuraBrowserProvider().create_session("task-remote-2")
        assert session["features"]["remote"] is True


def test_remote_mode_raises_when_server_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OBSCURA_CDP_URL", f"http://127.0.0.1:{_free_port()}")
    monkeypatch.setenv("OBSCURA_STARTUP_TIMEOUT", "1")
    with pytest.raises(RuntimeError, match="did not respond"):
        ObscuraBrowserProvider().create_session("task-remote-3")
