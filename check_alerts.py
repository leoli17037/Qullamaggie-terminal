"""Intraday Discord Alert Checker (check_alerts_v4.py) — Union Watchlist + "Since Last Check" Trigger Scan.

Features (all zero fake/fallback data):
  1. Monitors the UNION of active_watchlist.json (watching + any OPEN/ENTERED trades)
     AND screener_results.json (deduped by ticker; active_watchlist.json takes precedence).
  2. Tracks last_checked_at (ISO UTC) inside alerts_sent.json and scans real yfinance 5m
     intraday bars since last_checked_at (clamped to max 5 days back) so intraday touches
     (high >= entry_trigger, low <= stop_loss, high >= target_1/target_2) are detected even
     if price pulled back before the check ran!
  3. Distinguishes TRIGGERED_NOW vs HIT_SINCE_LAST_CHECK (with exact touched price & bar timestamp)
     and writes structured results atomically to trigger_status.json.
  4. Automated live yfinance relative volume-pace gate (MIN_BREAKOUT_VOL_PACE, default 1.5).
  5. Strict America/New_York market-hours gate (9:30 AM–4:00 PM ET, 10 NYSE holidays, 1:00 PM
     early-close days, FORCE_RUN=1 override). On FORCE_RUN=1, Discord pings are only sent when
     SEND_DISCORD=1 is explicitly set.
  6. STOP_HIT Discord alerts ONLY fire for status IN ("OPEN", "ENTERED") — NEVER on WATCHING cards.

Required Environment Variables (when sending Discord pings):
  DISCORD_WEBHOOK_URL     - Discord webhook URL from GitHub Secrets (never hardcoded).

Optional Environment Variables:
  WATCHLIST_PATH          - Path to active_watchlist.json (default: "active_watchlist.json").
  INPUT_PATH              - Path to screener_results.json (default: "screener_results.json").
  ALERTS_SENT_PATH        - Dedup + last_checked_at state file (default: "alerts_sent.json").
  TRIGGER_STATUS_PATH     - Output trigger scan JSON (default: "trigger_status.json").
  MIN_BREAKOUT_VOL_PACE   - Min projected relative volume pace for BREAKOUT_TRIGGER (default: "1.5").
  FORCE_RUN               - Set to "1" to bypass the US market-hours gate (default: off).
  CHECK_NOW               - Set to "1" to run an on-demand trigger check (default: off).
  SEND_DISCORD            - On FORCE_RUN=1, set to "1" to also send Discord pings (default: off on FORCE_RUN).
"""

from __future__ import annotations

import datetime
import json
import os
import sys
import tempfile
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
MAX_LOOKBACK_DAYS = 5


# ---------------------------------------------------------------------------
# NYSE Calendar & Regular Market-Hours Gate (Pure stdlib, zero external deps)
# ---------------------------------------------------------------------------
def _observed_holiday(d: datetime.date) -> datetime.date:
    if d.weekday() == 5:
        return d - datetime.timedelta(days=1)
    if d.weekday() == 6:
        return d + datetime.timedelta(days=1)
    return d


def _nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> datetime.date:
    first = datetime.date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + datetime.timedelta(days=offset + 7 * (n - 1))


def _last_weekday_of_month(year: int, month: int, weekday: int) -> datetime.date:
    next_month = datetime.date(year + 1, 1, 1) if month == 12 else datetime.date(year, month + 1, 1)
    last_day = next_month - datetime.timedelta(days=1)
    offset = (last_day.weekday() - weekday) % 7
    return last_day - datetime.timedelta(days=offset)


def _easter_sunday(year: int) -> datetime.date:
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
    holidays: Dict[datetime.date, str] = {}
    nyd = datetime.date(year, 1, 1)
    if nyd.weekday() == 6:
        holidays[nyd + datetime.timedelta(days=1)] = "New Year's Day (observed)"
    elif nyd.weekday() < 5:
        holidays[nyd] = "New Year's Day"
    holidays[_nth_weekday_of_month(year, 1, 0, 3)] = "Martin Luther King, Jr. Day"
    holidays[_nth_weekday_of_month(year, 2, 0, 3)] = "Washington's Birthday (Presidents' Day)"
    holidays[_easter_sunday(year) - datetime.timedelta(days=2)] = "Good Friday"
    holidays[_last_weekday_of_month(year, 5, 0)] = "Memorial Day"
    holidays[_observed_holiday(datetime.date(year, 6, 19))] = "Juneteenth National Independence Day"
    holidays[_observed_holiday(datetime.date(year, 7, 4))] = "Independence Day"
    holidays[_nth_weekday_of_month(year, 9, 0, 1)] = "Labor Day"
    holidays[_nth_weekday_of_month(year, 11, 3, 4)] = "Thanksgiving Day"
    holidays[_observed_holiday(datetime.date(year, 12, 25))] = "Christmas Day"
    return holidays


def nyse_early_close_days(year: int) -> Dict[datetime.date, str]:
    full_holidays = nyse_holidays(year)
    early: Dict[datetime.date, str] = {}
    black_friday = _nth_weekday_of_month(year, 11, 3, 4) + datetime.timedelta(days=1)
    if black_friday.weekday() < 5 and black_friday not in full_holidays:
        early[black_friday] = "Day after Thanksgiving (Early Close 1:00 PM ET)"
    if datetime.date(year, 7, 4).weekday() in (1, 2, 3, 4):
        july3 = datetime.date(year, 7, 3)
        if july3 not in full_holidays:
            early[july3] = "July 3 Independence Day Eve (Early Close 1:00 PM ET)"
    dec24 = datetime.date(year, 12, 24)
    if dec24.weekday() < 5 and dec24 not in full_holidays:
        early[dec24] = "Christmas Eve (Early Close 1:00 PM ET)"
    return early


def check_market_hours(
    now_et: Optional[datetime.datetime] = None,
    force_run: bool = False,
) -> Tuple[bool, str]:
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
        close_time, close_label = EARLY_CLOSE_ET, "1:00 PM ET (early close)"
    else:
        close_time, close_label = MARKET_CLOSE_ET, "4:00 PM ET"
    if t < MARKET_OPEN_ET:
        return False, f"SKIP | Market closed (pre-market before 9:30 AM ET; now {ts_str})."
    if t >= close_time:
        return False, f"SKIP | Market closed (after {close_label}; now {ts_str})."
    return True, f"OPEN | US regular market hours active ({ts_str}, closes {close_label})."


# ---------------------------------------------------------------------------
# Pure Volume-Pace & Window Helpers
# ---------------------------------------------------------------------------
def session_elapsed_fraction(now_et: Optional[datetime.datetime] = None) -> Tuple[float, float, int]:
    if now_et is None:
        current = datetime.datetime.now(ET_TZ)
    elif now_et.tzinfo is None:
        current = now_et.replace(tzinfo=ET_TZ)
    else:
        current = now_et.astimezone(ET_TZ)
    today = current.date()
    session_minutes = EARLY_CLOSE_SESSION_MINUTES if today in nyse_early_close_days(today.year) else NORMAL_SESSION_MINUTES
    open_dt = datetime.datetime.combine(today, MARKET_OPEN_ET, tzinfo=ET_TZ)
    raw_elapsed = (current - open_dt).total_seconds() / 60.0
    clamped_elapsed = max(MIN_ELAPSED_MINUTES, min(float(session_minutes), raw_elapsed))
    return clamped_elapsed / float(session_minutes), clamped_elapsed, session_minutes


def compute_vol_pace(today_vol: float, avg_20d_vol: float, elapsed_fraction: float) -> float:
    if today_vol is None or today_vol <= 0:
        raise ValueError(f"Invalid today_vol ({today_vol}); must be > 0.")
    if avg_20d_vol is None or avg_20d_vol <= 0:
        raise ValueError(f"Invalid avg_20d_vol ({avg_20d_vol}); must be > 0.")
    if elapsed_fraction is None or elapsed_fraction <= 0 or elapsed_fraction > 1.0:
        raise ValueError(f"Invalid elapsed_fraction ({elapsed_fraction}); must be in (0, 1].")
    return round((float(today_vol) / float(elapsed_fraction)) / float(avg_20d_vol), 2)


def resolve_window_start(last_checked_iso: Optional[str], now_utc: datetime.datetime) -> datetime.datetime:
    """Resolve scan start timestamp clamped to at most MAX_LOOKBACK_DAYS ago."""
    floor = now_utc - datetime.timedelta(days=MAX_LOOKBACK_DAYS)
    if not last_checked_iso:
        return floor
    try:
        raw = last_checked_iso.replace("Z", "+00:00")
        parsed = datetime.datetime.fromisoformat(raw)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=datetime.timezone.utc)
        else:
            parsed = parsed.astimezone(datetime.timezone.utc)
        return max(floor, min(parsed, now_utc))
    except ValueError:
        return floor


# ---------------------------------------------------------------------------
# File I/O & Union Record Loader
# ---------------------------------------------------------------------------
def require_env(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        raise RuntimeError(f"FATAL: Required environment variable {name} is missing or empty.")
    return val


def load_json_optional(path: str) -> Any:
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def write_json_atomic(path: str, payload: Any) -> None:
    target_dir = os.path.dirname(os.path.abspath(path))
    os.makedirs(target_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".alerts_", suffix=".json", dir=target_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, sort_keys=True)
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def merge_monitored_records(
    screener_records: List[Dict[str, Any]],
    watchlist_records: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Return UNION of screener_results.json and active_watchlist.json deduped by ticker.
    active_watchlist.json takes precedence (preserving OPEN/ENTERED status or custom stops)."""
    by_ticker: Dict[str, Dict[str, Any]] = {}
    for rec in screener_records:
        if not isinstance(rec, dict):
            continue
        sym = str(rec.get("ticker") or "").upper().strip()
        if sym:
            by_ticker[sym] = dict(rec)
    for rec in watchlist_records:
        if not isinstance(rec, dict):
            continue
        sym = str(rec.get("ticker") or "").upper().strip()
        if sym:
            by_ticker[sym] = dict(rec)
    return list(by_ticker.values())


def load_monitored_records(input_path: str, watchlist_path: str) -> List[Dict[str, Any]]:
    raw_scr = load_json_optional(input_path)
    scr_list: List[Dict[str, Any]] = []
    if isinstance(raw_scr, dict):
        scr_list = list(raw_scr.get("setups") or [])
    elif isinstance(raw_scr, list):
        scr_list = list(raw_scr)

    raw_wl = load_json_optional(watchlist_path)
    wl_list: List[Dict[str, Any]] = []
    if isinstance(raw_wl, dict):
        wl_list = list(raw_wl.get("watching") or [])
        wl_list.extend(list(raw_wl.get("open") or []))
    elif isinstance(raw_wl, list):
        wl_list = list(raw_wl)

    merged = merge_monitored_records(scr_list, wl_list)
    if not merged and raw_scr is None and raw_wl is None:
        raise RuntimeError(f"FATAL: Neither {input_path} nor {watchlist_path} found.")
    return merged


# ---------------------------------------------------------------------------
# Live yfinance Price, Volume Pace & Intraday Window High/Low
# ---------------------------------------------------------------------------
def fetch_live_price(ticker: str, tkr: Optional[Any] = None) -> float:
    tkr = tkr if tkr is not None else yf.Ticker(ticker)
    price: Optional[float] = None
    try:
        fi = getattr(tkr, "fast_info", None)
        if fi is not None:
            lp = fi.get("last_price") if isinstance(fi, dict) else getattr(fi, "last_price", None)
            if lp is not None and float(lp) > 0:
                price = float(lp)
    except Exception:
        price = None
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


def fetch_intraday_window_stats(
    ticker: str,
    window_start_utc: datetime.datetime,
    tkr: Optional[Any] = None,
) -> Dict[str, Any]:
    """Fetch real yfinance 5m intraday bars covering [window_start_utc, now] and return
    window high/low + exact bar timestamps."""
    tkr = tkr if tkr is not None else yf.Ticker(ticker)
    high_val: Optional[float] = None
    low_val: Optional[float] = None
    high_at: Optional[str] = None
    low_at: Optional[str] = None
    bars_count = 0

    try:
        hist = tkr.history(period="5d", interval="5m")
        if hist is not None and not hist.empty:
            for idx, row in hist.iterrows():
                ts = idx.to_pydatetime() if hasattr(idx, "to_pydatetime") else idx
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=datetime.timezone.utc)
                else:
                    ts = ts.astimezone(datetime.timezone.utc)
                if ts < window_start_utc:
                    continue
                h = float(row["High"])
                lo = float(row["Low"])
                if h <= 0 or lo <= 0:
                    continue
                bars_count += 1
                ts_iso = ts.isoformat()
                if high_val is None or h > high_val:
                    high_val, high_at = round(h, 2), ts_iso
                if low_val is None or lo < low_val:
                    low_val, low_at = round(lo, 2), ts_iso
    except Exception:
        pass

    return {
        "high": high_val,
        "low": low_val,
        "high_at": high_at,
        "low_at": low_at,
        "bars_checked": bars_count,
    }


def fetch_live_vol_pace(
    ticker: str,
    tkr: Optional[Any] = None,
    now_et: Optional[datetime.datetime] = None,
) -> float:
    tkr = tkr if tkr is not None else yf.Ticker(ticker)
    current_et = (
        datetime.datetime.now(ET_TZ)
        if now_et is None
        else (now_et.replace(tzinfo=ET_TZ) if now_et.tzinfo is None else now_et.astimezone(ET_TZ))
    )
    today_et = current_et.date()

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
        raise RuntimeError(f"FATAL: Only {len(prior_vols)} prior full trading days for {ticker} (need >= 20).")
    avg_20d_vol = sum(prior_vols[-20:]) / 20.0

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


# ---------------------------------------------------------------------------
# Pure Trigger & Discord Alert Evaluation
# ---------------------------------------------------------------------------
def detect_intraday_hits(
    rec: Dict[str, Any],
    price: float,
    window_stats: Dict[str, Any],
    vol_pace: Optional[float] = None,
) -> List[Dict[str, Any]]:
    """Classify TRIGGERED_NOW vs HIT_SINCE_LAST_CHECK for trigger_status.json."""
    sym = str(rec.get("ticker") or "").upper().strip()
    status = str(rec.get("status") or "WATCHING").upper().strip()
    w_high = window_stats.get("high")
    w_low = window_stats.get("low")
    high_at = window_stats.get("high_at")
    low_at = window_stats.get("low_at")
    hits: List[Dict[str, Any]] = []

    def _f(v: Any) -> Optional[float]:
        try:
            return float(v) if v is not None else None
        except (TypeError, ValueError):
            return None

    entry = _f(rec.get("entry_trigger"))
    stop = _f(rec.get("stop_loss"))
    tp1 = _f(rec.get("target_1"))
    tp2 = _f(rec.get("target_2"))

    if status == "WATCHING":
        if entry is not None:
            if price >= entry:
                hits.append({
                    "ticker": sym, "status": status, "type": "ENTRY_TRIGGER",
                    "state": "TRIGGERED_NOW", "level": entry, "price": price,
                    "touched_price": price, "touched_at": None, "vol_pace": vol_pace,
                })
            elif w_high is not None and w_high >= entry:
                hits.append({
                    "ticker": sym, "status": status, "type": "ENTRY_TRIGGER",
                    "state": "HIT_SINCE_LAST_CHECK", "level": entry, "price": price,
                    "touched_price": w_high, "touched_at": high_at, "vol_pace": vol_pace,
                })
        if stop is not None:
            if price <= stop:
                hits.append({
                    "ticker": sym, "status": status, "type": "WATCH_STOP_BREACH",
                    "state": "TRIGGERED_NOW", "level": stop, "price": price,
                    "touched_price": price, "touched_at": None,
                })
            elif w_low is not None and w_low <= stop:
                hits.append({
                    "ticker": sym, "status": status, "type": "WATCH_STOP_BREACH",
                    "state": "HIT_SINCE_LAST_CHECK", "level": stop, "price": price,
                    "touched_price": w_low, "touched_at": low_at,
                })
    elif status in ("OPEN", "ENTERED"):
        if stop is not None:
            if price <= stop:
                hits.append({
                    "ticker": sym, "status": status, "type": "STOP_HIT",
                    "state": "TRIGGERED_NOW", "level": stop, "price": price,
                    "touched_price": price, "touched_at": None,
                })
            elif w_low is not None and w_low <= stop:
                hits.append({
                    "ticker": sym, "status": status, "type": "STOP_HIT",
                    "state": "HIT_SINCE_LAST_CHECK", "level": stop, "price": price,
                    "touched_price": w_low, "touched_at": low_at,
                })
        for label, lvl in (("TP1_HIT", tp1), ("TP2_HIT", tp2)):
            if lvl is None:
                continue
            if price >= lvl:
                hits.append({
                    "ticker": sym, "status": status, "type": label,
                    "state": "TRIGGERED_NOW", "level": lvl, "price": price,
                    "touched_price": price, "touched_at": None,
                })
            elif w_high is not None and w_high >= lvl:
                hits.append({
                    "ticker": sym, "status": status, "type": label,
                    "state": "HIT_SINCE_LAST_CHECK", "level": lvl, "price": price,
                    "touched_price": w_high, "touched_at": high_at,
                })
    return hits


def evaluate_alert(
    rec: Dict[str, Any],
    price: float,
    vol_pace: Optional[float] = None,
    min_vol_pace: float = 1.5,
) -> List[Tuple[str, str]]:
    """Pure Discord alert logic. STOP_HIT fires ONLY on OPEN/ENTERED; WATCHING requires vol_pace >= min."""
    ticker = str(rec.get("ticker") or "").upper().strip()
    status = str(rec.get("status") or "").upper().strip()
    alerts: List[Tuple[str, str]] = []
    stop = rec.get("stop_loss")
    entry_trigger = rec.get("entry_trigger")
    target_1 = rec.get("target_1")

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
            print(f"SKIP {ticker}: price {price:.2f} >= pivot {trig:.2f}, but vol pace {vol_pace:.2f}x < {min_vol_pace:.2f}x min")
        else:
            stop_txt = f" | Hard stop ${float(stop):.2f}" if stop is not None else ""
            alerts.append((
                "BREAKOUT_TRIGGER",
                f"🚀 **BREAKOUT TRIGGER**: `{ticker}` @ **${price:.2f}** >= pivot **${trig:.2f}**"
                f"{stop_txt} | **Vol pace: {vol_pace:.1f}x avg**",
            ))
    return alerts


def post_discord(webhook_url: str, message: str) -> None:
    payload = json.dumps({"content": message}).encode("utf-8")
    req = urllib.request.Request(
        webhook_url,
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "QullamaggieAlerts/4.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            if resp.status >= 300:
                raise RuntimeError(f"Discord webhook HTTP {resp.status}")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="ignore")[:200]
        raise RuntimeError(f"Discord webhook HTTP {exc.code}: {body}") from exc


def main() -> int:
    try:
        force_run = os.environ.get("FORCE_RUN", "").strip() == "1"
        check_now = os.environ.get("CHECK_NOW", "").strip() == "1"
        send_discord_env = os.environ.get("SEND_DISCORD", "").strip()
        allow_discord = (send_discord_env == "1") if force_run else (send_discord_env != "0")

        now_utc = datetime.datetime.now(datetime.timezone.utc)
        now_et = now_utc.astimezone(ET_TZ)
        should_run, gate_reason = check_market_hours(now_et=now_et, force_run=(force_run or check_now))
        if not should_run:
            print(gate_reason)
            return 0
        print(gate_reason)

        webhook_url = require_env("DISCORD_WEBHOOK_URL") if allow_discord else ""
        min_vol_pace = float(os.environ.get("MIN_BREAKOUT_VOL_PACE", "1.5"))
        input_path = os.environ.get("INPUT_PATH", "screener_results.json")
        watchlist_path = os.environ.get("WATCHLIST_PATH", "active_watchlist.json")
        sent_path = os.environ.get("ALERTS_SENT_PATH", "alerts_sent.json")
        trigger_status_path = os.environ.get("TRIGGER_STATUS_PATH", "trigger_status.json")

        records = load_monitored_records(input_path, watchlist_path)
        raw_state = load_json_optional(sent_path)
        state: Dict[str, Any] = dict(raw_state) if isinstance(raw_state, dict) else {}
        window_start = resolve_window_start(state.get("last_checked_at"), now_utc)
        today_str = now_et.date().isoformat()
        sent_count = 0
        all_hits: List[Dict[str, Any]] = []
        ticker_snapshots: Dict[str, Dict[str, Any]] = {}

        for rec in records:
            ticker = str(rec.get("ticker") or "").upper().strip()
            status = str(rec.get("status") or "").upper().strip()
            if not ticker or status not in ("WATCHING", "OPEN", "ENTERED"):
                continue

            tkr = yf.Ticker(ticker)
            try:
                price = fetch_live_price(ticker, tkr=tkr)
            except Exception as exc:
                print(f"SKIP {ticker}: {exc}")
                continue

            w_stats = fetch_intraday_window_stats(ticker, window_start, tkr=tkr)

            vol_pace: Optional[float] = None
            entry_trigger = rec.get("entry_trigger")
            if status == "WATCHING" and entry_trigger is not None and price >= float(entry_trigger):
                try:
                    vol_pace = fetch_live_vol_pace(ticker, tkr=tkr, now_et=now_et)
                except Exception as exc:
                    print(f"SKIP {ticker}: volume-pace lookup failed ({exc})")
                    vol_pace = None

            hits = detect_intraday_hits(rec, price, w_stats, vol_pace=vol_pace)
            all_hits.extend(hits)
            ticker_snapshots[ticker] = {
                "price": price,
                "high": w_stats["high"],
                "low": w_stats["low"],
                "high_at": w_stats["high_at"],
                "low_at": w_stats["low_at"],
                "bars_checked": w_stats["bars_checked"],
                "status": status,
                "entry_trigger": rec.get("entry_trigger"),
                "stop_loss": rec.get("stop_loss"),
                "target_1": rec.get("target_1"),
                "target_2": rec.get("target_2"),
                "vol_pace": vol_pace,
            }

            if allow_discord and webhook_url:
                triggered = evaluate_alert(rec, price, vol_pace=vol_pace, min_vol_pace=min_vol_pace)
                for alert_type, msg in triggered:
                    dedup_key = f"{today_str}:{ticker}:{alert_type}"
                    if dedup_key in state:
                        continue
                    post_discord(webhook_url, msg)
                    state[dedup_key] = now_utc.isoformat()
                    sent_count += 1
                    print(f"SENT | {dedup_key} | price=${price:.2f}")

        state["last_checked_at"] = now_utc.isoformat()
        write_json_atomic(sent_path, state)

        status_payload = {
            "checked_at": now_utc.isoformat(),
            "window_start": window_start.isoformat(),
            "window_end": now_utc.isoformat(),
            "source": "yfinance",
            "min_vol_pace": min_vol_pace,
            "tickers_checked": len(ticker_snapshots),
            "hits_count": len(all_hits),
            "hits": all_hits,
            "tickers": ticker_snapshots,
        }
        write_json_atomic(trigger_status_path, status_payload)

        print(
            f"OK | checked={len(ticker_snapshots)} tickers | hits={len(all_hits)} | "
            f"sent={sent_count} alerts | discord={'on' if allow_discord else 'muted'} -> {trigger_status_path}"
        )
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())