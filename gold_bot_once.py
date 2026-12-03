"""
Gold M15 day-trader bot, ONE-SHOT version for GitHub Actions (v10).
Run every 5 min.

ENTRY (checked right after each M15 candle closes):
  BUY  : close > EMA20 > EMA50, bullish candle, RSI(14) in 45..68
  SELL : close < EMA20 < EMA50, bearish candle, RSI(14) in 32..55
  + H1 trend filter (BUY only if H1 up, SELL only if H1 down)
  + time filter 07:00-19:00 UTC Mon-Fri, fixed news window 13:15-13:45 UTC
  + NEWS FILTER: no entry within NEWS_BEFORE/AFTER minutes of a
    high-impact USD event (free economic calendar)
  + spread filter, one position at a time
NEW IN v10 (each one can be switched off with USE_xxx = false):
  + USE_ADX      : M15 ADX(14) >= ADX_MIN (trade trends, skip chop)
  + USE_REGIME   : ATR must be 0.7x..2.0x its 100-candle average
                   (skip dead markets and news spikes)
  + USE_PULLBACK : price must have touched the EMA20 zone in the last
                   PULLBACK_BARS candles (buy dips / sell rallies,
                   do not chase extended moves)
  + USE_BE       : stop moves to breakeven (+0.1R) after +1R profit
  + DAILY LIMITS : max MAX_TRADES_DAY trades and MAX_LOSS_STREAK losses
                   in a row per day (plus the daily % loss limit)
RISK: size from RISK_PCT % of balance and ATR stop; daily loss limit.
EXIT: M5 RSI peak, time limit, ATR stop/take profit, flat after 20:00 UTC.
EXTRAS:
  - trades_log.csv : OPEN / CLOSE / SCAN_ALERT / DAY_SUMMARY events
  - MODE=report    : daily report of today's closed trades (20:05 UTC)
  - SCANNER        : watches SCAN_EPICS, sends ALERTS only (never trades)
  - MODE=scan      : market snapshot of GOLD + scanned instruments
  - MODE=backtest  : replays ~4000 M15 candles and COMPARES 7 variants
                     (base, +ADX, +Pullback, +Regime, +BE, ALL)
MODE (env var): normal | heartbeat | test_trade | backtest | report | scan
Keys come from GitHub Secrets. DEMO server only.
Educational code, no profit guarantee.
"""
import csv
import os
import re
import sys
import time
from datetime import datetime, timezone, timedelta
import requests


def env_bool(name, default="true"):
    return os.getenv(name, default).lower() != "false"


EPIC = "GOLD"
SCAN_EPICS = [s.strip() for s in os.getenv(
    "SCAN_EPICS", "SILVER,OIL_CRUDE,EURUSD,US500,BTCUSD").split(",")
    if s.strip() and s.strip() != EPIC]
RES_ENTRY, ENTRY_MIN = "MINUTE_15", 15
RES_EXIT = "MINUTE_5"
RES_TREND = "HOUR"
EMA_FAST, EMA_SLOW, RSI_LEN, ATR_LEN = 20, 50, 14, 14
BUY_RSI = (45, 68)
SELL_RSI = (32, 55)
PEAK_RSI_HIGH, PEAK_RSI_LOW = 70, 30
SL_ATR, TP_ATR = 1.0, 1.5
MAX_HOLD_MIN = int(os.getenv("MAX_HOLD_MIN", "60"))
ENTRY_WINDOW_MIN = int(os.getenv("ENTRY_WINDOW_MIN", "10"))
MAX_SPREAD = float(os.getenv("MAX_SPREAD", "1.0"))
SESSION_START, SESSION_END = 7, 20
ENTRY_END_HOUR = 19
NEWS_BLOCK = (13 * 60 + 15, 13 * 60 + 45)   # fixed fallback window (UTC)
NEWS_BEFORE_MIN = int(os.getenv("NEWS_BEFORE_MIN", "30"))
NEWS_AFTER_MIN = int(os.getenv("NEWS_AFTER_MIN", "30"))
CAL_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
SIZE = float(os.getenv("SIZE", "0.1"))
RISK_PCT = float(os.getenv("RISK_PCT", "0.5"))
MAX_SIZE = float(os.getenv("MAX_SIZE", "1.0"))
MAX_DAILY_LOSS_PCT = float(os.getenv("MAX_DAILY_LOSS_PCT", "2.0"))
DRY_RUN = os.getenv("DRY_RUN", "true").lower() != "false"
MODE = os.getenv("MODE", "normal")
LOG_FILE = "trades_log.csv"

# ---- v10 filters (change "true" to "false" to switch one off) ----
USE_ADX = env_bool("USE_ADX", "true")
USE_REGIME = env_bool("USE_REGIME", "true")
USE_PULLBACK = env_bool("USE_PULLBACK", "true")
USE_BE = env_bool("USE_BE", "true")
ADX_MIN = float(os.getenv("ADX_MIN", "20"))
ATR_MIN_RATIO = float(os.getenv("ATR_MIN_RATIO", "0.7"))
ATR_MAX_RATIO = float(os.getenv("ATR_MAX_RATIO", "2.0"))
PULLBACK_ATR = float(os.getenv("PULLBACK_ATR", "0.3"))
PULLBACK_BARS = int(os.getenv("PULLBACK_BARS", "4"))
BE_TRIGGER_R = float(os.getenv("BE_TRIGGER_R", "1.0"))
BE_LOCK_R = float(os.getenv("BE_LOCK_R", "0.1"))
MAX_TRADES_DAY = int(os.getenv("MAX_TRADES_DAY", "4"))
MAX_LOSS_STREAK = int(os.getenv("MAX_LOSS_STREAK", "2"))
BT_CANDLES = int(os.getenv("BT_CANDLES", "4000"))

LIVE_CFG = {"adx": USE_ADX, "regime": USE_REGIME, "pullback": USE_PULLBACK,
            "be": USE_BE, "hold": MAX_HOLD_MIN}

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


# ---------------- trade log (CSV committed by the workflow) ----------------
def log_row(event, direction="", price="", size="", detail=""):
    try:
        new = not os.path.exists(LOG_FILE)
        with open(LOG_FILE, "a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["time_utc", "event", "direction", "price",
                            "size", "detail"])
            w.writerow([datetime.now(timezone.utc).strftime(
                "%Y-%m-%d %H:%M:%S"), event, direction, price, size, detail])
    except OSError as e:
        print(f"Log write failed: {e}")


def already_logged(key):
    try:
        with open(LOG_FILE, encoding="utf-8") as f:
            return key in f.read()
    except OSError:
        return False


# ---------------- market data & indicators ----------------
def parse_t(t):
    return datetime.fromisoformat(t[:19]).replace(tzinfo=timezone.utc)


def _conv(c):
    def mid(k):
        return (c[k]["bid"] + c[k]["ask"]) / 2
    return {
        "t": c.get("snapshotTimeUTC") or c.get("snapshotTime"),
        "o": mid("openPrice"),
        "c": mid("closePrice"),
        "h": mid("highPrice"),
        "l": mid("lowPrice"),
        "spread": c["closePrice"]["ask"] - c["closePrice"]["bid"],
    }


def get_candles(resolution, count=150, epic=None):
    data = api("GET", f"/api/v1/prices/{epic or EPIC}",
               params={"resolution": resolution, "max": count})
    return [_conv(c) for c in data["prices"][:-1]]   # drop the open candle


def get_history(resolution, total, epic=None):
    """Up to `total` closed candles, paging backwards 1000 at a time."""
    chunks, seen, got, to = [], set(), 0, None
    for _ in range(8):
        params = {"resolution": resolution, "max": 1000}
        if to:
            params["to"] = to
        data = api("GET", f"/api/v1/prices/{epic or EPIC}", params=params)
        rows = [_conv(c) for c in data["prices"]]
        if to is None:
            rows = rows[:-1]                   # drop the open candle
        rows = [r for r in rows if r["t"] not in seen]
        if not rows:
            break
        seen.update(r["t"] for r in rows)
        chunks.append(rows)
        got += len(rows)
        if got >= total:
            break
        to = rows[0]["t"][:19]
    out = [r for ch in reversed(chunks) for r in ch]
    return out[-total:]


def ema(values, n):
    k = 2 / (n + 1)
    e = sum(values[:n]) / n
    for v in values[n:]:
        e = v * k + e * (1 - k)
    return e


def ema_series(values, n):
    k = 2 / (n + 1)
    e = sum(values[:n]) / n
    out = [None] * (n - 1) + [e]
    for v in values[n:]:
        e = v * k + e * (1 - k)
        out.append(e)
    return out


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
    t = trs[-n:]
    return sum(t) / len(t)


def _dx(tr_s, p_s, m_s):
    if tr_s == 0:
        return 0.0
    pdi, mdi = 100 * p_s / tr_s, 100 * m_s / tr_s
    s = pdi + mdi
    return 0.0 if s == 0 else 100 * abs(pdi - mdi) / s


def adx_last(candles, n=14):
    """Wilder ADX of the last candle, or None if not enough data."""
    if len(candles) < 2 * n + 2:
        return None
    trs, pdm, mdm = [], [], []
    for i in range(1, len(candles)):
        h, l = candles[i]["h"], candles[i]["l"]
        ph, pl, pc = candles[i - 1]["h"], candles[i - 1]["l"], \
            candles[i - 1]["c"]
        up, dn = h - ph, pl - l
        pdm.append(up if (up > dn and up > 0) else 0.0)
        mdm.append(dn if (dn > up and dn > 0) else 0.0)
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    tr_s, p_s, m_s = sum(trs[:n]), sum(pdm[:n]), sum(mdm[:n])
    dxs = [_dx(tr_s, p_s, m_s)]
    for i in range(n, len(trs)):
        tr_s = tr_s - tr_s / n + trs[i]
        p_s = p_s - p_s / n + pdm[i]
        m_s = m_s - m_s / n + mdm[i]
        dxs.append(_dx(tr_s, p_s, m_s))
    if len(dxs) < n:
        return None
    adx = sum(dxs[:n]) / n
    for v in dxs[n:]:
        adx = (adx * (n - 1) + v) / n
    return adx


def regime_ok(c15):
    """ATR not dead and not exploding versus its recent average."""
    long_atr = atr(c15, 100)
    if long_atr <= 0:
        return False
    ratio = atr(c15, ATR_LEN) / long_atr
    return ATR_MIN_RATIO <= ratio <= ATR_MAX_RATIO


def pullback_ok(c15, e20s, sig):
    """Price touched the EMA20 zone within the last PULLBACK_BARS candles."""
    tol = PULLBACK_ATR * atr(c15, ATR_LEN)
    for k in range(1, PULLBACK_BARS + 1):
        e = e20s[-k]
        if e is None:
            continue
        if sig == "BUY" and c15[-k]["l"] <= e + tol:
            return True
        if sig == "SELL" and c15[-k]["h"] >= e - tol:
            return True
    return False


def entry_signal(c15, cfg=None):
    cfg = cfg or LIVE_CFG
    closes = [x["c"] for x in c15]
    last = c15[-1]
    e20s = ema_series(closes, EMA_FAST)
    e20, e50 = e20s[-1], ema(closes, EMA_SLOW)
    r = rsi_last(closes, RSI_LEN)
    bullish = last["c"] > last["o"]
    sig = None
    if last["c"] > e20 > e50 and bullish and BUY_RSI[0] <= r <= BUY_RSI[1]:
        sig = "BUY"
    elif last["c"] < e20 < e50 and (not bullish) \
            and SELL_RSI[0] <= r <= SELL_RSI[1]:
        sig = "SELL"
    if not sig:
        return None
    if cfg["adx"]:
        ax = adx_last(c15)
        if ax is None or ax < ADX_MIN:
            return None
    if cfg["regime"] and not regime_ok(c15):
        return None
    if cfg["pullback"] and not pullback_ok(c15, e20s, sig):
        return None
    return sig


def m15_state(closes):
    e20, e50 = ema(closes, EMA_FAST), ema(closes, EMA_SLOW)
    return "up" if closes[-1] > e20 > e50 else \
        "down" if closes[-1] < e20 < e50 else "mixed"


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
    if now.weekday() >= 5 or not (SESSION_START <= now.hour < ENTRY_END_HOUR):
        return False
    m = now.hour * 60 + now.minute
    return not (NEWS_BLOCK[0] <= m < NEWS_BLOCK[1])


# ---------------- economic calendar / news filter ----------------
def fetch_calendar():
    """High-impact USD events of this week, as (utc_time, title, fc, prev)."""
    r = requests.get(CAL_URL, timeout=10,
                     headers={"User-Agent": "Mozilla/5.0"})
    r.raise_for_status()
    events = []
    for e in r.json():
        if e.get("country") != "USD" or e.get("impact") != "High":
            continue
        try:
            t = datetime.fromisoformat(e["date"]).astimezone(timezone.utc)
        except Exception:
            continue
        events.append((t, e.get("title", "?"), e.get("forecast", ""),
                       e.get("previous", "")))
    return sorted(events)


def news_block(now):
    """'' = clear, text = blocked by that event, None = calendar unavailable."""
    try:
        events = fetch_calendar()
    except Exception as e:
        print(f"Calendar unavailable: {e}")
        return None
    for t, title, _, _ in events:
        if t - timedelta(minutes=NEWS_BEFORE_MIN) <= now \
                <= t + timedelta(minutes=NEWS_AFTER_MIN):
            return f"{title} at {t:%H:%M} UTC"
    return ""


def todays_events_text(now):
    try:
        events = [e for e in fetch_calendar() if e[0].date() == now.date()]
    except Exception:
        return "Calendar: unavailable"
    if not events:
        return "Calendar: no high-impact USD data today"
    lines = [f"{t:%H:%M} {title} (f {fc or '-'} / p {pv or '-'})"
             for t, title, fc, pv in events]
    return "High-impact USD today (UTC):\n" + "\n".join(lines)


# ---------------- account & risk ----------------
def get_balance():
    try:
        accs = api("GET", "/api/v1/accounts")["accounts"]
        acc = next((a for a in accs if a.get("preferred")), accs[0])
        return float(acc["balance"]["balance"])
    except Exception as e:
        print(f"Balance unavailable: {e}")
        return None


def today_trades():
    """Closed trades of today (UTC) as [(time, name, pnl)] or None."""
    now = datetime.now(timezone.utc)
    try:
        data = api("GET", "/api/v1/history/transactions", params={
            "from": now.strftime("%Y-%m-%dT00:00:00"),
            "to": now.strftime("%Y-%m-%dT%H:%M:%S"),
            "type": "TRADE",
        })
    except Exception as e:
        print(f"Trade history unavailable: {e}")
        return None
    out = []
    for t in data.get("transactions", []):
        raw = t.get("profitAndLoss") or t.get("size") or "0"
        try:
            pnl = float(re.sub(r"[^0-9.\-]", "", str(raw)))
        except ValueError:
            continue
        when = str(t.get("dateUtc") or t.get("date") or "")[11:16]
        out.append((when, t.get("instrumentName", "?"), pnl))
    return out


def today_pnl():
    trades = today_trades()
    return None if trades is None else sum(p for _, _, p in trades)


def day_limit_reason():
    """'' = ok to trade, text = daily trade-count / loss-streak limit hit."""
    trades = today_trades()
    if trades is None:
        return ""
    if len(trades) >= MAX_TRADES_DAY:
        return f"max {MAX_TRADES_DAY} trades per day reached"
    streak = 0
    for _, _, p in sorted(trades, key=lambda x: x[0], reverse=True):
        if p < 0:
            streak += 1
        else:
            break
    if streak >= MAX_LOSS_STREAK:
        return f"{streak} losses in a row today"
    return ""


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


def move_to_breakeven(p):
    """After +BE_TRIGGER_R profit, move the stop to entry (+BE_LOCK_R)."""
    pos, mk = p["position"], p.get("market", {})
    try:
        d = pos["direction"]
        level = float(pos["level"])
        stop = float(pos["stopLevel"])
        px = float(mk["bid"] if d == "BUY" else mk["offer"])
    except (KeyError, TypeError, ValueError):
        return
    sign = 1 if d == "BUY" else -1
    risk = sign * (level - stop)
    if risk <= 0:
        return                      # stop already at/after entry
    if sign * (px - level) < BE_TRIGGER_R * risk:
        return
    new_stop = round(level + sign * BE_LOCK_R * risk, 2)
    body = {"stopLevel": new_stop}
    tp = pos.get("profitLevel") or pos.get("limitLevel")
    if tp:
        body["profitLevel"] = tp
    try:
        api("PUT", f"/api/v1/positions/{pos['dealId']}", json=body)
        notify(f"Breakeven: {d} {EPIC} stop moved to {new_stop}")
        log_row("BREAKEVEN", d, f"{px:.2f}", pos.get("size", ""),
                f"stop -> {new_stop}")
    except Exception as e:
        key = f"BE_FAIL {pos['dealId']}"
        if already_logged(key):
            print(f"Breakeven update failed again: {e}")
        else:
            notify(f"Breakeven update failed: {e}\n"
                   f"(set USE_BE to false if this repeats)")
            log_row("BE_FAIL", d, "", "", key)


def manage_exits(positions):
    c5 = get_candles(RES_EXIT)
    r5 = rsi_last([x["c"] for x in c5], RSI_LEN)
    for p in positions:
        pos = p["position"]
        d = pos["direction"]
        if USE_BE:
            move_to_breakeven(p)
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
            log_row("CLOSE", d, "", pos.get("size", ""),
                    f"{reason} | upl {pos.get('upl')}")


def close_all():
    n = 0
    for p in open_positions():
        pos = p["position"]
        close_position(pos["dealId"])
        log_row("CLOSE", pos.get("direction", ""), "", pos.get("size", ""),
                f"end of session | upl {pos.get('upl')}")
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


# ---------------- scanner (alerts only, never trades) ----------------
def scan_market(snapshot=False):
    now = datetime.now(timezone.utc)
    lines = []
    for ep in ([EPIC] if snapshot else []) + SCAN_EPICS:
        try:
            c15 = get_candles(RES_ENTRY, 150, ep)
            c1h = get_candles(RES_TREND, 150, ep)
            closes = [x["c"] for x in c15]
            price = closes[-1]
            trend = h1_trend(c1h)
            r = rsi_last(closes, RSI_LEN)
            a = atr(c15, ATR_LEN)
            if snapshot:
                ax = adx_last(c15)
                lines.append(f"{ep}: {price:.2f} | M15 {m15_state(closes)} | "
                             f"H1 {trend} | RSI {r:.0f} | "
                             f"ADX {ax:.0f} | "
                             f"ATR {100 * a / price:.2f}%"
                             if ax is not None else
                             f"{ep}: {price:.2f} | M15 {m15_state(closes)} | "
                             f"H1 {trend} | RSI {r:.0f} | "
                             f"ATR {100 * a / price:.2f}%")
                continue
            sig = entry_signal(c15)
            if not (sig and trend_ok(sig, trend)):
                continue
            closed = parse_t(c15[-1]["t"]) + timedelta(minutes=ENTRY_MIN)
            if now - closed > timedelta(minutes=ENTRY_WINDOW_MIN):
                continue
            key = f"{ep}|{c15[-1]['t']}"
            if already_logged(key):
                continue
            notify(f"Scanner: {ep} {sig} @ {price:.2f} | H1 {trend} | "
                   f"RSI {r:.0f} | ATR {a:.2f} (alert only, not traded)")
            log_row("SCAN_ALERT", sig, f"{price:.2f}", "", key)
        except Exception as e:
            print(f"Scan {ep} skipped: {e}")
    if snapshot:
        notify("Market snapshot (UTC "
               f"{now:%H:%M}):\n" + ("\n".join(lines) or "no data"))


# ---------------- reports & modes ----------------
def daily_report():
    now = datetime.now(timezone.utc)
    trades = today_trades()
    bal = get_balance()
    if trades is None:
        notify("Daily report: trade history unavailable.")
        return
    wins = [p for _, _, p in trades if p > 0]
    total = sum(p for _, _, p in trades)
    if trades:
        rate = 100 * len(wins) / len(trades)
        body = "\n".join(f"{w} {n} {p:+.2f}" for w, n, p in trades[:15])
        head = (f"Trades: {len(trades)} | Wins: {len(wins)} "
                f"({rate:.0f}%) | Net: {total:+.2f}")
    else:
        body, head = "", "No closed trades today."
    notify(f"Daily report {now:%Y-%m-%d}\n{head}\nBalance: {bal}\n{body}"
           .strip())
    log_row("DAY_SUMMARY", "", "", "",
            f"trades {len(trades)} | net {total:+.2f} | balance {bal}")


def heartbeat(c15):
    closes = [x["c"] for x in c15]
    now = datetime.now(timezone.utc)
    try:
        h1 = h1_trend(get_candles(RES_TREND))
    except Exception:
        h1 = "?"
    ax = adx_last(c15)
    bal, pnl = get_balance(), today_pnl()
    notify(f"Bot alive | {EPIC} {closes[-1]:.2f} | M15 {m15_state(closes)} | "
           f"H1 {h1} | RSI {rsi_last(closes, RSI_LEN):.0f} | "
           f"ADX {'?' if ax is None else f'{ax:.0f}'} | "
           f"ATR {atr(c15, ATR_LEN):.2f} | balance {bal} | "
           f"today P/L {pnl} | can_enter={can_enter_time(now)} | "
           f"dry_run={DRY_RUN}\n{todays_events_text(now)}")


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


# ---------------- backtest (compares variants) ----------------
def simulate(c15, trend_at, cfg):
    """Replay the strategy; returns a list of trade results in R."""
    hold_c = max(1, cfg["hold"] // ENTRY_MIN)
    results, i = [], 110
    while i < len(c15) - 1:
        close_t = parse_t(c15[i]["t"]) + timedelta(minutes=ENTRY_MIN)
        w = c15[max(0, i - 148):i + 1]
        sig = entry_signal(w, cfg) if can_enter_time(close_t) else None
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
        stop = entry - d * sl
        be_done = False
        pnl, end = None, min(i + hold_c, len(c15) - 1)
        for j in range(i + 1, end + 1):
            cj = c15[j]
            hit_sl = cj["l"] <= stop if d == 1 else cj["h"] >= stop
            hit_tp = cj["h"] >= entry + tp if d == 1 else cj["l"] <= entry - tp
            if hit_sl:                       # stop checked first (pessimistic)
                pnl, end = d * (stop - entry), j
                break
            if hit_tp:
                pnl, end = tp, j
                break
            if cfg["be"] and not be_done:
                reach = cj["h"] >= entry + BE_TRIGGER_R * sl if d == 1 \
                    else cj["l"] <= entry - BE_TRIGGER_R * sl
                if reach:                    # applies from the next candle
                    stop = entry + d * BE_LOCK_R * sl
                    be_done = True
        if pnl is None:
            pnl = d * (c15[end]["c"] - entry)
        pnl -= c15[i]["spread"]
        results.append(pnl / sl)
        i = end + 1
    return results


def fmt_stats(name, results):
    if not results:
        return f"{name}: no trades"
    wins = [r for r in results if r > 0]
    gross_loss = abs(sum(r for r in results if r < 0))
    pf = (sum(wins) / gross_loss) if gross_loss else float("inf")
    streak = worst = 0
    for r in results:
        streak = streak + 1 if r <= 0 else 0
        worst = max(worst, streak)
    return (f"{name}: {len(results)}t | win {100 * len(wins) / len(results):.0f}%"
            f" | {sum(results):+.1f}R | avg {sum(results) / len(results):+.2f}R"
            f" | PF {pf:.2f} | streak {worst}")


def backtest():
    """Replay ~BT_CANDLES M15 candles and compare the filter variants."""
    try:
        c15 = get_history(RES_ENTRY, BT_CANDLES)
        c1h = get_history(RES_TREND, BT_CANDLES // 4 + 200)
    except Exception as e:
        print(f"History paging failed ({e}); using the last 1000 candles.")
        c15 = get_candles(RES_ENTRY, 1000)
        c1h = get_candles(RES_TREND, 1000)
    trend_at = {}
    for i in range(EMA_SLOW + 5, len(c1h)):
        trend_at[parse_t(c1h[i]["t"])] = h1_trend(c1h[max(0, i - 149):i + 1])

    h = MAX_HOLD_MIN
    off = {"adx": False, "regime": False, "pullback": False, "be": False}
    variants = [
        ("v8 base 30m", {**off, "hold": 30}),
        (f"base {h}m", {**off, "hold": h}),
        ("+ADX", {**off, "adx": True, "hold": h}),
        ("+Regime", {**off, "regime": True, "hold": h}),
        ("+Pullback", {**off, "pullback": True, "hold": h}),
        ("+BE", {**off, "be": True, "hold": h}),
        ("ALL", {"adx": True, "regime": True, "pullback": True,
                 "be": True, "hold": h}),
    ]
    lines = [fmt_stats(n, simulate(c15, trend_at, c)) for n, c in variants]
    notify(f"Backtest {EPIC} M15 ({c15[0]['t'][:10]} -> {c15[-1]['t'][:10]}, "
           f"{len(c15)} candles)\n" + "\n".join(lines) +
           "\nJudge by avg R and PF, not win rate. Fewer than ~100 trades "
           "= not reliable. Approximate (M15 candles, spread included).")


def main():
    login()
    if MODE == "backtest":
        backtest()
        return
    if MODE == "report":
        daily_report()
        return
    if MODE == "scan":
        scan_market(snapshot=True)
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

    scan_market()                            # alerts only, never trades

    positions = open_positions()
    if positions:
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

    limit = day_limit_reason()
    if limit:
        notify(f"Signal {sig} {EPIC} skipped: {limit}.")
        return

    blocked = news_block(now)
    if blocked:
        notify(f"Signal {sig} {EPIC} skipped: news {blocked}.")
        return
    if blocked is None:
        print("News calendar unavailable: using the fixed window only.")

    a = atr(c15, ATR_LEN)
    ax = adx_last(c15)
    size = calc_size(a, balance)
    price = c15[-1]["c"]
    notify(f"Signal {sig} {EPIC} @ {price:.2f} | H1 {trend} | "
           f"ADX {'?' if ax is None else f'{ax:.0f}'} | size {size} | "
           f"SL {SL_ATR * a:.2f} TP {TP_ATR * a:.2f} | "
           f"spread {spread:.2f} (dry_run={DRY_RUN})")
    detail = f"SL {SL_ATR * a:.2f} TP {TP_ATR * a:.2f} H1 {trend}"
    if DRY_RUN:
        log_row("SIGNAL_DRY", sig, f"{price:.2f}", size, detail)
        return
    res = api("POST", "/api/v1/positions", json=order_body(sig, a, size))
    ref = res.get("dealReference")
    time.sleep(2)
    conf = api("GET", f"/api/v1/confirms/{ref}") if ref else {}
    status = conf.get("dealStatus", "?")
    if status == "ACCEPTED":
        notify("Order placed (demo) with SL and TP.")
        log_row("OPEN", sig, f"{price:.2f}", size, detail)
    else:
        notify(f"Order NOT accepted: {status} {conf.get('reason', '')}")
        log_row("REJECTED", sig, f"{price:.2f}", size,
                f"{status} {conf.get('reason', '')}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        notify(f"Error: {e}")
        sys.exit(1)
