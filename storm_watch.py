"""BTC context only. Input is contiguous, validated, closed five-minute OHLCV."""
from collections import Counter
from math import sqrt


def span(rows):
    return min(b["l"] for b in rows), max(b["h"] for b in rows)


def width(rows):
    # Full 2-sigma Bollinger width, normalized by the mean.
    mean = sum(b["c"] for b in rows) / len(rows)
    return 4 * sqrt(sum((b["c"] - mean)**2 for b in rows) / len(rows)) / mean


def atr(rows):
    return sum(max(b["h"], a["c"]) - min(b["l"], a["c"])
               for a, b in zip(rows, rows[1:])) / (len(rows) - 1)


def profile(rows):
    # Cheap proxy only. Allocate each bar's volume to its HLC3 bucket.
    # Cache at the caller on the quarter hour, not tick by tick.
    bins = Counter()
    for b in rows:
        bucket = int((b["h"] + b["l"] + b["c"]) / 150)
        bins[bucket] += b["v"]
    peak = max(bins, key=bins.get)
    remaining = sum(bins.values()) * .70 - bins[peak]
    left = right = peak
    keys = sorted(bins)
    i = j = keys.index(peak)
    while remaining > 0 and (i or j < len(keys)-1):
        if j == len(keys)-1 or (i and bins[keys[i-1]] >= bins[keys[j+1]]):
            i -= 1
            left = keys[i]
            remaining -= bins[left]
        else:
            j += 1
            right = keys[j]
            remaining -= bins[right]
    return {"val": left*50, "poc": peak*50+25, "vah": (right+1)*50}


def classify(bars, flow, levels):
    z, prev = bars[-1], bars[-2]
    low, high = span(bars[-13:-1])
    baseline = atr(bars[-29:-14])
    avg = sum(b["v"] for b in bars[-21:-1]) / 20
    if not avg or not baseline or high <= low or not z["v"]:
        return None
    c = z["c"]
    rv = z["v"] / avg
    atr_ratio = atr(bars[-15:]) / baseline
    half_low, half_high = span(bars[-6:])
    narrow = half_high - half_low <= 1.5 * baseline
    bands = width(bars[-6:]) < .7 * width(bars[-18:-6])
    tight = (narrow and (bands or atr_ratio <= .8)) or (bands and atr_ratio <= .8)
    proximity = min(.4 * baseline, (high-low) / 5)
    edge = 1 if abs(c-high) <= proximity else -1 if abs(c-low) <= proximity else 0
    delta, oi = flow.get("cvd_change"), flow.get("oi_change")
    tag = flow.get("possible_absorption")
    up, down = z["h"] > high, z["l"] < low
    side = 1 if up and not down else -1 if down and not up else 0
    prior_low, prior_high = span(bars[-14:-2])
    prior_avg = sum(b["v"] for b in bars[-22:-2]) / 20
    state, direction, reason = "BALANCE", 0, "inside range"
    # A lighter sweep needs a directional impulse through the wick.
    # Compare with prior bodies only, excluding both candles in the pattern.
    body_avg = sum(abs(b["c"] - b["o"]) for b in bars[-22:-2]) / 20
    body = abs(c - z["o"])
    displaced = (body >= max(1.5 * body_avg, .5 * baseline)
                 and body >= .6 * (z["h"] - z["l"])
                 and (c - z["o"]) * (c - prev["c"]) > 0)
    heavy = prev["v"] >= 1.5 * prior_avg
    if prior_avg and prev["v"] > 0 and (heavy or displaced) and (
        (prev["h"] > prior_high > prev["c"] and c < prev["l"]) or
        (prev["l"] < prior_low < prev["c"] and c > prev["h"])
    ):
        state, direction = "REVERSAL", 1 if c > prev["h"] else -1
        reason = ("sweep rejected, next close broke rejection bar" if heavy
                  else "light sweep reclaimed, next candle displaced beyond wick")
    elif (c > high or c < low) and rv >= 1.5:
        state, direction = "EXPANSION", 1 if c > high else -1
        reason = "high-volume close outside prior hour"
    elif side and low < c < high and rv >= 1.5:
        state, direction = "EXHAUSTION", -side
        reason = "high-volume sweep back inside prior hour"
    elif edge and tag == ("passive_selling" if edge > 0 else "passive_buying"):
        state, direction, reason = "PRESSURE", -edge, "possible absorption at range edge"
    elif edge and tight and oi is not None and oi > 0 and edge * delta > 0:
        state, direction, reason = "PRESSURE", edge, "compression, rising OI and aligned CVD"
    elif tight:
        state, reason = "COMPRESSION", "range, ATR or bands contracting"
    elif c > high or c < low:
        state, reason = "PROBE", "outside range on lighter volume"
    near_value = min(abs(c - levels[k]) for k in ("val", "vah")) <= proximity
    return dict(compressed=tight, near_value=near_value, state=state, bias={0:"neutral", 1:"up", -1:"down"}[direction],
                reason=reason, low=low, high=high, close=c, rv=round(rv, 2),
                atr_ratio=round(atr_ratio, 2), cvd=delta, oi=oi, profile=levels)


class StormWatch:
    def __init__(self):
        self.end = 0
        self.previous = None
        self.levels = None
        self.last_ping = {}
        self.tight_until = 0

    def update(self, bars, flow, end):
        if end <= self.end:
            return
        if self.end // 900 != end // 900 or self.levels is None:
            self.levels = profile(bars[-32:-2])
        event = classify(bars, flow, self.levels)
        consecutive = end == self.end + 300
        self.end = end
        if not consecutive or not event:
            self.tight_until = 0
        if not event:
            self.previous = None
            return
        event["after_compression"] = end <= self.tight_until
        if event["compressed"]:
            self.tight_until = end + 1800
        key = event["state"], event["bias"]
        changed = key != self.previous or not consecutive
        self.previous = key
        if not changed:
            return
        return dict(event, end=end, coin="BTC")

    def notify(self, event):
        state = event["state"]
        # A sweep or squeeze alone is too noisy. Keep all transitions in shadow logs.
        if state == "EXPANSION":
            if not event["after_compression"] or event["rv"] < 2:
                return False
        elif state == "PRESSURE":
            if not (event["compressed"] or event["near_value"]):
                return False
        elif state != "REVERSAL":
            return False
        key = event["bias"]
        if event["end"] - self.last_ping.get(key, -1800) < 1800:
            return False
        self.last_ping[key] = event["end"]
        return True
