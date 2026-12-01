"""
Gold SMA-crossover bot, ONE-SHOT version for GitHub Actions (v4).

Every order now carries BOTH a stop loss and a take profit, so Capital.com
closes the position automatically in either case.

MODE (env var):
  normal      check for a fresh crossover and act (default)
  heartbeat   send a status message to Telegram, no trading logic
  test_trade  open and immediately close one tiny DEMO position

Keys come from environment variables (GitHub Secrets), never from the code.
Educational code, no profit guarantee. DEMO account only.
"""
import os
import sys
import time
import requests

EPIC = "GOLD"                  # verify with GET /api/v1/markets?searchTerm=gold
RESOLUTION = "MINUTE_15"
FAST, SLOW = 20, 50
SIZE = float(os.getenv("SIZE", "0.1"))
STOP_LOSS_PCT = float(os.getenv("STOP_LOSS_PCT", "0.5"))
TAKE_PROFIT_PCT = float(os.getenv("TAKE_PROFIT_PCT", "1.0"))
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


def get_closes():
    data = api("GET", PRICES_PATH,
               params={"resolution": RESOLUTION, "max": SLOW + 6})
    candles = data["prices"][:-1]            # drop the still-open candle
    return [(c["closePrice"]["bid"] + c["closePrice"]["ask"]) / 2
            for c in candles]


def sma(values, n):
    return sum(values[-n:]) / n


def signal(closes):
    """'BUY' / 'SELL' only if the crossover happened on the latest candle."""
    prev = closes[:-1]
    f0, s0 = sma(prev, FAST), sma(prev, SLOW)
    f1, s1 = sma(closes, FAST), sma(closes, SLOW)
    if f0 <= s0 and f1 > s1:
        return "BUY"
    if f0 >= s0 and f1 < s1:
        return "SELL"
    return None


def order_body(direction, price):
    return {
        "epic": EPIC,
        "direction": direction,
        "size": SIZE,
        "stopDistance": round(price * STOP_LOSS_PCT / 100, 2),
        "profitDistance": round(price * TAKE_PROFIT_PCT / 100, 2),
    }


def heartbeat(closes):
    f, s = sma(closes, FAST), sma(closes, SLOW)
    trend = "up" if f > s else "down"
    notify(f"Bot alive | {EPIC} {closes[-1]:.2f} | "
           f"SMA{FAST} {f:.2f} / SMA{SLOW} {s:.2f} ({trend}) | "
           f"SL {STOP_LOSS_PCT}% TP {TAKE_PROFIT_PCT}% | dry_run={DRY_RUN}")


def find_position_id(ref, conf):
    """Find the id of the position we just opened, using the real list of
    open positions (the confirm id is not always the position id)."""
    ids = [d.get("dealId") for d in conf.get("affectedDeals", [])]
    if conf.get("dealId"):
        ids.append(conf["dealId"])
    positions = api("GET", "/api/v1/positions").get("positions", [])
    for p in positions:
        if p["position"].get("dealId") in ids:
            return p["position"]["dealId"]
    for p in positions:
        if p["position"].get("dealReference") == ref:
            return p["position"]["dealId"]
    return None


def test_trade():
    """Open then close one tiny position on the DEMO account."""
    assert "demo-api" in BASE, "test_trade is only allowed on the DEMO server"
    price = get_closes()[-1]
    ref = api("POST", "/api/v1/positions",
              json=order_body("BUY", price))["dealReference"]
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
    notify(f"Test trade OK (demo): opened with SL+TP and closed "
           f"{SIZE} {EPIC} @ about {price:.2f}")


def main():
    login()
    if MODE == "test_trade":
        test_trade()
        return

    closes = get_closes()
    if MODE == "heartbeat":
        heartbeat(closes)
        return

    sig = signal(closes)
    if not sig:
        print("No signal.")
        return

    price = closes[-1]
    notify(f"Signal {sig} {EPIC} @ {price:.2f} (dry_run={DRY_RUN})")
    if DRY_RUN:
        return

    positions = [p for p in api("GET", "/api/v1/positions").get("positions", [])
                 if p["market"]["epic"] == EPIC]
    # Guard against double runs on the same candle
    if any(p["position"]["direction"] == sig for p in positions):
        print("Already in this direction, skipping.")
        return
    for p in positions:
        api("DELETE", f"/api/v1/positions/{p['position']['dealId']}")

    api("POST", "/api/v1/positions", json=order_body(sig, price))
    notify(f"Order placed (demo) with SL {STOP_LOSS_PCT}% / "
           f"TP {TAKE_PROFIT_PCT}%.")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        notify(f"Error: {e}")
        sys.exit(1)
