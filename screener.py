"""Free LONG-ONLY Qullamaggie Screener (yfinance) — Zero TradingView."""
import json, datetime
import numpy as np
import pandas as pd
import yfinance as yf

UNIVERSE = ['PANW', 'FTNT', 'CRWD', 'ZS', 'NET', 'NVDA', 'AVGO', 'FIX', 'HWM', 'VRT']
SECTOR_MAP = {'PANW': 'Technology / Cybersecurity', 'FTNT': 'Technology / Cybersecurity'}

def screen(symbols):
    out = []
    for sym in symbols:
        df = yf.download(sym, period='1y', progress=False, auto_adjust=True)
        if len(df) < 60: continue
        if isinstance(df.columns, pd.MultiIndex):
            df.columns = df.columns.get_level_values(0)
        close = float(df['Close'].iloc[-1])
        avg_vol = float(df['Volume'].tail(20).mean())
        if close < 5 or avg_vol < 500_000: continue
        hi52 = float(df['High'].max())
        if close < hi52 * 0.85: continue
        adr = float(((df['High'] - df['Low']) / df['Low']).tail(14).mean() * 100)
        trig = round(float(df['High'].tail(10).max()) * 1.001, 2)
        stop = round(trig * (1 - min(adr, 6.0) / 100.0), 2)
        risk = trig - stop
        ratio = round(((risk / trig) * 100) / adr, 2) if adr > 0 else None
        out.append({
            'ticker': sym,
            'sector': SECTOR_MAP.get(sym, 'Unknown'),
            'sector_strength': 'Leading',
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
            'reasoning': 'Near 52W high momentum candidate.',
            'notes': 'Auto-screened via yfinance.',
            'date_added': str(datetime.date.today())
        })
    return out

if __name__ == '__main__':
    results = screen(UNIVERSE)
    with open("screener_results.json", "w") as f:
       json.dump(results, f, indent=2)
    print(json.dumps(results, indent=2))

