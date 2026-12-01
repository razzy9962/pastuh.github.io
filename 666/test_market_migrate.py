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
        self.src._save_cvd_bars_local(
            [('MOEX:SBER', 3600, 1700000000 + i * 3600, 10.0 + i, 5.0, 9.0, -1.0) for i in range(5)], 1700000100)
        self.src._save_market_cache_local('candles:SBER:1H', '[{"c":1}]', 1700000000, 160)

    def test_copies_all_market_rows_and_is_idempotent(self):
        reports = migrate(self.src_path, self.dst_path)
        by_table = {r['table']: r for r in reports}
        self.assertEqual(by_table['terminal_cvd_bars']['src_rows'], 5)
        self.assertEqual(by_table['terminal_market_cache']['src_rows'], 1)
        self.assertEqual(self.dst.one('SELECT COUNT(*) AS c FROM terminal_cvd_bars')['c'], 5)
        bars = self.dst.load_cvd_bars('MOEX:SBER', 3600, 1699999000, 1800000000)
        self.assertEqual(len(bars), 5)
        self.assertEqual(self.dst.load_market_cache('candles:SBER:1H', max_age_sec=0)[0], [{'c': 1}])
        migrate(self.src_path, self.dst_path)  # second run adds nothing
        self.assertEqual(self.dst.one('SELECT COUNT(*) AS c FROM terminal_cvd_bars')['c'], 5)

    def test_dry_run_copies_nothing(self):
        reports = migrate(self.src_path, self.dst_path, dry_run=True)
        self.assertEqual({r['table']: r['copied'] for r in reports}, {'terminal_cvd_bars': 0, 'terminal_market_cache': 0})
        self.assertEqual(self.dst.one('SELECT COUNT(*) AS c FROM terminal_cvd_bars')['c'], 0)


if __name__ == '__main__':
    unittest.main()
