"""Minute polling supervisor for the existing virtual account (never a broker)."""
import argparse
from contextlib import contextmanager
import csv
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import signal
import sys
import threading

from .assistant.journal import Journal
from .cloud_paper import (MARKETS, find_event, latest_state, observe, submit,
                          is_fresh, timestamp, utcnow)


def minute_key(at):
    return at.astimezone(timezone.utc).replace(second=0, microsecond=0).isoformat()


@contextmanager
def account_lock(db):
    """OS-released, nonblocking process lock, including Windows hosts."""
    path = Path(str(Path(db).resolve()) + '.watch.lock')
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a+b') as handle:
        handle.seek(0, os.SEEK_END)
        if not handle.tell():
            handle.write(b'0')
            handle.flush()
        handle.seek(0)
        acquired = False
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except OSError as exc:
            raise RuntimeError('another minute runner owns this account') from exc
        try:
            yield
        finally:
            if acquired:
                handle.seek(0)
                if os.name == 'nt':
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle, fcntl.LOCK_UN)


def live_fetch(symbol, raw_dir):
    from .cloud_feed import fetch_packet, verify_receipt
    packet = fetch_packet(symbol, raw_dir=raw_dir)
    verify_receipt(packet, raw_dir=raw_dir)
    return packet


def load_coverages(path):
    if path is None:
        return {}
    from .cloud_actions import load_coverage
    manifest = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(manifest, dict) or set(manifest) - set(MARKETS):
        raise ValueError('coverage index must map supported symbols to path and sha256')
    result = {}
    for symbol, entry in manifest.items():
        source = Path(entry['path'])
        if not source.is_absolute():
            source = path.parent / source
        result[symbol] = load_coverage(source, entry['sha256'], mode='live')
    return result


def neutral(state, symbol, reason):
    action = 'hold' if state['positions'].get(symbol, {}).get('shares', 0) else 'wait'
    return {'action': action, 'shares': 0, 'reason': reason[:1900],
            'risk': '行情延迟、缺失或下一根价格跳变可能推翻当前判断；本轮不新增模拟订单。'}


class Watcher:
    def __init__(self, journal, calendar, decider, raw_dir, *, fetch=live_fetch,
                 clock=utcnow, symbols=tuple(MARKETS), coverage_index=None):
        self.journal, self.calendar, self.decider = journal, calendar, decider
        self.raw_dir, self.fetch, self.clock = raw_dir, fetch, clock
        self.symbols, self.coverage_index = symbols, coverage_index
        if latest_state(journal)['mode'] != 'live':
            raise ValueError('minute watch requires a live-data virtual account')

    def recover_seals(self):
        # Complete only the exact already-committed decision after a crash.
        rows = self.journal.db.execute("SELECT d.payload FROM events d LEFT JOIN events s "
            "ON s.event_key='seal:' || json_extract(d.payload,'$.packet_id') "
            "WHERE d.kind='decision' AND s.seq IS NULL ORDER BY d.seq").fetchall()
        for row in rows:
            old = json.loads(row[0])
            submit(self.journal, old['packet_id'], old['decision'])

    def record(self, key, at, payload):
        state = latest_state(self.journal)
        symbol = payload['symbol']
        payload.update(finished_at=self.clock().isoformat(),
                       account=state['accounts'][MARKETS[symbol]],
                       position=state['positions'].get(symbol),
                       pending_order=state['pending'].get(symbol))
        with self.journal.transaction():
            self.journal.append('minute_poll', key, at, payload)
        return payload

    def tick(self, at=None):
        self.recover_seals()
        at = at or self.clock()
        tick = minute_key(at)
        records = []
        for symbol in self.symbols:
            key = f'minute:{tick}:{symbol}'
            prior = find_event(self.journal, key)
            if prior:
                records.append(prior)
                continue
            started = self.clock()
            with self.journal.transaction():
                if not find_event(self.journal, 'start:' + key):
                    self.journal.append('minute_started', 'start:' + key, tick,
                        {'symbol': symbol, 'scheduled_minute': tick, 'started_at': started.isoformat()})
            state = latest_state(self.journal)
            record = {'symbol': symbol, 'scheduled_minute': tick,
                      'started_at': started.isoformat(), 'packet_id': None,
                      'bar_end': None, 'received_at': None, 'order_result': None,
                      'proposal': None, 'decision_sealed': False}
            stage = 'calendar'
            try:
                market_status = self.calendar.status(symbol, started)
                record['market_status'] = market_status
                if minute_key(started) != tick:
                    record.update(status='missed_deadline', **neutral(state, symbol,
                        '上一证券处理超过本分钟预算；记录本轮跳过，下分钟重试。'))
                elif not market_status.startswith('交易中'):
                    record.update(status='market_closed', **neutral(state, symbol,
                        '交易所日历：' + market_status))
                else:
                    stage = 'fetch'
                    packet = self.fetch(symbol, self.raw_dir)
                    record.update(bar_end=packet['bar_end'], received_at=packet['observed_at'],
                                  quality=packet['quality'], receipt=packet.get('receipt'))
                    packet_id = symbol + '/' + timestamp(packet['bar_end']).isoformat()
                    record['packet_id'] = packet_id
                    existed = find_event(self.journal, 'quote:' + packet_id)
                    # Manifests can be refreshed while the runner remains alive.
                    stage = 'corporate_actions'
                    coverage = load_coverages(self.coverage_index).get(symbol)
                    stage = 'observe'
                    observation = observe(self.journal, packet, coverage)
                    state = latest_state(self.journal)
                    if not existed:
                        record['order_result'] = observation['order_result']
                    sealed = find_event(self.journal, 'decision:' + packet_id)
                    if sealed:
                        record.update(status='no_new_bar', **neutral(state, symbol,
                            '已完成的五分钟 K 线没有更新；保留此前封存决定，本分钟不重复下单。'))
                        record['previous_decision'] = sealed['decision']
                    else:
                        evidence = observation['packet']
                        if symbol in state['pending']:
                            decision = neutral(state, symbol, '已有待成交模拟订单，等待后续完整 K 线撮合。')
                            result_status = 'pending_order'
                        elif not is_fresh(evidence, self.clock()):
                            decision = neutral(state, symbol, '行情不满足成交质量要求：' + evidence['quality']['reason'])
                            result_status = 'untradable'
                        elif minute_key(self.clock()) != tick:
                            decision = neutral(state, symbol, '行情获取超过本分钟预算，暂缓新增订单。')
                            result_status = 'missed_deadline'
                        else:
                            stage = 'decide'
                            try:
                                decision = self.decider(observation, state)
                                record['proposal'] = decision
                                result_status = 'decision'
                                if minute_key(self.clock()) != tick:
                                    decision = neutral(state, symbol,
                                        'AI 判断完成时已超过本分钟预算，暂缓新增订单。')
                                    result_status = 'missed_deadline'
                            except Exception as exc:
                                record['error'] = f'{type(exc).__name__}: {str(exc)[:1500]}'
                                decision = neutral(state, symbol, 'AI 判断失败或超时，本轮等待。')
                                result_status = 'decision_error'
                        stage = 'submit'
                        try:
                            submission = submit(self.journal, packet_id, decision)
                        except (ValueError, TypeError, KeyError) as exc:
                            # Do not conceal a committed decision whose seal failed.
                            if find_event(self.journal, 'decision:' + packet_id):
                                raise
                            record['error'] = f'{type(exc).__name__}: {str(exc)[:1500]}'
                            fallback = neutral(latest_state(self.journal), symbol,
                                '提议未通过账户、股数或行情校验，本轮等待。')
                            submission = submit(self.journal, packet_id, fallback)
                            result_status = 'proposal_rejected'
                        record.update(status=result_status, decision_sealed=True,
                                      **submission['decision'])
            except Exception as exc:
                # No fabricated bars, fills, or decisions on failed observation.
                record.update(status='error', stage=stage,
                    error=f'{type(exc).__name__}: {str(exc)[:1500]}',
                    **neutral(latest_state(self.journal), symbol,
                              f'{stage} 阶段失败，本轮不新增订单；详见 error。'))
            records.append(self.record(key, tick, record))
        return records


def export_csv(journal, out):
    fields = ['scheduled_minute','started_at','finished_at','symbol','status','action','shares',
              'reason','risk','packet_id','bar_end','received_at','decision_sealed',
              'order_result','pending_order','account','position','error','proposal']
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open('x', encoding='utf-8-sig', newline='') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        for item in journal.events('minute_poll'):
            row = {}
            for field in fields:
                value = item['payload'].get(field, '')
                if isinstance(value, (dict, list)):
                    value = json.dumps(value, ensure_ascii=False, allow_nan=False)
                if isinstance(value, str) and value.startswith(('=', '+', '-', '@', '\t', '\r')):
                    value = "'" + value
                row[field] = value
            writer.writerow(row)
    return str(out)


def run_loop(watcher, stop):
    while not stop.is_set():
        started = watcher.clock()
        records = watcher.tick(started)
        print(json.dumps({'minute': minute_key(started), 'results': [
            {k: r[k] for k in ('symbol','status','action')} for r in records]},
            ensure_ascii=False), flush=True)
        finished = watcher.clock()
        next_minute = started.replace(second=0, microsecond=0) + timedelta(minutes=1)
        if finished >= next_minute:
            skipped = int((finished - next_minute).total_seconds() // 60) + 1
            with watcher.journal.transaction():
                watcher.journal.append('watch_overrun', 'overrun:' + minute_key(started),
                    finished.isoformat(), {'from_minute': minute_key(next_minute),
                    'missed_minutes': skipped, 'reason': 'previous polling cycle exceeded 60 seconds'})
            next_minute = finished.replace(second=0, microsecond=0) + timedelta(minutes=1)
        stop.wait(max(0, (next_minute - watcher.clock()).total_seconds()))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, required=True)
    parser.add_argument('--symbols', nargs='+', choices=list(MARKETS), default=list(MARKETS))
    parser.add_argument('--coverage-index', type=Path)
    parser.add_argument('--codex-executable', default='codex')
    parser.add_argument('--decision-timeout', type=float, default=20)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('once')
    commands.add_parser('run')
    commands.add_parser('export').add_argument('--out', type=Path, required=True)
    args = parser.parse_args(argv)
    if not args.db.is_file():
        parser.error('ledger missing; run tools/cloud_checkpoint.py start first')
    if not 0 < args.decision_timeout <= 25:
        parser.error('--decision-timeout must be in (0,25] seconds')
    args.symbols = tuple(dict.fromkeys(args.symbols))
    with account_lock(args.db):
        journal = Journal(args.db)
        try:
            if args.command == 'export':
                return {'file': export_csv(journal, args.out)}
            from .cloud_feed import _calendar
            from .cloud_decider import CodexDecider
            watcher = Watcher(journal, _calendar(),
                CodexDecider(timeout=args.decision_timeout, executable=args.codex_executable),
                args.db.parent / 'raw', symbols=args.symbols, coverage_index=args.coverage_index)
            if args.command == 'once':
                return watcher.tick()
            stop = threading.Event()
            for signum in (signal.SIGINT, signal.SIGTERM):
                signal.signal(signum, lambda *_: stop.set())
            run_loop(watcher, stop)
            return {'status': 'stopped', 'chain_hash': journal.verify()}
        finally:
            journal.db.close()


if __name__ == '__main__':
    try:
        print(json.dumps(main(), ensure_ascii=False, allow_nan=False))
    except (ValueError, OSError, RuntimeError) as exc:
        print(json.dumps({'error': str(exc)}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
