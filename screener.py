"""Free LONG-ONLY Qullamaggie Market-Wide Screener (screener_v4.py) — Persistent Watchlist + Auto-Invalidation.

Tuned for Massive API Free Basic plan (EOD data only, 5 calls/min, 2Y history):
  - Uses ONLY grouped_daily (/v2/aggs/grouped/locale/us/market/stocks/{date}?adjusted=true)
    for price history: 1 API call returns ALL US common stocks + SPY + QQQ for that day!
  - Walks back ~68 trading days (~14 min at 12.5s/call) — zero per-ticker bar requests needed.
  - Only calls /v3/reference/tickers/{ticker}, SEC EDGAR (data.sec.gov), and yfinance earnings
    for the final shortlisted setups (max 15).
  - SEC EDGAR audit checks 90D dilution/shelf filings (S-3, S-3ASR, S-3/A, 424B5, 424B3,
    F-3, F-3ASR, POS AM) and 30D Form 4 filing counts (never guesses buy vs sell).
  - Handles HTTP 429 with explicit retry + backoff and fails loudly if retries exhaust.
  - ZERO hardcoded ticker lists, ZERO fallbacks, ZERO fake/proxy catalyst scores, ZERO TradingView.

v2 Scoring Calibration (100% Real Technical OHLCV — NO Proxy Catalyst Bucket):
  - momentum (0-30):      Real 1M/3M gains, RS vs SPY, and ADR(20) speed.
  - base (0-35):          Strict distance-from-high penalty (>5% sharp, >10% heavy),
                          10D/20D range contraction, and 10D SMA extension in ADR multiples.
  - volume (0-20):        Strict 3D/20D volume dry-up (<0.70 high, >1.40 penalized heavily).
  - risk_geometry (0-15): ORH/LOD stop sweet spot (0.40x-0.85x ADR20); penalizes ultra-tight
                          noisy stops (<0.30x ADR) and wide stops hitting the 1.0x ADR cap.
  - catalyst: null        (Massive grouped_daily does NOT provide earnings/SEC/news data.)

v2 Grade Tiers:
  - >= 80:  A+ (Strong)
  - 68-79:  B-Tier (Watchlist)
  - < 68:   C-Tier (Monitor)

v2 Setup Classification (Strict — No Over-Labeling High Tight Flag):
  - High Tight Flag:   (pct1m >= 75% OR pct3m >= 90%) AND dist_high_pct <= 10% AND contraction_ratio <= 0.65
  - Episodic Pivot:    gap_pct >= 10% on >= 2.0x 20D avg vol, dist_high_pct <= 12%, prior_3m_pre_gap <= 40%
  - VCP:               contraction_ratio <= 0.75 AND dist_high_pct <= 10%
  - Momentum Breakout: otherwise (aligned above rising 10D/20D/50D SMAs)

Required Environment Variable:
  MASSIVE_API_KEY          - Massive API key (fails loudly with exit code 1 if missing).

Optional Environment Variables:
  MASSIVE_SLEEP_SECONDS    - Delay between API calls (default: "12.5" for 5 calls/min).
                             On paid Starter tier ($29/mo+), set to "0.2".
  TRADING_DAYS_LOOKBACK    - Number of completed trading days to pull (default: "68").
  MIN_PRICE                - Minimum share price filter (default: "5.0").
  MIN_DOLLAR_VOL           - Minimum 20D avg daily dollar volume (default: "20000000" = $20M).
  MIN_ADR20                - Hard ADR(20)% floor (default: "4.0").
  MAX_RESULTS              - Max final setups written to screener_results.json (default: "15").
  OUTPUT_PATH              - Output JSON path (default: "screener_results.json").
  WATCHLIST_PATH           - Persistent watchlist JSON path (default: "active_watchlist.json").
  MAX_WATCH_DAYS           - Max trading days before un-triggered WATCHING setup expires (default: "15").
  SEC_USER_AGENT           - Required descriptive User-Agent for SEC EDGAR requests
                             (default: "QullamaggieTerminal/1.0 (leoli17037@gmail.com)").
                             Customize via GitHub Actions env var or secret.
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
        "watchlist_path": os.environ.get("WATCHLIST_PATH", "active_watchlist.json"),
        "max_watch_days": int(os.environ.get("MAX_WATCH_DAYS", "15")),
        "sec_user_agent": os.environ.get("SEC_USER_AGENT", "QullamaggieTerminal/1.0 (leoli17037@gmail.com)").strip(),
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
        req = urllib.request.Request(url, headers={"User-Agent": "QullamaggieScreener/4.0"})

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
                    print(
                        f"[429] Rate limited on {path} (attempt {attempt+1}/{self.max_retries}); backing off {backoff:.1f}s...",
                        file=sys.stderr,
                    )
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


def compute_ext_10sma_adr(entry_trigger: float, sma10: float, close: float, adr20: float) -> float:
    """Extension of entry trigger above 10D SMA measured in daily ADR(20) multiples."""
    adr_dollars = close * (adr20 / 100.0)
    if adr_dollars <= 0:
        return 0.0
    return round((entry_trigger - sma10) / adr_dollars, 2)


# ---------------------------------------------------------------------------
# Strict v2 Classification & Rebalanced 100-Point Technical Scoring
# ---------------------------------------------------------------------------
def classify_setup_v2(
    pct1m: Optional[float],
    pct3m: Optional[float],
    dist_high_pct: float,
    contraction_ratio: float,
    gap_pct: float,
    gap_vol_mult: float,
    prior_3m_pre_gap: float,
) -> str:
    """Strict Qullamaggie setup labeling — stops over-labeling High Tight Flag."""
    m1 = pct1m if pct1m is not None else 0.0
    m3 = pct3m if pct3m is not None else 0.0

    # Genuine Episodic Pivot: >=10% gap up on >=2x volume holding tight near highs, not pre-extended
    if gap_pct >= 10.0 and gap_vol_mult >= 2.0 and dist_high_pct <= 12.0 and prior_3m_pre_gap <= 40.0:
        return "Episodic Pivot"

    # True High Tight Flag: massive pole (~75%+ 1M or ~90%+ 3M) + tight flag near highs
    if (m1 >= 75.0 or m3 >= 90.0) and dist_high_pct <= 10.0 and contraction_ratio <= 0.65:
        return "High Tight Flag"

    # Orderly contracting base near highs
    if contraction_ratio <= 0.75 and dist_high_pct <= 10.0:
        return "VCP"

    return "Momentum Breakout"


def score_technical_v2(
    pct1m: Optional[float],
    pct3m: Optional[float],
    rs_vs_spy: Optional[float],
    adr20: float,
    dist_high_pct: float,
    contraction_ratio: float,
    ext_10sma_adr: float,
    ma_stacked: bool,
    ma_rising: bool,
    vol_dryup_ratio: float,
    stop_adr_ratio: float,
    stop_basis: str,
    setup_type: str,
    gap_vol_mult: float = 0.0,
) -> Tuple[int, str, Dict[str, Any]]:
    """Pure 100-point technical score with ZERO proxy catalyst points:
      momentum (0-30) + base (0-35) + volume (0-20) + risk_geometry (0-15) = 100."""
    # 1. Momentum (0-30) — rewards true leaders without maxing every stock out
    mom_pts = 0.0
    if pct1m is not None:
        if pct1m >= 45:
            mom_pts += 10.0
        elif pct1m >= 30:
            mom_pts += 7.5
        elif pct1m >= 20:
            mom_pts += 5.0
        elif pct1m >= 15:
            mom_pts += 2.5
    if pct3m is not None:
        if pct3m >= 90:
            mom_pts += 10.0
        elif pct3m >= 60:
            mom_pts += 7.5
        elif pct3m >= 40:
            mom_pts += 5.0
        elif pct3m >= 30:
            mom_pts += 2.5
    if rs_vs_spy is not None:
        if rs_vs_spy >= 35:
            mom_pts += 5.0
        elif rs_vs_spy >= 20:
            mom_pts += 3.5
        elif rs_vs_spy >= 10:
            mom_pts += 2.0
        elif rs_vs_spy > 0:
            mom_pts += 1.0
    # ADR(20) speed (0-5)
    if adr20 >= 7.0:
        mom_pts += 5.0
    elif adr20 >= 5.5:
        mom_pts += 3.5
    elif adr20 >= 4.5:
        mom_pts += 2.0
    else:
        mom_pts += 1.0
    mom_score = int(round(min(30, max(0, mom_pts))))

    # 2. Base Quality (0-35) — strict dist_high penalty + contraction + 10D SMA extension (ADR)
    base_pts = 0.0
    # Distance from window high (0-12)
    if dist_high_pct <= 2.5:
        base_pts += 12.0
    elif dist_high_pct <= 5.0:
        base_pts += 9.5
    elif dist_high_pct <= 8.0:
        base_pts += 5.5
    elif dist_high_pct <= 10.0:
        base_pts += 3.0
    elif dist_high_pct <= 14.0:
        base_pts += 1.0
    else:
        base_pts += 0.0

    # 10D / 20D range contraction (0-10)
    if contraction_ratio <= 0.45:
        base_pts += 10.0
    elif contraction_ratio <= 0.55:
        base_pts += 8.0
    elif contraction_ratio <= 0.70:
        base_pts += 5.5
    elif contraction_ratio <= 0.90:
        base_pts += 3.0
    else:
        base_pts += 0.5

    # Extension above 10D SMA in ADR multiples (0-8)
    if 0.0 <= ext_10sma_adr <= 0.85:
        base_pts += 8.0
    elif -0.35 <= ext_10sma_adr <= 1.25:
        base_pts += 6.0
    elif ext_10sma_adr <= 1.65:
        base_pts += 3.5
    elif ext_10sma_adr <= 2.25:
        base_pts += 1.0
    else:
        base_pts += 0.0

    # MA alignment (0-5)
    if ma_stacked:
        base_pts += 3.0
    if ma_rising:
        base_pts += 2.0
    base_score = int(round(min(35, max(0, base_pts))))

    # 3. Volume Dry-Up (0-20) — strict pre-breakout contraction (penalizes >1.4x heavily)
    if setup_type == "Episodic Pivot":
        vol_pts = 18.0 if gap_vol_mult >= 3.5 else (14.0 if gap_vol_mult >= 2.5 else 10.0)
    elif vol_dryup_ratio < 0.55:
        vol_pts = 20.0
    elif vol_dryup_ratio < 0.70:
        vol_pts = 16.5
    elif vol_dryup_ratio < 0.85:
        vol_pts = 12.5
    elif vol_dryup_ratio <= 1.00:
        vol_pts = 8.5
    elif vol_dryup_ratio <= 1.20:
        vol_pts = 5.0
    elif vol_dryup_ratio <= 1.40:
        vol_pts = 2.5
    else:
        vol_pts = 0.0
    vol_score = int(round(min(20, max(0, vol_pts))))

    # 4. Risk Geometry (0-15) — sweet spot 0.40x-0.85x ADR(20) stop
    if stop_basis == "1.0x ADR cap":
        # Hit the 1.0x ADR cap because LOD was wider than 1.0x ADR
        rg_pts = 5.0
    elif 0.40 <= stop_adr_ratio <= 0.85:
        rg_pts = 15.0
    elif 0.30 <= stop_adr_ratio < 0.40 or 0.85 < stop_adr_ratio <= 0.95:
        rg_pts = 10.5
    elif stop_adr_ratio < 0.30:
        # Ultra-tight noisy stop easily wicked out
        rg_pts = 4.0
    else:
        rg_pts = 5.0
    rg_score = int(round(min(15, max(0, rg_pts))))

    total = mom_score + base_score + vol_score + rg_score
    if total >= 80:
        tier = "A+ (Strong)"
    elif total >= 68:
        tier = "B-Tier (Watchlist)"
    else:
        tier = "C-Tier (Monitor)"

    breakdown = {
        "total": total,
        "tier": tier,
        "momentum": mom_score,
        "base": base_score,
        "volume": vol_score,
        "risk_geometry": rg_score,
        "catalyst": None,
    }
    return total, tier, breakdown


# ---------------------------------------------------------------------------
# Pull ~68 Completed Trading Days via grouped_daily (1 Call Per Day!)
# ---------------------------------------------------------------------------
def collect_market_history(client: MassiveClient, target_trading_days: int) -> Tuple[List[str], Dict[str, List[Dict[str, float]]]]:
    today = datetime.date.today()
    day = today - datetime.timedelta(days=1)
    max_calendar_scan = int(target_trading_days * 1.7) + 15

    daily_snapshots: List[Tuple[str, Dict[str, Dict[str, float]]]] = []
    for _ in range(max_calendar_scan):
        if len(daily_snapshots) >= target_trading_days:
            break
        if day.weekday() >= 5:
            day -= datetime.timedelta(days=1)
            continue
        d_str = day.strftime("%Y-%m-%d")
        rows = client.fetch_grouped_daily(d_str)
        if not rows:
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

    daily_snapshots.reverse()
    dates = [d for d, _ in daily_snapshots]
    latest_syms = set(daily_snapshots[-1][1].keys())
    history: Dict[str, List[Dict[str, float]]] = {}
    for sym in latest_syms:
        bars = [snap[sym] for _, snap in daily_snapshots if sym in snap]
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
        return None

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
    if close < s50 or s50 < s50_prev:
        return None

    vol3 = sum(vols[-3:]) / 3.0
    vol_dryup_ratio = round(vol3 / avg_vol20, 2) if avg_vol20 > 0 else 1.0

    h10, l10 = max(highs[-10:]), min(lows[-10:])
    range10_pct = ((h10 - l10) / l10) * 100.0 if l10 > 0 else adr20
    h_prev20, l_prev20 = max(highs[-30:-10]), min(lows[-30:-10])
    range_prev20_pct = ((h_prev20 - l_prev20) / l_prev20) * 100.0 if l_prev20 > 0 else range10_pct
    contraction_ratio = round(range10_pct / range_prev20_pct, 2) if range_prev20_pct > 0 else 1.0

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

    setup_type = classify_setup_v2(
        pct1m=pct1m,
        pct3m=pct3m,
        dist_high_pct=dist_high_pct,
        contraction_ratio=contraction_ratio,
        gap_pct=gap_pct,
        gap_vol_mult=gap_vol_mult,
        prior_3m_pre_gap=prior_3m_pre_gap,
    )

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

    ext_10sma_adr = compute_ext_10sma_adr(entry_trigger, s10, close, adr20)
    spy_1m = spy_info.get("pct1m")
    rs_vs_spy = round(pct1m - spy_1m, 2) if (pct1m is not None and spy_1m is not None) else None

    ma_stacked = (s10 > s20 > s50)
    ma_rising = (s10 >= s10_prev and s20 >= s20_prev)

    total, tier, breakdown = score_technical_v2(
        pct1m=pct1m,
        pct3m=pct3m,
        rs_vs_spy=rs_vs_spy,
        adr20=adr20,
        dist_high_pct=dist_high_pct,
        contraction_ratio=contraction_ratio,
        ext_10sma_adr=ext_10sma_adr,
        ma_stacked=ma_stacked,
        ma_rising=ma_rising,
        vol_dryup_ratio=vol_dryup_ratio,
        stop_adr_ratio=stop_adr_ratio,
        stop_basis=stop_basis,
        setup_type=setup_type,
        gap_vol_mult=gap_vol_mult,
    )

    flags: List[str] = []
    if stop_basis == "1.0x ADR cap":
        flags.append(f"LOD ({prev_low:.2f}) exceeds 1.0x ADR(20) — stop capped at 1.0x ADR ({stop_loss:.2f})")
    elif stop_adr_ratio < 0.30:
        flags.append(f"Ultra-tight stop ({stop_adr_ratio:.2f}x ADR20) — high whipsaw risk")
    if ext_10sma_adr > 1.65:
        flags.append(f"Extended {ext_10sma_adr:.2f}x ADR above 10D SMA")
    if vol_dryup_ratio > 1.40 and setup_type != "Episodic Pivot":
        flags.append(f"Elevated 3D/20D volume ({vol_dryup_ratio:.2f}x) — no dry-up")
    if dist_high_pct > 10.0:
        flags.append(f"{dist_high_pct:.1f}% below {len(bars)}D high")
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
        reasoning = (
            f"EP gap +{gap_pct:.1f}% on {gap_vol_mult:.1f}x vol; ADR(20) {adr20:.2f}%; "
            f"{dist_high_pct:.1f}% off {len(bars)}D high; ext {ext_10sma_adr:+.2f}x ADR vs 10SMA; {rs_s}."
        )
    else:
        reasoning = (
            f"{m1_s} 1M / {m3_s} 3M ({rs_s}); ADR(20) {adr20:.2f}%; {dist_high_pct:.1f}% off {len(bars)}D high; "
            f"ext {ext_10sma_adr:+.2f}x ADR vs 10SMA; 10D/20D contraction {contraction_ratio:.2f}x; "
            f"3D/20D vol {vol_dryup_ratio:.2f}x."
        )

    return {
        "ticker": sym,
        "name": "",
        "sector": "",
        "status": "WATCHING",
        "setup_type": setup_type,
        "score": total,
        "grade_tier": tier,
        "score_breakdown": breakdown,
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
        "ext_10sma_adr": ext_10sma_adr,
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



# ---------------------------------------------------------------------------
# SEC EDGAR (data.sec.gov, Free) & yfinance Upcoming Earnings Audit (Final 15)
# ---------------------------------------------------------------------------
DILUTION_FORMS = {"S-3", "S-3ASR", "S-3/A", "424B5", "424B3", "F-3", "F-3ASR", "POS AM"}
SEC_COMPANY_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_SUBMISSIONS_URL_TMPL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"


def _sec_get_json(url: str, user_agent: str, timeout: int = 30) -> Dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": user_agent,
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_sec_cik_map(user_agent: str) -> Dict[str, int]:
    """Load ticker -> CIK map from SEC company_tickers.json. Returns {} on failure."""
    data = _sec_get_json(SEC_COMPANY_TICKERS_URL, user_agent)
    cik_map: Dict[str, int] = {}
    if isinstance(data, dict):
        for entry in data.values():
            if not isinstance(entry, dict):
                continue
            t = str(entry.get("ticker") or "").upper().strip()
            cik = entry.get("cik_str")
            if t and cik is not None:
                try:
                    cik_map[t] = int(cik)
                except (TypeError, ValueError):
                    continue
    return cik_map


def parse_edgar_submissions(
    submissions: Dict[str, Any],
    today: Optional[datetime.date] = None,
) -> Dict[str, Any]:
    """Parse real SEC EDGAR filings.recent for 90D dilution/shelf risk & 30D Form 4 count.
    Never guesses insider buy vs sell — reports verified filing counts & dates only."""
    ref_day = today or datetime.date.today()
    recent = (submissions.get("filings") or {}).get("recent") or {}
    forms = recent.get("form") or []
    dates = recent.get("filingDate") or []

    dilution_filings: List[Dict[str, Any]] = []
    form4_dates: List[str] = []

    for form_raw, date_raw in zip(forms, dates):
        form = str(form_raw or "").upper().strip()
        d_str = str(date_raw or "").strip()[:10]
        if not form or len(d_str) != 10:
            continue
        try:
            fdate = datetime.date.fromisoformat(d_str)
        except ValueError:
            continue
        days_ago = (ref_day - fdate).days
        if days_ago < 0:
            continue
        if form in DILUTION_FORMS and days_ago <= 90:
            dilution_filings.append({"form": form, "date": d_str, "days_ago": days_ago})
        if form == "4" and days_ago <= 30:
            form4_dates.append(d_str)

    form4_dates.sort(reverse=True)
    form4_count = len(form4_dates)
    form4_latest = form4_dates[0] if form4_dates else None

    flags: List[str] = []
    for df in dilution_filings[:5]:
        flags.append(f"Dilution/shelf filing: {df['form']} on {df['date']} ({df['days_ago']}d ago)")
    if form4_count > 0 and form4_latest is not None:
        noun = "filing" if form4_count == 1 else "filings"
        flags.append(f"Form 4 activity: {form4_count} {noun} in last 30d (latest {form4_latest})")

    return {
        "edgar_dilution_filings": dilution_filings,
        "edgar_form4_count_30d": form4_count,
        "edgar_form4_latest_date": form4_latest,
        "edgar_risk_flags": flags,
    }


def fetch_edgar_audit(
    ticker: str,
    cik_map: Dict[str, int],
    user_agent: str,
    sleep_sec: float = 0.2,
    today: Optional[datetime.date] = None,
) -> Dict[str, Any]:
    """Fetch & parse SEC EDGAR submissions for a single shortlisted ticker.
    Transparently flags lookup failures rather than claiming a ticker is clean."""
    sym = ticker.upper().strip()
    cik = cik_map.get(sym)
    if cik is None:
        return {
            "edgar_dilution_filings": None,
            "edgar_form4_count_30d": None,
            "edgar_form4_latest_date": None,
            "edgar_risk_flags": [f"EDGAR lookup unavailable for {sym} (no CIK match) — verify manually"],
        }
    if sleep_sec > 0:
        time.sleep(sleep_sec)
    try:
        url = SEC_SUBMISSIONS_URL_TMPL.format(cik=cik)
        subs = _sec_get_json(url, user_agent)
        return parse_edgar_submissions(subs, today=today)
    except Exception as exc:
        return {
            "edgar_dilution_filings": None,
            "edgar_form4_count_30d": None,
            "edgar_form4_latest_date": None,
            "edgar_risk_flags": [f"EDGAR lookup unavailable for {sym} ({type(exc).__name__}) — verify manually"],
        }


def evaluate_earnings_flag(
    next_earnings: Optional[datetime.date],
    today: Optional[datetime.date] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Return (next_earnings_iso, risk_flag_or_none). Flags earnings within 7 calendar days (~5 trading days)."""
    ref_day = today or datetime.date.today()
    if next_earnings is None:
        return None, "Upcoming earnings date unavailable via yfinance — verify manually"
    d_str = next_earnings.isoformat()
    days_away = (next_earnings - ref_day).days
    if 0 <= days_away <= 7:
        return d_str, f"EARNINGS SOON: {d_str} ({days_away}d away) — avoid holding through binary gap"
    return d_str, None


def fetch_next_earnings_date(
    ticker: str,
    today: Optional[datetime.date] = None,
) -> Optional[datetime.date]:
    """Fetch upcoming earnings date from yfinance without inventing dates. Returns None if unavailable."""
    ref_day = today or datetime.date.today()
    try:
        import yfinance as yf  # type: ignore
    except ImportError:
        return None

    tkr = yf.Ticker(ticker)
    candidates: List[datetime.date] = []

    # 1) Try tkr.calendar
    try:
        cal = getattr(tkr, "calendar", None)
        if isinstance(cal, dict):
            ed = cal.get("Earnings Date")
            if isinstance(ed, (list, tuple)):
                for item in ed:
                    d = item.date() if isinstance(item, datetime.datetime) else (item if isinstance(item, datetime.date) else None)
                    if d is not None and d >= ref_day:
                        candidates.append(d)
            elif isinstance(ed, datetime.datetime):
                if ed.date() >= ref_day:
                    candidates.append(ed.date())
            elif isinstance(ed, datetime.date) and ed >= ref_day:
                candidates.append(ed)
    except Exception:
        pass

    # 2) Fallback to tkr.get_earnings_dates()
    if not candidates:
        try:
            df = tkr.get_earnings_dates(limit=8)
            if df is not None and not df.empty:
                for idx in df.index:
                    d = idx.date() if hasattr(idx, "date") else None
                    if d is not None and d >= ref_day:
                        candidates.append(d)
        except Exception:
            pass

    return min(candidates) if candidates else None



# ---------------------------------------------------------------------------
# Persistent Active Watchlist & Qullamaggie Auto-Invalidation (v4)
# ---------------------------------------------------------------------------
def load_active_watchlist(path: str) -> Dict[str, Any]:
    """Load existing active_watchlist.json if present; initialize cleanly if absent (no fake records)."""
    if not os.path.exists(path):
        return {"meta": {}, "watching": [], "invalidated": [], "last_updated": None}
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        return {"meta": {}, "watching": [], "invalidated": [], "last_updated": None}
    return {
        "meta": dict(data.get("meta") or {}),
        "watching": list(data.get("watching") or []),
        "invalidated": list(data.get("invalidated") or []),
        "last_updated": data.get("last_updated"),
    }


def count_trading_days_since(
    date_added_str: str,
    trading_dates: List[str],
    as_of_date: str,
) -> int:
    """Count completed trading days elapsed strictly after `date_added_str` through `as_of_date`."""
    da = str(date_added_str or "").strip()[:10]
    ao = str(as_of_date or "").strip()[:10]
    if not da or not ao or da >= ao:
        return 0
    if da in trading_dates and ao in trading_dates:
        return max(0, trading_dates.index(ao) - trading_dates.index(da))
    if trading_dates and da > trading_dates[0]:
        return sum(1 for d in trading_dates if da < d <= ao)
    # Fallback pure weekday calendar count when date_added predates the loaded 68-day window
    try:
        start = datetime.date.fromisoformat(da)
        end = datetime.date.fromisoformat(ao)
    except ValueError:
        return 0
    count = 0
    cur = start + datetime.timedelta(days=1)
    while cur <= end:
        if cur.weekday() < 5:
            count += 1
        cur += datetime.timedelta(days=1)
    return count


def update_active_watchlist(
    existing_wl: Dict[str, Any],
    shortlist: List[Dict[str, Any]],
    history: Dict[str, List[Dict[str, float]]],
    trading_dates: List[str],
    as_of_date: str,
    max_watch_days: int = 15,
) -> Dict[str, Any]:
    """Maintain active_watchlist.json with real Massive EOD bar updates & auto-invalidation.
    NEVER removes, overwrites, or invalidates OPEN / ENTERED trades."""
    shortlist_by_ticker = {
        str(item.get("ticker") or "").upper().strip(): dict(item)
        for item in shortlist
        if item.get("ticker")
    }
    new_watching: List[Dict[str, Any]] = []
    new_invalidated: List[Dict[str, Any]] = list(existing_wl.get("invalidated") or [])
    seen_invalidated = {
        (str(x.get("ticker") or "").upper().strip(), str(x.get("invalidated_on") or ""))
        for x in new_invalidated
    }
    seen_watching: set[str] = set()
    protected_tickers: set[str] = set()
    newly_invalidated_count = 0
    updated_in_place_count = 0
    carried_forward_count = 0

    for old in existing_wl.get("watching") or []:
        if not isinstance(old, dict):
            continue
        sym = str(old.get("ticker") or "").upper().strip()
        if not sym:
            continue
        status = str(old.get("status") or "WATCHING").upper().strip()

        # Hard rule: NEVER touch OPEN / ENTERED trades
        if status in ("OPEN", "ENTERED"):
            new_watching.append(dict(old))
            protected_tickers.add(sym)
            seen_watching.add(sym)
            continue

        orig_date_added = str(old.get("date_added") or as_of_date).strip()[:10]
        days_watching = count_trading_days_since(orig_date_added, trading_dates, as_of_date)
        bars = history.get(sym)

        close: Optional[float] = None
        s10: Optional[float] = None
        s20: Optional[float] = None
        s50: Optional[float] = None
        if bars and len(bars) >= 20:
            closes = [b["c"] for b in bars]
            close = round(closes[-1], 2)
            s10_raw = sma(closes, 10)
            s20_raw = sma(closes, 20)
            s50_raw = sma(closes, 50)
            s10 = round(s10_raw, 2) if s10_raw is not None else None
            s20 = round(s20_raw, 2) if s20_raw is not None else None
            s50 = round(s50_raw, 2) if s50_raw is not None else None

        # Check Qullamaggie auto-invalidation rules strictly against real bar data
        invalidation_reason: Optional[str] = None
        stop_loss = old.get("stop_loss")
        if close is not None and stop_loss is not None:
            try:
                sl_f = float(stop_loss)
                if close < sl_f:
                    invalidation_reason = f"Closed below stop_loss (${close:.2f} < ${sl_f:.2f}) on {as_of_date}"
            except (TypeError, ValueError):
                pass
        if invalidation_reason is None and close is not None and s20 is not None and close < s20:
            invalidation_reason = f"Closed below 20D SMA (${close:.2f} < ${s20:.2f}) on {as_of_date}"
        if invalidation_reason is None and days_watching > max_watch_days:
            invalidation_reason = (
                f"Stale setup: {days_watching} trading days without breakout (>{max_watch_days} max)"
            )

        if invalidation_reason is not None:
            inv_rec = dict(old)
            inv_rec["status"] = "INVALIDATED"
            inv_rec["invalidation_reason"] = invalidation_reason
            inv_rec["invalidated_on"] = as_of_date
            inv_rec["date_added"] = orig_date_added
            inv_rec["days_watching"] = days_watching
            inv_rec["max_watch_days"] = max_watch_days
            if close is not None:
                inv_rec["current_price"] = close
            if s10 is not None:
                inv_rec["sma10"] = s10
            if s20 is not None:
                inv_rec["sma20"] = s20
            if s50 is not None:
                inv_rec["sma50"] = s50
            key = (sym, as_of_date)
            if key not in seen_invalidated:
                new_invalidated.append(inv_rec)
                seen_invalidated.add(key)
                newly_invalidated_count += 1
            continue

        # Still valid: if reappears in new top-15 scan, update in place (preserving original date_added!)
        if sym in shortlist_by_ticker:
            updated = dict(shortlist_by_ticker[sym])
            updated["date_added"] = orig_date_added
            updated["last_seen_in_scan"] = as_of_date
            updated["days_watching"] = days_watching
            updated["max_watch_days"] = max_watch_days
            new_watching.append(updated)
            seen_watching.add(sym)
            updated_in_place_count += 1
        else:
            # Valid older setup not in today's top 15: carry forward with real refreshed price/SMAs
            kept = dict(old)
            kept["date_added"] = orig_date_added
            kept["days_watching"] = days_watching
            kept["max_watch_days"] = max_watch_days
            if close is not None:
                kept["current_price"] = close
            if s10 is not None:
                kept["sma10"] = s10
            if s20 is not None:
                kept["sma20"] = s20
            if s50 is not None:
                kept["sma50"] = s50
            new_watching.append(kept)
            seen_watching.add(sym)
            carried_forward_count += 1

    # Append brand-new top-15 tickers (deduped)
    added_new_count = 0
    for item in shortlist:
        sym = str(item.get("ticker") or "").upper().strip()
        if not sym or sym in seen_watching or sym in protected_tickers:
            continue
        fresh = dict(item)
        fresh["days_watching"] = 0
        fresh["max_watch_days"] = max_watch_days
        fresh["last_seen_in_scan"] = as_of_date
        new_watching.append(fresh)
        seen_watching.add(sym)
        added_new_count += 1

    return {
        "meta": {
            "as_of": as_of_date,
            "max_watch_days": max_watch_days,
            "watching_count": len([w for w in new_watching if str(w.get("status", "")).upper() == "WATCHING"]),
            "protected_open_count": len(protected_tickers),
            "invalidated_total": len(new_invalidated),
            "newly_invalidated": newly_invalidated_count,
            "updated_in_place": updated_in_place_count,
            "carried_forward": carried_forward_count,
            "added_new": added_new_count,
        },
        "watching": new_watching,
        "invalidated": new_invalidated,
        "last_updated": as_of_date,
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


def run(cfg: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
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

    # Load SEC EDGAR ticker -> CIK map once (free, no API key)
    sec_ua = cfg["sec_user_agent"]
    try:
        cik_map = fetch_sec_cik_map(sec_ua)
    except Exception as exc:
        print(f"[EDGAR] Could not load company_tickers.json ({exc}); flagging shortlisted tickers.", file=sys.stderr)
        cik_map = {}

    today_ref = datetime.date.today()
    for item in shortlist:
        sym = item["ticker"]
        details = client.fetch_ticker_details(sym)
        item["name"] = str(details.get("name") or "").strip()
        item["sector"] = str(details.get("sic_description") or "").strip()

        # Real SEC EDGAR 90D dilution/shelf & 30D Form 4 filing audit
        edgar = fetch_edgar_audit(sym, cik_map, sec_ua, sleep_sec=0.2, today=today_ref)
        item["edgar_dilution_filings"] = edgar["edgar_dilution_filings"]
        item["edgar_form4_count_30d"] = edgar["edgar_form4_count_30d"]
        item["edgar_form4_latest_date"] = edgar["edgar_form4_latest_date"]
        item["risk_flags"].extend(edgar["edgar_risk_flags"])

        # Real yfinance upcoming earnings-date check
        next_earn_dt = fetch_next_earnings_date(sym, today=today_ref)
        earn_iso, earn_flag = evaluate_earnings_flag(next_earn_dt, today=today_ref)
        item["next_earnings_date"] = earn_iso
        if earn_flag:
            item["risk_flags"].insert(0, earn_flag) if earn_flag.startswith("EARNINGS SOON:") else item["risk_flags"].append(earn_flag)

    existing_wl = load_active_watchlist(cfg["watchlist_path"])
    watchlist_payload = update_active_watchlist(
        existing_wl=existing_wl,
        shortlist=shortlist,
        history=history,
        trading_dates=dates,
        as_of_date=as_of_date,
        max_watch_days=cfg["max_watch_days"],
    )

    results_payload = {
        "meta": {
            "source": "Massive API grouped_daily (Free Basic EOD) — v4 Persistent Watchlist + SEC EDGAR + yfinance Earnings",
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
                "catalyst_proxy_points": 0,
            },
            "disclaimer": "Technical score uses Massive EOD OHLCV only (catalyst score is null). EDGAR dilution/Form 4 & yfinance earnings are live facts only — never guessed or proxy-scored.",
        },
        "setups": shortlist,
    }
    return results_payload, watchlist_payload


def main() -> int:
    try:
        cfg = get_config()
        payload, watchlist_payload = run(cfg)
        write_json_atomic(cfg["output_path"], payload)
        write_json_atomic(cfg["watchlist_path"], watchlist_payload)
        m = payload["meta"]
        wm = watchlist_payload["meta"]
        print(
            f"OK | as_of={m['as_of']} | days={m['trading_days_loaded']} | "
            f"scanned={m['universe_scanned']} | passed={m['candidates_passed']} | "
            f"wrote={len(payload['setups'])} setups | regime={m['market_regime']} -> {cfg['output_path']} | "
            f"watchlist={wm['watching_count']} watching, +{wm['added_new']} new, "
            f"{wm['updated_in_place']} updated, {wm['newly_invalidated']} invalidated -> {cfg['watchlist_path']}"
        )
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())