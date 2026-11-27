from copy import deepcopy
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from tools.collect_msft_actions import NY, collect, crosscheck


class ProviderChecks(unittest.TestCase):
    def setUp(self):
        self.day = date.fromisoformat("2026-11-19")
        self.faq = "The most recent split was a 2-for-1 common stock split announced on January 16, 2003."
        record = {"exOrEffDate": "11/19/2026", "declarationDate": "09/15/2026", "paymentDate": "12/10/2026",
                  "type": "Cash", "currency": "USD", "amount": "$0.98"}
        self.nasdaq = {"status": {"rCode": 200}, "data": {"dividends": {"rows": [
            record, {**record, "exOrEffDate": "08/20/2026"}]}}}
        self.timestamps = [int(datetime(2026, 11, d, 9, 30, tzinfo=ZoneInfo("America/New_York")).timestamp())
                           for d in (18, 19, 20)]
        self.result = {"meta": {"symbol": "MSFT", "currency": "USD", "dataGranularity": "1d"},
                       "timestamp": self.timestamps, "indicators": {"quote": [{"close": [350, 349, 351]}]},
                       "events": {"dividends": {"example": {"date": self.timestamps[1], "amount": 0.98}}}}

    def evaluate(self, start=None, end=None, faq=None):
        return crosscheck(start or self.day, end or self.day, faq or self.faq, self.nasdaq,
                          {"chart": {"result": [self.result], "error": None}})

    def test_ex_date_and_no_event_interval(self):
        events = self.evaluate()
        self.assertEqual([(e["ex_date"], e["gross_per_old_share"], e["pay_date"]) for e in events],
                         [("2026-11-19", "0.98", "2026-12-10")])
        day = date(2026, 11, 20)
        self.assertEqual(self.evaluate(day, day), [])

    def test_disagreement_and_stale_chart_block(self):
        original = deepcopy(self.result)
        self.result["events"] = {}
        with self.assertRaisesRegex(ValueError, "disagree"):
            self.evaluate()
        self.result = original
        with self.assertRaisesRegex(ValueError, "chart coverage"):
            self.evaluate(end=date(2026, 11, 21))

    def test_new_split_or_ambiguous_cash_blocks(self):
        with self.assertRaisesRegex(ValueError, "split changed"):
            self.evaluate(faq="A 2026 split was announced")
        self.result["events"]["splits"] = {"split": {"date": self.timestamps[1]}}
        with self.assertRaisesRegex(ValueError, "Unexpected split"):
            self.evaluate()
        self.nasdaq["data"]["dividends"]["rows"][0]["currency"] = "CAD"
        with self.assertRaisesRegex(ValueError, "distribution"):
            self.evaluate()

    def test_interrupted_collection_leaves_destination_free_to_retry(self):
        def fail_after_first_download(start, end, stage):
            stage.mkdir()
            (stage / "partial").write_bytes(b"partial download")
            raise TimeoutError("offline")

        with TemporaryDirectory() as temp, patch("tools.collect_msft_actions._snapshot", fail_after_first_download):
            today = datetime.now(NY).date()
            target = Path(temp) / "review"
            for _ in range(2):
                with self.assertRaises(TimeoutError):
                    collect(today, today, target)
                self.assertFalse(target.exists())
