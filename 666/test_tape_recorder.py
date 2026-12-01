"""Tests for the forward-only MOEX CVD recorder (tape_recorder.py + MarketHub tape cycle)."""
import os
import tempfile
import unittest
from datetime import datetime

import terminal as _term_mod
from storage import Store
from tape_recorder import (
    MSK,
    RECORD_BUCKETS,
    TRADE_COLUMNS,
    TapeRecorder,
    parse_trade_rows,
    select_top_moex_shares,
)
from terminal import MarketHub

DAY = '2026-11-25'
T0 = int(datetime(2026, 11, 25, 10, 0, 0, tzinfo=MSK).timestamp())  # 10:00 MSK, bucket-aligned
BASE_TS = 1_795_617_000  # Wednesday 2026-11-25 14:30 UTC, market open


def _trade(no, ts_offset, side, qty, date=DAY, price=100.0):
    return {'date': date, 'no': no, 'ts': T0 + ts_offset, 'side': side, 'qty': float(qty), 'price': price}


def _row(no, clock, side, qty, date=DAY, price=100.0):
    return [no, date, clock, price, qty, price * qty, side]


class SelectTopTests(unittest.TestCase):
    def test_takes_top_n_moex_shares_by_turnover(self):
        instruments = [
            {'symbol': 'MOEX:AAA', 'cat': 'moex', 'turnover': 5.0},
            {'symbol': 'MOEX:BBB', 'cat': 'moex', 'turnover': 9.0},
            {'symbol': 'MOEX:CCC', 'cat': 'moex', 'turnover': 1.0},
            {'symbol': 'MOEX:DDD', 'cat': 'moex', 'turnover': 0.0},      # no turnover -> excluded
            {'symbol': 'FORTS:RIZ6', 'cat': 'forts', 'turnover': 99.0},  # not a share
            {'symbol': 'INDEX:IMOEX', 'cat': 'moex', 'turnover': 50.0},  # not MOEX:
        ]
        self.assertEqual(select_top_moex_shares(instruments, 2), ['MOEX:BBB', 'MOEX:AAA'])
        self.assertEqual(select_top_moex_shares(instruments, 10), ['MOEX:BBB', 'MOEX:AAA', 'MOEX:CCC'])

    def test_ties_are_broken_by_symbol_and_bad_values_are_ignored(self):
        instruments = [
            {'symbol': 'MOEX:ZZZ', 'cat': 'moex', 'turnover': 3.0},
            {'symbol': 'MOEX:AAA', 'cat': 'moex', 'turnover': 3.0},
            {'symbol': 'MOEX:BAD', 'cat': 'moex', 'turnover': 'n/a'},
        ]
        self.assertEqual(select_top_moex_shares(instruments, 5), ['MOEX:AAA', 'MOEX:ZZZ'])
        self.assertEqual(select_top_moex_shares(None, 5), [])


class ParseRowsTests(unittest.TestCase):
    def test_keeps_only_valid_buy_sell_rows_in_iss_order(self):
        rows = [
            _row(3, '10:00:05', 'B', 10),
            _row(2, '10:00:04', 'X', 10),     # unknown side
            _row(1, '10:00:03', 'S', 0),      # zero quantity
            _row(0, '10:00:02', 'S', 7),
            [4, DAY, None, 100.0, 5, 500.0, 'B'],  # missing time
        ]
        parsed = parse_trade_rows(TRADE_COLUMNS.split(','), rows)
        self.assertEqual([p['no'] for p in parsed], [3, 0])
        self.assertEqual(parsed[0]['side'], 'B')
        self.assertEqual(parsed[1]['qty'], 7.0)
        self.assertEqual(parsed[0]['ts'], T0 + 5)

    def test_missing_required_columns_yield_nothing(self):
        self.assertEqual(parse_trade_rows(['TRADENO', 'PRICE'], [[1, 100.0]]), [])
        self.assertEqual(parse_trade_rows(TRADE_COLUMNS.split(','), []), [])


class RecorderAccumulationTests(unittest.TestCase):
    def test_buy_sell_volume_and_cumulative_delta_per_bucket(self):
        rec = TapeRecorder(buckets=(60,))
        # Newest first, as ISS returns it.
        newest_first = [
            _trade(3, 20, 'B', 10),
            _trade(2, 10, 'S', 40),
            _trade(1, 0, 'B', 100),
        ]
        added = rec.ingest('MOEX:SBER', newest_first)
        self.assertEqual(added, 3)
        st = rec.running[('MOEX:SBER', 60, T0)]
        self.assertEqual(st[0], 110.0)   # buy qty
        self.assertEqual(st[1], 40.0)    # sell qty
        self.assertEqual(st[2], 70.0)    # cumulative delta
        self.assertEqual(st[3], 100.0)   # max cumulative delta (dh)
        self.assertEqual(st[4], 0.0)     # min cumulative delta (dl)

    def test_overlapping_polls_do_not_double_count(self):
        rec = TapeRecorder(buckets=(60,))
        first = [_trade(n, n, 'B', 10) for n in (3, 2, 1)]          # trades 1..3
        second = [_trade(n, n, 'B', 10) for n in (5, 4, 3, 2)]      # trades 2..5, overlap 2..3
        self.assertEqual(rec.ingest('MOEX:SBER', first), 3)
        self.assertEqual(rec.ingest('MOEX:SBER', second), 2)        # only 4 and 5 are new
        self.assertEqual(rec.running[('MOEX:SBER', 60, T0)][0], 50.0)

    def test_older_trade_arriving_late_is_ignored(self):
        rec = TapeRecorder(buckets=(60,))
        rec.ingest('MOEX:SBER', [_trade(5, 5, 'B', 10)])
        self.assertEqual(rec.ingest('MOEX:SBER', [_trade(4, 4, 'S', 99)]), 0)
        self.assertEqual(rec.running[('MOEX:SBER', 60, T0)][1], 0.0)

    def test_new_trading_day_is_accepted_even_with_lower_trade_number(self):
        rec = TapeRecorder(buckets=(60,))
        rec.ingest('MOEX:SBER', [_trade(900, 0, 'B', 10, date='2026-11-25')])
        nxt = _trade(12, 0, 'S', 5, date='2026-11-26')
        self.assertEqual(rec.ingest('MOEX:SBER', [nxt]), 1)

    def test_covers_tells_paging_when_history_is_reached(self):
        rec = TapeRecorder(buckets=(60,))
        rec.ingest('MOEX:SBER', [_trade(10, 0, 'B', 1)])
        self.assertFalse(rec.covers('MOEX:SBER', _trade(11, 0, 'B', 1)))
        self.assertTrue(rec.covers('MOEX:SBER', _trade(10, 0, 'B', 1)))
        self.assertFalse(rec.covers('MOEX:OTHER', _trade(10, 0, 'B', 1)))

    def test_all_default_buckets_are_updated(self):
        rec = TapeRecorder()
        rec.ingest('MOEX:SBER', [_trade(1, 0, 'B', 10)])
        for bsec in RECORD_BUCKETS:
            self.assertIn(('MOEX:SBER', bsec, (T0 // bsec) * bsec), rec.running)


class DirtyAndPruneTests(unittest.TestCase):
    def test_take_dirty_returns_changed_buckets_and_clears(self):
        rec = TapeRecorder(buckets=(60,))
        rec.ingest('MOEX:SBER', [_trade(1, 0, 'B', 10), _trade(2, 70, 'S', 4)])
        items = rec.take_dirty()
        self.assertEqual(len(items), 2)
        self.assertEqual(sorted(i[2] for i in items), [T0, T0 + 60])
        self.assertEqual(rec.take_dirty(), [])

    def test_requeue_marks_items_for_retry(self):
        rec = TapeRecorder(buckets=(60,))
        rec.ingest('MOEX:SBER', [_trade(1, 0, 'B', 10)])
        items = rec.take_dirty()
        rec.requeue(items)
        self.assertEqual(rec.take_dirty(), items)

    def test_prune_keeps_dirty_and_recent_buckets(self):
        rec = TapeRecorder(buckets=(60,))
        rec.ingest('MOEX:OLD', [_trade(1, 0, 'B', 10)])
        rec.ingest('MOEX:NEW', [_trade(2, 0, 'B', 10)])
        rec.take_dirty()
        removed = rec.prune(now_ts=T0 + 10 * 86400)
        self.assertEqual(removed, 2)
        self.assertEqual(rec.running, {})

    def test_active_bucket_survives_prune_and_keeps_accumulating(self):
        rec = TapeRecorder(buckets=(60,))
        rec.ingest('MOEX:SBER', [_trade(1, 0, 'B', 10)])
        rec.take_dirty()
        # Newest tape time is far beyond the bucket, but the bucket is still the active one.
        rec.ingest('MOEX:SBER', [_trade(2, 5, 'B', 3)])
        self.assertEqual(rec.prune(keep_sec=60), 0)  # latest trade is in the same bucket
        rec.ingest('MOEX:SBER', [_trade(3, 10, 'S', 4)])
        self.assertEqual(rec.running[('MOEX:SBER', 60, T0)][:2], [13.0, 4.0])


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Store(os.path.join(tmp.name, 'tape.sqlite'))

    def test_monotonic_upsert_keeps_larger_cumulative_total(self):
        self.db.save_cvd_bars_batch([('MOEX:SBER', 60, T0, 100.0, 10.0, 90.0, 0.0)])
        self.db.save_cvd_bars_batch([('MOEX:SBER', 60, T0, 150.0, 20.0, 140.0, 0.0)])
        # A stale, smaller partial total must not shrink the stored bucket.
        self.db.save_cvd_bars_batch([('MOEX:SBER', 60, T0, 50.0, 5.0, 50.0, 0.0)])
        bar = self.db.load_cvd_bars('MOEX:SBER', 60, T0, T0)[T0]
        self.assertEqual((bar['bv'], bar['sv']), (150.0, 20.0))

    def test_recorded_bars_round_trip_through_store(self):
        rec = TapeRecorder(buckets=(60,))
        rec.ingest('MOEX:SBER', [_trade(2, 60, 'S', 4), _trade(1, 0, 'B', 10)])
        self.db.save_cvd_bars_batch(rec.take_dirty())
        loaded = self.db.load_cvd_bars('MOEX:SBER', 60, T0, T0 + 60)
        self.assertEqual((loaded[T0]['bv'], loaded[T0]['sv']), (10.0, 0.0))
        self.assertEqual((loaded[T0 + 60]['bv'], loaded[T0 + 60]['sv']), (0.0, 4.0))


class HubTapeCycleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Store(os.path.join(tmp.name, 'cycle.sqlite'))
        prev = _term_mod.MARKET_CLOCK_OVERRIDE
        _term_mod.MARKET_CLOCK_OVERRIDE = lambda: float(BASE_TS)
        self.addCleanup(lambda: setattr(_term_mod, 'MARKET_CLOCK_OVERRIDE', prev))
        self.hub = MarketHub(token_getter=lambda: '', store_getter=lambda: self.db)
        self.addAsyncCleanup(self.hub.close)
        self.pages = {}  # (secid, start) -> ISS rows, newest first
        self.calls = []
        self.boards_used = []

        async def fake_board():
            return [
                {'symbol': 'MOEX:SBER', 'cat': 'moex', 'turnover': 9.0, 'class_code': 'TQBR'},
                {'symbol': 'MOEX:GAZP', 'cat': 'moex', 'turnover': 8.0, 'class_code': 'TQBR'},
            ]

        async def fake_page(secid, start, board='TQBR'):
            self.calls.append((secid, start))
            self.boards_used.append((secid, board))
            return TRADE_COLUMNS.split(','), self.pages.get((secid, start), [])

        self.hub._fetch_moex_shares_board = fake_board
        self.hub._fetch_trade_page_iss = fake_page

    async def test_cycle_persists_real_trades_and_is_idempotent_across_polls(self):
        self.pages[('SBER', 0)] = [_row(3, '10:01:20', 'B', 10), _row(2, '10:01:10', 'S', 4), _row(1, '10:00:05', 'B', 6)]
        self.pages[('GAZP', 0)] = [_row(7, '10:00:30', 'S', 25)]
        first = await self.hub.run_tape_recorder_once()
        self.assertEqual(first['ingested'], 4)
        self.assertGreater(first['saved'], 0)

        # Second poll sees the same tape plus one new trade: only the new trade is added.
        # Simulate 15 minutes later so the flush interval has passed.
        self.hub._tape_last_flush_tick = None   # next tick
        self.pages[('SBER', 0)] = [_row(4, '10:01:30', 'B', 2)] + self.pages[('SBER', 0)]
        second = await self.hub.run_tape_recorder_once()
        self.assertEqual(second['ingested'], 1)

        # 10:00 bucket: trade 1 (buy 6). 10:01 bucket: sell 4, buys 10 + 2 (trade 4 counted once).
        first_bar = self.db.load_cvd_bars('MOEX:SBER', 60, T0, T0)[T0]
        self.assertEqual((first_bar['bv'], first_bar['sv']), (6.0, 0.0))
        bar = self.db.load_cvd_bars('MOEX:SBER', 60, T0 + 60, T0 + 60)[T0 + 60]
        self.assertEqual((bar['bv'], bar['sv']), (12.0, 4.0))
        gazp = self.db.load_cvd_bars('MOEX:GAZP', 60, T0, T0)[T0]
        self.assertEqual((gazp['bv'], gazp['sv']), (0.0, 25.0))

    async def test_paging_fetches_older_page_only_when_needed(self):
        self.pages[('SBER', 0)] = [_row(5000 + i, f'10:00:{i % 60:02d}', 'B', 1) for i in range(5000)]
        self.pages[('SBER', 5000)] = [_row(i, '09:59:59', 'S', 1) for i in range(10)]
        self.pages[('GAZP', 0)] = [_row(1, '10:00:00', 'B', 1)]
        await self.hub.run_tape_recorder_once()
        self.assertIn(('SBER', 5000), self.calls)           # full first page -> keep paging
        self.assertNotIn(('GAZP', 5000), self.calls)        # short page -> stop

    async def test_trades_are_requested_from_the_instrument_board(self):
        async def board():
            return [
                {'symbol': 'MOEX:SBER', 'cat': 'moex', 'turnover': 9.0, 'class_code': 'TQBR'},
                {'symbol': 'MOEX:ABCD', 'cat': 'moex', 'turnover': 8.0, 'class_code': 'TQTF'},
            ]
        self.hub._fetch_moex_shares_board = board
        await self.hub.run_tape_recorder_once()
        self.assertIn(('SBER', 'TQBR'), self.boards_used)
        self.assertIn(('ABCD', 'TQTF'), self.boards_used)

    async def test_market_closed_skips_polling(self):
        _term_mod.MARKET_CLOCK_OVERRIDE = lambda: float(BASE_TS + 10 * 86400)  # weekend
        out = await self.hub.run_tape_recorder_once()
        self.assertEqual(out.get('skipped'), 'market_closed')
        self.assertEqual(self.calls, [])


class TopListSourceTests(unittest.IsolatedAsyncioTestCase):
    setUp = HubTapeCycleTests.setUp

    async def test_top_list_uses_real_turnover_not_the_tinvest_rank_stub(self):
        # 'ZZZZ' is not in TOP_MOEX_TICKERS: the T-Invest path would give it turnover 0 and drop it.
        async def board():
            return [
                {'symbol': 'MOEX:SBER', 'cat': 'moex', 'turnover': 5.0e9, 'class_code': 'TQBR'},
                {'symbol': 'MOEX:ZZZZ', 'cat': 'moex', 'turnover': 9.0e9, 'class_code': 'TQBR'},
            ]
        self.hub._fetch_moex_shares_board = board
        symbols, _ = await self.hub.top_moex_symbols(2)
        self.assertEqual(symbols, ['MOEX:ZZZZ', 'MOEX:SBER'])

    async def test_http_error_is_a_failure_and_ingests_nothing(self):
        async def boom(secid, start, board='TQBR'):
            raise RuntimeError('iss_trades_http_503')
        self.hub._fetch_trade_page_iss = boom
        out = await self.hub.record_tape_once(TapeRecorder())
        self.assertEqual(out['failed'], 2)
        self.assertEqual(out['ingested'], 0)
        self.assertEqual(out['gaps'], 0)

    async def test_gap_is_reported_when_the_window_does_not_reach_known_trades(self):
        rec = TapeRecorder()
        rec.ingest('MOEX:SBER', [_trade(1, 0, 'B', 1)])   # last known trade is #1
        full = [_row(10_000 + i, '10:00:00', 'B', 1) for i in range(5000)]
        for start in (0, 5000, 10000):
            self.pages[('SBER', start)] = [_row(10_000 + start + i, '10:00:00', 'B', 1) for i in range(5000)]
        self.pages[('GAZP', 0)] = []
        out = await self.hub.record_tape_once(rec)
        self.assertEqual(out['gaps'], 1)
        self.assertGreater(out['ingested'], 0)
        self.assertEqual(full[0][0], 10_000)  # fixture sanity

    async def test_no_gap_when_the_history_is_reached_within_the_window(self):
        rec = TapeRecorder()
        rec.ingest('MOEX:SBER', [_trade(1, 0, 'B', 1)])
        self.pages[('SBER', 0)] = [_row(3, '10:00:02', 'B', 1), _row(2, '10:00:01', 'B', 1), _row(1, '10:00:00', 'B', 1)]
        out = await self.hub.record_tape_once(rec)
        self.assertEqual(out['gaps'], 0)


class PrewarmAndTailTests(unittest.IsolatedAsyncioTestCase):
    setUp = HubTapeCycleTests.setUp

    async def test_prewarm_asks_for_1h_top_symbols_without_db_writes(self):
        calls = []

        async def fake_get_candles(sym, tf, before_ts=None, **kw):
            calls.append((sym, tf, kw))
            return [{'t': 1, 'o': 1, 'h': 1, 'l': 1, 'c': 1, 'v': 1}]
        self.hub.get_candles = fake_get_candles
        out = await self.hub.prewarm_top_moex(tf='1H', pause_sec=0.0)
        self.assertEqual(out['warmed'], 2)
        self.assertEqual({c[0] for c in calls}, {'MOEX:SBER', 'MOEX:GAZP'})
        for _sym, tf, kw in calls:
            self.assertEqual(tf, '1H')
            self.assertFalse(kw.get('persist'))
            self.assertFalse(kw.get('allow_stale'))

    async def test_tail_mode_fetches_one_iss_candle_page(self):
        seen = []

        async def fake_raw(engine, market, board, secid, interval, pages=2, before_ts=None):
            seen.append(pages)
            return []

        async def passthrough(engine, market, board, secid, candles, bucket_sec, sym_key=''):
            return candles
        self.hub._fetch_moex_raw_candles = fake_raw
        self.hub._overlay_moex_trade_tape = passthrough
        await self.hub._candles_moex('stock', 'shares', 'TQBR', 'SBER', '15m', tail=True)
        await self.hub._candles_moex('stock', 'shares', 'TQBR', 'SBER', '15m', tail=False)
        self.assertEqual(seen, [1, 10])

    async def test_tinvest_tail_uses_only_the_newest_window(self):
        from terminal import TINVEST_CANDLE_PLAN
        windows_used = []

        async def fake_cat():
            return {'shares': {'SBER': {'uid': 'u1', 'lot': 10}}, 'futures': {}, 'indices': {}}

        async def fake_post(path, body):
            windows_used.append((body['from'], body['to']))
            q = {'units': 100, 'nano': 0}
            return {'candles': [{'time': '2026-11-25T10:00:00Z', 'open': q, 'high': q, 'low': q, 'close': q, 'volume': 10}]}

        async def no_tape(*a, **k):
            return None
        self.hub._tinvest_catalog = fake_cat
        self.hub._tinvest_post = fake_post
        self.hub._overlay_tinvest_last_trades = no_tape
        await self.hub._candles_tinvest('MOEX', 'SBER', '1H', tail=True)
        self.assertEqual(len(windows_used), 1)
        from datetime import datetime as _dt
        frm, to = (_dt.fromisoformat(x.removesuffix('Z')) for x in windows_used[0])
        self.assertAlmostEqual((to - frm).total_seconds(), 2 * 86400, delta=60)
        await self.hub._candles_tinvest('MOEX', 'SBER', '1H', tail=False)
        self.assertEqual(len(windows_used), 1 + len(TINVEST_CANDLE_PLAN['1H'][1]))


class CostPolicyTests(unittest.IsolatedAsyncioTestCase):
    setUp = HubTapeCycleTests.setUp

    async def test_tape_is_written_at_most_once_per_flush_interval(self):
        writes = []
        real_save = self.db.save_cvd_bars_batch

        def counting_save(items, at=None):
            writes.append(len(items))
            return real_save(items, at=at)
        self.db.save_cvd_bars_batch = counting_save
        self.pages[('SBER', 0)] = [_row(1, '10:00:05', 'B', 6)]
        self.pages[('GAZP', 0)] = []
        first = await self.hub.run_tape_recorder_once()
        self.assertGreater(first['saved'], 0)
        self.pages[('SBER', 0)] = [_row(2, '10:00:09', 'S', 3), _row(1, '10:00:05', 'B', 6)]
        second = await self.hub.run_tape_recorder_once()     # same window: no DB write
        self.assertEqual(second['saved'], 0)
        self.assertEqual(len(writes), 1)
        self.hub._tape_last_flush_tick = None   # next tick                    # 15+ minutes later
        third = await self.hub.run_tape_recorder_once()
        self.assertGreater(third['saved'], 0)
        self.assertEqual(len(writes), 2)
        bar = self.db.load_cvd_bars('MOEX:SBER', 60, T0, T0)[T0]
        self.assertEqual((bar['bv'], bar['sv']), (6.0, 3.0))

    async def test_only_trade_and_alert_writes_raise_the_work_hint(self):
        from storage import WORK_HINT, note_sql_write
        WORK_HINT.clear()
        note_sql_write('SELECT id FROM terminal_trades WHERE status=?')
        self.assertFalse(WORK_HINT.is_set())
        note_sql_write('UPDATE terminal_trades SET status=? WHERE id=?')
        self.assertTrue(WORK_HINT.is_set())
        WORK_HINT.clear()
        note_sql_write('INSERT INTO terminal_alerts(symbol) VALUES (?)')
        self.assertTrue(WORK_HINT.is_set())
        WORK_HINT.clear()
        note_sql_write('INSERT INTO terminal_cvd_bars VALUES (?)')
        self.assertFalse(WORK_HINT.is_set())


class DbTickTests(unittest.TestCase):
    def test_idle_wakeups_land_just_after_a_15_minute_boundary(self):
        import time as _time
        secs = _term_mod._sleep_to_next_db_tick()
        self.assertGreaterEqual(secs, 5.0)
        self.assertLessEqual(secs, 905.0)
        wake = _time.time() + secs
        self.assertAlmostEqual(wake % 900, 5.0, delta=1.0)


if __name__ == '__main__':
    unittest.main()
