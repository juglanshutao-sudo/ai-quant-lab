"""Minute-runner tests use isolated ledgers and injected quote/clock fixtures."""
import csv
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from quant_lab.assistant.journal import Journal
from quant_lab.assistant.market import Calendar
from quant_lab.cloud_paper import find_event, initialize, observe, status, submit
from quant_lab.cloud_watch import Watcher, account_lock, export_csv, minute_key, run_loop


ROOT = Path(__file__).resolve().parents[1]


def instant(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def intent(action='wait', shares=0):
    return {'action': action, 'shares': shares, 'reason': 'Fixture: trend and volume agree.',
            'risk': 'Fixture: a price gap can invalidate the signal.'}


class WatcherTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db = self.root / 'paper.sqlite'
        self.journal = Journal(self.db)
        initialize(self.journal, 'live')
        self.now = instant('2026-11-30T14:35:06Z')
        self.clock = lambda: self.now
        self.wall = patch('quant_lab.cloud_paper.utcnow', side_effect=self.clock)
        self.wall.start()
        self.calendar = Calendar(ROOT / 'contracts' / 'cloud_sessions.json')
        self.decider = Mock(return_value=intent())
        self.fetch = Mock(side_effect=lambda symbol, raw_dir: self.packet(symbol))
        self.watcher = self.make_watcher()

    def tearDown(self):
        self.wall.stop()
        self.journal.db.close()
        self.tmp.cleanup()

    def make_watcher(self, symbols=('AAPL',)):
        return Watcher(self.journal, self.calendar, self.decider, self.root / 'raw',
                       fetch=self.fetch, clock=self.clock, symbols=symbols)

    def packet(self, symbol='AAPL'):
        end = self.now.replace(minute=self.now.minute // 5 * 5, second=0, microsecond=0)
        cn = symbol.endswith(('.SZ', '.SH'))
        return {'schema': 'cloud-bar-v1', 'mode': 'live', 'symbol': symbol,
                'timeframe': '5m', 'session': str(end.date()),
                'market': 'CN' if cn else 'US', 'currency': 'CNY' if cn else 'USD',
                'bar_start': (end - timedelta(minutes=5)).isoformat(),
                'bar_end': end.isoformat(), 'observed_at': self.now.isoformat(),
                'provider': 'injected-unit-test',
                'bar': {'open': 100.0, 'high': 101.0, 'low': 99.0,
                        'close': 100.0, 'volume': 100000},
                'quality': {'tradable': True, 'reason': 'injected fixture'},
                'indicators': {'ma5': 100.0, 'ma20': 99.0, 'volatility20': .01}}

    def test_closed_lunch_holiday_early_close_and_calendar_exhaustion(self):
        cases = [('000001.SZ', '2026-11-30T01:29:00Z'),
                 ('000001.SZ', '2026-11-30T03:30:00Z'),
                 ('000001.SZ', '2026-11-30T04:15:00Z'),
                 ('000001.SZ', '2026-11-30T07:00:00Z'),
                 ('000001.SZ', '2026-10-01T02:00:00Z'),
                 ('000001.SZ', '2026-11-28T02:00:00Z'),
                 ('AAPL', '2026-11-27T18:00:00Z'),
                 ('AAPL', '2027-01-04T15:00:00Z')]
        for symbol, when in cases:
            with self.subTest(symbol=symbol, when=when):
                self.now = instant(when)
                row = self.make_watcher((symbol,)).tick()[0]
                self.assertEqual(row['status'], 'market_closed')
                self.assertEqual(row['action'], 'wait')
                self.assertFalse(row['decision_sealed'])
        self.fetch.assert_not_called()
        self.decider.assert_not_called()
        self.assertEqual(len(self.journal.events('minute_poll')), len(cases))
        self.assertEqual(self.journal.events('decision'), [])

    def test_exchange_calendar_dst_and_early_session(self):
        for when in ['2026-03-06T14:30:00Z', '2026-03-09T13:30:00Z',
                     '2026-11-02T14:30:00Z', '2026-11-27T17:59:00Z']:
            with self.subTest(when=when):
                self.assertTrue(self.calendar.status('AAPL', instant(when)).startswith('交易中'))
        for when in ['2026-03-06T13:30:00Z', '2026-03-09T13:29:00Z',
                     '2026-11-02T13:30:00Z', '2026-11-27T18:00:00Z']:
            with self.subTest(when=when):
                self.assertFalse(self.calendar.status('AAPL', instant(when)).startswith('交易中'))

    def test_minute_idempotence_and_same_bar_new_poll(self):
        first = self.watcher.tick()[0]
        head = self.journal.verify()
        self.assertEqual(self.watcher.tick()[0], first)
        self.assertEqual(self.journal.verify(), head)
        self.fetch.assert_called_once()
        self.now += timedelta(minutes=1)
        second = self.watcher.tick()[0]
        self.assertEqual(second['status'], 'no_new_bar')
        self.assertFalse(second['decision_sealed'])
        self.assertEqual(second['packet_id'], first['packet_id'])
        self.assertNotEqual(second['received_at'], first['received_at'])
        self.assertEqual(len(self.journal.events('decision')), 1)
        self.assertEqual(len(self.journal.events('minute_poll')), 2)
        self.assertEqual(self.fetch.call_count, 2)
        self.decider.assert_called_once()

    def test_pending_order_later_fill_and_no_duplicate_fill_in_audit(self):
        self.decider.return_value = intent('buy', 10)
        first = self.watcher.tick()[0]
        self.assertEqual(first['action'], 'buy')
        self.assertIsNone(first['order_result'])
        self.assertEqual(status(self.journal)['positions']['AAPL']['shares'], 0)
        self.now = instant('2026-11-30T14:40:06Z')
        pending = self.watcher.tick()[0]
        self.assertEqual(pending['status'], 'pending_order')
        self.assertIsNone(pending['order_result'])
        self.assertEqual(pending['pending_order']['packet_id'], first['packet_id'])
        self.decider.assert_called_once()
        self.decider.return_value = intent('hold')
        self.now = instant('2026-11-30T14:45:06Z')
        filled = self.watcher.tick()[0]
        self.assertEqual(filled['order_result']['status'], 'filled')
        self.assertEqual(filled['position']['shares'], 10)
        self.assertIsNone(filled['pending_order'])
        self.now += timedelta(minutes=1)
        duplicate = self.watcher.tick()[0]
        self.assertEqual(duplicate['status'], 'no_new_bar')
        self.assertEqual(duplicate['action'], 'hold')
        self.assertIsNone(duplicate['order_result'])
        fills = [x for x in self.journal.events('minute_poll')
                 if x['payload']['order_result']]
        self.assertEqual(len(fills), 1)
        self.assertAlmostEqual(status(self.journal)['accounts']['US']['cash'], 98998.0)

    def test_ai_error_is_sealed_wait_and_durable_audit(self):
        self.decider.side_effect = TimeoutError('model deadline')
        row = self.watcher.tick()[0]
        self.assertEqual(row['status'], 'decision_error')
        self.assertEqual(row['action'], 'wait')
        self.assertIn('TimeoutError', row['error'])
        self.assertTrue(row['decision_sealed'])
        self.assertIsNone(row['proposal'])
        self.assertEqual(len(self.journal.events('decision')), 1)
        self.assertEqual(find_event(self.journal, 'decision:' + row['packet_id'])['decision']['action'], 'wait')

    def test_network_failure_wait_and_hold_without_inventing_quote(self):
        self.fetch.side_effect = OSError('provider unavailable')
        row = self.watcher.tick()[0]
        self.assertEqual((row['status'], row['stage'], row['action']), ('error', 'fetch', 'wait'))
        self.assertIsNone(row['packet_id'])
        self.assertFalse(row['decision_sealed'])
        self.assertEqual(self.journal.events('observation'), [])
        self.assertEqual(self.journal.events('decision'), [])
        # Establish a real engine-managed fixture fill, then fail a later poll.
        self.fetch.side_effect = lambda symbol, raw_dir: self.packet(symbol)
        self.decider.return_value = intent('buy', 10)
        self.now = instant('2026-11-30T14:40:06Z')
        self.watcher.tick()
        self.now = instant('2026-11-30T14:50:06Z')
        self.decider.return_value = intent('hold')
        self.watcher.tick()
        self.fetch.side_effect = OSError('provider unavailable')
        self.now += timedelta(minutes=1)
        count = len(self.journal.events('observation'))
        row = self.watcher.tick()[0]
        self.assertEqual(row['action'], 'hold')
        self.assertEqual(row['position']['shares'], 10)
        self.assertEqual(len(self.journal.events('observation')), count)
        self.assertEqual(len(self.journal.events('minute_poll')), 4)
        self.journal.verify()

    def test_rejected_proposal_falls_back_to_sealed_wait(self):
        self.decider.return_value = intent('buy', 5000)
        row = self.watcher.tick()[0]
        self.assertEqual(row['status'], 'proposal_rejected')
        self.assertEqual(row['action'], 'wait')
        self.assertEqual(row['proposal'], intent('buy', 5000))
        self.assertTrue(row['decision_sealed'])
        self.assertFalse(status(self.journal)['pending'])
        self.assertEqual(len(self.journal.events('decision')), 1)

    def test_untradable_or_missing_first_bar_never_calls_ai(self):
        self.now = instant('2026-11-30T14:30:06Z')
        self.fetch.side_effect = ValueError('no complete bar within verified regular sessions')
        first = self.watcher.tick()[0]
        self.assertEqual(first['status'], 'error')
        self.assertIsNone(first['packet_id'])
        self.now = instant('2026-11-30T14:35:06Z')
        packet = self.packet()
        packet['quality'] = {'tradable': False, 'reason': 'less than 60 completed candles'}
        self.fetch.side_effect = None
        self.fetch.return_value = packet
        second = self.watcher.tick()[0]
        self.assertEqual(second['status'], 'untradable')
        self.assertEqual(second['action'], 'wait')
        self.decider.assert_not_called()
        self.assertEqual(len(self.journal.events('observation')), 1)

    def test_restart_reseals_only_exact_committed_decision(self):
        evidence = observe(self.journal, self.packet())
        real_append = self.journal.append
        def crash_on_seal(kind, *args):
            if kind == 'seal':
                raise RuntimeError('injected crash')
            return real_append(kind, *args)
        with patch.object(self.journal, 'append', side_effect=crash_on_seal):
            with self.assertRaisesRegex(RuntimeError, 'injected crash'):
                submit(self.journal, evidence['packet_id'], intent('buy', 10))
        self.assertIsNone(find_event(self.journal, 'seal:' + evidence['packet_id']))
        self.journal.db.close()
        self.journal = Journal(self.db)
        self.watcher = self.make_watcher()
        self.now += timedelta(minutes=1)
        row = self.watcher.tick()[0]
        sealed = find_event(self.journal, 'decision:' + evidence['packet_id'])
        self.assertEqual(sealed['decision'], intent('buy', 10))
        self.assertEqual(len(self.journal.events('decision')), 1)
        self.assertEqual(len(self.journal.events('seal')), 1)
        self.assertEqual(row['status'], 'no_new_bar')
        self.decider.assert_not_called()
        self.assertEqual(status(self.journal)['positions']['AAPL']['shares'], 0)

    def test_decider_overrun_cannot_submit_new_buy(self):
        def slow_decision(*args):
            self.now += timedelta(minutes=1)
            return intent('buy', 10)
        self.decider.side_effect = slow_decision
        row = self.watcher.tick()[0]
        self.assertEqual(row['status'], 'missed_deadline')
        self.assertEqual(row['action'], 'wait')
        self.assertEqual(row['proposal']['action'], 'buy')
        self.assertFalse(status(self.journal)['pending'])

    def test_peer_observe_and_submit_stay_serialized(self):
        def fetch(symbol, raw_dir):
            self.now += timedelta(seconds=1)
            return self.packet(symbol)
        self.fetch.side_effect = fetch
        rows = self.make_watcher(('AAPL', 'MSFT')).tick()
        self.assertTrue(all(row['status'] == 'decision' for row in rows))
        self.assertEqual(len(self.journal.events('decision')), 2)

    def test_process_lock_rejects_second_owner_and_releases(self):
        with account_lock(self.db):
            with self.assertRaisesRegex(RuntimeError, 'another minute runner'):
                with account_lock(self.db):
                    self.fail('a second owner acquired the lock')
        with account_lock(self.db):
            pass

    def test_csv_preserves_audit_and_escapes_formula(self):
        self.decider.return_value = {**intent(), 'reason': '=HYPERLINK("bad")'}
        self.watcher.tick()
        destination = self.root / 'audit.csv'
        export_csv(self.journal, destination)
        with destination.open(encoding='utf-8-sig', newline='') as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['reason'], "'=HYPERLINK(\"bad\")")
        self.assertEqual(json.loads(rows[0]['account'])['cash'], 100000)
        with self.assertRaises(FileExistsError):
            export_csv(self.journal, destination)

    def test_html_report_renders_poll_and_probe_without_executing_text(self):
        from tools.report_cloud_paper import export
        self.decider.return_value = {**intent(), 'reason': '<script>poll-danger</script>'}
        self.watcher.tick()
        with self.journal.transaction():
            self.journal.append('startup_probe', 'startup-probe-fixture', self.now.isoformat(),
                {'at': self.now.isoformat(), 'symbol': 'MSFT', 'status': 'probe_failed',
                 'action': 'wait', 'error': '<img src=x onerror=probe-danger>'})
        before = self.journal.verify()
        destination = self.root / 'account.html'
        self.assertEqual(export(self.db, destination), before)
        self.assertEqual(self.journal.verify(), before)
        page = destination.read_text(encoding='utf-8')
        for expected in ('分钟检查（最近 200 条，含不操作和失败）',
                         '首次行情连通性检查', 'probe_failed',
                         '&lt;script&gt;poll-danger&lt;/script&gt;',
                         '&lt;img src=x onerror=probe-danger&gt;'):
            self.assertIn(expected, page)
        self.assertNotIn('<script>poll-danger</script>', page)
        self.assertNotIn('<img src=x onerror=probe-danger>', page)

    def test_loop_stopped_before_start_does_not_fetch_or_decide(self):
        stop = Mock()
        stop.is_set.return_value = True
        run_loop(self.watcher, stop)
        self.fetch.assert_not_called()
        self.decider.assert_not_called()
        stop.wait.assert_not_called()
        self.assertEqual(self.journal.events('minute_poll'), [])

    def test_loop_overrun_is_durable_without_catchup_orders(self):
        def slow_tick(at):
            self.now += timedelta(seconds=130)
            return []
        watcher = Mock(clock=self.clock, journal=self.journal)
        watcher.tick.side_effect = slow_tick
        stop = Mock()
        stop.is_set.side_effect = [False, True]
        with patch('builtins.print'):
            run_loop(watcher, stop)
        rows = self.journal.events('watch_overrun')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['payload']['missed_minutes'], 2)
        watcher.tick.assert_called_once()
        stop.wait.assert_called_once_with(44.0)


if __name__ == '__main__':
    unittest.main()
