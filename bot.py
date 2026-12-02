#!/usr/bin/env python3
"""Day Trader Skill Bot - الذهب على Capital.com (10 مهارات في ملف واحد).
الأوامر: python bot.py run | report | backtest | grid
"""
import os, re, sys, math, itertools, datetime as dt
import requests


def _e(k, d):
    v = os.getenv(k)
    return d if v in (None, "") else v


DRY_RUN = str(_e("DRY_RUN", "true")).lower() == "true"
P = dict(
    EPIC=_e("EPIC", "GOLD"),
    ST_PERIOD=int(_e("ST_PERIOD", 10)), ST_MULT=float(_e("ST_MULT", 3.0)),
    SL_ATR=float(_e("SL_ATR", 1.5)), TP_R=float(_e("TP_R", 2.0)),
    H1_FILTER=str(_e("H1_FILTER", "true")).lower() == "true",
    MIN_SCORE=int(_e("MIN_SCORE", 60)),
    RISK_PCT=float(_e("RISK_PCT", 1.0)), DAILY_LOSS_PCT=float(_e("DAILY_LOSS_PCT", 3.0)),
    MAX_TRADES=int(_e("MAX_TRADES", 4)), MIN_BALANCE=float(_e("MIN_BALANCE", 0)),
    MAX_SIZE=float(_e("MAX_SIZE", 5)),
    SESSION_START=int(_e("SESSION_START", 1)), SESSION_END=int(_e("SESSION_END", 20)),  # UTC
    NEWS_BUFFER=int(_e("NEWS_BUFFER", 30)), RUN_WINDOW=int(_e("RUN_WINDOW", 7)),
    REPORT_HOUR=int(_e("REPORT_HOUR", 20)), SPREAD=float(_e("SPREAD", 0.5)),
    ALERTS=str(_e("ALERTS", "")), EARNINGS_TICKERS=str(_e("EARNINGS_TICKERS", "NEM,AEM,FNV,WPM")),
)


def utcnow():
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


# ---------------------------------------------------------------- تيليجرام
def tg(msg):
    print(msg)
    t, c = os.getenv("TELEGRAM_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not (t and c):
        return
    try:
        requests.post(f"https://api.telegram.org/bot{t}/sendMessage",
                      json={"chat_id": c, "text": msg}, timeout=15)
    except Exception as ex:
        print("telegram error:", ex)


# ---------------------------------------------------------------- Capital.com
class Capital:
    def __init__(self):
        demo = str(_e("CAPITAL_ENV", "demo")) == "demo"
        host = "demo-api-capital.backend-capital.com" if demo else "api-capital.backend-capital.com"
        self.base = f"https://{host}/api/v1"
        self.h = {"X-CAP-API-KEY": os.environ["CAPITAL_API_KEY"], "Content-Type": "application/json"}
        ident = os.getenv("CAPITAL_EMAIL") or os.environ["CAPITAL_IDENTIFIER"]
        r = requests.post(self.base + "/session", headers=self.h, timeout=20,
                          json={"identifier": ident, "password": os.environ["CAPITAL_PASSWORD"],
                                "encryptedPassword": False})
        r.raise_for_status()
        self.h["CST"] = r.headers["CST"]
        self.h["X-SECURITY-TOKEN"] = r.headers["X-SECURITY-TOKEN"]

    def req(self, method, path, **kw):
        r = requests.request(method, self.base + path, headers=self.h, timeout=20, **kw)
        if r.status_code >= 400:
            raise RuntimeError(f"{method} {path} -> {r.status_code} {r.text[:200]}")
        return r.json() if r.text else {}


def parse_candles(js):
    out = []
    for p in js.get("prices", []):
        try:
            m = lambda k: (p[k]["bid"] + p[k]["ask"]) / 2
            out.append(dict(t=dt.datetime.fromisoformat(p["snapshotTimeUTC"]),
                            o=m("openPrice"), h=m("highPrice"), l=m("lowPrice"), c=m("closePrice")))
        except Exception:
            continue
    return out


def fetch_candles(cap, n=400, to=None, res="MINUTE_15"):
    q = f"/prices/{P['EPIC']}?resolution={res}&max={n}"
    if to:
        q += "&to=" + to.strftime("%Y-%m-%dT%H:%M:%S")
    return parse_candles(cap.req("GET", q))


def fetch_history(cap, pages):
    allc, to = {}, None
    for _ in range(pages):
        ch = fetch_candles(cap, 1000, to)
        if not ch:
            break
        for x in ch:
            allc[x["t"]] = x
        to = min(x["t"] for x in ch) - dt.timedelta(seconds=1)
    return [allc[k] for k in sorted(allc)]


def closed_only(c, now):
    return c[:-1] if c and c[-1]["t"] + dt.timedelta(minutes=15) > now else c


# ---------------------------------------------------------------- مؤشرات
def ema(v, n):
    out, k = [None] * len(v), 2 / (n + 1)
    if len(v) < n:
        return out
    e = sum(v[:n]) / n
    out[n - 1] = e
    for i in range(n, len(v)):
        e = v[i] * k + e * (1 - k)
        out[i] = e
    return out


def rsi(cl, n=14):
    out = [None] * len(cl)
    if len(cl) <= n:
        return out
    g = l = 0.0
    for i in range(1, n + 1):
        d = cl[i] - cl[i - 1]
        g += max(d, 0); l += max(-d, 0)
    g /= n; l /= n
    out[n] = 100 if l == 0 else 100 - 100 / (1 + g / l)
    for i in range(n + 1, len(cl)):
        d = cl[i] - cl[i - 1]
        g = (g * (n - 1) + max(d, 0)) / n
        l = (l * (n - 1) + max(-d, 0)) / n
        out[i] = 100 if l == 0 else 100 - 100 / (1 + g / l)
    return out


def atr_series(c, n):
    out = [None] * len(c)
    if len(c) <= n:
        return out
    tr = [c[0]["h"] - c[0]["l"]] + [
        max(c[i]["h"] - c[i]["l"], abs(c[i]["h"] - c[i - 1]["c"]), abs(c[i]["l"] - c[i - 1]["c"]))
        for i in range(1, len(c))]
    a = sum(tr[1:n + 1]) / n
    out[n] = a
    for i in range(n + 1, len(c)):
        a = (a * (n - 1) + tr[i]) / n
        out[i] = a
    return out


def supertrend(c, a, mult):
    """سوبر ترند بمضاعف متكيف مع التقلب (الوعي الذاتي بالسوق)."""
    n = len(c)
    dirs, fub, flb = [0] * n, [0.0] * n, [0.0] * n
    for i in range(n):
        if a[i] is None:
            continue
        window = [x for x in a[max(0, i - 49):i + 1] if x is not None]
        ratio = min(max(a[i] / (sum(window) / len(window)), 0.8), 1.3)
        m = mult * ratio
        hl2 = (c[i]["h"] + c[i]["l"]) / 2
        ub, lb = hl2 + m * a[i], hl2 - m * a[i]
        if i == 0 or a[i - 1] is None or dirs[i - 1] == 0:
            fub[i], flb[i], dirs[i] = ub, lb, 1
            continue
        fub[i] = ub if (ub < fub[i - 1] or c[i - 1]["c"] > fub[i - 1]) else fub[i - 1]
        flb[i] = lb if (lb > flb[i - 1] or c[i - 1]["c"] < flb[i - 1]) else flb[i - 1]
        if dirs[i - 1] == 1:
            dirs[i] = -1 if c[i]["c"] < flb[i] else 1
        else:
            dirs[i] = 1 if c[i]["c"] > fub[i] else -1
    return dirs


def to_h1(c):
    out = {}
    for x in c:
        k = x["t"].replace(minute=0, second=0, microsecond=0)
        if k not in out:
            out[k] = dict(t=k, h=x["h"], l=x["l"], c=x["c"])
        else:
            b = out[k]
            b["h"] = max(b["h"], x["h"]); b["l"] = min(b["l"], x["l"]); b["c"] = x["c"]
    return [out[k] for k in sorted(out)]


def build(c):
    a14 = atr_series(c, 14)
    a_st = atr_series(c, P["ST_PERIOD"])
    h1 = to_h1(c)
    he = ema([x["c"] for x in h1], 50)
    ht = [(x["t"], 0 if e is None else (1 if x["c"] > e else -1)) for x, e in zip(h1, he)]
    trend, j = [0] * len(c), -1
    for i in range(len(c)):
        H = c[i]["t"].replace(minute=0, second=0, microsecond=0)
        while j + 1 < len(ht) and ht[j + 1][0] < H:
            j += 1
        trend[i] = ht[j][1] if j >= 0 else 0
    return dict(atr=a14, rsi=rsi([x["c"] for x in c]), dir=supertrend(c, a_st, P["ST_MULT"]), trend=trend)


# ---------------------------------------------------------------- 1) chart scanner
def chart_scanner(ind, c, i):
    d = ind["dir"]
    if i < 1 or d[i] == 0 or d[i - 1] == 0 or d[i] == d[i - 1]:
        return None
    side, atr, r = d[i], ind["atr"][i], ind["rsi"][i]
    if atr is None or r is None:
        return None
    score, why = 50, ["انعكاس السوبر ترند"]
    if ind["trend"][i] == side:
        score += 20; why.append("اتجاه H1 متوافق")
    elif P["H1_FILTER"]:
        return None
    else:
        score -= 10
    if (side == 1 and 50 < r < 75) or (side == -1 and 25 < r < 50):
        score += 15; why.append(f"RSI {r:.0f}")
    if abs(c[i]["c"] - c[i]["o"]) >= 0.5 * atr:
        score += 15; why.append("شمعة قوية")
    if score < P["MIN_SCORE"]:
        return None
    return dict(side="BUY" if side == 1 else "SELL", score=score, atr=atr, price=c[i]["c"], why=why)


# ---------------------------------------------------------------- 2) news monitor
def econ_events():
    js = requests.get("https://nfs.faireconomy.media/ff_calendar_thisweek.json", timeout=15).json()
    ev = []
    for e in js:
        if e.get("impact") == "High" and e.get("country") == "USD":
            t = dt.datetime.fromisoformat(e["date"]).astimezone(dt.timezone.utc).replace(tzinfo=None)
            ev.append((t, e.get("title", "")))
    return ev


def news_blackout(now):
    try:
        for t, title in econ_events():
            if abs((t - now).total_seconds()) <= P["NEWS_BUFFER"] * 60:
                return True, title
    except Exception as ex:
        print("news error:", ex)
    return False, ""


def headlines():
    try:
        x = requests.get("https://news.google.com/rss/search?q=gold+price&hl=en-US&gl=US&ceid=US:en",
                         timeout=15).text
        return re.findall(r"<item>.*?<title>(.*?)</title>", x, re.S)[:3]
    except Exception:
        return []


# ---------------------------------------------------------------- 3) entry timer
def session_ok(t):
    return t.weekday() < 5 and P["SESSION_START"] <= t.hour < P["SESSION_END"]


def entry_timer(now, last_t):
    if not session_ok(now):
        return False, "خارج وقت الجلسة"
    if (now - (last_t + dt.timedelta(minutes=15))).total_seconds() > P["RUN_WINDOW"] * 60:
        return False, "فاتت لحظة إغلاق الشمعة"
    return True, "ok"


# ---------------------------------------------------------------- 4) exit planner
def plan_exit(side, entry, atr, min_stop=0.0):
    s = 1 if side == "BUY" else -1
    risk = max(P["SL_ATR"] * atr, min_stop * 1.05)
    return round(entry - s * risk, 2), round(entry + s * P["TP_R"] * risk, 2), risk


def trail(side, entry, sl, price, risk, atr):
    s = 1 if side == "BUY" else -1
    prof = (price - entry) * s
    if prof >= 1.5 * risk:
        new = price - s * atr
    elif prof >= 1.0 * risk:
        new = entry + s * 0.1 * risk
    else:
        return None
    return round(new, 2) if (new - sl) * s > 0.01 * risk else None


# ---------------------------------------------------------------- 5) Time Machine
def backtest(c):
    ind, trades, pos, per_day = build(c), [], None, {}
    for i in range(60, len(c) - 1):
        b = c[i]
        if pos:
            s = pos["s"]
            sl_hit = b["l"] <= pos["sl"] if s == 1 else b["h"] >= pos["sl"]
            tp_hit = b["h"] >= pos["tp"] if s == 1 else b["l"] <= pos["tp"]
            ex = None
            if sl_hit:
                ex = pos["sl"]            # الأسوأ أولًا
            elif tp_hit:
                ex = pos["tp"]
            elif not session_ok(b["t"]):
                ex = b["o"]
            else:
                ns = trail("BUY" if s == 1 else "SELL", pos["e"], pos["sl"], b["c"], pos["risk"], ind["atr"][i])
                if ns:
                    pos["sl"] = ns
            if ex is not None:
                trades.append(((ex - pos["e"]) * s - P["SPREAD"]) / pos["risk"])
                pos = None
        if pos is None:
            nxt = c[i + 1]
            day = nxt["t"].date()
            if not session_ok(nxt["t"]) or per_day.get(day, 0) >= P["MAX_TRADES"]:
                continue
            sig = chart_scanner(ind, c, i)
            if sig:
                sl, tp, risk = plan_exit(sig["side"], nxt["o"], sig["atr"])
                pos = dict(s=1 if sig["side"] == "BUY" else -1, e=nxt["o"], sl=sl, tp=tp, risk=risk)
                per_day[day] = per_day.get(day, 0) + 1
    return stats(trades)


def stats(tr):
    if not tr:
        return dict(n=0, win=0, total=0, pf=0, dd=0, avg=0)
    w = [x for x in tr if x > 0]
    ls = [x for x in tr if x <= 0]
    eq = peak = dd = 0
    for x in tr:
        eq += x; peak = max(peak, eq); dd = max(dd, peak - eq)
    return dict(n=len(tr), win=100 * len(w) / len(tr), total=sum(tr), avg=sum(tr) / len(tr),
                pf=(sum(w) / -sum(ls)) if ls and sum(ls) < 0 else 99, dd=dd)


def fmt(s):
    return (f"صفقات {s['n']} | ربح {s['win']:.0f}% | المجموع {s['total']:+.1f}R | "
            f"متوسط {s['avg']:+.2f}R | PF {s['pf']:.2f} | أقصى تراجع {s['dd']:.1f}R")


def cmd_backtest():
    cap = Capital()
    c = fetch_history(cap, int(_e("BT_PAGES", 3)))
    tg(f"⏪ Time Machine: {len(c)} شمعة ({c[0]['t']:%Y-%m-%d} → {c[-1]['t']:%Y-%m-%d})\n{fmt(backtest(c))}")


def cmd_grid():
    cap = Capital()
    c = fetch_history(cap, int(_e("BT_PAGES", 3)))
    base, res = dict(P), []
    for tp, m, sl, h1 in itertools.product([1.5, 2.0, 3.0], [2.0, 2.5, 3.0, 3.5], [1.0, 1.5, 2.0], [True, False]):
        P.update(TP_R=tp, ST_MULT=m, SL_ATR=sl, H1_FILTER=h1)
        s = backtest(c)
        if s["n"] >= 10:
            res.append((s["total"], tp, m, sl, h1, s))
    P.update(base)
    res.sort(key=lambda x: -x[0])
    out = ["🧪 أفضل 5 إعدادات (انتبه: قد تكون مبالغة في ملاءمة الماضي):"]
    for _, tp, m, sl, h1, s in res[:5]:
        out.append(f"TP_R={tp} ST_MULT={m} SL_ATR={sl} H1={h1}\n  {fmt(s)}")
    tg("\n".join(out) if res else "لا نتائج كافية (أقل من 10 صفقات لكل إعداد)")


# ---------------------------------------------------------------- 6) risk manager
def market_rules(cap):
    min_size, min_stop = 0.01, 0.0
    try:
        dr = cap.req("GET", f"/markets/{P['EPIC']}")["dealingRules"]
        min_size = float(dr["minDealSize"]["value"])
        min_stop = float(dr.get("minNormalStopOrLimitDistance", {}).get("value", 0) or 0)
    except Exception as ex:
        print("rules error:", ex)
    return min_size, min_stop


def risk_size(balance, risk, min_size):
    size = balance * P["RISK_PCT"] / 100 / risk
    size = round(math.floor(size / min_size) * min_size, 4)
    size = min(size, P["MAX_SIZE"])
    return size if size >= min_size else None


# ---------------------------------------------------------------- 7) budget manager
def account(cap):
    a = cap.req("GET", "/accounts")["accounts"][0]
    return float(a["balance"]["balance"])


def today_stats(cap, now):
    try:
        d = now.strftime("%Y-%m-%d")
        js = cap.req("GET", f"/history/transactions?from={d}T00:00:00&to={d}T23:59:59&type=TRADE")
        pnl, n = 0.0, 0
        for t in js.get("transactions", []):
            s = re.sub(r"[^0-9.\-]", "", str(t.get("profitAndLoss", "0")))
            pnl += float(s) if s not in ("", "-", ".") else 0.0
            n += 1
        return pnl, n
    except Exception as ex:
        print("stats error:", ex)
        return 0.0, 0


def budget_ok(balance, pnl, n):
    if balance < P["MIN_BALANCE"]:
        return False, "الرصيد أقل من الحد الأدنى"
    if pnl <= -balance * P["DAILY_LOSS_PCT"] / 100:
        return False, "وصلنا حد الخسارة اليومي"
    if n >= P["MAX_TRADES"]:
        return False, "وصلنا الحد الأقصى للصفقات اليوم"
    return True, "ok"


# ---------------------------------------------------------------- 8) order executor
def my_positions(cap):
    return [p["position"] for p in cap.req("GET", "/positions").get("positions", [])
            if p["market"]["epic"] == P["EPIC"]]


def execute(cap, side, size, sl, tp):
    if DRY_RUN:
        return "محاكاة (لم يُرسل أمر)"
    r = cap.req("POST", "/positions", json=dict(epic=P["EPIC"], direction=side, size=size,
                                                 stopLevel=sl, profitLevel=tp))
    conf = cap.req("GET", "/confirms/" + r.get("dealReference", ""))
    return f"{conf.get('dealStatus')} @ {conf.get('level')} {conf.get('reason', '')}"


def manage(cap, pos, c, now):
    side = pos["direction"]
    if not session_ok(now):
        if not DRY_RUN:
            cap.req("DELETE", "/positions/" + pos["dealId"])
        tg("🔚 إغلاق الصفقة بنهاية الجلسة")
        return
    atr = atr_series(c, 14)[-1]
    if atr is None or not pos.get("profitLevel") or not pos.get("stopLevel"):
        return
    risk = abs(pos["profitLevel"] - pos["level"]) / P["TP_R"]
    ns = trail(side, pos["level"], pos["stopLevel"], c[-1]["c"], risk, atr)
    if ns:
        if not DRY_RUN:
            cap.req("PUT", "/positions/" + pos["dealId"], json=dict(stopLevel=ns, profitLevel=pos["profitLevel"]))
        tg(f"🔒 نقل الوقف إلى {ns}")


# ---------------------------------------------------------------- 9) price alerts
def price_alerts(cap, now):
    levels = [float(x) for x in re.split(r"[,\s]+", P["ALERTS"]) if x]
    if not levels:
        return
    c5 = parse_candles(cap.req("GET", f"/prices/{P['EPIC']}?resolution=MINUTE_5&max=5"))
    if c5 and c5[-1]["t"] + dt.timedelta(minutes=5) > now:
        c5 = c5[:-1]
    if len(c5) < 2 or (now - (c5[-1]["t"] + dt.timedelta(minutes=5))).total_seconds() > P["RUN_WINDOW"] * 60:
        return
    prev, cur = c5[-2]["c"], c5[-1]["c"]
    for L in levels:
        if (prev - L) * (cur - L) < 0 or cur == L:
            tg(f"🔔 السعر عبر {L} {'صعودًا' if cur > prev else 'هبوطًا'} (الآن {cur:.2f})")


# ---------------------------------------------------------------- 10) earnings analyst
def earnings_digest():
    try:
        import yfinance as yf
    except Exception:
        return ""
    lines = []
    for tk in [x.strip() for x in P["EARNINGS_TICKERS"].split(",") if x.strip()]:
        try:
            t = yf.Ticker(tk)
            d = t.calendar.get("Earnings Date")
            line = f"{tk}: {d[0] if isinstance(d, list) and d else d}"
            try:
                ed = t.get_earnings_dates(limit=6).dropna(subset=["Reported EPS"]).iloc[0]
                line += f" | آخر مفاجأة EPS {ed['Surprise(%)']:+.1f}%"
            except Exception:
                pass
            lines.append(line)
        except Exception:
            continue
    return "\n".join(lines)


# ---------------------------------------------------------------- التشغيل
def report(cap, now):
    bal = account(cap)
    pnl, n = today_stats(cap, now)
    ev = []
    try:
        ev = [f"{t:%a %H:%M} UTC {title}" for t, title in sorted(econ_events())
              if 0 <= (t - now).total_seconds() <= 86400]
    except Exception:
        pass
    parts = [f"📊 تقرير اليوم\nالرصيد: {bal:.2f}\nأرباح/خسائر اليوم: {pnl:+.2f} ({n} صفقة)"]
    if ev:
        parts.append("أخبار قوية خلال 24 ساعة:\n" + "\n".join(ev))
    h = headlines()
    if h:
        parts.append("عناوين الذهب:\n" + "\n".join("• " + x for x in h))
    e = earnings_digest()
    if e:
        parts.append("أرباح شركات الذهب:\n" + e)
    tg("\n\n".join(parts))


def try_entry(cap, c_closed, c_live, now):
    ok, why = entry_timer(now, c_closed[-1]["t"])
    if not ok:
        print(why)
        return
    sig = chart_scanner(build(c_closed), c_closed, len(c_closed) - 1)
    if not sig:
        print("لا توجد إشارة")
        return
    side = sig["side"]
    head = f"{'🟢 شراء' if side == 'BUY' else '🔴 بيع'} {P['EPIC']} | نقاط {sig['score']} | " + "، ".join(sig["why"])
    bal = account(cap)
    pnl, n = today_stats(cap, now)
    ok, why = budget_ok(bal, pnl, n)
    if not ok:
        tg(f"⛔ {head}\nرُفضت: {why}")
        return
    blocked, title = news_blackout(now)
    if blocked:
        tg(f"⛔ {head}\nرُفضت: خبر قوي قريب ({title})")
        return
    min_size, min_stop = market_rules(cap)
    entry = c_live[-1]["c"]
    sl, tp, risk = plan_exit(side, entry, sig["atr"], min_stop)
    size = risk_size(bal, risk, min_size)
    if not size:
        tg(f"⛔ {head}\nرُفضت: المخاطرة لا تسمح بأصغر حجم")
        return
    res = execute(cap, side, size, sl, tp)
    tg(f"{head}\nدخول ~{entry:.2f} | وقف {sl} | هدف {tp} | حجم {size}\n{res}")


def run():
    now = utcnow()
    cap = Capital()
    price_alerts(cap, now)
    live = fetch_candles(cap, 400)
    closed = closed_only(live, now)
    if len(closed) < 100:
        print("بيانات غير كافية")
        return
    pos = my_positions(cap)
    if pos:
        manage(cap, pos[0], live, now)
    else:
        try_entry(cap, closed, live, now)
    if now.hour == P["REPORT_HOUR"] and now.minute < P["RUN_WINDOW"]:
        report(cap, now)


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    if cmd == "report":
        report(Capital(), utcnow())
    elif cmd == "backtest":
        cmd_backtest()
    elif cmd == "grid":
        cmd_grid()
    else:
        run()
