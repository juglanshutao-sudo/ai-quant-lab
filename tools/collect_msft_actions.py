"""Create a bounded MSFT review package from issuer, dividend and bar inventories."""
import argparse
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import html
import json
from hashlib import sha256
from pathlib import Path
import re
import sys
import tempfile
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from quant_lab.cloud_actions import load_coverage
from tools.review_cloud_actions import fetch

FAQ = "https://www.microsoft.com/en-us/investor/faq"
DIVIDENDS = "https://api.nasdaq.com/api/quote/MSFT/dividends?assetclass=stocks"
NY = ZoneInfo("America/New_York")


def nasdaq_date(value):
    return datetime.strptime(value, "%m/%d/%Y").date()


def collect(start, end, folder):
    today = datetime.now(NY).date()
    if start > end or (end - start).days > 31 or not today - timedelta(days=100) <= end <= today:
        raise ValueError("Expected a completed/current observation interval of 1–32 days within the past 100 days")
    if folder.exists():
        raise ValueError("An action snapshot already exists here; inspect it or select a new output path")
    folder.parent.mkdir(parents=True, exist_ok=True)
    # A network interruption must not publish a partial bundle or prevent a retry.
    with tempfile.TemporaryDirectory(prefix=".msft-review-", dir=folder.parent) as temp:
        stage = Path(temp) / "review"
        result = _snapshot(start, end, stage)
        stage.rename(folder)
    result["manifest"] = str(folder / "MSFT.json")
    return result


def _snapshot(start, end, folder):
    # Pad the requested period to check that the series actually brackets the interval.
    period1 = datetime.combine(start - timedelta(days=10), datetime.min.time(), NY)
    period2 = datetime.combine(end + timedelta(days=1), datetime.min.time(), NY)
    chart = "https://query1.finance.yahoo.com/v8/finance/chart/MSFT?" + urlencode({
        "period1": int(period1.timestamp()), "period2": int(period2.timestamp()), "interval": "1d", "events": "div,splits"})
    folder.mkdir(parents=True, exist_ok=False)
    proofs = []
    for name, url in (("split-faq.html", FAQ), ("dividends.json", DIVIDENDS), ("market-events.json", chart)):
        proof = fetch(url, folder / name)
        proofs.append({"file": name, "url": url, "sha256": proof["sha256"]})
    faq = (folder / "split-faq.html").read_text(encoding="utf-8")
    nasdaq = json.loads((folder / "dividends.json").read_bytes())
    market = json.loads((folder / "market-events.json").read_bytes())
    events = crosscheck(start, end, faq, nasdaq, market)
    reviewed = datetime.now(timezone.utc).isoformat()
    manifest = {"schema": 1, "mode": "live", "symbol": "MSFT", "currency": "USD",
                "start": start.isoformat(), "end": end.isoformat(), "reviewed_at": reviewed,
                "reviewer": "collect_msft_actions: Nasdaq cash inventory, issuer split FAQ and Yahoo market-events cross-check",
                "sources": proofs, "events": events}
    path = folder / "MSFT.json"
    data = (json.dumps(manifest, indent=2) + "\n").encode()
    path.write_bytes(data)
    pin = sha256(data).hexdigest()
    load_coverage(path, pin, "live")
    (folder / "MSFT.sha256").write_bytes((pin + "\n").encode())
    return {"manifest": str(path), "sha256": pin, "symbol": "MSFT", "start": str(start), "end": str(end),
            "events": events, "reviewed_at": reviewed, "sources": proofs}


def crosscheck(start, end, faq, nasdaq, market):
    plain = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", faq)).lower().split())
    if not re.search(r"most recent split was a 2.for.1 common stock split announced on january 16, 2003", plain):
        raise ValueError("Microsoft's most recent split changed or the issuer evidence format changed; review required")
    if nasdaq["status"]["rCode"] != 200 or nasdaq["data"].get("symbol", "MSFT") != "MSFT":
        raise ValueError("Nasdaq dividend inventory unavailable")
    rows = nasdaq["data"]["dividends"]["rows"]
    dated = [(nasdaq_date(r["exOrEffDate"]), r) for r in rows]
    if not dated or min(d for d, r in dated) > start or max(d for d, r in dated) < end - timedelta(days=110):
        raise ValueError("Nasdaq history missing or stale")
    events = []
    dividends = {}
    for ex, row in dated:
        if start <= ex <= end:
            if str(row["type"]).strip().lower() != "cash" or row.get("currency") != "USD" or ex in dividends:
                raise ValueError("Ambiguous or unsupported Nasdaq distribution")
            amount = Decimal(str(row["amount"]).removeprefix("$"))
            dividends[ex] = amount
            events.append({"kind": "dividend", "ex_date": str(ex), "source": "dividends.json",
                           "announced_on": str(nasdaq_date(row["declarationDate"])),
                           "pay_date": str(nasdaq_date(row["paymentDate"])), "gross_per_old_share": str(amount)})
    result = market["chart"]["result"][0]
    meta = result["meta"]
    if market["chart"]["error"] is not None or (meta["symbol"], meta["currency"], meta["dataGranularity"]) != ("MSFT", "USD", "1d"):
        raise ValueError("Unexpected chart identity or frequency")
    stamps = result["timestamp"]
    closes = result["indicators"]["quote"][0]["close"]
    dates = [datetime.fromtimestamp(t, NY).date() for t, c in zip(stamps, closes, strict=True) if c is not None]
    if not dates or min(dates) >= start or max(dates) < end:
        raise ValueError("No independent chart coverage through this session")
    parsed = result.get("events", {})
    if set(parsed) - {"dividends", "splits"}:
        raise ValueError("Unsupported chart events")
    chart_div = {}
    for kind, records in parsed.items():
        for record in records.values():
            ex = datetime.fromtimestamp(record["date"], NY).date()
            if start <= ex <= end:
                if kind == "splits" or ex in chart_div:
                    raise ValueError("Unexpected split or duplicate dividend; review issuer evidence")
                chart_div[ex] = Decimal(str(record["amount"]))
    if dividends != chart_div:
        raise ValueError("Corporate action sources disagree")
    return sorted(events, key=lambda e: e["ex_date"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(collect(args.start, args.end, args.out), indent=2))
