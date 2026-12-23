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
    threading.Thread(target=scanner,args=(s,stop),daemon=True).start()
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


# Read-only mainnet research. No venue, execution or LLM calls.
import time, os, json
from datetime import datetime
import httpx
from concurrent.futures import ThreadPoolExecutor
from zoneinfo import ZoneInfo

UNIVERSE = ('BTC','ETH','SOL','ZEC','xyz:ANT')
SOURCE = 'https://hype-intelligence-production.up.railway.app/mcp'


def intelligence(client, name, **args):
    response = client.post(SOURCE, json={'jsonrpc':'2.0','id':1,'method':'tools/call',
        'params':{'name':name,'arguments':args}})
    response.raise_for_status()
    payload = response.json()
    if 'error' in payload:
        raise ValueError('MCP request rejected')
    reply = payload['result']
    if reply.get('isError'):
        raise ValueError('upstream unavailable')
    data = reply.get('structuredContent')
    if data is None:
        data = json.loads(reply['content'][0]['text'])
    if isinstance(data,dict) and list(data)==['result']:
        data = data['result']
    return data


def thesis(c, bars, x, end):
    # Symmetrical rules. Use completed bars only and freeze the level before the break.
    b = bars['15m']
    if b[-1]['T']+1 != end*1000 or x['summary'].get('closed_at') != end:
        return
    tape = x['flow_15m']
    if abs(time.time()-x.get('observed',0))>25 or not 0<=time.time()-tape.get('end_exclusive',0)<130:
        return
    if tape.get('buy_pct') is None or 'oi_change' not in tape:
        return
    picks = []
    for d in (1,-1):
        def hi(z):
            return d*float(z['h' if d==1 else 'l'])
        def lo(z):
            return d*float(z['l' if d==1 else 'h'])
        def close(z):
            return d*float(z['c'])
        # Trend alignment or a sweep at the edge of the six-hour range.
        aligned = all(close(bars[k][-1])>close(bars[k][-4]) for k in ('1h','4h'))
        for age in range(4):
            i = len(b)-1-age
            impulse = b[i]
            level = max(map(hi,b[i-4:i]))
            rv = 20*float(impulse['v'])/max(1e-10,sum(float(z['v']) for z in b[i-20:i]))
            if rv<1.5 or close(impulse)<=level or close(impulse)<=d*float(impulse['o']):
                continue
            sweeps = [j for j in range(i-8,i+1)
                      if lo(b[j])<min(map(lo,b[j-8:j]))<close(b[j])]
            if not sweeps:
                continue
            j = sweeps[-1]
            if not aligned and lo(b[j])>min(map(lo,b[j-24:j])):
                continue
            floor = min(map(lo,b[j:i+1]))
            tail = b[i+1:]
            if any(close(z)<level or lo(z)<=floor for z in tail):
                continue
            if d*float(x['markPx'])<level:
                continue
            tested = any(lo(z)<=level+abs(level)*.0015 and float(z['v'])<float(impulse['v'])
                         and close(z)>level for z in tail)
            if age and not tested:
                continue
            if d*tape['cvd_change']<=0 or (not age and tape['oi_change']<=0):
                continue
            w = x['watch_15m']
            if w['status']!='observed':
                continue
            net = sum(v.get('buy_usd',0)-v.get('sell_usd',0) for v in w['fills_usd'].values())
            if d*net<0:
                continue
            side = 'LONG' if d==1 else 'SHORT'
            picks.append(dict(coin=c,side=side,level=d*level,invalid=d*floor,
                phase='RETEST' if tested else 'ARMED',key=f"{c}-{side}-{impulse['t']}",
                expires=(impulse['T']+1)//1000+3600,rv=round(rv,2),buy=round(tape['buy_pct'],1),
                oi=round(tape['oi_change'],2),wallet=round(net),funding=round(float(x['funding'])*100,5),
                daily='up' if float(bars['1d'][-1]['c'])>float(bars['1d'][-2]['c']) else 'down',
                score=10*int(tested)+2*int(aligned)+min(rv,4)+abs(tape['buy_pct']-50)/50))
    return max(picks,key=lambda z:z['score'],default=None)


def collect_scan(end):
    with httpx.Client(headers={'Accept':'application/json, text/event-stream'},
                      timeout=8,trust_env=False) as client:
        def chart(pair):
            c,k = pair
            try:
                r = intelligence(client,'candles',coin=c,interval=k)
                bars=r['bars']
                step={'15m':900,'1h':3600,'4h':14400,'1d':86400}[k]
                # Short-listed markets may have fewer than 60 days of history.
                n=60 if k=='15m' else 4
                if (len(bars)>=n and bars[-1]['T']+1==end//step*step*1000
                    and all(y['t']-x['t']==step*1000 for x,y in zip(bars[-n:],bars[-n+1:]))):
                    return bars
                print('Sniper gap',c,k,len(bars),flush=True)
            except Exception as exc:
                print('Sniper unavailable',c,k,type(exc).__name__,flush=True)
        pairs = [(c,k) for c in UNIVERSE for k in ('15m','1h','4h','1d')]
        with ThreadPoolExecutor(4) as pool:
            rows = dict(zip(pairs,pool.map(chart,pairs)))
        snap = intelligence(client,'market_snapshot')
    picks, valid = [], {}
    for c in UNIVERSE:
        bars = {k:rows[c,k] for k in ('15m','1h','4h','1d')}
        if not all(bars.values()) or c not in snap:
            continue
        if bars['15m'][-1]['T']+1 != end*1000:
            continue
        valid[c] = bars['15m'][-1]
        p = thesis(c,bars,snap[c],end)
        if p:
            picks.append(p)
    return valid, picks


def signal_event(old, valid, picks, end):
    if old and old['expires']>=end:
        b = valid.get(old['coin'])
        if not b:
            return
        d = 1 if old['side']=='LONG' else -1
        if d*(float(b['c'])-old['level'])<0 or d*(float(b['l' if d==1 else 'h'])-old['invalid'])<=0:
            return dict(old,phase='INVALIDATED',expires=0)
        return next((p for p in picks if p['key']==old['key'] and p['phase']=='RETEST'
                     and old['phase']=='ARMED'),None)
    if picks and len(valid)==len(UNIVERSE):
        return max(picks,key=lambda z:z['score'])


def scan_once(s,end):
    valid,picks = collect_scan(end)
    print('Sniper closed',end,'charts',len(valid),'candidates',len(picks),flush=True)
    m=s.memory
    previous=m.recent('sniper_sent',1)
    event=signal_event(previous[0] if previous else None,valid,picks,end)
    if event and 0<=time.time()-end<180:
        e=event
        stamp=datetime.fromtimestamp(end,ZoneInfo('America/New_York')).strftime('%H:%M ET')
        msg=f"HYPE · Mainnet watch · {stamp} · {e['coin']} {e['side']} · {e['phase']}\n"
        if e['phase']=='INVALIDATED':
            msg+=f"Prior setup failed at shelf {e['level']} or swing {e['invalid']}. Discard watch."
        else:
            msg+=(f"15m shelf {e['level']} · swing invalidation {e['invalid']} · daily {e['daily']}\n"
                  f"Break {e['rv']}x volume · trailing buys {e['buy']}% · OI {e['oi']:+} · funding {e['funding']}%\n"
                  f"Tracked net fills {e['wallet']:+} USD. "+
                  ('Await lighter retest. ' if e['phase']=='ARMED' else 'Retest detected. ')+
                  "Review 5m, liquidity and net 3R in chat before action. No order.")
        ref=e['key']+e['phase']
        if m.record('sniper_claim',e,ref):
            send(min(s.users),msg)
            m.record('sniper_sent',e,ref)
            print('Sniper delivered',e['phase'],flush=True)
    return len(valid)==len(UNIVERSE)


def scanner(s,stop):
    if os.getenv('SNIPER_ENABLED','true').lower()!='true' or len(s.users)!=1:
        print('Sniper paused: disabled or ambiguous recipient',flush=True)
        return
    while not stop.is_set():
        try:
            chat=telegram('getChat',{'chat_id':min(s.users)})
            if chat['type']!='private' or chat['id']!=min(s.users):
                print('Sniper paused: private chat required',flush=True)
                return
            try:
                if time.time()<1797996300 and s.memory.record("sniper_test", {"kind":"delivery"}, "private-20261223T031238Z"):
                    result=telegram("sendMessage",dict(chat_id=chat["id"], text="🔱 HYPER SNIPER · DELIVERY TEST\nYour private alert channel is connected. This is a test only. No trade signal or order."))
                    if result.get("message_id") and result["chat"]["id"]==chat["id"]:
                        print("Sniper delivery verified",result["message_id"],flush=True)
            except Exception as err:
                print("Sniper delivery error",type(err).__name__,flush=True)
            print('Sniper private route verified',flush=True)
            break
        except Exception as exc:
            print('Sniper route fault',type(exc).__name__,flush=True)
            stop.wait(60)
    last=None
    while not stop.is_set():
        now=int(time.time())
        end=now//900*900
        if now-end<45:
            stop.wait(end+45-now)
            continue
        try:
            if scan_once(s,end) or now-end>155:
                last=end
        except Exception as exc:
            import traceback
            print('Sniper fault',type(exc).__name__,traceback.extract_tb(exc.__traceback__)[-1].lineno,getattr(getattr(exc,'response',None),'status_code',''),flush=True)
        stop.wait(max(1,end+945-time.time()) if last==end else 45)
