"""Testnet perpetuals. Each confirmation can authorize exactly one exchange mutation."""

import os
import time
from decimal import ROUND_DOWN, ROUND_UP
from decimal import Decimal as D

from eth_account import Account
from hyperliquid.exchange import Exchange
from hyperliquid.info import Info
from hyperliquid.utils.constants import TESTNET_API_URL
from hyperliquid.utils.types import Cloid


class Refused(Exception):
    pass


def require(ok, reason):
    if not ok:
        raise Refused(reason)


def number(x):
    try:
        v = D(str(x))
    except ArithmeticError:
        raise Refused("Invalid number")
    require(v.is_finite() and 0 < v <= 10**13 and v.adjusted() >= -8, "Invalid amount")
    return v


def exact(v, places):
    require(
        v == v.quantize(D(1).scaleb(-places)) and D(str(float(v))) == v,
        "Unsupported precision",
    )


def price(x, places):
    p = number(x)
    exact(p, places)
    require(
        p == int(p) or len(p.normalize().as_tuple().digits) <= 5,
        "Price exceeds five significant digits",
    )
    return p


def position(state, coin):
    return next(
        (
            x["position"]
            for x in state["assetPositions"]
            if x["position"]["coin"] == coin
        ),
        {},
    )


def plan(args, state, orders, meta, mid, active, approved=None):
    cmd, c, *a = args
    require(meta.get("name") == c and not meta.get("isDelisted"), "Unknown market")
    pos = position(state, c)
    held = D(pos.get("szi", "0"))
    base = dict(action=cmd, coin=c, held=str(held))
    old = None
    if cmd in ("cancel", "modify"):
        oid = int(a.pop(0))
        old = next((o for o in orders if o["oid"] == oid and o["coin"] == c), None)
        require(old, "Order no longer open")
        base.update(
            oid=oid,
            previous=[old["side"], old["sz"], old["limitPx"], old.get("triggerPx")],
        )
        if cmd == "cancel":
            return base
        require(
            old.get("orderType") == "Limit"
            and not old.get("reduceOnly")
            and len(a) == 2,
            "Modify standard entry limits only",
        )
    lev = active["leverage"]
    if cmd == "leverage":
        n = int(a[0])
        require(
            len(a) == 1
            and 1 <= n <= meta["maxLeverage"]
            and not held
            and not any(o["coin"] == c for o in orders),
            "Leverage requires flat market, no orders and valid multiplier",
        )
        return dict(**base, isolated=n)
    require(cmd in ("long", "short", "modify", "sl", "tp", "close"), "Unknown command")
    exit = cmd in ("sl", "tp", "close")
    trigger = cmd in ("sl", "tp")
    buy = held < 0 if exit else (old["side"] == "B" if old else cmd == "long")
    if exit:
        require(held and len(a) <= 1 + trigger, "Check position and exit arguments")
        if trigger:
            target = a.pop(0)
        size = number(a[0]) if a else abs(held)
        require(size <= abs(held), "Exceeds position")
    else:
        require(
            1 <= len(a) <= 2 and (held == 0 or buy == (held > 0)),
            "Use /close before reversing",
        )
        size = number(a.pop(0))
        require(1 <= int(lev["value"]) <= meta["maxLeverage"], "Invalid leverage")
        base.update(leverage=lev)
    sz = meta["szDecimals"]
    exact(size, sz)
    places = 6 - sz
    mid = number(mid)
    if trigger:
        p = price(target, places)
        mark = number(active["markPx"])
        require((p > mark if (cmd == "tp") != buy else p < mark), "Wrong side of mark")
        typ = {"trigger": {"triggerPx": float(p), "isMarket": True, "tpsl": cmd}}
    elif a and not exit:
        p = price(a[0], places)
        typ = {"limit": {"tif": "Gtc"}}
    else:
        cap = mid * (D("1.005") if buy else D("0.995"))
        step = D(1).scaleb(min(0, max(-places, cap.adjusted() - 4)))
        p = cap.quantize(step, rounding=ROUND_DOWN if buy else ROUND_UP)
        if approved is not None:
            p = price(approved, places)
            require(p <= cap if buy else p >= cap, "Request a fresh market preview")
        require(p >= mid if buy else p <= mid, "Tick too coarse for market cap")
        typ = {"limit": {"tif": "Ioc"}}
    if not exit:
        i = 0 if buy else 1
        cost = size * max(mid, p)
        require(size * min(mid, p) >= 10, "Below $10 minimum")
        require(
            size <= D(active["maxTradeSzs"][i])
            and cost * (1 / D(lev["value"]) + D(".001"))
            <= min(D(state["withdrawable"]), D(active["availableToTrade"][i])),
            "Insufficient margin",
        )
    return dict(
        **base, buy=buy, size=str(size), price=str(p), order_type=typ, reduce_only=exit
    )


class Venue:
    def __init__(self, address):
        self.address = address
        self.info = Info(TESTNET_API_URL, skip_ws=True, timeout=6)
        self.exchange = None

    def active(self, c):
        return self.info.post(
            "/info", {"type": "activeAssetData", "user": self.address, "coin": c}
        )

    def state(self):
        return self.info.user_state(self.address)

    def orders(self):
        return self.info.frontend_open_orders(self.address)

    def preview(self, args, approved=None):
        c = args[1]
        markets, contexts = self.info.meta_and_asset_ctxs()
        meta, ctx = next(
            ((m, x) for m, x in zip(markets["universe"], contexts) if m["name"] == c),
            ({}, {}),
        )
        return plan(
            args,
            self.state(),
            self.orders(),
            meta,
            self.info.all_mids().get(c),
            dict(self.active(c), markPx=ctx.get("markPx")),
            approved,
        )

    def authorize(self):
        agent = Account.from_key(os.environ["HL_AGENT_KEY"])
        require(
            agent.address.lower() != self.address.lower()
            and any(
                a["address"].lower() == agent.address.lower()
                and a["validUntil"] > time.time() * 1000 + 15000
                for a in self.info.extra_agents(self.address)
            ),
            "Named agent missing or expired",
        )
        if self.exchange is None:
            self.exchange = Exchange(
                agent, TESTNET_API_URL, account_address=self.address, timeout=6
            )

    def send(self, p, key):
        x = self.exchange
        c = p["coin"]
        if p["action"] == "cancel":
            return x.cancel(c, p["oid"])
        if p["action"] == "leverage":
            return x.update_leverage(p["isolated"], c, is_cross=False)
        args = (
            c,
            p["buy"],
            float(p["size"]),
            float(p["price"]),
            p["order_type"],
            p["reduce_only"],
            Cloid("0x" + key),
        )
        return (
            x.modify_order(p["oid"], *args)
            if p["action"] == "modify"
            else x.order(*args)
        )

    def reconcile(self, p, key):
        if p["action"] == "leverage":
            l = self.active(p["coin"])["leverage"]
            return (
                "verified"
                if l["type"] == "isolated" and l["value"] == p["isolated"]
                else None
            )
        if p["action"] == "cancel":
            r = self.info.query_order_by_oid(self.address, p["oid"])
        else:
            r = self.info.query_order_by_cloid(self.address, Cloid("0x" + key))
        if r.get("status") == "order":
            status = r["order"]["status"]
            if p["action"] == "cancel" and status == "open":
                return None
            return status
