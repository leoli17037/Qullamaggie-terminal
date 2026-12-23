"""Free LONG-ONLY Qullamaggie Market-Wide Screener (screener.py) — Massive API Free Basic Tier.

Tuned specifically for Massive API Free Basic plan (EOD data only, 5 calls/min, 2Y history):
  - Uses ONLY grouped_daily (/v2/aggs/grouped/locale/us/market/stocks/{date}?adjusted=true)
    for price history: 1 API call returns ALL US common stocks + SPY + QQQ for that day!
  - Walks back ~68 trading days (~14 min at 12.5s/call) — zero per-ticker bar requests needed.
  - Only calls /v3/reference/tickers/{ticker} for the final shortlisted setups (max 15).
  - Handles HTTP 429 with explicit retry + backoff and fails loudly if retries exhaust.
  - ZERO hardcoded ticker lists, ZERO fallbacks, ZERO fake scores/labels, ZERO TradingView.

Required Environment Variable:
  MASSIVE_API_KEY          - Massive API key (fails loudly with exit code 1 if missing).

Optional Environment Variables:
  MASSIVE_SLEEP_SECONDS    - Delay between API calls (default: "12.5" for 5 calls/min).
                             On paid Starter tier ($29/mo+), set to "0.2".
  TRADING_DAYS_LOOKBACK    - Number of completed trading days to pull (default: "68"; covers 3M/50SMA/20ADR/14ATR).
  MIN_PRICE                - Minimum share price filter (default: "5.0").
  MIN_DOLLAR_VOL           - Minimum 20D avg daily dollar volume (default: "20000000" = $20M).
  MIN_ADR20                - Hard ADR(20)% floor (default: "4.0" — drops slow movers like COST/V/REGN).
  MAX_RESULTS              - Max final setups written to screener_results.json (default: "15").
  OUTPUT_PATH              - Output JSON path (default: "screener_results.json").
"""

from __future__ import annotations

import datetime
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

BASE_URL = "https://api.massive.com"


# ---------------------------------------------------------------------------
# Environment Configuration (Fail Loudly on Missing Key)
# ---------------------------------------------------------------------------
def require_api_key() -> str:
    key = os.environ.get("MASSIVE_API_KEY", "").strip()
    if not key:
        raise RuntimeError(
            "FATAL: MASSIVE_API_KEY environment variable is missing or empty. "
            "Add MASSIVE_API_KEY in GitHub Actions Secrets or your shell environment."
        )
    return key


def get_config() -> Dict[str, Any]:
    lookback = int(os.environ.get("TRADING_DAYS_LOOKBACK", "68"))
    if lookback < 55:
        raise RuntimeError(f"TRADING_DAYS_LOOKBACK must be >= 55 for 50D SMA (got {lookback}).")
    return {
        "api_key": require_api_key(),
        "sleep_sec": float(os.environ.get("MASSIVE_SLEEP_SECONDS", "12.5")),
        "lookback_days": lookback,
        "min_price": float(os.environ.get("MIN_PRICE", "5.0")),
        "min_dollar_vol": float(os.environ.get("MIN_DOLLAR_VOL", "20000000")),
        "min_adr20": float(os.environ.get("MIN_ADR20", "4.0")),
        "max_results": int(os.environ.get("MAX_RESULTS", "15")),
        "output_path": os.environ.get("OUTPUT_PATH", "screener_results.json"),
    }


# ---------------------------------------------------------------------------
# Massive REST Client (strict 5/min throttling + HTTP 429 retry/backoff)
# ---------------------------------------------------------------------------
class MassiveClient:
    def __init__(self, api_key: str, sleep_sec: float = 12.5, max_retries: int = 4) -> None:
        self.api_key = api_key
        self.sleep_sec = max(0.0, sleep_sec)
        self.max_retries = max_retries
        self._last_call_ts = 0.0

    def _throttle(self) -> None:
        if self.sleep_sec <= 0 or self._last_call_ts <= 0:
            return
        elapsed = time.monotonic() - self._last_call_ts
        if elapsed < self.sleep_sec:
            time.sleep(self.sleep_sec - elapsed)

    def get_json(self, path: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        q = dict(params or {})
        q["apiKey"] = self.api_key
        url = f"{BASE_URL}{path}?{urllib.parse.urlencode(q)}"
        req = urllib.request.Request(url, headers={"User-Agent": "QullamaggieScreener/3.0"})

        last_err: Optional[Exception] = None
        for attempt in range(self.max_retries + 1):
            self._throttle()
            self._last_call_ts = time.monotonic()
            try:
                with urllib.request.urlopen(req, timeout=45) as resp:
                    raw = resp.read().decode("utf-8")
                data = json.loads(raw)
                if data.get("status") == "ERROR":
                    raise RuntimeError(f"Massive API error on {path}: {data.get('error', data.get('message', 'unknown'))}")
                return data
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", errors="ignore")[:300]
                if exc.code == 429 and attempt < self.max_retries:
                    backoff = max(self.sleep_sec, 15.0) * (attempt + 1)
                    print(f"[429] Rate limited on {path} (attempt {attempt+1}/{self.max_retries}); backing off {backoff:.1f}s...", file=sys.stderr)
                    time.sleep(backoff)
                    last_err = RuntimeError(f"Massive API HTTP 429 on {path}: {body}")
                    continue
                raise RuntimeError(f"Massive API HTTP {exc.code} on {path}: {body}") from exc
            except (urllib.error.URLError, json.JSONDecodeError) as exc:
                last_err = exc
                if attempt < self.max_retries:
                    time.sleep(5.0 * (attempt + 1))
                    continue
                raise RuntimeError(f"Massive API request failed on {path}: {exc}") from exc

        raise RuntimeError(f"Massive API retries exhausted on {path}: {last_err}")

    def fetch_grouped_daily(self, date_str: str) -> List[Dict[str, Any]]:
        path = f"/v2/aggs/grouped/locale/us/market/stocks/{date_str}"
        data = self.get_json(path, {"adjusted": "true"})
        return list(data.get("results") or [])

    def fetch_ticker_details(self, ticker: str) -> Dict[str, Any]:
        """Return ticker details; return {} cleanly on 404 (never guesses sector/name)."""
        path = f"/v3/reference/tickers/{urllib.parse.quote(ticker)}"
        try:
            data = self.get_json(path)
            return dict(data.get("results") or {})
        except RuntimeError as exc:
            if "HTTP 404" in str(exc):
                return {}
            raise


# ---------------------------------------------------------------------------
# Symbol & Pure Math Helpers
# ---------------------------------------------------------------------------
def is_common_stock_symbol(ticker: str) -> bool:
    """Exclude warrants, units, rights, preferreds, and odd dotted tickers."""
    return bool(ticker) and len(ticker) <= 5 and ticker.isalpha() and ticker.isupper()


def sma(values: List[float], period: int) -> Optional[float]:
    if len(values) < period or period <= 0:
        return None
    return sum(values[-period:]) / float(period)


def compute_atr14(bars: List[Dict[str, float]]) -> Optional[float]:
    if len(bars) < 15:
        return None
    trs: List[float] = []
    for i in range(1, len(bars)):
        h, l, prev_c = bars[i]["h"], bars[i]["l"], bars[i - 1]["c"]
        trs.append(max(h - l, abs(h - prev_c), abs(l - prev_c)))
    return (sum(trs[-14:]) / 14.0) if len(trs) >= 14 else None


def compute_adr20_pct(bars: List[Dict[str, float]]) -> Optional[float]:
    if len(bars) < 20:
        return None
    ratios: List[float] = []
    for b in bars[-20:]:
        if b["l"] <= 0:
            return None
        ratios.append((b["h"] - b["l"]) / b["l"] * 100.0)
    return sum(ratios) / 20.0


def pct_change(current: float, prior: float) -> Optional[float]:
    if prior <= 0:
        return None
    return (current / prior - 1.0) * 100.0


# ---------------------------------------------------------------------------
# Pull ~68 Completed Trading Days via grouped_daily (1 Call Per Day!)
# ---------------------------------------------------------------------------
def collect_market_history(client: MassiveClient, target_trading_days: int) -> Tuple[List[str], Dict[str, List[Dict[str, float]]]]:
    """Walk backward weekday-by-weekday from yesterday until target_trading_days non-empty
    grouped_daily snapshots are collected. Skips market holidays automatically (0 bars returned).
    Returns (dates_oldest_first, ticker_bars_map)."""
    today = datetime.date.today()
    day = today - datetime.timedelta(days=1)
    max_calendar_scan = int(target_trading_days * 1.7) + 15

    daily_snapshots: List[Tuple[str, Dict[str, Dict[str, float]]]] = []
    for _ in range(max_calendar_scan):
        if len(daily_snapshots) >= target_trading_days:
            break
        if day.weekday() >= 5:  # skip Sat/Sun
            day -= datetime.timedelta(days=1)
            continue
        d_str = day.strftime("%Y-%m-%d")
        rows = client.fetch_grouped_daily(d_str)
        if not rows:
            # Market holiday or no EOD data published yet for this date
            day -= datetime.timedelta(days=1)
            continue
        snap: Dict[str, Dict[str, float]] = {}
        for r in rows:
            sym = str(r.get("T") or "")
            if not is_common_stock_symbol(sym):
                continue
            try:
                snap[sym] = {
                    "o": float(r["o"]),
                    "h": float(r["h"]),
                    "l": float(r["l"]),
                    "c": float(r["c"]),
                    "v": float(r["v"]),
                }
            except (KeyError, TypeError, ValueError):
                continue
        if snap:
            daily_snapshots.append((d_str, snap))
        day -= datetime.timedelta(days=1)

    if len(daily_snapshots) < 55:
        raise RuntimeError(
            f"FATAL: Only collected {len(daily_snapshots)} trading days from Massive grouped_daily (need >= 55)."
        )

    daily_snapshots.reverse()  # oldest -> newest
    dates = [d for d, _ in daily_snapshots]

    # Build contiguous per-ticker bar arrays from latest snapshot's active tickers
    latest_syms = set(daily_snapshots[-1][1].keys())
    history: Dict[str, List[Dict[str, float]]] = {}
    for sym in latest_syms:
        bars: List[Dict[str, float]] = []
        for _, snap in daily_snapshots:
            b = snap.get(sym)
            if b is not None:
                bars.append(b)
        if len(bars) >= 55:
            history[sym] = bars

    return dates, history


# ---------------------------------------------------------------------------
# Real Market Regime Detection (SPY & QQQ vs 10D/20D/50D SMA & Slope)
# ---------------------------------------------------------------------------
def index_regime_details(sym: str, bars: Optional[List[Dict[str, float]]]) -> Dict[str, Any]:
    if not bars or len(bars) < 55:
        raise RuntimeError(f"FATAL: Missing or insufficient grouped_daily history for regime index {sym}.")
    closes = [b["c"] for b in bars]
    last = closes[-1]
    s10 = sma(closes, 10)
    s20 = sma(closes, 20)
    s50 = sma(closes, 50)
    s10_prev = sma(closes[:-5], 10)
    s20_prev = sma(closes[:-5], 20)
    s50_prev = sma(closes[:-10], 50)
    assert s10 is not None and s20 is not None and s50 is not None
    assert s10_prev is not None and s20_prev is not None and s50_prev is not None

    pts = int(last > s10) + int(last > s20) + int(last > s50)
    slope_up = (s10 >= s10_prev) and (s20 >= s20_prev)
    p1m = pct_change(last, closes[-22]) if len(closes) >= 22 else None
    p3m = pct_change(last, closes[-64]) if len(closes) >= 64 else None
    return {
        "symbol": sym,
        "close": round(last, 2),
        "sma10": round(s10, 2),
        "sma20": round(s20, 2),
        "sma50": round(s50, 2),
        "slope10_up": s10 >= s10_prev,
        "slope20_up": s20 >= s20_prev,
        "slope50_up": s50 >= s50_prev,
        "above_count": pts,
        "slope_up": slope_up,
        "pct1m": round(p1m, 2) if p1m is not None else None,
        "pct3m": round(p3m, 2) if p3m is not None else None,
        "note": f"{sym} {last:.2f} | 10SMA {s10:.2f} | 20SMA {s20:.2f} | 50SMA {s50:.2f}",
    }


def detect_market_regime(spy_info: Dict[str, Any], qqq_info: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    total = spy_info["above_count"] + qqq_info["above_count"]
    both_short_up = spy_info["slope_up"] and qqq_info["slope_up"]
    if total >= 6 and both_short_up:
        regime = "Risk-On"
        playbook = {
            "maxRiskPct": 1.0,
            "sizingNote": "Standard 0.5%–1.0% account risk per trade.",
            "partialRule": "Take 1/3–1/2 partial after 3–5 days of expansion.",
            "trailRule": "Move stop to BE; trail remainder on daily close below 10D SMA (no blind 4R cap).",
        }
    elif total >= 3:
        regime = "Cautious"
        playbook = {
            "maxRiskPct": 0.5,
            "sizingNote": "Reduced 0.25%–0.5% account risk per trade; require >=2.0x breakout volume pace.",
            "partialRule": "Take 1/3 partial at 2.0R to protect gains in choppy tape.",
            "trailRule": "Move stop to BE after partial; tighter 10D SMA daily-close trail on remainder.",
        }
    else:
        regime = "Risk-Off"
        playbook = {
            "maxRiskPct": 0.0,
            "sizingNote": "CASH / stay flat. Only A+ Episodic Pivots with minimal pilot size if attempted.",
            "partialRule": "Protect capital first; take quick partials into strength.",
            "trailRule": "Tight hard stop only; avoid overnight exposure in weak breadth.",
        }
    return regime, playbook


# ---------------------------------------------------------------------------
# Strict Qullamaggie Candidate Evaluation (ZERO Fallbacks / ZERO Quotas)
# ---------------------------------------------------------------------------
def evaluate_candidate(
    sym: str,
    bars: List[Dict[str, float]],
    spy_info: Dict[str, Any],
    regime: str,
    playbook: Dict[str, Any],
    min_price: float,
    min_dollar_vol: float,
    min_adr20: float,
    as_of_date: str,
) -> Optional[Dict[str, Any]]:
    if len(bars) < 55:
        return None
    opens = [b["o"] for b in bars]
    highs = [b["h"] for b in bars]
    lows = [b["l"] for b in bars]
    closes = [b["c"] for b in bars]
    vols = [b["v"] for b in bars]

    close = closes[-1]
    avg_vol20 = sum(vols[-20:]) / 20.0
    avg_dollar_vol20 = close * avg_vol20
    if close < min_price or avg_dollar_vol20 < min_dollar_vol:
        return None

    adr20 = compute_adr20_pct(bars)
    atr14 = compute_atr14(bars)
    if adr20 is None or adr20 < min_adr20:
        return None  # HARD ADR(20) >= 4.0% floor

    pct1m = pct_change(close, closes[-22]) if len(closes) >= 22 else None
    pct3m = pct_change(close, closes[-64]) if len(closes) >= 64 else None
    if not ((pct1m is not None and pct1m >= 15.0) or (pct3m is not None and pct3m >= 30.0)):
        return None

    s10 = sma(closes, 10)
    s20 = sma(closes, 20)
    s50 = sma(closes, 50)
    if s10 is None or s20 is None or s50 is None:
        return None
    s10_prev = sma(closes[:-5], 10) or s10
    s20_prev = sma(closes[:-5], 20) or s20
    s50_prev = sma(closes[:-10], 50) or s50

    hi_window = max(highs)
    dist_high_pct = (1.0 - close / hi_window) * 100.0 if hi_window > 0 else 100.0
    if dist_high_pct > 18.0:
        return None

    # Rising 50D SMA & price above 50D SMA
    if close < s50 or s50 < s50_prev:
        return None

    vol3 = sum(vols[-3:]) / 3.0
    vol_dryup_ratio = round(vol3 / avg_vol20, 2) if avg_vol20 > 0 else 1.0

    h10, l10 = max(highs[-10:]), min(lows[-10:])
    range10_pct = ((h10 - l10) / l10) * 100.0 if l10 > 0 else adr20
    h_prev20, l_prev20 = max(highs[-30:-10]), min(lows[-30:-10])
    range_prev20_pct = ((h_prev20 - l_prev20) / l_prev20) * 100.0 if l_prev20 > 0 else range10_pct
    contraction_ratio = round(range10_pct / range_prev20_pct, 2) if range_prev20_pct > 0 else 1.0

    # EP gap-up detection in last 5 trading days (>= 8% gap on >= 2x 20D avg vol)
    gap_pct = 0.0
    gap_vol_mult = 0.0
    prior_3m_pre_gap = pct3m if pct3m is not None else 0.0
    for i in range(max(1, len(bars) - 5), len(bars)):
        prev_c = closes[i - 1]
        if prev_c <= 0:
            continue
        g = (opens[i] / prev_c - 1.0) * 100.0
        vm = vols[i] / avg_vol20 if avg_vol20 > 0 else 0.0
        if g > gap_pct and vm >= 2.0:
            gap_pct = g
            gap_vol_mult = vm
            if i >= 64:
                prior_3m_pre_gap = pct_change(closes[i - 1], closes[i - 64]) or 0.0

    is_ep = gap_pct >= 8.0 and gap_vol_mult >= 2.0 and dist_high_pct <= 12.0 and prior_3m_pre_gap <= 40.0
    is_htf = (
        ((pct1m is not None and pct1m >= 30.0) or (pct3m is not None and pct3m >= 60.0))
        and dist_high_pct <= 15.0
        and close >= s20 * 0.98
    )
    if is_ep:
        setup_type = "Episodic Pivot"
    elif is_htf:
        setup_type = "High Tight Flag"
    elif close >= s20 * 0.985 and s10 >= s10_prev and s20 >= s20_prev:
        setup_type = "VCP"
    else:
        return None

    # ORH / LOD Stop Rule (capped strictly at 1.0x ADR(20))
    prev_high = round(highs[-1], 2)
    prev_low = round(lows[-1], 2)
    entry_trigger = round(max(h10, prev_high) * 1.001, 2)
    max_stop_dist = entry_trigger * (adr20 / 100.0) * 1.0
    lod_stop = round(prev_low * 0.998, 2)
    if entry_trigger - lod_stop <= max_stop_dist and lod_stop < entry_trigger:
        stop_loss = lod_stop
        stop_basis = "LOD"
    else:
        stop_loss = round(entry_trigger - max_stop_dist, 2)
        stop_basis = "1.0x ADR cap"
    risk = max(entry_trigger - stop_loss, 0.01)
    stop_width_pct = (risk / entry_trigger) * 100.0
    stop_adr_ratio = round(stop_width_pct / adr20, 2)

    spy_1m = spy_info.get("pct1m")
    rs_vs_spy = round(pct1m - spy_1m, 2) if (pct1m is not None and spy_1m is not None) else None

    # Transparent Formula Score (0-100)
    mom_pts = 0.0
    if pct1m is not None:
        mom_pts += 10.0 if pct1m >= 25 else (7.5 if pct1m >= 15 else 3.0)
    if pct3m is not None:
        mom_pts += 10.0 if pct3m >= 50 else (7.0 if pct3m >= 30 else 3.0)
    mom_pts += 6.0 if dist_high_pct <= 5 else (4.0 if dist_high_pct <= 10 else 2.0)
    if rs_vs_spy is not None:
        mom_pts += 4.0 if rs_vs_spy >= 10 else (2.5 if rs_vs_spy >= 3 else 1.0)
    mom_score = int(round(min(30, mom_pts)))

    base_pts = 0.0
    if close > s10:
        base_pts += 4.0
    if close > s20:
        base_pts += 4.0
    if s10 > s20 > s50:
        base_pts += 5.0
    if s10 >= s10_prev and s20 >= s20_prev:
        base_pts += 4.0
    base_pts += 7.0 if contraction_ratio <= 0.60 else (5.0 if contraction_ratio <= 0.85 else (3.0 if contraction_ratio <= 1.05 else 1.0))
    base_pts += 6.0 if stop_adr_ratio <= 0.85 else (4.5 if stop_adr_ratio <= 1.00 else 1.5)
    base_score = int(round(min(30, base_pts)))

    vol_pts = 0.0
    if setup_type == "Episodic Pivot":
        vol_pts += 12.0 if gap_vol_mult >= 3.0 else 9.0
    elif vol_dryup_ratio <= 0.65:
        vol_pts += 12.0
    elif vol_dryup_ratio <= 0.85:
        vol_pts += 9.0
    elif vol_dryup_ratio <= 1.05:
        vol_pts += 6.0
    else:
        vol_pts += 2.0
    vol_pts += 8.0 if avg_dollar_vol20 >= 100_000_000 else (6.0 if avg_dollar_vol20 >= 50_000_000 else 4.0)
    vol_score = int(round(min(20, vol_pts)))

    speed_pts = 10.0 if adr20 >= 6.0 else (7.5 if adr20 >= 5.0 else 5.0)
    speed_pts += 10.0 if regime == "Risk-On" else (6.0 if regime == "Cautious" else 2.0)
    speed_score = int(round(min(20, speed_pts)))

    total = mom_score + base_score + vol_score + speed_score
    tier = "A-Tier (Strong)" if total >= 80 else ("B-Tier (Solid)" if total >= 65 else "C-Tier (Watch)")

    flags = ["Earnings, SEC Form 4 & S-3/ATM filings not fetched by Massive grouped_daily — verify before entry"]
    if stop_basis == "1.0x ADR cap":
        flags.append(f"LOD ({prev_low:.2f}) exceeds 1.0x ADR(20) — stop capped at 1.0x ADR ({stop_loss:.2f})")
    if regime == "Risk-Off":
        flags.append("Market regime is Risk-Off — stay in cash / pilot A+ EP only")

    stop_rule = (
        f"Enter on ORH break above {entry_trigger:.2f}; hard stop {stop_loss:.2f} "
        f"({stop_basis}, -{stop_width_pct:.2f}% = {stop_adr_ratio:.2f}x ADR20 <= 1.0x cap)."
    )
    m1_s = f"{pct1m:+.1f}%" if pct1m is not None else "n/a"
    m3_s = f"{pct3m:+.1f}%" if pct3m is not None else "n/a"
    rs_s = f"{rs_vs_spy:+.1f}% vs SPY (1M)" if rs_vs_spy is not None else "n/a"
    if setup_type == "Episodic Pivot":
        reasoning = f"EP gap +{gap_pct:.1f}% on {gap_vol_mult:.1f}x vol; ADR(20) {adr20:.2f}%; {dist_high_pct:.1f}% off {len(bars)}D high; {rs_s}."
    else:
        reasoning = (
            f"{m1_s} 1M / {m3_s} 3M ({rs_s}); ADR(20) {adr20:.2f}%; {dist_high_pct:.1f}% off {len(bars)}D high; "
            f"10D/20D contraction {contraction_ratio:.2f}x; 3D/20D vol {vol_dryup_ratio:.2f}x."
        )

    return {
        "ticker": sym,
        "name": "",
        "sector": "",
        "status": "WATCHING",
        "setup_type": setup_type,
        "score": total,
        "grade_tier": tier,
        "score_breakdown": {
            "total": total,
            "tier": tier,
            "momentum": mom_score,
            "base": base_score,
            "volume": vol_score,
            "catalyst": speed_score,
        },
        "entry_trigger": entry_trigger,
        "stop_loss": stop_loss,
        "target_1": round(entry_trigger + 2.0 * risk, 2),
        "target_2": None if regime == "Risk-On" else round(entry_trigger + 4.0 * risk, 2),
        "current_price": round(close, 2),
        "sma10": round(s10, 2),
        "sma20": round(s20, 2),
        "sma50": round(s50, 2),
        "adr20": round(adr20, 2),
        "adr_pct": round(adr20, 2),
        "atr14": round(atr14, 2) if atr14 is not None else None,
        "stop_adr_ratio": stop_adr_ratio,
        "pct1m": round(pct1m, 2) if pct1m is not None else None,
        "pct3m": round(pct3m, 2) if pct3m is not None else None,
        "relStrengthVsSpy": rs_vs_spy,
        "prevLow": prev_low,
        "prevHigh": prev_high,
        "dist_high_pct": round(dist_high_pct, 2),
        "vol_dryup_ratio": vol_dryup_ratio,
        "contraction_ratio": contraction_ratio,
        "gap_pct": round(gap_pct, 2),
        "stopRule": stop_rule,
        "exitPlaybook": playbook["trailRule"],
        "risk_flags": flags,
        "reasoning": reasoning,
        "notes": f"Avg$Vol20: ${avg_dollar_vol20/1e6:.1f}M | {playbook['partialRule']}",
        "date_added": as_of_date,
    }


def write_json_atomic(path: str, payload: Dict[str, Any]) -> None:
    target_dir = os.path.dirname(os.path.abspath(path))
    os.makedirs(target_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".screener_", suffix=".json", dir=target_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def run(cfg: Dict[str, Any]) -> Dict[str, Any]:
    client = MassiveClient(cfg["api_key"], sleep_sec=cfg["sleep_sec"])
    dates, history = collect_market_history(client, cfg["lookback_days"])
    as_of_date = dates[-1]

    spy_info = index_regime_details("SPY", history.get("SPY"))
    qqq_info = index_regime_details("QQQ", history.get("QQQ"))
    regime, playbook = detect_market_regime(spy_info, qqq_info)

    candidates: List[Dict[str, Any]] = []
    for sym, bars in history.items():
        if sym in ("SPY", "QQQ", "IWM", "DIA"):
            continue
        item = evaluate_candidate(
            sym=sym,
            bars=bars,
            spy_info=spy_info,
            regime=regime,
            playbook=playbook,
            min_price=cfg["min_price"],
            min_dollar_vol=cfg["min_dollar_vol"],
            min_adr20=cfg["min_adr20"],
            as_of_date=as_of_date,
        )
        if item is not None:
            candidates.append(item)

    candidates.sort(key=lambda x: x["score"], reverse=True)
    shortlist = candidates[: cfg["max_results"]]

    # Enrich ONLY the final shortlist (max 15) with real ticker details; leave blank if missing
    for item in shortlist:
        details = client.fetch_ticker_details(item["ticker"])
        item["name"] = str(details.get("name") or "").strip()
        item["sector"] = str(details.get("sic_description") or "").strip()

    return {
        "meta": {
            "source": "Massive API grouped_daily (Free Basic EOD)",
            "market_regime": regime,
            "stop_mode": "adaptive",
            "as_of": as_of_date,
            "trading_days_loaded": len(dates),
            "universe_scanned": len(history),
            "candidates_passed": len(candidates),
            "spy_note": spy_info["note"],
            "qqq_note": qqq_info["note"],
            "spy": spy_info,
            "qqq": qqq_info,
            "exit_playbook": playbook,
            "filters": {
                "min_price": cfg["min_price"],
                "min_dollar_vol": cfg["min_dollar_vol"],
                "min_adr20": cfg["min_adr20"],
                "forced_sector_quotas": False,
            },
            "disclaimer": "Massive Free Basic provides EOD data only. Verify earnings, SEC Form 4, and S-3/ATM filings manually.",
        },
        "setups": shortlist,
    }


def main() -> int:
    try:
        cfg = get_config()
        payload = run(cfg)
        write_json_atomic(cfg["output_path"], payload)
        m = payload["meta"]
        print(
            f"OK | as_of={m['as_of']} | days={m['trading_days_loaded']} | "
            f"scanned={m['universe_scanned']} | passed={m['candidates_passed']} | "
            f"wrote={len(payload['setups'])} setups | regime={m['market_regime']} -> {cfg['output_path']}"
        )
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())