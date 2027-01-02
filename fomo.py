"""On-demand, read-only trader lookup. No wallet keys or account mutations."""
from dataclasses import dataclass
import math
import os
import re
import time

import httpx


HANDLE = r"@?[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}"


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
    if len(args) != 1 or not re.fullmatch(HANDLE, args[0]):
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


WINDOWS = ("24h", "7d", "30d", "all")


def perps_board(window):
    """Preserve FOMO's perps-only ranking. Never substitute spot or account PnL."""
    if window not in WINDOWS:
        return "Unsupported ranking window."
    key = os.getenv("FOMO_API_KEY", "").strip()
    if not key:
        return "FOMO lookup disabled. Set FOMO_API_KEY in Railway."
    try:
        response = httpx.get(
            "https://api.fomoapi.io/v2/leaderboard/perps",
            params={"window": window, "limit": 25},
            headers={"Authorization": f"Bearer {key}"}, timeout=5,
        )
        if response.status_code in (401, 403):
            return "FOMO access denied. Check the Railway API key and plan."
        if response.status_code in (402, 429):
            return "FOMO credit or rate limit reached."
        data = response.raise_for_status().json()
        for _ in range(3):
            if not isinstance(data, dict):
                break
            data = next((data[k] for k in ("traders", "leaderboard", "results", "items",
                        "entries", "rankings", "rows", "users", "data") if k in data), None)
        if not isinstance(data, list):
            return "Unexpected FOMO leaderboard response. Rankings unavailable."
        board = []
        for rank, row in enumerate(data[:25], 1):
            if not isinstance(row, dict):
                continue
            trader = row.get("user") or row.get("trader") or row.get("profile")
            trader = trader if isinstance(trader, dict) else {}
            handle = row.get("handle") or trader.get("handle") or row.get("username") or trader.get("username")
            if not isinstance(handle, str) or not re.fullmatch(HANDLE, handle):
                continue
            pnl = next((row[k] for k in ("perpsPnlUsd", "perpsPnl", "perpPnl", "pnlUsd",
                        "pnl", "totalPnlUsd", "totalPnl", "profitUsd") if row.get(k) is not None), None)
            try:
                value = float(str(pnl))
                label = f"{'-' if value < 0 else ''}${abs(value):,.2f}" if math.isfinite(value) and abs(value) < 1e18 else "PnL unavailable"
            except ValueError:
                label = "PnL unavailable"
            board.append((rank, handle.lstrip("@"), label))
        return board or "No readable FOMO perp traders for this window."
    except (httpx.HTTPError, ValueError):
        return "FOMO leaderboard unavailable. Try again later."
