"""A background helper that makes the Plasma widget answer at once.

Run as a command, every widget click starts Python (about a quarter of a
second) and negotiates a fresh encrypted session with the bulb (another half
second or so). The daemon stays up instead: it keeps each local bulb's
connection open, with a heartbeat so the bulb does not drop it, and runs the
widget's commands in-process. A click then costs one round trip to the bulb.

The widget sends the same arguments it would give the command line and gets
back what the command would have printed, so both paths behave the same; when
the daemon is not running, the widget simply runs the command.

It listens on 127.0.0.1 only, on a port the system picks, and writes that
address with a random token to ``$XDG_RUNTIME_DIR/tuya-light/daemon.json``
(readable by you only). A request without the token is refused, so neither
another user on the machine nor a web page can drive the light through it.
Without a private ``$XDG_RUNTIME_DIR`` it does not start.
"""

from __future__ import annotations

import argparse
import contextlib
import hmac
import io
import json
import os
import secrets
import shlex
import shutil
import signal
import stat
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import backend
from .config import Device
from .light import BaseLight

SERVICE = "tuya-light-daemon.service"
HEARTBEAT_SECONDS = 10.0
MAX_BODY = 64 * 1024
# Commands that are interactive, long-running or start servers of their own.
REFUSED = {"setup", "mcp", "serve", "daemon", "link", "unlink"}


class UnsafeRuntimeDir(Exception):
    pass


def info_path() -> Path:
    base = os.environ.get("XDG_RUNTIME_DIR")
    if not base:
        raise UnsafeRuntimeDir("XDG_RUNTIME_DIR is not set")
    return Path(base) / "tuya-light" / "daemon.json"


def _private_dir(path: Path) -> None:
    """Create the directory owner-only, or make sure an existing one is ours
    and closed to others (the token must never be readable by anyone else)."""
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or info.st_mode & 0o077):
        raise UnsafeRuntimeDir(f"{path} is not a private directory of this user")


class _Kept:
    """A pooled light lent to one command: everything passes through, except
    that closing it leaves the connection open for the next command."""

    def __init__(self, light: BaseLight) -> None:
        self._light = light

    def __getattr__(self, name):
        return getattr(self._light, name)

    def close(self) -> None:
        pass


class Pool:
    """Open local lights by device, reopened when the device's address, key
    or protocol version changes (after `tuya-light setup`, for instance)."""

    def __init__(self, opener=backend.open_light) -> None:
        self._open = opener
        self._lights: dict[str, tuple[tuple, BaseLight]] = {}
        self.reused = False  # whether the last command got an already open connection

    @staticmethod
    def _fingerprint(device: Device) -> tuple:
        return (device.ip, device.key, device.version)

    def open_light(self, device: Device, *, timeout: float = 3.0,
                   transport: str | None = None) -> BaseLight:
        if backend.transport_for(device, transport) != "local":
            return self._open(device, timeout=timeout, transport=transport)
        kept = self._lights.get(device.id)
        if kept is not None and kept[0] != self._fingerprint(device):
            self.drop(device.id)
            kept = None
        if kept is None:
            kept = (self._fingerprint(device), self._open(device, timeout=timeout, transport="local"))
            self._lights[device.id] = kept
        else:
            self.reused = True
        kept[1].device = device  # a rename shows at once
        return _Kept(kept[1])

    def drop(self, device_id: str | None = None) -> None:
        """Close one light's connection, or every one; the next command reopens it."""
        for key in [device_id] if device_id else list(self._lights):
            kept = self._lights.pop(key, None)
            if kept is not None:
                with contextlib.suppress(Exception):
                    kept[1].close()

    def heartbeat(self) -> None:
        for key, (_, light) in list(self._lights.items()):
            bulb = getattr(light, "bulb", None)
            try:
                answer = bulb.heartbeat() if bulb is not None else None
            except Exception:
                answer = {"Error": "heartbeat failed"}
            if isinstance(answer, dict) and answer.get("Error"):
                self.drop(key)


class Runner:
    """Runs command-line arguments in this process, one command at a time,
    over the pooled connections."""

    def __init__(self, pool: Pool | None = None) -> None:
        self.pool = pool or Pool()
        self.lock = threading.Lock()

    def run(self, args: list[str]) -> dict:
        with self.lock:
            self.pool.reused = False
            answer = self._run(args)
            if answer["code"] == 2 and self.pool.reused:
                # A bulb may close an idle connection without a word, which only
                # shows when the next command gets no answer. Say nothing and run
                # it once more on a fresh connection; a failed command changed
                # nothing (a toggle reads the state first), so that is safe.
                answer = self._run(args)
            return answer

    def _run(self, args: list[str]) -> dict:
        from . import cli

        out, err = io.StringIO(), io.StringIO()
        saved, backend.open_light = backend.open_light, self.pool.open_light
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                try:
                    if cli.build_parser().parse_args(args).cmd in REFUSED:
                        print("tuya-light: run this one as a command, not through the daemon",
                              file=sys.stderr)
                        code = 1
                    else:
                        code = cli.main(args)
                except SystemExit as exit_:
                    code = exit_.code
                    if not isinstance(code, int):
                        if code is not None:
                            print(code, file=sys.stderr)
                        code = 0 if code is None else 1
                except Exception as error:  # a surprise must not take the daemon down
                    print(f"tuya-light: {type(error).__name__}: {error}", file=sys.stderr)
                    code = 1
        finally:
            backend.open_light = saved
            backend.override = None
        if code == 2:
            # The light did not answer: start the next command on a fresh connection.
            self.pool.drop()
        return {"code": code, "stdout": out.getvalue(), "stderr": err.getvalue()}

    def heartbeat(self) -> None:
        with self.lock:
            self.pool.heartbeat()


class Handler(BaseHTTPRequestHandler):
    server_version = "tuya-light"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args) -> None:  # nothing per request
        pass

    def _reply(self, status: int, data: dict) -> None:
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _allowed(self) -> bool:
        host = self.headers.get("Host", "")
        expected = f"127.0.0.1:{self.server.server_address[1]}"
        given = self.headers.get("Authorization", "")
        return host == expected and hmac.compare_digest(given, f"Bearer {self.server.token}")

    def do_GET(self) -> None:
        self._reply(404, {"error": "not found"})

    def do_POST(self) -> None:
        if self.path != "/run":
            self._reply(404, {"error": "not found"})
            return
        if not self._allowed():
            self._reply(403, {"error": "forbidden"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 < length <= MAX_BODY:
                raise ValueError("bad length")
            body = json.loads(self.rfile.read(length))
            args = shlex.split(body["args"]) if isinstance(body["args"], str) else body["args"]
            if not all(isinstance(a, str) for a in args):
                raise ValueError("arguments must be text")
        except (ValueError, KeyError, TypeError):
            self._reply(400, {"error": "expected {\"args\": \"...\"}"})
            return
        self._reply(200, self.server.runner.run(args))


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, runner: Runner, port: int = 0) -> None:
        super().__init__(("127.0.0.1", port), Handler)
        self.runner = runner
        self.token = secrets.token_urlsafe(32)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"


def write_info(server: Server, path: Path | None = None) -> Path:
    path = path or info_path()
    _private_dir(path.parent)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".daemon-", suffix=".json")  # 0600, new
    try:
        with os.fdopen(fd, "w") as f:
            json.dump({"url": server.url, "token": server.token, "pid": os.getpid()}, f)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return path


def serve(port: int = 0) -> int:
    runner = Runner()
    server = Server(runner, port)
    try:
        path = write_info(server)
    except UnsafeRuntimeDir as err:
        server.server_close()
        print(f"tuya-light: {err}; not starting the daemon (the widget still works without it)",
              file=sys.stderr)
        return 1
    stop = threading.Event()

    def beat() -> None:
        while not stop.wait(HEARTBEAT_SECONDS):
            runner.heartbeat()

    threading.Thread(target=beat, name="heartbeat", daemon=True).start()
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown).start())
    print(f"tuya-light daemon on {server.url}", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        runner.pool.drop()
        with contextlib.suppress(OSError):
            if json.loads(path.read_text()).get("pid") == os.getpid():
                path.unlink()
    return 0


# -- systemd user service ----------------------------------------------------


def _unit_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "systemd" / "user" / SERVICE


def install_service(run=None) -> int:
    from . import web

    run = run or web.subprocess.run
    if not shutil.which("systemctl"):
        print("tuya-light: systemctl not found; run `tuya-light daemon` from your session's "
              "autostart instead", file=sys.stderr)
        return 1
    env = {k: os.environ[k] for k in web.UNIT_ENV if os.environ.get(k)}
    text = "\n".join([
        "[Unit]",
        "Description=Tuya Light widget helper (keeps the bulbs' connections open)",
        "Documentation=https://github.com/YakupEmreYerli/tuya-light#instant-widget",
        "",
        "[Service]",
        "Type=simple",
        "ExecStart=" + " ".join(web._sd_quote(a) for a in web._command() + ["daemon"]),
        *(f"Environment={web._sd_quote(f'{k}={v}')}" for k, v in sorted(env.items())),
        "Restart=on-failure",
        "RestartSec=5",
        "NoNewPrivileges=yes",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ])
    path = _unit_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    for args in (("daemon-reload",), ("enable", SERVICE), ("restart", SERVICE)):
        done = web._systemctl(run, *args)
        if done.returncode != 0:
            print(f"tuya-light: systemctl --user {' '.join(args)} failed: "
                  f"{(done.stderr or '').strip()}", file=sys.stderr)
            return 1
    print(f"Installed {path} and started it; the widget now answers at once.")
    return 0


def remove_service(run=None) -> int:
    from . import web

    run = run or web.subprocess.run
    path = _unit_path()
    if shutil.which("systemctl"):
        web._systemctl(run, "disable", "--now", SERVICE)
    existed = path.exists()
    path.unlink(missing_ok=True)
    if shutil.which("systemctl"):
        web._systemctl(run, "daemon-reload")
    print(f"Stopped and removed {path}." if existed else "No daemon service was installed.")
    return 0


def main(args: argparse.Namespace) -> int:
    if args.install_service:
        return install_service()
    if args.remove_service:
        return remove_service()
    return serve(args.port)
