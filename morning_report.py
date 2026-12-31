"""Morning Market-Open Report (morning_report.py) — Zero Fake/Fallback Data.

Runs right at market open (6:32 AM America/Vancouver = 9:32 AM ET, Mon-Fri).
Skips weekends & NYSE full-day holidays cleanly (exit 0) unless FORCE_RUN=1.

Uses ONLY real live public data:
  - yfinance live quote, prior close, gap %, volume, upcoming earnings dates,
    and last-24h real news headlines (top 2 per ticker, [] if none).
  - Union of active_watchlist.json (watching + open) and screener_results.json
    (including any stored edgar_dilution_filings / next_earnings_date / adr20 fields).

Outputs:
  1. Atomically writes morning_report.json
  2. Posts a concise, scannable Discord brief to DISCORD_WEBHOOK_URL (auto-chunked <= 1,950 chars)

Required Environment Variables (when SEND_DISCORD=1 on normal run):
  DISCORD_WEBHOOK_URL   - Discord webhook URL from GitHub Secrets (never hardcoded).

Optional Environment Variables:
  WATCHLIST_PATH        - Path to active_watchlist.json (default: "active_watchlist.json").
  INPUT_PATH            - Path to screener_results.json (default: "screener_results.json").
  OUTPUT_PATH           - Output report JSON path (default: "morning_report.json").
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
import urllib.request
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import yfinance as yf

ET_TZ = ZoneInfo("America/New_York")


# ---------------------------------------------------------------------------
# Pure-Stdlib NYSE Calendar (shared with check_alerts_v4.py & daily_close_report.py)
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
# Pure Proximity, Earnings & Discord Helpers (Unit-Testable)
# ---------------------------------------------------------------------------
def evaluate_morning_ticker(
    rec: Dict[str, Any],
    price: float,
    prev_close: float,
    volume: Optional[int] = None,
    next_earnings: Optional[datetime.date] = None,
    today: Optional[datetime.date] = None,
) -> Dict[str, Any]:
    """Classify a ticker into morning watch buckets strictly from real levels & price."""
    sym = str(rec.get("ticker") or "").upper().strip()
    status = str(rec.get("status") or "WATCHING").upper().strip()
    ref_day = today or datetime.date.today()
    gap_pct = round(((price / prev_close) - 1.0) * 100.0, 2) if prev_close > 0 else 0.0

    def _f(v: Any) -> Optional[float]:
        try:
            return float(v) if v is not None else None
        except (TypeError, ValueError):
            return None

    adr = _f(rec.get("adr_pct") if rec.get("adr_pct") is not None else rec.get("adr20"))
    entry = _f(rec.get("entry_trigger"))
    stop = _f(rec.get("stop_loss"))
    tp1 = _f(rec.get("target_1"))
    tp2 = _f(rec.get("target_2"))

    out: Dict[str, Any] = {
        "ticker": sym,
        "status": status,
        "price": round(price, 2),
        "prev_close": round(prev_close, 2),
        "gap_pct": gap_pct,
        "volume": volume,
        "adr_pct": adr,
        "close_to_entry": None,
        "gapping_above_pivot": None,
        "close_to_stop": None,
        "close_to_tp": [],
        "earnings_flag": None,
        "dilution_flag": None,
    }

    # Entry trigger checks (WATCHING only)
    if status == "WATCHING" and entry is not None and entry > 0 and price > 0:
        dist_pct = (entry - price) / price * 100.0
        if price >= entry:
            out["gapping_above_pivot"] = {
                "ticker": sym, "price": round(price, 2), "entry_trigger": round(entry, 2),
                "gap_pct": gap_pct, "above_by_pct": round((price - entry) / entry * 100.0, 2),
                "note": "GAP ABOVE PIVOT — watch 5m ORH + vol",
            }
        else:
            adr_thresh = (adr * 0.5) if (adr is not None and adr > 0) else 0.0
            if dist_pct <= 2.5 or (adr_thresh > 0 and dist_pct <= adr_thresh):
                out["close_to_entry"] = {
                    "ticker": sym, "price": round(price, 2), "entry_trigger": round(entry, 2),
                    "dist_pct": round(dist_pct, 2), "gap_pct": gap_pct, "adr_pct": adr,
                }

    # Stop loss checks (OPEN/ENTERED prioritized over WATCHING)
    if stop is not None and stop > 0 and price > 0:
        below_stop = price <= stop
        dist_stop_pct = (price - stop) / price * 100.0
        adr_stop_thresh = (adr * 0.75) if (adr is not None and adr > 0) else 0.0
        if below_stop or dist_stop_pct <= 3.0 or (adr_stop_thresh > 0 and dist_stop_pct <= adr_stop_thresh):
            out["close_to_stop"] = {
                "ticker": sym, "status": status, "price": round(price, 2),
                "stop_loss": round(stop, 2), "dist_pct": round(dist_stop_pct, 2),
                "below_stop": below_stop, "gap_pct": gap_pct,
                "priority": 0 if status in ("OPEN", "ENTERED") else 1,
            }

    # TP1 / TP2 checks (OPEN/ENTERED only)
    if status in ("OPEN", "ENTERED") and price > 0:
        adr_tp_thresh = (adr * 0.75) if (adr is not None and adr > 0) else 0.0
        for label, lvl in (("TP1", tp1), ("TP2", tp2)):
            if lvl is None or lvl <= 0:
                continue
            dist_tp_pct = (lvl - price) / price * 100.0
            if price >= lvl or dist_tp_pct <= 3.0 or (adr_tp_thresh > 0 and dist_tp_pct <= adr_tp_thresh):
                out["close_to_tp"].append({
                    "ticker": sym, "level_name": label, "level_price": round(lvl, 2),
                    "price": round(price, 2), "dist_pct": round(dist_tp_pct, 2),
                    "hit_or_above": price >= lvl,
                })

    # Earnings check (today or <= 7 calendar days)
    earn_dt = next_earnings
    if earn_dt is None and rec.get("next_earnings_date"):
        try:
            earn_dt = datetime.date.fromisoformat(str(rec["next_earnings_date"])[:10])
        except ValueError:
            earn_dt = None
    if earn_dt is not None:
        days_away = (earn_dt - ref_day).days
        if days_away == 0:
            out["earnings_flag"] = {
                "ticker": sym, "status": status, "date": earn_dt.isoformat(),
                "days_away": 0, "severity": "EARNINGS TODAY",
            }
        elif 0 < days_away <= 7:
            out["earnings_flag"] = {
                "ticker": sym, "status": status, "date": earn_dt.isoformat(),
                "days_away": days_away, "severity": "EARNINGS SOON",
            }

    # Stored SEC EDGAR dilution/shelf filings check
    dil = rec.get("edgar_dilution_filings")
    if isinstance(dil, list) and len(dil) > 0:
        out["dilution_flag"] = {
            "ticker": sym, "status": status, "filings": dil,
        }

    return out


def chunk_discord_message(text: str, max_len: int = 1950) -> List[str]:
    if len(text) <= max_len:
        return [text]
    chunks: List[str] = []
    cur: List[str] = []
    cur_len = 0
    for line in text.splitlines():
        ll = len(line) + 1
        if ll > max_len:
            if cur:
                chunks.append("\n".join(cur))
                cur, cur_len = [], 0
            for i in range(0, len(line), max_len):
                chunks.append(line[i : i + max_len])
            continue
        if cur_len + ll > max_len and cur:
            chunks.append("\n".join(cur))
            cur = [line]
            cur_len = ll
        else:
            cur.append(line)
            cur_len += ll
    if cur:
        chunks.append("\n".join(cur))
    return chunks


# ---------------------------------------------------------------------------
# File I/O, yfinance & Discord Helpers
# ---------------------------------------------------------------------------
def load_json_optional(path: str) -> Any:
    if not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def write_json_atomic(path: str, payload: Any) -> None:
    target_dir = os.path.dirname(os.path.abspath(path))
    os.makedirs(target_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".morn_", suffix=".json", dir=target_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def fetch_open_quote(ticker: str) -> Tuple[float, float, Optional[int]]:
    """Return (current_price, prev_close, volume) from real yfinance data."""
    tkr = yf.Ticker(ticker)
    hist = tkr.history(period="5d", interval="1d")
    if hist is None or hist.empty or len(hist) < 2:
        raise RuntimeError(f"Insufficient yfinance daily history for {ticker}")
    prev_close = float(hist["Close"].iloc[-2])
    last_close = float(hist["Close"].iloc[-1])
    vol: Optional[int] = None
    try:
        vol = int(hist["Volume"].iloc[-1])
    except Exception:
        vol = None

    price = last_close
    try:
        fi = getattr(tkr, "fast_info", None)
        if fi is not None:
            lp = fi.get("last_price") if isinstance(fi, dict) else getattr(fi, "last_price", None)
            if lp is not None and float(lp) > 0:
                price = float(lp)
            lv = fi.get("last_volume") if isinstance(fi, dict) else getattr(fi, "last_volume", None)
            if lv is not None and int(lv) > 0:
                vol = int(lv)
    except Exception:
        pass

    return round(price, 2), round(prev_close, 2), vol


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


def fetch_recent_news_24h(ticker: str, now_utc: datetime.datetime, max_items: int = 2) -> List[Dict[str, Any]]:
    cutoff = now_utc - datetime.timedelta(hours=24)
    out: List[Dict[str, Any]] = []
    try:
        items = yf.Ticker(ticker).news or []
    except Exception:
        return []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        content = raw.get("content") if isinstance(raw.get("content"), dict) else raw
        title = str(content.get("title") or raw.get("title") or "").strip()
        if not title:
            continue
        pub_raw = content.get("provider")
        publisher = str(pub_raw.get("displayName") or "").strip() if isinstance(pub_raw, dict) else str(raw.get("publisher") or pub_raw or "").strip()
        canon = content.get("canonicalUrl")
        link = str(canon.get("url") or "").strip() if isinstance(canon, dict) else ""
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
        out.append({"ticker": ticker, "title": title, "publisher": publisher, "published_at": pub_dt.isoformat(), "url": link})
        if len(out) >= max_items:
            break
    return out


def build_discord_brief(report: Dict[str, Any]) -> str:
    spy, qqq = report["spy"], report["qqq"]
    lines = [
        f"🌅 **Qullamaggie Morning Brief — {report['session_date']}**",
        f"Regime: **{report['market_regime']}** | SPY **${spy['price']:.2f}** ({spy['gap_pct']:+.2f}%) | QQQ **${qqq['price']:.2f}** ({qqq['gap_pct']:+.2f}%)",
        f"Rule: {report['volume_rule']}",
        "",
    ]
    if report["gapping_above_pivot"]:
        lines.append("**Gapping Above Pivot (watch 5m ORH + vol):**")
        for g in report["gapping_above_pivot"]:
            lines.append(f"• `{g['ticker']}` ${g['price']:.2f} > pivot ${g['entry_trigger']:.2f} ({g['gap_pct']:+.2f}% gap)")
        lines.append("")
    if report["close_to_entry"]:
        lines.append("**Close to Entry Trigger (≤2.5% or ≤0.5× ADR):**")
        for e in report["close_to_entry"][:10]:
            lines.append(f"• `{e['ticker']}` ${e['price']:.2f} → pivot ${e['entry_trigger']:.2f} ({e['dist_pct']:+.2f}% away)")
        lines.append("")
    if report["close_to_stop"]:
        lines.append("**Close to Stop Loss:**")
        for s in report["close_to_stop"][:10]:
            tag = " 🚨 **BELOW STOP**" if s["below_stop"] else ""
            lines.append(f"• `{s['ticker']}` ({s['status']}) ${s['price']:.2f} vs stop ${s['stop_loss']:.2f} ({s['dist_pct']:+.2f}%){tag}")
        lines.append("")
    if report["close_to_tp"]:
        lines.append("**Close to TP1 / TP2:**")
        for tp in report["close_to_tp"]:
            lines.append(f"• `{tp['ticker']}` {tp['level_name']} ${tp['level_price']:.2f} (now ${tp['price']:.2f}, {tp['dist_pct']:+.2f}%)")
        lines.append("")
    if report["earnings_watch"]:
        lines.append("**Earnings Risk:**")
        for er in report["earnings_watch"]:
            lines.append(f"• `{er['ticker']}`: **{er['severity']}** ({er['date']}, {er['days_away']}d)")
        lines.append("")
    if report["dilution_watch"]:
        lines.append("**Active Dilution/Shelf Filings:**")
        for d in report["dilution_watch"][:6]:
            forms = ", ".join([f"{x.get('form')} ({x.get('date')})" for x in d.get("filings", [])[:2]])
            lines.append(f"• `{d['ticker']}`: {forms}")
    return "\n".join(lines).strip()


def post_discord(webhook_url: str, message: str) -> int:
    chunks = chunk_discord_message(message, max_len=1950)
    for chunk in chunks:
        payload = json.dumps({"content": chunk}).encode("utf-8")
        req = urllib.request.Request(
            webhook_url,
            data=payload,
            headers={"Content-Type": "application/json", "User-Agent": "QullamaggieMorningBrief/1.0"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            if resp.status >= 300:
                raise RuntimeError(f"Discord webhook HTTP {resp.status}")
        if len(chunks) > 1:
            time.sleep(0.5)
    return len(chunks)


def main() -> int:
    try:
        force_run = os.environ.get("FORCE_RUN", "").strip() == "1"
        send_discord = os.environ.get("SEND_DISCORD", "1").strip() != "0"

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
        out_path = os.environ.get("OUTPUT_PATH", "morning_report.json")

        raw_wl = load_json_optional(wl_path) or {}
        raw_scr = load_json_optional(inp_path) or {}

        regime = "Unknown"
        if isinstance(raw_scr, dict) and isinstance(raw_scr.get("meta"), dict):
            regime = str(raw_scr["meta"].get("market_regime") or "Unknown")
        vol_rule = (
            "Require >=1.5x vol pace; standard 0.5%-1.0% risk."
            if regime == "Risk-On"
            else ("Require >=2.0x vol pace; half risk (0.25%-0.5%)." if regime == "Cautious" else "Paused / cash focus (Risk-Off).")
        )

        by_ticker: Dict[str, Dict[str, Any]] = {}
        for r in (raw_scr.get("setups") if isinstance(raw_scr, dict) else (raw_scr if isinstance(raw_scr, list) else [])):
            if isinstance(r, dict) and r.get("ticker"):
                by_ticker[str(r["ticker"]).upper().strip()] = dict(r)
        if isinstance(raw_wl, dict):
            for key in ("watching", "open"):
                for r in (raw_wl.get(key) or []):
                    if isinstance(r, dict) and r.get("ticker"):
                        by_ticker[str(r["ticker"]).upper().strip()] = dict(r)

        spy_px, spy_prev, spy_vol = fetch_open_quote("SPY")
        qqq_px, qqq_prev, qqq_vol = fetch_open_quote("QQQ")
        spy_info = {"price": spy_px, "prev_close": spy_prev, "gap_pct": round((spy_px / spy_prev - 1.0) * 100.0, 2), "volume": spy_vol}
        qqq_info = {"price": qqq_px, "prev_close": qqq_prev, "gap_pct": round((qqq_px / qqq_prev - 1.0) * 100.0, 2), "volume": qqq_vol}

        close_to_entry: List[Dict[str, Any]] = []
        gapping_above_pivot: List[Dict[str, Any]] = []
        close_to_stop: List[Dict[str, Any]] = []
        close_to_tp: List[Dict[str, Any]] = []
        earnings_watch: List[Dict[str, Any]] = []
        dilution_watch: List[Dict[str, Any]] = []
        news_alerts: List[Dict[str, Any]] = []

        for sym in sorted(by_ticker.keys()):
            rec = by_ticker[sym]
            try:
                px, prev_c, vol = fetch_open_quote(sym)
            except Exception as exc:
                print(f"[WARN] Skipping {sym} quote: {exc}", file=sys.stderr)
                continue
            earn_dt = fetch_next_earnings(sym, today_et)
            ev = evaluate_morning_ticker(rec, px, prev_c, volume=vol, next_earnings=earn_dt, today=today_et)
            if ev["gapping_above_pivot"]:
                gapping_above_pivot.append(ev["gapping_above_pivot"])
            if ev["close_to_entry"]:
                close_to_entry.append(ev["close_to_entry"])
            if ev["close_to_stop"]:
                close_to_stop.append(ev["close_to_stop"])
            close_to_tp.extend(ev["close_to_tp"])
            if ev["earnings_flag"]:
                earnings_watch.append(ev["earnings_flag"])
            if ev["dilution_flag"]:
                dilution_watch.append(ev["dilution_flag"])
            news_alerts.extend(fetch_recent_news_24h(sym, now_utc, max_items=2))

        close_to_entry.sort(key=lambda x: x["dist_pct"])
        close_to_stop.sort(key=lambda x: (x["priority"], x["dist_pct"]))

        report: Dict[str, Any] = {
            "generated_at": now_utc.isoformat(),
            "session_date": session_date,
            "market_regime": regime,
            "volume_rule": vol_rule,
            "spy": spy_info,
            "qqq": qqq_info,
            "gapping_above_pivot": gapping_above_pivot,
            "close_to_entry": close_to_entry,
            "close_to_stop": close_to_stop,
            "close_to_tp": close_to_tp,
            "earnings_watch": earnings_watch,
            "dilution_watch": dilution_watch,
            "news_alerts": news_alerts,
        }
        write_json_atomic(out_path, report)

        chunks_sent = 0
        if send_discord and webhook_url:
            chunks_sent = post_discord(webhook_url, build_discord_brief(report))

        print(
            f"OK | session={session_date} | regime={regime} | gap_above={len(gapping_above_pivot)} | "
            f"near_entry={len(close_to_entry)} | near_stop={len(close_to_stop)} | near_tp={len(close_to_tp)} | "
            f"earn={len(earnings_watch)} | discord_chunks={chunks_sent} -> {out_path}"
        )
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())