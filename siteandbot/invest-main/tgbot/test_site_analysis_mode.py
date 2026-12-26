"""Site in analysis mode: no author account, no author setups ('Идеи'), no screener, no NASDAQ/Spot tabs,
foreign indices and goods (Товарка) from Yahoo, percent on every TP/SL, private (noindex) site.

These tests pin the default behaviour (TERMINAL_AUTHOR_DESK is OFF) and explicitly clear the env var that
other test modules set for legacy coverage.
"""
import os
import tempfile
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import features
import terminal as term_mod
from interface import InterfaceApp
from storage import Store, now
from terminal import HUB_KEY, UI_PATH, register_terminal_routes
from test_terminal import ADMIN, CHANNEL, FakeHub
from test_terminal_audit import BASE_TS


class AuthorDeskDefaultTests(unittest.TestCase):
    def setUp(self):
        prev = os.environ.pop('TERMINAL_AUTHOR_DESK', None)
        self.addCleanup(lambda: os.environ.__setitem__('TERMINAL_AUTHOR_DESK', prev) if prev is not None
                        else os.environ.pop('TERMINAL_AUTHOR_DESK', None))

    def test_author_desk_is_off_by_default_and_switchable(self):
        self.assertFalse(features.author_desk_enabled())
        os.environ['TERMINAL_AUTHOR_DESK'] = '1'
        self.assertTrue(features.author_desk_enabled())
        os.environ['TERMINAL_AUTHOR_DESK'] = '0'
        self.assertFalse(features.author_desk_enabled())


class AnalysisModeApiTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        prev = os.environ.pop('TERMINAL_AUTHOR_DESK', None)
        self.addCleanup(lambda: os.environ.__setitem__('TERMINAL_AUTHOR_DESK', prev) if prev is not None
                        else os.environ.pop('TERMINAL_AUTHOR_DESK', None))
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Store(os.path.join(self.tmp.name, 'club.sqlite'))
        self.db.set('freeze_max_days', '14')
        prev_clock = term_mod.MARKET_CLOCK_OVERRIDE
        term_mod.MARKET_CLOCK_OVERRIDE = lambda: float(BASE_TS)
        self.addCleanup(lambda: setattr(term_mod, 'MARKET_CLOCK_OVERRIDE', prev_clock))
        self.bot_token = '123456789:TEST_SECRET_BOT_TOKEN_FOR_WEBAPP'
        self.bot = AsyncMock()
        self.bot.get_me.return_value = Obj(username='club_invest_bot')
        self.bot.send_message.return_value = Obj(message_id=901)
        self.app = InterfaceApp(self.bot, self.db, ADMIN, CHANNEL, public_url='https://club.render.example')
        self.token = self.db.get_or_create_terminal_token(ADMIN, now())
        self.headers = {'X-Terminal-Token': self.token, 'X-Device-Id': 'analysis_dev'}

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

    async def test_bootstrap_hides_author_account_and_setups_even_for_owner(self):
        self.db.save_terminal_setup(ADMIN, 'MOEX:SBER', '1H', 'author idea', '', [], {}, BASE_TS)
        self.db.create_terminal_trade(ADMIN, 'MOEX:SBER', '1H', 'LONG', 100.0, 105.0, 95.0, 50_000.0,
                                      setup_id=0, current_price=100.0, market_now=True, at=BASE_TS)
        client = await self._client()
        r = await client.get('/api/terminal/bootstrap', headers=self.headers)
        self.assertEqual(r.status, 200)
        data = await r.json()
        self.assertFalse(data['author_desk_enabled'])
        self.assertEqual(data['setups'], [])
        self.assertEqual(data['setup_symbols'], [])
        self.assertIsNone(data.get('trade_summary'))          # author account is never sent
        self.assertIsNotNone(data.get('demo_trade_summary'))  # own demo account stays
        self.assertFalse(data['owner_account_visible'])

    async def test_author_trades_list_is_demo_only(self):
        self.db.create_terminal_trade(ADMIN, 'MOEX:SBER', '1H', 'LONG', 100.0, 105.0, 95.0, 50_000.0,
                                      setup_id=0, current_price=100.0, market_now=True, at=BASE_TS)
        client = await self._client()
        r = await client.get('/api/terminal/trades', headers=self.headers)
        self.assertEqual(r.status, 200)
        data = await r.json()
        self.assertEqual(data['setups'], [])
        self.assertIsNone(data.get('trade_summary'))

    async def test_publishing_author_setup_is_forbidden(self):
        client = await self._client()
        r = await client.post('/api/terminal/setups', headers=self.headers, json={
            'symbol': 'MOEX:SBER', 'tf': '1H', 'title': 'idea', 'note': '', 'drawings': [], 'indicators': {},
            'notify_club': True,
        })
        self.assertEqual(r.status, 403)
        self.assertEqual((await r.json())['error'], 'author_desk_disabled')
        self.assertEqual(self.db.list_terminal_setups(None, 40), [])

    async def test_screener_api_is_removed(self):
        client = await self._client()
        r = await client.get('/api/terminal/screener?cat=all&tf=1H', headers=self.headers)
        self.assertEqual(r.status, 404)

    async def test_private_site_is_not_indexed(self):
        client = await self._client()
        robots = await client.get('/robots.txt')
        self.assertEqual(robots.status, 200)
        self.assertIn('Disallow: /', await robots.text())
        page = await client.get('/terminal', headers=self.headers)
        self.assertEqual(page.headers.get('X-Robots-Tag'), 'noindex, nofollow, noarchive')
        api = await client.get('/api/terminal/bootstrap', headers=self.headers)
        self.assertEqual(api.headers.get('X-Robots-Tag'), 'noindex, nofollow, noarchive')


class GlobalInstrumentsTests(unittest.TestCase):
    def test_goods_tab_contains_cocoa_gas_gold_silver(self):
        for code in ('COCOA', 'NATGAS', 'XAUUSD', 'XAGUSD'):
            self.assertEqual(term_mod._yahoo_cat(code), 'goods', code)
        self.assertEqual(term_mod._yahoo_prefix('COCOA'), 'GLOBAL')
        self.assertEqual(term_mod._yahoo_prefix('XAUUSD'), 'NASDAQ')  # existing symbol kept for presets

    def test_index_tab_gets_foreign_countries_and_us_indices(self):
        foreign = {row[0] for row in term_mod.GLOBAL_INDEX_SPECS}
        self.assertGreaterEqual(len(foreign), 12)
        for code in ('NKY', 'HSI', 'DAX', 'FTSE', 'CAC', 'KS11', 'BSESN', 'IBOV'):
            self.assertIn(code, foreign)
            self.assertEqual(term_mod._yahoo_cat(code), 'index', code)
            self.assertEqual(term_mod._yahoo_prefix(code), 'GLOBAL', code)
        for code in ('NDX', 'SPX', 'IXIC', 'DJI'):
            self.assertEqual(term_mod._yahoo_cat(code), 'index', code)
        self.assertEqual(term_mod._yahoo_cat('NVDA'), 'nasdaq')

    def test_decimals_match_instrument_tick(self):
        specs = term_mod.YAHOO_SPECS_MAP
        self.assertEqual(specs['NATGAS'][4], 3)   # Henry Hub quotes to 0.001 $
        self.assertEqual(specs['XAGUSD'][4], 3)   # silver to 0.001 $
        self.assertEqual(specs['XAUUSD'][4], 2)
        self.assertEqual(specs['COCOA'][4], 2)

    def test_yahoo_symbols_are_unique_and_well_formed(self):
        codes = [row[0] for row in term_mod.YAHOO_SPECS]
        self.assertEqual(len(codes), len(set(codes)))
        for row in term_mod.YAHOO_SPECS:
            self.assertEqual(len(row), 8, row[0])
            self.assertTrue(row[1], row[0])

    def test_foreign_indices_session_is_not_claimed_as_24_7(self):
        st = term_mod.get_market_session_status('GLOBAL:NKY')
        self.assertNotIn('24/7', st['label'])
        self.assertIn('Yahoo', st['exchange'])
        goods = term_mod.get_market_session_status('GLOBAL:COCOA')
        self.assertIn('24/7', goods['label'] + goods['exchange'] + goods.get('schedule', ''))


class SiteUiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ui = UI_PATH.read_text(encoding='utf-8')

    def test_removed_tabs_are_gone(self):
        ui = self.ui
        for marker in ('data-stab="screener"', 'data-stab="setups"', 'id="screenerPanel"', 'id="setupsPanel"',
                       'data-mnav="screener"', 'data-mnav="setups"', 'data-wcat="nasdaq"', 'data-wcat="crypto"',
                       'data-mcat="nasdaq"', 'trViewAuthorBtn', 'toggleOwnerVisBtn', 'tradesModeSwitch'):
            self.assertNotIn(marker, ui, marker)
        self.assertNotIn('loadScreener', ui)
        self.assertNotIn('renderSetups', ui)

    def test_new_tabs_and_privacy_meta_present(self):
        ui = self.ui
        self.assertIn('data-wcat="goods"', ui)
        self.assertIn('data-wcat="index"', ui)
        self.assertIn('data-wcat="crypto_fut"', ui)
        self.assertIn('<meta name="robots" content="noindex, nofollow, noarchive">', ui)

    def test_every_tp_and_sl_shows_percent(self):
        ui = self.ui
        self.assertIn('function lvlPctTxt(', ui)
        self.assertIn("lvlPctTxt(tr.tp_price, tr.entry_price, tr.direction, 'tp')", ui)
        self.assertIn("lvlPctTxt(tr.sl_price, tr.entry_price, tr.direction, 'sl')", ui)
        self.assertIn("lvlPctTxt(tr.tp1_price, tr.entry_price, tr.direction, 'tp')", ui)
        self.assertIn("lvlPctTxt(tr.tp2_price, tr.entry_price, tr.direction, 'tp')", ui)


class _FakeYahooResp:
    status = 200

    def __init__(self, payload):
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self, content_type=None):
        return self._payload


class _FakeYahooSession:
    def __init__(self, payload):
        self._payload = payload

    def get(self, url, **kwargs):
        return _FakeYahooResp(self._payload)


class LiveLastBarTests(unittest.IsolatedAsyncioTestCase):
    """The forming last bar on the chart must show the same live price as the watchlist (no stale Yahoo close)."""

    async def test_last_bar_close_follows_live_quote(self):
        bars = [1796269200, 1796355600]  # two daily bars
        payload = {'chart': {'result': [{
            'meta': {'regularMarketPrice': 46.123, 'regularMarketTime': 1796355600 + 3600},
            'timestamp': bars,
            'indicators': {'quote': [{
                'open': [42.0, 42.9], 'high': [43.0, 45.7], 'low': [41.5, 42.5],
                'close': [42.918, 45.683], 'volume': [100, 120],
            }]},
        }]}}
        hub = term_mod.MarketHub.__new__(term_mod.MarketHub)

        async def _session():
            return _FakeYahooSession(payload)
        hub.session = _session
        candles = await hub._candles_nasdaq('XAGUSD', '1D')
        last = candles[-1]
        self.assertAlmostEqual(last['c'], 46.123, places=6)
        self.assertGreaterEqual(last['h'], 46.123)
        self.assertLessEqual(last['l'], 42.5)
        # historical bars are untouched
        self.assertAlmostEqual(candles[0]['c'], 42.918, places=6)


if __name__ == '__main__':
    unittest.main()
