#!/usr/bin/env python3
"""Verify research-only seed data (schema equitylens-research-v4) against the Git-tracked research lock.

The research lock pins research data that is NOT imported into the dev database
(`release-lock.json` keeps pinning the importable dev bundle). Size and SHA-256
are always checked. Then the content contract the research adapters rely on:
adjusted OHLC share one factor per row, suspended sessions carry explicit nulls,
and no volume-0 filler rows are present.

Two asset formats are supported:
- `json.gz`: a v4 research file with top-level `schema`, `as_of`, `research_only`, `records`.
- `parquet` (lock `format: parquet`): a price table holding more tickers; only the
  lock's `tickers` are checked, and their row count must equal the lock's `rows`.
  Reading parquet needs pyarrow. Without it the checksum is still verified and the
  content checks are skipped with a notice.
"""
import argparse
import gzip
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_LOCK = ROOT / 'data/seed/research-lock.json'
PRICE_KEYS = ('open', 'high', 'low', 'close')
NULL_STATUSES = ('suspended', 'no_quote')


def check_records(records):
    if not records:
        raise ValueError('Research seed has no records')
    for row in records:
        raw = [row.get('raw_' + k) for k in PRICE_KEYS]
        adj = [row.get('adj_' + k) for k in PRICE_KEYS]
        if row['status'] in NULL_STATUSES:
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


def check_content(data, lock):
    if data.get('schema') != lock['schema']:
        raise ValueError(f"Unexpected schema {data.get('schema')!r}")
    if data.get('research_only') is not True:
        raise ValueError('Research seed must be marked research_only')
    if data.get('as_of') != lock['asOf']:
        raise ValueError('as_of does not match the lock')
    return check_records(data.get('records') or [])


def read_parquet_rows(path, tickers):
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.parquet as pq
    columns = ['ticker', 'date', 'status', 'volume'] + [p + k for p in ('raw_', 'adj_') for k in PRICE_KEYS]
    table = pq.read_table(path, columns=columns)
    table = table.filter(pc.is_in(table['ticker'], value_set=pa.array(tickers)))
    rows = table.to_pylist()
    for row in rows:
        row['date'] = row['date'].isoformat()
    return rows


def check_parquet(path, lock):
    tickers = sorted(lock['tickers'])
    rows = read_parquet_rows(path, tickers)
    found = sorted({r['ticker'] for r in rows})
    if found != tickers:
        raise ValueError(f'Missing tickers: {sorted(set(tickers) - set(found))}')
    if len(rows) != lock['rows']:
        raise ValueError(f"Row count {len(rows)} does not match the lock ({lock['rows']})")
    if max(r['date'] for r in rows) != lock['asOf']:
        raise ValueError('Last date does not match asOf in the lock')
    return check_records(rows)


def verify(directory, lock):
    if lock.get('schema') != 'equitylens-research-v4':
        raise ValueError('Not a research lock')
    total = 0
    for name, expected in lock['assets'].items():
        path = Path(directory) / name
        data = path.read_bytes()
        if len(data) != expected['bytes'] or hashlib.sha256(data).hexdigest() != expected['sha256']:
            raise ValueError(f'Checksum mismatch: {name}')
        if lock.get('format') == 'parquet':
            try:
                import pyarrow  # noqa: F401
            except ImportError:
                print(f'pyarrow not installed: {name} checksum verified, content checks skipped', file=sys.stderr)
                return None
            total += check_parquet(path, lock)
        else:
            total += check_content(json.loads(gzip.decompress(data)), lock)
    return total


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--lock', default=str(DEFAULT_LOCK))
    parser.add_argument('--directory', required=True)
    args = parser.parse_args()
    lock = json.loads(Path(args.lock).read_text())
    rows = verify(args.directory, lock)
    print(f"Verified {lock['tag']} ({'checksum only' if rows is None else f'{rows} rows'})")
