"""Backup server, end to end: two real Karoulette servers, real Litestream, and a stand-in for Cloudflare.

A serves and B stands by. A planned switch moves everything to B; then B is killed outright and A takes over by
itself once "Cloudflare" confirms B is down; then B restarts and steps down instead of serving stale data.
Skipped unless the Litestream binary is installed (LITESTREAM_BIN, /usr/local/bin/litestream or on PATH).
"""
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

BACKEND = Path(__file__).resolve().parents[1]
LITESTREAM = os.getenv("LITESTREAM_BIN") or (
    "/usr/local/bin/litestream" if Path("/usr/local/bin/litestream").exists() else shutil.which("litestream"))
pytestmark = pytest.mark.skipif(not LITESTREAM, reason="Litestream isn't installed")
PIN = "2468-switch"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeCloudflare:
    """Pools with an `enabled` flag; health comes from actually asking the pool's server, as Cloudflare would."""

    def __init__(self, origins: dict[str, str]):
        self.origins = origins  # pool id -> server base URL
        self.enabled = {pool: True for pool in origins}
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _reply(self, result):
                body = json.dumps({"success": True, "errors": [], "result": result}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def _pool(self):
                m = re.search(r"/pools/([^/]+)(/health)?$", self.path)
                return (m.group(1), bool(m.group(2))) if m and m.group(1) in outer.origins else (None, False)

            def do_GET(self):
                pool, health = self._pool()
                if not pool:
                    self.send_error(404)
                elif health:
                    ok = outer.origin_ok(pool)
                    self._reply({"pool_id": pool, "pop_health": {"Toronto, CA": {"healthy": ok},
                                                                  "Montreal, CA": {"healthy": ok}}})
                else:
                    self._reply({"id": pool, "enabled": outer.enabled[pool]})

            def do_PATCH(self):
                pool, _ = self._pool()
                data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
                outer.enabled[pool] = bool(data.get("enabled"))
                self._reply({"id": pool, "enabled": outer.enabled[pool]})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def origin_ok(self, pool: str) -> bool:
        try:
            with urllib.request.urlopen(self.origins[pool] + "/api/health", timeout=1) as res:
                return res.status == 200
        except OSError:
            return False


class Node:
    def __init__(self, name: str, tmp: Path, port: int, peer_port: int, role: str, priority: int,
                 pool: str, peer_pool: str, replica: str, cf_url: str):
        self.name, self.port, self.data = name, port, tmp / name
        self.data.mkdir()
        self.url = f"http://127.0.0.1:{port}"
        self.env = {**os.environ, "DATA_PATH": str(self.data), "STATIC_DIR": str(tmp / "no-static"),
                    "HOST_PIN": PIN, "SECRET_KEY": "same-on-both-servers-" + "x" * 30,
                    "ENABLE_YTDLP": "false", "UPDATE_CHECK": "false",
                    "HA_NODE_NAME": name, "HA_PRIORITY": str(priority), "HA_INITIAL_ROLE": role,
                    "HA_PEER_URL": f"http://127.0.0.1:{peer_port}", "HA_SECRET": "shared-secret-for-tests",
                    "HA_REPLICA_URL": replica, "HA_CHECK_SECONDS": "0.5", "HA_AUTO_FAILOVER_SECONDS": "3",
                    "LITESTREAM_BIN": LITESTREAM, "CF_API_TOKEN": "test-token", "CF_ACCOUNT_ID": "acct",
                    "CF_API_BASE": cf_url, "HA_POOL_ID": pool, "HA_PEER_POOL_ID": peer_pool}
        self.proc: subprocess.Popen | None = None
        self.http = httpx.Client(base_url=self.url, timeout=30)

    def start(self) -> None:
        log = open(self.data / "server.log", "a")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "--factory", "app.main:create_app", "--host", "127.0.0.1",
             "--port", str(self.port)], cwd=BACKEND, env=self.env, stdout=log, stderr=subprocess.STDOUT,
            start_new_session=True)
        wait_for(lambda: self.health() is not None, 30, f"{self.name} to start")

    def kill(self) -> None:
        """Gone without warning: no shutdown, no last sync (a crash or power cut)."""
        os.killpg(self.proc.pid, signal.SIGKILL)
        self.proc.wait()

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            os.killpg(self.proc.pid, signal.SIGTERM)
            try:
                self.proc.wait(20)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)

    def health(self) -> dict | None:
        try:
            return self.http.get("/api/health", timeout=2).json()
        except (httpx.HTTPError, ValueError):
            return None

    def phase(self) -> str | None:
        h = self.health()
        return h and h.get("backup_server", {}).get("phase")

    def login(self) -> None:
        self.http.cookies.clear()
        assert self.http.post("/api/host/login", json={"pin": PIN}).status_code == 200

    def ha(self) -> dict:
        return self.http.get("/api/host/ha").json()

    def log_tail(self) -> str:
        return (self.data / "server.log").read_text()[-4000:]


def wait_for(check, timeout: float, what: str) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if check():
            return
        time.sleep(0.3)
    raise AssertionError(f"Timed out waiting for {what}")


@pytest.fixture
def pair(tmp_path):
    pa, pb = free_port(), free_port()
    cf = FakeCloudflare({"pool-main": f"http://127.0.0.1:{pa}", "pool-backup": f"http://127.0.0.1:{pb}"})
    replica = "file://" + str(tmp_path / "bucket")
    a = Node("main", tmp_path, pa, pb, "primary", 1, "pool-main", "pool-backup", replica, cf.url)
    b = Node("backup", tmp_path, pb, pa, "standby", 2, "pool-backup", "pool-main", replica, cf.url)
    yield a, b, cf
    for node in (a, b):
        node.stop()
    cf.server.shutdown()


def queue_song(node: Node, token: str, video_id: str, title: str) -> int:
    return node.http.post("/api/guest/queue", headers={"Authorization": f"Bearer {token}"},
                          json={"video_id": video_id, "title": title}).status_code


def song_titles(node: Node, event_id: int) -> list[str]:
    state = node.http.get(f"/api/host/events/{event_id}/state").json()
    return sorted(i["title"] for i in state["queue"] + ([state["now_playing"]] if state["now_playing"] else []))


def test_switch_crash_takeover_and_step_down(pair):
    a, b, cf = pair
    a.start()
    b.start()
    try:
        wait_for(lambda: a.phase() == "serving" and b.phase() == "standby", 20, "main serving, backup on standby")
        a.login()
        b.login()

        # A night on the main server.
        ev = a.http.post("/api/host/events", json={"name": "Friday", "config": {"autoplay": False}}).json()
        guest = a.http.post("/api/guest/join", json={"code": ev["join_code"], "name": "Alex"}).json()
        assert queue_song(a, guest["token"], "aaaaaaaaaa1", "ABBA - Waterloo") == 200
        # The standby's copy keeps up within seconds; guests can't use it while it's standing by.
        wait_for(lambda: (b.ha().get("copy_age_s") or 99) < 5, 40, "the backup's copy to catch up")
        assert b.http.get("/api/public/events/" + ev["join_code"]).status_code == 503
        assert cf.enabled == {"pool-main": True, "pool-backup": False}

        # Planned switch from the main server's Host admin.
        res = a.http.post("/api/host/ha/switch", json={})
        assert res.status_code == 200, res.text
        assert res.json()["phase"] == "standby"
        wait_for(lambda: b.phase() == "serving", 10, "the backup to serve")
        b.login()  # same SECRET_KEY, but log in again to be sure the PIN works on the copy
        assert song_titles(b, ev["id"]) == ["ABBA - Waterloo"]
        assert cf.enabled == {"pool-main": False, "pool-backup": True}
        # Guests carry on with the same token on the backup.
        assert queue_song(b, guest["token"], "aaaaaaaaaa2", "Queen - Bohemian Rhapsody") == 200
        wait_for(lambda: (a.ha().get("copy_age_s") or 99) < 5, 40, "the main server's copy to catch up")

        # The backup dies outright. The main server takes over once Cloudflare confirms it's down.
        b.kill()
        wait_for(lambda: a.phase() == "serving", 60, "the main server to take over by itself")
        a.login()
        assert song_titles(a, ev["id"]) == ["ABBA - Waterloo", "Queen - Bohemian Rhapsody"]
        assert cf.enabled == {"pool-main": True, "pool-backup": False}  # the dead server is fenced off
        assert queue_song(a, guest["token"], "aaaaaaaaaa3", "Toto - Africa") == 200

        # The backup comes back thinking it's serving, sees the main server's newer epoch, and stands by.
        b.start()
        wait_for(lambda: b.phase() == "standby", 20, "the returning backup to stand by")
        b.login()
        wait_for(lambda: (b.ha().get("copy_age_s") or 99) < 5, 40, "the backup to follow the main server again")
        assert cf.enabled == {"pool-main": True, "pool-backup": False}
        history = " ".join(h["text"] for h in a.ha()["history"])
        assert "Took over automatically" in history
    except AssertionError:
        print("---- main log ----\n" + a.log_tail() + "\n---- backup log ----\n" + b.log_tail())
        raise
