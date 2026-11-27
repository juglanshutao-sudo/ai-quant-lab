"""One-shot, recoverable Codex paper trading. All money and fills are virtual."""
import argparse
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
import tempfile

from .assistant.journal import Journal, canonical
from .cloud_actions import apply_actions


MARKETS = {'000001.SZ': 'CN', '600519.SH': 'CN', 'AAPL': 'US', 'MSFT': 'US'}
CAPITAL = 100_000.0
MAX_AGE = timedelta(minutes=5)
ORDER_LIFETIME = timedelta(minutes=15)
VERSION = 'codex-paper-v1'


def utcnow():
    return datetime.now(timezone.utc)


def timestamp(value):
    instant = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if instant.tzinfo is None:
        raise ValueError('timestamp must include timezone')
    return instant.astimezone(timezone.utc)


def digest(obj):
    return hashlib.sha256(canonical(obj).encode()).hexdigest()


def initial_state(mode):
    accounts = {market: {'cash': CAPITAL, 'unsettled_sales': [], 'fees': 0.0} for market in ('CN', 'US')}
    return {'version': VERSION, 'mode': mode, 'accounts': accounts, 'positions': {}, 'pending': {}}


def find_event(journal, key):
    row = journal.db.execute('SELECT payload FROM events WHERE event_key=?', (key,)).fetchone()
    return json.loads(row[0]) if row else None


def latest_state(journal):
    row = journal.db.execute("SELECT payload FROM events WHERE kind='state' ORDER BY seq DESC LIMIT 1").fetchone()
    if row is None:
        raise ValueError('initialize this cloud ledger first')
    state = json.loads(row[0])
    if state.get('version') != VERSION:
        raise ValueError('incompatible paper ledger')
    return state


def initialize(journal, mode):
    if mode not in ('live', 'demo'):
        raise ValueError('unknown experiment mode')
    with journal.transaction():
        if journal.db.execute('SELECT 1 FROM events LIMIT 1').fetchone():
            state = latest_state(journal)
            if state['mode'] != mode:
                raise ValueError('existing ledger mode differs')
            return state
        state = initial_state(mode)
        journal.append('state', 'genesis', utcnow().isoformat(), state)
        return state


def equity(state, market):
    account = state['accounts'][market]
    positions = [p for symbol, p in state['positions'].items() if MARKETS[symbol] == market]
    stock = sum(p['shares'] * p['mark'] for p in positions)
    dividends = sum(r['amount'] for p in positions for r in p['receivables'])
    total = account['cash'] + stock + dividends + sum(s['amount'] for s in account['unsettled_sales'])
    return total, stock


def validate_packet(packet, mode, now):
    symbol = packet['symbol']
    if (packet['schema'] != 'cloud-bar-v1' or packet['mode'] != mode or packet['timeframe'] != '5m'
            or symbol not in MARKETS or MARKETS[symbol] != packet['market']
            or packet['currency'] != {'CN': 'CNY', 'US': 'USD'}[MARKETS[symbol]]):
        raise ValueError('invalid packet identity, market, currency or mode')
    start, end, received = (timestamp(packet[key]) for key in ('bar_start','bar_end','observed_at'))
    day = date.fromisoformat(packet['session'])
    if not start < end <= received or end-start != timedelta(minutes=5) or end.date() != day:
        raise ValueError('require completed five-minute bar within session')
    if not isinstance(packet['provider'], str) or not packet['provider'].strip():
        raise ValueError('missing quote source')
    if not isinstance(packet['quality']['tradable'], bool) or not isinstance(packet['indicators'], dict):
        raise ValueError('missing quote quality or indicators')
    if mode == 'live' and received > now:
        raise ValueError('future quote receipt')
    values = [packet['bar'][key] for key in ('open','high','low','close','volume')]
    if any(type(v) not in (int,float) or not math.isfinite(v) for v in values):
        raise ValueError('invalid price or volume')
    op, high, low, close, volume = values
    if not (0 < low <= min(op,close) <= max(op,close) <= high and volume >= 0):
        raise ValueError('invalid OHLC or volume')


def is_fresh(packet, at):
    return packet['quality']['tradable'] and timedelta(0) <= at-timestamp(packet['bar_end']) <= MAX_AGE


def charge(market, side, value):
    if market == 'US':
        return max(1.0, value * .0001)
    return max(5.0, value * .0003) + value * (.00001 + (.0005 if side == 'sell' else 0))


def advance_session(state, packet, position, coverage):
    day, symbol, market = packet['session'], packet['symbol'], packet['market']
    account = state['accounts'][market]
    payments = [s for s in account['unsettled_sales'] if s['day'] < day]
    account['cash'] += sum(s['amount'] for s in payments)
    account['unsettled_sales'] = [s for s in account['unsettled_sales'] if s['day'] >= day]
    if position['session'] == day:
        return []
    shares, receivables, cash, effects = apply_actions(position['session'], day, symbol,
        position['shares'], position['receivables'], coverage, packet['observed_at'])
    account['cash'] += cash
    position.update(session=day, shares=shares, receivables=receivables, bought_today=0)
    return effects


def validate_trade(state, symbol, side, shares, price, fee):
    market = MARKETS[symbol]
    held = state['positions'][symbol]
    day = held['session']
    if side == 'sell':
        sellable = held['shares'] - (held['bought_today'] if market == 'CN' else 0)
        if shares > sellable or shares*price <= fee:
            raise ValueError('insufficient sellable shares or sale proceeds')
        if market == 'CN' and shares % 100 and shares != sellable:
            raise ValueError('CN sell requires whole lots or entire odd-lot remainder')
        return
    if any(p['session'] != day and p['shares'] for s,p in state['positions'].items() if MARKETS[s] == market):
        raise ValueError('refresh other overnight holdings before sizing a purchase')
    if market == 'CN' and shares % 100:
        raise ValueError('CN purchase requires 100-share lots')
    total, stocks = equity(state, market)
    stocks += held['shares'] * (price - held['mark'])
    total += held['shares'] * (price - held['mark']) - fee
    value = shares * price
    if value + fee > state['accounts'][market]['cash']:
        raise ValueError('insufficient cash')
    if (held['shares']+shares)*price > total*.20 or stocks+value > total*.40:
        raise ValueError('position budget exceeded (20% asset / 40% market)')


def match_order(state, packet, order, seal, now, decision_state):
    symbol, day = packet['symbol'], packet['session']
    start = timestamp(packet['bar_start'])
    if day != order['session'] or now > timestamp(order['expires']):
        return {'status':'expired'}
    if not seal or start <= timestamp(seal['effective_at']) or not is_fresh(packet, now):
        return None
    side, shares, market = order['action'], order['shares'], MARKETS[symbol]
    bar = packet['bar']
    if shares > order['signal_volume']*.01 or bar['volume'] == 0 or (market == 'CN' and bar['high'] == bar['low']):
        return {'status':'unfilled', 'reason':'insufficient observed liquidity or locked CN bar'}
    price = bar['open']*(1.001 if side == 'buy' else .999)
    fee = charge(market, side, shares*price)
    try:
        # Use the portfolio marks known when the order was sized. Another symbol's
        # closing mark from this very bar cannot determine an opening fill.
        validate_trade(decision_state, symbol, side, shares, price, fee)
        if side == 'buy' and shares * price + fee > state['accounts'][market]['cash']:
            raise ValueError('insufficient cash at execution')
    except ValueError as exc:
        return {'status':'unfilled', 'reason':str(exc)}
    p = state['positions'][symbol]
    account = state['accounts'][market]
    if side == 'buy':
        account['cash'] -= shares*price + fee
        p['shares'] += shares
        p['bought_today'] += shares
    else:
        p['shares'] -= shares
        net = shares*price - fee
        if market == 'US':
            account['unsettled_sales'].append({'day':day, 'amount':net})
        else:
            account['cash'] += net
    account['fees'] += fee
    return {'status':'filled','symbol':symbol,'side':side,'shares':shares,'price':price,'fee':fee,
            'raw_open':bar['open'],'bar_start':packet['bar_start'],'bar_end':packet['bar_end']}


def market_receipt(journal, state, market):
    account = state['accounts'][market]
    if 'last_receipt' in account:
        return timestamp(account['last_receipt'])
    # Ledgers written before the market watermark still contain the sealed times.
    previous = [find_event(journal, 'quote:'+p['packet_id'])['packet']['observed_at']
                for s, p in state['positions'].items() if MARKETS[s] == market and p['packet_id']]
    return max(map(timestamp, previous), default=None)


def expire_orders(journal, state, market, now, skip=None):
    for symbol, order in list(state['pending'].items()):
        if MARKETS[symbol] != market or symbol == skip or now <= timestamp(order['expires']):
            continue
        del state['pending'][symbol]
        result = {'status':'expired', 'symbol':symbol, 'decision_packet_id':order['packet_id']}
        journal.append('expiry', 'expiry:'+order['packet_id'], now.isoformat(), result)
        journal.append('state', 'state:expiry:'+order['packet_id'], now.isoformat(), state)


def observe(journal, packet, coverage=None):
    with journal.transaction():
        state = latest_state(journal)
        wall = utcnow()
        validate_packet(packet, state['mode'], wall)
        now = wall if state['mode']=='live' else timestamp(packet['observed_at'])
        symbol, day = packet['symbol'], packet['session']
        bar_id = symbol + '/' + timestamp(packet['bar_end']).isoformat()
        market = MARKETS[symbol]
        receipt = timestamp(packet['observed_at'])
        watermark = market_receipt(journal, state, market)
        prior = find_event(journal,'quote:'+bar_id)
        if prior:
            if prior['packet']['bar'] != packet['bar']:
                raise ValueError('already sealed bar revised upstream')
            if watermark is None or receipt >= watermark:
                # Persist the polling watermark if (and only if) an expiry
                # changes the account. An identical retry leaves no new rows.
                state['accounts'][market]['last_receipt'] = receipt.isoformat()
                expire_orders(journal, state, market, now)
            return prior
        if watermark and receipt < watermark:
            raise ValueError('out-of-order observation receipt for market')
        p = state['positions'].setdefault(symbol, {'session':day, 'shares':0, 'receivables':[], 'mark':0,
                        'bought_today':0,'bar_end':None,'packet_id':None})
        for peer_symbol, peer in state['positions'].items():
            if MARKETS[peer_symbol] == MARKETS[symbol] and peer['bar_end'] and timestamp(peer['bar_end']) > timestamp(packet['bar_end']):
                raise ValueError('out-of-order observation for market')
        state['accounts'][market]['last_receipt'] = receipt.isoformat()
        expire_orders(journal, state, market, now, skip=symbol)
        effects = advance_session(state,packet,p,coverage)
        order = state['pending'].get(symbol)
        outcome = None
        if order:
            seal = find_event(journal, 'seal:'+order['packet_id'])
            decision_state = find_event(journal, 'state:decision:'+order['packet_id'])
            outcome = match_order(state,packet,order,seal,now,decision_state)
            if outcome is not None:
                outcome['decision_packet_id'] = order['packet_id']
                del state['pending'][symbol]
        p.update(mark=packet['bar']['close'], bar_end=packet['bar_end'], packet_id=bar_id)
        account = state['accounts'][MARKETS[symbol]]
        result = {'packet_id':bar_id,'packet':packet,'corporate_actions':effects,
                  'reviewed_manifest_sha256':coverage.digest if coverage else None,'order_result':outcome,
                  'account':account,'position':p,'equity':equity(state,MARKETS[symbol])[0]}
        journal.append('observation','quote:'+bar_id,packet['observed_at'],result)
        journal.append('state','state:quote:'+bar_id,packet['observed_at'],state)
        return result


def submit(journal, packet_id, decision):
    if set(decision) != {'action','shares','reason','risk'}:
        raise ValueError('expected action, shares, reason, risk')
    side, shares = decision['action'], decision['shares']
    if side not in ('buy','sell','hold','wait') or type(shares) is not int or shares < 0 or shares > 100000000 or (side in ('hold','wait')) != (shares == 0):
        raise ValueError('invalid action or shares')
    if any(not isinstance(decision[k],str) or not 1<=len(decision[k].strip())<=2000 for k in ('reason','risk')):
        raise ValueError('provide decision rationale and risk')
    with journal.transaction():
        state = latest_state(journal)
        prior = find_event(journal,'decision:'+packet_id)
        if prior and prior['decision'] != decision:
            raise ValueError('a different decision is already sealed')
        if not prior:
            evidence = find_event(journal,'quote:'+packet_id)
            if not evidence:
                raise ValueError('unknown evidence packet')
            packet = evidence['packet']
            symbol = packet['symbol']
            now = utcnow() if state['mode']=='live' else timestamp(packet['observed_at'])
            p = state['positions'][symbol]
            later = any(timestamp(q['bar_end']) > timestamp(packet['bar_end'])
                        for other, q in state['positions'].items() if MARKETS[other] == MARKETS[symbol])
            watermark = market_receipt(journal, state, MARKETS[symbol])
            if p['packet_id'] != packet_id or later or watermark > timestamp(packet['observed_at']):
                raise ValueError('newer market evidence already revealed')
            if side in ('buy','sell'):
                expire_orders(journal, state, MARKETS[symbol], now)
                if not is_fresh(packet,now) or symbol in state['pending']:
                    raise ValueError('stale evidence or existing pending order')
                price = p['mark']
                validate_trade(state,symbol,side,shares,price,charge(MARKETS[symbol],side,shares*price))
                state['pending'][symbol] = {**decision,'session':p['session'],'packet_id':packet_id,
                                            'signal_volume':packet['bar']['volume'],
                                            'expires':(now+ORDER_LIFETIME).isoformat()}
            prior = {'packet_id':packet_id,'decision':decision,'decided_at':now.isoformat(),
                     'actor':'external Codex submission','evidence_sha256':digest(packet)}
            journal.append('decision','decision:'+packet_id,now.isoformat(),prior)
            journal.append('state','state:decision:'+packet_id,now.isoformat(),state)
    # A second record timestamps AFTER the decision transaction was durably committed.
    # A crash in this gap requires an identical retry before any fill is eligible.
    with journal.transaction():
        if not find_event(journal,'seal:'+packet_id):
            when = utcnow().isoformat()
            if state['mode'] == 'demo':
                evidence = find_event(journal, 'quote:'+packet_id)['packet']
                latest = market_receipt(journal, latest_state(journal), MARKETS[evidence['symbol']])
                when = max(timestamp(prior['decided_at']), latest).isoformat()
            journal.append('seal','seal:'+packet_id,when,{'effective_at':when})
    return prior


def snapshot(source, destination):
    """SQLite online backup + integrity verification, published without overwriting."""
    source, destination = Path(source), Path(destination)
    if not source.is_file() or destination.exists():
        raise ValueError('backup/restore requires an existing source and a new destination')
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as scratch:
        temporary = Path(scratch)/'snapshot.sqlite'
        with closing(sqlite3.connect(source.resolve().as_uri()+'?mode=ro',uri=True)) as origin:
            with closing(sqlite3.connect(temporary)) as target:
                origin.backup(target)
        verified = Journal(temporary)
        try:
            latest_state(verified)
            if verified.db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise ValueError('SQLite integrity check failed')
            head = verified.verify()
            verified.db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        finally:
            verified.db.close()
        os.link(temporary,destination)
    return {'file':str(destination),'chain_hash':head,
            'sha256':hashlib.sha256(destination.read_bytes()).hexdigest()}


def status(journal):
    # A single read snapshot covers the account snapshot, counts and digest.
    with journal.transaction():
        state = latest_state(journal)
        active, expired = {}, {}
        for symbol, order in state['pending'].items():
            at = utcnow() if state['mode'] == 'live' else market_receipt(journal, state, MARKETS[symbol])
            (expired if at > timestamp(order['expires']) else active)[symbol] = order
        return {**state, 'chain_hash':journal.verify(),
                'pending': active, 'expired_pending': expired,
                'equity':{m:equity(state,m)[0] for m in ('CN','US')},
                'counts':dict(journal.db.execute('SELECT kind,COUNT(*) FROM events GROUP BY kind'))}


def load_json(path):
    data = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict):
        raise ValueError('expected JSON object')
    return data


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db',required=True,type=Path)
    commands = parser.add_subparsers(dest='command',required=True)
    commands.add_parser('init').add_argument('--mode',choices=['demo','live'],required=True)
    obs = commands.add_parser('observe')
    source = obs.add_mutually_exclusive_group(required=True)
    source.add_argument('--packet',type=Path,help='demo evidence JSON')
    source.add_argument('--symbol',choices=list(MARKETS),help='fetch live source directly')
    obs.add_argument('--coverage',type=Path,help='reviewed corporate action manifest')
    obs.add_argument('--coverage-sha256',help='independently pinned manifest hash')
    decision = commands.add_parser('submit')
    decision.add_argument('--packet-id',required=True)
    decision.add_argument('--decision',required=True,type=Path)
    commands.add_parser('status')
    commands.add_parser('backup').add_argument('--out',required=True,type=Path)
    commands.add_parser('restore').add_argument('--from',dest='source',required=True,type=Path)
    args = parser.parse_args(argv)
    if args.command == 'restore':
        return snapshot(args.source,args.db)
    if args.command == 'backup':
        return snapshot(args.db,args.out)
    if args.command != 'init' and not args.db.is_file():
        raise ValueError('ledger missing: initialize or restore before running')
    journal = Journal(args.db)
    try:
        if args.command == 'init':
            return initialize(journal,args.mode)
        if args.command == 'status':
            return status(journal)
        if args.command == 'submit':
            return submit(journal,args.packet_id,load_json(args.decision))
        mode = latest_state(journal)['mode']
        if bool(args.coverage) != bool(args.coverage_sha256):
            raise ValueError('supply both coverage manifest and independently pinned hash')
        coverage = None
        if args.coverage:
            from .cloud_actions import load_coverage
            coverage = load_coverage(args.coverage,args.coverage_sha256,mode='live' if mode=='live' else 'fixture')
        if args.symbol and mode == 'live':
            from .cloud_feed import fetch_packet, verify_receipt
            raw_dir = args.db.parent/'raw'
            packet = fetch_packet(args.symbol,raw_dir=raw_dir)
            verify_receipt(packet,raw_dir=raw_dir)
        elif args.packet and mode == 'demo':
            packet = load_json(args.packet)
        else:
            raise ValueError('live mode requires --symbol; demo mode requires --packet')
        return observe(journal,packet,coverage)
    finally:
        journal.db.close()


if __name__ == '__main__':
    try:
        print(json.dumps(main(),ensure_ascii=False,allow_nan=False))
    except (ValueError,TypeError,KeyError,OSError,RuntimeError,sqlite3.Error) as exc:
        print(json.dumps({'error':str(exc)},ensure_ascii=False),file=sys.stderr)
        sys.exit(1)
