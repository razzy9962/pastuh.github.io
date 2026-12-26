import os
import tempfile
import unittest

from market_migrate import migrate
from storage import Store


class MarketMigrateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.src_path = os.path.join(self.tmp.name, 'old.db')
        self.dst_path = os.path.join(self.tmp.name, 'new.db')
        self.src = Store(self.src_path)
        self.dst = Store(self.dst_path)
        self.addCleanup(self.src.close)
        self.addCleanup(self.dst.close)
        self.src._save_market_cache_local('candles:SBER:1H', '[{"c":1}]', 1700000000, 160)
        self.src._save_market_cache_local('candles:GAZP:1H', '[{"c":2}]', 1700000000, 160)

    def test_copies_all_market_rows_and_is_idempotent(self):
        reports = migrate(self.src_path, self.dst_path)
        by_table = {r['table']: r for r in reports}
        self.assertEqual(set(by_table), {'terminal_market_cache'})
        self.assertEqual(by_table['terminal_market_cache']['src_rows'], 2)
        self.assertEqual(self.dst.one('SELECT COUNT(*) AS c FROM terminal_market_cache')['c'], 2)
        self.assertEqual(self.dst.load_market_cache('candles:SBER:1H', max_age_sec=0)[0], [{'c': 1}])
        migrate(self.src_path, self.dst_path)  # second run adds nothing
        self.assertEqual(self.dst.one('SELECT COUNT(*) AS c FROM terminal_market_cache')['c'], 2)

    def test_dry_run_copies_nothing(self):
        reports = migrate(self.src_path, self.dst_path, dry_run=True)
        self.assertEqual({r['table']: r['copied'] for r in reports}, {'terminal_market_cache': 0})
        self.assertEqual(self.dst.one('SELECT COUNT(*) AS c FROM terminal_market_cache')['c'], 0)


if __name__ == '__main__':
    unittest.main()
