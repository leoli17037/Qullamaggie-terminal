"""Check entry triggers and stop losses in screener_results.json and alert via Discord."""
import datetime
import json
import os
import urllib.request
import pandas as pd
import yfinance as yf

DISCORD_WEBHOOK = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
WATCH_FILE = "screener_results.json"
STATE_FILE = "alerts_sent.json"


def send_discord(title, message):
    if not DISCORD_WEBHOOK:
        print(f"[NO WEBHOOK SET] {title}: {message}")
        return
    payload = json.dumps({"content": f"**{title}**\n{message}"}).encode("utf-8")
    req = urllib.request.Request(
        DISCORD_WEBHOOK,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "QullamaggieAlerts/1.0",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        print(f"Discord alert sent ({resp.status}): {title}")


def load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"Could not read {path}: {e}")
        return default


def get_latest_price(ticker):
    df = yf.download(ticker, period="2d", interval="5m", progress=False, auto_adjust=True)
    if df is None or len(df) == 0:
        df = yf.download(ticker, period="5d", interval="1d", progress=False, auto_adjust=True)
    if df is None or len(df) == 0:
        return None
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    return float(df["Close"].iloc[-1])


def main():
    raw = load_json(WATCH_FILE, [])
    items = raw.get("setups", []) if isinstance(raw, dict) else raw
    if not isinstance(items, list) or not items:
        print("No setups found in screener_results.json.")
        return

    sent = load_json(STATE_FILE, {})
    today = str(datetime.date.today())

    for item in items:
        ticker = str(item.get("ticker", "")).strip().upper()
        if not ticker:
            continue

        status = str(item.get("status", "WATCHING")).upper()
        trig = item.get("entry_trigger")
        stop = item.get("stop_loss")

        price = get_latest_price(ticker)
        if price is None:
            print(f"{ticker}: no price data returned")
            continue
        print(f"{ticker}: ${price:.2f} (trigger={trig}, stop={stop}, status={status})")

        if status == "WATCHING" and trig is not None and price >= float(trig):
            key = f"{today}:{ticker}:ENTRY:{float(trig):.2f}"
            if key not in sent:
                stop_txt = f"${float(stop):.2f}" if stop is not None else "N/A"
                send_discord(
                    f"ENTRY TRIGGERED: {ticker}",
                    f"Price: ${price:.2f} | Trigger: ${float(trig):.2f} | Stop: {stop_txt}",
                )
                sent[key] = today

        if status in ("OPEN", "ENTERED") and stop is not None and price <= float(stop):
            key = f"{today}:{ticker}:STOP:{float(stop):.2f}"
            if key not in sent:
                send_discord(
                    f"STOP HIT: {ticker}",
                    f"Price: ${price:.2f} | Stop Loss: ${float(stop):.2f}",
                )
                sent[key] = today

    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(sent, f, indent=2)


if __name__ == "__main__":
    main()
