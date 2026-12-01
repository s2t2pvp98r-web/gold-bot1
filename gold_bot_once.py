"""
Gold SMA-crossover bot, ONE-SHOT version for GitHub Actions.
Each run: log in, read candles, check for a fresh crossover, act, exit.
Keys come from environment variables (GitHub Secrets), never from the code.
Educational code, no profit guarantee. DEMO account only.
"""
import os
import sys
import requests

EPIC = "GOLD"                  # verify with GET /api/v1/markets?searchTerm=gold
RESOLUTION = "MINUTE_15"
FAST, SLOW = 20, 50
SIZE = float(os.getenv("SIZE", "0.1"))
STOP_LOSS_PCT = 0.5
DRY_RUN = os.getenv("DRY_RUN", "true").lower() != "false"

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


def main():
    login()
    closes = get_closes()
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

    api("POST", "/api/v1/positions", json={
        "epic": EPIC,
        "direction": sig,
        "size": SIZE,
        "stopDistance": round(price * STOP_LOSS_PCT / 100, 2),
    })
    notify("Order placed (demo).")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        notify(f"Error: {e}")
        sys.exit(1)
