"""On-demand, read-only trader lookup. No wallet keys or account mutations."""
from dataclasses import dataclass
import os
import re
import time

import httpx


@dataclass(frozen=True)
class Wallet:
    handle: str
    chain: str
    address: str
    verified: bool
    searched: str = ""
    activity: str = ""


def recent_perps(address):
    now = int(time.time() * 1000)
    response = httpx.post(
        "https://api.hyperliquid.xyz/info",
        json={"type": "userFills", "user": address, "aggregateByTime": True},
        timeout=4,
    )
    rows = response.raise_for_status().json()
    if not isinstance(rows, list):
        raise ValueError("Invalid fills")
    fills = [
        row for row in rows
        if now - 7 * 86400000 <= row["time"] <= now
        and re.search(r"\b(Long|Short)\b", row["dir"])
    ]
    if not fills:
        return "No perp fills seen in the latest sample (7d)."
    lines = ["Hyperliquid · latest perp fills · UTC"]
    for row in sorted(fills, key=lambda x: x["time"], reverse=True)[:3]:
        stamp = time.strftime("%b %d %H:%M", time.gmtime(row["time"] / 1000))
        lines.append(f"{stamp} · {row['coin']} {row['dir']} · {row['sz']} @ {row['px']}")
    return "\n".join(lines)


def lookup(args) -> list[Wallet] | str:
    if len(args) != 1 or not re.fullmatch(r"@?[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}", args[0]):
        return "Usage: /fomo @handle"
    handle = args[0].lstrip("@")
    key = os.getenv("FOMO_API_KEY", "").strip()
    if not key:
        return "FOMO lookup disabled. Set FOMO_API_KEY in Railway."
    try:
        response = httpx.get(
            f"https://api.fomoapi.io/v2/wallets/{handle}",
            headers={"Authorization": f"Bearer {key}"},
            timeout=4,
        )
        if response.status_code in (401, 403):
            return "FOMO access denied. Check the Railway API key and plan."
        if response.status_code in (402, 429):
            return "FOMO credit or rate limit reached."
        if response.status_code == 404:
            return f"@{handle} · No wallet on file."
        data = response.raise_for_status().json()
        if data.get("found") is False:
            return f"@{handle} · No wallet on file."
        if data["handle"].lstrip("@").casefold() != handle.casefold():
            return "FOMO returned a different handle. Wallets withheld."
        wallets = data["wallets"]
        verified = data.get("verified") or {}
        matches = []
        for chain, pattern in (("evm", r"0x[0-9a-fA-F]{40}"),
                               ("solana", r"[1-9A-HJ-NP-Za-km-z]{32,44}")):
            address = wallets.get(chain)
            if not address or not re.fullmatch(pattern, address):
                continue
            label = "EVM" if chain == "evm" else "Solana"
            proof = verified.get(chain) is True
            activity = ""
            if chain == "evm" and proof:
                try:
                    activity = recent_perps(address)
                except (httpx.HTTPError, ValueError, TypeError, KeyError, OverflowError):
                    activity = "Hyperliquid activity unavailable."
            matches.append(Wallet(handle, label, address, proof, activity=activity))
        return matches or f"@{handle} · No usable wallet on file."
    except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
        return "FOMO lookup unavailable. Try again later."
