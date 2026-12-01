"""
Gold FAST INTRADAY bot (scalping-style), ONE-SHOT version for GitHub Actions.

Idea (M5 candles):
  - Trend filter : price above EMA50 -> only BUY, below -> only SELL
  - Entry        : RSI(14) pullback that turns back (crosses 40 up / 60 down)
  - Exits        : ATR-based stop loss and take profit, set on every order
  - Session      : Mon-Fri 07:00-20:00 UTC only; everything is closed after 20:00
  - Safety       : one position at a time, spread filter, DEMO server only

MODE (env var): normal (default) | heartbeat | test_trade
Keys come from GitHub Secrets. Educational code, no profit guarantee.
"""
import os
import sys
import time
from datetime import datetime, timezone, timedelta
import requests

EPIC = "GOLD"                  # verify with GET /api/v1/markets?searchTerm=gold
RESOLUTION = "MINUTE_5"
CANDLE_MIN = 5
EMA_LEN, RSI_LEN, ATR_LEN = 50, 14, 14
RSI_BUY_LEVEL, RSI_SELL_LEVEL = 40, 60
SL_ATR, TP_ATR = 1.0, 1.5      # stop / target as multiples of ATR
MAX_SPREAD = float(os.getenv("MAX_SPREAD", "1.0"))   # price units
SESSION_START, SESSION_END = 7, 20                   # UTC hours
SIZE = float(os.getenv("SIZE", "0.1"))
DRY_RUN = os.getenv("DRY_RUN", "true").lower() != "false"
MODE = os.getenv("MODE", "normal")

BASE = "https://demo-api-capital.backend-capital.com"   # DEMO server
PRICES_PATH = f"/api/v1/prices/{EPIC}"                  # check in the docs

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
def get_candles():
    data = api("GET", PRICES_PATH,
               params={"resolution": RESOLUTION, "max": 150})
    out = []
    for c in data["prices"][:-1]:            # drop the still-open candle
        def mid(k, c=c):
            return (c[k]["bid"] + c[k]["ask"]) / 2
        out.append({
            "t": c.get("snapshotTimeUTC") or c.get("snapshotTime"),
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


def rsi_series(closes, n):
    gains, losses = [], []
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        gains.append(max(d, 0))
        losses.append(max(-d, 0))

    def val(ag, al):
        return 100.0 if al == 0 else 100 - 100 / (1 + ag / al)

    ag, al = sum(gains[:n]) / n, sum(losses[:n]) / n
    out = [val(ag, al)]
    for i in range(n, len(gains)):
        ag = (ag * (n - 1) + gains[i]) / n
        al = (al * (n - 1) + losses[i]) / n
        out.append(val(ag, al))
    return out


def atr(candles, n):
    trs = []
    for i in range(1, len(candles)):
        h, l, pc = candles[i]["h"], candles[i]["l"], candles[i - 1]["c"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sum(trs[-n:]) / n


def signal(candles):
    closes = [c["c"] for c in candles]
    trend_up = closes[-1] > ema(closes, EMA_LEN)
    r = rsi_series(closes, RSI_LEN)
    prev, now = r[-2], r[-1]
    if trend_up and prev < RSI_BUY_LEVEL <= now:
        return "BUY"
    if (not trend_up) and prev > RSI_SELL_LEVEL >= now:
        return "SELL"
    return None


def candle_is_fresh(t):
    """Only act if the last completed candle closed a moment ago."""
    try:
        opened = datetime.fromisoformat(t).replace(tzinfo=timezone.utc)
    except Exception:
        return True
    closed = opened + timedelta(minutes=CANDLE_MIN)
    age = datetime.now(timezone.utc) - closed
    return age <= timedelta(minutes=CANDLE_MIN + 1)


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


def close_all():
    n = 0
    for p in open_positions():
        api("DELETE", f"/api/v1/positions/{p['position']['dealId']}")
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
def heartbeat(candles):
    closes = [c["c"] for c in candles]
    e = ema(closes, EMA_LEN)
    r = rsi_series(closes, RSI_LEN)[-1]
    a = atr(candles, ATR_LEN)
    trend = "up" if closes[-1] > e else "down"
    notify(f"Bot alive | {EPIC} {closes[-1]:.2f} | trend {trend} "
           f"(EMA{EMA_LEN} {e:.2f}) | RSI {r:.0f} | ATR {a:.2f} | "
           f"session={in_session(datetime.now(timezone.utc))} | "
           f"dry_run={DRY_RUN}")


def test_trade(candles):
    assert "demo-api" in BASE, "test_trade is only allowed on the DEMO server"
    a = atr(candles, ATR_LEN)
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
    api("DELETE", f"/api/v1/positions/{pos_id}")
    notify(f"Test trade OK (demo): opened with SL+TP and closed {SIZE} {EPIC}.")


def main():
    login()
    candles = get_candles()
    if len(candles) < EMA_LEN + 10:
        print("Not enough candles.")
        return

    if MODE == "test_trade":
        test_trade(candles)
        return
    if MODE == "heartbeat":
        heartbeat(candles)
        return

    now = datetime.now(timezone.utc)
    if not in_session(now):
        if not DRY_RUN:
            close_all()                      # stay flat outside the session
        print("Outside session.")
        return

    sig = signal(candles)
    if not sig:
        print("No signal.")
        return
    if not candle_is_fresh(candles[-1]["t"]):
        print("Signal is stale (run was late), skipping.")
        return
    spread = candles[-1]["spread"]
    if spread > MAX_SPREAD:
        print(f"Spread too wide ({spread:.2f}), skipping.")
        return

    price = candles[-1]["c"]
    a = atr(candles, ATR_LEN)
    notify(f"Signal {sig} {EPIC} @ {price:.2f} | SL {SL_ATR * a:.2f} "
           f"TP {TP_ATR * a:.2f} | spread {spread:.2f} (dry_run={DRY_RUN})")
    if DRY_RUN:
        return

    if open_positions():
        print("A position is already open, skipping.")
        return
    api("POST", "/api/v1/positions", json=order_body(sig, a))
    notify("Order placed (demo) with SL and TP.")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        notify(f"Error: {e}")
        sys.exit(1)
