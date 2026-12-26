"""Sticky placement of market cache across several Neon databases.

Scenarios:
- data written by the old crc32 routing is still readable after the code changes;
- adding a database never moves existing keys;
- a single database never touches the locator table;
- a failed shard write falls back to primary and the freshest copy wins on read;
- an unknown key does not re-probe every node on every read.
"""
import json
import os
import tempfile
import unittest

from market_nodes import pick_new_node
from storage import Store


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

    def rows(self, store, key):
        return store.all('SELECT cache_key, updated_at FROM terminal_market_cache WHERE cache_key=?', key)

    def _where(self, key, stores):
        hits = [i for i, st in enumerate(stores) if self.rows(st, key)]
        self.assertEqual(len(hits), 1, key)
        return hits[0]

    def test_legacy_layout_stays_readable_and_writes_follow_data(self):
        # Old layout: a key sits on whichever DB the old routing chose (here: the shard, written directly).
        shard = self.add_shard('s2')
        shard._save_market_cache_local('candles:AAA:1H', json.dumps([{'c': 111}]), 1700000100, 160)
        self.main._save_market_cache_local('candles:BBB:1H', json.dumps([{'c': 222}]), 1700000100, 160)

        self.assertEqual(self.main.load_market_cache('candles:AAA:1H', max_age_sec=0)[0], [{'c': 111}])

        self.main.save_market_cache('candles:AAA:1H', [{'c': 333}], at=1700003700)
        self.main.save_market_cache('candles:BBB:1H', [{'c': 444}], at=1700003700)
        self.assertEqual(len(self.rows(shard, 'candles:AAA:1H')), 1)
        self.assertEqual(self.rows(shard, 'candles:BBB:1H'), [])
        self.assertEqual(self.main.load_market_cache('candles:AAA:1H', max_age_sec=0)[0], [{'c': 333}])
        self.assertEqual(self.main.load_market_cache('candles:BBB:1H', max_age_sec=0)[0], [{'c': 444}])

    def test_adding_a_database_does_not_move_existing_keys(self):
        shard2 = self.add_shard('s2')
        keys = [f'candles:S{i:02d}:1H' for i in range(12)]
        for k in keys:
            self.main.save_market_cache(k, [1], at=1700000100)
        where = {k: self._where(k, [self.main, shard2]) for k in keys}

        shard3 = self.add_shard('s3')
        for k in keys:
            self.main.save_market_cache(k, [2], at=1700003700)
        for k in keys:
            self.assertEqual(self._where(k, [self.main, shard2, shard3]), where[k], k)
            self.assertEqual(self.main.load_market_cache(k, max_age_sec=0)[0], [2])

    def test_new_keys_spread_to_least_loaded_database(self):
        shard2 = self.add_shard('s2')
        self.main.save_market_cache('candles:N1:1H', [1], at=1700000100)
        self.main.save_market_cache('candles:N2:1H', [1], at=1700000100)
        self.main.save_market_cache('candles:N3:1H', [1], at=1700000100)
        # N1 -> main (tie, first candidate); N2 -> shard2 (main already has one); N3 -> main (1 vs 1, tie)
        self.assertEqual(len(self.rows(self.main, 'candles:N1:1H')), 1)
        self.assertEqual(len(self.rows(shard2, 'candles:N2:1H')), 1)
        self.assertEqual(len(self.rows(self.main, 'candles:N3:1H')), 1)

    def test_single_database_never_uses_locator(self):
        self.main.save_market_cache('candles:ONE:1H', [1], at=1700000100)
        self.assertEqual(self.main.all('SELECT * FROM terminal_market_locator'), [])
        self.assertEqual(len(self.rows(self.main, 'candles:ONE:1H')), 1)

    def test_failed_shard_write_falls_back_to_primary_and_freshest_copy_wins(self):
        shard2 = self.add_shard('s2')
        self.main.save_market_cache('candles:X1:1H', [1], at=1700000100)  # pinned to main (first new key)
        self.main.save_market_cache('candles:X2:1H', [1], at=1700000100)  # pinned to shard2
        self.assertEqual(len(self.rows(shard2, 'candles:X2:1H')), 1)

        real = shard2._save_market_cache_local

        def boom(*a, **kw):
            raise RuntimeError('neon down')

        shard2._save_market_cache_local = boom
        try:
            self.main.save_market_cache('candles:X2:1H', [2], at=1700003700)
        finally:
            shard2._save_market_cache_local = real
        # The new value is on primary, the stale copy is still on shard2: the read must return the new one.
        self.assertEqual(len(self.rows(self.main, 'candles:X2:1H')), 1)
        self.assertEqual(self.main.load_market_cache('candles:X2:1H', max_age_sec=0)[0], [2])

    def test_unknown_key_read_is_negatively_cached(self):
        self.add_shard('s2')
        calls = {'n': 0}
        original = Store._discover_locations

        def counting(store, ns, key):
            calls['n'] += 1
            return original(store, ns, key)

        Store._discover_locations = counting
        try:
            self.assertIsNone(self.main.load_market_cache('candles:NONE:1H', max_age_sec=0))
            self.assertIsNone(self.main.load_market_cache('candles:NONE:1H', max_age_sec=0))
        finally:
            Store._discover_locations = original
        self.assertEqual(calls['n'], 1)


if __name__ == '__main__':
    unittest.main()
