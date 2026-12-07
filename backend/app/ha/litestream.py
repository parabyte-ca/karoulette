"""Runs Litestream: `replicate` on the serving server, `restore -f` (follow) on the standby.

One long-running process at a time, restarted with a growing pause if it exits. Recent output is kept for
Host admin. Credentials reach Litestream through the environment (LITESTREAM_ACCESS_KEY_ID and friends).
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import time
from collections import deque
from pathlib import Path
from typing import Awaitable, Callable

log = logging.getLogger("karoulette.ha")

STOP_GRACE_S = 20


def _signal_group(proc: asyncio.subprocess.Process, sig: int) -> None:
    """Signal Litestream and anything it started (it runs in its own session), so no child is left behind."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, sig)


async def _exec(*args: str) -> asyncio.subprocess.Process:
    return await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.STDOUT, start_new_session=True)


class Litestream:
    def __init__(self, binary: str):
        self.binary = binary
        self.mode: str | None = None        # "replicate" | "follow" | None
        self.target: str | None = None      # the replica URL in use
        self.lines: deque[str] = deque(maxlen=40)
        self.started_at: float | None = None
        self.restarts = 0
        self.last_exit: int | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._task: asyncio.Task | None = None
        self._on_exit: Callable[[int], Awaitable[None]] | None = None

    @property
    def available(self) -> bool:
        return Path(self.binary).is_file() and os.access(self.binary, os.X_OK)

    @property
    def running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    def status(self) -> dict:
        return {"mode": self.mode, "running": self.running, "available": self.available,
                "restarts": self.restarts, "last_exit": self.last_exit, "log": list(self.lines)[-8:]}

    async def replicate(self, db_path: Path, url: str) -> None:
        await self._start("replicate", [self.binary, "replicate", str(db_path), url], url)

    async def follow(self, out_path: Path, url: str, on_exit: Callable[[int], Awaitable[None]] | None = None) -> None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        await self._start("follow", [self.binary, "restore", "-f", "-follow-interval", "1s",
                                     "-o", str(out_path), url], url, on_exit)

    async def flush(self, db_path: Path, url: str, timeout: float = 120) -> None:
        """One last sync of everything written so far. Run with the long-running process stopped."""
        rc, out = await self._run_once([self.binary, "replicate", "-once", str(db_path), url], timeout)
        if rc != 0:
            raise RuntimeError(f"Litestream could not finish copying the database (exit {rc}): {out[-300:]}")

    async def _run_once(self, args: list[str], timeout: float) -> tuple[int, str]:
        proc = await _exec(*args)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
            _signal_group(proc, signal.SIGKILL)
            await asyncio.shield(proc.wait())
            if isinstance(exc, asyncio.CancelledError):
                raise
            return -1, "timed out"
        text = out.decode(errors="replace")
        for line in text.splitlines()[-10:]:
            self.lines.append(line)
        return proc.returncode, text

    async def _start(self, mode: str, args: list[str], target: str,
                     on_exit: Callable[[int], Awaitable[None]] | None = None) -> None:
        await self.stop()
        self.mode, self.target, self._on_exit = mode, target, on_exit
        self.restarts, self.last_exit = 0, None
        self._task = asyncio.create_task(self._supervise(args))

    async def _supervise(self, args: list[str]) -> None:
        pause = 2.0
        while True:
            try:
                self._proc = await _exec(*args)
            except OSError as exc:  # missing or broken binary: report and keep trying
                self.lines.append(f"cannot start litestream: {exc}")
                log.error("Cannot start Litestream: %s", exc)
                await asyncio.sleep(30)
                continue
            self.started_at = time.time()
            assert self._proc.stdout is not None
            async for raw in self._proc.stdout:
                self.lines.append(raw.decode(errors="replace").rstrip())
            rc = await self._proc.wait()
            self.last_exit = rc
            self.restarts += 1
            log.warning("Litestream %s exited with %s; restarting in %.0f s", self.mode, rc, pause)
            if self._on_exit:
                with contextlib.suppress(Exception):
                    await self._on_exit(rc)
            # A process that ran a while before failing gets a quick restart; repeated quick failures back off.
            pause = 2.0 if self.started_at and time.time() - self.started_at > 60 else min(pause * 2, 60)
            await asyncio.sleep(pause)

    async def stop(self) -> None:
        """Stop the running process (SIGTERM, then SIGKILL after a grace period)."""
        task, proc = self._task, self._proc
        self._task, self.mode, self.target, self._on_exit = None, None, None, None
        if task:
            task.cancel()
        if proc and proc.returncode is None:
            _signal_group(proc, signal.SIGTERM)
            try:
                await asyncio.wait_for(proc.wait(), STOP_GRACE_S)
            except asyncio.TimeoutError:
                _signal_group(proc, signal.SIGKILL)
                await proc.wait()
        if task:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        self._proc = None
