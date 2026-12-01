"""
Gold M15 day-trader bot, ONE-SHOT version for GitHub Actions (v7).
Run every 5 min.

ENTRY (checked right after each M15 candle closes):
  BUY  : close > EMA20 > EMA50, bullish candle, RSI(14) in 45..68
  SELL : close < EMA20 < EMA50, bearish candle, RSI(14) in 32..55
  + H1 TREND FILTER : BUY only if H1 is up, SELL only if H1 is down
  + TIME FILTER     : 07:00-19:00 UTC, Mon-Fri, no entry 13:15-13:45 UTC
                      (US news window)
  + SPREAD FILTER, ONE position at a time
RISK:
  - position size computed from RISK_PCT % of balance and the ATR stop
  - no new trade after the daily loss reaches MAX_DAILY_LOSS_PCT %
EXIT (checked every 5-minute run while a position is open):
  - "peak"  : BUY closes when M5 RSI >= 70, SELL when M5 RSI <= 30
  - time    : closes after MAX_HOLD_MIN minutes
  - ATR stop loss / take profit are set on every order
  - everything is closed after 20:00 UTC
MODE (env var): normal (default) | heartbeat | test_trade | backtest
Keys come from GitHub Secrets. DEMO server only.
Educational code, no profit guarantee.
"""
import os
import re
import sys
import time
from datetime import datetime, timezone, timedelta
import requests

EPIC = "GOLD"
RES_ENTRY, ENTRY_MIN = "MINUTE_15", 15
RES_EXIT = "MINUTE_5"
RES_TREND = "HOUR"
EMA_FAST, EMA_SLOW, RSI_LEN, ATR_LEN = 20, 50, 14, 14
BUY_RSI = (45, 68)
SELL_RSI = (32, 55)
PEAK_RSI_HIGH, PEAK_RSI_LOW = 70, 30
SL_ATR, TP_ATR = 1.0, 1.5
MAX_HOLD_MIN = int(os.getenv("MAX_HOLD_MIN", "30"))
# GitHub Actions cron is often late, so the window is wider than 7 min
ENTRY_WINDOW_MIN = int(os.getenv("ENTRY_WINDOW_MIN", "10"))
MAX_SPREAD = float(os.getenv("MAX_SPREAD", "1.0"))
SESSION_START, SESSION_END = 7, 20          # UTC, positions closed at END
ENTRY_END_HOUR = 19                         # no new entries after 19:00 UTC
NEWS_BLOCK = (13 * 60 + 15, 13 * 60 + 45)   # minutes of day, UTC
SIZE = float(os.getenv("SIZE", "0.1"))      # fallback / test size
RISK_PCT = float(os.getenv("RISK_PCT", "0.5"))
MAX_SIZE = float(os.getenv("MAX_SIZE", "1.0"))
MAX_DAILY_LOSS_PCT = float(os.getenv("MAX_DAILY_LOSS_PCT", "2.0"))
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
def parse_t(t):
    return datetime.fromisoformat(t[:19]).replace(tzinfo=timezone.utc)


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


def h1_trend(c1h):
    closes = [x["c"] for x in c1h]
    e20, e50 = ema(closes, EMA_FAST), ema(closes, EMA_SLOW)
    if e20 > e50 and closes[-1] > e50:
        return "UP"
    if e20 < e50 and closes[-1] < e50:
        return "DOWN"
    return "FLAT"


def trend_ok(sig, trend):
    return (sig == "BUY" and trend == "UP") or \
           (sig == "SELL" and trend == "DOWN")


def candle_is_fresh(t, minutes):
    try:
        closed = parse_t(t) + timedelta(minutes=minutes)
    except Exception:
        return True
    return datetime.now(timezone.utc) - closed <= \
        timedelta(minutes=ENTRY_WINDOW_MIN)


# ---------------- time filters ----------------
def in_session(now):
    return now.weekday() < 5 and SESSION_START <= now.hour < SESSION_END


def can_enter_time(now):
    """Session hours, no late entries, no US-news window."""
    if now.weekday() >= 5 or not (SESSION_START <= now.hour < ENTRY_END_HOUR):
        return False
    m = now.hour * 60 + now.minute
    return not (NEWS_BLOCK[0] <= m < NEWS_BLOCK[1])


# ---------------- account & risk ----------------
def get_balance():
    try:
        accs = api("GET", "/api/v1/accounts")["accounts"]
        acc = next((a for a in accs if a.get("preferred")), accs[0])
        return float(acc["balance"]["balance"])
    except Exception as e:
        print(f"Balance unavailable: {e}")
        return None


def today_pnl():
    """Closed P/L of today (UTC). Best effort: returns None if unavailable."""
    now = datetime.now(timezone.utc)
    try:
        data = api("GET", "/api/v1/history/transactions", params={
            "from": now.strftime("%Y-%m-%dT00:00:00"),
            "to": now.strftime("%Y-%m-%dT%H:%M:%S"),
            "type": "TRADE",
        })
        total = 0.0
        for t in data.get("transactions", []):
            raw = t.get("profitAndLoss") or t.get("size") or "0"
            try:
                total += float(re.sub(r"[^0-9.\-]", "", str(raw)))
            except ValueError:
                pass
        return total
    except Exception as e:
        print(f"Daily P/L unavailable: {e}")
        return None


def calc_size(atr_value, balance):
    if not balance:
        return SIZE
    risk_money = balance * RISK_PCT / 100
    stop = SL_ATR * atr_value
    if stop <= 0:
        return SIZE
    return max(0.01, min(MAX_SIZE, round(risk_money / stop, 2)))


# ---------------- orders ----------------
def order_body(direction, atr_value, size=None):
    return {
        "epic": EPIC,
        "direction": direction,
        "size": size if size else SIZE,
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
        created = datetime.fromisoformat(pos["createdDateUTC"][:19]) \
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
            notify(f"Closed {d} {EPIC}: {reason} | P/L {pos.get('upl')}")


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


# ---------------- modes ----------------
def heartbeat(c15):
    closes = [x["c"] for x in c15]
    e20, e50 = ema(closes, EMA_FAST), ema(closes, EMA_SLOW)
    m15 = "up" if closes[-1] > e20 > e50 else \
        "down" if closes[-1] < e20 < e50 else "mixed"
    try:
        h1 = h1_trend(get_candles(RES_TREND))
    except Exception:
        h1 = "?"
    bal, pnl = get_balance(), today_pnl()
    notify(f"Bot alive | {EPIC} {closes[-1]:.2f} | M15 {m15} | H1 {h1} | "
           f"RSI {rsi_last(closes, RSI_LEN):.0f} | "
           f"ATR {atr(c15, ATR_LEN):.2f} | balance {bal} | "
           f"today P/L {pnl} | "
           f"can_enter={can_enter_time(datetime.now(timezone.utc))} | "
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


def backtest():
    """Replay the strategy on the last ~1000 M15 candles (approximate)."""
    c15 = get_candles(RES_ENTRY, 1000)
    c1h = get_candles(RES_TREND, 1000)
    trend_at = {}
    for i in range(EMA_SLOW + 5, len(c1h)):
        trend_at[parse_t(c1h[i]["t"])] = h1_trend(c1h[max(0, i - 149):i + 1])

    hold_c = max(1, MAX_HOLD_MIN // ENTRY_MIN)
    results, i = [], EMA_SLOW + 20
    while i < len(c15) - 1:
        close_t = parse_t(c15[i]["t"]) + timedelta(minutes=ENTRY_MIN)
        w = c15[max(0, i - 148):i + 1]
        sig = entry_signal(w) if can_enter_time(close_t) else None
        if sig:
            boundary = close_t.replace(minute=0, second=0, microsecond=0)
            tr = trend_at.get(boundary - timedelta(hours=1))
            if not (tr and trend_ok(sig, tr)):
                sig = None
        if not sig:
            i += 1
            continue
        a = atr(w, ATR_LEN)
        entry, sl, tp = c15[i]["c"], SL_ATR * a, TP_ATR * a
        d = 1 if sig == "BUY" else -1
        pnl, end = None, min(i + hold_c, len(c15) - 1)
        for j in range(i + 1, end + 1):
            cj = c15[j]
            hit_sl = cj["l"] <= entry - sl if d == 1 else cj["h"] >= entry + sl
            hit_tp = cj["h"] >= entry + tp if d == 1 else cj["l"] <= entry - tp
            if hit_sl:                      # SL first when both are hit
                pnl, end = -sl, j
                break
            if hit_tp:
                pnl, end = tp, j
                break
        if pnl is None:
            pnl = d * (c15[end]["c"] - entry)
        pnl -= c15[i]["spread"]
        results.append(pnl / sl)            # in R (1R = stop distance)
        i = end + 1

    if not results:
        notify("Backtest: no trades in the period.")
        return
    wins = [r for r in results if r > 0]
    gross_loss = abs(sum(r for r in results if r < 0))
    streak = worst = 0
    for r in results:
        streak = streak + 1 if r <= 0 else 0
        worst = max(worst, streak)
    pf = (sum(wins) / gross_loss) if gross_loss else float("inf")
    notify(f"Backtest {EPIC} M15 ({c15[0]['t'][:10]} -> {c15[-1]['t'][:10]})\n"
           f"Trades: {len(results)} | Win rate: {100 * len(wins) / len(results):.0f}%\n"
           f"Total: {sum(results):+.1f}R | Avg: {sum(results) / len(results):+.2f}R\n"
           f"Profit factor: {pf:.2f} | Max losing streak: {worst}\n"
           f"(approximate: M15 candles only, spread included)")


def main():
    login()
    if MODE == "backtest":
        backtest()
        return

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

    if not can_enter_time(now):
        print("No entries now (late session or news window).")
        return

    sig = entry_signal(c15)
    if not sig:
        print("No entry.")
        return
    if not candle_is_fresh(c15[-1]["t"], ENTRY_MIN):
        print("Candle is not fresh, skipping.")
        return

    trend = h1_trend(get_candles(RES_TREND))
    if not trend_ok(sig, trend):
        print(f"Signal {sig} rejected: H1 trend is {trend}.")
        return

    spread = c15[-1]["spread"]
    if spread > MAX_SPREAD:
        print(f"Spread too wide ({spread:.2f}), skipping.")
        return

    balance, pnl = get_balance(), today_pnl()
    if balance and pnl is not None and \
            pnl <= -balance * MAX_DAILY_LOSS_PCT / 100:
        notify(f"Daily loss limit reached ({pnl:.2f}). No new trades today.")
        return

    a = atr(c15, ATR_LEN)
    size = calc_size(a, balance)
    price = c15[-1]["c"]
    notify(f"Signal {sig} {EPIC} @ {price:.2f} | H1 {trend} | size {size} | "
           f"SL {SL_ATR * a:.2f} TP {TP_ATR * a:.2f} | "
           f"spread {spread:.2f} (dry_run={DRY_RUN})")
    if DRY_RUN:
        return
    api("POST", "/api/v1/positions", json=order_body(sig, a, size))
    notify("Order placed (demo) with SL and TP.")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        notify(f"Error: {e}")
        sys.exit(1)
