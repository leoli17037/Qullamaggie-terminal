"""Intraday Discord Alert Checker (check_alerts.py) — Zero Fake Data, False STOP HIT Fixed.

Why yfinance instead of Massive API here?
  Massive Free Basic provides EOD data ONLY (no live/intraday quotes).
  This script fetches live intraday prices via yfinance (fast_info / 1m-5m bars)
  and fails loudly if a live quote is unavailable/empty — never falls back to stale/fake prices.

Bug Fix:
  STOP HIT alerts ONLY fire when status IN ("OPEN", "ENTERED") AND stop is not None and price <= stop.
  WATCHING cards NEVER trigger STOP HIT alerts.

Required Environment Variables:
  DISCORD_WEBHOOK_URL   - Discord webhook URL from GitHub Secrets (never hardcoded).

Optional Environment Variables:
  INPUT_PATH            - Path to screener_results.json (default: "screener_results.json").
  ALERTS_SENT_PATH      - Dedup state file (default: "alerts_sent.json").
"""

from __future__ import annotations

import datetime
import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

import yfinance as yf


def require_env(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        raise RuntimeError(f"FATAL: Required environment variable {name} is missing or empty.")
    return val


def load_json(path: str) -> Any:
    if not os.path.exists(path):
        raise RuntimeError(f"FATAL: Required file not found: {path}")
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def load_sent_state(path: str) -> Dict[str, str]:
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, dict) else {}


def save_sent_state(path: str, sent: Dict[str, str]) -> None:
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(sent, f, indent=2, sort_keys=True)
    os.replace(tmp, path)


def fetch_live_price(ticker: str) -> float:
    """Fetch live intraday price from yfinance. Fail loudly if unavailable or non-positive."""
    tkr = yf.Ticker(ticker)
    price: Optional[float] = None

    # 1) Try fast_info.last_price
    try:
        fi = getattr(tkr, "fast_info", None)
        if fi is not None:
            lp = fi.get("last_price") if isinstance(fi, dict) else getattr(fi, "last_price", None)
            if lp is not None and float(lp) > 0:
                price = float(lp)
    except Exception:
        price = None

    # 2) Try live 1m / 5m intraday bars for today if fast_info lacked a price
    if price is None:
        for interval in ("1m", "5m"):
            try:
                hist = tkr.history(period="1d", interval=interval)
                if hist is not None and not hist.empty and "Close" in hist.columns:
                    val = float(hist["Close"].dropna().iloc[-1])
                    if val > 0:
                        price = val
                        break
            except Exception:
                continue

    if price is None or price <= 0:
        raise RuntimeError(f"FATAL: Could not retrieve live intraday quote for {ticker} via yfinance.")
    return round(price, 2)


def post_discord(webhook_url: str, message: str) -> None:
    payload = json.dumps({"content": message}).encode("utf-8")
    req = urllib.request.Request(
        webhook_url,
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "QullamaggieAlerts/2.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            if resp.status >= 300:
                raise RuntimeError(f"Discord webhook HTTP {resp.status}")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="ignore")[:200]
        raise RuntimeError(f"Discord webhook HTTP {exc.code}: {body}") from exc


def evaluate_alert(rec: Dict[str, Any], price: float) -> List[Tuple[str, str]]:
    """Pure alert evaluation logic (easy to unit-test).
    Returns list of (alert_type, message_text)."""
    ticker = str(rec.get("ticker") or "").upper().strip()
    status = str(rec.get("status") or "").upper().strip()
    alerts: List[Tuple[str, str]] = []

    stop = rec.get("stop_loss")
    entry_trigger = rec.get("entry_trigger")
    target_1 = rec.get("target_1")

    # BUG FIX: STOP HIT fires ONLY on active OPEN/ENTERED positions — NEVER on WATCHING cards!
    if status in ("OPEN", "ENTERED") and stop is not None and price <= float(stop):
        alerts.append((
            "STOP_HIT",
            f"🛑 **STOP HIT**: `{ticker}` @ **${price:.2f}** (hard stop **${float(stop):.2f}**, status: `{status}`)",
        ))

    if status in ("OPEN", "ENTERED") and target_1 is not None and price >= float(target_1):
        alerts.append((
            "TP1_HIT",
            f"🎯 **TP1 HIT (2R)**: `{ticker}` @ **${price:.2f}** (TP1 **${float(target_1):.2f}**) — consider 1/3 partial & move stop to BE.",
        ))

    if status == "WATCHING" and entry_trigger is not None and price >= float(entry_trigger):
        stop_txt = f" | Hard stop ${float(stop):.2f}" if stop is not None else ""
        alerts.append((
            "BREAKOUT_TRIGGER",
            f"🚀 **BREAKOUT TRIGGER**: `{ticker}` @ **${price:.2f}** >= pivot **${float(entry_trigger):.2f}**{stop_txt} (check >=1.5x–2.0x vol pace).",
        ))

    return alerts


def main() -> int:
    try:
        webhook_url = require_env("DISCORD_WEBHOOK_URL")
        input_path = os.environ.get("INPUT_PATH", "screener_results.json")
        sent_path = os.environ.get("ALERTS_SENT_PATH", "alerts_sent.json")

        raw = load_json(input_path)
        records = raw.get("setups", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else None)
        if records is None:
            raise RuntimeError(f"FATAL: Invalid schema in {input_path} (expected object with 'setups' or JSON array).")

        sent = load_sent_state(sent_path)
        today_str = datetime.date.today().isoformat()
        new_sent = dict(sent)
        sent_count = 0

        for rec in records:
            ticker = str(rec.get("ticker") or "").upper().strip()
            status = str(rec.get("status") or "").upper().strip()
            if not ticker or status not in ("WATCHING", "OPEN", "ENTERED"):
                continue

            price = fetch_live_price(ticker)
            triggered = evaluate_alert(rec, price)
            for alert_type, msg in triggered:
                dedup_key = f"{today_str}:{ticker}:{alert_type}"
                if dedup_key in new_sent:
                    continue
                post_discord(webhook_url, msg)
                new_sent[dedup_key] = datetime.datetime.now(datetime.timezone.utc).isoformat()
                sent_count += 1
                print(f"SENT | {dedup_key} | price=${price:.2f}")

        if sent_count > 0:
            save_sent_state(sent_path, new_sent)
        print(f"OK | checked={len(records)} records | sent={sent_count} alerts")
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())