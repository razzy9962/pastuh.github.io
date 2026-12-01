"""Sticky placement of market data across several Neon databases.

Scenarios:
- data written by the old crc32 routing is still readable after the code changes;
- adding a database never moves existing symbols;
- a single database never touches the locator table;
- a failed shard write falls back to primary and both places stay readable;
- an unknown key does not re-probe every node on every read.
"""
import os
import tempfile
import unittest

from market_nodes import pick_new_node
from storage import Store

BAR = (3600, 1700000000, 120.0, 80.0, 50.0, -10.0)


def _bar(sym, ts=1700000000, bv=120.0):
    return (sym, 3600, ts, bv, 80.0, 50.0, -10.0)


class PickNodeTests(unittest.TestCase):
    def test_least_loaded_wins_and_ties_go_to_earlier_candidate(self):
        self.assertEqual(pick_new_node({'main': 3, 'a': 1, 'b': 1}, ['main', 'a', 'b']), 'a')
        self.assertEqual(pick_new_node({}, ['main', 'a']), 'main')
        with self.assertRaises(ValueError):
            pick_new_node({}, [])


class StickyPlacementTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.main = Store(os.path.join(self.tmp.name, 'main.db'))
        self.addCleanup(self.main.close)
        self.shards = []

    def add_shard(self, name):
        st = Store(os.path.join(self.tmp.name, f'{name}.db'))
        self.addCleanup(st.close)
        self.main.attach_secondary_market_store(st, node_label=f'DATABASE_URL_{len(self.shards) + 2}')
        self.shards.append(st)
        return st

    def rows(self, store, sym):
        return store.all('SELECT ts FROM terminal_cvd_bars WHERE symbol=? ORDER BY ts', sym)

    def test_legacy_crc_layout_stays_readable_and_writes_follow_data(self):
        # Two DBs, old layout: a symbol sits on whichever DB the old h&1 rule chose.
        shard = self.add_shard('s2')
        shard._save_cvd_bars_local([_bar('MOEX:AAA', bv=111.0)], 1700000100)
        self.main._save_cvd_bars_local([_bar('MOEX:BBB', bv=222.0)], 1700000100)

        merged = self.main.load_cvd_bars('MOEX:AAA', 3600, 1699999000, 1700005000)
        self.assertEqual(merged[1700000000]['bv'], 111.0)

        self.main.save_cvd_bars_batch([_bar('MOEX:AAA', ts=1700003600), _bar('MOEX:BBB', ts=1700003600)], at=1700003700)
        self.assertEqual([r['ts'] for r in self.rows(shard, 'MOEX:AAA')], [1700000000, 1700003600])
        self.assertEqual([r['ts'] for r in self.rows(self.main, 'MOEX:BBB')], [1700000000, 1700003600])
        self.assertEqual(self.rows(shard, 'MOEX:BBB'), [])

    def _where(self, sym, stores):
        hits = [i for i, st in enumerate(stores) if self.rows(st, sym)]
        self.assertEqual(len(hits), 1, sym)
        return hits[0]

    def test_adding_a_database_does_not_move_existing_symbols(self):
        shard2 = self.add_shard('s2')
        syms = [f'MOEX:S{i:02d}' for i in range(12)]
        self.main.save_cvd_bars_batch([_bar(s) for s in syms], at=1700000100)
        where = {s: self._where(s, [self.main, shard2]) for s in syms}

        shard3 = self.add_shard('s3')
        self.main.save_cvd_bars_batch([_bar(s, ts=1700003600) for s in syms], at=1700003700)
        for s in syms:
            self.assertEqual(self._where(s, [self.main, shard2, shard3]), where[s], s)
            self.assertEqual(sorted(self.main.load_cvd_bars(s, 3600, 1699999000, 1700005000)),
                             [1700000000, 1700003600])

    def test_new_symbols_spread_to_least_loaded_database(self):
        shard2 = self.add_shard('s2')
        self.main.save_cvd_bars_batch([_bar('MOEX:N1'), _bar('MOEX:N2')], at=1700000100)
        self.main.save_cvd_bars_batch([_bar('MOEX:N3')], at=1700000100)
        # N1 -> main (tie, first candidate); N2 -> shard2 (main already has one); N3 -> main (1 vs 1, tie)
        self.assertEqual(len(self.rows(self.main, 'MOEX:N1')), 1)
        self.assertEqual(len(self.rows(shard2, 'MOEX:N2')), 1)
        self.assertEqual(len(self.rows(self.main, 'MOEX:N3')), 1)

    def test_single_database_never_uses_locator(self):
        self.main.save_cvd_bars_batch([_bar('MOEX:ONE')], at=1700000100)
        self.main.save_market_cache('k', [1], at=1700000100)
        self.assertEqual(self.main.all('SELECT * FROM terminal_market_locator'), [])
        self.assertEqual(len(self.rows(self.main, 'MOEX:ONE')), 1)

    def test_failed_shard_write_falls_back_to_primary_and_stays_readable(self):
        shard2 = self.add_shard('s2')
        self.main.save_cvd_bars_batch([_bar('MOEX:X1')], at=1700000100)  # pinned to main (first new key)
        self.main.save_cvd_bars_batch([_bar('MOEX:X2')], at=1700000100)  # pinned to shard2
        self.assertEqual(len(self.rows(shard2, 'MOEX:X2')), 1)

        real = shard2._save_cvd_bars_local

        def boom(*a, **kw):
            raise RuntimeError('neon down')

        shard2._save_cvd_bars_local = boom
        try:
            self.main.save_cvd_bars_batch([_bar('MOEX:X2', ts=1700003600)], at=1700003700)
        finally:
            shard2._save_cvd_bars_local = real
        self.assertEqual([r['ts'] for r in self.rows(self.main, 'MOEX:X2')], [1700003600])
        merged = self.main.load_cvd_bars('MOEX:X2', 3600, 1699999000, 1700005000)
        self.assertEqual(sorted(merged), [1700000000, 1700003600])

    def test_unknown_key_read_is_negatively_cached(self):
        self.add_shard('s2')
        calls = {'n': 0}
        original = Store._discover_locations

        def counting(store, ns, key):
            calls['n'] += 1
            return original(store, ns, key)

        Store._discover_locations = counting
        try:
            self.assertEqual(self.main.load_cvd_bars('MOEX:NONE', 3600, 1699999000, 1700005000), {})
            self.assertEqual(self.main.load_cvd_bars('MOEX:NONE', 3600, 1699999000, 1700005000), {})
        finally:
            Store._discover_locations = original
        self.assertEqual(calls['n'], 1)


if __name__ == '__main__':
    unittest.main()
