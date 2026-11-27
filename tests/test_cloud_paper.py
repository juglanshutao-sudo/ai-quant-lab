import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from quant_lab.assistant.journal import Journal
from quant_lab.cloud_paper import initialize, observe, submit, status, snapshot, main


def packet(start, end, received, *, symbol='AAPL', price=100.0, day='2024-06-03', tradable=True):
    cn = symbol.endswith(('.SZ','.SH'))
    return {'schema':'cloud-bar-v1','mode':'demo','symbol':symbol,'timeframe':'5m',
            'session':day,'market':'CN' if cn else 'US','currency':'CNY' if cn else 'USD',
            'bar_start':day+'T'+start+':00+00:00','bar_end':day+'T'+end+':00+00:00',
            'observed_at':day+'T'+received+':01+00:00','provider':'synthetic-test',
            'bar':{'open':price,'high':price+1,'low':price-1,'close':price,'volume':100000},
            'quality':{'tradable':tradable,'reason':'fixture'},'indicators':{}}


def decision(action, shares):
    return {'action':action,'shares':shares,'reason':'Test of completed candle.','risk':'Gap risk.'}


class CodexPaperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.path = self.root/'paper.sqlite'
        self.j = Journal(self.path)
        initialize(self.j,'demo')

    def tearDown(self):
        self.j.db.close()
        self.tmp.cleanup()

    def test_no_overlap_duplicate_retry_conflict_and_following_fill(self):
        origin = observe(self.j,packet('14:30','14:35','14:35'))
        intent = decision('buy',100)
        first = submit(self.j,origin['packet_id'],intent)
        self.assertEqual(first,submit(self.j,origin['packet_id'],intent))
        with self.assertRaisesRegex(ValueError,'different decision'):
            submit(self.j,origin['packet_id'],decision('buy',99))
        self.assertIsNone(observe(self.j,packet('14:35','14:40','14:40'))['order_result'])
        bar = packet('14:40','14:45','14:45')
        result = observe(self.j,bar)
        self.assertEqual(result,observe(self.j,bar))
        self.assertEqual(result['order_result']['status'],'filled')
        self.assertEqual(result['position']['shares'],100)
        self.assertAlmostEqual(result['account']['cash'],89988.999,places=4)
        self.assertEqual(len(self.j.events('decision')),1)
        self.assertFalse(status(self.j)['pending'])

    def test_backup_pending_restore_and_duplicate_same_result(self):
        source = observe(self.j,packet('14:30','14:35','14:35'))
        submit(self.j,source['packet_id'],decision('buy',3))
        backup = self.root/'backup.sqlite'
        result = snapshot(self.path,backup)
        self.assertEqual(result['chain_hash'],self.j.verify())
        restored = self.root/'restored.sqlite'
        main(['--db',str(restored),'restore','--from',str(backup)])
        j2 = Journal(restored)
        try:
            self.assertEqual(status(self.j),status(j2))
            self.assertEqual(observe(self.j,packet('14:40','14:45','14:45')),
                             observe(j2,packet('14:40','14:45','14:45')))
        finally:
            j2.db.close()
        with self.assertRaises(ValueError):
            snapshot(self.path,restored)

    def test_offline_report_uses_sealed_bars_indicators_and_daily_valuation(self):
        from tools.report_cloud_paper import export
        empty = self.root/'empty.html'
        head = self.j.verify()
        self.assertEqual(export(self.path, empty), head)
        self.assertIn('observe --symbol AAPL', empty.read_text(encoding='utf-8'))
        sample = packet('14:30','14:35','14:35')
        earlier = {**sample['bar'], 'end':'2024-06-03T14:30:00Z'}
        sample['candles'] = [earlier, {**sample['bar'], 'end':sample['bar_end']}]
        sample['indicators'] = {'MA5':102.875, 'RSI':None}
        sample['provider'] = '<test source>'
        observe(self.j, sample)
        another = packet('14:35','14:40','14:40')
        another.update(candles=[earlier], indicators=sample['indicators'], provider=sample['provider'])
        observe(self.j, another)
        before = self.j.verify()
        rendered = self.root/'reported.html'
        self.assertEqual(export(self.path, rendered), before)
        self.assertEqual(self.j.verify(), before)
        page = rendered.read_text(encoding='utf-8')
        for expected in ('已保存 3 根', '102.875', '&lt;test source&gt;', '各观测日末次估值',
                         'observe --symbol MSFT', '合成演示', '<svg', '2024-06-03T14:40:01+00:00'):
            self.assertIn(expected, page)
        self.assertNotIn('observe --symbol AAPL', page)

    def test_rejected_inputs_do_not_advance_holdings(self):
        p = packet('14:30','14:35','14:35',symbol='000001.SZ')
        p['bar']['close'] = float('nan')
        with self.assertRaises(ValueError):
            observe(self.j,p)
        self.assertEqual(status(self.j)['positions'],{})
        p['bar']['close'] = 100
        key = observe(self.j,p)['packet_id']
        with self.assertRaisesRegex(ValueError,'lots'):
            submit(self.j,key,decision('buy',5))
        with self.assertRaisesRegex(ValueError,'budget'):
            submit(self.j,key,decision('buy',300))
        with self.assertRaisesRegex(ValueError,'sellable'):
            submit(self.j,key,decision('sell',100))
        submit(self.j,key,decision('buy',100))
        next_key = observe(self.j,packet('14:40','14:45','14:45',symbol='000001.SZ'))['packet_id']
        with self.assertRaisesRegex(ValueError,'sellable'):
            submit(self.j,next_key,decision('sell',100))
        before = self.j.verify()
        with self.assertRaises(ValueError):
            observe(self.j,packet('14:30','14:35','14:35',symbol='000001.SZ',day='2024-06-04'))
        self.assertEqual(before,self.j.verify())

    def test_stale_and_prior_evidence_do_not_create_orders(self):
        p = observe(self.j,packet('14:30','14:35','14:35'))
        observe(self.j,packet('14:35','14:40','14:40',symbol='MSFT'))
        with self.assertRaisesRegex(ValueError,'newer'):
            submit(self.j,p['packet_id'],decision('buy',10))
        p = observe(self.j,packet('14:40','14:45','14:54'))
        with self.assertRaisesRegex(ValueError,'stale'):
            submit(self.j,p['packet_id'],decision('buy',2))
        self.assertEqual(status(self.j)['pending'],{})

    def test_peer_watermark_tracks_receipt_and_prevents_backdated_cash(self):
        first = observe(self.j, packet('14:30','14:35','14:35'))
        observe(self.j, packet('14:30','14:35','14:36',symbol='MSFT'))
        with self.assertRaisesRegex(ValueError, 'newer'):
            submit(self.j, first['packet_id'], decision('buy', 1))
        observe(self.j, packet('14:35','14:40','14:43',symbol='MSFT'))
        with self.assertRaisesRegex(ValueError, 'out-of-order'):
            observe(self.j, packet('14:35','14:40','14:42'))
        # A first mark next session advances the market's sale settlement clock.
        observe(self.j, packet('14:30','14:35','14:35',symbol='MSFT',day='2024-06-04'))
        before = self.j.verify()
        with self.assertRaisesRegex(ValueError, 'out-of-order'):
            observe(self.j, packet('14:40','14:45','14:45'))
        self.assertEqual(before, self.j.verify())

    def test_same_bar_peer_close_cannot_change_opening_fill(self):
        first = observe(self.j, packet('14:30','14:35','14:35',symbol='MSFT'))
        submit(self.j, first['packet_id'], decision('buy', 150))
        observe(self.j, packet('14:40','14:45','14:45',symbol='MSFT'))
        signal = observe(self.j, packet('14:45','14:50','14:50'))
        submit(self.j, signal['packet_id'], decision('buy', 195))
        # A peer plunges after the 14:55 open. Its closing mark cuts the cap
        # below the order size, but wasn't observable at that opening.
        observe(self.j, packet('14:55','15:00','15:00',symbol='MSFT',price=50))
        fill = observe(self.j, packet('14:55','15:00','15:00'))
        self.assertEqual(fill['order_result']['status'], 'filled')
        self.assertEqual(fill['position']['shares'], 195)

    def test_duplicate_and_status_expire_without_creating_a_fill(self):
        from quant_lab.cloud_paper import timestamp
        j = Journal(self.root/'expiry-live.sqlite')
        try:
            initialize(j, 'live')
            evidence = dict(packet('14:30','14:35','14:35'), mode='live')
            with patch('quant_lab.cloud_paper.utcnow', return_value=timestamp(evidence['observed_at'])):
                origin = observe(j, evidence)
                submit(j, origin['packet_id'], decision('buy', 5))
            poll = dict(evidence, observed_at='2024-06-03T14:55:01Z')
            with patch('quant_lab.cloud_paper.utcnow', return_value=timestamp(poll['observed_at'])):
                before = j.verify()
                self.assertEqual(status(j)['pending'], {})
                self.assertIn('AAPL', status(j)['expired_pending'])
                self.assertEqual(before, j.verify())
                observe(j, poll)
                after = j.verify()
                observe(j, poll)
                self.assertEqual(after, j.verify())
                self.assertEqual(len(j.events('expiry')), 1)
                account = status(j)
                self.assertFalse(account['expired_pending'])
                self.assertEqual(account['positions']['AAPL']['shares'], 0)
                self.assertEqual(account['accounts']['US']['cash'], 100000)
        finally:
            j.db.close()

    def test_flat_account_expiry_and_separate_live_input_modes(self):
        p = observe(self.j,packet('14:30','14:35','14:35'))
        submit(self.j,p['packet_id'],decision('buy',5))
        next_day = observe(self.j,packet('14:30','14:35','14:35',day='2024-06-04'))
        self.assertEqual(next_day['order_result']['status'],'expired')
        live = self.root/'live.sqlite'
        main(['--db',str(live),'init','--mode','live'])
        with self.assertRaisesRegex(ValueError,'live mode requires'):
            main(['--db',str(live),'observe','--packet',str(self.root/'bogus.json')])

    def test_crash_after_durable_decision_requires_same_reply_to_seal(self):
        p = observe(self.j,packet('14:30','14:35','14:35'))
        d = decision('buy',3)
        real_append = self.j.append
        def fail(kind,*args):
            if kind=='seal':
                raise RuntimeError('simulated crash')
            return real_append(kind,*args)
        with patch.object(self.j,'append',side_effect=fail):
            with self.assertRaises(RuntimeError):
                submit(self.j,p['packet_id'],d)
        self.assertEqual(len(self.j.events('decision')),1)
        later = observe(self.j,packet('14:40','14:45','14:45'))
        self.assertIsNone(later['order_result'])
        submit(self.j,p['packet_id'],d)
        self.assertEqual(len(self.j.events('seal')),1)
    def test_rollover_split_cash_entitlement_payment_and_restore(self):
        import hashlib
        from quant_lab.cloud_actions import load_coverage
        manifest = Path(__file__).resolve().parents[1]/'examples/cloud_actions/demo/MSFT.json'
        coverage = load_coverage(manifest,hashlib.sha256(manifest.read_bytes()).hexdigest(),mode='fixture')
        def bar(day,start,end,price):
            return packet(start,end,end,symbol='MSFT',price=price,day=day)
        p = observe(self.j,bar('2024-05-20','14:30','14:35',100))
        submit(self.j,p['packet_id'],decision('buy',3))
        open_day = observe(self.j,bar('2024-05-20','14:40','14:45',100))
        after = observe(self.j,bar('2024-05-21','14:30','14:35',49.5),coverage)
        self.assertEqual(after['position']['shares'],6)
        self.assertEqual(sum(r['amount'] for r in after['position']['receivables']),3)
        self.assertAlmostEqual(open_day['equity'],after['equity'])
        submit(self.j,after['packet_id'],decision('sell',6))
        sale = observe(self.j,bar('2024-05-21','14:40','14:45',49.5))
        self.assertEqual(sale['position']['shares'],0)
        self.assertTrue(sale['account']['unsettled_sales'])
        snap = self.root/'snapshot.sqlite'
        snapshot(self.path,snap)
        restored = Journal(snap)
        try:
            peer_day = packet('14:30','14:35','14:35',symbol='AAPL',day='2024-05-22')
            settled = observe(restored, peer_day)
            self.assertEqual(settled['account']['unsettled_sales'], [])
            before = restored.verify()
            with self.assertRaisesRegex(ValueError, 'out-of-order'):
                observe(restored, bar('2024-05-21','14:45','14:50',49.5))
            self.assertEqual(before, restored.verify())
            payment = observe(restored,bar('2024-05-22','14:30','14:35',50))
            self.assertEqual(payment['position']['receivables'],[])
            self.assertEqual(payment['account']['unsettled_sales'],[])
            self.assertAlmostEqual(payment['account']['cash'],sale['equity'])
            self.assertEqual(observe(restored,bar('2024-05-22','14:30','14:35',50)),payment)
        finally:
            restored.db.close()
