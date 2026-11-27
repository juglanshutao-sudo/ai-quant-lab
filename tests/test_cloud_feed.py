from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd
import requests

from quant_lab.cloud_feed import fetch_packet, verify_receipt


class CloudMarketEvidenceTests(unittest.TestCase):
    def capture(self, root, observed, forming_price=999):
        # 48 regular candles each day plus a still-forming endpoint and a lunch auction.
        rows = []
        for day in ('2026-11-24', '2026-11-25', '2026-11-26'):
            for start in ('09:35', '13:05'):
                for end in pd.date_range(f'{day} {start}', periods=24, freq='5min'):
                    price = forming_price if end >= pd.Timestamp('2026-11-26 13:35') else 10
                    rows.append(f'{end:%Y-%m-%d %H:%M},{price},{price},{price},{price},2')
        rows.append('2026-11-26 12:00,888,888,888,888,2')
        # Emulate the next bar in progress while preserving vendor's normal chronological order.
        rows = sorted(x for x in rows if x[:16] <= '2026-11-26 13:35')
        def http(url, params, **kwargs):
            response = requests.Response()
            response.status_code = 200
            response.url = requests.Request('GET', url, params=params).prepare().url
            response._content = json.dumps({'data': {'code': '000001', 'klines': rows}}).encode()
            return response
        with patch('quant_lab.assistant.market.requests.get', side_effect=http), \
             patch('quant_lab.assistant.market.utcnow', return_value=pd.Timestamp(observed)):
            return fetch_packet('000001.SZ', root)

    def test_excludes_forming_and_lunch_bars_verifies_full_source_and_rejects_tampering(self):
        with tempfile.TemporaryDirectory() as root:
            packet = self.capture(root, '2026-11-26T05:31:10Z')
            self.assertTrue(packet['quality']['tradable'])
            self.assertEqual(packet['bar_end'], '2026-11-26T05:30:00+00:00')
            self.assertEqual(packet['bar']['volume'], 200)
            self.assertEqual(packet['indicators']['ma60'], 10)
            self.assertTrue(verify_receipt(packet, root))
            mutated = self.capture(root, '2026-11-26T05:31:10Z', forming_price=20)
            self.assertEqual(mutated['candles'], packet['candles'])
            self.assertEqual(mutated['indicators'], packet['indicators'])
            forged = deepcopy(packet)
            forged['indicators']['ma60'] = 11
            with self.assertRaisesRegex(ValueError, 'differs'):
                verify_receipt(forged, root)
            (Path(root) / packet['receipt']['body_file']).write_bytes(b'wrong body')
            with self.assertRaisesRegex(ValueError, 'match archive'):
                verify_receipt(packet, root)

    def test_stale_weekend_can_be_read_but_execution_quality_rejected(self):
        with tempfile.TemporaryDirectory() as root:
            packet = self.capture(root, '2026-11-28T05:31:10Z')
            self.assertFalse(packet['quality']['tradable'])
            self.assertIn('market closed', packet['quality']['reason'])
            self.assertGreater(packet['quality']['age_seconds_at_receipt'], 86400)
