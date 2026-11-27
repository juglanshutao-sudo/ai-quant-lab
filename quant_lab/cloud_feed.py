"""Fetch and verify completed five-minute candles for the cloud paper account.

Run ``python -m quant_lab.cloud_feed --symbol MSFT --out state/msft.json``.
Raw HTTP receipts live under state/market-receipts by default.
"""
import argparse
import hashlib
import json
import math
from pathlib import Path
import re

import pandas as pd
import requests

from .assistant.indicators import calculate
from .assistant.market import Calendar, Feed, SYMBOLS


CALENDAR = Path(__file__).resolve().parents[1] / 'contracts' / 'cloud_sessions.json'
DEFAULT_RECEIPTS = Path('state/market-receipts')
PRICE_FIELDS = ('open', 'high', 'low', 'close')
FEATURES = ('ma5', 'ma20', 'ma60', 'macd', 'macd_signal', 'macd_hist', 'rsi14',
            'boll_upper', 'boll_mid', 'boll_lower', 'volume_ratio', 'volatility20')
FIVE_MINUTES = pd.Timedelta(minutes=5)


def _calendar():
    if not CALENDAR.is_file():
        raise ValueError('missing packaged exchange calendar')
    return Calendar(CALENDAR)


def _packet(observation, calendar):
    symbol = observation['symbol']
    market, zone, _ = SYMBOLS[symbol]
    observed = pd.Timestamp(observation['received_at'])
    bars = pd.DataFrame(observation['bars'])
    # Keep identical session restrictions for both adapters, including shortened
    # US sessions and the China lunch break. Do not fabricate missing candles.
    ends = pd.to_datetime(bars['end'], utc=True)
    mask = []
    for end in ends:
        start = end - FIVE_MINUTES
        local_end = end.tz_convert(zone)
        session = calendar.session(symbol, str(local_end.date()))
        aligned = end == end.floor('5min')
        in_hours = bool(session and pd.Timestamp(session['open']) <= start and end <= pd.Timestamp(session['close']))
        outside_lunch = market != 'CN' or local_end.strftime('%H:%M') <= '11:30' or start.tz_convert(zone).strftime('%H:%M') >= '13:00'
        mask.append(aligned and in_hours and outside_lunch and end <= observed)
    frame = bars.loc[mask].copy()
    if frame.empty:
        raise ValueError('no complete bar within verified regular sessions')
    frame = calculate(frame)
    latest = frame.iloc[-1]
    end = pd.Timestamp(latest['end'])
    session_day = str(end.tz_convert(zone).date())
    age = (observed - end).total_seconds()
    reasons = []
    if not calendar.status(symbol, observed).startswith('交易中') or str(observed.tz_convert(zone).date()) != session_day:
        reasons.append('market closed or outside calendar coverage')
    if age > 300:
        reasons.append('five-minute close more than five minutes old')
    if latest['volume'] <= 0 or not float(latest['volume']).is_integer():
        reasons.append('invalid or zero share volume')
    if observation['rejected_bars']:
        reasons.append('provider returned invalid candles')
    if len(frame) < 60:
        reasons.append('less than 60 completed candles for indicators')
    def candle(row):
        return {**{k: float(row[k]) for k in PRICE_FIELDS}, 'volume': float(row['volume'])}
    receipt = observation['raw_evidence']
    return {
        'schema': 'cloud-bar-v1', 'mode': 'live', 'market': market, 'symbol': symbol,
        'timeframe': '5m', 'currency': 'CNY' if market == 'CN' else 'USD', 'session': session_day,
        'bar_start': (end - FIVE_MINUTES).isoformat(), 'bar_end': end.isoformat(),
        'observed_at': observed.isoformat(), 'provider': observation['source'], 'bar': candle(latest),
        'candles': [{'end': row['end'], **candle(row)} for row in frame.tail(60).to_dict('records')],
        'indicators': {k: float(latest[k]) if math.isfinite(latest[k]) else None for k in FEATURES},
        'quality': {'tradable': not reasons, 'reason': ', '.join(reasons) or 'fresh completed regular-session paper bar',
                    'age_seconds_at_receipt': age, 'latency_certified': False, 'basis': observation['basis']},
        'calendar_sha256': hashlib.sha256(json.dumps(calendar.data, sort_keys=True,
                                                     separators=(',', ':')).encode()).hexdigest(),
        'receipt': {'body_file': receipt['body_file'], 'sha256': receipt['sha256'], 'url': receipt['url']},
    }


def fetch_packet(symbol, raw_dir=DEFAULT_RECEIPTS):
    """Fetch directly from the existing public feed; a network error produces no packet."""
    calendar = _calendar()
    return _packet(Feed(raw_dir, calendar).fetch(symbol, '5m'), calendar)


def verify_receipt(packet, raw_dir=DEFAULT_RECEIPTS):
    """Recompute a packet from the archived original response and compare all fields."""
    name = packet['receipt']['body_file']
    if not isinstance(name, str) or not re.fullmatch(r'\d{8}T\d{6}-[a-f0-9]{10}\.body', name):
        raise ValueError('invalid receipt identifier')
    root = Path(raw_dir)
    body = (root / name).read_bytes()
    meta = json.loads((root / Path(name).with_suffix('.json')).read_text(encoding='utf-8'))
    if (meta['body_file'] != name or meta['status'] != 200 or
            hashlib.sha256(body).hexdigest() != meta['sha256']):
        raise ValueError('original HTTP receipt does not match archive')

    class ArchivedFeed(Feed):
        def request(self, url, params):
            expected = requests.Request('GET', url, params=params).prepare().url
            if meta['url'] != expected:
                raise ValueError('unexpected provider endpoint for requested symbol')
            response = requests.Response()
            response._content = body
            response.status_code = meta['status']
            return response, meta

    calendar = _calendar()
    replay = _packet(ArchivedFeed(raw_dir, calendar).fetch(packet['symbol'], '5m'), calendar)
    if json.dumps(packet, sort_keys=True, allow_nan=False) != json.dumps(replay, sort_keys=True, allow_nan=False):
        raise ValueError('packet differs from original HTTP receipt')
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--symbol', choices=tuple(SYMBOLS), required=True)
    parser.add_argument('--out', type=Path, required=True, help='new packet JSON file')
    parser.add_argument('--raw-dir', type=Path, default=DEFAULT_RECEIPTS)
    args = parser.parse_args()
    if args.out.exists():
        parser.error('output already exists; choose a new packet path')
    packet = fetch_packet(args.symbol, args.raw_dir)
    verify_receipt(packet, args.raw_dir)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with args.out.open('x', encoding='utf-8') as out:
        json.dump(packet, out, ensure_ascii=False, indent=2, allow_nan=False)
    print(json.dumps({k: packet[k] for k in ('symbol', 'session', 'bar_end', 'observed_at', 'quality')}, ensure_ascii=True))


if __name__ == '__main__':
    main()
