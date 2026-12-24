"""Intraday Discord Alert Checker (check_alerts_v3.py) — Automated Volume-Pace Gate + US Market-Hours Gate.

Why yfinance instead of Massive API here?
  Massive Free Basic provides EOD data ONLY (no live/intraday quotes).
  This script fetches live intraday prices and cumulative volume via yfinance
  (fast_info / 1m-5m bars / 20D daily history excluding today) and fails loudly or
  skips cleanly if live data is unavailable — never falls back to stale/fake prices or volume.

Automated Breakout Volume-Pace Check (added in v3):
  For WATCHING cards crossing price >= entry_trigger:
    1. Fetches today's cumulative intraday volume so far (1m/5m bars or fast_info["last_volume"]).
    2. Fetches 20-day average full-day volume from yfinance daily history (strictly excluding today).
    3. Computes elapsed fraction of today's regular ET session (390 min normal, 210 min early-close;
       clamped to >= 5 min so opening minutes never divide by zero).
    4. projected_vol = today_vol / elapsed_fraction ; vol_pace = projected_vol / avg_20d_vol.
    5. Fires BREAKOUT_TRIGGER ONLY when vol_pace >= MIN_BREAKOUT_VOL_PACE (default: 1.5).
       Suppresses weak-volume breakouts and logs clearly; never fakes a pass on missing volume.

Market-Hours Gate (preserved from v2):
  Exits 0 cleanly (clear skip message, zero Discord pings) when outside NYSE regular
  trading hours in America/New_York:
    - Weekends (Saturday / Sunday)
    - Major NYSE full-day holidays (New Year's Day, MLK Day, Presidents' Day, Good Friday,
      Memorial Day, Juneteenth, Independence Day, Labor Day, Thanksgiving, Christmas Day)
    - Before 9:30 AM ET or at/after 4:00 PM ET (1:00 PM ET on NYSE early-close days:
      Black Friday, weekday Dec 24 Christmas Eve, and weekday July 3 when July 4 is Tue-Fri)
  Set FORCE_RUN=1 to bypass the market-hours gate (e.g. manual workflow_dispatch tests).

Bug Fix (preserved from v1/v2):
  STOP HIT alerts ONLY fire when status IN ("OPEN", "ENTERED") AND stop is not None and price <= stop.
  WATCHING cards NEVER trigger STOP HIT alerts.

Required Environment Variables (when gate allows execution):
  DISCORD_WEBHOOK_URL     - Discord webhook URL from GitHub Secrets (never hardcoded).

Optional Environment Variables:
  MIN_BREAKOUT_VOL_PACE   - Minimum projected relative volume pace for BREAKOUT_TRIGGER (default: "1.5").
  FORCE_RUN               - Set to "1" to bypass the US market-hours gate (default: off).
  INPUT_PATH              - Path to screener_results.json (default: "screener_results.json").
  ALERTS_SENT_PATH        - Dedup state file (default: "alerts_sent.json").
"""

from __future__ import annotations

import datetime
import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import yfinance as yf

ET_TZ = ZoneInfo("America/New_York")
MARKET_OPEN_ET = datetime.time(9, 30)
MARKET_CLOSE_ET = datetime.time(16, 0)
EARLY_CLOSE_ET = datetime.time(13, 0)
NORMAL_SESSION_MINUTES = 390
EARLY_CLOSE_SESSION_MINUTES = 210
MIN_ELAPSED_MINUTES = 5.0


# ---------------------------------------------------------------------------
# NYSE Calendar & Regular Market-Hours Gate (Pure stdlib, zero external deps)
# ---------------------------------------------------------------------------
def _observed_holiday(d: datetime.date) -> datetime.date:
    """Standard US weekend-observed rule: Sat -> Fri, Sun -> Mon."""
    if d.weekday() == 5:  # Saturday
        return d - datetime.timedelta(days=1)
    if d.weekday() == 6:  # Sunday
        return d + datetime.timedelta(days=1)
    return d


def _nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> datetime.date:
    """Return the n-th (1-indexed) occurrence of `weekday` (0=Mon..6=Sun) in (year, month)."""
    first = datetime.date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + datetime.timedelta(days=offset + 7 * (n - 1))


def _last_weekday_of_month(year: int, month: int, weekday: int) -> datetime.date:
    """Return the last occurrence of `weekday` (0=Mon..6=Sun) in (year, month)."""
    if month == 12:
        next_month = datetime.date(year + 1, 1, 1)
    else:
        next_month = datetime.date(year, month + 1, 1)
    last_day = next_month - datetime.timedelta(days=1)
    offset = (last_day.weekday() - weekday) % 7
    return last_day - datetime.timedelta(days=offset)


def _easter_sunday(year: int) -> datetime.date:
    """Anonymous Gregorian (Meeus/Jones/Butcher) algorithm for Easter Sunday."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    ell = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * ell) // 451
    month = (h + ell - 7 * m + 114) // 31
    day = ((h + ell - 7 * m + 114) % 31) + 1
    return datetime.date(year, month, day)


def nyse_holidays(year: int) -> Dict[datetime.date, str]:
    """Return full-day NYSE holiday dates mapped to their holiday names for `year`."""
    holidays: Dict[datetime.date, str] = {}

    # New Year's Day (per NYSE Rule 7.2: Sun -> Mon; Sat is not observed on prior Dec 31)
    nyd = datetime.date(year, 1, 1)
    if nyd.weekday() == 6:
        holidays[nyd + datetime.timedelta(days=1)] = "New Year's Day (observed)"
    elif nyd.weekday() < 5:
        holidays[nyd] = "New Year's Day"

    holidays[_nth_weekday_of_month(year, 1, 0, 3)] = "Martin Luther King, Jr. Day"
    holidays[_nth_weekday_of_month(year, 2, 0, 3)] = "Washington's Birthday (Presidents' Day)"
    holidays[_easter_sunday(year) - datetime.timedelta(days=2)] = "Good Friday"
    holidays[_last_weekday_of_month(year, 5, 0)] = "Memorial Day"

    juneteenth = _observed_holiday(datetime.date(year, 6, 19))
    holidays[juneteenth] = "Juneteenth National Independence Day"

    july4 = _observed_holiday(datetime.date(year, 7, 4))
    holidays[july4] = "Independence Day"

    holidays[_nth_weekday_of_month(year, 9, 0, 1)] = "Labor Day"

    thanksgiving = _nth_weekday_of_month(year, 11, 3, 4)
    holidays[thanksgiving] = "Thanksgiving Day"

    xmas = _observed_holiday(datetime.date(year, 12, 25))
    holidays[xmas] = "Christmas Day"

    return holidays


def nyse_early_close_days(year: int) -> Dict[datetime.date, str]:
    """Return NYSE 1:00 PM ET early-close dates mapped to their descriptions for `year`."""
    full_holidays = nyse_holidays(year)
    early: Dict[datetime.date, str] = {}

    # Day after Thanksgiving (Black Friday)
    thanksgiving = _nth_weekday_of_month(year, 11, 3, 4)
    black_friday = thanksgiving + datetime.timedelta(days=1)
    if black_friday.weekday() < 5 and black_friday not in full_holidays:
        early[black_friday] = "Day after Thanksgiving (Early Close 1:00 PM ET)"

    # July 3 when July 4 falls on Tue-Fri (so July 3 is a weekday)
    july4_raw = datetime.date(year, 7, 4)
    if july4_raw.weekday() in (1, 2, 3, 4):
        july3 = datetime.date(year, 7, 3)
        if july3 not in full_holidays:
            early[july3] = "July 3 Independence Day Eve (Early Close 1:00 PM ET)"

    # Christmas Eve (Dec 24) when weekday and not already a full-day holiday
    dec24 = datetime.date(year, 12, 24)
    if dec24.weekday() < 5 and dec24 not in full_holidays:
        early[dec24] = "Christmas Eve (Early Close 1:00 PM ET)"

    return early


def check_market_hours(
    now_et: Optional[datetime.datetime] = None,
    force_run: bool = False,
) -> Tuple[bool, str]:
    """Return (should_run, reason) for the NYSE regular market-hours gate."""
    if force_run:
        return True, "FORCE_RUN=1 enabled — bypassing US regular market-hours gate."

    if now_et is None:
        current = datetime.datetime.now(ET_TZ)
    elif now_et.tzinfo is None:
        current = now_et.replace(tzinfo=ET_TZ)
    else:
        current = now_et.astimezone(ET_TZ)

    today = current.date()
    t = current.time()
    ts_str = current.strftime("%Y-%m-%d %H:%M ET")

    if today.weekday() >= 5:
        return False, f"SKIP | Market closed (weekend: {current.strftime('%A')} {ts_str})."

    holidays = nyse_holidays(today.year)
    if today in holidays:
        return False, f"SKIP | Market closed (NYSE holiday: {holidays[today]}, {ts_str})."

    early_days = nyse_early_close_days(today.year)
    if today in early_days:
        close_time = EARLY_CLOSE_ET
        close_label = "1:00 PM ET (early close)"
    else:
        close_time = MARKET_CLOSE_ET
        close_label = "4:00 PM ET"

    if t < MARKET_OPEN_ET:
        return False, f"SKIP | Market closed (pre-market before 9:30 AM ET; now {ts_str})."
    if t >= close_time:
        return False, f"SKIP | Market closed (after {close_label}; now {ts_str})."

    return True, f"OPEN | US regular market hours active ({ts_str}, closes {close_label})."


# ---------------------------------------------------------------------------
# Pure Volume-Pace Math Helpers (Zero Fake/Fallback Values)
# ---------------------------------------------------------------------------
def session_elapsed_fraction(
    now_et: Optional[datetime.datetime] = None,
) -> Tuple[float, float, int]:
    """Return (elapsed_fraction, clamped_elapsed_minutes, session_minutes) for today's ET session.
    Normal session: 390 min (9:30 AM–4:00 PM ET). Early close: 210 min (9:30 AM–1:00 PM ET).
    Clamps elapsed_minutes to [5.0, session_minutes] so opening minutes never divide by zero."""
    if now_et is None:
        current = datetime.datetime.now(ET_TZ)
    elif now_et.tzinfo is None:
        current = now_et.replace(tzinfo=ET_TZ)
    else:
        current = now_et.astimezone(ET_TZ)

    today = current.date()
    early_days = nyse_early_close_days(today.year)
    session_minutes = EARLY_CLOSE_SESSION_MINUTES if today in early_days else NORMAL_SESSION_MINUTES

    open_dt = datetime.datetime.combine(today, MARKET_OPEN_ET, tzinfo=ET_TZ)
    raw_elapsed = (current - open_dt).total_seconds() / 60.0
    clamped_elapsed = max(MIN_ELAPSED_MINUTES, min(float(session_minutes), raw_elapsed))
    fraction = clamped_elapsed / float(session_minutes)
    return fraction, clamped_elapsed, session_minutes


def compute_vol_pace(today_vol: float, avg_20d_vol: float, elapsed_fraction: float) -> float:
    """Compute projected full-day relative volume pace = (today_vol / elapsed_fraction) / avg_20d_vol.
    Raises ValueError on missing/non-positive inputs — never fakes a pass."""
    if today_vol is None or today_vol <= 0:
        raise ValueError(f"Invalid today_vol ({today_vol}); must be > 0.")
    if avg_20d_vol is None or avg_20d_vol <= 0:
        raise ValueError(f"Invalid avg_20d_vol ({avg_20d_vol}); must be > 0.")
    if elapsed_fraction is None or elapsed_fraction <= 0 or elapsed_fraction > 1.0:
        raise ValueError(f"Invalid elapsed_fraction ({elapsed_fraction}); must be in (0, 1].")
    projected_vol = float(today_vol) / float(elapsed_fraction)
    return round(projected_vol / float(avg_20d_vol), 2)


# ---------------------------------------------------------------------------
# Environment / State / Live Quote & Volume Helpers
# ---------------------------------------------------------------------------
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


def fetch_live_price(ticker: str, tkr: Optional[Any] = None) -> float:
    """Fetch live intraday price from yfinance. Fail loudly if unavailable or non-positive."""
    tkr = tkr if tkr is not None else yf.Ticker(ticker)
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


def fetch_live_vol_pace(
    ticker: str,
    tkr: Optional[Any] = None,
    now_et: Optional[datetime.datetime] = None,
) -> float:
    """Fetch today's cumulative intraday volume and 20D avg full-day volume (strictly excluding today)
    from yfinance and return projected relative volume pace. Raises RuntimeError if unavailable."""
    tkr = tkr if tkr is not None else yf.Ticker(ticker)
    current_et = (
        datetime.datetime.now(ET_TZ)
        if now_et is None
        else (now_et.replace(tzinfo=ET_TZ) if now_et.tzinfo is None else now_et.astimezone(ET_TZ))
    )
    today_et = current_et.date()

    # 1) Today's cumulative intraday volume so far
    today_vol: Optional[float] = None
    try:
        fi = getattr(tkr, "fast_info", None)
        if fi is not None:
            lv = fi.get("last_volume") if isinstance(fi, dict) else getattr(fi, "last_volume", None)
            if lv is not None and float(lv) > 0:
                today_vol = float(lv)
    except Exception:
        today_vol = None

    if today_vol is None:
        for interval in ("1m", "5m"):
            try:
                intraday = tkr.history(period="1d", interval=interval)
                if intraday is not None and not intraday.empty and "Volume" in intraday.columns:
                    vol_sum = float(intraday["Volume"].dropna().sum())
                    if vol_sum > 0:
                        today_vol = vol_sum
                        break
            except Exception:
                continue

    # 2) 20-day average full-day volume strictly excluding today's partial session
    daily = tkr.history(period="45d", interval="1d")
    if daily is None or daily.empty or "Volume" not in daily.columns:
        raise RuntimeError(f"FATAL: Could not retrieve daily volume history for {ticker} via yfinance.")

    prior_vols: List[float] = []
    for idx, val in daily["Volume"].items():
        bar_date = idx.date() if hasattr(idx, "date") else None
        if bar_date is not None and bar_date >= today_et:
            continue
        try:
            fval = float(val)
            if fval > 0:
                prior_vols.append(fval)
        except (TypeError, ValueError):
            continue

    if len(prior_vols) < 20:
        raise RuntimeError(
            f"FATAL: Only {len(prior_vols)} prior full trading days of volume for {ticker} (need >= 20)."
        )
    avg_20d_vol = sum(prior_vols[-20:]) / 20.0

    # 3) Fallback to today's daily bar volume if intraday bars / fast_info had none
    if today_vol is None:
        for idx, val in daily["Volume"].items():
            bar_date = idx.date() if hasattr(idx, "date") else None
            if bar_date == today_et:
                try:
                    fval = float(val)
                    if fval > 0:
                        today_vol = fval
                        break
                except (TypeError, ValueError):
                    continue

    if today_vol is None or today_vol <= 0:
        raise RuntimeError(f"FATAL: Could not retrieve live cumulative volume for {ticker} today via yfinance.")

    elapsed_fraction, _, _ = session_elapsed_fraction(current_et)
    return compute_vol_pace(today_vol, avg_20d_vol, elapsed_fraction)


def post_discord(webhook_url: str, message: str) -> None:
    payload = json.dumps({"content": message}).encode("utf-8")
    req = urllib.request.Request(
        webhook_url,
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "QullamaggieAlerts/3.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            if resp.status >= 300:
                raise RuntimeError(f"Discord webhook HTTP {resp.status}")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="ignore")[:200]
        raise RuntimeError(f"Discord webhook HTTP {exc.code}: {body}") from exc


def evaluate_alert(
    rec: Dict[str, Any],
    price: float,
    vol_pace: Optional[float] = None,
    min_vol_pace: float = 1.5,
) -> List[Tuple[str, str]]:
    """Pure alert evaluation logic (easy to unit-test).
    Returns list of (alert_type, message_text).
    WATCHING breakout alerts ONLY fire when vol_pace is present AND >= min_vol_pace."""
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
        trig = float(entry_trigger)
        if vol_pace is None:
            print(f"SKIP {ticker}: price {price:.2f} >= pivot {trig:.2f}, but live vol pace unavailable — held back.")
        elif vol_pace < min_vol_pace:
            print(
                f"SKIP {ticker}: price {price:.2f} >= pivot {trig:.2f}, "
                f"but vol pace {vol_pace:.2f}x < {min_vol_pace:.2f}x min"
            )
        else:
            stop_txt = f" | Hard stop ${float(stop):.2f}" if stop is not None else ""
            alerts.append((
                "BREAKOUT_TRIGGER",
                f"🚀 **BREAKOUT TRIGGER**: `{ticker}` @ **${price:.2f}** >= pivot **${trig:.2f}**"
                f"{stop_txt} | **Vol pace: {vol_pace:.1f}x avg**",
            ))

    return alerts


def main() -> int:
    try:
        # Strict US regular market-hours gate right at startup (exits 0 cleanly when closed)
        force_run = os.environ.get("FORCE_RUN", "").strip() == "1"
        now_et = datetime.datetime.now(ET_TZ)
        should_run, gate_reason = check_market_hours(now_et=now_et, force_run=force_run)
        if not should_run:
            print(gate_reason)
            return 0
        print(gate_reason)

        webhook_url = require_env("DISCORD_WEBHOOK_URL")
        min_vol_pace = float(os.environ.get("MIN_BREAKOUT_VOL_PACE", "1.5"))
        input_path = os.environ.get("INPUT_PATH", "screener_results.json")
        sent_path = os.environ.get("ALERTS_SENT_PATH", "alerts_sent.json")

        raw = load_json(input_path)
        records = raw.get("setups", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else None)
        if records is None:
            raise RuntimeError(f"FATAL: Invalid schema in {input_path} (expected object with 'setups' or JSON array).")

        sent = load_sent_state(sent_path)
        today_str = now_et.date().isoformat()
        new_sent = dict(sent)
        sent_count = 0

        for rec in records:
            ticker = str(rec.get("ticker") or "").upper().strip()
            status = str(rec.get("status") or "").upper().strip()
            if not ticker or status not in ("WATCHING", "OPEN", "ENTERED"):
                continue

            tkr = yf.Ticker(ticker)
            price = fetch_live_price(ticker, tkr=tkr)

            vol_pace: Optional[float] = None
            entry_trigger = rec.get("entry_trigger")
            if status == "WATCHING" and entry_trigger is not None and price >= float(entry_trigger):
                try:
                    vol_pace = fetch_live_vol_pace(ticker, tkr=tkr, now_et=now_et)
                except Exception as exc:
                    print(f"SKIP {ticker}: volume-pace lookup failed ({exc})")
                    vol_pace = None

            triggered = evaluate_alert(rec, price, vol_pace=vol_pace, min_vol_pace=min_vol_pace)
            for alert_type, msg in triggered:
                dedup_key = f"{today_str}:{ticker}:{alert_type}"
                if dedup_key in new_sent:
                    continue
                post_discord(webhook_url, msg)
                new_sent[dedup_key] = datetime.datetime.now(datetime.timezone.utc).isoformat()
                sent_count += 1
                vp_txt = f" | vol_pace={vol_pace:.2f}x" if vol_pace is not None else ""
                print(f"SENT | {dedup_key} | price=${price:.2f}{vp_txt}")

        if sent_count > 0:
            save_sent_state(sent_path, new_sent)
        print(f"OK | checked={len(records)} records | sent={sent_count} alerts | min_vol_pace={min_vol_pace:.2f}x")
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())