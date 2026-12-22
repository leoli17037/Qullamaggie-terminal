"""Free LONG-ONLY Qullamaggie Screener (screener.py) — Zero TradingView.
Analyzes SPY/QQQ vs 10 EMA / 20 EMA / 50 SMA, computes real sector ETF strength vs SPY,
flattens yfinance MultiIndex, and writes { meta, setups } to screener_results.json."""
import json, datetime
import numpy as np
import pandas as pd
import yfinance as yf

UNIVERSE = ['CSCO', 'PANW', 'FTNT', 'CRWD', 'ANET', 'NET', 'AVGO', 'FIX', 'HWM', 'VRT']
SECTOR_MAP = {
    'CSCO': 'Technology / Networking & Security',
    'PANW': 'Technology / Cybersecurity',
    'FTNT': 'Technology / Cybersecurity',
    'CRWD': 'Technology / Cybersecurity',
    'ANET': 'Technology / Networking & AI Infrastructure',
    'NET': 'Technology / Cloud & Cybersecurity',
    'AVGO': 'Technology / Semiconductors',
    'FIX': 'Industrials / Engineering & Construction',
    'HWM': 'Industrials / Aerospace',
    'VRT': 'Industrials / Data Center Power',
}
SECTOR_ETF_MAP = {
    'CSCO': 'XLK', 'PANW': 'XLK', 'FTNT': 'XLK', 'CRWD': 'XLK',
    'ANET': 'XLK', 'NET': 'XLK', 'AVGO': 'XLK',
    'FIX': 'XLI', 'HWM': 'XLI', 'VRT': 'XLI',
}

def fetch_ohlcv(sym, period='1y'):
    df = yf.download(sym, period=period, progress=False, auto_adjust=True)
    if df is None or df.empty:
        return pd.DataFrame()
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    return df.dropna()

def ret_20d(df):
    if df is None or len(df) < 21:
        return None
    c = df['Close']
    return (float(c.iloc[-1]) / float(c.iloc[-21]) - 1.0) * 100.0

def compute_sector_strength_map():
    etfs = ['XLK', 'XLE', 'XLF', 'XLI', 'XLC', 'XLY', 'XLP', 'XLV']
    spy_df = fetch_ohlcv('SPY', period='6mo')
    spy_r = ret_20d(spy_df)
    strength = {}
    if spy_r is None:
        return strength, spy_df
    for etf in etfs:
        er = ret_20d(fetch_ohlcv(etf, period='3mo'))
        if er is None:
            strength[etf] = 'Neutral'
            continue
        diff = er - spy_r
        if diff > 1.5:
            strength[etf] = 'Leading'
        elif diff < -1.5:
            strength[etf] = 'Lagging'
        else:
            strength[etf] = 'Neutral'
    return strength, spy_df

def index_status(sym, df=None):
    if df is None or df.empty:
        df = fetch_ohlcv(sym, period='6mo')
    if len(df) < 55:
        return 0, sym + ': insufficient data'
    c = df['Close']
    last = float(c.iloc[-1])
    ema10 = float(c.ewm(span=10, adjust=False).mean().iloc[-1])
    ema20 = float(c.ewm(span=20, adjust=False).mean().iloc[-1])
    sma50 = float(c.rolling(50).mean().iloc[-1])
    pts = int(last > ema10) + int(last > ema20) + int(last > sma50)
    note = f'{sym} {last:.2f} | 10EMA {ema10:.2f} | 20EMA {ema20:.2f} | 50SMA {sma50:.2f}'
    return pts, note

def detect_regime(spy_df=None):
    sp, spy_note = index_status('SPY', spy_df)
    qp, qqq_note = index_status('QQQ')
    total = sp + qp
    if total >= 6:
        regime = 'Risk-On'
    elif total >= 3:
        regime = 'Cautious'
    else:
        regime = 'Risk-Off'
    return regime, spy_note, qqq_note

def screen(symbols, sec_strength):
    out = []
    today = str(datetime.date.today())
    for sym in symbols:
        df = fetch_ohlcv(sym, period='1y')
        if len(df) < 60:
            continue
        close = float(df['Close'].iloc[-1])
        avg_vol = float(df['Volume'].tail(20).mean())
        if close < 5.0 or avg_vol < 500_000:
            continue
        hi52 = float(df['High'].max())
        if close < hi52 * 0.85:
            continue
        adr = float(((df['High'] - df['Low']) / df['Low']).tail(14).mean() * 100.0)
        trig = round(float(df['High'].tail(10).max()) * 1.001, 2)
        stop = round(trig * (1.0 - min(adr, 6.0) / 100.0), 2)
        risk = trig - stop
        ratio = round(((risk / trig) * 100.0) / adr, 2) if adr > 0 else None
        etf = SECTOR_ETF_MAP.get(sym)
        s_str = sec_strength.get(etf, 'Neutral') if etf else 'Neutral'
        out.append({
            'ticker': sym,
            'sector': SECTOR_MAP.get(sym, 'Unknown'),
            'sector_strength': s_str,
            'status': 'WATCHING',
            'setup_type': 'VCP',
            'score': 75,
            'grade_tier': 'A-Tier (Strong)',
            'entry_trigger': trig,
            'stop_loss': stop,
            'target_1': round(trig + 2 * risk, 2),
            'target_2': round(trig + 4 * risk, 2),
            'current_price': round(close, 2),
            'adr_pct': round(adr, 2),
            'stop_adr_ratio': ratio,
            'risk_flags': ['Verify earnings & SEC Form 4/S-3 manually'],
            'reasoning': f'Near 52W high momentum candidate ({etf or "sector"}: {s_str} vs SPY 20D).',
            'notes': 'Auto-screened via yfinance.',
            'date_added': today
        })
    return out

if __name__ == '__main__':
    sec_strength, spy_df = compute_sector_strength_map()
    regime, spy_note, qqq_note = detect_regime(spy_df)
    setups = screen(UNIVERSE, sec_strength)
    counts = {}
    for s in setups:
        k = s.get('sector_strength', 'Neutral')
        counts[k] = counts.get(k, 0) + 1
    def_sec = max(counts, key=counts.get) if counts else 'Neutral'
    payload = {
        'meta': {
            'market_regime': regime,
            'default_sector_strength': def_sec,
            'stop_mode': 'adaptive',
            'as_of': str(datetime.date.today()),
            'spy_note': spy_note,
            'qqq_note': qqq_note,
            'sector_etf_strength': sec_strength
        },
        'setups': setups
    }
    with open('screener_results.json', 'w', encoding='utf-8') as f:
        json.dump(payload, f, indent=2)
    print(f'Wrote {len(setups)} setups | regime={regime} | sector={def_sec} -> screener_results.json')
