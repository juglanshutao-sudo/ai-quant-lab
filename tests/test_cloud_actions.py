import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from quant_lab.cloud_actions import apply_actions, load_coverage


ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "examples/cloud_actions/demo"


class CloudActionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        for f in DEMO.iterdir():
            shutil.copyfile(f, self.folder / f.name)
        self.path = self.folder / "MSFT.json"
        self.pin = (self.folder / "MSFT.sha256").read_text().strip()
        self.obj = json.loads(self.path.read_bytes())
        self.coverage = load_coverage(self.path, self.pin, "fixture")

    def replace_manifest(self, mode="fixture"):
        raw = json.dumps(self.obj, ensure_ascii=False).encode()
        self.path.write_bytes(raw)
        return load_coverage(self.path, hashlib.sha256(raw).hexdigest(), mode)

    def test_split_dividend_same_day_paid_after_sale(self):
        qty, claims, credit, logs = apply_actions(
            "2024-05-20", "2024-05-21", "MSFT", 10, [], self.coverage, "2024-05-21T14:00:00Z")
        self.assertEqual((qty, credit, claims[0]["amount"]), (20, 0, 10))
        # Prior-day close of 100, with the theoretical new raw price of 49.50.
        self.assertEqual(qty * 49.50 + claims[0]["amount"], 10 * 100)
        self.assertEqual({row["kind"] for row in logs}, {"split", "dividend_entitlement"})
        repeated = apply_actions("2024-05-21", "2024-05-21", "MSFT", qty, claims, self.coverage, "2024-05-21T15:00:00Z")
        self.assertEqual(repeated, (20, claims, 0, []))
        qty, claims, credit, logs = apply_actions(
            "2024-05-21", "2024-05-22", "MSFT", 0, claims, None, "2024-05-22T14:00:00Z")
        self.assertEqual((qty, claims, credit, logs[0]["kind"]), (0, [], 10, "dividend_payment"))
        self.assertEqual(apply_actions("2024-05-22", "2024-05-23", "MSFT", 0, [], None,
                                      "2024-05-23T14:00:00Z"), (0, [], 0, []))

    def test_cn_cash_record_prior_close_ex_and_pay_same_day(self):
        # Synthetic same-day ex-date and payment, with cash in CNY per old share.
        self.obj.update(symbol="000001.SZ", currency="CNY", start="2024-06-13", end="2024-06-14",
                        reviewed_at="2024-06-13T10:00:00Z", events=[
                            {"kind": "dividend", "ex_date": "2024-06-14", "announced_on": "2024-06-10",
                             "pay_date": "2024-06-14", "gross_per_old_share": "0.625",
                             "source": "synthetic-inventory.json"}])
        coverage = self.replace_manifest()
        at = "2024-06-14T02:00:00Z"
        self.assertEqual(apply_actions("2024-06-13", "2024-06-14", "000001.SZ", 800, [],
                                       coverage, at)[:3], (800, [], 500.00))
        self.assertEqual(apply_actions("2024-06-13", "2024-06-14", "000001.SZ", 0, [],
                                       coverage, at), (0, [], 0, []))

    def test_fails_closed_for_wrong_or_missing_evidence_or_fractional_shares(self):
        at = "2024-05-21T14:00:00Z"
        for earlier, symbol, proof, now in (
            ("2024-05-20", "MSFT", None, at),
            ("2024-05-18", "MSFT", self.coverage, at),
            ("2024-05-20", "AAPL", self.coverage, at),
            ("2024-05-20", "MSFT", self.coverage, "2024-05-19T00:00:00Z"),
        ):
            with self.subTest(symbol=symbol, prior=earlier, now=now), self.assertRaises(ValueError):
                apply_actions(earlier, "2024-05-21", symbol, 3, [], proof, now)
        self.obj["events"][0]["denominator"] = 5
        frac = self.replace_manifest()
        with self.assertRaisesRegex(ValueError, "Fractional"):
            apply_actions("2024-05-20", "2024-05-21", "MSFT", 3, [], frac, at)

    def test_rejects_deleted_forged_unsupported_or_altered_actions(self):
        self.obj["events"].pop()
        self.replace_manifest()
        with self.assertRaisesRegex(ValueError, "digest"):
            load_coverage(self.path, self.pin, "fixture")
        self.obj["events"][0]["kind"] = "rights_issue"
        with self.assertRaisesRegex(ValueError, "Unsupported"):
            self.replace_manifest()
        self.obj["events"] = []
        (self.folder / "synthetic-inventory.json").write_bytes(b"modified")
        with self.assertRaisesRegex(ValueError, "digest"):
            self.replace_manifest()

    def test_live_no_action_review_cannot_cover_future_or_unpublished_dates(self):
        with self.assertRaisesRegex(ValueError, "mode"):
            load_coverage(self.path, self.pin, "live")
        self.obj.update(mode="live", reviewed_at="2024-05-21T14:01:00Z", events=[])
        with self.assertRaisesRegex(ValueError, "coverage interval"):
            self.replace_manifest("live")
        self.obj["end"] = "2024-05-21"
        coverage = self.replace_manifest("live")
        with self.assertRaisesRegex(ValueError, "coverage required"):
            apply_actions("2024-05-20", "2024-05-21", "MSFT", 2, [], coverage, "2024-05-21T14:00:00Z")
        self.assertEqual(apply_actions("2024-05-20", "2024-05-21", "MSFT", 2, [], coverage,
                                       "2024-05-21T14:02:00Z"), (2, [], 0, []))

    def test_resume_over_gap_applies_multiple_splits_and_old_share_entitlements_in_order(self):
        # Second date quantities include the earlier split.
        self.obj["events"].append({**self.obj["events"][1], "ex_date": "2024-05-22",
                                   "pay_date": "2024-05-23", "gross_per_old_share": "0.5"})
        coverage = self.replace_manifest()
        qty, claims, credit, logs = apply_actions(
            "2024-05-20", "2024-05-24", "MSFT", 10, [], coverage, "2024-05-24T14:00:00Z")
        self.assertEqual((qty, claims, credit), (20, [], 20))
        self.assertEqual(sum(out["kind"] == "dividend_payment" for out in logs), 2)


if __name__ == "__main__":
    unittest.main()
