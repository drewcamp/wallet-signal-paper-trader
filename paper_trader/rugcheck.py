"""RugCheck public summary report (no API key needed)."""
from __future__ import annotations

import httpx

BASE = "https://api.rugcheck.xyz/v1"


async def summary(mint: str, client: httpx.AsyncClient | None = None) -> dict | None:
    own = client is None
    client = client or httpx.AsyncClient(timeout=15)
    try:
        r = await client.get(f"{BASE}/tokens/{mint}/report/summary")
        if r.status_code != 200:
            return None
        return r.json()
    except (httpx.HTTPError, ValueError):
        return None
    finally:
        if own:
            await client.aclose()
