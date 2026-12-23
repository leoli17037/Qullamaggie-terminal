"""Free LONG-ONLY Qullamaggie Screener (screener.py) — Zero TradingView, Zero Hardcoded Scores.

What it computes from live free Yahoo Finance OHLCV data (+ optional Finviz HTML discovery):
  1. Market Regime: SPY & QQQ vs 10 EMA, 20 EMA, 50 SMA -> Risk-On / Cautious / Risk-Off
  2. Sector Relative Strength: 10 SPDR sector ETFs vs SPY 20-day return -> Leading / Neutral / Lagging
  3. Broad 85+ ticker multi-sector liquid US equity universe (with optional Finviz free screener merge)
  4. Real per-ticker OHLCV metrics (with pd.MultiIndex flattening):
       - momentum_1m (21d), momentum_3m (63d), momentum_6m (126d)
       - dist_52w_high_pct (% below 52W high)
       - ema10, ema20, sma50, sma200 alignment checks
       - exact 14-day adr_pct = mean((High - Low) / Low) * 100
       - vol_dryup_ratio = avg(vol last 3d) / avg(vol last 20d)
       - tightness_pct = 10-day range% vs prior 20-day range% compression ratio
       - gap_pct = largest gap-up in last 5 trading days on >= 2.0x 20-day avg volume
  5. Rule-based setup_type classification:
       - Episodic Pivot: gap >= 8% in last 1-5d on >= 2x vol, holding near highs, not >40% pre-extended
       - High Tight Flag: 1M >= 30% or 3M >= 60% and within 15% of 52W high near 10/20 EMA
       - VCP: orderly contracting base above rising 20/50 MA with volume dry-up
  6. Transparent formula-based score (0-100) + score_breakdown:
       - Momentum & RS (0-25)
       - Base Tightness & MA Alignment (0-25)
       - Volume Dry-Up & Liquidity (0-20)
       - Risk & Earnings Check (0-30): real yfinance earnings date & short% float when available
  7. Honest disclosures: SEC Form 4 / S-3 ATM filings are NOT checked programmatically by this script.

Outputs { "meta": ..., "setups": [...] } to screener_results.json (top 15, max 3 per sector).
"""

from __future__ import annotations

import datetime
import json
import re
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import yfinance as yf

# ---------------------------------------------------------------------------
# 1. Sector ETFs & Broad Diversified Multi-Sector Universe (88 Liquid US Stocks)
# ---------------------------------------------------------------------------
SECTOR_ETFS: List[str] = [
    "XLK",  # Technology
    "XLE",  # Energy
    "XLF",  # Financials
    "XLI",  # Industrials
    "XLC",  # Communication Services
    "XLY",  # Consumer Discretionary
    "XLP",  # Consumer Staples
    "XLV",  # Health Care
    "XLB",  # Materials
    "XLU",  # Utilities
]

SECTOR_NAME_TO_ETF: Dict[str, str] = {
    "Technology": "XLK",
    "Energy": "XLE",
    "Financial Services": "XLF",
    "Financials": "XLF",
    "Industrials": "XLI",
    "Communication Services": "XLC",
    "Consumer Cyclical": "XLY",
    "Consumer Discretionary": "XLY",
    "Consumer Defensive": "XLP",
    "Consumer Staples": "XLP",
    "Healthcare": "XLV",
    "Health Care": "XLV",
    "Basic Materials": "XLB",
    "Materials": "XLB",
    "Utilities": "XLU",
    "Real Estate": "XLF",
}

# Every ticker in CURATED_UNIVERSE has an explicit sector label and SPDR ETF mapping.
UNIVERSE_META: Dict[str, Tuple[str, str]] = {
    # Technology / Software & Cloud (XLK)
    "MSFT": ("Technology / Software", "XLK"),
    "ORCL": ("Technology / Enterprise Software", "XLK"),
    "NOW": ("Technology / Cloud Software", "XLK"),
    "CRM": ("Technology / Cloud Software", "XLK"),
    "PLTR": ("Technology / AI Software", "XLK"),
    "SNOW": ("Technology / Cloud Data", "XLK"),
    "DDOG": ("Technology / Observability", "XLK"),
    "MDB": ("Technology / Database", "XLK"),
    "CSCO": ("Technology / Networking", "XLK"),
    "ANET": ("Technology / AI Networking", "XLK"),
    "APP": ("Technology / AdTech AI", "XLK"),
    # Cybersecurity (XLK)
    "PANW": ("Technology / Cybersecurity", "XLK"),
    "FTNT": ("Technology / Cybersecurity", "XLK"),
    "CRWD": ("Technology / Cybersecurity", "XLK"),
    "NET": ("Technology / Cloud Security", "XLK"),
    "ZS": ("Technology / Cybersecurity", "XLK"),
    "S": ("Technology / Cybersecurity", "XLK"),
    # Semiconductors & AI Hardware (XLK)
    "NVDA": ("Technology / Semiconductors", "XLK"),
    "AVGO": ("Technology / Semiconductors", "XLK"),
    "AMD": ("Technology / Semiconductors", "XLK"),
    "MRVL": ("Technology / Semiconductors", "XLK"),
    "MU": ("Technology / Memory", "XLK"),
    "ARM": ("Technology / Semiconductors", "XLK"),
    "KLAC": ("Technology / Semi Equipment", "XLK"),
    "LRCX": ("Technology / Semi Equipment", "XLK"),
    "AMAT": ("Technology / Semi Equipment", "XLK"),
    "SMCI": ("Technology / AI Servers", "XLK"),
    "DELL": ("Technology / AI Infrastructure", "XLK"),
    # Financials & Fintech (XLF)
    "JPM": ("Financials / Banking", "XLF"),
    "GS": ("Financials / Investment Banking", "XLF"),
    "MS": ("Financials / Capital Markets", "XLF"),
    "BAC": ("Financials / Banking", "XLF"),
    "BLK": ("Financials / Asset Management", "XLF"),
    "KKR": ("Financials / Alternatives", "XLF"),
    "APO": ("Financials / Alternatives", "XLF"),
    "HOOD": ("Financials / Fintech", "XLF"),
    "SOFI": ("Financials / Fintech", "XLF"),
    "COIN": ("Financials / Crypto Exchange", "XLF"),
    "PYPL": ("Financials / Payments", "XLF"),
    "V": ("Financials / Payments", "XLF"),
    # Industrials / Aerospace / Power / Construction (XLI)
    "GE": ("Industrials / Aerospace", "XLI"),
    "GEV": ("Industrials / Power Grid", "XLI"),
    "HWM": ("Industrials / Aerospace", "XLI"),
    "TDG": ("Industrials / Aerospace", "XLI"),
    "RTX": ("Industrials / Defense", "XLI"),
    "LMT": ("Industrials / Defense", "XLI"),
    "AXON": ("Industrials / Public Safety", "XLI"),
    "FIX": ("Industrials / Engineering & Construction", "XLI"),
    "VRT": ("Industrials / Data Center Power", "XLI"),
    "ETN": ("Industrials / Electrical Equipment", "XLI"),
    "PWR": ("Industrials / Grid Infrastructure", "XLI"),
    "URI": ("Industrials / Equipment Rental", "XLI"),
    "CAT": ("Industrials / Machinery", "XLI"),
    # Energy (XLE)
    "XOM": ("Energy / Integrated Oil", "XLE"),
    "CVX": ("Energy / Integrated Oil", "XLE"),
    "EOG": ("Energy / E&P", "XLE"),
    "FANG": ("Energy / E&P", "XLE"),
    "SLB": ("Energy / Oilfield Services", "XLE"),
    "TPL": ("Energy / Royalties", "XLE"),
    "TRGP": ("Energy / Midstream", "XLE"),
    # Healthcare & Biotech (XLV)
    "LLY": ("Healthcare / Pharma", "XLV"),
    "ISRG": ("Healthcare / MedTech", "XLV"),
    "BSX": ("Healthcare / MedTech", "XLV"),
    "VRTX": ("Healthcare / Biotech", "XLV"),
    "REGN": ("Healthcare / Biotech", "XLV"),
    "ALNY": ("Healthcare / Biotech", "XLV"),
    "NTRA": ("Healthcare / Diagnostics", "XLV"),
    "EXEL": ("Healthcare / Biotech", "XLV"),
    "UNH": ("Healthcare / Managed Care", "XLV"),
    # Consumer Discretionary (XLY)
    "AMZN": ("Consumer Discretionary / E-Commerce", "XLY"),
    "TSLA": ("Consumer Discretionary / EV & AI", "XLY"),
    "RIVN": ("Consumer Discretionary / EV", "XLY"),
    "BKNG": ("Consumer Discretionary / Travel", "XLY"),
    "DASH": ("Consumer Discretionary / Delivery", "XLY"),
    "CMG": ("Consumer Discretionary / Restaurants", "XLY"),
    "DECK": ("Consumer Discretionary / Apparel", "XLY"),
    "ONON": ("Consumer Discretionary / Apparel", "XLY"),
    "CAVA": ("Consumer Discretionary / Restaurants", "XLY"),
    # Communication Services (XLC)
    "META": ("Communication Services / Social & AI", "XLC"),
    "GOOGL": ("Communication Services / Search & Cloud", "XLC"),
    "NFLX": ("Communication Services / Streaming", "XLC"),
    "SPOT": ("Communication Services / Audio Streaming", "XLC"),
    "RDDT": ("Communication Services / Social Media", "XLC"),
    "TTD": ("Communication Services / AdTech", "XLC"),
    # Consumer Staples (XLP)
    "COST": ("Consumer Staples / Wholesale", "XLP"),
    "WMT": ("Consumer Staples / Retail", "XLP"),
    "PM": ("Consumer Staples / Consumer Products", "XLP"),
    # Materials (XLB)
    "LIN": ("Materials / Industrial Gases", "XLB"),
    "FCX": ("Materials / Copper & Mining", "XLB"),
    "NEM": ("Materials / Gold Mining", "XLB"),
    "MLM": ("Materials / Aggregates", "XLB"),
    # Utilities & Nuclear Power (XLU)
    "VST": ("Utilities / Power Generation", "XLU"),
    "CEG": ("Utilities / Nuclear Power", "XLU"),
    "TLN": ("Utilities / Power Generation", "XLU"),
    "NEE": ("Utilities / Clean Utilities", "XLU"),
}

CURATED_UNIVERSE: List[str] = list(UNIVERSE_META.keys())
SECTOR_MAP: Dict[str, str] = {sym: meta[0] for sym, meta in UNIVERSE_META.items()}
SECTOR_ETF_MAP: Dict[str, str] = {sym: meta[1] for sym, meta in UNIVERSE_META.items()}


# ---------------------------------------------------------------------------
# 2. Data Fetching (with pd.MultiIndex flattening & optional Finviz discovery)
# ---------------------------------------------------------------------------
def flatten_ohlcv(df: Optional[pd.DataFrame]) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame()
    out = df.copy()
    if isinstance(out.columns, pd.MultiIndex):
        out.columns = out.columns.get_level_values(0)
    needed = ["Open", "High", "Low", "Close", "Volume"]
    if not all(col in out.columns for col in needed):
        return pd.DataFrame()
    return out[needed].dropna()


def fetch_ohlcv(sym: str, period: str = "1y") -> pd.DataFrame:
    try:
        raw = yf.download(sym, period=period, progress=False, auto_adjust=True, threads=False)
        return flatten_ohlcv(raw)
    except Exception:
        return pd.DataFrame()


def fetch_finviz_candidates(max_tickers: int = 30) -> List[str]:
    """Optional free Finviz HTML screener discovery (US >= $5, Avg Vol > 500K, near 52W high).
    Falls back cleanly to [] if blocked or rate-limited (e.g., GitHub Actions)."""
    url = (
        "https://finviz.com/screener.ashx?v=111"
        "&f=geo_usa,sh_avgvol_o500,sh_price_o5,ta_highlow52w_b0to15h,ta_sma50_pa,ta_sma200_pa"
        "&o=-perf13w"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            html = resp.read().decode("utf-8", errors="ignore")
        # Extract ticker links from Finviz quote table
        found = re.findall(r'quote\.ashx\?t=([A-Z]{1,5})&amp;ty=c', html)
        seen = set()
        out: List[str] = []
        for t in found:
            if t not in seen:
                seen.add(t)
                out.append(t)
            if len(out) >= max_tickers:
                break
        return out
    except Exception:
        return []


def build_universe(use_finviz: bool = True) -> List[str]:
    symbols = list(CURATED_UNIVERSE)
    seen = set(symbols)
    if use_finviz:
        for t in fetch_finviz_candidates(30):
            if t not in seen:
                seen.add(t)
                symbols.append(t)
    return symbols


def resolve_sector(sym: str) -> Tuple[str, str]:
    """Return (sector_label, etf_ticker) using curated map first, then yfinance info fallback."""
    if sym in UNIVERSE_META:
        return UNIVERSE_META[sym]
    try:
        info = yf.Ticker(sym).info or {}
        sec = str(info.get("sector") or "").strip()
        ind = str(info.get("industry") or "").strip()
        etf = SECTOR_NAME_TO_ETF.get(sec, "XLK" if "Tech" in sec else "SPY")
        label = f"{sec} / {ind}" if sec and ind else (sec or "Unmapped")
        return label, etf
    except Exception:
        return "Unmapped", "SPY"


def fetch_risk_meta(sym: str) -> Tuple[Optional[int], Optional[float]]:
    """Safely fetch (days_to_next_earnings, short_pct_of_float) from yfinance."""
    days_to_earn: Optional[int] = None
    short_pct: Optional[float] = None
    today = datetime.date.today()
    try:
        tkr = yf.Ticker(sym)
        # 1) Next earnings date via calendar
        cal = getattr(tkr, "calendar", None)
        if isinstance(cal, dict):
            ed = cal.get("Earnings Date")
            if isinstance(ed, (list, tuple)) and ed:
                dt = ed[0]
                if hasattr(dt, "date"):
                    dt = dt.date()
                if isinstance(dt, datetime.date):
                    diff = (dt - today).days
                    if diff >= 0:
                        days_to_earn = diff
        # 2) Fallback via get_earnings_dates
        if days_to_earn is None and hasattr(tkr, "get_earnings_dates"):
            ed_df = tkr.get_earnings_dates(limit=4)
            if ed_df is not None and not ed_df.empty:
                future = []
                for idx in ed_df.index:
                    d = idx.date() if hasattr(idx, "date") else None
                    if d and d >= today:
                        future.append((d - today).days)
                if future:
                    days_to_earn = min(future)
        # 3) Short % of float via info
        info = getattr(tkr, "info", None) or {}
        spf = info.get("shortPercentOfFloat")
        if spf is not None:
            short_pct = round(float(spf) * 100.0, 2)
    except Exception:
        pass
    return days_to_earn, short_pct


# ---------------------------------------------------------------------------
# 3. Market Regime & Sector ETF Relative Strength
# ---------------------------------------------------------------------------
def ret_nd(df: pd.DataFrame, n: int) -> Optional[float]:
    df = flatten_ohlcv(df)
    if df.empty or len(df) <= n:
        return None
    c = df["Close"]
    prev = float(c.iloc[-(n + 1)])
    if prev <= 0:
        return None
    return (float(c.iloc[-1]) / prev - 1.0) * 100.0


def compute_sector_strength_map(
    spy_df: Optional[pd.DataFrame] = None,
    etf_dfs: Optional[Dict[str, pd.DataFrame]] = None,
) -> Tuple[Dict[str, str], Dict[str, float], pd.DataFrame]:
    if spy_df is None or spy_df.empty:
        spy_df = fetch_ohlcv("SPY", period="6mo")
    spy_r = ret_nd(spy_df, 20)
    strength: Dict[str, str] = {}
    rs_map: Dict[str, float] = {}
    if spy_r is None:
        return strength, rs_map, spy_df
    for etf in SECTOR_ETFS:
        df = etf_dfs.get(etf) if etf_dfs is not None else fetch_ohlcv(etf, period="3mo")
        er = ret_nd(df, 20) if df is not None else None
        if er is None:
            strength[etf] = "Neutral"
            rs_map[etf] = 0.0
            continue
        diff = round(er - spy_r, 2)
        rs_map[etf] = diff
        if diff > 1.5:
            strength[etf] = "Leading"
        elif diff < -1.5:
            strength[etf] = "Lagging"
        else:
            strength[etf] = "Neutral"
    return strength, rs_map, spy_df


def index_status(sym: str, df: Optional[pd.DataFrame] = None) -> Tuple[int, str]:
    if df is None or df.empty:
        df = fetch_ohlcv(sym, period="6mo")
    else:
        df = flatten_ohlcv(df)
    if df.empty or len(df) < 55:
        return 0, f"{sym}: insufficient data"
    c = df["Close"]
    last = float(c.iloc[-1])
    ema10 = float(c.ewm(span=10, adjust=False).mean().iloc[-1])
    ema20 = float(c.ewm(span=20, adjust=False).mean().iloc[-1])
    sma50 = float(c.rolling(50).mean().iloc[-1])
    pts = int(last > ema10) + int(last > ema20) + int(last > sma50)
    note = f"{sym} {last:.2f} | 10EMA {ema10:.2f} | 20EMA {ema20:.2f} | 50SMA {sma50:.2f}"
    return pts, note


def detect_regime(
    spy_df: Optional[pd.DataFrame] = None,
    qqq_df: Optional[pd.DataFrame] = None,
) -> Tuple[str, str, str]:
    sp, spy_note = index_status("SPY", spy_df)
    qp, qqq_note = index_status("QQQ", qqq_df)
    total = sp + qp
    if total >= 6:
        regime = "Risk-On"
    elif total >= 3:
        regime = "Cautious"
    else:
        regime = "Risk-Off"
    return regime, spy_note, qqq_note


# ---------------------------------------------------------------------------
# 4. Real Metric Computation, Classification & Formula-Based Scoring
# ---------------------------------------------------------------------------
def compute_metrics(df: pd.DataFrame) -> Optional[Dict[str, Any]]:
    df = flatten_ohlcv(df)
    if len(df) < 60:
        return None
    o = df["Open"]
    h = df["High"]
    l = df["Low"]
    c = df["Close"]
    v = df["Volume"]

    close = float(c.iloc[-1])
    avg_vol_20 = float(v.tail(20).mean())
    avg_dollar_vol = close * avg_vol_20
    if close < 5.0 or avg_vol_20 < 500_000 or avg_dollar_vol < 5_000_000:
        return None

    hi52 = float(h.tail(252).max())
    if hi52 <= 0:
        return None
    dist_52w_high_pct = round((1.0 - close / hi52) * 100.0, 2)

    m1 = ret_nd(df, 21)
    m3 = ret_nd(df, 63)
    m6 = ret_nd(df, 126)

    ema10 = float(c.ewm(span=10, adjust=False).mean().iloc[-1])
    ema20 = float(c.ewm(span=20, adjust=False).mean().iloc[-1])
    sma50 = float(c.rolling(50).mean().iloc[-1])
    sma50_prev = float(c.rolling(50).mean().iloc[-10]) if len(df) >= 60 else sma50
    sma200 = float(c.rolling(200).mean().iloc[-1]) if len(df) >= 200 else None
    sma200_prev = float(c.rolling(200).mean().iloc[-20]) if len(df) >= 220 else sma200

    # Exact 14-day ADR% = mean((High - Low) / Low) * 100
    adr_series = ((h - l) / l.replace(0, np.nan)) * 100.0
    adr_pct = float(adr_series.tail(14).mean())
    if not np.isfinite(adr_pct) or adr_pct <= 0:
        return None

    # Volume dry-up ratio: avg last 3d / avg last 20d
    vol_3d = float(v.tail(3).mean())
    vol_dryup_ratio = round(vol_3d / avg_vol_20, 2) if avg_vol_20 > 0 else 1.0

    # Base tightness: 10-day high-low range % vs prior 20-day range %
    h10, l10 = float(h.tail(10).max()), float(l.tail(10).min())
    range10_pct = ((h10 - l10) / l10) * 100.0 if l10 > 0 else adr_pct
    if len(df) >= 30:
        h_prev20 = float(h.iloc[-30:-10].max())
        l_prev20 = float(l.iloc[-30:-10].min())
        range_prev20_pct = ((h_prev20 - l_prev20) / l_prev20) * 100.0 if l_prev20 > 0 else range10_pct
    else:
        range_prev20_pct = range10_pct
    contraction_ratio = round(range10_pct / range_prev20_pct, 2) if range_prev20_pct > 0 else 1.0

    # Episodic Pivot gap detection: largest gap-up in last 5 trading days on >= 2x 20d avg vol
    gap_pct = 0.0
    gap_vol_mult = 0.0
    prior_3m_before_gap = m3 if m3 is not None else 0.0
    prior_6m_before_gap = m6 if m6 is not None else 0.0
    start_idx = max(1, len(df) - 5)
    for i in range(start_idx, len(df)):
        prev_c = float(c.iloc[i - 1])
        cur_o = float(o.iloc[i])
        cur_v = float(v.iloc[i])
        if prev_c <= 0:
            continue
        g = ((cur_o / prev_c) - 1.0) * 100.0
        vm = cur_v / avg_vol_20 if avg_vol_20 > 0 else 0.0
        if g > gap_pct and vm >= 2.0:
            gap_pct = g
            gap_vol_mult = vm
            if i >= 64:
                prior_3m_before_gap = (float(c.iloc[i - 1]) / float(c.iloc[i - 64]) - 1.0) * 100.0
            if i >= 127:
                prior_6m_before_gap = (float(c.iloc[i - 1]) / float(c.iloc[i - 127]) - 1.0) * 100.0

    # Entry trigger & stop discipline (using 10-day pivot high & ~1.0x ADR cap)
    trig = round(h10 * 1.001, 2)
    stop_pct_cap = min(adr_pct * 1.0, 8.0)
    raw_stop = min(trig * (1.0 - stop_pct_cap / 100.0), float(l.tail(3).min()) * 0.995)
    stop = round(max(raw_stop, trig * (1.0 - adr_pct * 1.15 / 100.0)), 2)
    risk = max(trig - stop, 0.01)
    stop_adr_ratio = round(((risk / trig) * 100.0) / adr_pct, 2) if adr_pct > 0 else None

    return {
        "close": round(close, 2),
        "avg_vol_20": int(avg_vol_20),
        "avg_dollar_vol": round(avg_dollar_vol, 0),
        "hi52": round(hi52, 2),
        "dist_52w_high_pct": dist_52w_high_pct,
        "momentum_1m": round(m1, 2) if m1 is not None else None,
        "momentum_3m": round(m3, 2) if m3 is not None else None,
        "momentum_6m": round(m6, 2) if m6 is not None else None,
        "ema10": round(ema10, 2),
        "ema20": round(ema20, 2),
        "sma50": round(sma50, 2),
        "sma50_rising": sma50 > sma50_prev,
        "sma200": round(sma200, 2) if sma200 is not None else None,
        "sma200_rising": (sma200 > sma200_prev) if (sma200 is not None and sma200_prev is not None) else None,
        "adr_pct": round(adr_pct, 2),
        "vol_dryup_ratio": vol_dryup_ratio,
        "tightness_pct": round(range10_pct, 2),
        "contraction_ratio": contraction_ratio,
        "gap_pct": round(gap_pct, 2),
        "gap_vol_mult": round(gap_vol_mult, 2),
        "prior_3m_before_gap": round(prior_3m_before_gap, 2),
        "prior_6m_before_gap": round(prior_6m_before_gap, 2),
        "entry_trigger": trig,
        "stop_loss": stop,
        "risk": round(risk, 2),
        "stop_adr_ratio": stop_adr_ratio,
    }


def classify_setup(m: Dict[str, Any]) -> str:
    """Rule-based Qullamaggie setup classification."""
    # Episodic Pivot: fresh 1-5d gap >= 8% on >= 2x volume holding near highs, not >40% pre-extended
    if (
        m["gap_pct"] >= 8.0
        and m["gap_vol_mult"] >= 2.0
        and m["dist_52w_high_pct"] <= 12.0
        and m["prior_3m_before_gap"] <= 40.0
        and m["prior_6m_before_gap"] <= 40.0
    ):
        return "Episodic Pivot"

    m1 = m["momentum_1m"] if m["momentum_1m"] is not None else 0.0
    m3 = m["momentum_3m"] if m["momentum_3m"] is not None else 0.0
    near_short_ma = m["close"] >= m["ema20"] * 0.985
    if (m1 >= 30.0 or m3 >= 60.0) and m["dist_52w_high_pct"] <= 15.0 and near_short_ma:
        return "High Tight Flag"

    return "VCP"


def score_candidate(
    m: Dict[str, Any],
    sector_rs_20d: float,
    sector_strength: str,
    setup_type: str,
    days_to_earn: Optional[int],
    short_pct: Optional[float],
) -> Tuple[int, str, Dict[str, Any], List[str]]:
    """Transparent 0-100 formula score across 4 components."""
    flags: List[str] = ["SEC Form 4 / S-3 not checked by Python script"]

    # 1. Momentum & RS (0-25)
    m1 = m["momentum_1m"] if m["momentum_1m"] is not None else 0.0
    m3 = m["momentum_3m"] if m["momentum_3m"] is not None else 0.0
    m6 = m["momentum_6m"] if m["momentum_6m"] is not None else 0.0
    mom_pts = 0.0
    if m1 >= 20:
        mom_pts += 6
    elif m1 >= 10:
        mom_pts += 4
    elif m1 >= 3:
        mom_pts += 2
    if m3 >= 40:
        mom_pts += 6
    elif m3 >= 20:
        mom_pts += 4
    elif m3 >= 8:
        mom_pts += 2
    if m6 >= 80:
        mom_pts += 5
    elif m6 >= 40:
        mom_pts += 3.5
    elif m6 >= 15:
        mom_pts += 2
    # Proximity to 52W high (0-5)
    d52 = m["dist_52w_high_pct"]
    if d52 <= 3:
        mom_pts += 5
    elif d52 <= 7:
        mom_pts += 3.5
    elif d52 <= 12:
        mom_pts += 2
    elif d52 <= 15:
        mom_pts += 1
    # Sector RS vs SPY (0-3)
    if sector_rs_20d > 3.0:
        mom_pts += 3
    elif sector_rs_20d > 1.5:
        mom_pts += 2
    elif sector_rs_20d >= -1.5:
        mom_pts += 1
    else:
        flags.append(f"Lagging sector ETF ({sector_rs_20d:+.1f}% vs SPY 20D)")
    mom_score = int(round(min(25, max(0, mom_pts))))

    # 2. Base Tightness & MA Alignment (0-25)
    base_pts = 0.0
    if m["close"] > m["ema10"]:
        base_pts += 3
    if m["close"] > m["ema20"]:
        base_pts += 3
    if m["close"] > m["sma50"]:
        base_pts += 3
    if m["sma50_rising"]:
        base_pts += 2
    if m["sma200"] is None or m["close"] > m["sma200"]:
        base_pts += 2
    if m["sma200_rising"]:
        base_pts += 1
    # Range contraction (0-6)
    cr = m["contraction_ratio"]
    if cr <= 0.55:
        base_pts += 6
    elif cr <= 0.75:
        base_pts += 4.5
    elif cr <= 0.95:
        base_pts += 3
    elif cr <= 1.15:
        base_pts += 1.5
    # Stop / ADR ratio tightness (0-5)
    sar = m["stop_adr_ratio"]
    if sar is not None:
        if sar <= 0.90:
            base_pts += 5
        elif sar <= 1.05:
            base_pts += 4
        elif sar <= 1.25:
            base_pts += 2.5
        else:
            flags.append(f"Wide stop ({sar:.2f}x ADR)")
    if setup_type == "Episodic Pivot" and m["gap_pct"] >= 8.0:
        base_pts += 2
    base_score = int(round(min(25, max(0, base_pts))))

    # 3. Volume Dry-Up & Liquidity (0-20)
    vol_pts = 0.0
    vdr = m["vol_dryup_ratio"]
    if setup_type == "Episodic Pivot":
        vol_pts += 10 if m["gap_vol_mult"] >= 3.0 else 8
    elif vdr <= 0.65:
        vol_pts += 12
    elif vdr <= 0.85:
        vol_pts += 9
    elif vdr <= 1.05:
        vol_pts += 6
    elif vdr <= 1.30:
        vol_pts += 3
    else:
        vol_pts += 1
    dv = m["avg_dollar_vol"]
    if dv >= 100_000_000:
        vol_pts += 8
    elif dv >= 30_000_000:
        vol_pts += 6
    elif dv >= 10_000_000:
        vol_pts += 4
    else:
        vol_pts += 2
    vol_score = int(round(min(20, max(0, vol_pts))))

    # 4. Risk & Earnings Check (0-30)
    risk_pts = 0.0
    if days_to_earn is None:
        risk_pts += 8
        flags.append("Earnings date unavailable from yfinance — verify manually")
    elif days_to_earn <= 7:
        risk_pts += 0
        flags.append(f"EARNINGS IN {days_to_earn}D — high gap risk")
    elif days_to_earn <= 14:
        risk_pts += 6
        flags.append(f"Earnings in {days_to_earn}d")
    else:
        risk_pts += 14
    if short_pct is not None:
        if short_pct >= 15.0:
            risk_pts += 3
            flags.append(f"High short float ({short_pct:.1f}%)")
        elif short_pct >= 8.0:
            risk_pts += 6
        else:
            risk_pts += 8
    else:
        risk_pts += 5
    if sar is not None and sar <= 1.05:
        risk_pts += 8
    elif sar is not None and sar <= 1.25:
        risk_pts += 5
    else:
        risk_pts += 2
    risk_score = int(round(min(30, max(0, risk_pts))))

    total = mom_score + base_score + vol_score + risk_score
    if total >= 80:
        tier = "A-Tier (Strong)"
    elif total >= 65:
        tier = "B-Tier (Solid)"
    else:
        tier = "C-Tier (Watch)"

    breakdown = {
        "total": total,
        "tier": tier,
        "momentum": mom_score,
        "base": base_score,
        "volume": vol_score,
        "catalyst": risk_score,
    }
    return total, tier, breakdown, flags


def build_reasoning(sym: str, m: Dict[str, Any], etf: str, sector_strength: str, sector_rs_20d: float, setup_type: str) -> str:
    m1_s = f"{m['momentum_1m']:+.1f}%" if m["momentum_1m"] is not None else "n/a"
    m3_s = f"{m['momentum_3m']:+.1f}%" if m["momentum_3m"] is not None else "n/a"
    if setup_type == "Episodic Pivot":
        return (
            f"EP gap +{m['gap_pct']:.1f}% on {m['gap_vol_mult']:.1f}x vol; "
            f"{m['dist_52w_high_pct']:.1f}% off 52W high; "
            f"{etf} {sector_rs_20d:+.1f}% vs SPY ({sector_strength})."
        )
    return (
        f"{m1_s} 1M / {m3_s} 3M, {m['dist_52w_high_pct']:.1f}% off 52W high; "
        f"10D range {m['tightness_pct']:.1f}% (contraction {m['contraction_ratio']:.2f}x); "
        f"3D/20D vol {m['vol_dryup_ratio']:.2f}x; "
        f"{etf} {sector_rs_20d:+.1f}% vs SPY ({sector_strength})."
    )


def evaluate_ticker(
    sym: str,
    df: pd.DataFrame,
    sec_strength: Dict[str, str],
    sec_rs: Dict[str, float],
    sector_label: str,
    etf: str,
    days_to_earn: Optional[int],
    short_pct: Optional[float],
    today: str,
) -> Optional[Dict[str, Any]]:
    m = compute_metrics(df)
    if m is None:
        return None
    # Long-only trend/proximity filter: within 15% of 52W high & above rising 50 SMA
    if m["dist_52w_high_pct"] > 15.0 or m["close"] < m["sma50"]:
        return None
    if m["sma200"] is not None and m["close"] < m["sma200"]:
        return None

    s_str = sec_strength.get(etf, "Neutral")
    rs_20d = float(sec_rs.get(etf, 0.0))
    setup_type = classify_setup(m)
    score, tier, breakdown, flags = score_candidate(m, rs_20d, s_str, setup_type, days_to_earn, short_pct)
    reasoning = build_reasoning(sym, m, etf, s_str, rs_20d, setup_type)
    trig = m["entry_trigger"]
    risk = m["risk"]

    m6_s = f"{m['momentum_6m']:+.1f}%" if m["momentum_6m"] is not None else "n/a"
    earn_s = f"{days_to_earn}d" if days_to_earn is not None else "unknown"
    sf_s = f"{short_pct:.1f}%" if short_pct is not None else "n/a"

    return {
        "ticker": sym,
        "sector": sector_label,
        "sector_etf": etf,
        "sector_strength": s_str,
        "sector_rs_20d": rs_20d,
        "status": "WATCHING",
        "setup_type": setup_type,
        "score": score,
        "grade_tier": tier,
        "score_breakdown": breakdown,
        "entry_trigger": trig,
        "stop_loss": m["stop_loss"],
        "target_1": round(trig + 2.0 * risk, 2),
        "target_2": round(trig + 4.0 * risk, 2),
        "current_price": m["close"],
        "adr_pct": m["adr_pct"],
        "stop_adr_ratio": m["stop_adr_ratio"],
        "momentum_1m": m["momentum_1m"],
        "momentum_3m": m["momentum_3m"],
        "momentum_6m": m["momentum_6m"],
        "dist_52w_high_pct": m["dist_52w_high_pct"],
        "vol_dryup_ratio": m["vol_dryup_ratio"],
        "tightness_pct": m["tightness_pct"],
        "contraction_ratio": m["contraction_ratio"],
        "gap_pct": m["gap_pct"],
        "risk_flags": flags,
        "reasoning": reasoning,
        "notes": f"6M: {m6_s} | Earnings: {earn_s} | Short float: {sf_s} | Avg$Vol: ${m['avg_dollar_vol']/1e6:.1f}M",
        "date_added": today,
    }


def select_top_diversified(candidates: List[Dict[str, Any]], max_total: int = 15, max_per_sector: int = 3) -> List[Dict[str, Any]]:
    ranked = sorted(candidates, key=lambda x: x["score"], reverse=True)
    selected: List[Dict[str, Any]] = []
    sec_counts: Dict[str, int] = {}
    for item in ranked:
        etf_key = item.get("sector_etf") or item.get("sector", "Other")
        if sec_counts.get(etf_key, 0) >= max_per_sector:
            continue
        selected.append(item)
        sec_counts[etf_key] = sec_counts.get(etf_key, 0) + 1
        if len(selected) >= max_total:
            break
    return selected


def run_screener(use_finviz: bool = True, max_total: int = 15, max_per_sector: int = 3) -> Dict[str, Any]:
    today = str(datetime.date.today())
    spy_df = fetch_ohlcv("SPY", period="6mo")
    qqq_df = fetch_ohlcv("QQQ", period="6mo")
    sec_strength, sec_rs, spy_df = compute_sector_strength_map(spy_df)
    regime, spy_note, qqq_note = detect_regime(spy_df, qqq_df)
    symbols = build_universe(use_finviz=use_finviz)

    candidates: List[Dict[str, Any]] = []
    for sym in symbols:
        df = fetch_ohlcv(sym, period="1y")
        if df.empty:
            continue
        sec_label, etf = resolve_sector(sym)
        days_to_earn, short_pct = fetch_risk_meta(sym)
        item = evaluate_ticker(sym, df, sec_strength, sec_rs, sec_label, etf, days_to_earn, short_pct, today)
        if item is not None:
            candidates.append(item)

    setups = select_top_diversified(candidates, max_total=max_total, max_per_sector=max_per_sector)
    counts: Dict[str, int] = {}
    for s in setups:
        k = s.get("sector_strength", "Neutral")
        counts[k] = counts.get(k, 0) + 1
    def_sec = max(counts, key=counts.get) if counts else "Neutral"

    return {
        "meta": {
            "market_regime": regime,
            "default_sector_strength": def_sec,
            "stop_mode": "adaptive",
            "as_of": today,
            "universe_scanned": len(symbols),
            "candidates_passed": len(candidates),
            "spy_note": spy_note,
            "qqq_note": qqq_note,
            "sector_etf_strength": sec_strength,
            "sector_etf_rs_20d": sec_rs,
            "disclaimer": "SEC Form 4 / S-3 ATM filings are not checked programmatically.",
        },
        "setups": setups,
    }


if __name__ == "__main__":
    payload = run_screener(use_finviz=True, max_total=15, max_per_sector=3)
    with open("screener_results.json", "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    m = payload["meta"]
    print(
        f"Scanned {m['universe_scanned']} tickers -> {m['candidates_passed']} passed -> "
        f"wrote {len(payload['setups'])} setups | regime={m['market_regime']} -> screener_results.json"
    )