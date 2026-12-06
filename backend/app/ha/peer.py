"""Signed calls between the two Karoulette servers.

Every request carries `X-Karoulette-HA: <unix time>:<random nonce>:<hex HMAC-SHA256>` over the time, nonce,
method, path and a hash of the body, keyed with HA_SECRET. A request more than a minute old, or whose nonce was
seen before, is refused.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time

import httpx

HEADER = "X-Karoulette-HA"
MAX_SKEW_S = 60


class PeerError(Exception):
    pass


def sign(secret: str, method: str, path: str, body: bytes, ts: int, nonce: str) -> str:
    msg = f"{ts}\n{nonce}\n{method.upper()}\n{path}\n{hashlib.sha256(body).hexdigest()}".encode()
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()


class Verifier:
    """Checks signatures and remembers recent ones so a captured request can't be played again."""

    def __init__(self, secret: str):
        self.secret = secret
        self._seen: dict[str, float] = {}

    def check(self, header: str | None, method: str, path: str, body: bytes, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        try:
            ts_s, nonce, sig = (header or "").split(":", 2)
            ts = int(ts_s)
        except ValueError:
            return False
        if abs(now - ts) > MAX_SKEW_S or not nonce or nonce in self._seen:
            return False
        if not hmac.compare_digest(sig, sign(self.secret, method, path, body, ts, nonce)):
            return False
        self._seen = {n: t for n, t in self._seen.items() if now - t < 2 * MAX_SKEW_S}
        self._seen[nonce] = now
        return True


class PeerClient:
    def __init__(self, base_url: str, secret: str, client: httpx.AsyncClient | None = None):
        self.base_url, self.secret = base_url.rstrip("/"), secret
        self.client = client or httpx.AsyncClient(timeout=10.0)

    async def _call(self, method: str, path: str, payload: dict | None = None, timeout: float = 8.0) -> dict:
        body = json.dumps(payload).encode() if payload is not None else b""
        ts, nonce = int(time.time()), secrets.token_hex(12)
        headers = {HEADER: f"{ts}:{nonce}:{sign(self.secret, method, path, body, ts, nonce)}",
                   "Content-Type": "application/json"}
        try:
            res = await self.client.request(method, self.base_url + path, content=body, headers=headers,
                                            timeout=timeout)
        except httpx.HTTPError as exc:
            raise PeerError(f"can't reach the other server: {exc.__class__.__name__}") from exc
        try:
            data = res.json()
        except ValueError:
            data = {}
        if res.status_code >= 400:
            raise PeerError(data.get("detail") or f"the other server answered {res.status_code}")
        return data

    async def status(self) -> dict:
        return await self._call("GET", "/api/ha/status", timeout=5.0)

    async def promote(self, payload: dict) -> dict:
        """Ask the standby to take over (a planned switch). It waits for the last changes to arrive first."""
        return await self._call("POST", "/api/ha/promote", payload, timeout=120.0)

    async def handover(self) -> dict:
        """Ask the serving server to hand over to us."""
        return await self._call("POST", "/api/ha/handover", {}, timeout=180.0)

    async def aclose(self) -> None:
        await self.client.aclose()
