"""Causal indicators. Each invocation consumes exactly one bar frequency."""
import numpy as np
import pandas as pd


def calculate(frame):
    f = frame.copy()
    c = f.close.astype(float)
    for n in (5, 20, 60):
        f[f'ma{n}'] = c.rolling(n, min_periods=n).mean()
    fast = c.ewm(span=12, adjust=False, min_periods=12).mean()
    slow = c.ewm(span=26, adjust=False, min_periods=26).mean()
    f['macd'] = fast - slow
    f['macd_signal'] = f.macd.ewm(span=9, adjust=False, min_periods=9).mean()
    f['macd_hist'] = f.macd - f.macd_signal
    # Wilder seed is the simple average of the first 14 deltas.
    delta = c.diff(); gain = delta.clip(lower=0); loss = -delta.clip(upper=0)
    rsi = pd.Series(np.nan, index=f.index)
    if len(f) > 14:
        up, down = float(gain.iloc[1:15].mean()), float(loss.iloc[1:15].mean())
        for i in range(14, len(f)):
            if i > 14:
                up = (up * 13 + gain.iloc[i]) / 14
                down = (down * 13 + loss.iloc[i]) / 14
            rsi.iloc[i] = 50. if up == down == 0 else (100. if down == 0 else 100 - 100 / (1 + up / down))
    f['rsi14'] = rsi
    std = c.rolling(20).std(ddof=0)
    f['boll_mid'] = f.ma20; f['boll_upper'] = f.ma20 + 2 * std; f['boll_lower'] = f.ma20 - 2 * std
    f['volume_ratio'] = f.volume / f.volume.shift(1).rolling(20).mean().replace(0, np.nan)
    f['volatility20'] = c.pct_change(fill_method=None).rolling(20).std(ddof=1)
    return f


def signal(frame):
    f = calculate(frame); r = f.iloc[-1]
    if len(f) < 60 or not np.isfinite(r[['ma60', 'macd_hist', 'rsi14']].astype(float)).all():
        return {'score': 0., 'direction': 0, 'strength': '不足', 'reason': '至少需要 60 根完整同周期 K 线', 'ready': False}
    components = [int(r.ma5 > r.ma20) - int(r.ma5 < r.ma20),
                  int(r.close > r.ma60) - int(r.close < r.ma60),
                  int(r.macd_hist > 0) - int(r.macd_hist < 0)]
    score = sum(components) / 3
    if r.rsi14 > 75: score -= 1/3
    if r.rsi14 < 25: score += 1/3
    direction = 1 if score >= 1/3 else (-1 if score <= -1/3 else 0)
    return {'score': float(score), 'direction': direction, 'strength': '强' if abs(score) >= 2/3 else '弱',
            'reason': f'MA5/20={components[0]:+d}; close/MA60={components[1]:+d}; MACD={components[2]:+d}; RSI={r.rsi14:.1f}',
            'ready': True, 'uncertainty': '规则分数未校准，不是概率；预测能力未证明'}


def records(frame):
    return __import__('json').loads(frame.to_json(orient='records', date_format='iso'))
