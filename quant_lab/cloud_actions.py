"""Reviewed, symbol-scoped corporate actions for the virtual cash account.

The caller commits the returned posting and advances its session cursor in one
transaction. Holdings passed here are the shares held before this session.
"""
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from hashlib import sha256
import json
from pathlib import Path
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo


CURRENCIES = {"000001.SZ": "CNY", "600519.SH": "CNY", "MSFT": "USD", "AAPL": "USD"}


def _date(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("Expected an ISO session date")
    return date.fromisoformat(value)


def _timestamp(value):
    stamp = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("A timezone-aware review and observation time is required")
    return stamp


def _positive(value):
    try:
        n = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("Invalid amount") from exc
    if not n.is_finite() or n <= 0:
        raise ValueError("Expected positive finite amount")
    return n


@dataclass(frozen=True)
class Event:
    kind: str
    ex_date: date
    pay_date: date | None = None
    gross_per_old_share: Decimal | None = None
    numerator: int = 1
    denominator: int = 1


@dataclass(frozen=True)
class Coverage:
    symbol: str
    start: date
    end: date
    reviewed_at: datetime
    digest: str
    events: tuple[Event, ...]


def _market_date(symbol, timestamp):
    zone = "Asia/Shanghai" if CURRENCIES[symbol] == "CNY" else "America/New_York"
    return timestamp.astimezone(ZoneInfo(zone)).date()


def _event(row, sources, start, end, reviewed_day):
    if not isinstance(row, dict) or row.get("source") not in sources:
        raise ValueError("Missing reviewed event source")
    kind = row.get("kind")
    base = {"kind", "ex_date", "announced_on", "source"}
    ex_day = _date(row["ex_date"])
    announced = _date(row["announced_on"])
    if not start <= ex_day <= end or announced >= ex_day or announced > reviewed_day:
        raise ValueError("Event outside coverage or announcement too late")
    if kind == "dividend" and set(row) == base | {"pay_date", "gross_per_old_share"}:
        pay = _date(row["pay_date"])
        if pay < ex_day:
            raise ValueError("Payment before entitlement")
        return Event(kind, ex_day, pay, _positive(row["gross_per_old_share"]))
    if kind == "split" and set(row) == base | {"numerator", "denominator"}:
        new, old = row["numerator"], row["denominator"]
        if type(new) is not int or type(old) is not int or min(new, old) < 1 or new == old:
            raise ValueError("Invalid new/old split ratio")
        return Event(kind, ex_day, numerator=new, denominator=old)
    raise ValueError("Unsupported corporate action or fields")


def _unique_dict(items):
    obj = dict(items)
    if len(obj) != len(items):
        raise ValueError("Duplicate key in coverage manifest")
    return obj


def load_coverage(manifest_path, trusted_sha256, mode="live"):
    """Check a separately approved manifest digest and each referenced snapshot."""
    path = Path(manifest_path).resolve()
    raw = path.read_bytes()
    digest = sha256(raw).hexdigest()
    if digest != trusted_sha256:
        raise ValueError("Coverage digest differs from the reviewed manifest")
    obj = json.loads(raw, object_pairs_hook=_unique_dict)
    if obj.get("schema") != 1 or mode not in {"fixture", "live"} or obj.get("mode") != mode:
        raise ValueError("Wrong corporate-action schema or experiment mode")
    symbol = obj["symbol"]
    if symbol not in CURRENCIES or obj["currency"] != CURRENCIES[symbol]:
        raise ValueError("Unsupported symbol/currency")
    start, end = _date(obj["start"]), _date(obj["end"])
    stamp = _timestamp(obj["reviewed_at"])
    reviewed_day = _market_date(symbol, stamp)
    if start > end or (mode == "live" and end > reviewed_day):
        raise ValueError("Unreviewable coverage interval")
    if not isinstance(obj.get("reviewer"), str) or not obj["reviewer"].strip():
        raise ValueError("Missing coverage reviewer")
    sources = set()
    for src in obj["sources"]:
        name = src["file"]
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name) or name in sources:
            raise ValueError("Invalid or duplicate source filename")
        url = urlsplit(src["url"])
        if url.scheme != "https" or not url.hostname or url.username or url.password:
            raise ValueError("Expected HTTPS evidence source")
        evidence = (path.parent / name).resolve()
        if evidence.parent != path.parent:
            raise ValueError("Evidence outside coverage directory")
        data = evidence.read_bytes()
        if not data or sha256(data).hexdigest() != src["sha256"]:
            raise ValueError("Corporate-action source digest mismatch")
        sources.add(name)
    if not sources or not isinstance(obj["events"], list):
        raise ValueError("Missing interval inventory or event list")
    events = tuple(_event(row, sources, start, end, reviewed_day) for row in obj["events"])
    if len({(e.ex_date, e.kind) for e in events}) != len(events):
        raise ValueError("Duplicate/ambiguous event on the same ex-date")
    return Coverage(symbol, start, end, stamp, digest, events)


def apply_actions(previous_day, session_day, symbol, shares, receivables, coverage, asof):
    """Apply all ex-dates crossed; release gross cash on the first observed pay session.

    Cash is rounded to cents per event. All values returned are new. A missed
    session cannot have changed a holding unless a trade was actually recorded.
    """
    day = _date(session_day)
    if symbol not in CURRENCIES or type(shares) is not int or shares < 0:
        raise ValueError("Invalid paper position")
    observed = _timestamp(asof)
    if day > _market_date(symbol, observed):
        raise ValueError("Cannot process future session")
    pending = [dict(r) for r in receivables]
    ids = set()
    for claim in pending:
        if claim["symbol"] != symbol or not claim["id"] or claim["id"] in ids:
            raise ValueError("Wrong or duplicate receivable")
        _positive(claim["amount"])
        _date(claim["pay_date"])
        ids.add(claim["id"])
    if previous_day is None:
        if shares or pending:
            raise ValueError("Opening holdings need an explicit prior session")
        return 0, [], 0.0, []
    prior = _date(previous_day)
    if prior > day:
        raise ValueError("Out-of-order session")
    if prior == day:
        return shares, pending, 0.0, []
    logs = []
    if shares:
        if (not isinstance(coverage, Coverage) or coverage.symbol != symbol
                or coverage.start > prior + timedelta(days=1) or coverage.end < day
                or coverage.reviewed_at > observed):
            raise ValueError(f"Reviewed corporate action coverage required for {symbol} through {session_day}")
        events_by_day = defaultdict(list)
        for event in coverage.events:
            if prior < event.ex_date <= day:
                events_by_day[event.ex_date].append(event)
        for ex_day, events in sorted(events_by_day.items()):
            old_shares = shares
            for event in sorted(events, key=lambda e: e.kind):
                event_id = f"{symbol}/{ex_day}/{event.kind}"
                base = {"id": event_id, "symbol": symbol, "ex_date": ex_day.isoformat(),
                        "coverage_sha256": coverage.digest}
                if event.kind == "split":
                    shares, remainder = divmod(old_shares * event.numerator, event.denominator)
                    if remainder:
                        raise ValueError("Fractional split requires cash-in-lieu evidence")
                    logs.append({**base, "kind": "split", "old_shares": old_shares, "new_shares": shares})
                else:
                    amount = (old_shares * event.gross_per_old_share).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
                    if event_id in ids:
                        raise ValueError("Duplicate dividend entitlement")
                    ids.add(event_id)
                    if amount:
                        pending.append({**base, "amount": float(amount), "pay_date": event.pay_date.isoformat()})
                    logs.append({**base, "kind": "dividend_entitlement", "old_shares": old_shares,
                                 "amount": float(amount), "pay_date": event.pay_date.isoformat()})
    retained = []
    credit = Decimal(0)
    for claim in pending:
        if _date(claim["pay_date"]) <= day:
            credit += Decimal(str(claim["amount"]))
            logs.append({**claim, "kind": "dividend_payment", "session": session_day})
        else:
            retained.append(claim)
    return shares, retained, float(credit), logs
