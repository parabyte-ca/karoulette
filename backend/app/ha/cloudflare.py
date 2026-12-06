"""The two calls the backup server needs from Cloudflare Load Balancing: is a pool healthy, and turn one on/off.

The token needs the account permission "Load Balancing: Monitors and Pools: Edit".
"""
from __future__ import annotations

import httpx


class CloudflareError(Exception):
    pass


def pool_is_healthy(health: dict) -> bool | None:
    """Most Cloudflare regions checking the pool see it healthy. None when there is nothing to judge by."""
    regions = (health or {}).get("pop_health") or {}
    if not regions:
        return None
    healthy = sum(1 for r in regions.values() if isinstance(r, dict) and r.get("healthy"))
    return healthy * 2 > len(regions)


class CloudflarePools:
    def __init__(self, token: str, account_id: str, base: str = "https://api.cloudflare.com/client/v4",
                 client: httpx.AsyncClient | None = None):
        self.token, self.account_id, self.base = token, account_id, base.rstrip("/")
        self.client = client or httpx.AsyncClient(timeout=10.0)

    @property
    def configured(self) -> bool:
        return bool(self.token and self.account_id)

    async def _call(self, method: str, path: str, json: dict | None = None) -> dict:
        url = f"{self.base}/accounts/{self.account_id}/load_balancers/pools/{path}"
        try:
            res = await self.client.request(method, url, json=json, headers={"Authorization": f"Bearer {self.token}"})
        except httpx.HTTPError as exc:
            raise CloudflareError(f"Cloudflare is unreachable: {exc}") from exc
        try:
            body = res.json()
        except ValueError:
            body = {}
        if res.status_code >= 400 or not body.get("success", False):
            errors = "; ".join(e.get("message", "") for e in body.get("errors", []) if isinstance(e, dict))
            raise CloudflareError(f"Cloudflare said no ({res.status_code}): {errors or res.text[:200]}")
        return body.get("result") or {}

    async def pool(self, pool_id: str) -> dict:
        return await self._call("GET", pool_id)

    async def healthy(self, pool_id: str) -> bool | None:
        return pool_is_healthy(await self._call("GET", f"{pool_id}/health"))

    async def set_enabled(self, pool_id: str, enabled: bool) -> None:
        await self._call("PATCH", pool_id, {"enabled": enabled})

    async def aclose(self) -> None:
        await self.client.aclose()
