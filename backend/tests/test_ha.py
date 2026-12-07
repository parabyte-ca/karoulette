"""Backup server: the pieces that don't need two real servers (see test_ha_integration.py for those)."""
import asyncio
import os
import sys
import time

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.config import Settings
from app.ha import failover_decision, replica_target
from app.ha.cloudflare import pool_is_healthy
from app.ha.peer import HEADER, PeerError, Verifier, sign
from app.main import create_app

from .conftest import StubYouTube


def test_replica_paths_keep_the_bucket_settings():
    base = "s3://karaoke/karoulette?endpoint=s3.us-west-004.backblazeb2.com&region=us-west-004"
    assert replica_target(base, "main-e3") == \
        "s3://karaoke/karoulette/main-e3?endpoint=s3.us-west-004.backblazeb2.com&region=us-west-004"
    assert replica_target("file:///tmp/bucket/", "backup-e2") == "file:///tmp/bucket/backup-e2"


def test_signatures_need_the_secret_and_work_once():
    v = Verifier("s3cret")
    header = f"1000:abc:{sign('s3cret', 'POST', '/api/ha/promote', b'{}', 1000, 'abc')}"
    assert v.check(header, "POST", "/api/ha/promote", b"{}", now=1010)
    assert not v.check(header, "POST", "/api/ha/promote", b"{}", now=1011)  # played again
    other = f"1000:xyz:{sign('wrong', 'POST', '/api/ha/promote', b'{}', 1000, 'xyz')}"
    assert not v.check(other, "POST", "/api/ha/promote", b"{}", now=1010)
    fresh = f"1000:n2:{sign('s3cret', 'POST', '/api/ha/promote', b'{}', 1000, 'n2')}"
    assert not v.check(fresh, "POST", "/api/ha/promote", b'{"epoch":9}', now=1010)  # body changed
    late = f"1000:n3:{sign('s3cret', 'GET', '/api/ha/status', b'', 1000, 'n3')}"
    assert not v.check(late, "GET", "/api/ha/status", b"", now=1100)  # over a minute old
    assert not v.check(None, "GET", "/api/ha/status", b"", now=1000)
    # Two checks in the same second are both fine: each has its own nonce.
    a = f"2000:n4:{sign('s3cret', 'GET', '/api/ha/status', b'', 2000, 'n4')}"
    b = f"2000:n5:{sign('s3cret', 'GET', '/api/ha/status', b'', 2000, 'n5')}"
    assert v.check(a, "GET", "/api/ha/status", b"", now=2000) and v.check(b, "GET", "/api/ha/status", b"", now=2000)


def test_cloudflare_health_is_the_majority_of_regions():
    assert pool_is_healthy({"pop_health": {"A": {"healthy": True}, "B": {"healthy": True}, "C": {"healthy": False}}})
    assert not pool_is_healthy({"pop_health": {"A": {"healthy": True}, "B": {"healthy": False}}})
    assert pool_is_healthy({"pop_health": {}}) is None and pool_is_healthy({}) is None


def decide(**kw):
    args = {"peer": None, "down_for": 90, "auto_after": 60, "cf_configured": True, "peer_pool_healthy": False,
            "my_priority": 2, "has_copy": True}
    return failover_decision(**{**args, **kw})


def test_takes_over_only_when_cloudflare_agrees_the_other_server_is_down():
    assert decide()[0]
    assert not decide(down_for=30)[0]                       # not long enough yet
    assert not decide(peer_pool_healthy=True)[0]            # Cloudflare still reaches it: our link is the problem
    assert not decide(peer_pool_healthy=None)[0]            # no health data to go on
    assert not decide(cf_configured=False)[0]               # no way to tell: switch by hand
    assert not decide(auto_after=0)[0]                      # switched off
    assert not decide(has_copy=False)[0]                    # nothing to serve from
    # Both standing by: the one that comes first takes over.
    assert decide(peer={"priority": 2, "serving": False}, my_priority=1)[0]
    assert not decide(peer={"priority": 1, "serving": False}, my_priority=2)[0]


class FakeLitestream:
    available = True

    def __init__(self):
        self.mode = None

    async def replicate(self, db_path, url):
        self.mode = "replicate"

    async def follow(self, out, url, on_exit=None):
        self.mode = "follow"

    async def stop(self):
        self.mode = None

    async def flush(self, db_path, url):
        pass

    def status(self):
        return {"mode": self.mode, "running": self.mode is not None}


class UnreachablePeer:
    async def status(self):
        raise PeerError("can't reach the other server")

    async def aclose(self):
        pass


def ha_app(tmp_path, role):
    settings = Settings(data_path=tmp_path, host_pin="4321", static_dir=tmp_path / "static",
                        ha_peer_url="http://peer.invalid", ha_secret="s3cret", ha_replica_url="file:///tmp/x",
                        ha_initial_role=role, ha_check_s=3600)
    from app.db import Database
    return create_app(settings, start_ticker=False, youtube=StubYouTube(Database(tmp_path / "karoulette.db")),
                      ha_parts={"litestream": FakeLitestream(), "peer": UnreachablePeer()})


def test_a_standby_turns_guests_away_but_lets_the_host_in(tmp_path):
    with TestClient(ha_app(tmp_path, "standby")) as c:
        assert c.get("/api/health").json()["backup_server"] == {"node": "backup", "phase": "standby", "serving": False}
        res = c.get("/api/public/events/ABCDE")
        assert res.status_code == 503 and res.json()["standby"] is True
        assert c.post("/api/guest/join", json={"code": "ABCDE", "name": "Al"}).status_code == 503
        assert c.post("/api/host/login", json={"pin": "4321"}).status_code == 200
        status = c.get("/api/host/ha").json()
        assert status["phase"] == "standby" and status["peer"]["reachable"] is False
        # The other server isn't reachable and this one has no copy yet: no blind takeover.
        res = c.post("/api/host/ha/switch", json={})
        assert res.status_code == 409 and "Take over anyway" in res.json()["detail"]
        with pytest.raises(WebSocketDisconnect) as closed:  # phones and the TV are sent back to retry
            with c.websocket_connect("/ws/ABCDE"):
                pass
        assert closed.value.code == 1013


def test_the_serving_server_works_normally_and_guards_the_peer_endpoints(tmp_path):
    with TestClient(ha_app(tmp_path, "primary")) as c:
        assert c.get("/api/health").json()["backup_server"]["serving"] is True
        assert c.get("/api/public/events/ABCDE").status_code == 404  # served (no such event), not 503
        assert c.get("/api/ha/status").status_code == 403
        assert c.get("/api/ha/status", headers={HEADER: "1:2:3"}).status_code == 403
        assert c.post("/api/ha/promote", json={}).status_code == 403
        assert c.get("/api/host/ha").status_code == 401


def test_without_a_backup_server_nothing_changes(tmp_path):
    settings = Settings(data_path=tmp_path, host_pin="4321", static_dir=tmp_path / "static")
    from app.db import Database
    with TestClient(create_app(settings, start_ticker=False, youtube=StubYouTube(Database(tmp_path / "k.db")))) as c:
        assert "backup_server" not in c.get("/api/health").json()
        assert c.get("/api/ha/status").status_code == 404
        c.post("/api/host/login", json={"pin": "4321"})
        assert c.get("/api/host/ha").json()["enabled"] is False


def _state(pid: int) -> str | None:
    """The process's state letter (R, S, Z, ...), or None once it is gone."""
    try:
        return open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, ProcessLookupError):
        return None


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="needs Linux /proc and prctl")
def test_a_timed_out_litestream_leaves_no_child_behind(tmp_path):
    """Killing Litestream on a timeout takes its children with it: no orphan keeps running, no zombie is left."""
    import ctypes
    from app.ha.litestream import Litestream

    libc = ctypes.CDLL(None, use_errno=True)
    PR_SET_CHILD_SUBREAPER = 36
    libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0)  # orphans come to this test, as they would to `init: true`
    try:
        pidfile = tmp_path / "child.pid"
        script = f"sleep 60 & echo $! > {pidfile}; wait"
        rc, out = asyncio.run(Litestream("/bin/sh")._run_once(["/bin/sh", "-c", script], timeout=0.5))
        assert (rc, out) == (-1, "timed out")
        child = int(pidfile.read_text())
        deadline = time.time() + 5
        while time.time() < deadline:
            state = _state(child)
            if state == "Z":
                os.waitpid(child, 0)  # what the init process does
            elif state is None:
                break
            time.sleep(0.05)
        assert _state(child) is None, f"the child is still there ({_state(child)})"
    finally:
        libc.prctl(PR_SET_CHILD_SUBREAPER, 0, 0, 0, 0)
