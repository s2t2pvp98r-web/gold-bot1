"""
Gold M15 scalp bot, ONE-SHOT version for GitHub Actions (v6). Run every 5 min.

ENTRY (checked once, right after each M15 candle closes):
  BUY  : close > EMA20 > EMA50, bullish candle, RSI(14) between 45 and 68
  SELL : close < EMA20 < EMA50, bearish candle, RSI(14) between 32 and 55
EXIT (checked on every 5-minute run while a position is open):
  - "peak"  : BUY closes when M5 RSI >= 70, SELL closes when M5 RSI <= 30
  - time    : closes after MAX_HOLD_MIN minutes
  - ATR stop loss / take profit are also set on every order
  - everything is closed after 20:00 UTC
SAFETY: one position at a time, spread filter, DEMO server only.

MODE (env var): normal (default) | heartbeat | test_trade
Keys come from GitHub Secrets. Educational code, no profit guarantee.
"""
import os
import sys
import time
from datetime import datetime, timezone, timedelta
import requests

EPIC = "GOLD"                  # verify with GET /api/v1/markets?searchTerm=gold
RES_ENTRY, ENTRY_MIN = "MINUTE_15", 15
RES_EXIT = "MINUTE_5"
EMA_FAST, EMA_SLOW, RSI_LEN, ATR_LEN = 20, 50, 14, 14
BUY_RSI = (45, 68)
SELL_RSI = (32, 55)
PEAK_RSI_HIGH, PEAK_RSI_LOW = 70, 30
SL_ATR, TP_ATR = 1.0, 1.5
MAX_HOLD_MIN = int(os.getenv("MAX_HOLD_MIN", "30"))
ENTRY_WINDOW_MIN = 7           # only enter shortly after a candle closes
MAX_SPREAD = float(os.getenv("MAX_SPREAD", "1.0"))   # price units
SESSION_START, SESSION_END = 7, 20                   # UTC hours
SIZE = float(os.getenv("SIZE", "0.1"))
DRY_RUN = os.getenv("DRY_RUN", "true").lower() != "false"
MODE = os.getenv("MODE", "normal")

BASE = "https://demo-api-capital.backend-capital.com"   # DEMO server

API_KEY = os.environ["CAP_API_KEY"]
EMAIL = os.environ["CAP_EMAIL"]
PASSWORD = os.environ["CAP_PASSWORD"]

session_headers = {}


def notify(msg):
    print(msg, flush=True)
    tg_token, chat = os.getenv("TG_TOKEN"), os.getenv("TG_CHAT_ID")
    if tg_token and chat:
        try:
            requests.post(
                f"https://api.telegram.org/bot{tg_token}/sendMessage",
                data={"chat_id": chat, "text": msg},
                timeout=10,
            )
        except requests.RequestException:
            pass


def login():
    r = requests.post(
        f"{BASE}/api/v1/session",
        headers={"X-CAP-API-KEY": API_KEY},
        json={"identifier": EMAIL, "password": PASSWORD,
              "encryptedPassword": False},
        timeout=15,
    )
    r.raise_for_status()
    session_headers.update({
        "X-CAP-API-KEY": API_KEY,
        "CST": r.headers["CST"],
        "X-SECURITY-TOKEN": r.headers["X-SECURITY-TOKEN"],
    })


def api(method, path, **kw):
    r = requests.request(method, BASE + path, headers=session_headers,
                         timeout=15, **kw)
    r.raise_for_status()
    return r.json()


# ---------------- market data & indicators ----------------
def get_candles(resolution, count=150):
    data = api("GET", f"/api/v1/prices/{EPIC}",
               params={"resolution": resolution, "max": count})
    out = []
    for c in data["prices"][:-1]:            # drop the still-open candle
        def mid(k, c=c):
            return (c[k]["bid"] + c[k]["ask"]) / 2
        out.append({
            "t": c.get("snapshotTimeUTC") or c.get("snapshotTime"),
            "o": mid("openPrice"),
            "c": mid("closePrice"),
            "h": mid("highPrice"),
            "l": mid("lowPrice"),
            "spread": c["closePrice"]["ask"] - c["closePrice"]["bid"],
        })
    return out


def ema(values, n):
    k = 2 / (n + 1)
    e = sum(values[:n]) / n
    for v in values[n:]:
        e = v * k + e * (1 - k)
    return e


def rsi_last(closes, n):
    gains, losses = [], []
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        gains.append(max(d, 0))
        losses.append(max(-d, 0))
    ag, al = sum(gains[:n]) / n, sum(losses[:n]) / n
    for i in range(n, len(gains)):
        ag = (ag * (n - 1) + gains[i]) / n
        al = (al * (n - 1) + losses[i]) / n
    return 100.0 if al == 0 else 100 - 100 / (1 + ag / al)


def atr(candles, n):
    trs = []
    for i in range(1, len(candles)):
        h, l, pc = candles[i]["h"], candles[i]["l"], candles[i - 1]["c"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sum(trs[-n:]) / n


def entry_signal(c15):
    closes = [x["c"] for x in c15]
    last = c15[-1]
    e20, e50 = ema(closes, EMA_FAST), ema(closes, EMA_SLOW)
    r = rsi_last(closes, RSI_LEN)
    bullish = last["c"] > last["o"]
    if last["c"] > e20 > e50 and bullish and BUY_RSI[0] <= r <= BUY_RSI[1]:
        return "BUY"
    if last["c"] < e20 < e50 and (not bullish) \
            and SELL_RSI[0] <= r <= SELL_RSI[1]:
        return "SELL"
    return None


def candle_is_fresh(t, minutes):
    try:
        opened = datetime.fromisoformat(t).replace(tzinfo=timezone.utc)
    except Exception:
        return True
    closed = opened + timedelta(minutes=minutes)
    age = datetime.now(timezone.utc) - closed
    return age <= timedelta(minutes=ENTRY_WINDOW_MIN)


# ---------------- orders ----------------
def order_body(direction, atr_value):
    return {
        "epic": EPIC,
        "direction": direction,
        "size": SIZE,
        "stopDistance": round(SL_ATR * atr_value, 2),
        "profitDistance": round(TP_ATR * atr_value, 2),
    }


def open_positions():
    return [p for p in api("GET", "/api/v1/positions").get("positions", [])
            if p["market"]["epic"] == EPIC]


def close_position(deal_id):
    api("DELETE", f"/api/v1/positions/{deal_id}")


def held_minutes(pos):
    try:
        created = datetime.fromisoformat(pos["createdDateUTC"]) \
            .replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - created).total_seconds() / 60
    except Exception:
        return 0


def manage_exits(positions):
    c5 = get_candles(RES_EXIT)
    r5 = rsi_last([x["c"] for x in c5], RSI_LEN)
    for p in positions:
        pos = p["position"]
        d = pos["direction"]
        reason = None
        if d == "BUY" and r5 >= PEAK_RSI_HIGH:
            reason = f"peak reached (M5 RSI {r5:.0f})"
        elif d == "SELL" and r5 <= PEAK_RSI_LOW:
            reason = f"peak reached (M5 RSI {r5:.0f})"
        elif held_minutes(pos) >= MAX_HOLD_MIN:
            reason = f"time limit ({MAX_HOLD_MIN} min)"
        if reason:
            close_position(pos["dealId"])
            notify(f"Closed {d} {EPIC}: {reason}")


def close_all():
    n = 0
    for p in open_positions():
        close_position(p["position"]["dealId"])
        n += 1
    if n:
        notify(f"Closed {n} position(s) (end of session).")


def find_position_id(ref, conf):
    ids = [d.get("dealId") for d in conf.get("affectedDeals", [])]
    if conf.get("dealId"):
        ids.append(conf["dealId"])
    positions = open_positions()
    for p in positions:
        if p["position"].get("dealId") in ids:
            return p["position"]["dealId"]
    for p in positions:
        if p["position"].get("dealReference") == ref:
            return p["position"]["dealId"]
    return None


def in_session(now):
    return now.weekday() < 5 and SESSION_START <= now.hour < SESSION_END


# ---------------- modes ----------------
def heartbeat(c15):
    closes = [x["c"] for x in c15]
    e20, e50 = ema(closes, EMA_FAST), ema(closes, EMA_SLOW)
    trend = "up" if closes[-1] > e20 > e50 else \
        "down" if closes[-1] < e20 < e50 else "mixed"
    notify(f"Bot alive | {EPIC} {closes[-1]:.2f} | M15 trend {trend} | "
           f"RSI {rsi_last(closes, RSI_LEN):.0f} | "
           f"ATR {atr(c15, ATR_LEN):.2f} | "
           f"session={in_session(datetime.now(timezone.utc))} | "
           f"dry_run={DRY_RUN}")


def test_trade(c15):
    assert "demo-api" in BASE, "test_trade is only allowed on the DEMO server"
    a = atr(c15, ATR_LEN)
    ref = api("POST", "/api/v1/positions",
              json=order_body("BUY", a))["dealReference"]
    time.sleep(2)
    conf = api("GET", f"/api/v1/confirms/{ref}")
    if conf.get("dealStatus") != "ACCEPTED":
        notify(f"Test trade rejected: {conf.get('reason')}")
        return
    pos_id = find_position_id(ref, conf)
    if not pos_id:
        notify("Test trade opened but the position id was not found. "
               "Check the DEMO account and close it by hand.")
        return
    time.sleep(2)
    close_position(pos_id)
    notify(f"Test trade OK (demo): opened with SL+TP and closed {SIZE} {EPIC}.")


def main():
    login()
    c15 = get_candles(RES_ENTRY)
    if len(c15) < EMA_SLOW + 20:
        print("Not enough candles.")
        return

    if MODE == "test_trade":
        test_trade(c15)
        return
    if MODE == "heartbeat":
        heartbeat(c15)
        return

    now = datetime.now(timezone.utc)
    if not in_session(now):
        if not DRY_RUN:
            close_all()                      # stay flat outside the session
        print("Outside session.")
        return

    positions = open_positions()
    if positions:                            # manage the open trade first
        if not DRY_RUN:
            manage_exits(positions)
        else:
            print("Position open (dry run: exits not managed).")
        return

    sig = entry_signal(c15)
    if not sig:
        print("No entry.")
        return
    if not candle_is_fresh(c15[-1]["t"], ENTRY_MIN):
        print("Candle is not fresh, skipping.")
        return
    spread = c15[-1]["spread"]
    if spread > MAX_SPREAD:
        print(f"Spread too wide ({spread:.2f}), skipping.")
        return

    a = atr(c15, ATR_LEN)
    price = c15[-1]["c"]
    notify(f"Signal {sig} {EPIC} @ {price:.2f} | SL {SL_ATR * a:.2f} "
           f"TP {TP_ATR * a:.2f} | spread {spread:.2f} (dry_run={DRY_RUN})")
    if DRY_RUN:
        return
    api("POST", "/api/v1/positions", json=order_body(sig, a))
    notify("Order placed (demo) with SL and TP.")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        notify(f"Error: {e}")
        sys.exit(1)
