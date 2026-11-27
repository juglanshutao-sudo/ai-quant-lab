"""Public observation adapters. Successful HTTP is not a real-time guarantee."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import uuid
import pandas as pd
import requests

ROOT = Path(__file__).resolve().parents[2]
SYMBOLS = {'000001.SZ': ('CN', 'Asia/Shanghai', '平安银行'), '600519.SH': ('CN', 'Asia/Shanghai', '贵州茅台'),
           'AAPL': ('US', 'America/New_York', 'Apple'), 'MSFT': ('US', 'America/New_York', 'Microsoft')}


def utcnow(): return pd.Timestamp.now(tz='UTC')


def valid(frame):
    if frame.empty: raise ValueError('source returned no bars')
    if frame.end.duplicated().any(): raise ValueError('duplicate source bar timestamps')
    nums = frame[['open', 'high', 'low', 'close', 'volume']].astype(float)
    import numpy as np
    ok = np.isfinite(nums).all(axis=1) & nums[['open', 'high', 'low', 'close']].gt(0).all(axis=1) & nums.volume.ge(0)
    ok &= nums.high.ge(nums[['open', 'close', 'low']].max(axis=1)) & nums.low.le(nums[['open', 'close', 'high']].min(axis=1))
    rejected = int((~ok).sum())
    f = frame[ok].sort_values('end').reset_index(drop=True)
    if f.empty: raise ValueError('all source OHLC invalid (no price fabrication)')
    return f, rejected


def aggregate5(frame, now):
    """Only five contiguous complete one-minute bars; never bridge lunch/gaps."""
    f = frame.copy(); f['end'] = pd.to_datetime(f.end, utc=True)
    f = f[f.end <= pd.Timestamp(now)]
    f['bucket'] = f.end.dt.ceil('5min'); out = []
    for end, g in f.groupby('bucket'):
        if len(g) != 5 or end > now: continue
        expected = [end - pd.Timedelta(minutes=i) for i in range(4, -1, -1)]
        if list(g.end) != list(expected): continue
        out.append({'end': end.isoformat(), 'open': float(g.open.iloc[0]), 'high': float(g.high.max()),
                    'low': float(g.low.min()), 'close': float(g.close.iloc[-1]), 'volume': float(g.volume.sum())})
    return pd.DataFrame(out, columns=['end', 'open', 'high', 'low', 'close', 'volume'])


class Calendar:
    def __init__(self, path):
        self.data = json.loads(Path(path).read_text(encoding='utf-8')) if Path(path).exists() else {}

    def session(self, symbol, day): return self.data.get(SYMBOLS[symbol][0], {}).get(day)

    def status(self, symbol, now):
        market, zone, _ = SYMBOLS[symbol]; local = pd.Timestamp(now).tz_convert(zone); day = str(local.date())
        sessions = self.data.get(market, {})
        if not sessions or day < min(sessions) or day > max(sessions): return '日历未覆盖'
        s = sessions.get(day)
        if not s: return '休市'
        if not (pd.Timestamp(s['open']) <= now < pd.Timestamp(s['close'])): return '盘前 / 盘后'
        if market == 'CN' and '11:30' <= local.strftime('%H:%M') < '13:00': return '午间休市'
        return '交易中（交易所日历，不代表个股未停牌）'


class Feed:
    def __init__(self, output, calendar):
        self.output = Path(output); self.output.mkdir(parents=True, exist_ok=True); self.calendar = calendar

    def request(self, url, params):
        response = requests.get(url, params=params, timeout=(5, 15), headers={'User-Agent': 'Mozilla/5.0', 'Referer': 'https://quote.eastmoney.com/'})
        stamp = utcnow(); name = stamp.strftime('%Y%m%dT%H%M%S') + '-' + uuid.uuid4().hex[:10]
        (self.output / (name + '.body')).write_bytes(response.content)
        meta = {'url': response.url, 'status': response.status_code, 'received_at': stamp.isoformat(),
                'sha256': hashlib.sha256(response.content).hexdigest(), 'body_file': name + '.body'}
        (self.output / (name + '.json')).write_text(json.dumps(meta, indent=2), encoding='utf-8')
        response.raise_for_status(); return response, meta

    def fetch(self, symbol, interval='1m'):
        if symbol not in SYMBOLS or interval not in ('1m', '5m', '1d'): raise ValueError('unsupported watch symbol/interval')
        market, zone, _ = SYMBOLS[symbol]; rows = []; previous = None; latest_quote = None
        if market == 'CN':
            secid = ('0.' if symbol.endswith('SZ') else '1.') + symbol[:6]
            if interval == '1m':
                r, meta = self.request('https://push2his.eastmoney.com/api/qt/stock/trends2/get',
                    {'secid': secid, 'fields1': 'f1,f2,f3,f4,f5,f6,f7,f8,f9,f10,f11',
                     'fields2': 'f51,f52,f53,f54,f55,f56,f57,f58', 'ndays': '1', 'iscr': '0'})
                data = r.json().get('data') or {}; previous = data.get('preClose'); lines = data.get('trends', [])
            else:
                r, meta = self.request('https://push2his.eastmoney.com/api/qt/stock/kline/get',
                    {'secid': secid, 'fields1': 'f1,f2,f3,f4,f5,f6', 'fields2': 'f51,f52,f53,f54,f55,f56',
                     'klt': '101' if interval == '1d' else '5', 'fqt': '0', 'beg': '0', 'end': '20500101', 'lmt': '200'})
                data = r.json().get('data') or {}; lines = data.get('klines', [])
            if data.get('code') != symbol[:6]: raise ValueError('source symbol mismatch')
            for line in lines:
                a = line.split(','); t = pd.Timestamp(a[0], tz=zone)
                if interval == '1d': t = t.replace(hour=15)
                elif t.strftime('%H:%M') == '09:30': continue  # auction snapshot not a one-minute candle
                rows.append({'end': t.tz_convert('UTC').isoformat(), 'open': float(a[1]), 'close': float(a[2]),
                             'high': float(a[3]), 'low': float(a[4]), 'volume': float(a[5]) * 100})
            source = 'Eastmoney public HTTP'; basis = 'provider unadjusted; shares = reported hands × 100; not independently certified'
        else:
            r, meta = self.request(f'https://query1.finance.yahoo.com/v8/finance/chart/{symbol}',
                {'interval': interval, 'range': '1y' if interval == '1d' else '5d', 'includePrePost': 'false', 'events': 'div,splits'})
            data = r.json()['chart']['result'][0]
            if data['meta']['symbol'] != symbol: raise ValueError('source symbol mismatch')
            q = data['indicators']['quote'][0]; previous = data['meta'].get('chartPreviousClose')
            for i, stamp in enumerate(data.get('timestamp', [])):
                if any(q[k][i] is None for k in ('open', 'high', 'low', 'close', 'volume')): continue
                t = pd.Timestamp(stamp, unit='s', tz='UTC')
                if interval == '1d':
                    day = str(t.tz_convert(zone).date()); session = self.calendar.session(symbol, day)
                    # No known close => don't certify the daily bar as complete.
                    if not session: continue
                    end = pd.Timestamp(session['close'])
                else:
                    end = t + pd.Timedelta(minutes=1 if interval == '1m' else 5)
                    session = self.calendar.session(symbol, str(t.tz_convert(zone).date()))
                    if not session or t < pd.Timestamp(session['open']) or end > pd.Timestamp(session['close']): continue
                rows.append({'end': end.isoformat(), **{k: float(q[k][i]) for k in ('open', 'high', 'low', 'close', 'volume')}})
            source = 'Yahoo chart (same upstream as existing yfinance collector)'; basis = 'upstream split-adjusted; not certified historical raw execution prices'
            m=data['meta']
            if interval=='1m' and m.get('regularMarketTime') and m.get('regularMarketPrice',0)>0:
                stamp=pd.Timestamp(m['regularMarketTime'],unit='s',tz='UTC')
                if stamp<=pd.Timestamp(meta['received_at']):
                    latest_quote={'price':float(m['regularMarketPrice']),'timestamp':stamp.isoformat(),
                        'volume':m.get('regularMarketVolume'),'volume_label':'来源常规时段累计量（缺失不推算）','kind':'来源最新常规时段报价'}
        frame, rejected = valid(pd.DataFrame(rows))
        received = pd.Timestamp(meta['received_at']); latest = pd.Timestamp(frame.end.iloc[-1])
        if latest > received + pd.Timedelta(minutes=5 if interval=='5m' else 1) and (interval != '1d' or latest.tz_convert(zone).date() > received.tz_convert(zone).date()):
            raise ValueError('source timestamp in future')
        # CN minute timestamp convention is endpoint-labelled; extra 60 s avoids using a still-forming endpoint.
        lag = pd.Timedelta(seconds=60 if market == 'CN' and interval != '1d' else 5)
        frame = frame[pd.to_datetime(frame.end, utc=True) + lag <= received].copy()
        if frame.empty: raise ValueError('no completed source bars')
        if interval == '1d' and len(frame) > 1: previous = float(frame.close.iloc[-2])
        return {'symbol': symbol, 'interval': interval, 'source': source, 'basis': basis, 'received_at': meta['received_at'],
                'data_at': frame.end.iloc[-1], 'age_seconds': max(0., (received-pd.Timestamp(frame.end.iloc[-1])).total_seconds()),
                'latency_certified': False, 'execution_allowed': False, 'quality': '观察用；延迟上限与公司行动未认证',
                'rejected_bars': rejected, 'previous_close': previous if interval == '1d' or market == 'CN' else None,
                'latest_quote':latest_quote,'raw_evidence': meta, 'bars': json.loads(frame.to_json(orient='records'))}
