import os
import secrets
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, UTC
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from eth_utils import to_checksum_address
from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from bot import handle, send, telegram
from memory import Memory
from terminal import Venue


def worker(app, stop):
    # One Telegram consumer even during rolling replacements.
    while not stop.is_set():
        try:
            with app.state.memory.db() as leader:
                leader.autocommit = True
                if leader.execute("select pg_try_advisory_lock(82272)").fetchone()[0]:
                    poll(app, stop, leader)
        except Exception as e:
            print("Leadership fault", type(e).__name__, flush=True)
        stop.wait(2)


def poll(app, stop, leader):
    s = app.state
    m = s.memory
    next_sync = 0
    warned = set()
    while not stop.is_set():
        leader.execute("select 1")
        try:
            if not getattr(s, "venue", None):
                s.venue = Venue(m.a)
            v = s.venue
            if time.monotonic() >= next_sync:
                next_sync = time.monotonic() + 10
                state = m.sync(v)
                mids = v.info.all_mids()
                m.record("market", {c: mids.get(c) for c in ("BTC", "ETH", "SOL")})
                near = set()
                for x in state["assetPositions"]:
                    p = x["position"]
                    c = p["coin"]
                    if (
                        p["liquidationPx"]
                        and abs(float(p["liquidationPx"]) / float(mids[c]) - 1) <= 0.05
                    ):
                        near.add(c)
                        if c not in warned:
                            for uid in s.users:
                                send(
                                    uid,
                                    f"Liquidation within 5% of mid · {c} · {p['liquidationPx']}",
                                )
                warned = near
                s.synced = time.monotonic()
        except Exception as e:
            print("Sync fault", type(e).__name__, flush=True)
        try:
            for u in telegram(
                "getUpdates",
                dict(
                    offset=m.control()[2],
                    timeout=1,
                    limit=10,
                    allowed_updates=["message", "callback_query"],
                ),
            ):
                handle(u, s.venue, m, s.users)
                with m.db() as db:
                    db.execute(
                        "update control set tg_offset=%s where account=%s",
                        (u["update_id"] + 1, m.a),
                    )
            s.polled = time.monotonic()
        except Exception as e:
            print("Poll fault", type(e).__name__, flush=True)
            stop.wait(3)


@asynccontextmanager
async def lifespan(app):
    s = app.state
    s.users = {int(x) for x in os.environ["TELEGRAM_USERS"].split(",")}
    if min(s.users) <= 0 or not os.environ["TELEGRAM_TOKEN"]:
        raise RuntimeError("Telegram configuration required")
    s.memory = Memory(
        os.environ["DATABASE_URL"], to_checksum_address(os.environ["HL_ACCOUNT"])
    )
    s.polled = s.synced = float("-inf")
    s.venue = None
    stop = threading.Event()
    t = threading.Thread(target=worker, args=(app, stop), daemon=True)
    t.start()
    yield
    stop.set()
    t.join(10)


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/health")
def health():
    return {"alive": True, "network": "testnet"}


@app.get("/ready")
def ready():
    s = app.state
    if time.monotonic() - min(s.polled, s.synced) > 45:
        raise HTTPException(503)
    s.memory.control()
    return {"ready": True}


def auth(authorization: str = Header("")):
    token = os.getenv("GROK_TOKEN", "")
    if len(token) < 32 or not secrets.compare_digest(
        authorization.encode(), ("Bearer " + token).encode()
    ):
        raise HTTPException(401)


api = APIRouter(prefix="/v1", dependencies=[Depends(auth)])


@api.get("/market")
def market():
    return app.state.venue.info.all_mids()


@api.get("/account")
def account():
    return app.state.venue.state()


@api.get("/positions")
def positions():
    return account()["assetPositions"]


@api.get("/trades")
def trades():
    return app.state.memory.recent("fill", 100)


@api.get("/outcomes")
def outcomes():
    return app.state.memory.recent("outcome", 100)


class Thesis(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    id: UUID
    coin: str = Field(pattern=r"^[A-Za-z0-9]{1,16}$")
    reasoning: str = Field(min_length=1, max_length=1500)


class Outcome(BaseModel):
    signal_id: UUID
    realized_pnl: Decimal
    notes: str = Field(max_length=500)


Amount = Annotated[Decimal, Field(gt=0, max_digits=18, decimal_places=8)]


class Recommendation(Thesis):
    side: Literal["long", "short"]
    timestamp: int
    entry: Amount
    stop: Amount
    targets: list[Amount] = Field(min_length=1, max_length=6)


class Signal(Recommendation):
    size: Amount


def alert_auth(authorization: str = Header("")):
    token = os.getenv("GROK_ALERT_TOKEN", "")
    if len(token) < 32 or not secrets.compare_digest(
        authorization.encode(), ("Bearer " + token).encode()
    ):
        raise HTTPException(401)


@app.post("/v1/recommendations", dependencies=[Depends(alert_auth)])
def recommend(body: Recommendation):
    validate_levels(body)
    m = app.state.memory
    if not m.record("recommendation", body.model_dump(mode="json"), str(body.id)):
        raise HTTPException(409, "Duplicate recommendation")
    stamp = datetime.fromtimestamp(body.timestamp, UTC).strftime(
        "%Y-%m-%d %H:%M:%S UTC"
    )
    levels = "  ·  ".join(f"TP{i} {t}" for i, t in enumerate(body.targets, 1))
    text = (
        f"GROK  |  {body.coin}  {body.side.upper()}\n{stamp}\n"
        f"Entry {body.entry}  ·  Stop {body.stop}\n{levels}\n\n"
        f"{body.reasoning}\n\nAlert only · No order submitted"
    )
    try:
        send(min(app.state.users), text)
    except Exception:
        m.record("event", {"alert_delivery_unverified": str(body.id)})
        raise HTTPException(502, "Saved but delivery unverified")
    return {"delivered": True}


@api.post("/theses")
def thesis(body: Thesis):
    return {
        "created": app.state.memory.record(
            "thesis", body.model_dump(mode="json"), str(body.id)
        )
    }


@api.post("/outcomes")
def outcome(body: Outcome):
    return {
        "created": app.state.memory.record(
            "outcome", body.model_dump(mode="json"), str(body.signal_id)
        )
    }


def validate_levels(body: Recommendation):
    if not 0 <= time.time() - body.timestamp < 120:
        raise HTTPException(422, "Stale or future signal")
    sign = 1 if body.side == "long" else -1
    if (body.entry - body.stop) * sign <= 0 or any(
        (t - body.entry) * sign <= 0 for t in body.targets
    ):
        raise HTTPException(422, "Invalid levels")


@api.post("/signals")
def signal(body: Signal):
    validate_levels(body)
    m = app.state.memory
    with m.db() as db:
        row = db.execute(
            "insert into journal(account,kind,data,ref) values(%s,'signal',%s,%s) on conflict do nothing returning seq",
            (m.a, body.model_dump_json(), str(body.id)),
        ).fetchone()
    if not row:
        raise HTTPException(409, "Duplicate signal")
    try:
        send(
            min(app.state.users),
            f"Grok · TESTNET · {body.timestamp} UTC epoch\n{body.side} {body.size} {body.coin} @ {body.entry}\nStop {body.stop} · targets {', '.join(map(str, body.targets))}\n{body.reasoning}",
            [("Review entry only", "/signal " + str(row[0]))],
        )
    except Exception:
        m.record("event", {"delivery_failed": str(body.id)})
        raise HTTPException(502, "Saved but delivery unverified")
    return {"delivered": True}


app.include_router(api)
