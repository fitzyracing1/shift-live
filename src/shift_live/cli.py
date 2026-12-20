"""Command-line interface for shift-live."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from typing import List, Optional

from . import __version__
from .core import (
    Supervisor,
    ensure_dir,
    find_shift_mcp_cmd,
    health_ok,
    log_path,
    mcp_handshake,
    read_shift_mcp_token,
    read_status,
    state_dir,
    status_path,
    supervisor_pid,
)

BOOT_SCRIPT_NAME = "shift-live.sh"


def _add_run_args(p):
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--no-tunnel", action="store_true", help="do not start cloudflared")
    p.add_argument("--interval", type=float, default=5.0, help="health check interval seconds")
    p.add_argument("--enable", action="append", default=[], help="shift-mcp opt-in group to enable (repeatable)")


def build_parser():
    p = argparse.ArgumentParser(prog="shift-live", description="Always-on supervised shift-mcp server and tunnel for Termux.")
    p.add_argument("--version", action="version", version="shift-live " + __version__)
    sub = p.add_subparsers(dest="command")
    run = sub.add_parser("run", help="run the supervisor in the foreground")
    _add_run_args(run)
    run.add_argument("--max-seconds", type=float, default=None, help=argparse.SUPPRESS)
    st = sub.add_parser("start", help="start the supervisor in the background")
    _add_run_args(st)
    sub.add_parser("stop", help="stop the background supervisor")
    stat = sub.add_parser("status", help="show status.json")
    stat.add_argument("--json", action="store_true")
    chk = sub.add_parser("check", help="live /health and MCP handshake check")
    chk.add_argument("--port", type=int, default=8765)
    chk.add_argument("--url", help="check this public base URL or /mcp endpoint instead of loopback")
    chk.add_argument("--json", action="store_true")
    boot = sub.add_parser("install-boot", help="install a Termux:Boot script that starts shift-live")
    boot.add_argument("--boot-dir", default=os.path.join(os.path.expanduser("~"), ".termux", "boot"))
    boot.add_argument("--port", type=int, default=8765)
    boot.add_argument("--no-tunnel", action="store_true")
    sub.add_parser("doctor", help="check prerequisites")
    return p


def _server_args(args) -> List[str]:
    out: List[str] = []
    for g in getattr(args, "enable", []) or []:
        out += ["--enable", g]
    return out


def cmd_run(args) -> int:
    if supervisor_pid():
        print("shift-live is already running (pid %d)" % supervisor_pid(), file=sys.stderr)
        return 1
    sup = Supervisor(port=args.port, tunnel=not args.no_tunnel, server_args=_server_args(args),
                     interval=args.interval, log=lambda m: print(m, file=sys.stderr, flush=True))
    return sup.run(max_seconds=args.max_seconds)


def cmd_start(args) -> int:
    pid = supervisor_pid()
    if pid:
        print("already running (pid %d)" % pid)
        return 0
    ensure_dir()
    cmd = [sys.executable, "-m", "shift_live", "run", "--port", str(args.port), "--interval", str(args.interval)]
    if args.no_tunnel:
        cmd.append("--no-tunnel")
    for g in args.enable:
        cmd += ["--enable", g]
    logf = open(os.path.join(state_dir(), "supervisor.out"), "a")
    subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=logf, stderr=logf, start_new_session=True)
    for _ in range(50):
        time.sleep(0.2)
        if supervisor_pid():
            break
    pid = supervisor_pid()
    print("shift-live started (pid %s); status: %s" % (pid, status_path()) if pid else "shift-live did not start; see %s" % log_path())
    return 0 if pid else 1


def cmd_stop(args) -> int:
    pid = supervisor_pid()
    if not pid:
        print("shift-live is not running")
        return 0
    os.kill(pid, signal.SIGTERM)
    for _ in range(60):
        time.sleep(0.2)
        if not supervisor_pid():
            print("stopped")
            return 0
    print("supervisor did not stop in time", file=sys.stderr)
    return 1


def cmd_status(args) -> int:
    st = read_status()
    pid = supervisor_pid()
    if st is None:
        print("no status yet (%s)" % status_path())
        return 1
    st["supervisor_alive"] = pid is not None
    if args.json:
        print(json.dumps(st, indent=2))
        return 0
    print("shift-live: %s (supervisor %s)" % (st.get("state"), "alive" if pid else "not running"))
    srv = st.get("server", {})
    tun = st.get("tunnel", {})
    print("  server: running=%s healthy=%s restarts=%s %s" % (srv.get("running"), srv.get("healthy"), srv.get("restarts"), srv.get("local_endpoint")))
    print("  tunnel: enabled=%s running=%s restarts=%s" % (tun.get("enabled"), tun.get("running"), tun.get("restarts")))
    if tun.get("endpoint"):
        print("  remote MCP endpoint: %s" % tun["endpoint"])
        print("  auth: Authorization: Bearer <token>  (token: shift-mcp token)")
    print("  updated: %s" % st.get("updated_at"))
    return 0


def cmd_check(args) -> int:
    token = read_shift_mcp_token()
    if args.url:
        base = args.url.rstrip("/")
        mcp = base if base.endswith("/mcp") else base + "/mcp"
        health = None
    else:
        mcp = "http://127.0.0.1:%d/mcp" % args.port
        health = health_ok(args.port)
    res = mcp_handshake(mcp, token)
    report = {"endpoint": mcp, "health_ok": health, "handshake": res, "token_found": token is not None}
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        if health is not None:
            print("health:    %s" % ("ok" if health else "FAIL"))
        print("handshake: %s" % ("ok (%s, %s tools)" % ((res.get("serverInfo") or {}).get("name"), res.get("tool_count", "?"))
                                 if res.get("ok") else "FAIL: %s" % res.get("error")))
    return 0 if res.get("ok") and health is not False else 1


def boot_script(port: int, tunnel: bool) -> str:
    extra = " --no-tunnel" if not tunnel else ""
    return ("#!%s/bin/sh\n" % os.environ.get("PREFIX", "/data/data/com.termux/files/usr")
            + "# Installed by shift-live. Starts the supervised shift-mcp server when the phone boots.\n"
            + "termux-wake-lock 2>/dev/null || true\n"
            + "shift-live start --port %d%s\n" % (port, extra))


def cmd_install_boot(args) -> int:
    os.makedirs(args.boot_dir, exist_ok=True)
    path = os.path.join(args.boot_dir, BOOT_SCRIPT_NAME)
    with open(path, "w") as fh:
        fh.write(boot_script(args.port, not args.no_tunnel))
    os.chmod(path, 0o700)
    print("installed %s" % path)
    print("Install the Termux:Boot app from F-Droid and open it once so it can start on boot.")
    return 0


def cmd_doctor(args) -> int:
    rows = {
        "python": sys.version.split()[0],
        "termux": "com.termux" in os.environ.get("PREFIX", ""),
        "shift-mcp": shutil.which("shift-mcp") or ("python -m shift_mcp" if _has_module("shift_mcp") else None),
        "cloudflared": shutil.which("cloudflared"),
        "termux-wake-lock": shutil.which("termux-wake-lock"),
        "boot_dir": os.path.join(os.path.expanduser("~"), ".termux", "boot"),
        "state_dir": state_dir(),
        "supervisor_pid": supervisor_pid(),
    }
    print(json.dumps(rows, indent=2))
    return 0


def _has_module(name: str) -> bool:
    import importlib.util
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cmds = {"run": cmd_run, "start": cmd_start, "stop": cmd_stop, "status": cmd_status,
            "check": cmd_check, "install-boot": cmd_install_boot, "doctor": cmd_doctor}
    if args.command in cmds:
        return cmds[args.command](args)
    parser.print_help()
    return 2
