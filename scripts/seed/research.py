#!/usr/bin/env python3
"""Verify a research-only seed file (schema equitylens-research-v4) against the Git-tracked research lock.

The research lock pins research data that is NOT imported into the dev database
(`release-lock.json` keeps pinning the importable dev bundle). Checks size and
SHA-256 first, then the content contract the research adapters rely on:
adjusted OHLC share one factor per row, suspended sessions carry explicit nulls,
and no volume-0 filler rows are present.
"""
import argparse
import gzip
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_LOCK = ROOT / 'data/seed/research-lock.json'
PRICE_KEYS = ('open', 'high', 'low', 'close')


def check_content(data, lock):
    if data.get('schema') != lock['schema']:
        raise ValueError(f"Unexpected schema {data.get('schema')!r}")
    if data.get('research_only') is not True:
        raise ValueError('Research seed must be marked research_only')
    if data.get('as_of') != lock['asOf']:
        raise ValueError('as_of does not match the lock')
    records = data.get('records') or []
    if not records:
        raise ValueError('Research seed has no records')
    for row in records:
        raw = [row.get('raw_' + k) for k in PRICE_KEYS]
        adj = [row.get('adj_' + k) for k in PRICE_KEYS]
        if row['status'] == 'suspended':
            if any(v is not None for v in raw + adj):
                raise ValueError(f"Suspended row carries prices: {row['ticker']} {row['date']}")
            continue
        if row['status'] != 'observed' or None in raw or None in adj:
            raise ValueError(f"Incomplete observed row: {row['ticker']} {row['date']}")
        o, h, l, c = adj
        if min(adj) <= 0 or l > min(o, c) * (1 + 1e-9) or h < max(o, c) * (1 - 1e-9):
            raise ValueError(f"Invalid adjusted OHLC: {row['ticker']} {row['date']}")
        factor = c / raw[3]
        if any(abs(a / r / factor - 1) > 1e-9 for a, r in zip(adj, raw)):
            raise ValueError(f"OHLC adjusted with different factors: {row['ticker']} {row['date']}")
        if row.get('volume') == 0 and len(set(raw)) == 1:
            raise ValueError(f"Volume-0 filler row: {row['ticker']} {row['date']}")
    return len(records)


def verify(directory, lock):
    if lock.get('schema') != 'equitylens-research-v4':
        raise ValueError('Not a research lock')
    total = 0
    for name, expected in lock['assets'].items():
        data = (Path(directory) / name).read_bytes()
        if len(data) != expected['bytes'] or hashlib.sha256(data).hexdigest() != expected['sha256']:
            raise ValueError(f'Checksum mismatch: {name}')
        total += check_content(json.loads(gzip.decompress(data)), lock)
    return total


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--lock', default=str(DEFAULT_LOCK))
    parser.add_argument('--directory', required=True)
    args = parser.parse_args()
    lock = json.loads(Path(args.lock).read_text())
    rows = verify(args.directory, lock)
    print(f"Verified {lock['tag']} ({rows} rows)")
