"""Collect a corporate-action source and inspect a normalized review package."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import sys
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from quant_lab.cloud_actions import load_coverage


def fetch(url, output, expected=None):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Supply a public HTTPS notice/inventory URL")
    req = Request(url, headers={"User-Agent": "ai-quant-lab-source-review/1"})
    with urlopen(req, timeout=25) as resp:
        if urlsplit(resp.geturl()).scheme != "https":
            raise ValueError("Source redirected outside HTTPS")
        data = resp.read(16 * 1024 * 1024 + 1)
    if not 0 < len(data) <= 16 * 1024 * 1024:
        raise ValueError("Empty or oversized source")
    actual = sha256(data).hexdigest()
    if expected and actual != expected:
        raise ValueError("Source differs from expected archived version")
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("xb") as f:
        f.write(data)
    return {"source": url, "file": output.name, "sha256": actual, "bytes": len(data)}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    subs = p.add_subparsers(dest="command", required=True)
    collect = subs.add_parser("fetch", help="Save original source bytes for later review")
    collect.add_argument("--url", required=True)
    collect.add_argument("--out", required=True, type=Path)
    collect.add_argument("--expected-sha256")
    review = subs.add_parser("inspect", help="Verify source files and show candidate digest for operator review")
    review.add_argument("manifest", type=Path)
    review.add_argument("--mode", choices=("fixture", "live"), default="live")
    review.add_argument("--expected-sha256", help="Known reviewed digest from outside this package")
    args = p.parse_args()
    if args.command == "fetch":
        result = fetch(args.url, args.out, args.expected_sha256)
    else:
        digest = args.expected_sha256 or sha256(args.manifest.read_bytes()).hexdigest()
        coverage = load_coverage(args.manifest, digest, args.mode)
        result = {"symbol": coverage.symbol, "start": str(coverage.start), "end": str(coverage.end),
                  "event_count": len(coverage.events), "reviewed_at": coverage.reviewed_at.isoformat(),
                  "events": [vars(e) for e in coverage.events], "sha256": coverage.digest,
                  "approval": "checked against supplied pin" if args.expected_sha256 else "candidate for independent review"}
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
