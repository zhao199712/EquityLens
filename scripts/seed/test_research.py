import copy
import gzip
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock
import research

try:
    import pyarrow as pa
    import pyarrow.parquet as pq
except ImportError:
    pa = None

NAME = 'equitylens-seed-v4-20261211.json.gz'


def row(date, factor=0.5, status='observed', **override):
    raw = dict(raw_open=100.0, raw_high=104.0, raw_low=98.0, raw_close=102.0)
    r = dict(ticker='2330', date=date, status=status, volume=1000, **raw)
    r.update({'adj_' + k[4:]: v * factor for k, v in raw.items()})
    if status == 'suspended':
        r.update({k: None for k in list(r) if k.startswith(('raw_', 'adj_'))}, volume=None)
    r.update(override)
    return r


def fixture():
    return dict(schema='equitylens-research-v4', as_of='2026-12-11', research_only=True,
                records=[row('2026-12-10'), row('2026-12-11', status='suspended')])


class ResearchLockTests(unittest.TestCase):
    def lock_for(self, data):
        blob = gzip.compress(json.dumps(data).encode())
        directory = tempfile.mkdtemp()
        (Path(directory) / NAME).write_bytes(blob)
        lock = dict(formatVersion=1, repository='zhao199712/EquityLens-SeedData', tag='seed-v4-20261211',
                    asOf='2026-12-11', schema='equitylens-research-v4',
                    assets={NAME: dict(bytes=len(blob), sha256=hashlib.sha256(blob).hexdigest())})
        return directory, lock

    def test_valid_file_passes(self):
        self.assertEqual(research.verify(*self.lock_for(fixture())), 2)

    def test_checksum_mismatch_rejected(self):
        directory, lock = self.lock_for(fixture())
        lock['assets'][NAME]['sha256'] = '0' * 64
        with self.assertRaisesRegex(ValueError, 'Checksum'):
            research.verify(directory, lock)

    def test_mixed_adjustment_rejected(self):
        data = fixture(); data['records'][0]['adj_open'] = 50.5
        with self.assertRaisesRegex(ValueError, 'different factors'):
            research.verify(*self.lock_for(data))

    def test_suspended_row_with_price_rejected(self):
        data = fixture(); data['records'][1]['raw_close'] = 50.0
        with self.assertRaisesRegex(ValueError, 'Suspended'):
            research.verify(*self.lock_for(data))

    def test_filler_row_rejected(self):
        data = fixture()
        data['records'][0] = row('2026-12-10', raw_open=102.0, raw_high=102.0, raw_low=102.0,
                                 adj_open=51.0, adj_high=51.0, adj_low=51.0, volume=0)
        with self.assertRaisesRegex(ValueError, 'filler'):
            research.verify(*self.lock_for(data))

    def test_not_research_only_rejected(self):
        data = fixture(); data['research_only'] = False
        with self.assertRaisesRegex(ValueError, 'research_only'):
            research.verify(*self.lock_for(data))

    def test_dev_lock_is_not_a_research_lock(self):
        lock = json.loads((research.ROOT / 'data/seed/release-lock.json').read_text())
        with self.assertRaisesRegex(ValueError, 'Not a research lock'):
            research.verify(tempfile.mkdtemp(), lock)

    def test_committed_research_lock_shape(self):
        lock = json.loads(research.DEFAULT_LOCK.read_text())
        self.assertEqual(lock['schema'], 'equitylens-research-v4')
        self.assertEqual(lock['format'], 'parquet')
        self.assertEqual(list(lock['assets']), [PARQUET])
        self.assertRegex(lock['assets'][PARQUET]['sha256'], '^[0-9a-f]{64}$')
        self.assertEqual(len(lock['tickers']), 12)
        self.assertGreater(lock['rows'], 0)


PARQUET = 'prices.parquet'


def parquet_lock(directory, blob, tickers=('2330',), rows=2):
    return dict(formatVersion=1, repository='zhao199712/EquityLens-SeedData', tag='seed-v4-20261211',
                asOf='2026-12-11', schema='equitylens-research-v4', format='parquet',
                tickers=list(tickers), rows=rows,
                assets={PARQUET: dict(bytes=len(blob), sha256=hashlib.sha256(blob).hexdigest())})


class ParquetLockTests(unittest.TestCase):
    def write(self, records):
        directory = tempfile.mkdtemp()
        path = Path(directory) / PARQUET
        if pa is None:
            path.write_bytes(b'not parquet')
        else:
            table = pa.Table.from_pylist(records)
            table = table.set_column(table.schema.get_field_index('date'), 'date',
                                     table['date'].cast(pa.string()).cast(pa.date32()))
            pq.write_table(table, path)
        return directory, path.read_bytes()

    def records(self):
        # A ticker outside the lock (with a no_quote row) must be ignored by the filter.
        other = [row('2026-12-11', ticker='1216'), row('2026-12-10', ticker='1216', status='suspended')]
        other[1]['status'] = 'no_quote'
        return fixture()['records'] + other

    def test_checksum_only_without_pyarrow(self):
        directory, blob = self.write(self.records())
        with mock.patch.dict('sys.modules', {'pyarrow': None}):
            self.assertIsNone(research.verify(directory, parquet_lock(directory, blob)))

    def test_checksum_mismatch_rejected(self):
        directory, blob = self.write(self.records())
        lock = parquet_lock(directory, blob); lock['assets'][PARQUET]['bytes'] += 1
        with self.assertRaisesRegex(ValueError, 'Checksum'):
            research.verify(directory, lock)

    @unittest.skipIf(pa is None, 'pyarrow not installed')
    def test_valid_subset_passes(self):
        directory, blob = self.write(self.records())
        self.assertEqual(research.verify(directory, parquet_lock(directory, blob)), 2)

    @unittest.skipIf(pa is None, 'pyarrow not installed')
    def test_row_count_must_match(self):
        directory, blob = self.write(self.records())
        with self.assertRaisesRegex(ValueError, 'Row count'):
            research.verify(directory, parquet_lock(directory, blob, rows=3))

    @unittest.skipIf(pa is None, 'pyarrow not installed')
    def test_missing_ticker_rejected(self):
        directory, blob = self.write(self.records())
        with self.assertRaisesRegex(ValueError, 'Missing tickers'):
            research.verify(directory, parquet_lock(directory, blob, tickers=('2330', '2454')))

    @unittest.skipIf(pa is None, 'pyarrow not installed')
    def test_mixed_adjustment_rejected(self):
        records = self.records(); records[0]['adj_open'] = 50.5
        directory, blob = self.write(records)
        with self.assertRaisesRegex(ValueError, 'different factors'):
            research.verify(directory, parquet_lock(directory, blob))


if __name__ == '__main__':
    unittest.main()
