import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src")
sys.path.insert(0, SRC)
MCP_SRC = "/workspace/shift-mcp/src"

from shift_live import core  # noqa: E402
from shift_live.core import Supervisor, backoff_delay, extract_tunnel_url  # noqa: E402


class UnitTests(unittest.TestCase):
    def test_backoff(self):
        self.assertEqual([backoff_delay(i) for i in range(5)], [1.0, 2.0, 4.0, 8.0, 16.0])
        self.assertEqual(backoff_delay(20), 60.0)
        self.assertEqual(backoff_delay(-3), 1.0)
        self.assertEqual(backoff_delay(10000), 60.0)
        self.assertEqual(backoff_delay(2, base=0.5, cap=10), 2.0)

    def test_extract(self):
        self.assertEqual(extract_tunnel_url("INF |  https://aa-bb-cc.trycloudflare.com  |"), "https://aa-bb-cc.trycloudflare.com")
        self.assertIsNone(extract_tunnel_url("https://aa.trycloudflare.com.evil.io"))
        self.assertIsNone(extract_tunnel_url("nothing"))


class SupervisorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.saved = {k: os.environ.get(k) for k in ("SHIFT_LIVE_DIR", "SHIFT_MCP_CONFIG_DIR", "PYTHONPATH", "SHIFT_MCP_TOKEN")}
        os.environ["SHIFT_LIVE_DIR"] = os.path.join(self.tmp.name, "live")
        os.environ["SHIFT_MCP_CONFIG_DIR"] = os.path.join(self.tmp.name, "mcp")
        os.environ.pop("SHIFT_MCP_TOKEN", None)
        os.environ["PYTHONPATH"] = MCP_SRC + os.pathsep + SRC
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        self.bin = os.path.join(self.tmp.name, "bin")
        os.makedirs(self.bin)

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def fake_cloudflared(self, url="https://live-fake.trycloudflare.com", die_after=None):
        p = os.path.join(self.bin, "cloudflared")
        body = "#!/bin/sh\necho 'INF |  %s  |'\n" % url
        body += ("sleep %s\nexit 1\n" % die_after) if die_after else "sleep 60\n"
        with open(p, "w") as fh:
            fh.write(body)
        os.chmod(p, 0o755)
        return p

    def wait_for(self, pred, timeout=20):
        end = time.time() + timeout
        while time.time() < end:
            if pred():
                return True
            time.sleep(0.2)
        return False

    def cli(self, *args, timeout=40):
        env = dict(os.environ, PYTHONPATH=SRC + os.pathsep + MCP_SRC)
        return subprocess.run([sys.executable, "-m", "shift_live"] + list(args), capture_output=True, text=True, env=env, timeout=timeout)

    def test_supervisor_lifecycle_restart_and_status(self):
        import threading
        fake = self.fake_cloudflared()
        sup = Supervisor(port=self.port, tunnel=True, server_cmd=[sys.executable, "-m", "shift_mcp"],
                         cloudflared=fake, interval=0.3, startup_grace=0.5, failures_before_restart=2,
                         backoff_base=0.2)
        th = threading.Thread(target=sup.run, daemon=True)
        th.start()
        try:
            self.assertTrue(self.wait_for(lambda: core.health_ok(self.port)), "server did not become healthy")
            self.assertTrue(self.wait_for(lambda: sup.tunnel_url is not None), "tunnel url not detected")
            self.assertTrue(self.wait_for(lambda: (core.read_status() or {}).get("tunnel", {}).get("endpoint")))
            st = core.read_status()
            self.assertEqual(st["state"], "running")
            self.assertEqual(st["tunnel"]["endpoint"], "https://live-fake.trycloudflare.com/mcp")
            self.assertTrue(st["server"]["running"])
            self.assertEqual(stat.S_IMODE(os.stat(core.status_path()).st_mode), 0o600)
            # status must not contain the token
            tok = core.read_shift_mcp_token()
            self.assertTrue(tok)
            with open(core.status_path()) as fh:
                self.assertNotIn(tok, fh.read())
            # live handshake
            hs = core.mcp_handshake("http://127.0.0.1:%d/mcp" % self.port, tok)
            self.assertTrue(hs["ok"], hs)
            self.assertGreaterEqual(hs["tool_count"], 20)
            # kill the server: supervisor should restart it
            first_pid = sup.server.pid
            os.killpg(first_pid, signal.SIGKILL)
            self.assertTrue(self.wait_for(lambda: sup.server_restarts >= 1 and sup.server.pid != first_pid
                                          and core.health_ok(self.port)), "server not restarted")
            # kill the tunnel: supervisor should restart it
            self.assertTrue(self.wait_for(lambda: sup.tunnel_proc is not None and sup.tunnel_proc.poll() is None))
            tpid = sup.tunnel_proc.pid
            before = sup.tunnel_restarts
            os.killpg(tpid, signal.SIGKILL)
            self.assertTrue(self.wait_for(lambda: sup.tunnel_restarts > before and sup.tunnel_proc is not None
                                          and sup.tunnel_proc.pid != tpid and sup.tunnel_url is not None), "tunnel not restarted")
        finally:
            sup.stop_event.set()
            th.join(timeout=15)
        self.assertFalse(th.is_alive())
        self.assertEqual(core.read_status()["state"], "stopped")
        self.assertFalse(core.health_ok(self.port, timeout=1))

    def test_unhealthy_server_is_restarted(self):
        # a fake "server" that stays alive but never answers /health
        sleeper = os.path.join(self.bin, "fakemcp")
        marker = os.path.join(self.tmp.name, "starts")
        with open(sleeper, "w") as fh:
            fh.write("#!/bin/sh\necho x >> %s\nsleep 60\n" % marker)
        os.chmod(sleeper, 0o755)
        import threading
        sup = Supervisor(port=self.port, tunnel=False, server_cmd=[sleeper], interval=0.2,
                         startup_grace=0.2, failures_before_restart=2, backoff_base=0.1)
        th = threading.Thread(target=sup.run, daemon=True)
        th.start()
        try:
            self.assertTrue(self.wait_for(lambda: sup.server_restarts >= 2, timeout=20))
            time.sleep(1.0)
            with open(marker) as fh:
                self.assertGreaterEqual(len(fh.readlines()), 3)
        finally:
            sup.stop_event.set()
            th.join(timeout=15)

    def test_background_start_status_check_stop(self):
        p = self.cli("start", "--port", str(self.port), "--no-tunnel", "--interval", "0.5")
        self.assertEqual(p.returncode, 0, p.stderr + p.stdout)
        try:
            self.assertTrue(self.wait_for(lambda: core.health_ok(self.port)))
            s = self.cli("status", "--json")
            self.assertEqual(s.returncode, 0, s.stderr)
            st = json.loads(s.stdout)
            self.assertTrue(st["supervisor_alive"])
            c = self.cli("check", "--port", str(self.port), "--json")
            self.assertEqual(c.returncode, 0, c.stderr + c.stdout)
            self.assertTrue(json.loads(c.stdout)["handshake"]["ok"])
            again = self.cli("start", "--port", str(self.port), "--no-tunnel")
            self.assertIn("already running", again.stdout)
        finally:
            stop = self.cli("stop")
        self.assertEqual(stop.returncode, 0, stop.stderr)
        self.assertIn("stopped", stop.stdout)
        self.assertIsNone(core.supervisor_pid())

    def test_install_boot(self):
        boot = os.path.join(self.tmp.name, "boot")
        p = self.cli("install-boot", "--boot-dir", boot, "--port", "8799")
        self.assertEqual(p.returncode, 0, p.stderr)
        path = os.path.join(boot, "shift-live.sh")
        self.assertTrue(os.access(path, os.X_OK))
        with open(path) as fh:
            text = fh.read()
        self.assertIn("shift-live start --port 8799", text)
        self.assertIn("termux-wake-lock", text)
        subprocess.run(["sh", "-n", path], check=True)

    def test_check_when_down(self):
        c = self.cli("check", "--port", str(self.port))
        self.assertEqual(c.returncode, 1)
        self.assertIn("FAIL", c.stdout)


if __name__ == "__main__":
    unittest.main()
