"""Regression tests for the trade/setup audit: schema migration, setup archiving,
quote/OHLC trade evaluation, publish validation, and API cache invalidation."""
import os
os.environ.setdefault('TERMINAL_AUTHOR_DESK', '1')  # legacy author-desk coverage (default is OFF)
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import terminal as _term_mod
from interface import InterfaceApp
from storage import Store, now
from terminal import HUB_KEY, register_terminal_routes
from test_terminal import ADMIN, CHANNEL, FakeHub

BASE_TS = 1_795_617_000  # Wednesday 2026-11-25 14:30 UTC, MOEX/FORTS/NASDAQ open


class _StoreMixin:
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, 'club.sqlite')
        self.db = Store(self.path)
        self.db.set('freeze_max_days', '14')
        prev_clock = _term_mod.MARKET_CLOCK_OVERRIDE
        _term_mod.MARKET_CLOCK_OVERRIDE = lambda: float(BASE_TS)
        self.addCleanup(lambda: setattr(_term_mod, 'MARKET_CLOCK_OVERRIDE', prev_clock))

    def _setup(self, symbol='MOEX:SBER', tf='1H', title='idea'):
        return self.db.save_terminal_setup(ADMIN, symbol, tf, title, '', [], {}, BASE_TS)

    def _trade(self, setup_id=0, *, entry=100.0, tp=105.0, sl=95.0, at=BASE_TS, market_now=True,
               symbol='MOEX:SBER', current=None):
        return self.db.create_terminal_trade(
            ADMIN, symbol, '1H', 'LONG', entry, tp, sl, 50_000.0,
            setup_id=setup_id, current_price=(entry if current is None else current),
            market_now=market_now, at=at,
        )

    def _setup_row(self, sid):
        return self.db.one('SELECT * FROM terminal_setups WHERE id=?', sid)


class SetupArchiveTests(_StoreMixin, unittest.TestCase):
    def test_list_hides_archived_setup_but_keeps_row_and_audit(self):
        sid = self._setup()
        self.assertIn(sid, [s['id'] for s in self.db.list_terminal_setups(None, 40)])
        tr = self._trade(sid)
        epoch_before = self.db._setups_epoch

        closed = self.db.close_terminal_trade(tr['id'], 101.0, at=BASE_TS + 600)

        self.assertEqual(closed['status'], 'closed')
        self.assertEqual(self._setup_row(sid)['status'], 'closed')
        self.assertNotIn(sid, [s['id'] for s in self.db.list_terminal_setups(None, 40)])
        self.assertGreater(self.db._setups_epoch, epoch_before)
        audit = self.db.all(
            "SELECT * FROM owner_audit WHERE action='setup_auto_archive' AND subject=?", sid,
        )
        self.assertEqual(len(audit), 1)

    def test_setup_stays_active_until_last_open_trade_closes(self):
        sid = self._setup()
        first = self._trade(sid, at=BASE_TS)
        second = self._trade(sid, at=BASE_TS, entry=100.5, tp=106.0, sl=96.0)

        self.db.close_terminal_trade(first['id'], 101.0, at=BASE_TS + 60)
        self.assertEqual(self._setup_row(sid)['status'], 'active')
        self.assertIn(sid, [s['id'] for s in self.db.list_terminal_setups(None, 40)])

        self.db.close_terminal_trade(second['id'], 101.0, at=BASE_TS + 120)
        self.assertEqual(self._setup_row(sid)['status'], 'closed')

    def test_pending_sibling_keeps_setup_active(self):
        sid = self._setup()
        active = self._trade(sid, at=BASE_TS)
        self._trade(sid, at=BASE_TS, market_now=False, entry=90.0, tp=95.0, sl=85.0, current=110.0)  # pending limit
        self.db.close_terminal_trade(active['id'], 101.0, at=BASE_TS + 60)
        self.assertEqual(self._setup_row(sid)['status'], 'active')

    def test_tp_hit_via_evaluation_archives_setup(self):
        sid = self._setup()
        tr = self._trade(sid, at=BASE_TS)
        self.db.evaluate_active_trades(
            {'MOEX:SBER': {'price': 105.5, 'high': 105.5, 'low': 104.0, 'is_bar': True,
                           't': BASE_TS + 3600, 'o': 104.0, 'h': 105.5, 'l': 104.0, 'c': 105.5}},
            BASE_TS + 3700,
        )
        self.assertNotIn(self.db.get_terminal_trade(tr['id'])['status'], {'active', 'pending'})
        self.assertEqual(self._setup_row(sid)['status'], 'closed')

    def test_resaving_setup_reactivates_it(self):
        sid = self._setup()
        self._trade(sid, at=BASE_TS)
        tr = self.db.list_terminal_trades(None)[0]
        self.db.close_terminal_trade(tr['id'], 101.0, at=BASE_TS + 60)
        self.assertEqual(self._setup_row(sid)['status'], 'closed')
        self.db.save_terminal_setup(ADMIN, 'MOEX:SBER', '1H', 'idea v2', '', [], {}, BASE_TS + 500, setup_id=sid)
        self.assertEqual(self._setup_row(sid)['status'], 'active')
        self.assertIn(sid, [s['id'] for s in self.db.list_terminal_setups(None, 40)])

    def test_delete_trade_leaves_linked_setup_untouched(self):
        # Documented behaviour: deleting a trade removes only the trade record; the idea is kept.
        sid = self._setup()
        tr = self._trade(sid, at=BASE_TS)
        self.assertTrue(self.db.delete_terminal_trade(tr['id']))
        self.assertIsNone(self.db.get_terminal_trade(tr['id']))
        self.assertEqual(self._setup_row(sid)['status'], 'active')


class MigrationTests(unittest.TestCase):
    LEGACY_SETUPS = """
    CREATE TABLE terminal_setups (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        symbol TEXT NOT NULL,
        timeframe TEXT NOT NULL,
        title TEXT NOT NULL,
        note TEXT NOT NULL DEFAULT '',
        drawings TEXT NOT NULL,
        indicators TEXT NOT NULL DEFAULT '{}',
        publish_mode TEXT NOT NULL DEFAULT 'now',
        trigger_price REAL NOT NULL DEFAULT 0,
        trigger_side TEXT NOT NULL DEFAULT '',
        ref_price REAL NOT NULL DEFAULT 0,
        author_id INTEGER NOT NULL,
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL
    );
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, 'legacy.sqlite')

    def test_legacy_setups_table_gains_status_defaulting_to_active(self):
        con = sqlite3.connect(self.path)
        con.executescript(self.LEGACY_SETUPS)
        con.execute(
            "INSERT INTO terminal_setups(symbol, timeframe, title, drawings, author_id, created_at, updated_at)"
            " VALUES ('MOEX:SBER', '1H', 'old idea', '[]', 1, 1000, 1000)"
        )
        con.commit()
        con.close()

        db = Store(self.path)
        with db.connection() as con:
            cols = {r['name'] for r in con.execute('PRAGMA table_info(terminal_setups)').fetchall()}
        self.assertIn('status', cols)
        rows = db.list_terminal_setups(None, 40)
        self.assertEqual([r['title'] for r in rows], ['old idea'])
        self.assertEqual(rows[0]['status'], 'active')

    def test_schema_plan_declares_status_default(self):
        from storage import SCHEMA, parse_schema_plan
        _, table_cols, _ = parse_schema_plan(SCHEMA)
        setups_cols = dict(dict(table_cols)['terminal_setups'])
        self.assertIn('status', setups_cols)
        self.assertIn("DEFAULT 'active'", setups_cols['status'])
        self.assertEqual(Store.BACKUP_COL_DEFAULTS[('terminal_setups', 'status')], 'active')


class TradeLevelValidationTests(_StoreMixin, unittest.TestCase):
    def test_invalid_levels_rejected_before_any_write(self):
        with self.assertRaisesRegex(ValueError, 'ЛОНГ цель'):
            Store.check_trade_levels('MOEX:SBER', 'LONG', 100.0, 99.0, 95.0)
        with self.assertRaisesRegex(ValueError, 'ШОРТ стоп'):
            Store.check_trade_levels('MOEX:SBER', 'SHORT', 100.0, 90.0, 99.0)
        with self.assertRaisesRegex(ValueError, 'TP2 требует'):
            Store.check_trade_levels('MOEX:SBER', 'LONG', 100.0, 105.0, 95.0, tp2=102.0)
        Store.check_trade_levels('MOEX:SBER', 'LONG', 100.0, 105.0, 95.0, tp1=101.0, tp2=103.0)

    def test_symbol_sanitized_like_create_path(self):
        # A symbol that sanitizes to empty must be rejected identically by both paths.
        with self.assertRaisesRegex(ValueError, 'корректную цену входа'):
            Store.check_trade_levels('!!!', 'LONG', 100.0, 105.0, 95.0)
        with self.assertRaisesRegex(ValueError, 'корректную цену входа'):
            self.db.create_terminal_trade(ADMIN, '!!!', '1H', 'LONG', 100.0, 105.0, 95.0, 50_000.0, at=BASE_TS)

    def test_create_trade_still_rejects_same_levels(self):
        with self.assertRaisesRegex(ValueError, 'ЛОНГ цель'):
            self.db.create_terminal_trade(ADMIN, 'MOEX:SBER', '1H', 'LONG', 100.0, 99.0, 95.0, 50_000.0, at=BASE_TS)
        self.assertEqual(self.db.list_terminal_trades(None), [])


class QuoteEvaluationTests(_StoreMixin, unittest.TestCase):
    def test_session_high_low_snapshot_does_not_trigger_tp(self):
        tr = self._trade(0, at=BASE_TS)
        evs = self.db.evaluate_active_trades(
            {'MOEX:SBER': {'price': 100.5, 'high': 110.0, 'low': 90.0}}, BASE_TS + 60,
        )
        self.assertEqual(evs, [])
        self.assertEqual(self.db.get_terminal_trade(tr['id'])['status'], 'active')

    def test_bar_that_started_before_trade_lifecycle_uses_close_only(self):
        tr = self._trade(0, at=BASE_TS)
        evs = self.db.evaluate_active_trades(
            {'MOEX:SBER': {'is_bar': True, 't': BASE_TS - 3600, 'o': 100, 'h': 106, 'l': 94, 'c': 100.5}},
            BASE_TS + 60,
        )
        self.assertEqual(evs, [])
        self.assertEqual(self.db.get_terminal_trade(tr['id'])['status'], 'active')

    def test_bar_starting_after_lifecycle_uses_high_for_tp(self):
        tr = self._trade(0, at=BASE_TS)
        self.db.evaluate_active_trades(
            {'MOEX:SBER': {'is_bar': True, 't': BASE_TS + 3600, 'o': 100, 'h': 106, 'l': 99, 'c': 100.5}},
            BASE_TS + 3700,
        )
        self.assertNotEqual(self.db.get_terminal_trade(tr['id'])['status'], 'active')

    def test_pending_limit_not_filled_by_bar_predating_order(self):
        tr = self._trade(0, at=BASE_TS, market_now=False, entry=95.0, tp=105.0, sl=90.0, current=110.0)
        self.assertEqual(tr['status'], 'pending')
        evs = self.db.evaluate_active_trades(
            {'MOEX:SBER': {'is_bar': True, 't': BASE_TS - 3600, 'o': 100, 'h': 101, 'l': 94, 'c': 100}},
            BASE_TS + 60,
        )
        self.assertEqual(evs, [])
        self.assertEqual(self.db.get_terminal_trade(tr['id'])['status'], 'pending')


class ApiRegressionTests(_StoreMixin, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _StoreMixin.setUp(self)
        self.bot_token = '123456789:TEST_SECRET_BOT_TOKEN_FOR_WEBAPP'
        self.bot = AsyncMock()
        self.bot.get_me.return_value = Obj(username='club_invest_bot')
        self.bot.send_message.return_value = Obj(message_id=901)
        self.app = InterfaceApp(self.bot, self.db, ADMIN, CHANNEL, public_url='https://club.render.example')
        self.token = self.db.get_or_create_terminal_token(ADMIN, now())
        self.headers = {'X-Terminal-Token': self.token, 'X-Device-Id': 'audit_dev'}

    async def _client(self):
        web_app = web.Application()
        register_terminal_routes(web_app, store=self.db, admin_id=ADMIN, bot_token=self.bot_token,
                                 controller=self.app)
        await web_app[HUB_KEY].close()
        web_app[HUB_KEY] = FakeHub()
        client = TestClient(TestServer(web_app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    async def _setup_ids(self, client):
        r = await client.get('/api/terminal/bootstrap', headers=self.headers)
        self.assertEqual(r.status, 200)
        return [s['id'] for s in (await r.json()).get('setups', [])]

    async def test_failed_publish_with_trade_leaves_no_orphan_setup(self):
        client = await self._client()
        before = await self._setup_ids(client)
        r = await client.post('/api/terminal/setups', headers=self.headers, json={
            'symbol': 'MOEX:SBER', 'tf': '1H', 'title': 'bad levels', 'note': '',
            'drawings': [], 'indicators': {}, 'notify_club': False,
            'trade': {'enabled': True, 'direction': 'LONG', 'market_now': True,
                      'entry_price': 295.4, 'tp_price': 290.0, 'sl_price': 285.0, 'deposit_rub': 50_000},
        })
        self.assertEqual(r.status, 400)
        self.assertFalse((await r.json())['ok'])
        self.assertEqual(sorted(s['id'] for s in self.db.list_terminal_setups(None, 40)), sorted(before))
        self.assertEqual(await self._setup_ids(client), before)
        self.assertEqual(self.db.list_terminal_trades(None), [])

    async def test_valid_publish_with_trade_still_creates_setup_and_trade(self):
        client = await self._client()
        r = await client.post('/api/terminal/setups', headers=self.headers, json={
            'symbol': 'MOEX:SBER', 'tf': '1H', 'title': 'good levels', 'note': '',
            'drawings': [], 'indicators': {}, 'notify_club': False,
            'trade': {'enabled': True, 'direction': 'LONG', 'market_now': True,
                      'entry_price': 295.4, 'tp_price': 300.0, 'sl_price': 290.0, 'deposit_rub': 50_000},
        })
        data = await r.json()
        self.assertEqual(r.status, 200, data)
        self.assertTrue(data['ok'])
        self.assertIn(data['setup_id'], await self._setup_ids(client))
        self.assertEqual(data['trade']['setup_id'], data['setup_id'])

    async def test_close_via_api_invalidates_setup_cache(self):
        sid = self._setup()
        tr = self._trade(sid, at=BASE_TS)
        client = await self._client()
        self.assertIn(sid, await self._setup_ids(client))  # populates the epoch-keyed cache
        r = await client.post(f"/api/terminal/trades/{tr['id']}/close", headers=self.headers,
                              json={'close_price': 101.0})
        self.assertEqual(r.status, 200, await r.text())
        self.assertNotIn(sid, await self._setup_ids(client))

    async def test_delete_trade_via_api_returns_fresh_bundle_and_keeps_setup(self):
        sid = self._setup()
        tr = self._trade(sid, at=BASE_TS)
        client = await self._client()
        self.assertIn(sid, await self._setup_ids(client))
        r = await client.delete(f"/api/terminal/trades/{tr['id']}", headers=self.headers)
        self.assertEqual(r.status, 200, await r.text())
        self.assertIsNone(self.db.get_terminal_trade(tr['id']))
        self.assertIn(sid, await self._setup_ids(client))

    async def test_delete_unknown_trade_is_404(self):
        client = await self._client()
        r = await client.delete('/api/terminal/trades/999999', headers=self.headers)
        self.assertEqual(r.status, 404)


class ModifyNotificationTests(_StoreMixin, unittest.IsolatedAsyncioTestCase):
    """Level edits: SL-only change keeps TP; no-op saves stay silent; explicit 0 clears."""

    def setUp(self):
        _StoreMixin.setUp(self)
        self.bot_token = '123456789:TEST_SECRET_BOT_TOKEN_FOR_WEBAPP'
        self.bot = AsyncMock()
        self.bot.get_me.return_value = Obj(username='club_invest_bot')
        self.bot.send_message.return_value = Obj(message_id=901)
        self.app = InterfaceApp(self.bot, self.db, ADMIN, CHANNEL, public_url='https://club.render.example')
        self.token = self.db.get_or_create_terminal_token(ADMIN, now())
        self.headers = {'X-Terminal-Token': self.token, 'X-Device-Id': 'mod_dev'}

    async def _client(self):
        web_app = web.Application()
        register_terminal_routes(web_app, store=self.db, admin_id=ADMIN, bot_token=self.bot_token,
                                 controller=self.app)
        await web_app[HUB_KEY].close()
        web_app[HUB_KEY] = FakeHub()
        client = TestClient(TestServer(web_app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    def _short(self):
        return self.db.create_terminal_trade(
            ADMIN, 'MOEX:IMOEXF', '1H', 'SHORT', 2297.9, 2271.39, 2307.1, 5_000_000.0,
            current_price=2297.9, market_now=True, notify_club=True, at=BASE_TS,
        )

    def _sent_levels_cards(self):
        return [c.args[1] for c in self.bot.send_message.call_args_list
                if len(c.args) >= 2 and 'IMOEXF' in str(c.args[1])]

    async def _settle(self):
        import asyncio
        await asyncio.sleep(0.05)

    async def test_sl_only_change_keeps_take_profit_in_db_response_and_card(self):
        tr = self._short()
        client = await self._client()
        r = await client.post(f"/api/terminal/trades/{tr['id']}/modify", headers=self.headers,
                              json={'sl_price': 2309, 'notify_club': True})
        data = await r.json()
        self.assertTrue(data['ok'], data)
        self.assertEqual(data['trade']['tp_price'], 2271.39)
        self.assertEqual(self.db.get_terminal_trade(tr['id'])['tp_price'], 2271.39)
        await self._settle()
        cards = self._sent_levels_cards()
        self.assertTrue(cards)
        self.assertIn('Стоп-лосс передвинут', cards[0])
        self.assertNotIn('Тейк-профит передвинут', cards[0])
        self.assertIn('TP: <b>2271.39</b>', cards[0])

    async def test_noop_save_does_not_notify_subscribers(self):
        tr = self._short()
        client = await self._client()
        r = await client.post(f"/api/terminal/trades/{tr['id']}/modify", headers=self.headers,
                              json={'sl_price': 2307.1, 'tp_price': 2271.39, 'notify_club': True})
        self.assertEqual((await r.json())['ok'], True)
        await self._settle()
        self.assertEqual(self._sent_levels_cards(), [])

    async def test_explicit_zero_still_clears_take_profit(self):
        tr = self._short()
        client = await self._client()
        r = await client.post(f"/api/terminal/trades/{tr['id']}/modify", headers=self.headers,
                              json={'tp_price': 0, 'notify_club': True})
        data = await r.json()
        self.assertTrue(data['ok'], data)
        self.assertEqual(self.db.get_terminal_trade(tr['id'])['tp_price'], 0.0)
        await self._settle()
        cards = self._sent_levels_cards()
        self.assertTrue(cards)
        self.assertIn('снят', cards[0])


if __name__ == '__main__':
    unittest.main()
