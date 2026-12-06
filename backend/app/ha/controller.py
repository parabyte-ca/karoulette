"""Backup server: two Karoulettes, one serving and one standing by with a live copy of the database.

The serving server streams every change to a bucket with Litestream; the standby follows that copy a second
behind. A planned switch freezes the serving server, flushes the last changes, and asks the standby to take over.
If the serving server disappears, the standby takes over by itself once Cloudflare confirms it's down, and
switches the old server's Cloudflare pool off so it can't come back and serve stale data. Only the server that
is serving has its pool switched on.

Each takeover gets a higher "epoch" and replicates to a fresh path, so two histories never mix. A server that
finds the other one serving with a higher epoch steps down and follows it.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import sqlite3
import time
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import urlsplit, urlunsplit

from .cloudflare import CloudflareError, CloudflarePools
from .litestream import Litestream
from .peer import PeerClient, PeerError, Verifier

log = logging.getLogger("karoulette.ha")

HEARTBEAT_KEY = "ha_heartbeat"
CF_CHECK_EVERY_S = 30


class HAError(Exception):
    pass


def replica_target(base: str, segment: str) -> str:
    """`s3://bucket/karoulette?endpoint=…` + `main-e3` → `s3://bucket/karoulette/main-e3?endpoint=…`."""
    parts = urlsplit(base)
    return urlunsplit(parts._replace(path=parts.path.rstrip("/") + "/" + segment))


def safe_node_name(name: str) -> str:
    return re.sub(r"[^a-z0-9-]+", "-", name.lower()).strip("-") or "server"


def failover_decision(*, peer: dict | None, down_for: float, auto_after: float, cf_configured: bool,
                      peer_pool_healthy: bool | None, my_priority: int, has_copy: bool) -> tuple[bool, str]:
    """Should the standby take over by itself? Returns (yes/no, why) for Host admin to show."""
    if auto_after <= 0:
        return False, "Automatic switching is off (HA_AUTO_FAILOVER_SECONDS=0)."
    if not has_copy:
        return False, "This server has no copy of the database yet."
    if down_for < auto_after:
        return False, f"The other server isn't serving. Taking over in {int(auto_after - down_for)} s if it stays that way."
    if peer is None:
        if not cf_configured:
            return False, ("Can't reach the other server, and without Cloudflare there's no way to tell whether "
                           "it's down or this server's connection is. Take over by hand if you're sure.")
        if peer_pool_healthy is None:
            return False, "Can't reach the other server, and Cloudflare has no health data for it yet."
        if peer_pool_healthy:
            return False, ("Can't reach the other server, but Cloudflare can: this server's own connection may be "
                           "the problem, so it's staying on standby.")
        return True, "The other server stopped answering and Cloudflare confirms it's down."
    if my_priority < int(peer.get("priority", 1)):
        return True, "Neither server was serving, and this one comes first."
    return False, "Neither server is serving. Waiting for the other one, which comes first, to take over."


class HA:
    def __init__(self, settings, db, *, lock: asyncio.Lock, refresh: Callable[[], Awaitable[None]],
                 disconnect: Callable[[], Awaitable[None]], litestream: Litestream | None = None,
                 cloudflare: CloudflarePools | None = None, peer: PeerClient | None = None,
                 clock: Callable[[], float] = time.time):
        s = settings
        self.enabled = s.ha_enabled
        self.node = safe_node_name(s.ha_node or ("main" if s.ha_initial_role == "primary" else "backup"))
        self.priority = s.ha_priority
        self.initial_role = "standby" if s.ha_initial_role == "standby" else "primary"
        self.base_url = s.ha_replica_url
        self.peer_url = s.ha_peer_url
        self.db_path: Path = s.db_path
        self.copy_path: Path = s.data_path / "replica" / "karoulette.db"
        self.state_path: Path = s.data_path / "ha-state.json"
        self.auto_after = s.ha_auto_failover_s
        self.check_s = s.ha_check_s
        self.pool_id, self.peer_pool_id = s.ha_pool_id, s.ha_peer_pool_id
        self.ls = litestream or Litestream(s.litestream_bin)
        self.cf = cloudflare or CloudflarePools(s.cf_api_token, s.cf_account_id, s.cf_api_base)
        self.peer = peer or PeerClient(s.ha_peer_url, s.ha_secret)
        self.verifier = Verifier(s.ha_secret)
        self.db, self.lock, self.refresh, self.disconnect, self.clock = db, lock, refresh, disconnect, clock
        self.phase = "starting" if self.enabled else "serving"
        self.state = self._load()
        self.peer_info: dict | None = None
        self.peer_error: str | None = None
        self.peer_checked: float | None = None
        self.down_since: float | None = None
        self.decision = ""
        self.cf_info: dict = {}
        self._cf_checked = 0.0
        self._switch = asyncio.Lock()
        self._task: asyncio.Task | None = None

    # ------------------------------------------------------------------ state

    @property
    def serving(self) -> bool:
        return self.phase == "serving"

    def _load(self) -> dict:
        default = {"role": self.initial_role, "epoch": 1 if self.initial_role == "primary" else 0,
                   "source": None, "pool_on": False, "history": []}
        try:
            state = {**default, **json.loads(self.state_path.read_text())}
            self._had_state = True
            return state
        except (OSError, ValueError):
            self._had_state = False
            return default

    def _save(self) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=1))
        tmp.replace(self.state_path)

    def _note(self, text: str) -> None:
        log.warning("Backup server: %s", text)
        self.state["history"] = (self.state.get("history") or [])[-29:] + [{"at": self.clock(), "text": text}]
        with contextlib.suppress(OSError):
            self._save()

    def my_url(self) -> str:
        return replica_target(self.base_url, f"{self.node}-e{self.state['epoch']}")

    # ------------------------------------------------------------------ heartbeat and the copy

    def write_heartbeat(self) -> float:
        ts = self.clock()
        self.db.set_setting(HEARTBEAT_KEY, ts)
        return ts

    def copy_heartbeat(self) -> float | None:
        """When the copy last heard from the serving server (it writes a heartbeat every few seconds)."""
        if not self.copy_path.exists():
            return None
        try:
            con = sqlite3.connect(f"file:{self.copy_path}?mode=ro", uri=True, timeout=1)
            try:
                row = con.execute("SELECT value FROM settings WHERE key = ?", (HEARTBEAT_KEY,)).fetchone()
            finally:
                con.close()
            return float(json.loads(row[0])) if row else None
        except (sqlite3.Error, ValueError, TypeError):
            return None

    def _wipe_copy(self) -> None:
        for suffix in ("", "-txid", "-wal", "-shm", "-journal"):
            with contextlib.suppress(FileNotFoundError):
                Path(str(self.copy_path) + suffix).unlink()

    async def _follow(self, source: str) -> None:
        self.state["source"] = source
        self._save()
        self._wipe_copy()
        await self.ls.follow(self.copy_path, source, on_exit=self._follow_exited)

    async def _follow_exited(self, rc: int) -> None:
        # Follow mode retries network trouble by itself; it only exits when the copy can't be continued
        # (say, the history it was following was replaced). Start again from a clean copy.
        if rc != 0:
            self._wipe_copy()

    async def _wait_for_copy(self, heartbeat: float, timeout: float = 60) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            seen = self.copy_heartbeat()
            if seen is not None and seen >= heartbeat - 1e-6:
                return
            await asyncio.sleep(0.5)
        raise HAError("The last changes didn't reach this server's copy in time, so it didn't take over.")

    async def _load_copy(self) -> None:
        """Make the copy the live database, through SQLite's backup API (the same way Restore works)."""
        src = sqlite3.connect(f"file:{self.copy_path}?mode=ro", uri=True)
        try:
            if src.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise HAError("This server's copy of the database is damaged, so it didn't take over.")
            async with self.lock:
                with self.db._lock:
                    src.backup(self.db.conn)
                self.db.migrate()
        finally:
            src.close()
        await self.refresh()

    # ------------------------------------------------------------------ Cloudflare

    async def _set_pool(self, pool_id: str, enabled: bool) -> bool:
        if not (self.cf.configured and pool_id):
            return False
        try:
            await self.cf.set_enabled(pool_id, enabled)
            return True
        except CloudflareError as exc:
            self._note(f"Couldn't switch a Cloudflare pool {'on' if enabled else 'off'}: {exc}")
            return False

    async def _was_switched_off(self) -> bool:
        """This server had its pool on when it last ran, and now it's off: the other server fenced it."""
        if not (self._had_state and self.state.get("pool_on") and self.cf.configured and self.pool_id):
            return False
        try:
            return not (await self.cf.pool(self.pool_id)).get("enabled", True)
        except CloudflareError:
            return False

    async def _check_cloudflare(self) -> None:
        if not self.cf.configured:
            return
        info: dict = {"checked": self.clock()}
        try:
            if self.pool_id:
                info["own_enabled"] = bool((await self.cf.pool(self.pool_id)).get("enabled", True))
            if self.peer_pool_id:
                info["peer_enabled"] = bool((await self.cf.pool(self.peer_pool_id)).get("enabled", True))
                info["peer_healthy"] = await self.cf.healthy(self.peer_pool_id)
        except CloudflareError as exc:
            info["error"] = str(exc)
        self.cf_info = info

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        if not self.enabled:
            return
        self.copy_path.parent.mkdir(parents=True, exist_ok=True)
        if not self.ls.available:
            self._note(f"Litestream isn't installed at {self.ls.binary}: copying the database won't work.")
        if self.state["role"] == "primary":
            peer = await self._peer_status()
            if peer and peer.get("serving") and int(peer.get("epoch", 0)) >= int(self.state["epoch"]):
                await self._become_standby(peer.get("replica_url"), "Started, and the other server was already "
                                                                   "serving, so this one is on standby.")
            elif peer is None and await self._was_switched_off():
                await self._become_standby(None, "Started, but Cloudflare had switched this server off while it was "
                                                 "away and the other server can't be reached. Standing by.")
            else:
                await self._become_serving("Started as the serving server.")
        else:
            self.phase = "standby"
            await self._set_pool(self.pool_id, False)  # only the serving server's pool is ever on
            if self.state.get("source"):
                await self.ls.follow(self.copy_path, self.state["source"], on_exit=self._follow_exited)
        self._task = asyncio.create_task(self._monitor())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        await self.ls.stop()
        with contextlib.suppress(Exception):
            await self.peer.aclose()
            await self.cf.aclose()

    async def _become_serving(self, reason: str) -> None:
        self.state["role"] = "primary"
        await self.ls.replicate(self.db_path, self.my_url())
        self.phase = "serving"
        self.state["pool_on"] = await self._set_pool(self.pool_id, True)
        self._note(reason)

    async def _become_standby(self, source: str | None, reason: str) -> None:
        self.phase = "standby"
        self.state.update(role="standby", pool_on=False)
        await self.ls.stop()
        await self._set_pool(self.pool_id, False)
        if source:
            await self._follow(source)
        self._note(reason)

    async def _peer_status(self) -> dict | None:
        try:
            info = await self.peer.status()
            self.peer_info, self.peer_error = info, None
        except PeerError as exc:
            info, self.peer_info, self.peer_error = None, None, str(exc)
        self.peer_checked = self.clock()
        return info

    async def _monitor(self) -> None:
        while True:
            await asyncio.sleep(self.check_s)
            try:
                await self.tick()
            except Exception:  # keep watching no matter what
                log.exception("Backup server check failed")

    async def tick(self) -> None:
        if self._switch.locked() or self.phase == "switching":
            return
        peer = await self._peer_status()
        if self.clock() - self._cf_checked >= CF_CHECK_EVERY_S:
            self._cf_checked = self.clock()
            await self._check_cloudflare()
        if self.serving:
            await self._tick_serving(peer)
        else:
            await self._tick_standby(peer)

    async def _tick_serving(self, peer: dict | None) -> None:
        async with self.lock:
            self.write_heartbeat()
        if peer and peer.get("serving") and int(peer.get("epoch", 0)) > int(self.state["epoch"]):
            await self._step_down(peer.get("replica_url"),
                                  "The other server took over while this one was out of touch. This server is "
                                  "on standby now; changes made here since then were not kept.")
        elif peer is None and self.state.get("pool_on") and self.cf_info.get("own_enabled") is False:
            await self._step_down(None, "Cloudflare switched this server off (the other server must have taken "
                                        "over). Standing by until the other server can be reached.")

    async def _tick_standby(self, peer: dict | None) -> None:
        if peer and (peer.get("serving") or peer.get("phase") == "switching"):
            self.down_since, self.decision = None, ""
            source = peer.get("replica_url")
            if peer.get("serving") and source and (source != self.state.get("source") or self.ls.mode is None):
                await self._follow(source)
            return
        now = self.clock()
        self.down_since = self.down_since or now
        healthy = None
        if peer is None and self.cf.configured and self.peer_pool_id:
            try:
                healthy = await self.cf.healthy(self.peer_pool_id)
            except CloudflareError as exc:
                self.cf_info["error"] = str(exc)
        go, self.decision = failover_decision(
            peer=peer, down_for=now - self.down_since, auto_after=self.auto_after,
            cf_configured=self.cf.configured and bool(self.peer_pool_id), peer_pool_healthy=healthy,
            my_priority=self.priority, has_copy=self.copy_path.exists())
        if go:
            await self.promote(planned=False, reason=f"Took over automatically. {self.decision}")

    async def _step_down(self, source: str | None, reason: str) -> None:
        async with self._switch:
            self.phase = "switching"
            await self.disconnect()
            await self._become_standby(source, reason)

    # ------------------------------------------------------------------ switching

    async def promote(self, *, planned: bool, reason: str, epoch: int | None = None, source: str | None = None,
                      heartbeat: float | None = None, force: bool = False) -> dict:
        """Become the serving server from this server's copy of the database."""
        async with self._switch:
            if self.serving:
                return self.handover_reply()
            self.phase = "switching"
            try:
                if source and (source != self.state.get("source") or self.ls.mode != "follow"):
                    await self._follow(source)
                if heartbeat is not None:
                    await self._wait_for_copy(heartbeat)
                await self.ls.stop()
                if self.copy_path.exists():
                    await self._load_copy()
                elif not force:
                    raise HAError("This server has no copy of the database yet, so it can't take over.")
                peer_epoch = int((self.peer_info or {}).get("epoch", 0))
                self.state["epoch"] = max(int(epoch or 0), int(self.state["epoch"]) + 1, peer_epoch + 1)
                self.state["source"] = None
                await self._become_serving(reason)
                if not planned:
                    await self._set_pool(self.peer_pool_id, False)  # keep the old server from coming back stale
                self._wipe_copy()
                self.down_since, self.decision = None, ""
            except Exception as exc:
                self.phase = "standby"
                if self.state.get("source") and self.ls.mode is None:
                    with contextlib.suppress(Exception):
                        await self.ls.follow(self.copy_path, self.state["source"], on_exit=self._follow_exited)
                self._note(f"Couldn't take over: {exc}")
                raise exc if isinstance(exc, HAError) else HAError(f"Couldn't take over: {exc}") from exc
        return self.handover_reply()

    def handover_reply(self) -> dict:
        return {"ok": True, "node": self.node, "epoch": self.state["epoch"], "replica_url": self.my_url()}

    async def handover(self) -> dict:
        """Planned switch, run on the serving server: freeze, flush the last changes, let the other one take over."""
        async with self._switch:
            if not self.serving:
                raise HAError("This server isn't the one serving, so there's nothing to hand over.")
            self.phase = "switching"
            await self.disconnect()
            try:
                async with self.lock:
                    heartbeat = self.write_heartbeat()
                    await self.ls.stop()
                    await self.ls.flush(self.db_path, self.my_url())
                reply = await self.peer.promote({"epoch": int(self.state["epoch"]) + 1, "source": self.my_url(),
                                                 "heartbeat": heartbeat})
            except Exception as exc:
                await self.ls.replicate(self.db_path, self.my_url())
                self.phase = "serving"
                self._note(f"The switch didn't happen, so this server carried on serving: {exc}")
                raise HAError(f"The switch didn't happen, so this server carried on serving: {exc}") from exc
            self.state["epoch"] = max(int(self.state["epoch"]), int(reply.get("epoch", 0)))
            await self._become_standby(reply.get("replica_url"),
                                       f"Handed over to {reply.get('node', 'the other server')}. This server is on standby.")
            return reply

    async def switch_here(self, force: bool = False) -> dict:
        """Host admin on the standby: ask the serving server to hand over, or take over without it."""
        if self.serving:
            raise HAError("This server is already the one serving.")
        peer = await self._peer_status()
        if peer and peer.get("serving"):
            return await self.peer.handover()
        if not force:
            raise HAError("Can't reach the other server to hand over properly. If it's down, use Take over anyway.")
        return await self.promote(planned=False, force=True, reason="Taken over by hand from Host admin.")

    # ------------------------------------------------------------------ reporting

    def peer_payload(self) -> dict:
        """What the other server sees from /api/ha/status."""
        return {"node": self.node, "priority": self.priority, "phase": self.phase, "serving": self.serving,
                "epoch": self.state["epoch"], "replica_url": self.my_url() if self.serving else None,
                "heartbeat": self.db.get_setting(HEARTBEAT_KEY) if self.serving else self.copy_heartbeat()}

    def status(self) -> dict:
        now = self.clock()
        heartbeat = self.db.get_setting(HEARTBEAT_KEY) if self.serving else self.copy_heartbeat()
        return {
            "enabled": self.enabled,
            "node": self.node, "priority": self.priority, "phase": self.phase, "serving": self.serving,
            "epoch": self.state["epoch"],
            "replica": self.my_url().split("?")[0] if self.serving else (self.state.get("source") or "").split("?")[0],
            "copy_age_s": None if heartbeat is None else max(0, round(now - float(heartbeat), 1)),
            "litestream": self.ls.status(),
            "peer": {"url": self.peer_url, "reachable": self.peer_info is not None, "error": self.peer_error,
                     "checked_at": self.peer_checked,
                     **({k: self.peer_info.get(k) for k in ("node", "phase", "serving", "epoch")}
                        if self.peer_info else {})},
            "cloudflare": {"configured": self.cf.configured and bool(self.pool_id or self.peer_pool_id),
                           **self.cf_info},
            "auto_failover_s": self.auto_after,
            "down_for_s": None if self.down_since is None else round(now - self.down_since),
            "decision": self.decision,
            "history": list(reversed(self.state.get("history") or []))[:15],
        }
