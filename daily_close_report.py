"""Daily Market-Close Report (daily_close_report.py) — Zero Fake/Fallback Data.

Uses ONLY real live public data:
  - yfinance for SPY, QQQ, union(active_watchlist.json, screener_results.json),
    daily OHLCV, RVOL, 10D/20D/50D SMAs, ADR(20)%, upcoming earnings (<=7d),
    and last-48h major news (top 2 per ticker).
  - SEC EDGAR (data.sec.gov, free, no API key) for new 8-K, Form 4, and
    dilution/shelf filings (S-3, S-3ASR, S-3/A, 424B5, 424B3, F-3, F-3ASR, POS AM)
    within the last 3 calendar days (never guesses insider buy vs sell).
  - trigger_status.json (if present for today) for recorded intraday hits.

Outputs:
  1. Atomically writes daily_close_report.json
  2. Posts a concise summary to DISCORD_WEBHOOK_URL (auto-chunked <= 1,950 chars)

Required Environment Variables (when SEND_DISCORD=1 on normal run):
  DISCORD_WEBHOOK_URL   - Discord webhook URL from GitHub Secrets (never hardcoded).

Optional Environment Variables:
  SEC_USER_AGENT        - Descriptive User-Agent for SEC EDGAR requests
                          (default: "QullamaggieTerminal/1.0 (leoli17037@gmail.com)").
  WATCHLIST_PATH        - Path to active_watchlist.json (default: "active_watchlist.json").
  INPUT_PATH            - Path to screener_results.json (default: "screener_results.json").
  TRIGGER_STATUS_PATH   - Path to trigger_status.json (default: "trigger_status.json").
  OUTPUT_PATH           - Output report JSON path (default: "daily_close_report.json").
  FORCE_RUN             - Set to "1" to bypass weekend/NYSE holiday skip (default: "0").
  SEND_DISCORD          - Set to "0" to skip Discord posting (default: "1").
"""

from __future__ import annotations

import datetime
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import yfinance as yf

ET_TZ = ZoneInfo("America/New_York")
DILUTION_FORMS = {"S-3", "S-3ASR", "S-3/A", "424B5", "424B3", "F-3", "F-3ASR", "POS AM"}
TRACKED_SEC_FORMS = {"8-K", "4"} | DILUTION_FORMS
SEC_COMPANY_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_SUBMISSIONS_URL_TMPL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"


# ---------------------------------------------------------------------------
# Pure-Stdlib NYSE Calendar (reused from check_alerts_v4.py)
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


def is_trading_day(d: datetime.date) -> Tuple[bool, str]:
    if d.weekday() >= 5:
        return False, f"weekend ({d.strftime('%A')})"
    holidays = nyse_holidays(d.year)
    if d in holidays:
        return False, f"NYSE holiday ({holidays[d]})"
    return True, "trading day"


# ---------------------------------------------------------------------------
# Pure Technical, Proximity & Discord Helpers (Unit-Testable)
# ---------------------------------------------------------------------------
def sma(values: List[float], period: int) -> Optional[float]:
    if len(values) < period or period <= 0:
        return None
    return sum(values[-period:]) / float(period)


def compute_daily_metrics(bars: List[Dict[str, float]]) -> Dict[str, Any]:
    """Compute real daily close, % move, RVOL (vs prior 20D avg), 10/20/50 SMAs, ADR(20)%."""
    if not bars or len(bars) < 2:
        raise ValueError("Need >= 2 daily bars for daily metrics.")
    closes = [b["c"] for b in bars]
    highs = [b["h"] for b in bars]
    lows = [b["l"] for b in bars]
    vols = [b["v"] for b in bars]

    close = closes[-1]
    prev_close = closes[-2]
    day_pct = ((close / prev_close) - 1.0) * 100.0 if prev_close > 0 else 0.0

    # RVOL strictly vs prior 20 full trading days (excluding today)
    prior_vols = [v for v in vols[:-1] if v > 0]
    rvol = (vols[-1] / (sum(prior_vols[-20:]) / 20.0)) if len(prior_vols) >= 20 else None

    s10 = sma(closes, 10)
    s20 = sma(closes, 20)
    s50 = sma(closes, 50)

    adr20: Optional[float] = None
    if len(bars) >= 20:
        ratios = [(highs[i] - lows[i]) / lows[i] * 100.0 for i in range(len(bars) - 20, len(bars)) if lows[i] > 0]
        if len(ratios) == 20:
            adr20 = sum(ratios) / 20.0

    return {
        "close": round(close, 2),
        "open": round(bars[-1]["o"], 2),
        "high": round(highs[-1], 2),
        "low": round(lows[-1], 2),
        "volume": int(vols[-1]),
        "day_pct": round(day_pct, 2),
        "rvol": round(rvol, 2) if rvol is not None else None,
        "sma10": round(s10, 2) if s10 is not None else None,
        "sma20": round(s20, 2) if s20 is not None else None,
        "sma50": round(s50, 2) if s50 is not None else None,
        "adr20": round(adr20, 2) if adr20 is not None else None,
        "below_sma10": (s10 is not None and close < s10),
        "below_sma20": (s20 is not None and close < s20),
        "below_sma50": (s50 is not None and close < s50),
    }


def detect_market_regime(spy: Dict[str, Any], qqq: Dict[str, Any]) -> str:
    score = 0
    for idx in (spy, qqq):
        if idx.get("sma10") is not None and idx["close"] > idx["sma10"]:
            score += 1
        if idx.get("sma20") is not None and idx["close"] > idx["sma20"]:
            score += 1
        if idx.get("sma50") is not None and idx["close"] > idx["sma50"]:
            score += 1
    if score >= 6:
        return "Risk-On"
    if score >= 3:
        return "Cautious"
    return "Risk-Off"


def check_proximity_flags(
    ticker: str,
    status: str,
    close: float,
    adr20: Optional[float],
    levels: Dict[str, Optional[float]],
    max_pct: float = 3.0,
    max_adr_mult: float = 0.75,
) -> List[Dict[str, Any]]:
    """Flag any ticker within <= 3.0% OR <= 0.75x ADR(20)% of stop_loss, TP1, TP2, or entry_trigger."""
    hits: List[Dict[str, Any]] = []
    if close <= 0:
        return hits
    adr_threshold = (adr20 * max_adr_mult) if (adr20 is not None and adr20 > 0) else 0.0
    for label, lvl in levels.items():
        if lvl is None or lvl <= 0:
            continue
        dist_pct = abs(lvl - close) / close * 100.0
        if dist_pct <= max_pct or (adr_threshold > 0 and dist_pct <= adr_threshold):
            signed_pct = (lvl - close) / close * 100.0
            hits.append({
                "ticker": ticker,
                "status": status,
                "level_name": label,
                "level_price": round(lvl, 2),
                "close": round(close, 2),
                "dist_pct": round(signed_pct, 2),
                "abs_dist_pct": round(dist_pct, 2),
                "adr_ratio": round(dist_pct / adr20, 2) if (adr20 and adr20 > 0) else None,
            })
    return hits


def parse_recent_sec_filings(
    submissions: Dict[str, Any],
    today: datetime.date,
    lookback_days: int = 3,
) -> List[Dict[str, Any]]:
    """Extract 8-K, Form 4, and dilution/shelf filings from filings.recent within last N calendar days.
    Strictly verified facts only — ZERO insider buy/sell guessing."""
    recent = (submissions.get("filings") or {}).get("recent") or {}
    forms = recent.get("form") or []
    dates = recent.get("filingDate") or []
    accessions = recent.get("accessionNumber") or []
    descs = recent.get("primaryDocDescription") or []

    results: List[Dict[str, Any]] = []
    for i, (f_raw, d_raw) in enumerate(zip(forms, dates)):
        form = str(f_raw or "").upper().strip()
        d_str = str(d_raw or "").strip()[:10]
        if form not in TRACKED_SEC_FORMS or len(d_str) != 10:
            continue
        try:
            fdate = datetime.date.fromisoformat(d_str)
        except ValueError:
            continue
        days_ago = (today - fdate).days
        if 0 <= days_ago <= lookback_days:
            acc = str(accessions[i]) if i < len(accessions) else ""
            desc = str(descs[i]) if i < len(descs) else ""
            category = "Dilution/Shelf" if form in DILUTION_FORMS else ("Material Event" if form == "8-K" else "Insider Filing")
            results.append({
                "form": form,
                "category": category,
                "date": d_str,
                "days_ago": days_ago,
                "accession": acc,
                "description": desc,
            })
    return results


def chunk_discord_message(text: str, max_len: int = 1950) -> List[str]:
    """Split a long Discord message cleanly on line boundaries so every chunk is <= max_len chars."""
    if len(text) <= max_len:
        return [text]
    chunks: List[str] = []
    current_lines: List[str] = []
    current_len = 0
    for line in text.splitlines():
        line_len = len(line) + 1
        if line_len > max_len:
            if current_lines:
                chunks.append("\n".join(current_lines))
                current_lines = []
                current_len = 0
            for i in range(0, len(line), max_len):
                chunks.append(line[i : i + max_len])
            continue
        if current_len + line_len > max_len and current_lines:
            chunks.append("\n".join(current_lines))
            current_lines = [line]
            current_len = line_len
        else:
            current_lines.append(line)
            current_len += line_len
    if current_lines:
        chunks.append("\n".join(current_lines))
    return chunks


# ---------------------------------------------------------------------------
# File I/O, SEC EDGAR, yfinance & Discord Network Calls
# ---------------------------------------------------------------------------
def load_json_optional(path: str) -> Any:
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def write_json_atomic(path: str, payload: Any) -> None:
    target_dir = os.path.dirname(os.path.abspath(path))
    os.makedirs(target_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".eod_", suffix=".json", dir=target_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def _sec_get_json(url: str, user_agent: str, timeout: int = 30) -> Dict[str, Any]:
    req = urllib.request.Request(url, headers={"User-Agent": user_agent, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_sec_cik_map(user_agent: str) -> Dict[str, int]:
    data = _sec_get_json(SEC_COMPANY_TICKERS_URL, user_agent)
    cik_map: Dict[str, int] = {}
    if isinstance(data, dict):
        for entry in data.values():
            if not isinstance(entry, dict):
                continue
            sym = str(entry.get("ticker") or "").upper().strip()
            cik = entry.get("cik_str")
            if sym and cik is not None:
                try:
                    cik_map[sym] = int(cik)
                except (TypeError, ValueError):
                    continue
    return cik_map


def fetch_yf_bars(ticker: str) -> List[Dict[str, float]]:
    tkr = yf.Ticker(ticker)
    df = tkr.history(period="90d", interval="1d")
    if df is None or df.empty:
        raise RuntimeError(f"Empty yfinance history for {ticker}")
    bars: List[Dict[str, float]] = []
    for _, row in df.iterrows():
        try:
            bars.append({
                "o": float(row["Open"]),
                "h": float(row["High"]),
                "l": float(row["Low"]),
                "c": float(row["Close"]),
                "v": float(row["Volume"]),
            })
        except (KeyError, TypeError, ValueError):
            continue
    if len(bars) < 2:
        raise RuntimeError(f"Insufficient yfinance bars for {ticker} ({len(bars)})")
    return bars


def fetch_next_earnings(ticker: str, today: datetime.date) -> Optional[datetime.date]:
    tkr = yf.Ticker(ticker)
    candidates: List[datetime.date] = []
    try:
        cal = getattr(tkr, "calendar", None)
        if isinstance(cal, dict):
            ed = cal.get("Earnings Date")
            if isinstance(ed, (list, tuple)):
                for item in ed:
                    d = item.date() if isinstance(item, datetime.datetime) else (item if isinstance(item, datetime.date) else None)
                    if d is not None and d >= today:
                        candidates.append(d)
            elif isinstance(ed, datetime.datetime) and ed.date() >= today:
                candidates.append(ed.date())
            elif isinstance(ed, datetime.date) and ed >= today:
                candidates.append(ed)
    except Exception:
        pass
    if not candidates:
        try:
            df = tkr.get_earnings_dates(limit=8)
            if df is not None and not df.empty:
                for idx in df.index:
                    d = idx.date() if hasattr(idx, "date") else None
                    if d is not None and d >= today:
                        candidates.append(d)
        except Exception:
            pass
    return min(candidates) if candidates else None


def fetch_recent_news(ticker: str, now_utc: datetime.datetime, max_items: int = 2) -> List[Dict[str, Any]]:
    """Return top real yfinance news items from the last 48 hours. Strictly real items only ([] if none)."""
    cutoff = now_utc - datetime.timedelta(hours=48)
    out: List[Dict[str, Any]] = []
    try:
        items = yf.Ticker(ticker).news or []
    except Exception:
        return []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        # Handle both legacy flat yfinance schema and newer nested content schema
        content = raw.get("content") if isinstance(raw.get("content"), dict) else raw
        title = str(content.get("title") or raw.get("title") or "").strip()
        if not title:
            continue
        pub_raw = content.get("provider")
        if isinstance(pub_raw, dict):
            publisher = str(pub_raw.get("displayName") or "").strip()
        else:
            publisher = str(raw.get("publisher") or pub_raw or "").strip()
        link = ""
        canon = content.get("canonicalUrl")
        if isinstance(canon, dict):
            link = str(canon.get("url") or "").strip()
        if not link:
            link = str(raw.get("link") or content.get("url") or "").strip()

        pub_dt: Optional[datetime.datetime] = None
        ts_num = raw.get("providerPublishTime")
        if isinstance(ts_num, (int, float)):
            pub_dt = datetime.datetime.fromtimestamp(ts_num, tz=datetime.timezone.utc)
        else:
            pd_str = str(content.get("pubDate") or "").strip()
            if pd_str:
                try:
                    pub_dt = datetime.datetime.fromisoformat(pd_str.replace("Z", "+00:00")).astimezone(datetime.timezone.utc)
                except ValueError:
                    pub_dt = None
        if pub_dt is None or pub_dt < cutoff:
            continue
        out.append({
            "ticker": ticker,
            "title": title,
            "publisher": publisher,
            "published_at": pub_dt.isoformat(),
            "url": link,
        })
        if len(out) >= max_items:
            break
    return out


def post_discord(webhook_url: str, message: str) -> int:
    chunks = chunk_discord_message(message, max_len=1950)
    for chunk in chunks:
        payload = json.dumps({"content": chunk}).encode("utf-8")
        req = urllib.request.Request(
            webhook_url,
            data=payload,
            headers={"Content-Type": "application/json", "User-Agent": "QullamaggieEODReport/1.0"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            if resp.status >= 300:
                raise RuntimeError(f"Discord webhook HTTP {resp.status}")
        if len(chunks) > 1:
            time.sleep(0.5)
    return len(chunks)


def build_discord_summary(report: Dict[str, Any]) -> str:
    spy = report["spy"]
    qqq = report["qqq"]
    lines = [
        f"📊 **Qullamaggie Daily Close Report — {report['session_date']}**",
        f"Regime: **{report['market_regime']}** | SPY **${spy['close']:.2f}** ({spy['day_pct']:+.2f}%) | QQQ **${qqq['close']:.2f}** ({qqq['day_pct']:+.2f}%)",
        "",
    ]

    if report["open_trade_moves"]:
        lines.append("**Open Trades:**")
        for t in report["open_trade_moves"]:
            warn = " ⚠️ **Below 10D SMA**" if t["below_sma10"] else ""
            if t["below_sma20"]:
                warn += " 🚨 **Below 20D SMA**"
            lines.append(f"• `{t['ticker']}` ${t['close']:.2f} ({t['day_pct']:+.2f}%, RVOL {t['rvol'] if t['rvol'] is not None else 'n/a'}x){warn}")
        lines.append("")

    if report["approaching_levels"]:
        lines.append("**Approaching Levels (≤3% or ≤0.75× ADR):**")
        for a in report["approaching_levels"][:10]:
            lines.append(f"• `{a['ticker']}` ({a['status']}) {a['level_name']} ${a['level_price']:.2f} ({a['dist_pct']:+.2f}% away)")
        lines.append("")

    if report["invalidated_today"]:
        lines.append("**Invalidated Today:**")
        for inv in report["invalidated_today"]:
            lines.append(f"• `{inv['ticker']}`: {inv.get('invalidation_reason', 'invalidated')}")
        lines.append("")

    if report["earnings_soon"]:
        lines.append("**Earnings Soon (≤7d):**")
        for e in report["earnings_soon"]:
            lines.append(f"• `{e['ticker']}`: {e['date']} ({e['days_away']}d)")
        lines.append("")

    sec_real = [f for f in report["new_sec_filings"] if f.get("form")]
    if sec_real:
        lines.append(f"**New SEC Filings (last 3d):** {len(sec_real)} item(s)")
        for f in sec_real[:6]:
            lines.append(f"• `{f['ticker']}` {f['form']} ({f['date']}) — {f['category']}")
        lines.append("")

    if report["tomorrow_focus"]:
        lines.append("**Tomorrow's Focus:**")
        for item in report["tomorrow_focus"][:6]:
            lines.append(f"• {item}")

    return "\n".join(lines).strip()


# ---------------------------------------------------------------------------
# Main Runner
# ---------------------------------------------------------------------------
def main() -> int:
    try:
        force_run = os.environ.get("FORCE_RUN", "").strip() == "1"
        send_discord_env = os.environ.get("SEND_DISCORD", "1").strip()
        send_discord = send_discord_env != "0"

        now_utc = datetime.datetime.now(datetime.timezone.utc)
        now_et = now_utc.astimezone(ET_TZ)
        today_et = now_et.date()
        session_date = today_et.isoformat()

        ok_day, day_reason = is_trading_day(today_et)
        if not ok_day and not force_run:
            print(f"SKIP | Market closed today ({day_reason}, {session_date}).")
            return 0

        webhook_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
        if send_discord and not webhook_url:
            if force_run:
                print("[INFO] FORCE_RUN=1 and DISCORD_WEBHOOK_URL unset — skipping Discord post.")
                send_discord = False
            else:
                raise RuntimeError("FATAL: DISCORD_WEBHOOK_URL is required when SEND_DISCORD=1.")

        wl_path = os.environ.get("WATCHLIST_PATH", "active_watchlist.json")
        inp_path = os.environ.get("INPUT_PATH", "screener_results.json")
        trig_path = os.environ.get("TRIGGER_STATUS_PATH", "trigger_status.json")
        out_path = os.environ.get("OUTPUT_PATH", "daily_close_report.json")
        sec_ua = os.environ.get("SEC_USER_AGENT", "QullamaggieTerminal/1.0 (leoli17037@gmail.com)").strip()

        raw_wl = load_json_optional(wl_path) or {}
        raw_scr = load_json_optional(inp_path) or {}
        raw_trig = load_json_optional(trig_path) or {}

        # Build union of screener_results + active_watchlist (watchlist takes precedence)
        by_ticker: Dict[str, Dict[str, Any]] = {}
        for r in (raw_scr.get("setups") if isinstance(raw_scr, dict) else (raw_scr if isinstance(raw_scr, list) else [])):
            if isinstance(r, dict) and r.get("ticker"):
                by_ticker[str(r["ticker"]).upper().strip()] = dict(r)
        if isinstance(raw_wl, dict):
            for key in ("watching", "open"):
                for r in (raw_wl.get(key) or []):
                    if isinstance(r, dict) and r.get("ticker"):
                        by_ticker[str(r["ticker"]).upper().strip()] = dict(r)

        invalidated_today: List[Dict[str, Any]] = []
        if isinstance(raw_wl, dict):
            for r in (raw_wl.get("invalidated") or []):
                if isinstance(r, dict) and str(r.get("invalidated_on") or "")[:10] == session_date:
                    invalidated_today.append(r)

        # Index today's hits from trigger_status.json
        hits_by_ticker: Dict[str, List[Dict[str, Any]]] = {}
        if isinstance(raw_trig, dict) and str(raw_trig.get("checked_at") or "")[:10] == session_date:
            for h in (raw_trig.get("hits") or []):
                if isinstance(h, dict) and h.get("ticker"):
                    sym = str(h["ticker"]).upper().strip()
                    hits_by_ticker.setdefault(sym, []).append(h)

        # SPY & QQQ regime check
        spy_metrics = compute_daily_metrics(fetch_yf_bars("SPY"))
        qqq_metrics = compute_daily_metrics(fetch_yf_bars("QQQ"))
        regime = detect_market_regime(spy_metrics, qqq_metrics)

        # Load SEC CIK map once
        try:
            cik_map = fetch_sec_cik_map(sec_ua)
        except Exception as exc:
            print(f"[EDGAR] Could not load company_tickers.json: {exc}", file=sys.stderr)
            cik_map = {}

        watchlist_moves: List[Dict[str, Any]] = []
        open_trade_moves: List[Dict[str, Any]] = []
        approaching_levels: List[Dict[str, Any]] = []
        new_sec_filings: List[Dict[str, Any]] = []
        major_news: List[Dict[str, Any]] = []
        earnings_soon: List[Dict[str, Any]] = []
        tomorrow_focus: List[str] = []

        for sym in sorted(by_ticker.keys()):
            rec = by_ticker[sym]
            status = str(rec.get("status") or "WATCHING").upper().strip()
            try:
                m = compute_daily_metrics(fetch_yf_bars(sym))
            except Exception as exc:
                print(f"[WARN] Skipping {sym} price history: {exc}", file=sys.stderr)
                continue

            entry_trig = float(rec["entry_trigger"]) if rec.get("entry_trigger") is not None else None
            stop_loss = float(rec["stop_loss"]) if rec.get("stop_loss") is not None else None
            tp1 = float(rec["target_1"]) if rec.get("target_1") is not None else None
            tp2 = float(rec["target_2"]) if rec.get("target_2") is not None else None

            row: Dict[str, Any] = {
                "ticker": sym,
                "status": status,
                "setup_type": rec.get("setup_type") or "",
                "close": m["close"],
                "day_pct": m["day_pct"],
                "rvol": m["rvol"],
                "sma10": m["sma10"],
                "sma20": m["sma20"],
                "sma50": m["sma50"],
                "adr20": m["adr20"],
                "below_sma10": m["below_sma10"],
                "below_sma20": m["below_sma20"],
                "entry_trigger": entry_trig,
                "stop_loss": stop_loss,
                "target_1": tp1,
                "target_2": tp2,
                "intraday_hits_today": hits_by_ticker.get(sym, []),
            }

            if status in ("OPEN", "ENTERED"):
                row["closed_below_stop"] = (stop_loss is not None and m["close"] < stop_loss)
                open_trade_moves.append(row)
                levels = {"stop_loss": stop_loss, "TP1": tp1, "TP2": tp2}
                if m["below_sma10"]:
                    tomorrow_focus.append(f"{sym} (OPEN): closed below 10D SMA (${m['close']:.2f} < ${m['sma10']:.2f}) — review trailing exit")
            else:
                row["closed_below_stop"] = (stop_loss is not None and m["close"] < stop_loss)
                row["dist_entry_pct"] = round(((entry_trig - m["close"]) / m["close"]) * 100.0, 2) if (entry_trig and m["close"] > 0) else None
                watchlist_moves.append(row)
                levels = {"entry_trigger": entry_trig, "stop_loss": stop_loss}

            approaching_levels.extend(check_proximity_flags(sym, status, m["close"], m["adr20"], levels))

            # Earnings check (<= 7d)
            next_earn = fetch_next_earnings(sym, today_et)
            row["next_earnings_date"] = next_earn.isoformat() if next_earn else None
            if next_earn is not None and 0 <= (next_earn - today_et).days <= 7:
                days_away = (next_earn - today_et).days
                earnings_soon.append({"ticker": sym, "date": next_earn.isoformat(), "days_away": days_away})
                tomorrow_focus.append(f"{sym}: EARNINGS in {days_away}d ({next_earn.isoformat()}) — avoid binary gap")

            # Recent news (last 48h, top 2)
            news_items = fetch_recent_news(sym, now_utc, max_items=2)
            major_news.extend(news_items)

            # SEC EDGAR (last 3 calendar days: 8-K, Form 4, dilution/shelf)
            cik = cik_map.get(sym)
            if cik is None:
                new_sec_filings.append({"ticker": sym, "error": "EDGAR lookup unavailable (no CIK match) — verify manually"})
            else:
                time.sleep(0.2)
                try:
                    subs = _sec_get_json(SEC_SUBMISSIONS_URL_TMPL.format(cik=cik), sec_ua)
                    for fl in parse_recent_sec_filings(subs, today_et, lookback_days=3):
                        fl["ticker"] = sym
                        new_sec_filings.append(fl)
                except Exception as exc:
                    new_sec_filings.append({"ticker": sym, "error": f"EDGAR lookup unavailable ({type(exc).__name__}) — verify manually"})

        # Add closest entry triggers to Tomorrow's Focus
        entry_near = [a for a in approaching_levels if a["level_name"] == "entry_trigger"]
        entry_near.sort(key=lambda x: x["abs_dist_pct"])
        for a in entry_near[:4]:
            tomorrow_focus.append(f"{a['ticker']}: pivot ${a['level_price']:.2f} ({a['dist_pct']:+.2f}% away) — watch for >=1.5x–2.0x vol")

        report: Dict[str, Any] = {
            "generated_at": now_utc.isoformat(),
            "session_date": session_date,
            "market_regime": regime,
            "spy": spy_metrics,
            "qqq": qqq_metrics,
            "watchlist_moves": watchlist_moves,
            "open_trade_moves": open_trade_moves,
            "invalidated_today": invalidated_today,
            "approaching_levels": approaching_levels,
            "new_sec_filings": new_sec_filings,
            "major_news": major_news,
            "earnings_soon": earnings_soon,
            "tomorrow_focus": tomorrow_focus,
        }
        write_json_atomic(out_path, report)

        chunks_sent = 0
        if send_discord and webhook_url:
            msg = build_discord_summary(report)
            chunks_sent = post_discord(webhook_url, msg)

        print(
            f"OK | session={session_date} | regime={regime} | watch={len(watchlist_moves)} | "
            f"open={len(open_trade_moves)} | approaching={len(approaching_levels)} | "
            f"sec={len(new_sec_filings)} | news={len(major_news)} | discord_chunks={chunks_sent} -> {out_path}"
        )
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())