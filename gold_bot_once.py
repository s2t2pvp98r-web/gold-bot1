"""
Gold M15 trend bot, ONE-SHOT version for GitHub Actions (v9).
Run every 5 min.  DEMO server only.  Educational code, no profit guarantee.

STRATEGY = Self-Aware Trend System style (inspired by WillyAlgoTrader's SATS).
NOTE: this is my own re-implementation from the public description, NOT the
original source code. The original TQI factors/constants may differ.

  1) Trend Quality Index (TQI, 0-100) = mean of 4 factors:
       efficiency (directional move / total path), persistence (share of
       bars on one side of EMA20), EMA20 slope vs ATR, volatility stability.
  2) SuperTrend bands whose multiplier is modulated NON-linearly by TQI
     (high quality -> tight bands, low quality -> wide bands) and made
     slightly asymmetric (SATS_ASYM).
  3) Two flips: price flip (close breaks the band) and "character" flip
     (quality collapses + price turns against the trend before a break).
  4) ENTRY : fresh flip (age <= MAX_TREND_AGE bars) and TQI >= MIN_TQI,
             optional H1 SATS agreement (H1_FILTER=true).
  5) PROFIT PLAN (R multiples, R = stop distance):
       - 2 half-size positions: TP1 = 1R, TP2 = 2.5R
       - stop-loss from the SATS band (clamped 0.8-2.0 ATR)
       - when price reaches +1R the stop moves to break-even
       - after break-even the stop trails the SATS band (never loosens)
       - exit early if SATS flips against the position, or time limit
  6) Filters: session, fixed + calendar news window, spread, daily loss
     limit, one entry per flip, risk-based position size.
MODE (env var): normal | heartbeat | test_trade | backtest | report | scan
Keys come from GitHub Secrets.
"""
import csv
import os
import re
import sys
import time
from datetime import datetime, timezone, timedelta
import requests

EPIC = "GOLD"
SCAN_EPICS = [s.strip() for s in os.getenv(
    "SCAN_EPICS", "SILVER,OIL_CRUDE,EURUSD,US500,BTCUSD").split(",")
    if s.strip() and s.strip() != EPIC]
RES_ENTRY, ENTRY_MIN = "MINUTE_15", 15
RES_TREND = "HOUR"
ATR_LEN = 14

# --- SATS parameters ---
SATS_MULT = float(os.getenv("SATS_MULT", "2.0"))        # base band multiplier
SATS_QUALITY = float(os.getenv("SATS_QUALITY", "0.8"))  # TQI influence
SATS_ASYM = float(os.getenv("SATS_ASYM", "0.15"))       # 0 = symmetric
SATS_COLLAPSE = float(os.getenv("SATS_COLLAPSE", "0.15"))
MIN_TQI = float(os.getenv("MIN_TQI", "30"))             # 0-100
MAX_TREND_AGE = int(os.getenv("MAX_TREND_AGE", "2"))    # bars after flip
H1_FILTER = os.getenv("H1_FILTER", "false").lower() == "true"

# --- profit plan ---
TP1_R = float(os.getenv("TP1_R", "1.0"))
TP2_R = float(os.getenv("TP2_R", "2.5"))
BE_TRIGGER_R = float(os.getenv("BE_TRIGGER_R", "1.0"))
SL_MIN_ATR, SL_MAX_ATR = 0.8, 2.0
MAX_HOLD_MIN = int(os.getenv("MAX_HOLD_MIN", "240"))

# --- filters / risk ---
MAX_SPREAD = float(os.getenv("MAX_SPREAD", "1.0"))
SESSION_START = int(os.getenv("SESSION_START", "1"))    # UTC hour
SESSION_END = 20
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


# ---------------- market data ----------------
def parse_t(t):
    return datetime.fromisoformat(t[:19]).replace(tzinfo=timezone.utc)


def get_candles(resolution, count=150, epic=None):
    data = api("GET", f"/api/v1/prices/{epic or EPIC}",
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


# ---------------- indicators ----------------
def ema_series(vals, n):
    k = 2 / (n + 1)
    out = [vals[0]]
    for v in vals[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def atr_series(c, n):
    trs = [c[0]["h"] - c[0]["l"]]
    for i in range(1, len(c)):
        h, l, pc = c[i]["h"], c[i]["l"], c[i - 1]["c"]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    out, a = [], trs[0]
    for i, tr in enumerate(trs):
        a = sum(trs[:i + 1]) / (i + 1) if i < n else (a * (n - 1) + tr) / n
        out.append(a)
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


def clip01(x):
    return max(0.0, min(1.0, x))


def tqi_at(i, closes, e20, atrs):
    """Trend Quality Index of bar i, 0..1 (mean of 4 factors)."""
    n = 14
    if i < n:
        return 0.5
    path = sum(abs(closes[j] - closes[j - 1]) for j in range(i - n + 1, i + 1))
    eff = abs(closes[i] - closes[i - n]) / path if path else 0.0
    above = sum(1 for j in range(i - n + 1, i + 1)
                if closes[j] > e20[j]) / n
    pers = abs(2 * above - 1)
    slope = clip01(abs(e20[i] - e20[max(0, i - 5)]) / (1.5 * atrs[i])) \
        if atrs[i] else 0.0
    lo = max(0, i - 49)
    avg = sum(atrs[lo:i + 1]) / (i - lo + 1)
    stab = 1 - min(1.0, abs(atrs[i] / avg - 1)) if avg else 0.5
    return (eff + pers + slope + stab) / 4


def sats_series(c):
    """Run the SATS engine over all candles."""
    n = len(c)
    closes = [x["c"] for x in c]
    e20 = ema_series(closes, 20)
    at = atr_series(c, ATR_LEN)
    tq = [tqi_at(i, closes, e20, at) for i in range(n)]
    dirs, trails, flips = [1] * n, [0.0] * n, [False] * n
    d, fu, fl = 1, None, None
    for i in range(n):
        if i < ATR_LEN:
            trails[i] = closes[i]
            continue
        q = tq[i]
        s = q * q * (3 - 2 * q)                      # smoothstep (non-linear)
        mult = SATS_MULT * (1 + SATS_QUALITY * (0.5 - s))
        hl2 = (c[i]["h"] + c[i]["l"]) / 2
        up = hl2 + mult * (1 - SATS_ASYM) * at[i]
        lo = hl2 - mult * (1 + SATS_ASYM) * at[i]
        if fu is None:
            fu, fl = up, lo
        else:
            pc = closes[i - 1]
            fu = up if (up < fu or pc > fu) else fu
            fl = lo if (lo > fl or pc < fl) else fl
        prev = d
        if d == -1 and closes[i] > fu:
            d = 1
        elif d == 1 and closes[i] < fl:
            d = -1
        flipped = d != prev
        if not flipped and i >= 6:                   # character flip
            collapsed = q < SATS_COLLAPSE and tq[i - 5] - q >= 0.15
            bull = c[i]["c"] > c[i]["o"]
            against = (closes[i] < e20[i] and not bull) if d == 1 else \
                      (closes[i] > e20[i] and bull)
            if collapsed and against:
                d, flipped = -d, True
                passive = SATS_MULT * 1.2 * at[i]
                fl, fu = closes[i] - passive, closes[i] + passive
        dirs[i] = d
        flips[i] = flipped
        trails[i] = fl if d == 1 else fu
    return {"dirs": dirs, "trails": trails, "tqi": tq, "flips": flips,
            "atr": at}


def sats_state(c):
    s = sats_series(c)
    last = len(c) - 1
    j = last
    while j > 0 and not s["flips"][j]:
        j -= 1
    return {"dir": s["dirs"][last], "tqi": s["tqi"][last] * 100,
            "trail": s["trails"][last], "atr": s["atr"][last],
            "age": last - j, "flip_t": c[j]["t"], "flip_px": c[j]["c"]}


def entry_signal(st, price):
    """BUY / SELL / None, plus a short reason when None."""
    if st["age"] > MAX_TREND_AGE:
        return None, f"last flip is {st['age']} bars old"
    if st["tqi"] < MIN_TQI:
        return None, f"TQI {st['tqi']:.0f} < {MIN_TQI:.0f}"
    if abs(price - st["flip_px"]) > st["atr"]:
        return None, "price ran more than 1 ATR from the flip"
    if st["dir"] == 1 and price <= st["trail"]:
        return None, "price under the trail"
    if st["dir"] == -1 and price >= st["trail"]:
        return None, "price over the trail"
    return ("BUY" if st["dir"] == 1 else "SELL"), ""


def stop_distance(price, trail, a):
    d = abs(price - trail) + 0.25 * a
    return max(SL_MIN_ATR * a, min(SL_MAX_ATR * a, d))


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


def calc_size(stop, balance):
    if not balance or stop <= 0:
        return SIZE
    risk_money = balance * RISK_PCT / 100
    return max(0.01, min(MAX_SIZE, round(risk_money / stop, 2)))


# ---------------- orders ----------------
def order_body(direction, stop, tp_r, size):
    return {
        "epic": EPIC,
        "direction": direction,
        "size": size,
        "stopDistance": round(stop, 2),
        "profitDistance": round(stop * tp_r, 2),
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


def place_orders(sig, stop, size, price, detail):
    """Two half positions: TP1 and TP2 (one if the size is too small)."""
    half = round(size / 2, 2)
    if half >= 0.01:
        legs = [(half, TP1_R), (round(size - half, 2), TP2_R)]
    else:
        legs = [(size, TP2_R)]
    opened = 0
    for sz, tp_r in legs:
        res = api("POST", "/api/v1/positions",
                  json=order_body(sig, stop, tp_r, sz))
        ref = res.get("dealReference")
        time.sleep(2)
        conf = api("GET", f"/api/v1/confirms/{ref}") if ref else {}
        status = conf.get("dealStatus", "?")
        if status == "ACCEPTED":
            opened += 1
            log_row("OPEN", sig, f"{price:.2f}", sz, f"{detail} | TP {tp_r}R")
        else:
            notify(f"Order NOT accepted: {status} {conf.get('reason', '')}")
            log_row("REJECTED", sig, f"{price:.2f}", sz,
                    f"{status} {conf.get('reason', '')}")
    if opened:
        notify(f"Order(s) placed (demo): {opened} leg(s), SL + TP on each.")


def manage_positions(positions, st):
    """Early exits, break-even and SATS trailing stop."""
    for p in positions:
        pos, mk = p["position"], p["market"]
        d = pos["direction"]
        dirn = 1 if d == "BUY" else -1
        reason = None
        if st["dir"] != dirn:
            reason = "SATS trend flipped against the position"
        elif held_minutes(pos) >= MAX_HOLD_MIN:
            reason = f"time limit ({MAX_HOLD_MIN} min)"
        if reason:
            close_position(pos["dealId"])
            notify(f"Closed {d} {EPIC}: {reason} | P/L {pos.get('upl')}")
            log_row("CLOSE", d, "", pos.get("size", ""),
                    f"{reason} | upl {pos.get('upl')}")
            continue
        try:
            lvl = float(pos["level"])
            sl = pos.get("stopLevel")
            if sl is None:
                continue
            sl = float(sl)
            px = float(mk["bid"] if d == "BUY" else mk["offer"])
            new_sl = None
            if dirn * (sl - lvl) < 0:                 # still before break-even
                r = abs(lvl - sl)
                if dirn * (px - lvl) >= BE_TRIGGER_R * r:
                    new_sl = lvl + dirn * 0.1 * r
            else:                                     # trail with the SATS band
                cand = st["trail"]
                if dirn * (cand - sl) > 0 and dirn * (px - cand) > 0:
                    new_sl = cand
            if new_sl is not None:
                body = {"stopLevel": round(new_sl, 2)}
                if pos.get("profitLevel") is not None:
                    body["profitLevel"] = float(pos["profitLevel"])
                api("PUT", f"/api/v1/positions/{pos['dealId']}", json=body)
                notify(f"{d} {EPIC}: stop moved to {new_sl:.2f}")
                log_row("STOP_MOVE", d, "", pos.get("size", ""),
                        f"stop {sl:.2f} -> {new_sl:.2f}")
        except Exception as e:
            print(f"Stop update skipped: {e}")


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
            st = sats_state(c15)
            price = c15[-1]["c"]
            name = "UP" if st["dir"] == 1 else "DOWN"
            if snapshot:
                lines.append(f"{ep}: {price:.2f} | SATS {name} "
                             f"(age {st['age']}) | TQI {st['tqi']:.0f} | "
                             f"ATR {100 * st['atr'] / price:.2f}%")
                continue
            if st["age"] > 1 or st["tqi"] < MIN_TQI:
                continue
            key = f"{ep}|{st['flip_t']}"
            if already_logged(key):
                continue
            sig = "BUY" if st["dir"] == 1 else "SELL"
            notify(f"Scanner: {ep} {sig} @ {price:.2f} | TQI {st['tqi']:.0f} "
                   f"| ATR {st['atr']:.2f} (alert only, not traded)")
            log_row("SCAN_ALERT", sig, f"{price:.2f}", "", key)
        except Exception as e:
            print(f"Scan {ep} skipped: {e}")
    if snapshot:
        notify(f"Market snapshot (UTC {now:%H:%M}):\n"
               + ("\n".join(lines) or "no data"))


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


def heartbeat(c15, st):
    now = datetime.now(timezone.utc)
    h1 = "off"
    if H1_FILTER:
        try:
            h1 = "UP" if sats_state(get_candles(RES_TREND))["dir"] == 1 \
                else "DOWN"
        except Exception:
            h1 = "?"
    price = c15[-1]["c"]
    sig, why = entry_signal(st, price)
    bal, pnl = get_balance(), today_pnl()
    notify(f"Bot alive | {EPIC} {price:.2f} | SATS "
           f"{'UP' if st['dir'] == 1 else 'DOWN'} age {st['age']} | "
           f"TQI {st['tqi']:.0f} | trail {st['trail']:.2f} | "
           f"ATR {st['atr']:.2f} | H1 {h1}\n"
           f"signal now: {sig or 'none (' + why + ')'} | balance {bal} | "
           f"today P/L {pnl} | can_enter={can_enter_time(now)} | "
           f"dry_run={DRY_RUN}\n{todays_events_text(now)}")


def test_trade(c15):
    assert "demo-api" in BASE, "test_trade is only allowed on the DEMO server"
    a = atr_series(c15, ATR_LEN)[-1]
    ref = api("POST", "/api/v1/positions",
              json=order_body("BUY", a, 1.5, SIZE))["dealReference"]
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
    """Replay SATS + the R plan on the last ~1000 M15 candles (approximate)."""
    c = get_candles(RES_ENTRY, 1000)
    S = sats_series(c)
    n = len(c)
    h1_at = []
    if H1_FILTER:                       # (close time, SATS direction) per H1 bar
        h1c = get_candles(RES_TREND, 1000)
        H = sats_series(h1c)
        h1_at = [(parse_t(x["t"]) + timedelta(hours=1), H["dirs"][k])
                 for k, x in enumerate(h1c)]
    hold_c = max(1, MAX_HOLD_MIN // ENTRY_MIN)
    results, i = [], 60
    while i < n - 1:
        close_t = parse_t(c[i]["t"]) + timedelta(minutes=ENTRY_MIN)
        if not (S["flips"][i] and S["tqi"][i] * 100 >= MIN_TQI
                and can_enter_time(close_t)):
            i += 1
            continue
        d, entry, a = S["dirs"][i], c[i]["c"], S["atr"][i]
        if H1_FILTER:
            h1d = None
            for ct, dr in h1_at:
                if ct <= close_t:
                    h1d = dr
                else:
                    break
            if h1d != d:
                i += 1
                continue
        stop = stop_distance(entry, S["trails"][i], a)
        sl = entry - d * stop
        legs = [[0.5, TP1_R, True], [0.5, TP2_R, True]]  # weight, tp, open
        total, end, last_j = 0.0, min(i + hold_c, n - 1), i
        for j in range(i + 1, end + 1):
            cj, last_j = c[j], j
            if (cj["l"] <= sl) if d == 1 else (cj["h"] >= sl):
                for lg in legs:
                    if lg[2]:
                        total += lg[0] * d * (sl - entry) / stop
                        lg[2] = False
                break
            for lg in legs:
                if lg[2]:
                    tp_px = entry + d * lg[1] * stop
                    if (cj["h"] >= tp_px) if d == 1 else (cj["l"] <= tp_px):
                        total += lg[0] * lg[1]
                        lg[2] = False
                        sl = entry                     # break-even
            if not any(lg[2] for lg in legs):
                break
            if S["dirs"][j] != d:
                for lg in legs:
                    if lg[2]:
                        total += lg[0] * d * (cj["c"] - entry) / stop
                        lg[2] = False
                break
        for lg in legs:
            if lg[2]:
                total += lg[0] * d * (c[last_j]["c"] - entry) / stop
        total -= c[i]["spread"] / stop
        results.append(total)
        i = last_j + 1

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
    notify(f"Backtest {EPIC} M15 SATS ({c[0]['t'][:10]} -> {c[-1]['t'][:10]})\n"
           f"Trades: {len(results)} | Win rate: {100 * len(wins) / len(results):.0f}%\n"
           f"Total: {sum(results):+.1f}R | Avg: {sum(results) / len(results):+.2f}R\n"
           f"Profit factor: {pf:.2f} | Max losing streak: {worst}\n"
           f"(approximate: M15 candles only, spread included, no trailing)\n"
           f"H1 filter: {H1_FILTER} | mult {SATS_MULT} | TP2 {TP2_R}R")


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
    if len(c15) < 80:
        print("Not enough candles.")
        return
    st = sats_state(c15)

    if MODE == "test_trade":
        test_trade(c15)
        return
    if MODE == "heartbeat":
        heartbeat(c15, st)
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
            manage_positions(positions, st)
        else:
            print("Position open (dry run: exits not managed).")
        return

    if not can_enter_time(now):
        print("No entries now (late session or news window).")
        return

    price = c15[-1]["c"]
    sig, why = entry_signal(st, price)
    if not sig:
        print(f"No entry: {why}.")
        return
    key = f"{EPIC}|{st['flip_t']}"
    if already_logged(key):
        print("This flip was already handled.")
        return

    if H1_FILTER:
        h1 = sats_state(get_candles(RES_TREND))
        if h1["dir"] != st["dir"]:
            print(f"Signal {sig} rejected: H1 SATS disagrees.")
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

    blocked = news_block(now)
    if blocked:
        notify(f"Signal {sig} {EPIC} skipped: news {blocked}.")
        return
    if blocked is None:
        print("News calendar unavailable: using the fixed window only.")

    stop = stop_distance(price, st["trail"], st["atr"])
    size = calc_size(stop, balance)
    detail = (f"{key} | SL {stop:.2f} | TP1 {TP1_R}R TP2 {TP2_R}R | "
              f"TQI {st['tqi']:.0f}")
    notify(f"Signal {sig} {EPIC} @ {price:.2f} | TQI {st['tqi']:.0f} | "
           f"size {size} | SL {stop:.2f} | TP {TP1_R}R/{TP2_R}R | "
           f"spread {spread:.2f} (dry_run={DRY_RUN})")
    if DRY_RUN:
        log_row("SIGNAL_DRY", sig, f"{price:.2f}", size, detail)
        return
    place_orders(sig, stop, size, price, detail)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        notify(f"Error: {e}")
        sys.exit(1)
