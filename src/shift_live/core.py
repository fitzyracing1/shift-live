"""Supervisor, health checks, backoff and status file for shift-live."""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Callable, Dict, List, Optional

TUNNEL_URL_RE = re.compile(r"https://[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.trycloudflare\.com(?![a-z0-9.-])", re.I)


def state_dir() -> str:
    override = os.environ.get("SHIFT_LIVE_DIR")
    if override:
        return os.path.abspath(override)
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = xdg if xdg else os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "shift-live")


def status_path() -> str:
    return os.path.join(state_dir(), "status.json")


def pid_path() -> str:
    return os.path.join(state_dir(), "supervisor.pid")


def log_path() -> str:
    return os.path.join(state_dir(), "shift-live.log")


def ensure_dir() -> str:
    d = state_dir()
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


def write_json_private(path: str, data: dict) -> None:
    ensure_dir()
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def read_status() -> Optional[dict]:
    try:
        with open(status_path(), "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def backoff_delay(attempt: int, base: float = 1.0, factor: float = 2.0, cap: float = 60.0) -> float:
    """Exponential backoff: base * factor**attempt, capped."""
    if attempt < 0:
        attempt = 0
    try:
        d = base * (factor ** attempt)
    except OverflowError:
        d = cap
    return float(min(d, cap))


def extract_tunnel_url(text: str) -> Optional[str]:
    m = TUNNEL_URL_RE.search(text or "")
    return m.group(0).lower() if m else None


def http_get_json(url: str, timeout: float = 5.0):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read(1 << 20).decode("utf-8", "replace") or "null")
    except urllib.error.HTTPError as exc:
        return exc.code, None
    except (urllib.error.URLError, OSError, ValueError):
        return None, None


def health_ok(port: int, host: str = "127.0.0.1", timeout: float = 5.0) -> bool:
    status, body = http_get_json("http://%s:%d/health" % (host, port), timeout)
    return status == 200 and isinstance(body, dict) and body.get("ok") is True


def mcp_handshake(url: str, token: Optional[str], timeout: float = 15.0) -> dict:
    """POST initialize then tools/list to an MCP endpoint."""
    def post(body, sid=None):
        req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST")
        req.add_header("Content-Type", "application/json")
        req.add_header("Accept", "application/json, text/event-stream")
        if token:
            req.add_header("Authorization", "Bearer " + token)
        if sid:
            req.add_header("Mcp-Session-Id", sid)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read(1 << 20).decode("utf-8", "replace")
                ctype = resp.headers.get("Content-Type", "")
                sid_out = resp.headers.get("Mcp-Session-Id")
                status = resp.status
        except urllib.error.HTTPError as exc:
            return exc.code, None, None
        except (urllib.error.URLError, OSError) as exc:
            return None, None, str(getattr(exc, "reason", exc))
        if "text/event-stream" in ctype:
            for line in raw.splitlines():
                if line.startswith("data:"):
                    raw = line[5:].strip()
                    break
        try:
            return status, json.loads(raw) if raw.strip() else None, sid_out
        except ValueError:
            return status, None, sid_out

    status, body, sid = post({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                              "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                                         "clientInfo": {"name": "shift-live", "version": "0.1.0"}}})
    if status is None:
        return {"ok": False, "error": "unreachable: %s" % sid}
    if status == 401:
        return {"ok": False, "status": 401, "error": "unauthorized (token missing or wrong)"}
    if not isinstance(body, dict) or "result" not in body:
        return {"ok": False, "status": status, "error": "initialize failed"}
    out = {"ok": True, "protocolVersion": body["result"].get("protocolVersion"),
           "serverInfo": body["result"].get("serverInfo")}
    st2, b2, _ = post({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, sid if isinstance(sid, str) else None)
    if isinstance(b2, dict) and isinstance(b2.get("result"), dict):
        out["tool_count"] = len(b2["result"].get("tools") or [])
    return out


def read_shift_mcp_token() -> Optional[str]:
    env = os.environ.get("SHIFT_MCP_TOKEN")
    if env:
        return env.strip()
    cfg = os.environ.get("SHIFT_MCP_CONFIG_DIR") or os.path.join(
        os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config"), "shift-mcp")
    try:
        with open(os.path.join(cfg, "token"), "r", encoding="utf-8") as fh:
            return fh.read().strip() or None
    except OSError:
        return None


def find_shift_mcp_cmd() -> List[str]:
    exe = shutil.which("shift-mcp")
    if exe:
        return [exe]
    return [sys.executable, "-m", "shift_mcp"]


class Supervisor:
    """Keeps shift-mcp (Streamable HTTP) and optionally a cloudflared tunnel alive."""

    def __init__(self, port: int = 8765, tunnel: bool = True, server_cmd: Optional[List[str]] = None,
                 server_args: Optional[List[str]] = None, cloudflared: str = "cloudflared",
                 interval: float = 5.0, backoff_base: float = 1.0, backoff_cap: float = 60.0,
                 failures_before_restart: int = 3, startup_grace: float = 10.0,
                 log: Optional[Callable[[str], None]] = None) -> None:
        self.port = int(port)
        self.tunnel = bool(tunnel)
        self.server_cmd = list(server_cmd) if server_cmd else find_shift_mcp_cmd()
        self.server_args = list(server_args or [])
        self.cloudflared = cloudflared
        self.interval = float(interval)
        self.backoff_base = float(backoff_base)
        self.backoff_cap = float(backoff_cap)
        self.failures_before_restart = int(failures_before_restart)
        self.startup_grace = float(startup_grace)
        self.log = log or (lambda m: None)
        self.server: Optional[subprocess.Popen] = None
        self.tunnel_proc: Optional[subprocess.Popen] = None
        self.tunnel_url: Optional[str] = None
        self.server_restarts = 0
        self.tunnel_restarts = 0
        self.server_failures = 0
        self.server_attempt = 0
        self.tunnel_attempt = 0
        self.next_server_start = 0.0
        self.next_tunnel_start = 0.0
        self.server_started_at = 0.0
        self.stop_event = threading.Event()
        self.started_at = now_iso()
        self.last_health: Optional[bool] = None
        self.events: List[str] = []
        self._exit_handled: Optional[subprocess.Popen] = None

    # -- helpers ---------------------------------------------------------
    def _event(self, msg: str) -> None:
        line = "%s %s" % (now_iso(), msg)
        self.events = (self.events + [line])[-20:]
        self.log(line)
        try:
            ensure_dir()
            with open(log_path(), "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError:
            pass

    @staticmethod
    def _alive(p: Optional[subprocess.Popen]) -> bool:
        return p is not None and p.poll() is None

    @staticmethod
    def _stop_proc(p: Optional[subprocess.Popen]) -> None:
        if p is None:
            return
        if p.poll() is not None:
            if p.stdout is not None:
                try:
                    p.stdout.close()
                except OSError:
                    pass
            return
        try:
            os.killpg(p.pid, signal.SIGTERM)
        except OSError:
            p.terminate()
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                p.kill()

    # -- server ----------------------------------------------------------
    def start_server(self) -> None:
        cmd = self.server_cmd + ["serve", "--http", "--host", "127.0.0.1", "--port", str(self.port)] + self.server_args
        self.server = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL, start_new_session=True)
        self.server_started_at = time.time()
        self.server_failures = 0
        self._event("started shift-mcp pid=%d port=%d" % (self.server.pid, self.port))

    def restart_server(self, reason: str) -> None:
        self._stop_proc(self.server)
        self._exit_handled = self.server  # deliberate stop; don't count it again as a crash
        self.server_restarts += 1
        delay = backoff_delay(self.server_attempt, self.backoff_base, cap=self.backoff_cap)
        self.server_attempt += 1
        self.next_server_start = time.time() + delay
        self._event("shift-mcp restart scheduled in %.1fs (%s)" % (delay, reason))
        # tunnel points at the server; restart it too so it reconnects cleanly
        if self._alive(self.tunnel_proc):
            self._stop_proc(self.tunnel_proc)
            self.tunnel_url = None
            self.next_tunnel_start = self.next_server_start + 0.5

    # -- tunnel ----------------------------------------------------------
    def start_tunnel(self) -> None:
        exe = shutil.which(self.cloudflared)
        if exe is None:
            self._event("cloudflared not found; tunnel disabled until it is installed (pkg install cloudflared)")
            self.next_tunnel_start = time.time() + self.backoff_cap
            return
        self.tunnel_url = None
        self.tunnel_proc = subprocess.Popen(
            [exe, "tunnel", "--url", "http://127.0.0.1:%d" % self.port],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1, start_new_session=True)
        self._event("started cloudflared pid=%d" % self.tunnel_proc.pid)
        threading.Thread(target=self._read_tunnel, args=(self.tunnel_proc,), daemon=True).start()

    def _read_tunnel(self, proc: subprocess.Popen) -> None:
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                if self.tunnel_url is None:
                    u = extract_tunnel_url(line)
                    if u:
                        self.tunnel_url = u
                        self.tunnel_attempt = 0
                        self._event("tunnel url %s" % u)
        except (OSError, ValueError):
            pass

    # -- status ----------------------------------------------------------
    def status(self, state: str = "running") -> dict:
        url = self.tunnel_url
        return {
            "state": state,
            "updated_at": now_iso(),
            "started_at": self.started_at,
            "supervisor_pid": os.getpid(),
            "port": self.port,
            "server": {
                "running": self._alive(self.server),
                "pid": self.server.pid if self.server else None,
                "healthy": self.last_health,
                "restarts": self.server_restarts,
                "local_endpoint": "http://127.0.0.1:%d/mcp" % self.port,
            },
            "tunnel": {
                "enabled": self.tunnel,
                "running": self._alive(self.tunnel_proc),
                "pid": self.tunnel_proc.pid if self.tunnel_proc else None,
                "url": url,
                "endpoint": (url + "/mcp") if url else None,
                "restarts": self.tunnel_restarts,
            },
            "recent_events": self.events[-10:],
        }

    def write_status(self, state: str = "running") -> None:
        try:
            write_json_private(status_path(), self.status(state))
        except OSError:
            pass

    # -- loop ------------------------------------------------------------
    def tick(self) -> None:
        now = time.time()
        # server process
        if not self._alive(self.server):
            if self.server is not None and self.server is not self._exit_handled:
                self._exit_handled = self.server
                self.restart_server("process exited (code %s)" % self.server.returncode)
            elif now >= self.next_server_start:
                self.start_server()
        else:
            if now - self.server_started_at >= self.startup_grace:
                ok = health_ok(self.port)
                self.last_health = ok
                if ok:
                    self.server_failures = 0
                    if now - self.server_started_at > 60:
                        self.server_attempt = 0
                else:
                    self.server_failures += 1
                    if self.server_failures >= self.failures_before_restart:
                        self.restart_server("health check failed %d times" % self.server_failures)
            pass
        # tunnel process
        if self.tunnel and self._alive(self.server) and not self._alive(self.tunnel_proc) and now >= self.next_tunnel_start:
            if self.tunnel_proc is not None:
                self.tunnel_restarts += 1
                delay = backoff_delay(self.tunnel_attempt, self.backoff_base, cap=self.backoff_cap)
                self.tunnel_attempt += 1
                self.next_tunnel_start = now + delay
                if self.tunnel_proc.stdout is not None:
                    try:
                        self.tunnel_proc.stdout.close()
                    except OSError:
                        pass
                self.tunnel_proc = None
                self.tunnel_url = None
                self._event("cloudflared exited; restart in %.1fs" % delay)
            else:
                self.start_tunnel()
        self.write_status()

    def run(self, max_seconds: Optional[float] = None) -> int:
        ensure_dir()
        with open(pid_path(), "w") as fh:
            fh.write(str(os.getpid()))
        self._event("supervisor started")

        def _sig(signum, frame):
            self.stop_event.set()
        try:
            signal.signal(signal.SIGTERM, _sig)
            signal.signal(signal.SIGINT, _sig)
        except ValueError:
            pass
        start = time.time()
        try:
            while not self.stop_event.is_set():
                self.tick()
                if max_seconds is not None and time.time() - start >= max_seconds:
                    break
                self.stop_event.wait(self.interval)
        finally:
            self._stop_proc(self.tunnel_proc)
            self._stop_proc(self.server)
            for p in (self.tunnel_proc,):
                if p is not None and p.stdout is not None:
                    try:
                        p.stdout.close()
                    except OSError:
                        pass
            self._event("supervisor stopped")
            self.write_status("stopped")
            try:
                os.remove(pid_path())
            except OSError:
                pass
        return 0


def supervisor_pid() -> Optional[int]:
    try:
        with open(pid_path()) as fh:
            pid = int(fh.read().strip())
    except (OSError, ValueError):
        return None
    try:
        os.kill(pid, 0)
        return pid
    except OSError:
        return None
