from html import escape
from functools import lru_cache
import json
import re
import os
import secrets
import time
from decimal import Decimal as D

import httpx

from fomo import WINDOWS, Wallet, lookup as fomo_lookup, perps_board
from memory import enabled
from terminal import Refused, require

HELP = """HYPE · TESTNET · base asset units
/journal · mainnet read-only, last 24h
/top perps [24h | 7d | 30d | all] · ranked traders
/fomo @handle · wallets + recent Hyperliquid fills
/wallets · saved FOMO addresses
/balance /positions /price BTC /orders /history /pnl
/long BTC size [limit]  /short BTC size [limit]
/leverage BTC multiplier (isolated)
/tp BTC price [size]  /sl BTC price [size]
/close BTC [size]  /cancel BTC oid
/modify BTC oid size price
/status /pause /resume
Market entries and closes use IOC with a 0.5% cap. Stops and targets are separate trigger orders."""


@lru_cache(maxsize=8)
def verify_private(uid):
    chat = telegram("getChat", {"chat_id": uid})
    require(chat["type"] == "private" and chat["id"] == uid, "Private chat required")


def send(uid, text, buttons=None, *, private=False):
    if private:
        verify_private(uid)
    payload = dict(chat_id=uid, text=text[:4000])
    if buttons:
        payload["reply_markup"] = {
            "inline_keyboard": [[{"text": t, "callback_data": d}] for t, d in buttons]
        }
    return telegram("sendMessage", payload)


def telegram(method, payload):
    r = httpx.post(
        "https://api.telegram.org/bot" + os.environ["TELEGRAM_TOKEN"] + "/" + method,
        json=payload,
        timeout=8,
    ).json()
    require(r.get("ok"), "Telegram unavailable")
    return r["result"]


def mainnet_journal():
    """Private, on-demand report. Never use the testnet signer or relay data to Grok."""
    address = os.getenv("HL_JOURNAL_ADDRESS", "").strip()
    if not re.fullmatch(r"0x[0-9a-fA-F]{40}", address):
        return "Journal off. Set HL_JOURNAL_ADDRESS to a public mainnet address."
    end = int(time.time() * 1000)
    start = end - 86400000
    totals = {}
    with httpx.Client(timeout=5, trust_env=False) as client:
        for kind in ("userFillsByTime", "userFunding"):
            response = client.post("https://api.hyperliquid.xyz/info", json={
                "type": kind, "user": address, "startTime": start, "endTime": end
            })
            rows = response.raise_for_status().json()
            if not isinstance(rows, list) or len(rows) >= 500:
                return "Journal incomplete. Response limit or data issue. Totals withheld."
            for row in rows:
                if not start <= int(row["time"]) < end:
                    continue
                funding = kind == "userFunding"
                item = row["delta"] if funding else row
                coin = item["coin"]
                if coin not in ("BTC", "ETH", "SOL", "ZEC"):
                    continue
                values = totals.setdefault(coin, [D(0), D(0), D(0), 0])
                if funding:
                    values[2] += D(item["usdc"])
                else:
                    if item["feeToken"].strip() != "USDC":
                        return "Journal incomplete. Non-USDC fee. Totals withheld."
                    values[0] += D(item["closedPnl"])
                    values[1] += D(item["fee"])
                    values[3] += 1
    lines = ["Mainnet · 24h · USDC", "BTC / ETH / SOL / ZEC · realized only"]
    total = D(0)
    for coin, (gross, fees, funding, count) in sorted(totals.items()):
        net = gross - fees + funding
        total += net
        lines.extend([f"{coin} · {count} fills · net {net:+.4f}",
                      f"Gross {gross:+.4f} · fees {fees:.4f} · funding {funding:+.4f}"])
    lines.append(f"Total net {total:+.4f}" if totals else "No fills or funding returned.")
    return "\n".join(lines)


def wallet_reply(uid, title, wallets, nav=None):
    lines = [title]
    keyboard = []
    for i, w in enumerate(wallets, 1):
        status = "provider verified" if w.verified else "unverified"
        label = f"{i}. @{w.handle} · {w.chain}"
        when = f" · {w.searched} UTC" if w.searched else ""
        lines.append(f"<b>{escape(label)}</b>\n{status}{when}\n<code>{w.address}</code>")
        if w.activity:
            lines.append(escape(w.activity[:1200]))
        keyboard.append([{"text": f"Copy {i} · {w.chain} · …{w.address[-6:]}",
                          "copy_text": {"text": w.address}}])
    if nav:
        keyboard.append(nav)
    return telegram("sendMessage", dict(chat_id=uid, text="\n\n".join(lines),
                    parse_mode="HTML", reply_markup={"inline_keyboard": keyboard}))


def wallet_page(uid, m, args):
    if args and (len(args) != 1 or not re.fullmatch(r"[1-9][0-9]{0,6}", args[0])):
        return send(uid, "Usage: /wallets or /wallets 2")
    page = int(args[0]) if args else 1
    size = 6
    try:
        rows = m.wallet_history(uid, size + 1, (page - 1) * size)
    except Exception:
        return send(uid, "Wallet history unavailable. Try /wallets again later.")
    if not rows:
        return send(uid, "No saved wallets yet. Try /fomo @handle." if page == 1
                    else "No wallets on this page. Use /wallets for the latest.")
    nav = []
    if page > 1:
        nav.append(dict(text="‹ Newer", callback_data=f"/wallets {page-1}"))
    if len(rows) > size:
        nav.append(dict(text="Older ›", callback_data=f"/wallets {page+1}"))
    return wallet_reply(uid, f"<b>Wallet history · {page}</b>\nSaved at lookup · /fomo to refresh",
                        [Wallet(*row) for row in rows[:size]], nav)


# One short-lived snapshot per allowed user and window. Buttons refer to the
# exact snapshot so a refresh cannot silently change which wallet is selected.
_boards = {}


def top_perps(uid, args, callback):
    if callback:
        if len(args) != 3 or not re.fullmatch(r"[pw][0-9]{1,2}", args[2]):
            return None
        window, token, action = args
    else:
        if (len(args) not in (1, 2) or args[0].lower() != "perps"
                or (len(args) == 2 and args[1].lower() not in WINDOWS)):
            return send(uid, "Usage: /top perps [24h | 7d | 30d | all]")
        window = args[1].lower() if len(args) == 2 else "7d"
        action = "p0"
    snapshot = _boards.get((uid, window))
    if not snapshot or time.monotonic() - snapshot[0] >= 300:
        if callback:
            return send(uid, "Ranking expired. Run /top perps again.")
        rows = perps_board(window)
        if isinstance(rows, str):
            return send(uid, rows)
        snapshot = (time.monotonic(), secrets.token_hex(6), rows)
        _boards[uid, window] = snapshot
    _, current, rows = snapshot
    if callback and token != current:
        return send(uid, "Ranking refreshed. Use the latest list.")
    index = int(action[1:])
    if action.startswith("w"):
        if index < len(rows):
            return (rows[index][1],)
        return None
    start = index * 5
    if start >= len(rows):
        return None
    prefix = f"/top {window} {current}"
    lines = [f"FOMO · Perps PnL · {window} · {index+1}/{(len(rows)+4)//5}", ""]
    keyboard = []
    for i, (rank, handle, pnl) in enumerate(rows[start:start+5], start):
        lines.append(f"{rank}. @{handle}  ·  {pnl}")
        keyboard.append([dict(text=f"{rank} · @{handle[:35]} · EVM", callback_data=f"{prefix} w{i}")])
    nav = []
    if start:
        nav.append(dict(text="‹ Previous", callback_data=f"{prefix} p{index-1}"))
    if start + 5 < len(rows):
        nav.append(dict(text="Next ›", callback_data=f"{prefix} p{index+1}"))
    if nav:
        keyboard.append(nav)
    lines.append("\nTap a trader for a wallet lookup · up to 2,500 credits")
    return telegram("sendMessage", dict(chat_id=uid, text="\n".join(lines),
                    reply_markup={"inline_keyboard": keyboard}))


def handle(update, v, m, users):
    cb = update.get("callback_query")
    msg = cb.get("message", {}) if cb else update.get("message", {})
    uid = (cb or msg).get("from", {}).get("id")
    if (
        uid not in users
        or msg.get("chat", {}).get("type") != "private"
        or msg["chat"]["id"] != uid
    ):
        return
    if cb:
        try:
            telegram("answerCallbackQuery", dict(callback_query_id=cb["id"]))
        except (Refused, httpx.HTTPError):
            # Old callbacks must not stall subsequent updates, especially /pause.
            if cb.get("data") != "/pause":
                return
    try:
        raw = cb["data"] if cb else msg.get("text", "")
        if not raw.startswith("/"):
            return
        cmd, *a = raw[1:].split()
        if cmd == "top":
            selection = top_perps(uid, a, bool(cb))
            if not isinstance(selection, tuple):
                return selection
            a = list(selection)
        if cmd == "top" or (cmd == "fomo" and not cb):
            result = fomo_lookup(a)
            if isinstance(result, str):
                return send(uid, result)
            if cmd == "top":
                result = [w for w in result if w.chain == "EVM"]
                if not result:
                    return send(uid, f"@{a[0]} · No EVM wallet on file.")
            title = "<b>FOMO · Wallets</b>"
            try:
                m.save_wallets(uid, result)
                title += " · Saved to /wallets"
            except Exception:
                title += " · History unavailable, not saved"
            return wallet_reply(uid, title, result)
        if cmd == "wallets":
            return wallet_page(uid, m, a)
        if cmd == "journal" and not cb:
            if len(users) != 1 or a:
                return send(uid, "Journal requires a single private recipient and no arguments.")
            try:
                report = mainnet_journal()
            except Exception:
                report = "Journal unavailable. Totals withheld."
            return send(uid, report)
        if cmd == "confirm" and cb:
            return send(uid, m.confirm(uid, a[0], v))
        if cmd == "start":
            return send(
                uid,
                HELP,
                [
                    ("Prices", "/price"),
                    ("Positions", "/positions"),
                    ("Balance", "/balance"),
                    ("Lock", "/pause"),
                ],
            )
        if cmd == "pause":
            m.pause()
            return send(
                uid, "Locked. Existing orders and in-flight requests remain active."
            )
        if cmd == "status":
            return send(
                uid,
                f"Testnet · paused={m.control()[0]} · execution configured={enabled()}",
            )
        if cmd == "price":
            require(len(a) <= 1, "Try /price or /price BTC")
            mids = v.info.all_mids()
            symbols = [a[0].upper()] if a else ["BTC", "ETH", "SOL"]
            lines = [c + " mid " + str(mids.get(c, "unavailable")) for c in symbols]
            return send(
                uid,
                "TESTNET · Mid prices\n" + "\n".join(lines),
                [
                    (
                        "Refresh",
                        "/price"
                        + (" " + symbols[0] if a and symbols[0] in mids else ""),
                    )
                ],
            )
        if cmd == "orders":
            orders = v.orders()
            return send(
                uid,
                "\n".join(
                    f"{o['oid']} {o['coin']} {o['side']} {o['sz']} {o['orderType']} @ {o.get('triggerPx') if o.get('isTrigger') else o['limitPx']}"
                    for o in orders
                )
                or "No open orders",
                [
                    (f"Cancel {o['oid']}", f"/cancel {o['coin']} {o['oid']}")
                    for o in orders[:10]
                ],
            )
        if cmd == "history":
            return send(
                uid,
                "\n".join(
                    f"{f['time']} {f['coin']} {f['dir']} {f['sz']} @ {f['px']} realized {f['closedPnl']} fee {f['fee']}"
                    for f in m.recent("fill")
                )
                or "No synced fills",
            )
        if cmd in ("balance", "pnl", "positions"):
            s = v.state()
            if cmd == "balance":
                return send(
                    uid,
                    f"Equity {s['marginSummary']['accountValue']} · withdrawable {s['withdrawable']} · margin used {s['marginSummary']['totalMarginUsed']}",
                )
            ps = [i["position"] for i in s["assetPositions"]]
            if cmd == "pnl":
                with m.db() as db:
                    pnl = db.execute(
                        "select coalesce(sum(realized),0) from trades where account=%s",
                        (m.a,),
                    ).fetchone()[0]
                return send(
                    uid,
                    f"Synced realized before fees/funding {pnl} · unrealized {sum(D(p['unrealizedPnl']) for p in ps)}",
                )
            if not ps:
                return send(uid, "Flat")
            for p in ps:
                c = p["coin"]
                send(
                    uid,
                    f"{c} {p['szi']} @ {p['entryPx']} · uPnL {p['unrealizedPnl']} · liq {p['liquidationPx']}\n/tp {c} PRICE · /sl {c} PRICE",
                    [("Close " + c, "/close " + c), ("Orders", "/orders")],
                )
            return
        deadline = None
        source = "tg:" + str(update["update_id"])
        if cmd == "signal" and cb:
            with m.db() as db:
                data = db.execute(
                    "select data from journal where account=%s and kind='signal' and seq=%s",
                    (m.a, int(a[0])),
                ).fetchone()[0]
            deadline = data["timestamp"] + 120
            require(time.time() < deadline, "Signal expired")
            source = "signal:" + data["id"]
            cmd = data["side"]
            a = [data["coin"], data["size"], data["entry"]]
        if a:
            a[0] = a[0].upper()
        key, p = m.stage(uid, source, [cmd, *a], v, deadline)
        send(
            uid,
            "TESTNET · preview valid up to 45s\n"
            + json.dumps(p, indent=2)
            + (
                "\nEntry only. Set /sl and /tp separately after fill."
                if cmd in ("long", "short")
                else ""
            ),
            [("Confirm " + cmd, "/confirm " + key), ("Emergency lock", "/pause")],
        )
    except Refused as e:
        send(uid, str(e))
    except (ValueError, IndexError, KeyError, ArithmeticError):
        send(uid, "Check parameters or market. /start")
    except Exception:
        m.record("event", {"update": update["update_id"], "failed": True})
        send(uid, "Request failed or uncertain. Check exchange before retrying.")
