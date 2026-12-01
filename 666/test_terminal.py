"""Tests for the private-club MOEX + Crypto charting terminal, auth revocation, drawings, and Author setups."""
import asyncio
import hashlib
import hmac
import json
import os
import tempfile
from types import SimpleNamespace as Obj
import unittest
from unittest.mock import AsyncMock
from urllib.parse import urlencode

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from interface import InterfaceApp
from storage import Store, now
from terminal import (
    HUB_KEY,
    UI_PATH,
    _aggregate_candles,
    _split_candle_buys_sells,
    register_terminal_routes,
    verify_telegram_webapp_init_data,
)
import test_render

ADMIN = 1
CHANNEL = -100123


def _mk_user(uid: int, username: str = 'trader'):
    return Obj(id=uid, full_name=f'User {uid}', username=username, language_code='ru', is_premium=False)


def _build_tg_init_data(bot_token: str, uid: int, auth_date: int) -> str:
    payload = {
        'auth_date': str(auth_date),
        'query_id': 'AAHdF6IQAAAAAN0XohDhrOrc',
        'user': json.dumps({'id': uid, 'first_name': 'Trader', 'username': 'club_trader'}),
    }
    check_str = '\n'.join(f'{k}={payload[k]}' for k in sorted(payload.keys()))
    secret_key = hmac.new(b'WebAppData', bot_token.encode(), hashlib.sha256).digest()
    payload['hash'] = hmac.new(secret_key, check_str.encode(), hashlib.sha256).hexdigest()
    return urlencode(payload)


class FakeHub:
    async def quotes_map(self):
        items = await self.all_instruments()
        return {x['symbol']: x for x in items}

    async def all_instruments(self):
        return [
            {
                'symbol': 'MOEX:SBER', 'ticker': 'SBER', 'name': 'Сбербанк России ПАО ао',
                'short': 'Сбербанк', 'cat': 'moex', 'cat_label': 'Акции МосБиржи',
                'currency': '₽', 'decimals': 2, 'price': 295.40, 'change_pct': 1.45,
                'high': 297.0, 'low': 291.0, 'turnover': 18_500_000_000,
            },
            {
                'symbol': 'FORTS:USDRUBF', 'ticker': 'USDRUBF', 'name': 'USDRUBF · Вечный фьючерс USD/RUB',
                'short': 'USDRUBF', 'cat': 'forts', 'cat_label': 'Фьючерсы FORTS',
                'currency': 'пт', 'decimals': 2, 'price': 98.25, 'change_pct': -0.35,
                'high': 99.1, 'low': 97.9, 'turnover': 9_200_000_000,
            },
            {
                'symbol': 'CRYPTO:BTCUSDT', 'ticker': 'BTCUSDT', 'name': 'Bitcoin / Tether USDT',
                'short': 'BTC/USDT', 'cat': 'crypto', 'cat_label': 'Крипта Спот',
                'currency': '$', 'decimals': 2, 'price': 94500.0, 'change_pct': 2.8,
                'high': 95200.0, 'low': 91800.0, 'turnover': 1_500_000_000,
            },
            {
                'symbol': 'NASDAQ:NDX', 'ticker': 'NDX', 'name': 'Индекс NASDAQ-100',
                'short': 'NASDAQ-100', 'cat': 'nasdaq', 'cat_label': 'Акции и индексы NASDAQ / США',
                'currency': '$', 'decimals': 2, 'price': 20850.0, 'change_pct': 1.15,
                'high': 20920.0, 'low': 20650.0, 'turnover': 4_500_000_000,
            },
            {
                'symbol': 'NASDAQ:NVDA', 'ticker': 'NVDA', 'name': 'NVIDIA Corporation',
                'short': 'NVIDIA', 'cat': 'nasdaq', 'cat_label': 'Акции и индексы NASDAQ / США',
                'currency': '$', 'decimals': 2, 'price': 142.5, 'change_pct': 3.2,
                'high': 144.0, 'low': 139.0, 'turnover': 8_200_000_000,
            },
        ]

    async def get_candles(self, symbol: str, _tf: str, before: int = 0):
        base = 290.0 if symbol.startswith('MOEX:') else (98.0 if symbol.startswith('FORTS:') else 94000.0)
        t0 = 1_760_000_000
        return [
            {'t': t0 + i * 3600, 'o': base + i, 'h': base + i + 2, 'l': base + i - 1, 'c': base + i + 1, 'v': 1000 + i * 50}
            for i in range(60)
        ]

    async def get_derivative_sentiment(self, symbol: str, last_price: float = 0.0, qmap=None):
        if symbol.startswith('FORTS:'):
            return {
                'kind': 'basis',
                'value_pct': 1.42,
                'state': 'hot_long',
                'label': '🔥 Контанго +1.42%',
                'detail': 'Базис к споту +1.42%',
                'open_positions': 1_240_000,
                'swap_rate': 0.04,
            }
        if symbol.startswith('CRYPTO'):
            return {
                'kind': 'funding',
                'value_pct': 0.048,
                'state': 'hot_long',
                'label': '🔥 Фандинг +0.048%',
                'detail': 'Ставка фандинга 8ч: +0.0480% (перегрев лонгов)',
            }
        return None

    async def close(self):
        pass


class TerminalTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Store(os.path.join(self.tmp.name, 'club.sqlite'))
        self._init_env()

    def _init_env(self):
        import terminal as _term_mod
        # Default unit-test clock: Wednesday 2026-11-25 14:30 UTC (17:30 MSK, 09:30 NY ET -> MOEX, FORTS, NASDAQ, Crypto all open!)
        _term_mod.MARKET_CLOCK_OVERRIDE = lambda: 1_795_617_000.0
        self.addCleanup(lambda: setattr(_term_mod, 'MARKET_CLOCK_OVERRIDE', None))
        self.db.set('freeze_max_days', '14')
        self.bot_token = '123456789:TEST_SECRET_BOT_TOKEN_FOR_WEBAPP'
        self.bot = AsyncMock()
        self.bot.get_me.return_value = Obj(username='club_invest_bot')
        self.bot.send_message.return_value = Obj(message_id=901)
        self.app = InterfaceApp(self.bot, self.db, ADMIN, CHANNEL, public_url='https://club.render.example')
        self.m = Obj(edit_text=AsyncMock(), answer=AsyncMock(), answer_document=AsyncMock(), chat=Obj(id=5002), message_id=42)
        self.q = Obj(data='', from_user=_mk_user(5002), message=self.m, answer=AsyncMock())

    async def _make_client(self):
        web_app = web.Application()
        register_terminal_routes(
            web_app,
            store=self.db,
            admin_id=ADMIN,
            bot_token=self.bot_token,
            controller=self.app,
        )
        await web_app[HUB_KEY].close()
        web_app[HUB_KEY] = FakeHub()
        server = TestServer(web_app)
        client = TestClient(server)
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    async def test_full_margin_at_two_x_doubles_position_notional_and_reserves_cash(self):
        client = await self._make_client()
        uid = 88008
        at = now()
        self.db.grant(uid, 30, at, actor=ADMIN)
        token = self.db.get_or_create_terminal_token(uid, at)
        headers = {'X-Terminal-Token': token}

        opened = await client.post('/api/terminal/trades', headers=headers, json={
            'symbol': 'MOEX:SBER', 'tf': '1H', 'direction': 'LONG',
            'market_now': True, 'entry_price': 295.4,
            'deposit_rub': 1_000_000, 'leverage': 2,
        })
        self.assertEqual(opened.status, 200)
        data = await opened.json()
        self.assertTrue(data['ok'])
        self.assertEqual(data['trade']['deposit_rub'], 1_000_000.0)
        self.assertEqual(data['trade']['leverage'], 2.0)
        self.assertEqual(data['demo_trade_summary']['allocated_margin_rub'], 1_000_000.0)
        self.assertEqual(data['demo_trade_summary']['active_notional_rub'], 2_000_000.0)
        self.assertEqual(data['demo_trade_summary']['free_after_pending_rub'], 0.0)

        # 100% margin at 2x is a 2x notional position, but it leaves no margin for another entry.
        rejected = await client.post('/api/terminal/trades', headers=headers, json={
            'symbol': 'MOEX:SBER', 'tf': '1H', 'direction': 'LONG',
            'market_now': True, 'entry_price': 295.4,
            'deposit_rub': 1_000, 'leverage': 2,
        })
        self.assertEqual(rejected.status, 400)
        error = await rejected.json()
        self.assertIn('свободной маржи', error['error'].lower())

    async def test_strict_club_access_freeze_expiry_rotation_and_webapp_hmac(self):
        client = await self._make_client()
        t_now = now()
        unpaid_uid = 5001
        paid_uid = 5002
        wl_uid = 5003
        frozen_uid = 5004

        self.db.grant(paid_uid, 30, t_now, actor=ADMIN)
        self.db.add_whitelist(wl_uid, 'VIP аналитик', t_now, actor=ADMIN)
        self.db.grant(frozen_uid, 30, t_now, actor=ADMIN)
        self.db.freeze_membership(frozen_uid, 14, t_now)

        # 1. Unpaid user cannot open terminal even if a token record exists
        unpaid_tok = self.db.get_or_create_terminal_token(unpaid_uid, t_now)
        r_unpaid = await client.get('/terminal', headers={'X-Terminal-Token': unpaid_tok})
        self.assertEqual(r_unpaid.status, 403)
        r_api_unpaid = await client.get('/api/terminal/bootstrap', headers={'X-Terminal-Token': unpaid_tok})
        self.assertEqual(r_api_unpaid.status, 403)

        # 2. Active paid member: ?t= ready link is disabled (403), must login with key -> single-use unlock + header auth
        paid_tok = self.db.get_or_create_terminal_token(paid_uid, t_now)
        r_ready_link = await client.get(f'/terminal?t={paid_tok}')
        self.assertEqual(r_ready_link.status, 403)

        r_login = await client.post('/api/terminal/login', json={'token': paid_tok, 'device_id': 'dev_paid_browser_01'})
        self.assertEqual(r_login.status, 200)
        login_data = await r_login.json()
        r_paid = await client.get(f'/terminal?unlock={login_data["unlock"]}')
        self.assertEqual(r_paid.status, 200)
        html = await r_paid.text()
        self.assertIn('TradingGuru', html)

        r_boot = await client.get('/api/terminal/bootstrap', headers={'X-Terminal-Token': paid_tok, 'X-Device-Id': 'dev_paid_browser_01'})
        self.assertEqual(r_boot.status, 200)
        boot_json = await r_boot.json()
        self.assertTrue(boot_json['ok'])
        self.assertEqual(boot_json['uid'], paid_uid)
        self.assertFalse(boot_json['is_admin'])

        # 3. Whitelisted user also has full access without paid membership row
        wl_tok = self.db.get_or_create_terminal_token(wl_uid, t_now)
        r_wl = await client.get('/api/terminal/bootstrap', headers={'X-Terminal-Token': wl_tok})
        self.assertEqual(r_wl.status, 200)

        # 4. Frozen member is immediately blocked until unfrozen
        fr_tok = self.db.get_or_create_terminal_token(frozen_uid, t_now)
        r_fr = await client.get('/api/terminal/bootstrap', headers={'X-Terminal-Token': fr_tok})
        self.assertEqual(r_fr.status, 403)
        self.assertEqual((await r_fr.json())['error'], 'frozen')

        self.db.unfreeze_membership(frozen_uid, t_now + 60)
        r_unfr = await client.get('/api/terminal/bootstrap', headers={'X-Terminal-Token': fr_tok})
        self.assertEqual(r_unfr.status, 200)

        # 5. Token rotation invalidates old key AND resets bound devices immediately
        rotated_tok = self.db.get_or_create_terminal_token(paid_uid, t_now + 10, rotate=True)
        self.assertNotEqual(paid_tok, rotated_tok)
        self.assertEqual(self.db.count_terminal_devices(paid_uid), 0)
        r_old = await client.get('/terminal', headers={'X-Terminal-Token': paid_tok})
        self.assertEqual(r_old.status, 403)
        r_new = await client.get('/terminal', headers={'X-Terminal-Token': rotated_tok})
        self.assertEqual(r_new.status, 200)

        # 6. Immediate revocation when owner revokes membership
        self.db.revoke_membership(paid_uid, ADMIN, t_now)
        r_revoked = await client.get('/api/terminal/bootstrap', headers={'X-Terminal-Token': rotated_tok})
        self.assertEqual(r_revoked.status, 403)
        self.assertEqual((await r_revoked.json())['error'], 'expired')

        # 7. Telegram Mini App WebApp.initData HMAC verification
        good_init = _build_tg_init_data(self.bot_token, wl_uid, t_now)
        self.assertEqual(verify_telegram_webapp_init_data(good_init, self.bot_token), wl_uid)
        self.assertIsNone(verify_telegram_webapp_init_data(good_init + 'tampered', self.bot_token))
        r_tg = await client.get('/api/terminal/bootstrap', headers={'X-Telegram-Init-Data': good_init})
        self.assertEqual(r_tg.status, 200)

    async def test_personal_drawings_author_setups_push_and_backup_roundtrip(self):
        client = await self._make_client()
        t_now = now()
        sub_a = 6101
        sub_b = 6102
        unpaid_c = 6103
        self.db.save_user_profile(_mk_user(sub_a, 'alice'), t_now)
        self.db.save_user_profile(_mk_user(sub_b, 'bob'), t_now)
        self.db.save_user_profile(_mk_user(unpaid_c, 'charlie'), t_now)
        self.db.grant(sub_a, 30, t_now, actor=ADMIN)
        self.db.grant(sub_b, 30, t_now, actor=ADMIN)

        tok_a = self.db.get_or_create_terminal_token(sub_a, t_now)
        tok_b = self.db.get_or_create_terminal_token(sub_b, t_now)
        tok_admin = self.db.get_or_create_terminal_token(ADMIN, t_now)

        # Subscriber A saves personal drawings on MOEX:SBER 1H
        my_drawings = [
            {'id': 'd1', 'type': 'hline', 'color': '#089981', 'width': 2, 'pts': [{'t': 1760003600, 'p': 285.5}], 'label': 'Мой уровень'},
            {'id': 'd2', 'type': 'fib', 'color': '#2962ff', 'width': 2, 'pts': [{'t': 1760003600, 'p': 280.0}, {'t': 1760039600, 'p': 300.0}]},
        ]
        res_save = await client.post(
            '/api/terminal/drawings',
            headers={'X-Terminal-Token': tok_a},
            json={'symbol': 'MOEX:SBER', 'tf': '1H', 'drawings': my_drawings},
        )
        self.assertEqual(res_save.status, 200)

        # Subscriber B does NOT see Subscriber A's private drawings
        c_b = await (await client.get('/api/terminal/candles?symbol=MOEX:SBER&tf=1H', headers={'X-Terminal-Token': tok_b})).json()
        self.assertEqual(c_b['user_drawings'], [])

        # Regular subscriber cannot publish Author Setups
        forbid_pub = await client.post(
            '/api/terminal/setups',
            headers={'X-Terminal-Token': tok_a},
            json={'symbol': 'MOEX:SBER', 'tf': '1H', 'title': 'Hack', 'drawings': my_drawings},
        )
        self.assertEqual(forbid_pub.status, 403)

        # Owner publishes an Author Setup with Telegram Club notification enabled
        author_drawings = [
            {'id': 'au1', 'type': 'rect', 'color': '#f59e0b', 'width': 2, 'label': 'Зона покупателя 282-286',
             'pts': [{'t': 1760003600, 'p': 282.0}, {'t': 1760050000, 'p': 286.0}]},
        ]
        pub_res = await client.post(
            '/api/terminal/setups',
            headers={'X-Terminal-Token': tok_admin},
            json={
                'symbol': 'MOEX:SBER',
                'tf': '1H',
                'title': 'SBER: лонг от блока 282–286 ₽, цель 310 ₽',
                'note': 'Ждём ретест на сниженном объёме, стоп за 279 ₽.',
                'drawings': author_drawings,
                'indicators': {'ema20': True, 'vpvr': True},
                'notify_club': True,
            },
        )
        self.assertEqual(pub_res.status, 200)
        pub_json = await pub_res.json()
        self.assertTrue(pub_json['ok'])
        await asyncio.sleep(0.15)

        # Both active subscribers receive Telegram notification; unpaid user does NOT
        notified_uids = {c.args[0] for c in self.bot.send_message.call_args_list}
        self.assertIn(sub_a, notified_uids)
        self.assertIn(sub_b, notified_uids)
        self.assertNotIn(unpaid_c, notified_uids)

        # Subscriber A now receives BOTH their personal drawings AND the Owner's published setup
        c_a = await (await client.get('/api/terminal/candles?symbol=MOEX:SBER&tf=1H', headers={'X-Terminal-Token': tok_a})).json()
        self.assertEqual(len(c_a['user_drawings']), 2)
        self.assertIsNotNone(c_a['author_setup'])
        self.assertIn('282–286', c_a['author_setup']['title'])

        # Bot UI checks: active subscriber sees terminal button in u:access and opens Mini App + Browser links
        self.q.from_user = _mk_user(sub_a, 'alice')
        self.q.data = 'u:access'
        await self.app.user_button(self.q)
        access_kb = self.m.edit_text.call_args.kwargs['reply_markup']
        cbs = [btn.callback_data for row in access_kb.inline_keyboard for btn in row if btn.callback_data]
        self.assertIn('u:terminal', cbs)

        self.q.data = 'u:terminal'
        await self.app.user_button(self.q)
        term_txt = self.m.edit_text.call_args.args[0]
        term_kb = self.m.edit_text.call_args.kwargs['reply_markup']
        self.assertIn('https://club.render.example/terminal', term_txt)
        self.assertNotIn('?t=', term_txt)
        self.assertIn(tok_a, term_txt)
        self.assertIn('из 3', term_txt)
        has_webapp = any(btn.web_app is not None for row in term_kb.inline_keyboard for btn in row)
        self.assertTrue(has_webapp)

        # Full backup & restore preserves personal drawings, prefs, tokens, and published author setups
        backup = self.db.export_full_backup()
        self.db.import_full_backup(backup, actor=ADMIN)
        self.assertEqual(len(self.db.get_terminal_drawings(sub_a, 'MOEX:SBER', '1H')), 2)
        self.assertEqual(len(self.db.list_terminal_setups('MOEX:SBER')), 1)
        self.assertEqual(self.db.verify_terminal_token(tok_a), sub_a)

        # Candle aggregation + Buy/Sell CVD Delta sanity checks
        bv_up, sv_up, dh_up, dl_up = _split_candle_buys_sells(100.0, 110.0, 100.0, 110.0, 50.0)
        self.assertAlmostEqual(bv_up, 50.0)
        self.assertAlmostEqual(sv_up, 0.0)
        self.assertGreaterEqual(dh_up, 50.0)
        self.assertEqual(dl_up, 0.0)

        bv_dn, sv_dn, dh_dn, dl_dn = _split_candle_buys_sells(110.0, 110.0, 100.0, 100.0, 40.0)
        self.assertAlmostEqual(bv_dn, 0.0)
        self.assertAlmostEqual(sv_dn, 40.0)
        self.assertEqual(dh_dn, 0.0)
        self.assertLessEqual(dl_dn, -40.0)

        agg = _aggregate_candles([
            {'t': 300, 'o': 10, 'h': 12, 'l': 9, 'c': 11, 'v': 5},
            {'t': 360, 'o': 11, 'h': 15, 'l': 10, 'c': 14, 'v': 7},
            {'t': 600, 'o': 14, 'h': 14, 'l': 12, 'c': 13, 'v': 3},
        ], 300)
        self.assertEqual(len(agg), 2)
        self.assertEqual(
            {k: agg[0][k] for k in ('t', 'o', 'h', 'l', 'c', 'v')},
            {'t': 300, 'o': 10, 'h': 15, 'l': 9, 'c': 14, 'v': 12},
        )
        self.assertAlmostEqual(agg[0]['bv'] + agg[0]['sv'], 12.0, places=4)
        self.assertGreater(agg[0]['bv'], agg[0]['sv'])  # bullish net delta
        self.assertGreaterEqual(agg[0]['dh'], agg[0]['bv'] - agg[0]['sv'])
        self.assertLessEqual(agg[0]['dl'], 0.0)

    async def test_tinvest_realtime_feed_and_admin_token_endpoint(self):
        from terminal import MarketHub, _q_to_float, _step_decimals

        self.assertAlmostEqual(_q_to_float({'units': '288', 'nano': 650000000}), 288.65, places=6)
        self.assertEqual(_step_decimals({'units': '0', 'nano': 10000000}), 2)
        self.assertEqual(_step_decimals({'units': '0', 'nano': 5000000}), 3)

        hub = MarketHub(token_getter=lambda: self.db.get_tinkoff_token())

        async def fake_post(method: str, payload: dict, token: str | None = None):
            tok = token or hub.current_tinvest_token()
            if tok != 't.valid_readonly_token_1234':
                raise PermissionError('401')
            if method == 'InstrumentsService/FindInstrument':
                return {'instruments': [{'ticker': 'SBER', 'classCode': 'TQBR', 'uid': 'uid-sber', 'lot': 10}]}
            if method == 'InstrumentsService/Shares':
                return {'instruments': [
                    {'ticker': 'SBER', 'classCode': 'TQBR', 'uid': 'uid-sber', 'name': 'Сбер Банк', 'lot': 10, 'currency': 'rub', 'minPriceIncrement': {'units': '0', 'nano': 10000000}},
                ]}
            if method == 'InstrumentsService/Futures':
                return {'instruments': [
                    {'ticker': 'USDRUBF', 'classCode': 'SPBFUT', 'uid': 'uid-usdrubf', 'name': 'Вечный USD/RUB', 'lot': 1, 'minPriceIncrement': {'units': '0', 'nano': 10000000}},
                ]}
            if method == 'InstrumentsService/Indicatives':
                return {'instruments': [
                    {'ticker': 'IMOEX', 'uid': 'uid-imoex', 'name': 'Индекс МосБиржи'},
                ]}
            if method == 'MarketDataService/GetLastPrices':
                return {'lastPrices': [
                    {'instrumentUid': 'uid-sber', 'price': {'units': '291', 'nano': 400000000}},
                    {'instrumentUid': 'uid-usdrubf', 'price': {'units': '98', 'nano': 250000000}},
                    {'instrumentUid': 'uid-imoex', 'price': {'units': '2750', 'nano': 500000000}},
                ]}
            if method == 'MarketDataService/GetClosePrices':
                return {'closePrices': [
                    {'instrumentUid': 'uid-sber', 'price': {'units': '285', 'nano': 0}},
                    {'instrumentUid': 'uid-usdrubf', 'price': {'units': '97', 'nano': 500000000}},
                    {'instrumentUid': 'uid-imoex', 'price': {'units': '2720', 'nano': 0}},
                ]}
            if method == 'MarketDataService/GetCandles':
                return {'candles': [
                    {
                        'time': '2026-11-28T10:00:00Z',
                        'open': {'units': '289', 'nano': 0},
                        'high': {'units': '292', 'nano': 0},
                        'low': {'units': '288', 'nano': 500000000},
                        'close': {'units': '291', 'nano': 400000000},
                        'volume': '120',
                    },
                ]}
            if method == 'MarketDataService/GetLastTrades':
                return {'trades': [
                    {'time': '2026-11-28T09:50:00Z', 'direction': 'TRADE_DIRECTION_BUY', 'quantity': '10'},
                    {'time': '2026-11-28T10:05:00Z', 'direction': 'TRADE_DIRECTION_BUY', 'quantity': '90'},
                    {'time': '2026-11-28T10:12:00Z', 'direction': 'TRADE_DIRECTION_SELL', 'quantity': '30'},
                ]}
            return {}

        hub._tinvest_post = fake_post
        hub._fetch_moex_shares_board = AsyncMock(return_value=[])
        hub._overlay_moex_trade_tape = AsyncMock(side_effect=lambda *a, **kw: a[4])
        hub._fetch_crypto_spot_board = AsyncMock(return_value=[])
        hub._fetch_crypto_fut_board = AsyncMock(return_value=[])

        web_app = web.Application()
        register_terminal_routes(web_app, store=self.db, admin_id=ADMIN, bot_token='123:test', controller=self.app)
        web_app[HUB_KEY] = hub

        server = TestServer(web_app)
        client = TestClient(server)
        await client.start_server()
        self.addCleanup(client.close)

        admin_tok = self.db.get_or_create_terminal_token(ADMIN, now())
        sub_uid = 505
        self.db.grant(sub_uid, 30, now())
        sub_tok = self.db.get_or_create_terminal_token(sub_uid, now())

        # Subscriber cannot modify T-Invest token
        r_forbid = await client.post('/api/terminal/tinvest', json={'token': 't.valid_readonly_token_1234'}, headers={'X-Terminal-Token': sub_tok})
        self.assertEqual(r_forbid.status, 403)

        # Invalid token rejected with 400
        r_bad = await client.post('/api/terminal/tinvest', json={'token': 't.wrong'}, headers={'X-Terminal-Token': admin_tok})
        self.assertEqual(r_bad.status, 400)

        # Valid Read-Only token verified, saved, and activates real-time T-Invest quotes & candles + GetLastTrades CVD
        r_ok = await client.post('/api/terminal/tinvest', json={'token': 't.valid_readonly_token_1234'}, headers={'X-Terminal-Token': admin_tok})
        self.assertEqual(r_ok.status, 200)
        j_ok = await r_ok.json()
        self.assertTrue(j_ok['tinvest_active'])
        self.assertAlmostEqual(j_ok['sber_price'], 291.4, places=2)

        c_res = await (await client.get('/api/terminal/candles?symbol=MOEX:SBER&tf=1H&poll=1', headers={'X-Terminal-Token': sub_tok})).json()
        self.assertTrue(c_res['ok'])
        self.assertTrue(c_res['poll'])
        self.assertNotIn('user_drawings', c_res)
        self.assertEqual(c_res['meta']['data_source'], 'tinvest')
        self.assertAlmostEqual(c_res['meta']['price'], 291.4, places=2)
        last_bar = c_res['candles'][-1]
        self.assertAlmostEqual(last_bar['c'], 291.4, places=2)
        # 90 buy lots vs 30 sell lots = 75% buy / 25% sell scaled to 1200 shares
        self.assertAlmostEqual(last_bar['bv'], 900.0, places=2)
        self.assertAlmostEqual(last_bar['sv'], 300.0, places=2)

    async def test_multi_channel_subscriptions_and_bot_selector(self):
        from aiogram.enums import ChatMemberStatus
        t0 = now()
        ch_main = CHANNEL  # -100777
        ch_vip = -100888
        self.db.ensure_primary_channel(ch_main, 'Основной канал Акции', t0)
        self.db.save_club_channel(ch_vip, 'VIP Фьючерсы и Крипта', actor=ADMIN, at=t0)

        # Create two tariffs: Basic (only ch_main) and Full VIP (ch_main + ch_vip)
        plan_basic = self.db.create_plan('Базовый', 30, 1500, 'Только акции', actor=ADMIN, enabled=1)
        plan_vip = self.db.create_plan('VIP Полный', 30, 3500, 'Все каналы', actor=ADMIN, enabled=1)

        # Use owner bot buttons to toggle ch_vip OFF for plan_basic
        self.q.from_user = _mk_user(ADMIN, 'owner')
        self.q.data = f'a:rate_ch_tog:{plan_basic},{ch_vip}'
        await self.app.admin_button(self.q)
        self.assertEqual(self.db.get_plan_channel_ids(plan_basic, default_channel=ch_main), [ch_main])
        self.assertEqual(sorted(self.db.get_plan_channel_ids(plan_vip, default_channel=ch_main)), sorted([ch_main, ch_vip]))

        # Subscriber 1 buys Basic -> gets approved
        u_basic = 601
        self.db.save_payment_draft(u_basic, plan_basic, t0)
        _, req1 = self.db.attach_payment_screenshot(u_basic, 'f1', 'photo', 1, '', t0)
        self.db.decide_access_request(req1['id'], ADMIN, True, t0)

        # Subscriber 2 buys VIP -> gets approved
        u_vip = 602
        self.db.save_payment_draft(u_vip, plan_vip, t0)
        _, req2 = self.db.attach_payment_screenshot(u_vip, 'f2', 'photo', 2, '', t0)
        self.db.decide_access_request(req2['id'], ADMIN, True, t0)

        self.db.set(f'invite:{ch_main}', 'https://t.me/+main_inv')
        self.db.set(f'invite:{ch_vip}', 'https://t.me/+vip_inv')

        # Basic subscriber approved for ch_main, DECLINED for ch_vip!
        j_b_main = Obj(from_user=_mk_user(u_basic), chat=Obj(id=ch_main), invite_link=Obj(invite_link='https://t.me/+main_inv'), approve=AsyncMock(), decline=AsyncMock())
        await self.app.join(j_b_main)
        j_b_main.approve.assert_awaited_once()

        j_b_vip = Obj(from_user=_mk_user(u_basic), chat=Obj(id=ch_vip), invite_link=Obj(invite_link='https://t.me/+vip_inv'), approve=AsyncMock(), decline=AsyncMock())
        await self.app.join(j_b_vip)
        j_b_vip.decline.assert_awaited_once()

        # VIP subscriber approved for BOTH channels and sees both invite buttons in access()
        j_v_vip = Obj(from_user=_mk_user(u_vip), chat=Obj(id=ch_vip), invite_link=Obj(invite_link='https://t.me/+vip_inv'), approve=AsyncMock(), decline=AsyncMock())
        await self.app.join(j_v_vip)
        j_v_vip.approve.assert_awaited_once()

        self.bot.get_chat_member.return_value = Obj(status=ChatMemberStatus.LEFT)
        self.bot.send_message.reset_mock()
        await self.app.access(u_vip)
        sent_kb = self.bot.send_message.call_args.kwargs['reply_markup']
        urls = [btn.url for row in sent_kb.inline_keyboard for btn in row if getattr(btn, 'url', None)]
        self.assertEqual(sorted(urls), ['https://t.me/+main_inv', 'https://t.me/+vip_inv'])

        # Freeze & unfreeze preserves both channels for VIP user
        self.db.freeze_membership(u_vip, 14, t0 + 60)
        self.assertFalse(self.db.can_access_channel(u_vip, ch_vip, admin=ADMIN, default_channel=ch_main, at=t0 + 120))
        self.db.unfreeze_membership(u_vip, t0 + 3600)
        self.assertTrue(self.db.can_access_channel(u_vip, ch_vip, admin=ADMIN, default_channel=ch_main, at=t0 + 3660))
        self.assertTrue(self.db.can_access_channel(u_vip, ch_main, admin=ADMIN, default_channel=ch_main, at=t0 + 3660))

    async def test_all_echelons_smlt_before_pagination_and_pure_trade_cvd(self):
        from terminal import MarketHub
        self.db.set_tinkoff_token('t.echelons_test_tok')
        hub = MarketHub(token_getter=lambda: self.db.get_tinkoff_token())

        # Create 280 Russian shares across 1st, 2nd, and 3rd echelons (TQBR, TQPI, SMAL), including SMLT (ГК Самолёт)
        share_defs = [
            {'ticker': 'SMLT', 'classCode': 'TQBR', 'uid': 'uid-smlt', 'name': 'ГК Самолет', 'lot': 1, 'currency': 'rub', 'minPriceIncrement': {'units': '0', 'nano': 500000000}},
        ]
        for idx in range(280):
            t_code = f'EC{idx:03d}'
            cls_c = 'TQBR' if idx < 150 else ('TQPI' if idx < 220 else 'SMAL')
            share_defs.append({
                'ticker': t_code,
                'classCode': cls_c,
                'uid': f'uid-{t_code}',
                'name': f'Эшелон Акция {idx}',
                'lot': 1,
                'currency': 'rub',
                'minPriceIncrement': {'units': '0', 'nano': 10000000},
            })

        async def fake_post(method: str, payload: dict, token: str | None = None):
            if method == 'InstrumentsService/Shares':
                self.assertEqual(payload.get('instrumentStatus'), 'INSTRUMENT_STATUS_ALL')
                return {'instruments': share_defs}
            if method == 'InstrumentsService/Futures':
                return {'instruments': []}
            if method == 'InstrumentsService/Indicatives':
                return {'instruments': []}
            if method == 'MarketDataService/GetLastPrices':
                ids = payload.get('instrumentId') or []
                return {'lastPrices': [{'instrumentUid': u, 'price': {'units': '1250' if u == 'uid-smlt' else '100', 'nano': 0}} for u in ids]}
            if method == 'MarketDataService/GetClosePrices':
                insts = payload.get('instruments') or []
                return {'closePrices': [{'instrumentUid': x['instrumentId'], 'price': {'units': '1200' if x['instrumentId'] == 'uid-smlt' else '99', 'nano': 0}} for x in insts]}
            if method == 'MarketDataService/GetCandles':
                to_str = payload.get('to') or ''
                if '2026-11-28T08:59:59Z' in to_str:
                    return {'candles': [
                        {'time': '2026-11-28T07:00:00Z', 'open': {'units': '1240', 'nano': 0}, 'high': {'units': '1245', 'nano': 0}, 'low': {'units': '1235', 'nano': 0}, 'close': {'units': '1242', 'nano': 0}, 'volume': '500'},
                        {'time': '2026-11-28T08:00:00Z', 'open': {'units': '1242', 'nano': 0}, 'high': {'units': '1248', 'nano': 0}, 'low': {'units': '1240', 'nano': 0}, 'close': {'units': '1246', 'nano': 0}, 'volume': '600'},
                    ]}
                return {'candles': [
                    {'time': '2026-11-28T09:00:00Z', 'open': {'units': '1246', 'nano': 0}, 'high': {'units': '1255', 'nano': 0}, 'low': {'units': '1244', 'nano': 0}, 'close': {'units': '1250', 'nano': 0}, 'volume': '800'},
                    {'time': '2026-11-28T10:00:00Z', 'open': {'units': '1250', 'nano': 0}, 'high': {'units': '1252', 'nano': 0}, 'low': {'units': '1248', 'nano': 0}, 'close': {'units': '1250', 'nano': 0}, 'volume': '1000'},
                ]}
            if method == 'MarketDataService/GetLastTrades':
                # Price stood flat at 1250 in 10:00Z, yet anonymized trades had 850 market BUYs vs 150 market SELLs!
                return {'trades': [
                    {'time': '2026-11-28T10:10:00Z', 'direction': 'TRADE_DIRECTION_BUY', 'quantity': '850'},
                    {'time': '2026-11-28T10:25:00Z', 'direction': 'TRADE_DIRECTION_SELL', 'quantity': '150'},
                ]}
            return {}

        hub._tinvest_post = fake_post
        hub._fetch_moex_shares_board = AsyncMock(return_value=[])
        hub._overlay_moex_trade_tape = AsyncMock(side_effect=lambda *a, **kw: a[4])
        hub._fetch_crypto_spot_board = AsyncMock(return_value=[])
        hub._fetch_crypto_fut_board = AsyncMock(return_value=[])

        web_app = web.Application()
        register_terminal_routes(web_app, store=self.db, admin_id=ADMIN, bot_token='123:test', controller=self.app)
        web_app[HUB_KEY] = hub

        server = TestServer(web_app)
        client = TestClient(server)
        await client.start_server()
        self.addCleanup(client.close)

        sub_uid = 707
        self.db.grant(sub_uid, 30, now())
        sub_tok = self.db.get_or_create_terminal_token(sub_uid, now())

        # 1) All 281 shares across 1st, 2nd, and 3rd echelons are returned (no 120/250 truncation!) and SMLT is searchable
        all_inst = await (await client.get('/api/terminal/instruments?cat=moex', headers={'X-Terminal-Token': sub_tok})).json()
        self.assertEqual(len(all_inst['items']), 281)
        smlt_search = await (await client.get('/api/terminal/instruments?cat=moex&q=smlt', headers={'X-Terminal-Token': sub_tok})).json()
        self.assertEqual(smlt_search['items'][0]['symbol'], 'MOEX:SMLT')
        self.assertAlmostEqual(smlt_search['items'][0]['price'], 1250.0, places=2)

        # 2) Pure anonymized-trade CVD: bar without trade tape has real_cvd=False (no fake OHLC delta!),
        #    while flat-price bar (o == c == 1250) with 850 BUY / 150 SELL has real_cvd=True and +700 net positive CVD delta!
        cur_c = await (await client.get('/api/terminal/candles?symbol=MOEX:SMLT&tf=1H', headers={'X-Terminal-Token': sub_tok})).json()
        self.assertEqual(len(cur_c['candles']), 2)
        bar_no_tape, bar_flat_price = cur_c['candles'][0], cur_c['candles'][1]
        self.assertFalse(bar_no_tape['real_cvd'])
        self.assertEqual(bar_no_tape['bv'], 0.0)
        self.assertEqual(bar_no_tape['sv'], 0.0)
        self.assertTrue(bar_flat_price['real_cvd'])
        self.assertEqual(bar_flat_price['o'], bar_flat_price['c'])  # flat price!
        self.assertAlmostEqual(bar_flat_price['bv'] - bar_flat_price['sv'], 700.0, places=2)  # rising CVD divergence!

        # 3) Left-scroll historical pagination (?before=<oldest_ts>) loads older bars strictly < oldest_ts
        oldest_ts = bar_no_tape['t']
        older_res = await (await client.get(f'/api/terminal/candles?symbol=MOEX:SMLT&tf=1H&before={oldest_ts}', headers={'X-Terminal-Token': sub_tok})).json()
        self.assertTrue(older_res['ok'])
        self.assertEqual(len(older_res['candles']), 2)
        self.assertTrue(all(c['t'] < oldest_ts for c in older_res['candles']))

        # 4) Lite endpoint (?lite=1) serves lightweight higher-timeframe series for MTF EMAs
        lite_res = await (await client.get('/api/terminal/candles?symbol=MOEX:SMLT&tf=4H&lite=1', headers={'X-Terminal-Token': sub_tok})).json()
        self.assertTrue(lite_res['ok'])
        self.assertTrue(lite_res['lite'])
        self.assertEqual(len(lite_res['candles']), 2)

    async def test_persistent_cvd_history_monotonic_and_rollup(self):
        from terminal import MarketHub
        t_base = (now() // 14400) * 14400 - 14400
        # Monotonic upsert: fuller 1000-lot bar is never overwritten by partial 150-lot roll-off window
        self.db.save_cvd_bars_batch([
            ('MOEX:SMLT', 3600, t_base, 800.0, 200.0, 620.0, -40.0),
            ('MOEX:SMLT', 3600, t_base + 3600, 700.0, 300.0, 450.0, -20.0),
        ], at=t_base + 10)
        self.db.save_cvd_bars_batch([
            ('MOEX:SMLT', 3600, t_base, 90.0, 60.0, 30.0, -10.0),
        ], at=t_base + 50)
        loaded_1h = self.db.load_cvd_bars('MOEX:SMLT', 3600, t_base, t_base + 3600)
        self.assertAlmostEqual(loaded_1h[t_base]['bv'], 800.0)
        self.assertAlmostEqual(loaded_1h[t_base]['sv'], 200.0)

        # Rollup: 4H (14400s) automatically aggregates stored 1H (3600s) real-trade bars!
        loaded_4h = self.db.load_cvd_bars('MOEX:SMLT', 14400, t_base, t_base)
        self.assertIn(t_base, loaded_4h)
        self.assertAlmostEqual(loaded_4h[t_base]['bv'], 1500.0)
        self.assertAlmostEqual(loaded_4h[t_base]['sv'], 500.0)

        # MarketHub.get_candles hydrates historical bars from DB even when live broker trades rolled off
        hub = MarketHub(store_getter=lambda: self.db)
        hub._candles_moex = AsyncMock(return_value=[
            {'t': t_base, 'o': 1200.0, 'h': 1210.0, 'l': 1195.0, 'c': 1200.0, 'v': 1000.0, 'bv': 0.0, 'sv': 0.0, 'dh': 0.0, 'dl': 0.0, 'real_cvd': False},
        ])
        cs = await hub.get_candles('MOEX:SMLT', '1H')
        self.assertTrue(cs[0]['real_cvd'])
        self.assertAlmostEqual(cs[0]['bv'], 800.0, places=2)
        self.assertAlmostEqual(cs[0]['sv'], 200.0, places=2)
        await hub.close()

    async def test_alerts_screener_5m_rub_long_short_trades_and_gzip_etag(self):
        import terminal as term_mod
        from terminal import MarketHub
        t0 = now()
        sub_uid = 808
        self.db.grant(sub_uid, 30, t0)
        sub_tok = self.db.get_or_create_terminal_token(sub_uid, t0)
        adm_tok = self.db.get_or_create_terminal_token(ADMIN, t0)

        # Build synthetic candles with real CVD divergence + PDL sweep for Screener
        scan_now = float(term_mod.MARKET_CLOCK_OVERRIDE())
        base_ts = (int(scan_now // 3600) * 3600) - 44 * 3600
        synth_candles = []
        for k in range(44):
            ts_k = base_ts + k * 3600
            # Previous day low around 196.0, last 2 bars sweep 195.2 and close back at 200.0 with heavy real BUY delta
            if k == 42:
                o, h, l, c_p = 199.0, 200.5, 194.5, 199.5
            elif k == 43:
                o, h, l, c_p = 199.5, 200.2, 198.8, 200.0
            else:
                o, h, l, c_p = 200.0, 202.0, 196.0, 200.0
            synth_candles.append({
                't': ts_k, 'o': o, 'h': h, 'l': l, 'c': c_p, 'v': 1000.0,
                'bv': 820.0 if k >= 36 else 500.0,
                'sv': 180.0 if k >= 36 else 500.0,
                'dh': 640.0, 'dl': -20.0, 'real_cvd': True,
            })

        quote_state = {
            'MOEX:SBER': {'symbol': 'MOEX:SBER', 'ticker': 'SBER', 'short': 'Сбер', 'name': 'Сбербанк', 'cat': 'moex', 'currency': '₽', 'decimals': 2, 'price': 200.0, 'high': 200.5, 'low': 199.5, 'change_pct': 1.2},
            'MOEX:SMLT': {'symbol': 'MOEX:SMLT', 'ticker': 'SMLT', 'short': 'Самолёт', 'name': 'ГК Самолет', 'cat': 'moex', 'currency': '₽', 'decimals': 2, 'price': 300.0, 'high': 301.0, 'low': 299.0, 'change_pct': -1.5},
        }

        hub = MarketHub(store_getter=lambda: self.db)
        hub.all_instruments = AsyncMock(side_effect=lambda: list(quote_state.values()))
        hub.quotes_map = AsyncMock(side_effect=lambda: dict(quote_state))
        hub.get_candles = AsyncMock(return_value=synth_candles)

        web_app = web.Application()
        register_terminal_routes(web_app, store=self.db, admin_id=ADMIN, bot_token='123:test', controller=self.app)
        web_app[HUB_KEY] = hub

        server = TestServer(web_app)
        client = TestClient(server)
        await client.start_server()
        self.addCleanup(client.close)

        # 1) Render 5 GB Bandwidth Shield: /terminal serves gzip + ETag + 304 Not Modified on repeat load!
        r_html = await client.get('/terminal', headers={'X-Terminal-Token': sub_tok, 'Accept-Encoding': 'gzip'})
        self.assertEqual(r_html.status, 200)
        self.assertEqual(r_html.headers.get('Content-Encoding'), 'gzip')
        etag = r_html.headers.get('ETag')
        self.assertTrue(etag)
        self.assertEqual(etag, '"' + hashlib.sha256(UI_PATH.read_bytes()).hexdigest()[:16] + '"')
        html_body = await r_html.text()
        self.assertIn('multiGridPop', html_body)
        self.assertIn('5 000 000 ₽', html_body)

        r_304 = await client.get('/terminal', headers={'X-Terminal-Token': sub_tok, 'If-None-Match': etag})
        self.assertEqual(r_304.status, 304)
        self.assertEqual(len(await r_304.read()), 0)

        # 2) Screener detects CVD accumulation divergence + PDL liquidity sweep + 5,000,000 RUB profit projection
        scr = await (await client.get('/api/terminal/screener?cat=moex&tf=1H', headers={'X-Terminal-Token': sub_tok})).json()
        self.assertTrue(scr['ok'])
        self.assertGreaterEqual(len(scr['items']), 1)
        hit0 = scr['items'][0]
        self.assertIn('cvd_div', hit0['signals'])
        self.assertIn('sweep', hit0['signals'])
        self.assertEqual(hit0['deposit_rub'], 5_000_000.0)
        self.assertGreater(hit0['tp_profit_rub'], 0.0)

        # 3) Personal Telegram Alert creation & automatic trigger on price crossing
        al_res = await (await client.post(
            '/api/terminal/alerts',
            headers={'X-Terminal-Token': sub_tok},
            json={'symbol': 'MOEX:SBER', 'tf': '1H', 'condition': 'above', 'target_price': 215.0, 'note': 'Пробой 215'},
        )).json()
        self.assertTrue(al_res['ok'])
        self.assertEqual(len(al_res['alerts']), 1)

        # 4) 5,000,000 RUB Trade Diary: BOTH LONG and SHORT trades + exact ruble profit math!
        #    4a. Admin opens LONG on SBER at 200 -> TP 220 (+10% = +500,000 RUB), SL 190 (-5% = -250,000 RUB)
        tr_long_res = await (await client.post(
            '/api/terminal/trades',
            headers={'X-Terminal-Token': adm_tok},
            json={
                'symbol': 'MOEX:SBER', 'tf': '1H', 'direction': 'LONG',
                'entry_price': 200.0, 'tp_price': 220.0, 'sl_price': 190.0,
                'market_now': True, 'title': 'ЛОНГ Сбер от PDL', 'notify_club': True,
            },
        )).json()
        self.assertTrue(tr_long_res['ok'])
        self.assertEqual(tr_long_res['trade']['direction'], 'LONG')
        self.assertEqual(tr_long_res['trade']['deposit_rub'], 5_000_000.0)
        self.assertEqual(tr_long_res['trade']['status'], 'active')

        #    4b. Admin publishes Setup with embedded SHORT trade on SMLT at 300 -> TP 270 (+10% = +500,000 RUB), SL 315 (-5% = -250,000 RUB)
        pub_short_res = await (await client.post(
            '/api/terminal/setups',
            headers={'X-Terminal-Token': adm_tok},
            json={
                'symbol': 'MOEX:SMLT', 'tf': '1H', 'title': 'ШОРТ Самолёт от зоны продавца',
                'note': 'Разгрузка по CVD', 'drawings': [], 'indicators': {}, 'notify_club': False,
                'trade': {
                    'enabled': True, 'direction': 'SHORT', 'market_now': True,
                    'entry_price': 300.0, 'tp_price': 270.0, 'sl_price': 315.0, 'deposit_rub': 5_000_000.0,
                },
            },
        )).json()
        self.assertTrue(pub_short_res['ok'])
        self.assertEqual(pub_short_res['trade']['direction'], 'SHORT')

        # Advance market quotes: SBER hits 221 (triggers user alert >= 215 AND hits LONG TP 220 -> +500,000 RUB!)
        #                        SMLT drops to 269 (hits SHORT TP 270 -> +500,000 RUB!)
        self.bot.send_message.reset_mock()
        quote_state['MOEX:SBER'].update({'price': 221.0, 'high': 221.5, 'low': 200.0})
        quote_state['MOEX:SMLT'].update({'price': 269.0, 'high': 300.0, 'low': 268.5})

        trades_after = await (await client.get('/api/terminal/trades', headers={'X-Terminal-Token': sub_tok})).json()
        await asyncio.sleep(0.05)  # let async Telegram notification tasks complete
        summary = trades_after['trade_summary']
        self.assertEqual(summary['closed_count'], 2)
        self.assertEqual(summary['wins'], 2)
        self.assertEqual(summary['winrate_pct'], 100.0)
        self.assertAlmostEqual(summary['long_pnl_rub'], 500_000.0, places=2)
        self.assertAlmostEqual(summary['short_pnl_rub'], 500_000.0, places=2)
        self.assertAlmostEqual(summary['realized_pnl_rub'], 1_000_000.0, places=2)

        # User alert triggered and became inactive, and Telegram bot sent push messages!
        alerts_after = await (await client.get('/api/terminal/alerts', headers={'X-Terminal-Token': sub_tok})).json()
        self.assertEqual(len(alerts_after['alerts']), 0)
        self.assertTrue(self.bot.send_message.called)
        sent_texts = [c.args[1] for c in self.bot.send_message.call_args_list]
        self.assertTrue(any('Сработал будильник' in t for t in sent_texts))
        self.assertTrue(any('ТЕЙК-ПРОФИТ ВЗЯТ' in t and '+500 000 ₽' in t for t in sent_texts))

    async def test_tp1_breakeven_partial_net_fees_and_equity_curve(self):
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer
        from terminal import HUB_KEY, MarketHub, register_terminal_routes

        t0 = now() - 5 * 86400  # 5 days ago to verify multi-day SHORT carry math
        admin_tok = self.db.get_or_create_terminal_token(ADMIN, t0)
        quote_state = {
            'MOEX:SBER': {
                'symbol': 'MOEX:SBER', 'ticker': 'SBER', 'name': 'Сбербанк', 'short': 'SBER',
                'cat': 'moex', 'cat_label': 'Акции МосБиржи', 'currency': '₽', 'decimals': 2,
                'price': 250.0, 'change_pct': 1.0, 'high': 251.0, 'low': 249.0, 'turnover': 5e9,
            },
            'MOEX:LKOH': {
                'symbol': 'MOEX:LKOH', 'ticker': 'LKOH', 'name': 'ЛУКОЙЛ', 'short': 'LKOH',
                'cat': 'moex', 'cat_label': 'Акции МосБиржи', 'currency': '₽', 'decimals': 1,
                'price': 7000.0, 'change_pct': -1.0, 'high': 7020.0, 'low': 6980.0, 'turnover': 4e9,
            },
        }
        hub = MarketHub()
        hub.quotes_map = AsyncMock(side_effect=lambda: dict(quote_state))
        web_app = web.Application()
        register_terminal_routes(web_app, store=self.db, admin_id=ADMIN, bot_token='123:test', controller=self.app)
        web_app[HUB_KEY] = hub
        server = TestServer(web_app)
        client = TestClient(server)
        await client.start_server()
        self.addCleanup(client.close)

        # 1) Create 5,000,000 RUB LONG on SBER: Entry=250, TP1=262.5 (+5%), TP2=275 (+10%), SL=240
        r1 = await (await client.post(
            '/api/terminal/trades',
            headers={'X-Terminal-Token': admin_tok},
            json={
                'symbol': 'MOEX:SBER', 'tf': '1H', 'direction': 'LONG', 'market_now': True,
                'entry_price': 250.0, 'tp1_price': 262.5, 'tp_price': 275.0, 'sl_price': 240.0,
                'deposit_rub': 5_000_000, 'title': 'Лонг с TP1 + БУ', 'notify_club': True,
            },
        )).json()
        self.assertTrue(r1['ok'])
        tid_long = r1['trade']['id']

        # SBER reaches 263 -> hits TP1 (locks 50% = +125,000 RUB, moves SL to 250.0 Breakeven!)
        quote_state['MOEX:SBER'].update({'price': 263.0, 'high': 263.5, 'low': 255.0})
        after_tp1 = await (await client.get('/api/terminal/trades', headers={'X-Terminal-Token': admin_tok})).json()
        tr_sber = next(t for t in after_tp1['trade_summary']['trades'] if t['id'] == tid_long)
        self.assertEqual(tr_sber['status'], 'active')
        self.assertEqual(tr_sber['tp1_hit'], 1)
        self.assertEqual(tr_sber['be_moved'], 1)
        self.assertAlmostEqual(tr_sber['sl_price'], 250.0, places=2)
        self.assertAlmostEqual(tr_sber['rem_share'], 0.5, places=3)
        self.assertAlmostEqual(tr_sber['realized_part_rub'], 125_000.0, places=2)

        # SBER pulls back to 249.5 -> hits Breakeven SL (250.0), closing in profit ('tp' via be_after_tp1) with +125,000 RUB!
        quote_state['MOEX:SBER'].update({'price': 249.5, 'high': 255.0, 'low': 249.0})
        after_be = await (await client.get('/api/terminal/trades', headers={'X-Terminal-Token': admin_tok})).json()
        tr_sber_closed = next(t for t in after_be['trade_summary']['trades'] if t['id'] == tid_long)
        self.assertEqual(tr_sber_closed['status'], 'tp')
        self.assertAlmostEqual(tr_sber_closed['pnl_rub'], 125_000.0, places=2)

        # 2) Create 5,000,000 RUB SHORT on LKOH (backdated 4 days for overnight SHORT carry) + manual 50% partial lock
        tr_short = self.db.create_terminal_trade(
            ADMIN, 'MOEX:LKOH', '1H', 'SHORT', 7000.0, 6300.0, 7210.0,
            deposit_rub=5_000_000, current_price=7000.0, market_now=True, notify_club=False, at=t0,
        )
        quote_state['MOEX:LKOH'].update({'price': 6720.0, 'high': 6800.0, 'low': 6700.0})  # +4% in SHORT
        part_resp = await (await client.post(
            f'/api/terminal/trades/{tr_short["id"]}/partial',
            headers={'X-Terminal-Token': admin_tok},
            json={},
        )).json()
        self.assertTrue(part_resp['ok'])
        self.assertAlmostEqual(part_resp['trade']['realized_part_rub'], 100_000.0, places=2)  # 4% of 2.5M RUB
        self.assertAlmostEqual(part_resp['trade']['sl_price'], 7000.0, places=2)  # moved to БУ!

        # LKOH hits final SHORT TP 6300 (+10% on remaining 2.5M RUB = +250,000 RUB -> total +350,000 RUB!)
        quote_state['MOEX:LKOH'].update({'price': 6290.0, 'high': 6500.0, 'low': 6280.0})
        final_res = await (await client.get('/api/terminal/trades', headers={'X-Terminal-Token': admin_tok})).json()
        s = final_res['trade_summary']
        self.assertAlmostEqual(s['realized_pnl_rub'], 475_000.0, places=2)  # 125k LONG + 350k SHORT
        # Net PnL deducts broker turnover fees + multi-day overnight SHORT margin carry
        self.assertLess(s['net_realized_pnl_rub'], s['realized_pnl_rub'])
        self.assertGreater(s['total_fees_rub'], 8_000.0)
        self.assertGreaterEqual(len(s['equity_curve']), 3)
        self.assertEqual(len(s['by_ticker']), 2)
        self.assertEqual(s['by_ticker'][0]['ticker'], 'LKOH')

    async def test_api_trade_summary_uses_full_ledger_and_keeps_older_open_rows(self):
        t0 = now() - 7200
        active = self.db.create_terminal_trade(
            ADMIN, 'MOEX:SBER', '1H', 'LONG', 295.4, 320.0, 290.0,
            deposit_rub=10_000, current_price=295.4, market_now=True,
            fee_bps=0, carry_pct_day=0, at=t0,
        )
        for idx in range(61):
            opened = t0 + idx * 10
            trade = self.db.create_terminal_trade(
                ADMIN, 'MOEX:SBER', '1H', 'LONG', 295.4, 320.0, 290.0,
                deposit_rub=10_000, current_price=295.4, market_now=True,
                fee_bps=0, carry_pct_day=0, at=opened,
            )
            self.db.close_terminal_trade(trade['id'], 295.5, 'tp', opened + 5)

        self.assertEqual(len(self.db.list_terminal_trades(60)), 60)
        self.assertEqual(len(self.db.list_terminal_trades(None)), 62)
        client = await self._make_client()
        token = self.db.get_or_create_terminal_token(ADMIN, now())
        response = await client.get('/api/terminal/bootstrap', headers={'X-Terminal-Token': token})
        self.assertEqual(response.status, 200)
        summary = (await response.json())['trade_summary']
        self.assertEqual(summary['closed_count'], 61)
        self.assertEqual(summary['active_count'], 1)
        # Keep recent history bounded while never dropping an older still-open position.
        self.assertEqual(len(summary['trades']), 61)
        self.assertIn(active['id'], {trade['id'] for trade in summary['trades']})

    def test_net_and_gross_trade_metrics_are_consistent_and_separate(self):
        t0 = now() - 3600
        test_trades = (
            ('MOEX:SBER', 104.0, 400.0),   # +4,000 gross, -4,000 net
            ('MOEX:LKOH', 103.0, 100.0),   # +3,000 gross, +1,000 net
            ('MOEX:GAZP', 99.0, 100.0),    # -1,000 gross, -3,000 net
        )
        for idx, (symbol, close_price, fee_bps) in enumerate(test_trades):
            opened = t0 + idx * 10
            trade = self.db.create_terminal_trade(
                ADMIN, symbol, '1H', 'LONG', 100.0, 120.0, 90.0,
                deposit_rub=100_000, current_price=100.0, market_now=True,
                fee_bps=fee_bps, carry_pct_day=0, at=opened,
            )
            self.db.close_terminal_trade(trade['id'], close_price, 'closed', opened + 5)

        summary = self.db.summarize_terminal_trades(self.db.list_terminal_trades(None))
        self.assertEqual(summary['closed_count'], 3)
        self.assertEqual((summary['wins'], summary['losses']), (1, 2))
        self.assertEqual((summary['gross_wins'], summary['gross_losses']), (2, 1))
        self.assertAlmostEqual(summary['winrate_pct'], 33.3)
        self.assertAlmostEqual(summary['gross_winrate_pct'], 66.7)
        self.assertAlmostEqual(summary['realized_pnl_rub'], 6_000.0)
        self.assertAlmostEqual(summary['net_realized_pnl_rub'], -6_000.0)
        self.assertAlmostEqual(summary['gross_profit_factor'], 7.0)
        self.assertAlmostEqual(summary['net_profit_factor'], 0.14)
        self.assertAlmostEqual(summary['gross_max_drawdown_rub'], 1_000.0)
        self.assertAlmostEqual(summary['net_max_drawdown_rub'], 6_000.0)
        self.assertAlmostEqual(summary['max_drawdown_rub'], 6_000.0)
        self.assertEqual(summary['by_ticker'][0]['ticker'], 'SBER')
        self.assertEqual(summary['by_ticker_net'][0]['ticker'], 'LKOH')

    def test_tp2_requires_tp1_and_final_target_on_create_and_modify(self):
        with self.assertRaisesRegex(ValueError, 'TP2'):
            self.db.create_terminal_trade(
                ADMIN, 'MOEX:SBER', '1H', 'LONG', 100.0, 120.0, 90.0,
                current_price=100.0, market_now=True, tp2_price=110.0,
            )
        trade = self.db.create_terminal_trade(
            ADMIN, 'MOEX:SBER', '1H', 'LONG', 100.0, 120.0, 90.0,
            current_price=100.0, market_now=True,
            tp1_price=105.0, tp2_price=110.0,
        )
        with self.assertRaisesRegex(ValueError, 'TP2'):
            self.db.update_terminal_trade_levels(trade['id'], tp1_price=0.0)

    def test_stop_exit_status_uses_combined_realized_and_remaining_pnl(self):
        t0 = now() - 100
        for idx, (symbol, stop, expected_status, expected_pnl) in enumerate((
            ('MOEX:SBER', 95.0, 'tp', 2_500.0),
            ('MOEX:LKOH', 89.0, 'sl', -500.0),
        )):
            opened = t0 + idx * 10
            trade = self.db.create_terminal_trade(
                ADMIN, symbol, '1H', 'LONG', 100.0, 120.0, 90.0,
                deposit_rub=100_000, current_price=100.0, market_now=True,
                tp1_price=110.0, fee_bps=0, carry_pct_day=0, at=opened,
            )
            self.db.evaluate_active_trades({symbol: {'price': 111.0, 'high': 111.0, 'low': 105.0}}, opened + 1)
            after_tp1 = self.db.get_terminal_trade(trade['id'])
            self.assertEqual(after_tp1['tp1_hit'], 1)
            self.assertEqual(after_tp1['rem_share'], 0.5)
            self.db.update_terminal_trade_levels(trade['id'], sl_price=stop, at=opened + 2)
            self.db.evaluate_active_trades({symbol: {'price': stop - 1.0, 'high': 100.0, 'low': stop - 1.0}}, opened + 3)
            closed = self.db.get_terminal_trade(trade['id'])
            self.assertEqual(closed['status'], expected_status)
            self.assertAlmostEqual(closed['pnl_rub'], expected_pnl, places=2)

    async def test_closed_loss_diagnosis_reads_total_fees_key(self):
        client = await self._make_client()
        opened = now() - 3600
        trade = self.db.create_terminal_trade(
            ADMIN, 'MOEX:SBER', '1H', 'LONG', 100.0, 120.0, 90.0,
            deposit_rub=100_000, current_price=100.0, market_now=True,
            fee_bps=100.0, carry_pct_day=0, at=opened,
        )
        token = self.db.get_or_create_terminal_token(ADMIN, now())
        response = await client.post(
            f'/api/terminal/trades/{trade["id"]}/close',
            headers={'X-Terminal-Token': token},
            json={'close_price': 101.0},
        )
        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertGreater(payload['trade']['pnl_rub'], 0.0)
        self.assertTrue(payload['trade']['loss_reason'])
        self.assertLess(payload['trade_summary']['net_realized_pnl_rub'], 0.0)

    def test_mobile_viewport_and_dividend_warning_respect_notional(self):
        ui = UI_PATH.read_text(encoding='utf-8')
        self.assertIn('width=device-width,initial-scale=1,viewport-fit=cover', ui)
        self.assertNotIn('user-scalable=no', ui)
        self.assertIn('const dynNotional = dynMargin * dynLev;', ui)
        self.assertIn('(dynNotional / 5000000)', ui)
        self.assertIn('(effNotional / 5000000)', ui)

    async def test_orderbook_whales_live_showcase_and_channel_png_card(self):
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer
        from terminal import HUB_KEY, MarketHub, register_terminal_routes

        t0 = now()
        self.db.ensure_primary_channel(CHANNEL, 'Закрытый Клуб Акции', t0)
        self.bot.send_photo = AsyncMock()
        self.bot.get_me = AsyncMock(return_value=Obj(username='invest_club_bot'))

        # Seed one closed winning 5M RUB trade AND one active secret trade for Non-Subscriber Live Showcase test
        tr_closed = self.db.create_terminal_trade(
            ADMIN, 'MOEX:SBER', '1H', 'LONG', 250.0, 275.0, 242.0,
            deposit_rub=5_000_000, current_price=250.0, market_now=True, at=t0 - 7200,
        )
        self.db.close_terminal_trade(tr_closed['id'], 275.0, 'tp', t0 - 3600)
        self.db.create_terminal_trade(
            ADMIN, 'MOEX:SMLT', '1H', 'SHORT', 1400.0, 1260.0, 1450.0,
            deposit_rub=5_000_000, current_price=1400.0, market_now=True, at=t0 - 600,
        )

        # Item 6: Non-subscriber sees "📊 Результаты сделок клуба (Live)" button and verified stats WITHOUT leaking active SMLT!
        home_kb = self.app.home_keyboard()
        cb_all = [btn.callback_data for row in home_kb.inline_keyboard for btn in row]
        self.assertIn('u:live_results', cb_all)

        outsider_uid = 999111
        self.q.from_user = _mk_user(outsider_uid, 'guest')
        self.q.data = 'u:live_results'
        self.m.edit_text.reset_mock()
        await self.app.user_button(self.q)
        showcase_html = self.m.edit_text.call_args.args[0]
        self.assertIn('РЕАЛЬНЫЕ РЕЗУЛЬТАТЫ СДЕЛОК КЛУБА', showcase_html)
        self.assertIn('+500 000 ₽', showcase_html)
        self.assertIn('SBER', showcase_html)
        self.assertNotIn('SMLT', showcase_html)  # Secret active trade ticker is NEVER leaked to non-subscribers!
        self.assertIn('Прямо сейчас в работе ещё 1 сдел.', showcase_html)

        # Item 4 & 5: Whale Print Radar (>= 3M RUB) + L2 Orderbook Whale Wall ("Плита") + Item 7 PNG Channel Card
        hub = MarketHub(token_getter=lambda: 't.mock_ob_tok')

        async def _fake_tp(method: str, payload: dict, token: str | None = None):
            if method == 'InstrumentsService/Shares':
                return {'instruments': [{'ticker': 'SBER', 'classCode': 'TQBR', 'uid': 'uid-sber', 'lot': 10, 'currency': 'rub', 'name': 'Сбер'}]}
            if method == 'InstrumentsService/Futures':
                return {'instruments': []}
            if method == 'InstrumentsService/Indicatives':
                return {'instruments': []}
            if method == 'MarketDataService/GetOrderBook':
                return {
                    'bids': [
                        {'price': {'units': '280', 'nano': 0}, 'quantity': 200},
                        {'price': {'units': '279', 'nano': 500_000_000}, 'quantity': 250},
                        {'price': {'units': '279', 'nano': 0}, 'quantity': 18_000},  # 50.2M RUB WHALE WALL!
                    ],
                    'asks': [
                        {'price': {'units': '280', 'nano': 500_000_000}, 'quantity': 180},
                        {'price': {'units': '281', 'nano': 0}, 'quantity': 220},
                    ],
                }
            return {}

        hub._tinvest_post = _fake_tp
        hub.quotes_map = AsyncMock(return_value={
            'MOEX:SBER': {'symbol': 'MOEX:SBER', 'ticker': 'SBER', 'price': 280.0, 'decimals': 2, 'currency': '₽'},
        })

        # Verify Whale Print Radar captures >= 3,000,000 RUB prints and ignores small retail prints
        base_h = (1700000400 // 3600) * 3600
        sample_candles = [{'t': base_h, 'o': 279.0, 'h': 281.0, 'l': 278.5, 'c': 280.2, 'v': 30000.0}]
        sample_tape = [
            (base_h + 10, 'B', 500.0, 280.0, 140_000.0),        # retail 140k RUB -> ignored by whale radar
            (base_h + 50, 'B', 20000.0, 280.1, 5_602_000.0),    # 5.6M RUB WHALE BUY!
            (base_h + 120, 'S', 12000.0, 279.8, 3_357_600.0),   # 3.35M RUB WHALE SELL!
        ]
        hub._apply_trade_buckets_to_candles('MOEX:SBER', sample_tape, sample_candles, 3600)
        self.assertEqual(len(sample_candles[0]['whales']), 2)
        self.assertEqual(sample_candles[0]['whales'][0]['s'], 'B')
        self.assertGreaterEqual(sample_candles[0]['whales'][0]['v'], 5_600_000)

        admin_tok = self.db.get_or_create_terminal_token(ADMIN, t0)
        web_app = web.Application()
        register_terminal_routes(web_app, store=self.db, admin_id=ADMIN, bot_token='123:test', controller=self.app)
        web_app[HUB_KEY] = hub
        server = TestServer(web_app)
        client = TestClient(server)
        await client.start_server()
        self.addCleanup(client.close)

        ob_res = await (await client.get('/api/terminal/orderbook?symbol=MOEX:SBER&depth=20', headers={'X-Terminal-Token': admin_tok})).json()
        self.assertTrue(ob_res['ok'])
        self.assertEqual(ob_res['source'], 'tinvest')
        self.assertIsNotNone(ob_res['biggest_wall'])
        self.assertEqual(ob_res['biggest_wall']['p'], 279.0)
        self.assertTrue(any(b['wall'] for b in ob_res['bids']))

        # Verify pure-Python PNG fallback + auto-post to club Telegram channel
        png_fallback = self.app._render_setup_card_png('LONG', 320, 180)
        self.assertTrue(png_fallback.startswith(b'\x89PNG\r\n\x1a\n'))

        pub_ch_res = await (await client.post(
            '/api/terminal/setups',
            headers={'X-Terminal-Token': admin_tok},
            json={
                'symbol': 'MOEX:SBER', 'tf': '1H',
                'title': 'SBER: Крупная плита в стакане + кит +5.6 млн ₽',
                'note': 'Берём лонг от плиты 279 ₽ с TP1 и переводом в БУ',
                'drawings': [], 'indicators': {}, 'notify_club': False,
                'post_to_channels': True, 'channel_ids': [str(CHANNEL)],
                'trade': {
                    'enabled': True, 'direction': 'LONG', 'market_now': True,
                    'entry_price': 280.0, 'tp1_price': 287.0, 'tp_price': 294.0, 'sl_price': 276.0,
                    'deposit_rub': 5_000_000,
                },
            },
        )).json()
        self.assertTrue(pub_ch_res['ok'])
        await asyncio.sleep(0.08)
        self.bot.send_photo.assert_awaited_once()
        sent_call = self.bot.send_photo.call_args
        self.assertEqual(sent_call.args[0], CHANNEL)
        self.assertIn('ЛОНГ на 5 000 000 ₽', sent_call.kwargs['caption'])
        self.assertIn('TP1 (50% + БУ)', sent_call.kwargs['caption'])

    async def test_wave9_drag_modify_trade_levels_and_trailing_profit(self):
        client = await self._make_client()
        t_now = now()
        sub_uid = 6101
        self.db.save_user_profile(_mk_user(sub_uid, 'sub_drag'), t_now)
        self.db.grant(sub_uid, 30, t_now, actor=ADMIN)

        admin_tok = self.db.get_or_create_terminal_token(ADMIN, t_now)
        sub_tok = self.db.get_or_create_terminal_token(sub_uid, t_now)

        # Open an active 5,000,000 RUB LONG trade on MOEX:SMLT @ 1400
        tr = self.db.create_terminal_trade(
            ADMIN,
            'MOEX:SMLT',
            '1H',
            'LONG',
            1400.0,
            1540.0,
            1360.0,
            deposit_rub=5_000_000,
            tp1_price=1470.0,
            title='Самолет: разворот от зоны A+',
            market_now=True,
            current_price=1400.0,
            notify_club=True,
            at=t_now,
        )

        # Non-admin subscriber cannot modify club trade levels
        forbid = await client.post(
            f"/api/terminal/trades/{tr['id']}/modify",
            headers={'X-Terminal-Token': sub_tok},
            json={'sl_price': 1428.0},
        )
        self.assertEqual(forbid.status, 403)

        # Admin drags SL above entry (1400 -> 1428 = +2.0% = +100,000 RUB guaranteed profit!) and raises TP to 1568
        self.bot.send_message.reset_mock()
        mod_resp = await client.post(
            f"/api/terminal/trades/{tr['id']}/modify",
            headers={'X-Terminal-Token': admin_tok},
            json={'sl_price': 1428.0, 'tp_price': 1568.0, 'notify_club': True},
        )
        self.assertEqual(mod_resp.status, 200)
        mod_json = await mod_resp.json()
        self.assertTrue(mod_json['ok'])
        upd = mod_json['trade']
        self.assertEqual(upd['event'], 'modified')
        self.assertAlmostEqual(upd['sl_price'], 1428.0)
        self.assertAlmostEqual(upd['tp_price'], 1568.0)
        self.assertEqual(upd['be_moved'], 1)
        # 5,000,000 * (1428 - 1400) / 1400 = +100,000 RUB guaranteed!
        self.assertAlmostEqual(upd['sl_locked_rub'], 100_000.0, delta=10.0)

        await asyncio.sleep(0.08)
        self.bot.send_message.assert_awaited()
        sent_uids = [c.args[0] for c in self.bot.send_message.call_args_list]
        self.assertIn(sub_uid, sent_uids)
        msg_txt = self.bot.send_message.call_args_list[0].args[1]
        self.assertIn('СТОП ПОДТЯНУТ В ПЛЮС', msg_txt)
        self.assertIn('+100 000 ₽', msg_txt)

        # Verify SHORT trailing SL into ruble profit as well (entry 200 -> trailing SL 194 = +3% = +150,000 RUB)
        tr_short = self.db.create_terminal_trade(
            ADMIN,
            'MOEX:SBER',
            '1H',
            'SHORT',
            200.0,
            184.0,
            206.0,
            deposit_rub=5_000_000,
            tp1_price=192.0,
            market_now=True,
            current_price=200.0,
            at=t_now,
        )
        upd_sh = self.db.update_terminal_trade_levels(tr_short['id'], sl_price=194.0, at=t_now + 60)
        self.assertIsNotNone(upd_sh)
        self.assertEqual(upd_sh['be_moved'], 1)
        self.assertAlmostEqual(upd_sh['sl_locked_rub'], 150_000.0, delta=10.0)

    async def test_wave9_weekly_report_png_channels_and_lead_push(self):
        import struct

        t_now = now()
        self.db.ensure_primary_channel(CHANNEL, 'Закрытый Клуб Акции', t_now)
        lead_unpaid = 7101
        lead_expired = 7102
        paid_member = 7103
        self.db.save_user_profile(_mk_user(lead_unpaid, 'lead1'), t_now - 86400 * 5)
        self.db.start(lead_unpaid, t_now - 86400 * 5)
        self.db.save_user_profile(_mk_user(lead_expired, 'lead2'), t_now - 86400 * 40)
        self.db.start(lead_expired, t_now - 86400 * 40)
        self.db.grant(lead_expired, 7, t_now - 86400 * 30, actor=ADMIN)
        self.db.save_user_profile(_mk_user(paid_member, 'member1'), t_now - 86400 * 3)
        self.db.start(paid_member, t_now - 86400 * 3)
        self.db.grant(paid_member, 30, t_now, actor=ADMIN)

        # Create 2 closed winning club trades (LONG + SHORT) within the last 7 days
        t1 = self.db.create_terminal_trade(
            ADMIN, 'MOEX:SMLT', '1H', 'LONG', 1400.0, 1498.0, 1360.0,
            deposit_rub=5_000_000, market_now=True, current_price=1400.0, at=t_now - 86400 * 3,
        )
        self.db.close_terminal_trade(t1['id'], 1484.0, 'tp', t_now - 86400 * 2)

        t2 = self.db.create_terminal_trade(
            ADMIN, 'FORTS:USDRUBF', '4H', 'SHORT', 100.0, 96.0, 101.5,
            deposit_rub=5_000_000, market_now=True, current_price=100.0, at=t_now - 86400 * 2,
        )
        self.db.close_terminal_trade(t2['id'], 97.0, 'tp', t_now - 86400)

        rep = self.db.weekly_terminal_report(days=7, at=t_now)
        self.assertEqual(rep['closed_count'], 2)
        self.assertEqual(rep['wins'], 2)
        self.assertEqual(rep['winrate_pct'], 100.0)
        self.assertGreater(rep['gross_pnl_rub'], 400_000)
        self.assertGreater(rep['net_pnl_rub'], 390_000)
        self.assertIsNotNone(rep['best_trade'])

        png = self.app._render_weekly_report_png(rep)
        self.assertTrue(png.startswith(b'\x89PNG\r\n\x1a\n'))
        w, h = struct.unpack('>II', png[16:24])
        self.assertEqual((w, h), (840, 440))

        # 1) Post weekly PNG report to club channel(s)
        self.bot.send_photo = AsyncMock(return_value=Obj(photo=[Obj(file_id='WEEKLY_PHOTO_ID_1')]))
        sent_ch = await self.app.send_weekly_report_to_channels(days=7)
        self.assertEqual(sent_ch, 1)
        self.bot.send_photo.assert_awaited_once()
        self.assertEqual(self.bot.send_photo.call_args.args[0], CHANNEL)

        # 2) Push weekly PNG report to unpaid & expired leads (skipping active paid members & admin)
        self.bot.send_photo = AsyncMock(return_value=Obj(photo=[Obj(file_id='WEEKLY_PHOTO_ID_2')]))
        ok_leads = await self.app.push_weekly_report_to_leads(days=7)
        self.assertEqual(ok_leads, 2)
        pushed_uids = {c.args[0] for c in self.bot.send_photo.call_args_list}
        self.assertEqual(pushed_uids, {lead_unpaid, lead_expired})
        self.assertNotIn(paid_member, pushed_uids)

    async def test_wave9_derivative_sentiment_heatmap_and_bar_replay_ui(self):
        from unittest.mock import MagicMock
        from terminal import MarketHub

        client = await self._make_client()
        t_now = now()
        tok = self.db.get_or_create_terminal_token(ADMIN, t_now)

        # Verify /api/terminal/candles includes deriv_sentiment on non-poll load and omits on poll=1
        c_full = await (await client.get(
            '/api/terminal/candles?symbol=FORTS:USDRUBF&tf=1H',
            headers={'X-Terminal-Token': tok},
        )).json()
        self.assertTrue(c_full['ok'])
        self.assertIsNotNone(c_full.get('deriv_sentiment'))
        self.assertEqual(c_full['deriv_sentiment']['kind'], 'basis')
        self.assertIn('Контанго', c_full['deriv_sentiment']['label'])

        c_poll = await (await client.get(
            '/api/terminal/candles?symbol=FORTS:USDRUBF&tf=1H&poll=1',
            headers={'X-Terminal-Token': tok},
        )).json()
        self.assertTrue(c_poll['ok'])
        self.assertIsNone(c_poll.get('deriv_sentiment'))

        # Verify real MarketHub FORTS basis math:
        # 1) Perpetual SBERF (1x multiplier: 300.90 vs SBER 295.00 => +2.00% contango)
        # 2) Quarterly SRM7 (100x lot multiplier: 30090.0 / 100 = 300.90 vs SBER 295.00 => +2.00% contango)
        hub = MarketHub()
        self.addAsyncCleanup(hub.close)
        fake_sess = MagicMock()
        fake_resp = AsyncMock()
        fake_resp.status = 404
        fake_sess.get.return_value.__aenter__.return_value = fake_resp
        hub.session = AsyncMock(return_value=fake_sess)
        fake_qmap = {'MOEX:SBER': {'price': 295.0}}

        ds_sberf = await hub.get_derivative_sentiment('FORTS:SBERF', last_price=300.90, qmap=fake_qmap)
        self.assertIsNotNone(ds_sberf)
        self.assertEqual(ds_sberf['kind'], 'forts_basis')
        self.assertAlmostEqual(ds_sberf['value_pct'], 2.0, delta=0.05)
        self.assertEqual(ds_sberf['state'], 'hot_long')

        ds_srm7 = await hub.get_derivative_sentiment('FORTS:SRM7', last_price=30090.0, qmap=fake_qmap)
        self.assertIsNotNone(ds_srm7)
        self.assertEqual(ds_srm7['kind'], 'forts_basis')
        self.assertAlmostEqual(ds_srm7['value_pct'], 2.0, delta=0.05)
        self.assertEqual(ds_srm7['state'], 'hot_long')

        # Verify HTML UI carries Heatmap (with RU_SECTORS & SMLT), Bar Replay, and Drag-to-Modify
        ui_resp = await client.get('/terminal', headers={'X-Terminal-Token': tok})
        self.assertEqual(ui_resp.status, 200)
        html_txt = await ui_resp.text()
        for marker in ('openHeatmapBtn', 'heatmapModal', 'RU_SECTORS', 'SMLT', 'replayBtn', 'replayBar', 'commitTradeLevelModify', 'legDerivBadge'):
            self.assertIn(marker, html_txt)

    async def test_wave10_non_repainting_news_dump_rebound_engine(self):
        from terminal import MarketHub

        t0 = 1_760_000_000
        # Build calm 25-bar base around 200.0 with normal volume 1,000 (>= 30 total bars for screener)
        base_bars = [
            {'t': t0 + i * 3600, 'o': 200.0, 'h': 201.0, 'l': 199.2, 'c': 200.2, 'v': 1000.0}
            for i in range(25)
        ]
        # Sharp 5-bar bad-news waterfall crashing from 200.2 down to 180.0, followed by institutional CVD absorption turn at bar 29
        dump_and_turn = [
            {'t': t0 + 25 * 3600, 'o': 200.2, 'h': 200.4, 'l': 195.5, 'c': 196.0, 'v': 1800.0},
            {'t': t0 + 26 * 3600, 'o': 196.0, 'h': 196.2, 'l': 191.0, 'c': 191.5, 'v': 2200.0},
            {'t': t0 + 27 * 3600, 'o': 191.5, 'h': 191.8, 'l': 186.0, 'c': 186.4, 'v': 2600.0},
            # Climax stopping-volume bar hitting 180.0 with huge lower wick
            {'t': t0 + 28 * 3600, 'o': 186.4, 'h': 186.6, 'l': 180.0, 'c': 183.2, 'v': 4800.0, 'bv': 2100.0, 'sv': 2700.0, 'real_cvd': True},
            # Confirmed bullish absorption turn bar (bar index 29) + live forming bar (index 30)
            {'t': t0 + 29 * 3600, 'o': 183.1, 'h': 186.0, 'l': 181.8, 'c': 185.6, 'v': 4200.0, 'bv': 2850.0, 'sv': 1350.0, 'real_cvd': True},
            {'t': t0 + 30 * 3600, 'o': 185.6, 'h': 186.4, 'l': 185.0, 'c': 186.1, 'v': 900.0},
        ]

        # Step 1: Right when rebound starts, Line #1 locks at exact floor 180.0 with status='active'
        snap_start = base_bars + dump_and_turn
        ev_start = MarketHub.detect_waterfall_rebounds(snap_start)
        self.assertEqual(len(ev_start), 1)
        self.assertEqual(ev_start[0]['status'], 'active')
        self.assertEqual(ev_start[0]['start_idx'], 29)
        self.assertAlmostEqual(ev_start[0]['start_price'], 180.0)

        # Screener highlights this stock right now with 'panic_rebound'
        scr_hit = MarketHub._analyze_screener_candles(
            {'symbol': 'MOEX:SMLT', 'ticker': 'SMLT', 'name': 'Самолет', 'cat': 'moex', 'decimals': 2, 'change_pct': -6.8},
            snap_start,
            '1H',
        )
        self.assertIsNotNone(scr_hit)
        self.assertIn('panic_rebound', scr_hit['signals'])
        self.assertEqual(scr_hit['signal_event_ts']['panic_rebound'], t0 + 29 * 3600)

        # Step 2 (Scenario A): Rebound rallies to 193.5, then sellers absorb top -> Line #2 locks at 193.5 while Line #1 NEVER moves!
        bounce_and_top = snap_start[:-1] + [
            {'t': t0 + 30 * 3600, 'o': 185.6, 'h': 189.2, 'l': 185.2, 'c': 188.9, 'v': 2100.0},
            {'t': t0 + 31 * 3600, 'o': 188.9, 'h': 192.4, 'l': 188.5, 'c': 191.8, 'v': 1900.0},
            # Rejection & CVD sell exhaustion at 193.5 (closed bar 32) + forming bar 33
            {'t': t0 + 32 * 3600, 'o': 191.8, 'h': 193.5, 'l': 189.4, 'c': 189.8, 'v': 3400.0, 'bv': 900.0, 'sv': 2500.0, 'real_cvd': True},
            {'t': t0 + 33 * 3600, 'o': 189.8, 'h': 190.1, 'l': 188.0, 'c': 188.5, 'v': 800.0},
        ]
        ev_done = MarketHub.detect_waterfall_rebounds(bounce_and_top)
        self.assertEqual(len(ev_done), 1)
        self.assertEqual(ev_done[0]['start_idx'], 29)
        self.assertAlmostEqual(ev_done[0]['start_price'], 180.0)  # ZERO shift!
        self.assertEqual(ev_done[0]['status'], 'completed')
        self.assertAlmostEqual(ev_done[0]['end_price'], 193.5)    # Line #2 locked at exact peak!

        # Step 3 (Scenario B — ANTI-REPAINT PROOF): What if bad news continues and price crashes below 180.0 down to 170.0?
        # Line #1 at 180.0 MUST NOT disappear or slide down to 170.0 — it stays at 180.0 with status='broken'!
        continued_crash = snap_start[:-1] + [
            {'t': t0 + 30 * 3600, 'o': 185.6, 'h': 186.0, 'l': 177.5, 'c': 178.0, 'v': 5000.0},
            {'t': t0 + 31 * 3600, 'o': 178.0, 'h': 178.5, 'l': 171.0, 'c': 172.0, 'v': 5500.0},
            {'t': t0 + 32 * 3600, 'o': 172.0, 'h': 172.4, 'l': 169.5, 'c': 170.0, 'v': 4000.0},
            # Second genuine capitulation & turn lower down at 168.0
            {'t': t0 + 33 * 3600, 'o': 170.0, 'h': 170.2, 'l': 168.0, 'c': 169.4, 'v': 6200.0},
            {'t': t0 + 34 * 3600, 'o': 169.4, 'h': 173.0, 'l': 168.8, 'c': 172.5, 'v': 5800.0, 'bv': 4100.0, 'sv': 1700.0, 'real_cvd': True},
            {'t': t0 + 35 * 3600, 'o': 172.5, 'h': 173.4, 'l': 172.0, 'c': 173.1, 'v': 1100.0},
        ]
        ev_two = MarketHub.detect_waterfall_rebounds(continued_crash)
        self.assertEqual(len(ev_two), 2)
        # First line is STILL frozen at index 29, price 180.0, marked 'broken' (zero fake hindsight!)
        self.assertEqual(ev_two[0]['start_idx'], 29)
        self.assertAlmostEqual(ev_two[0]['start_price'], 180.0)
        self.assertEqual(ev_two[0]['status'], 'broken')
        # Second line is a brand-new separate active rebound at 168.0
        self.assertEqual(ev_two[1]['status'], 'active')
        self.assertAlmostEqual(ev_two[1]['start_price'], 168.0)

    async def test_wave10_rs_avwap_dividends_futoi_and_strategy_tilt_analytics(self):
        from terminal import MarketHub

        client = await self._make_client()
        t_now = now()
        tok = self.db.get_or_create_terminal_token(ADMIN, t_now)

        # 1) Item 3: Save & load persistent Anchored VWAP ('avwap') drawing
        avwap_draw = [{'id': 'd_avwap1', 'type': 'avwap', 'color': '#38bdf8', 'width': 2, 'dash': False, 'label': '', 'pts': [{'t': 1_760_010_800, 'p': 292.5}]}]
        sv = await (await client.post(
            '/api/terminal/drawings',
            headers={'X-Terminal-Token': tok},
            json={'symbol': 'MOEX:SBER', 'tf': '1H', 'drawings': avwap_draw},
        )).json()
        self.assertTrue(sv['ok'])
        loaded_c = await (await client.get('/api/terminal/candles?symbol=MOEX:SBER&tf=1H', headers={'X-Terminal-Token': tok})).json()
        self.assertEqual(loaded_c['user_drawings'][0]['type'], 'avwap')

        # 2) Item 1 + Item 4 + Item 6: RS vs IMOEX, Dividend 5M RUB SHORT guard, and FUTOI Юрлица vs Физлица
        hub = MarketHub()
        self.addAsyncCleanup(hub.close)
        hub._futoi_snapshot_map = AsyncMock(return_value={
            'SI': {
                'ticker': 'SI',
                'date': '2026-11-27',
                'FIZ': {'pos': 420_000, 'long': 610_000, 'short': 190_000, 'long_num': 39000, 'short_num': 11000},
                'YUR': {'pos': -420_000, 'long': 280_000, 'short': 700_000, 'long_num': 45, 'short_num': 92},
            },
        })
        futoi = await hub.get_futoi_breakdown('USDRUBF', 'SI')
        self.assertIsNotNone(futoi)
        self.assertAlmostEqual(futoi['fiz_long_pct'], 78.0, delta=0.2)
        self.assertEqual(futoi['yur_bias'], 'ШОРТ')
        self.assertEqual(futoi['state'], 'crowd_long')

        soon_ts = int(t_now + 5 * 86400)
        hub._ru_dividend_calendar = AsyncMock(return_value={
            'LKOH': [{
                'kind': 'dividend', 'ticker': 'LKOH', 'period': '3кв 2026',
                'div_rub': 535.0, 'yield_pct': 9.05,
                'last_buy_date': '2026-12-08', 'last_buy_ru': '08.12.2026',
                'record_date_ru': '09.12.2026', 'ts': soon_ts,
            }],
        })
        divs = await hub.get_corporate_events('MOEX:LKOH', last_price=5911.5)
        self.assertEqual(len(divs), 1)
        self.assertTrue(divs[0]['warn'])
        # 5,000,000 * 535 / 5911.5 ~= 452,508 RUB dividend write-off warning for SHORT!
        self.assertAlmostEqual(divs[0]['short_writeoff_rub'], 452_508.0, delta=500.0)

        # 3) Item 7: Strategy Tag Breakdown ('panic_rebound', 'aplus_ob'), Session Breakdown & Anti-Tilt Guard
        tr1 = self.db.create_terminal_trade(
            ADMIN, 'MOEX:SMLT', '1H', 'LONG', 1300.0, 1430.0, 1260.0,
            deposit_rub=5_000_000, market_now=True, current_price=1300.0,
            setup_tag='panic_rebound', title='Выкуп пролива SMLT', at=t_now - 7200,
        )
        self.db.close_terminal_trade(tr1['id'], 1391.0, 'tp', t_now - 5400)  # +350,000 RUB win

        # Two consecutive stop-losses today -> triggers Anti-Tilt Guard!
        tr2 = self.db.create_terminal_trade(
            ADMIN, 'MOEX:SBER', '1H', 'LONG', 290.0, 305.0, 284.2,
            deposit_rub=5_000_000, market_now=True, current_price=290.0,
            setup_tag='aplus_ob', at=t_now - 3600,
        )
        self.db.close_terminal_trade(tr2['id'], 284.2, 'sl', t_now - 2400)  # -100,000 RUB loss

        tr3 = self.db.create_terminal_trade(
            ADMIN, 'MOEX:YDEX', '1H', 'SHORT', 4000.0, 3800.0, 4080.0,
            deposit_rub=5_000_000, market_now=True, current_price=4000.0,
            setup_tag='liq_sweep', at=t_now - 1800,
        )
        self.db.close_terminal_trade(tr3['id'], 4080.0, 'sl', t_now - 600)   # -100,000 RUB loss

        summary = self.db.summarize_terminal_trades(self.db.list_terminal_trades(50))
        self.assertGreaterEqual(len(summary['by_tag']), 3)
        self.assertEqual(summary['by_tag'][0]['tag'], 'panic_rebound')
        self.assertGreater(summary['by_tag'][0]['net_pnl_rub'], 340_000)
        self.assertTrue(summary['tilt_guard']['triggered'])
        self.assertEqual(summary['tilt_guard']['loss_streak'], 2)

        # Verify UI markers for Wave 10
        ui_html = await (await client.get('/terminal', headers={'X-Terminal-Token': tok})).text()
        for m in ('toggleReboundBtn', 'computeWaterfallRebounds', 'data-tool="avwap"', 'legRsBadge', 'legCorpBadge', 'trCorpWarnBox', 'trTiltBanner', 'trModalTag'):
            self.assertIn(m, ui_html)

    async def test_full_codebase_audit_regressions(self):
        import inspect
        import re
        import time
        from datetime import datetime, timedelta, timezone
        from postgres_store import PostgresStore
        from storage import SCHEMA
        from terminal import MarketHub

        # 1) Every getElementById(...) in terminal_ui.html must resolve to a static or dynamic HTML id
        with open(os.path.join(os.path.dirname(__file__), 'terminal_ui.html'), encoding='utf-8') as f_ui:
            html_src = f_ui.read()
        sm = re.search(r'<script>(.*)</script>', html_src, re.S)
        self.assertIsNotNone(sm)
        all_defined_ids = set(re.findall(r'\bid=["\']([^"\'${}]+)["\']', html_src))
        referenced_ids = set(re.findall(r'getElementById\(\s*[\'"]([^\'"]+)[\'"]\s*\)', sm.group(1)))
        self.assertEqual(referenced_ids - all_defined_ids, set())

        # 2) Store preserves string _smcPreset and clean default indicators
        def_prefs = self.db.get_terminal_prefs(999123)
        self.assertTrue(def_prefs['indicators']['panicRebound'])
        self.assertFalse(def_prefs['indicators']['ema20'])
        self.db.save_terminal_prefs(999123, indicators={'panicRebound': True, '_smcPreset': 'Только A+'})
        reloaded = self.db.get_terminal_prefs(999123)
        self.assertEqual(reloaded['indicators'].get('_smcPreset'), 'Только A+')

        # 3) T-Invest GetDividends fallback uses module _q_to_float without AttributeError
        hub = MarketHub(token_getter=lambda: 't.fake_test_token', store_getter=lambda: self.db)
        self.addAsyncCleanup(hub.close)
        hub.current_tinvest_token()  # prime token state before seeding test cache
        hub._cache['ru:dividends:cal'] = (time.monotonic(), {})
        hub._cache['tinvest:catalog'] = (time.monotonic(), {'shares': {'SMLT': {'uid': 'uid-smlt'}}, 'futures': {}, 'indices': {}})
        fut_date = (datetime.now(timezone.utc) + timedelta(days=6)).strftime('%Y-%m-%dT00:00:00Z')

        async def fake_ti_post(method, _payload, token=None):
            if 'GetDividends' in method:
                return {'dividends': [{'dividendNet': {'units': '85', 'nano': 500000000}, 'lastBuyDate': fut_date, 'yieldValue': {'units': '7', 'nano': 0}}]}
            return {}

        hub._tinvest_post = fake_ti_post
        evs = await hub.get_corporate_events('MOEX:SMLT', last_price=1200.0)
        self.assertEqual(len(evs), 1)
        self.assertAlmostEqual(evs[0]['div_rub'], 85.5)
        self.assertGreater(evs[0]['short_writeoff_rub'], 350_000)

        # 4) PostgresStore._sync_sequences covers every AUTOINCREMENT table in SCHEMA
        auto_tbls = [
            m.group(1) for m in re.finditer(r'CREATE TABLE IF NOT EXISTS (\w+)\s*\((.*?)\);', SCHEMA, re.S)
            if 'AUTOINCREMENT' in m.group(2)
        ]
        sync_src = inspect.getsource(PostgresStore._sync_sequences)
        for tbl in auto_tbls:
            self.assertIn(f"'{tbl}'", sync_src)

        # 5) Persistent Neon/SQLite terminal_market_cache + Stale-While-Revalidate instant restart hydration
        sample_bars = [{'t': 1700000000 + i * 3600, 'o': 280.0, 'h': 282.0, 'l': 279.0, 'c': 281.0, 'v': 1000.0} for i in range(40)]
        self.db.save_market_cache('candles:iss:MOEX:SBER:1H', sample_bars, at=int(time.time()) - 25)
        cold_hub = MarketHub(store_getter=lambda: self.db)
        self.addAsyncCleanup(cold_hub.close)
        # Even if upstream network were slow, SWR serves persisted Neon snapshot in < 50ms immediately
        async def slow_moex(*_a, **_kw):
            await asyncio.sleep(2.0)
            return sample_bars
        cold_hub._candles_moex = slow_moex
        t_start = time.perf_counter()
        instant_bars = await cold_hub.get_candles('MOEX:SBER', '1H')
        elapsed_ms = (time.perf_counter() - t_start) * 1000.0
        self.assertEqual(len(instant_bars), 40)
        self.assertLess(elapsed_ms, 150.0)

        # 6) Trading, live polling, and screener (allow_stale=False) strictly bypass stale cache & fetch live prices
        fresh_bars = [{'t': 1700000000 + i * 3600, 'o': 294.0, 'h': 296.0, 'l': 293.0, 'c': 295.0, 'v': 2000.0} for i in range(40)]
        async def fast_live_moex(*_a, **_kw):
            return fresh_bars
        cold_hub2 = MarketHub(store_getter=lambda: self.db)
        self.addAsyncCleanup(cold_hub2.close)
        self.db.save_market_cache('candles:iss:MOEX:GAZP:1H', sample_bars, at=int(time.time()) - 120)
        cold_hub2._candles_moex = fast_live_moex
        live_only = await cold_hub2.get_candles('MOEX:GAZP', '1H', allow_stale=False)
        self.assertAlmostEqual(live_only[-1]['c'], 295.0, places=2)

        # 7) Commodity futures classification (Золото, Какао, Нефть, Газ, Пшеница РФ, Бензин РФ) & UI horizontal mouse scroll
        from terminal import _classify_forts_contract
        for tk, sh, ac, expect_word in (
            ('GDZ6', 'GOLD-12.26', 'GOLD', 'Золото'),
            ('GLDRUBF', 'GLDRUBF', 'GLDRUBF', 'Золото РФ'),
            ('CCG7', 'COCOA-2.27', 'COCOA', 'Какао'),
            ('BRZ6', 'BR-12.26', 'BR', 'Нефть Brent'),
            ('NGZ6', 'NG-12.26', 'NG', 'Природный газ'),
            ('W4X6', 'WHEAT-11.26', 'WHEAT', 'Пшеница РФ'),
            ('92X6', 'AI92-11.26', 'AI92', 'Бензин АИ-92'),
        ):
            nm_out, is_comm, prio = _classify_forts_contract(tk, sh, '', ac)
            self.assertTrue(is_comm, f'{tk} must be tagged is_commodity=True')
            self.assertIn(expect_word, nm_out)
            self.assertGreaterEqual(prio, 80)
        from terminal import UI_PATH
        ui_txt = UI_PATH.read_text(encoding='utf-8')
        self.assertIn('data-wcat="commodity"', ui_txt)
        self.assertIn('bindMouseHScroll', ui_txt)
        for req_id in (
            'repPendBuyBtn', 'repPendSellBtn', 'repLevelsBtn', 'repCancelPendBtn',
            'repLevelsPop', 'repInpEntry', 'repInpTp', 'repInpSl',
            'mobileBottomNav', 'mobQuickTradeBar', 'mobQuickLongBtn', 'mobQuickShortBtn', 'mobCloseDrawerBtn',
        ):
            self.assertIn(f'id="{req_id}"', ui_txt)
        self.assertIn('function evaluateReplayCandle', ui_txt)
        self.assertIn('function createReplayOrder', ui_txt)
        self.assertIn('function openChartCtxAt', ui_txt)

    def test_dual_neon_sharded_cvd_and_market_cache(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp2:
            shard2 = Store(os.path.join(tmp2, 'neon2.db'))
            try:
                # Data already stored before the batch: s_sec lives on shard2, s_pri lives on primary.
                # Placement is sticky, so the new bars must follow the existing data.
                self.db.attach_secondary_market_store(shard2, node_label='DATABASE_URL_2')
                s_sec, s_pri = 'MOEX:SYM_SEC', 'MOEX:SYM_PRI'
                shard2._save_cvd_bars_local([(s_sec, 3600, 1700000000, 120.0, 80.0, 50.0, -10.0)], 1700000100)
                self.db._save_cvd_bars_local([(s_pri, 3600, 1700000000, 90.0, 60.0, 40.0, -5.0)], 1700000100)

                saved = self.db.save_cvd_bars_batch([
                    (s_pri, 3600, 1700003600, 300.0, 100.0, 210.0, -5.0),
                    (s_sec, 3600, 1700003600, 500.0, 250.0, 280.0, -20.0),
                ], at=1700003700)
                self.assertEqual(saved, 2)

                self.assertEqual(len(shard2.all('SELECT * FROM terminal_cvd_bars WHERE symbol=?', s_sec)), 2)
                self.assertEqual(len(shard2.all('SELECT * FROM terminal_cvd_bars WHERE symbol=?', s_pri)), 0)
                self.assertEqual(len(self.db.all('SELECT * FROM terminal_cvd_bars WHERE symbol=?', s_pri)), 2)

                # Reads merge all pinned nodes for the symbol
                merged = self.db.load_cvd_bars(s_sec, 3600, 1699999000, 1700005000)
                self.assertEqual(merged[1700000000]['bv'], 120.0)
                self.assertEqual(merged[1700003600]['bv'], 500.0)

                # Market cache: pinned to the node that already holds it
                k_sec, k_pri = 'candles:SYM_SEC:1H', 'candles:SYM_PRI:1H'
                shard2._save_market_cache_local(k_sec, '[{"c":1}]', 1700000000, 160)
                self.db.save_market_cache(k_sec, [{'c': 101}])
                self.db.save_market_cache(k_pri, [{'c': 202}])
                self.assertEqual(shard2.one('SELECT COUNT(*) AS c FROM terminal_market_cache WHERE cache_key=?', k_sec)['c'], 1)
                self.assertEqual(self.db.one('SELECT COUNT(*) AS c FROM terminal_market_cache WHERE cache_key=?', k_pri)['c'], 1)
                self.assertEqual(self.db.load_market_cache(k_sec)[0], [{'c': 101}])
                self.assertEqual(self.db.load_market_cache(k_pri)[0], [{'c': 202}])
                all_keys = {k for k, _, _ in self.db.load_all_market_cache()}
                self.assertIn(k_sec, all_keys)
                self.assertIn(k_pri, all_keys)
            finally:
                self.db._market_shard_store = None
                shard2.close()

    async def test_strict_token_login_logout_and_url_scrub(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp2:
            shard2 = Store(os.path.join(tmp2, 'neon2.db'))
            try:
                # Find one symbol that hashes to shard 1 (secondary DB) and one to shard 0 (primary DB)
                syms = [f'MOEX:SYM{i}' for i in range(20)]
                self.db.attach_secondary_market_store(shard2)
                s_sec = next(s for s in syms if self.db._market_shard_for_key(s) is shard2)
                s_pri = next(s for s in syms if self.db._market_shard_for_key(s) is self.db)

                # Pre-populate legacy bar on primary DB #1 BEFORE sharded writes
                self.db._save_cvd_bars_local([(s_sec, 3600, 1700000000, 120.0, 80.0, 50.0, -10.0)], 1700000100)

                # Write batch across both DBs
                saved = self.db.save_cvd_bars_batch([
                    (s_pri, 3600, 1700003600, 300.0, 100.0, 210.0, -5.0),
                    (s_sec, 3600, 1700003600, 500.0, 250.0, 280.0, -20.0),
                ], at=1700003700)
                self.assertEqual(saved, 2)

                # Verify physical distribution: s_sec landed on shard2, s_pri landed on primary
                self.assertEqual(len(shard2.all('SELECT * FROM terminal_cvd_bars WHERE symbol=?', s_sec)), 1)
                self.assertEqual(len(shard2.all('SELECT * FROM terminal_cvd_bars WHERE symbol=?', s_pri)), 0)

                # Verify dual-read merges legacy bar from DB #1 + new bar from DB #2 seamlessly!
                merged = self.db.load_cvd_bars(s_sec, 3600, 1699999000, 1700005000)
                self.assertIn(1700000000, merged)
                self.assertIn(1700003600, merged)
                self.assertEqual(merged[1700000000]['bv'], 120.0)
                self.assertEqual(merged[1700003600]['bv'], 500.0)

                # Verify sharded market cache writes & loads across both DBs
                k_sec = next(f'candles:{s}:1H' for s in syms if self.db._market_shard_for_key(f'candles:{s}:1H') is shard2)
                k_pri = next(f'candles:{s}:1H' for s in syms if self.db._market_shard_for_key(f'candles:{s}:1H') is self.db)
                self.db.save_market_cache(k_sec, [{'c': 101}])
                self.db.save_market_cache(k_pri, [{'c': 202}])
                self.assertEqual(self.db.load_market_cache(k_sec)[0], [{'c': 101}])
                self.assertEqual(self.db.load_market_cache(k_pri)[0], [{'c': 202}])
                all_keys = {k for k, _, _ in self.db.load_all_market_cache()}
                self.assertIn(k_sec, all_keys)
                self.assertIn(k_pri, all_keys)
            finally:
                self.db._market_shard_store = None
                shard2.close()

    async def test_strict_token_login_logout_and_url_scrub(self):
        from terminal import register_terminal_routes, HUB_KEY, MarketHub, UI_PATH
        t0 = now()
        sub_uid = 9090
        self.db.grant(sub_uid, 30, t0)
        tok = self.db.get_or_create_terminal_token(sub_uid, t0)

        web_app = web.Application()
        register_terminal_routes(web_app, store=self.db, admin_id=ADMIN, bot_token='123:test')
        hub = MarketHub(store_getter=lambda: self.db)
        web_app[HUB_KEY] = hub

        # Separate TestClients simulate 4 distinct physical devices (separate cookie jars)
        server = TestServer(web_app)
        await server.start_server()
        try:
            async with TestClient(server) as dev1, TestClient(server) as dev2, TestClient(server) as dev3, TestClient(server) as friend4:
                # 1. Opening /terminal or even /terminal?t=... ALWAYS shows Key Gate (403) first!
                r_no_tok = await dev1.get('/terminal')
                self.assertEqual(r_no_tok.status, 403)
                html_denied = await r_no_tok.text()
                self.assertIn('id="tokForm"', html_denied)
                self.assertIn('Войти по ключу', html_denied)
                r_ready_url = await dev1.get(f'/terminal?t={tok}')
                self.assertEqual(r_ready_url.status, 403)

                # 2. Invalid key -> 403
                r_bad = await dev1.post('/api/terminal/login', json={'token': '9090.wrongsecret', 'device_id': 'dev_111111111111'})
                self.assertEqual(r_bad.status, 403)

                # 3. Devices 1, 2, 3 succeed (1/3, 2/3, 3/3) + unlock ticket works strictly ONCE
                for idx_d, (cli, did) in enumerate([
                    (dev1, 'dev_111111111111'),
                    (dev2, 'dev_222222222222'),
                    (dev3, 'dev_333333333333'),
                ], start=1):
                    r_ok = await cli.post('/api/terminal/login', json={'token': tok, 'device_id': did})
                    self.assertEqual(r_ok.status, 200)
                    d_json = await r_ok.json()
                    self.assertEqual(d_json['devices_used'], idx_d)
                    r_page = await cli.get(f'/terminal?unlock={d_json["unlock"]}')
                    self.assertEqual(r_page.status, 200)
                    # Page reload (F5) on bound device remembers login via HttpOnly cookie, while spent ?unlock= is rejected!
                    r_reopen = await cli.get('/terminal')
                    self.assertEqual(r_reopen.status, 200)
                    r_reuse = await cli.get(f'/terminal?unlock={d_json["unlock"]}')
                    self.assertEqual(r_reuse.status, 403)

                # Explicit logout clears remembered cookie -> /terminal asks for key again (403)
                r_logout = await dev2.post('/api/terminal/logout')
                self.assertEqual(r_logout.status, 200)
                r_after_logout = await dev2.get('/terminal')
                self.assertEqual(r_after_logout.status, 403)
                # Re-login on dev2 restores remembered session (still 3/3 devices)
                r_dev2_re = await dev2.post('/api/terminal/login', json={'token': tok, 'device_id': 'dev_222222222222'})
                self.assertEqual(r_dev2_re.status, 200)

                # Re-entering key on ALREADY bound Device #1 still succeeds (stays 3/3)!
                r_dev1_again = await dev1.post('/api/terminal/login', json={'token': tok, 'device_id': 'dev_111111111111'})
                self.assertEqual(r_dev1_again.status, 200)
                self.assertEqual((await r_dev1_again.json())['devices_used'], 3)

                # 4. 4th Device (friend without subscription) is HARD BLOCKED (403 device_limit)!
                r_friend = await friend4.post('/api/terminal/login', json={'token': tok, 'device_id': 'dev_444444444444'})
                self.assertEqual(r_friend.status, 403)
                self.assertEqual((await r_friend.json())['error'], 'device_limit')
                r_friend_api = await friend4.get('/api/terminal/bootstrap', headers={'X-Terminal-Token': tok, 'X-Device-Id': 'dev_444444444444'})
                self.assertEqual(r_friend_api.status, 403)
                self.assertEqual((await r_friend_api.json())['error'], 'device_limit')

                # 5. Rotating key in bot resets all 3 devices (0/3) and immediately revokes remembered cookies!
                new_tok = self.db.get_or_create_terminal_token(sub_uid, t0 + 50, rotate=True)
                self.assertEqual(self.db.count_terminal_devices(sub_uid), 0)
                r_stale_cookie = await dev1.get('/terminal')
                self.assertEqual(r_stale_cookie.status, 403)
                r_old_key = await dev1.post('/api/terminal/login', json={'token': tok, 'device_id': 'dev_111111111111'})
                self.assertEqual(r_old_key.status, 403)
                r_new_dev = await friend4.post('/api/terminal/login', json={'token': new_tok, 'device_id': 'dev_444444444444'})
                self.assertEqual(r_new_dev.status, 200)
                self.assertEqual((await r_new_dev.json())['devices_used'], 1)
        finally:
            await server.close()

        ui_txt = UI_PATH.read_text(encoding='utf-8')
        self.assertIn("cleanUrl.searchParams.delete('unlock')", ui_txt)
        self.assertIn('id="logoutTermBtn"', ui_txt)
        self.assertIn("sessionStorage.setItem('cv_auto_relogin_tried', '1')", ui_txt)
        self.assertIn("try { localStorage.removeItem('tv_club_tok'); } catch (_) {}", ui_txt)
        self.assertIn('hotkeysEnabled: false', ui_txt)
        self.assertIn('id="hotkeysToggleBtn" aria-pressed="false"', ui_txt)

    async def test_owner_20m_5m_vs_subscriber_demo_account_and_mobile_top_chart(self):
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer
        from terminal import HUB_KEY, UI_PATH, register_terminal_routes

        t0 = now()
        sub1_uid = 31001
        sub2_uid = 31002
        self.db.grant(sub1_uid, 30, t0)
        self.db.grant(sub2_uid, 30, t0)

        owner_key = self.db.get_or_create_terminal_token(ADMIN, t0)
        sub1_key = self.db.get_or_create_terminal_token(sub1_uid, t0)
        sub2_key = self.db.get_or_create_terminal_token(sub2_uid, t0)

        quote_state = {
            'MOEX:SMLT': {'symbol': 'MOEX:SMLT', 'ticker': 'SMLT', 'cat': 'moex', 'price': 850.0, 'high': 855.0, 'low': 845.0},
            'MOEX:SBER': {'symbol': 'MOEX:SBER', 'ticker': 'SBER', 'cat': 'moex', 'price': 300.0, 'high': 302.0, 'low': 298.0},
        }

        class DummyHub:
            async def quotes_map(self):
                return dict(quote_state)
            async def all_instruments(self):
                return list(quote_state.values())
            def current_tinvest_token(self):
                return ''

        self.app.notify_trade_event = AsyncMock()
        app = web.Application()
        app[HUB_KEY] = DummyHub()
        register_terminal_routes(app, self.db, ADMIN, '123456:TEST_BOT_TOKEN', controller=self.app)
        server = TestServer(app)
        await server.start_server()
        try:
            async with TestClient(server) as client:
                # 1. Key-based detection on bootstrap: Owner gets 20M account with customizable order size; Subscriber gets isolated Demo Account
                b_owner = await (await client.get('/api/terminal/bootstrap', headers={'X-Terminal-Token': owner_key, 'X-Device-Id': 'dev_owner_01'})).json()
                self.assertEqual(b_owner['account_mode'], 'owner')
                self.assertEqual(b_owner['account_config']['starting_balance_rub'], 20_000_000.0)
                self.assertEqual(b_owner['account_config']['default_order_rub'], 5_000_000.0)
                self.assertEqual(b_owner['account_config']['fixed_order_rub'], 0.0)
                self.assertEqual(b_owner['trade_summary']['starting_balance_rub'], 20_000_000.0)
                self.assertIsNone(b_owner['demo_trade_summary'])

                # Owner cannot switch to demo account
                r_own_demo = await client.post('/api/terminal/demo-account', headers={'X-Terminal-Token': owner_key, 'X-Device-Id': 'dev_owner_01'}, json={'starting_balance_rub': 50_000})
                self.assertEqual(r_own_demo.status, 400)

                # Owner opens trade with custom position size (123,456 RUB instead of fixed 5M)
                own_tr_res = await (await client.post(
                    '/api/terminal/trades',
                    headers={'X-Terminal-Token': owner_key, 'X-Device-Id': 'dev_owner_01'},
                    json={
                        'symbol': 'MOEX:SMLT', 'tf': '4H', 'direction': 'LONG',
                        'entry_price': 850.0, 'tp1_price': 892.5, 'tp_price': 935.0, 'sl_price': 820.0,
                        'deposit_rub': 123_456.0, 'market_now': True, 'notify_club': True,
                    },
                )).json()
                self.assertTrue(own_tr_res['ok'])
                owner_trade_id = own_tr_res['trade']['id']
                self.assertEqual(own_tr_res['trade']['deposit_rub'], 123_456.0)
                self.assertEqual(own_tr_res['trade']['is_demo'], 0)

                # 2. Subscriber #1 key -> Demo mode, sets custom balance (from 10,000 to 500,000,000 RUB)
                b_sub1 = await (await client.get('/api/terminal/bootstrap', headers={'X-Terminal-Token': sub1_key, 'X-Device-Id': 'dev_sub1_01'})).json()
                self.assertEqual(b_sub1['account_mode'], 'demo')
                self.assertIsNotNone(b_sub1['demo_trade_summary'])

                # Out-of-bounds demo balances (<10k or >500M) rejected
                r_low = await client.post('/api/terminal/demo-account', headers={'X-Terminal-Token': sub1_key, 'X-Device-Id': 'dev_sub1_01'}, json={'starting_balance_rub': 5_000})
                self.assertEqual(r_low.status, 400)
                r_high = await client.post('/api/terminal/demo-account', headers={'X-Terminal-Token': sub1_key, 'X-Device-Id': 'dev_sub1_01'}, json={'starting_balance_rub': 600_000_000})
                self.assertEqual(r_high.status, 400)

                # Valid custom Demo balance (e.g. 50,000,000 RUB, up to 500,000,000 RUB)
                r_set50m = await (await client.post(
                    '/api/terminal/demo-account',
                    headers={'X-Terminal-Token': sub1_key, 'X-Device-Id': 'dev_sub1_01'},
                    json={'starting_balance_rub': 50_000_000},
                )).json()
                self.assertTrue(r_set50m['ok'])
                self.assertEqual(r_set50m['account_config']['starting_balance_rub'], 50_000_000.0)

                # Subscriber #1 CANNOT enter above their 50M demo account (e.g. 80M -> 400)
                r_over_dep = await client.post(
                    '/api/terminal/trades',
                    headers={'X-Terminal-Token': sub1_key, 'X-Device-Id': 'dev_sub1_01'},
                    json={'symbol': 'MOEX:SBER', 'tf': '1H', 'direction': 'LONG', 'entry_price': 300.0, 'tp_price': 330.0, 'sl_price': 285.0, 'deposit_rub': 80_000_000, 'market_now': True},
                )
                self.assertEqual(r_over_dep.status, 400)

                # Subscriber #1 opens a custom 2,500,000 RUB Demo SHORT trade (notify_club forced False, zero club spam!)
                self.app.notify_trade_event.reset_mock()
                sub1_tr_res = await (await client.post(
                    '/api/terminal/trades',
                    headers={'X-Terminal-Token': sub1_key, 'X-Device-Id': 'dev_sub1_01'},
                    json={
                        'symbol': 'MOEX:SBER', 'tf': '1H', 'direction': 'SHORT',
                        'entry_price': 300.0, 'tp_price': 270.0, 'sl_price': 312.0,
                        'deposit_rub': 2_500_000, 'market_now': True, 'notify_club': True,
                    },
                )).json()
                self.assertTrue(sub1_tr_res['ok'])
                demo_tid = sub1_tr_res['trade']['id']
                self.assertEqual(sub1_tr_res['trade']['is_demo'], 1)
                self.assertEqual(sub1_tr_res['trade']['deposit_rub'], 2_500_000.0)
                self.assertEqual(sub1_tr_res['trade']['notify_club'], 0)
                self.app.notify_trade_event.assert_not_called()

                # 3. Strict isolation:
                # - Subscriber #1 CANNOT modify/close/delete Owner's 5M trade!
                r_touch_owner = await client.post(f'/api/terminal/trades/{owner_trade_id}/close', headers={'X-Terminal-Token': sub1_key, 'X-Device-Id': 'dev_sub1_01'}, json={})
                self.assertEqual(r_touch_owner.status, 403)
                # - Subscriber #2 CANNOT see or close Subscriber #1's Demo trade!
                b_sub2 = await (await client.get('/api/terminal/bootstrap', headers={'X-Terminal-Token': sub2_key, 'X-Device-Id': 'dev_sub2_01'})).json()
                self.assertEqual(len(b_sub2['demo_trade_summary']['trades']), 0)
                r_sub2_steal = await client.post(f'/api/terminal/trades/{demo_tid}/close', headers={'X-Terminal-Token': sub2_key, 'X-Device-Id': 'dev_sub2_01'}, json={})
                self.assertEqual(r_sub2_steal.status, 403)
                # - Official Author Trade Diary stays 100% pure (only Owner's 1 trade, 0 demo trades!)
                self.assertEqual(len(self.db.list_terminal_trades(60)), 1)
                self.assertEqual(self.db.list_terminal_trades(60)[0]['id'], owner_trade_id)

                # 4. Subscriber #1 closes their winning Demo SHORT at 270 (+10% on 2.5M = +250,000 RUB gross -> equity ~50.25M) and can reset Demo Account to 10,000 RUB!
                quote_state['MOEX:SBER']['price'] = 270.0
                c_demo = await (await client.post(f'/api/terminal/trades/{demo_tid}/close', headers={'X-Terminal-Token': sub1_key, 'X-Device-Id': 'dev_sub1_01'}, json={'close_price': 270.0})).json()
                self.assertTrue(c_demo['ok'])
                self.assertGreater(c_demo['demo_trade_summary']['current_balance_rub'], 50_240_000.0)

                r_reset = await (await client.post(
                    '/api/terminal/demo-account',
                    headers={'X-Terminal-Token': sub1_key, 'X-Device-Id': 'dev_sub1_01'},
                    json={'starting_balance_rub': 10_000, 'reset_trades': True},
                )).json()
                self.assertTrue(r_reset['ok'])
                self.assertEqual(r_reset['demo_trade_summary']['starting_balance_rub'], 10_000.0)
                self.assertEqual(len(r_reset['demo_trade_summary']['trades']), 0)
        finally:
            await server.close()

        # 5. Mobile top chart visibility & compact collapsible legend assertions
        ui_html = UI_PATH.read_text(encoding='utf-8')
        self.assertIn('.chart-legend:not(.mob-expanded) .legend-ind', ui_html)
        self.assertIn('id="mobLegToggleBtn"', ui_html)
        self.assertIn('isNarrowMob ? 0.22 : 0.09', ui_html)
        self.assertIn('id="demoAccountCfgBox"', ui_html)
        self.assertIn('id="trModalDeposit"', ui_html)

    async def test_owner_account_hide_toggle_n_shards_and_6_chart_grid(self):
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer
        from terminal import HUB_KEY, UI_PATH, register_terminal_routes

        t0 = now()
        sub_uid = 889_001
        self.db.grant(sub_uid, 30, t0)

        owner_key = self.db.get_or_create_terminal_token(ADMIN, t0)
        sub_key = self.db.get_or_create_terminal_token(sub_uid, t0)

        # 1. N-Shard Market Storage (Primary + Shard #2 + Shard #3 = 3 Neon DBs!)
        shard2 = Store(os.path.join(self.tmp.name, 'neon_shard2.db'))
        shard3 = Store(os.path.join(self.tmp.name, 'neon_shard3.db'))
        self.addCleanup(shard2.close)
        self.addCleanup(shard3.close)
        self.db.attach_secondary_market_store(shard2)
        self.db.attach_secondary_market_store(shard3)
        self.assertEqual(len(self.db.market_shards()), 2)

        sample_syms = [f'MOEX:SYM{i}' for i in range(18)]
        batch_rows = [
            (sym_k, 3600, 1700000000 + idx_s * 3600, 120.0 + idx_s, 80.0, 50.0, -10.0)
            for idx_s, sym_k in enumerate(sample_syms)
        ]
        self.db.save_cvd_bars_batch(batch_rows, at=t0)
        for idx_s, sym_k in enumerate(sample_syms):
            self.db.save_market_cache(f'c:{sym_k}:1H', [{'t': 1700000000, 'c': 100 + idx_s}], at=t0)

        # Verify data was distributed across all 3 stores and reads back 100% seamlessly
        counts = [
            int(st.one('SELECT COUNT(*) AS c FROM terminal_cvd_bars')['c'])
            for st in [self.db, shard2, shard3]
        ]
        self.assertEqual(sum(counts), 18)
        self.assertGreater(counts[0], 0)
        self.assertGreater(counts[1], 0)
        self.assertGreater(counts[2], 0)
        for idx_s, sym_k in enumerate(sample_syms):
            loaded = self.db.load_cvd_bars(sym_k, 3600, 1700000000, 1700999999)
            self.assertEqual(len(loaded), 1)
        merged_cache = self.db.load_all_market_cache()
        self.assertGreaterEqual(len(merged_cache), 18)

        quote_state = {
            'MOEX:SBER': {'symbol': 'MOEX:SBER', 'ticker': 'SBER', 'cat': 'moex', 'price': 300.0, 'high': 302.0, 'low': 298.0},
            'MOEX:LKOH': {'symbol': 'MOEX:LKOH', 'ticker': 'LKOH', 'cat': 'moex', 'price': 100.0, 'high': 101.0, 'low': 99.0},
            'MOEX:SMLT': {'symbol': 'MOEX:SMLT', 'ticker': 'SMLT', 'cat': 'moex', 'price': 1200.0, 'high': 1210.0, 'low': 1190.0},
        }

        class DummyHub:
            async def quotes_map(self):
                return dict(quote_state)
            async def all_instruments(self):
                return list(quote_state.values())
            def current_tinvest_token(self):
                return ''

        # 2. HTTP tests for 1-button Hide/Show Owner Account + Demo Profit Compounding + Partial Close Guard
        self.app.notify_trade_event = AsyncMock()
        aio_app = web.Application()
        aio_app[HUB_KEY] = DummyHub()
        register_terminal_routes(aio_app, self.db, ADMIN, '123456:TEST_BOT_TOKEN', controller=self.app)
        server = TestServer(aio_app)
        await server.start_server()
        try:
            async with TestClient(server) as client:
                # Owner opens a 5M RUB trade
                r_own_tr = await (await client.post(
                    '/api/terminal/trades',
                    headers={'X-Terminal-Token': owner_key, 'X-Device-Id': 'own_d1'},
                    json={
                        'symbol': 'MOEX:SBER', 'tf': '1H', 'direction': 'LONG',
                        'market_now': True, 'entry_price': 300.0, 'tp_price': 320.0, 'sl_price': 292.0,
                    },
                )).json()
                self.assertTrue(r_own_tr['ok'])
                own_tid = r_own_tr['trade']['id']
                self.assertTrue(self.db.has_terminal_trades())

                # Duplicate partial close guard returns None on 2nd call
                p1 = self.db.partial_close_terminal_trade(own_tid, 310.0, move_to_be=True, at=3_000)
                self.assertIsNotNone(p1)
                p2 = self.db.partial_close_terminal_trade(own_tid, 312.0, move_to_be=True, at=3_010)
                self.assertIsNone(p2)

                # Subscriber cannot toggle owner visibility (403)
                resp_forb = await client.post(
                    '/api/terminal/owner-visibility',
                    headers={'X-Terminal-Token': sub_key, 'X-Device-Id': 'sub_d1'},
                    json={'hidden': True},
                )
                self.assertEqual(resp_forb.status, 403)

                # Before hiding: subscriber sees Owner's trade_summary
                b_vis = await (await client.get(
                    '/api/terminal/bootstrap',
                    headers={'X-Terminal-Token': sub_key, 'X-Device-Id': 'sub_d1'},
                )).json()
                self.assertTrue(b_vis['owner_account_visible'])
                self.assertIsNotNone(b_vis['trade_summary'])
                self.assertEqual(len(b_vis['trade_summary']['trades']), 1)

                # Owner clicks 1-button HIDE ACCOUNT
                r_hide = await (await client.post(
                    '/api/terminal/owner-visibility',
                    headers={'X-Terminal-Token': owner_key, 'X-Device-Id': 'own_d1'},
                    json={'hidden': True},
                )).json()
                self.assertTrue(r_hide['ok'])
                self.assertTrue(r_hide['owner_account_hidden'])
                # Owner STILL sees their own 20M account & trades!
                self.assertIsNotNone(r_hide['trade_summary'])
                self.assertEqual(len(r_hide['trade_summary']['trades']), 1)
                self.assertFalse(self.db.has_terminal_trades())

                # Subscriber now sees ZERO trace of Owner's account (trade_summary is None!)
                b_hid = await (await client.get(
                    '/api/terminal/bootstrap',
                    headers={'X-Terminal-Token': sub_key, 'X-Device-Id': 'sub_d1'},
                )).json()
                self.assertTrue(b_hid['owner_account_hidden'])
                self.assertFalse(b_hid['owner_account_visible'])
                self.assertIsNone(b_hid['trade_summary'])
                self.assertIsNotNone(b_hid['demo_trade_summary'])

                # Demo Account Profit Compounding: start with 100k RUB, earn +50k RUB -> can enter 140k RUB!
                await client.post(
                    '/api/terminal/demo-account',
                    headers={'X-Terminal-Token': sub_key, 'X-Device-Id': 'sub_d1'},
                    json={'starting_balance_rub': 100_000},
                )
                d_t1 = await (await client.post(
                    '/api/terminal/trades',
                    headers={'X-Terminal-Token': sub_key, 'X-Device-Id': 'sub_d1'},
                    json={
                        'symbol': 'MOEX:LKOH', 'tf': '1H', 'direction': 'LONG',
                        'market_now': True, 'entry_price': 100.0, 'deposit_rub': 100_000,
                    },
                )).json()
                await client.post(
                    f'/api/terminal/trades/{d_t1["trade"]["id"]}/close',
                    headers={'X-Terminal-Token': sub_key, 'X-Device-Id': 'sub_d1'},
                    json={'close_price': 155.0},
                )
                # Compounded balance is > 150k RUB -> opening 140k RUB succeeds!
                d_t2 = await (await client.post(
                    '/api/terminal/trades',
                    headers={'X-Terminal-Token': sub_key, 'X-Device-Id': 'sub_d1'},
                    json={
                        'symbol': 'MOEX:SMLT', 'tf': '1H', 'direction': 'LONG',
                        'market_now': True, 'entry_price': 1200.0, 'deposit_rub': 140_000,
                    },
                )).json()
                self.assertTrue(d_t2['ok'])
                self.assertEqual(d_t2['trade']['deposit_rub'], 140_000.0)

                # Owner restores visibility with 1 click
                r_show = await (await client.post(
                    '/api/terminal/owner-visibility',
                    headers={'X-Terminal-Token': owner_key, 'X-Device-Id': 'own_d1'},
                    json={'hidden': False},
                )).json()
                self.assertFalse(r_show['owner_account_hidden'])
                self.assertTrue(self.db.has_terminal_trades())
        finally:
            await server.close()

        # 3. Verify 1..6 Full-Copy Multi-Chart Grid & Smooth Mobile Vertical Pan in UI
        ui_html = UI_PATH.read_text(encoding='utf-8')
        self.assertIn('const MAX_CHART_SLOTS = 6;', ui_html)
        self.assertIn('data-gcnt="6"', ui_html)
        self.assertIn('function setMultiChartGridCount(', ui_html)
        self.assertIn('id="toggleOwnerVisBtn"', ui_html)
        self.assertIn('!S.autoScale || Math.abs(dyPx) >= 5', ui_html)

    async def test_wave12_trial_leverage_cascade_tp_nasdaq_gapless_xlsx_tournament_and_backups(self):
        import gzip
        import io
        from openpyxl import load_workbook
        from terminal import (
            HUB_KEY,
            INDEX_FORTS_FAMILIES,
            MarketHub,
            NASDAQ_SPECS_MAP,
            POPULAR_NASDAQ_GLOBAL,
            UI_PATH,
            _make_index_candles_gapless,
            register_terminal_routes,
        )

        # 1) Gapless Index stitching + NASDAQ & Gold/Silver/Oil/Index-FORTS catalog + Whale/Retail CVD split
        for code_req in ('NDX', 'IXIC', 'SPX', 'NVDA', 'AAPL', 'TSLA', 'XAUUSD', 'XAGUSD', 'UKOIL'):
            self.assertIn(code_req, NASDAQ_SPECS_MAP)
        self.assertGreaterEqual(len(POPULAR_NASDAQ_GLOBAL), 20)
        for idx_fut in ('IMOEXF', 'MIX', 'MXI', 'RTS', 'RGBI'):
            self.assertIn(idx_fut, INDEX_FORTS_FAMILIES)

        gapped = [
            {'t': 1_760_000_000, 'o': 2800.0, 'h': 2815.0, 'l': 2795.0, 'c': 2810.0, 'v': 100.0},
            {'t': 1_760_180_000, 'o': 2860.0, 'h': 2880.0, 'l': 2850.0, 'c': 2875.0, 'v': 120.0},  # +50pt weekend gap
        ]
        stitched = _make_index_candles_gapless(gapped, 3600)
        self.assertEqual(len(stitched), 2)
        self.assertAlmostEqual(stitched[1]['c'], 2875.0)
        # First bar shifted by +50 so bar0.c == bar1.o (zero overnight/weekend visual gap!)
        self.assertAlmostEqual(stitched[0]['c'], stitched[1]['o'], places=5)

        hub = MarketHub(store_getter=lambda: self.db)
        self.addAsyncCleanup(hub.close)
        split_bars = hub._enrich_whale_retail_cvd([
            {'t': 1000, 'o': 100.0, 'h': 102.0, 'l': 99.0, 'c': 101.0, 'v': 1000.0, 'bv': 700.0, 'sv': 300.0},
            {'t': 2000, 'o': 101.0, 'h': 106.0, 'l': 100.5, 'c': 105.5, 'v': 8500.0, 'bv': 6800.0, 'sv': 1700.0},
        ])
        for sb in split_bars:
            self.assertAlmostEqual(sb['wbv'] + sb['rbv'], sb['bv'], places=3)
            self.assertAlmostEqual(sb['wsv'] + sb['rsv'], sb['sv'], places=3)
        self.assertGreater(split_bars[1]['wbv'], split_bars[1]['rbv'])

        # 35-day CVD retention cleanup (prunes 1m/5m bars older than 35d, keeps recent & 1H+ forever)
        t0 = now()
        self.db.save_cvd_bars_batch([
            ('MOEX:SBER', 60, t0 - 40 * 86400, 100.0, 80.0, 20.0, -5.0),
            ('MOEX:SBER', 60, t0 - 5 * 86400, 200.0, 90.0, 110.0, -10.0),
        ], at=t0 - 30 * 86400)
        deleted_old = self.db.cleanup_old_cvd_bars(fine_retention_days=35, at=t0)
        self.assertGreaterEqual(deleted_old, 1)
        kept_cvd = self.db.load_cvd_bars('MOEX:SBER', 60, t0 - 60 * 86400, t0)
        self.assertEqual(len(kept_cvd), 1)

        # 2) Free 24h Trial Funnel (one-time per user, Author Setups locked, Demo Account unlocked)
        trial_uid = 777001
        adm_key = self.db.get_or_create_terminal_token(ADMIN, t0)
        # Publish 1 Author setup so we verify trial sees locked_setups_count=1 and setups=[]
        self.db.save_terminal_setup(ADMIN, 'MOEX:SBER', '1H', 'Зона A+ Сбер', 'Ждём тест 250', [], {})

        trial_res = self.db.activate_terminal_trial(trial_uid, ADMIN, ts=t0)
        self.assertTrue(trial_res['ok'])
        self.assertFalse(self.db.can_claim_terminal_trial(trial_uid, ADMIN, ts=t0 + 10))
        trial_key = self.db.get_or_create_terminal_token(trial_uid, t0)

        quote_state = {
            'MOEX:SBER': {'symbol': 'MOEX:SBER', 'ticker': 'SBER', 'short': 'Сбер', 'name': 'Сбербанк', 'cat': 'moex', 'currency': '₽', 'decimals': 2, 'price': 250.0, 'high': 250.5, 'low': 249.5, 'change_pct': 1.8},
            'MOEX:LKOH': {'symbol': 'MOEX:LKOH', 'ticker': 'LKOH', 'short': 'Лукойл', 'name': 'ЛУКОЙЛ', 'cat': 'moex', 'currency': '₽', 'decimals': 1, 'price': 7000.0, 'high': 7020.0, 'low': 6960.0, 'change_pct': -1.1},
            'MOEX:UNAC': {'symbol': 'MOEX:UNAC', 'ticker': 'UNAC', 'short': 'ОАК', 'name': 'ОАК 3 эшелон', 'cat': 'moex', 'currency': '₽', 'decimals': 4, 'price': 0.72, 'high': 0.73, 'low': 0.71, 'change_pct': -0.5},
            'FORTS:IMOEXF': {'symbol': 'FORTS:IMOEXF', 'ticker': 'IMOEXF', 'short': 'IMOEXF', 'name': 'Вечный фьючерс IMOEX', 'cat': 'forts', 'currency': 'п.', 'decimals': 1, 'price': 2800.0, 'high': 2810.0, 'low': 2790.0, 'change_pct': -2.4},
        }
        hub.quotes_map = AsyncMock(side_effect=lambda: dict(quote_state))
        hub.all_instruments = AsyncMock(side_effect=lambda: list(quote_state.values()))

        web_app = web.Application()
        register_terminal_routes(web_app, store=self.db, admin_id=ADMIN, bot_token='123:test', controller=self.app)
        web_app[HUB_KEY] = hub
        server = TestServer(web_app)
        client = TestClient(server)
        await client.start_server()
        self.addCleanup(client.close)

        boot_trial = await (await client.get('/api/terminal/bootstrap', headers={'X-Terminal-Token': trial_key, 'X-Device-Id': 'tr_dev1'})).json()
        self.assertTrue(boot_trial['ok'])
        self.assertTrue(boot_trial['is_trial'])
        self.assertEqual(boot_trial['setups'], [])
        self.assertEqual(boot_trial['locked_setups_count'], 1)
        self.assertEqual(boot_trial['club_handle'], '@TradingGuru')
        self.assertIn('up_pct', boot_trial['market_breadth'])

        # 3) T-Invest Broker Leverage Rules + Cascading TP1/TP2/TP3 + Trailing Stop + Loss Post-Mortem + .xlsx Export
        #    3a. Tier-3 MOEX stock (UNAC) rejects SHORT (short_enabled=False)
        bad_short = await client.post(
            '/api/terminal/trades',
            headers={'X-Terminal-Token': trial_key, 'X-Device-Id': 'tr_dev1'},
            json={'symbol': 'MOEX:UNAC', 'tf': '1H', 'direction': 'SHORT', 'market_now': True, 'entry_price': 0.72, 'deposit_rub': 50_000},
        )
        self.assertEqual(bad_short.status, 400)

        #    3b. SBER rejects 10x leverage (cap is 5x) and accepts 5x leverage with cascading TP1/TP2/TP3 + Trailing 1.5%
        over_lev = await client.post(
            '/api/terminal/trades',
            headers={'X-Terminal-Token': trial_key, 'X-Device-Id': 'tr_dev1'},
            json={'symbol': 'MOEX:SBER', 'tf': '1H', 'direction': 'LONG', 'market_now': True, 'entry_price': 250.0, 'leverage': 10, 'deposit_rub': 100_000},
        )
        self.assertEqual(over_lev.status, 400)

        ok_lev = await (await client.post(
            '/api/terminal/trades',
            headers={'X-Terminal-Token': trial_key, 'X-Device-Id': 'tr_dev1'},
            json={
                'symbol': 'MOEX:SBER', 'tf': '1H', 'direction': 'LONG', 'market_now': True,
                'entry_price': 250.0, 'tp1_price': 255.0, 'tp2_price': 260.0, 'tp_price': 270.0,
                'sl_price': 245.0, 'trail_pct': 1.5, 'leverage': 5, 'deposit_rub': 100_000,
            },
        )).json()
        self.assertTrue(ok_lev['ok'])
        tid_lev = ok_lev['trade']['id']
        self.assertEqual(ok_lev['trade']['leverage'], 5.0)

        # Price climbs to 261 -> hits TP1 (40% @ 255) AND TP2 (30% @ 260), leaving 30% trailing!
        quote_state['MOEX:SBER'].update({'price': 261.0, 'high': 262.0, 'low': 250.0})
        await client.get('/api/terminal/trades', headers={'X-Terminal-Token': trial_key, 'X-Device-Id': 'tr_dev1'})
        tr_mid = self.db.get_terminal_trade(tid_lev)
        self.assertEqual(int(tr_mid['tp1_hit']), 1)
        self.assertEqual(int(tr_mid['tp2_hit']), 1)
        self.assertAlmostEqual(float(tr_mid['rem_share']), 0.3, places=2)
        self.assertGreaterEqual(float(tr_mid['sl_price']), 255.0)  # ratcheted to >= TP1 / trailing!

        # Price reaches 271 -> closes remaining 30% at TP3 (270.0)!
        quote_state['MOEX:SBER'].update({'price': 271.0, 'high': 271.5, 'low': 260.5})
        await client.get('/api/terminal/trades', headers={'X-Terminal-Token': trial_key, 'X-Device-Id': 'tr_dev1'})
        tr_done = self.db.get_terminal_trade(tid_lev)
        self.assertEqual(tr_done['status'], 'tp')
        # 5x leverage on 100k = 500k notional: 40%@+2%(+4k) + 30%@+4%(+6k) + 30%@+8%(+12k) = +22,000 RUB!
        self.assertAlmostEqual(float(tr_done['pnl_rub']), 22_000.0, delta=50.0)

        #    3c. Losing trade auto-generates post-mortem loss_reason
        lose_open = await (await client.post(
            '/api/terminal/trades',
            headers={'X-Terminal-Token': trial_key, 'X-Device-Id': 'tr_dev1'},
            json={'symbol': 'MOEX:LKOH', 'tf': '1H', 'direction': 'LONG', 'market_now': True, 'entry_price': 7000.0, 'sl_price': 6900.0, 'deposit_rub': 100_000},
        )).json()
        lose_closed = await (await client.post(
            f'/api/terminal/trades/{lose_open["trade"]["id"]}/close',
            headers={'X-Terminal-Token': trial_key, 'X-Device-Id': 'tr_dev1'},
            json={'close_price': 6880.0},
        )).json()
        self.assertTrue(lose_closed['ok'])
        self.assertTrue(bool(lose_closed['trade'].get('loss_reason')))

        #    3d. .xlsx Trade Export returns a valid multi-column Excel workbook
        xlsx_resp = await client.get('/api/terminal/trades/export.xlsx?scope=demo', headers={'X-Terminal-Token': trial_key, 'X-Device-Id': 'tr_dev1'})
        self.assertEqual(xlsx_resp.status, 200)
        xlsx_bytes = await xlsx_resp.read()
        wb = load_workbook(io.BytesIO(xlsx_bytes))
        ws = wb.active
        self.assertGreaterEqual(ws.max_row, 3)

        # 4) Monthly Demo Tournament toggle & leaderboard (trial user has 2 closed trades -> ranked #1!)
        t_tog = await (await client.post(
            '/api/terminal/tournament/toggle',
            headers={'X-Terminal-Token': adm_key, 'X-Device-Id': 'adm_dev1'},
            json={'enabled': True},
        )).json()
        self.assertTrue(t_tog['ok'])
        self.assertTrue(t_tog['enabled'])
        t_board = await (await client.get('/api/terminal/tournament', headers={'X-Terminal-Token': trial_key, 'X-Device-Id': 'tr_dev1'})).json()
        self.assertTrue(t_board['ok'])
        self.assertGreaterEqual(len(t_board['items']), 1)
        self.assertEqual(t_board['items'][0]['uid'], trial_uid)

        # 5) 3-Day .json.gz Compressed Backup & Dual Restore (.json.gz + legacy .json)
        self.bot.send_document.reset_mock()
        await self.app.send_backup_to_owner(auto=True)
        self.bot.send_document.assert_called_once()
        sent_doc = self.bot.send_document.call_args.args[1]
        self.assertTrue(sent_doc.filename.endswith('.json.gz'))
        decompressed = json.loads(gzip.decompress(sent_doc.data).decode('utf-8'))
        self.assertIn('tables', decompressed)

        # Verify key Wave 12 UI elements exist in terminal_ui.html
        ui_html2 = UI_PATH.read_text(encoding='utf-8')
        for marker in ('themeToggleBtn', 'hotkeysToggleBtn', 'compareSymBtn', 'openTournamentBtn', 'exportTradesXlsxBtn', 'downloadViralPnlCard', 'data-wcat="nasdaq"'):
            self.assertIn(marker, ui_html2)

    async def test_wave13_render_postgres_schema_migration_and_360_audit(self):
        import re
        import sqlite3
        import tempfile
        from unittest.mock import patch
        import postgres_store
        from terminal import UI_PATH, _denied_html

        # 1) Exact reproduction of Render `UndefinedColumn` on a legacy DB missing `is_demo` / `tp2_price` / `leverage`
        with tempfile.TemporaryDirectory() as tmpd:
            legacy_sqlite = os.path.join(tmpd, 'legacy_prod.sqlite3')
            raw = sqlite3.connect(legacy_sqlite)
            raw.execute(
                '''CREATE TABLE terminal_trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    author_id INTEGER NOT NULL,
                    symbol TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    entry_price DOUBLE PRECISION NOT NULL,
                    tp_price DOUBLE PRECISION NOT NULL,
                    sl_price DOUBLE PRECISION NOT NULL,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                )'''
            )
            raw.execute(
                "INSERT INTO terminal_trades(author_id, symbol, direction, entry_price, tp_price, sl_price, created_at, updated_at) "
                "VALUES (100001, 'MOEX:SBER', 'LONG', 250.0, 270.0, 240.0, 1700000000, 1700000000)"
            )
            raw.execute('CREATE TABLE payments (charge TEXT PRIMARY KEY, token TEXT NOT NULL, paid INTEGER NOT NULL)')
            raw.execute("INSERT INTO payments(charge, token, paid) VALUES ('legacy-charge', 'legacy-token', 1700000000)")
            raw.commit()
            raw.close()

            migrated_store = Store(legacy_sqlite)
            self.addCleanup(migrated_store.close)
            rows = migrated_store.list_terminal_trades(10)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['is_demo'], 0)
            self.assertEqual(rows[0]['leverage'], 1.0)
            old_payment = migrated_store.one('SELECT stats_excluded FROM payments WHERE charge=?', 'legacy-charge')
            self.assertEqual(old_payment['stats_excluded'], 0)

        # Also verify PostgresStore.__init__ adds missing trade/payment columns BEFORE their indexes!
        executed_pg_sql: list[str] = []

        class _FakeCursor:
            def __init__(self, rows=None, rowcount=0):
                self._rows = rows or []
                self.rowcount = rowcount
                self.description = None

            def fetchall(self):
                return self._rows

            def fetchone(self):
                return self._rows[0] if self._rows else None

        class _FakePgConn:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, sql, params=None):
                s = ' '.join(str(sql).split())
                executed_pg_sql.append(s)
                if 'FROM information_schema.columns' in s:
                    # Simulate legacy Neon DB where terminal_trades exists WITHOUT `is_demo`!
                    return _FakeCursor([
                        {'table_name': 'terminal_trades', 'column_name': 'id'},
                        {'table_name': 'terminal_trades', 'column_name': 'author_id'},
                        {'table_name': 'terminal_trades', 'column_name': 'symbol'},
                        {'table_name': 'payments', 'column_name': 'charge'},
                        {'table_name': 'payments', 'column_name': 'token'},
                        {'table_name': 'payments', 'column_name': 'paid'},
                    ])
                if 'CREATE INDEX IF NOT EXISTS terminal_trades_demo' in s:
                    has_alter = any(
                        'ALTER TABLE terminal_trades ADD COLUMN IF NOT EXISTS is_demo' in prev
                        for prev in executed_pg_sql[:-1]
                    )
                    if not has_alter:
                        raise RuntimeError('UndefinedColumn: column "is_demo" does not exist')
                if 'CREATE INDEX IF NOT EXISTS payments_stats_paid' in s:
                    has_payment_alter = any(
                        'ALTER TABLE payments ADD COLUMN IF NOT EXISTS stats_excluded' in prev
                        for prev in executed_pg_sql[:-1]
                    )
                    if not has_payment_alter:
                        raise RuntimeError('UndefinedColumn: column "stats_excluded" does not exist')
                return _FakeCursor()

        class _FakePool:
            def __init__(self, *args, **kwargs):
                pass

            def open(self, *args, **kwargs):
                pass

            def connection(self):
                return _FakePgConn()

            def close(self):
                pass

        with patch.object(postgres_store, 'ConnectionPool', _FakePool):
            pg_st = postgres_store.PostgresStore('postgresql://user:pass@localhost:5432/neondb')
            pg_st.close()
        alter_pos = next(i for i, q in enumerate(executed_pg_sql) if 'ALTER TABLE terminal_trades ADD COLUMN IF NOT EXISTS is_demo' in q)
        idx_pos = next(i for i, q in enumerate(executed_pg_sql) if 'CREATE INDEX IF NOT EXISTS terminal_trades_demo' in q)
        self.assertLess(alter_pos, idx_pos)
        payment_alter_pos = next(
            i for i, q in enumerate(executed_pg_sql)
            if 'ALTER TABLE payments ADD COLUMN IF NOT EXISTS stats_excluded' in q
        )
        payment_idx_pos = next(
            i for i, q in enumerate(executed_pg_sql)
            if 'CREATE INDEX IF NOT EXISTS payments_stats_paid' in q
        )
        self.assertLess(payment_alter_pos, payment_idx_pos)

        # 2) Friday 19:25 MSK Personal Demo Digest end-to-end (no KeyError!)
        member_uid = 888901
        # 2026-11-27 16:30 UTC == Friday 19:30 MSK
        fri_ts = 1795797000
        self.db.grant(member_uid, 30, fri_ts - 86400, actor=ADMIN)
        tr_win = self.db.create_terminal_trade(
            author_id=member_uid, symbol='MOEX:SBER', timeframe='1H', direction='LONG',
            entry_price=250.0, tp_price=275.0, sl_price=240.0, is_demo=True, leverage=2.0, at=fri_ts - 7200,
        )
        self.db.close_terminal_trade(tr_win['id'], close_price=270.0, status='tp', at=fri_ts - 3600)
        tr_loss = self.db.create_terminal_trade(
            author_id=member_uid, symbol='NASDAQ:NVDA', timeframe='1H', direction='SHORT',
            entry_price=140.0, tp_price=125.0, sl_price=145.0, is_demo=True, leverage=1.0, at=fri_ts - 5400,
        )
        self.db.close_terminal_trade(tr_loss['id'], close_price=145.0, status='sl', at=fri_ts - 1800)
        self.db.set_trade_loss_reason(tr_loss['id'], 'fomo')
        self.db.set_demo_tournament_enabled(True)

        self.bot.send_message.reset_mock()
        await self.app.maybe_demo_friday_digest(ts=fri_ts)
        self.assertTrue(self.bot.send_message.called)
        digest_calls = [c for c in self.bot.send_message.call_args_list if c.args and c.args[0] == member_uid]
        self.assertEqual(len(digest_calls), 1)
        self.assertIn('Ваш личный Демо-дайджест за неделю', digest_calls[0].args[1])
        self.assertIn('Текущий баланс Демо:', digest_calls[0].args[1])

        # 3) Trial user cannot export Owner's live 20M RUB trades & trial_expired login gate message is clear
        trial_uid = 888902
        self.db.activate_terminal_trial(trial_uid, ADMIN, ts=fri_ts)
        trial_key = self.db.get_or_create_terminal_token(trial_uid, fri_ts)
        client = await self._make_client()
        denied_xlsx = await client.get(
            '/api/terminal/trades/export.xlsx?scope=owner',
            headers={'X-Terminal-Token': trial_key, 'X-Device-Id': 'tr_audit_1'},
        )
        self.assertEqual(denied_xlsx.status, 403)
        gate_html = _denied_html('trial_expired', 'invest_club_bot')
        self.assertIn('24-часовой тест-драйв завершён', gate_html)

        # 4) UI slot parity check (every key in SLOT_KEYS exists in createFreshSlotState)
        ui_src = UI_PATH.read_text(encoding='utf-8')
        m_sk = re.search(r'const SLOT_KEYS = \[(.*?)\];', ui_src, re.S)
        slot_keys = set(re.findall(r"'(\w+)'", m_sk.group(1)))
        m_fs = re.search(r'function createFreshSlotState.*?return \{(.*?)\n    \};', ui_src, re.S)
        fresh_keys = set(re.findall(r'^\s*(\w+)\s*(?::|,|$)', m_fs.group(1), re.M))
        self.assertEqual(slot_keys - fresh_keys, set())

    async def test_wave14_scheduled_forecast_portfolio_channel_signals_and_nasdaq_search(self):
        from terminal import UI_PATH

        t0 = now()
        member_uid = 919001
        self.db.grant(member_uid, 30, t0)
        admin_tok = self.db.get_or_create_terminal_token(ADMIN, t0)
        client = await self._make_client()

        # 1. Persistent cookie login: after POST /api/terminal/login, cookie-only GET /terminal and /api/terminal/bootstrap succeed!
        r_login = await client.post('/api/terminal/login', json={'token': admin_tok, 'device_id': 'dev_owner_wave14', 'remember': True})
        self.assertEqual(r_login.status, 200)
        r_reload = await client.get('/terminal')
        self.assertEqual(r_reload.status, 200)
        r_boot_cookie = await client.get('/api/terminal/bootstrap')
        self.assertEqual(r_boot_cookie.status, 200)
        self.assertTrue((await r_boot_cookie.json())['is_admin'])

        # 2. Scheduled Forecast publish (entry BELOW current price) -> notifies club & paid channel with clear explanation + can be deleted
        self.bot.send_message.reset_mock()
        self.bot.send_photo.reset_mock()
        r_pub = await client.post('/api/terminal/setups', json={
            'symbol': 'MOEX:GMKN',
            'tf': '1H',
            'title': 'GMKN: подбор от зоны покупателя',
            'note': 'Ждём спуск к уровню ликвидности',
            'drawings': [{'id': 'd_gmkn_rr', 'type': 'long', 'pts': [{'t': t0, 'p': 106.5}, {'t': t0 + 3600, 'p': 111.0}, {'t': t0 + 3600, 'p': 105.2}]}],
            'publish_mode': 'scheduled',
            'trigger_price': 106.5,
            'ref_price': 109.8,
            'notify_club': True,
            'post_to_channels': True,
        })
        self.assertEqual(r_pub.status, 200)
        pub_data = await r_pub.json()
        sid = pub_data['setup_id']
        saved_setup = next(s for s in pub_data['setups'] if s['id'] == sid)
        self.assertEqual(saved_setup['publish_mode'], 'scheduled')
        self.assertEqual(saved_setup['trigger_side'], 'below')
        self.assertAlmostEqual(saved_setup['trigger_price'], 106.5)
        await asyncio.sleep(0.08)
        dm_texts = [c.args[1] for c in self.bot.send_message.call_args_list if len(c.args) >= 2]
        self.assertTrue(any('ЗАПЛАНИРОВАННЫЙ ПРОГНОЗ' in t and 'НИЖЕ' in t for t in dm_texts))
        photo_captions = [c.kwargs.get('caption', '') for c in self.bot.send_photo.call_args_list]
        self.assertTrue(any('ЗАПЛАНИРОВАННЫЙ ПРОГНОЗ' in cap and '106.5' in cap for cap in photo_captions))

        r_del_setup = await client.delete(f'/api/terminal/setups/{sid}')
        self.assertEqual(r_del_setup.status, 200)
        self.assertFalse(any(s['id'] == sid for s in (await r_del_setup.json())['setups']))

        # 3. Trade open -> TP/SL move on chart -> Trade close -> Delete: ALL notify the PAID CHANNEL (CHANNEL) + Full Portfolio math!
        self.bot.send_message.reset_mock()
        r_tr = await client.post('/api/terminal/trades', json={
            'symbol': 'MOEX:SBER',
            'tf': '1H',
            'direction': 'LONG',
            'market_now': True,
            'entry_price': 300.0,
            'tp_price': 315.0,
            'sl_price': 294.0,
        })
        self.assertEqual(r_tr.status, 200)
        tr_json = await r_tr.json()
        tid = tr_json['trade']['id']
        pf_sum = tr_json['trade_summary']
        self.assertEqual(pf_sum['starting_balance_rub'], 20_000_000.0)
        self.assertEqual(pf_sum['allocated_margin_rub'], 5_000_000.0)
        self.assertAlmostEqual(
            pf_sum['free_cash_rub'],
            max(0.0, pf_sum['current_equity_rub'] - pf_sum['allocated_margin_rub']),
        )
        self.assertLess(pf_sum['free_cash_rub'], 15_000_000.0)  # floating loss and fees reduce available cross-margin
        self.assertEqual(pf_sum['trades'][0]['portfolio_share_pct'], 25.0)
        self.assertAlmostEqual(pf_sum['trades'][0]['rr_ratio'], 2.5)
        await asyncio.sleep(0.08)
        ch_open_msgs = [c.args[1] for c in self.bot.send_message.call_args_list if c.args and c.args[0] == CHANNEL]
        self.assertTrue(any('ОТКРЫТА СДЕЛКА АВТОРА' in m for m in ch_open_msgs))

        # Drag TP & SL on chart -> paid channel gets exact old -> new level notification!
        self.bot.send_message.reset_mock()
        r_mod = await client.post(f'/api/terminal/trades/{tid}/modify', json={
            'tp_price': 320.0,
            'sl_price': 300.0,
            'notify_club': True,
        })
        self.assertEqual(r_mod.status, 200)
        await asyncio.sleep(0.08)
        ch_mod_msgs = [c.args[1] for c in self.bot.send_message.call_args_list if c.args and c.args[0] == CHANNEL]
        self.assertTrue(any(('315 → 320' in m or '294 → 300' in m) for m in ch_mod_msgs))

        # Close trade -> paid channel gets close notification + portfolio free cash updates!
        self.bot.send_message.reset_mock()
        r_close = await client.post(f'/api/terminal/trades/{tid}/close', json={'close_price': 312.0})
        self.assertEqual(r_close.status, 200)
        cl_json = await r_close.json()
        self.assertEqual(cl_json['trade_summary']['allocated_margin_rub'], 0.0)
        self.assertGreater(cl_json['trade_summary']['current_equity_rub'], 20_000_000.0)
        await asyncio.sleep(0.08)
        ch_close_msgs = [c.args[1] for c in self.bot.send_message.call_args_list if c.args and c.args[0] == CHANNEL]
        self.assertTrue(any('ЗАКРЫТА' in m for m in ch_close_msgs))

        # Delete trade -> removed cleanly
        r_del_tr = await client.delete(f'/api/terminal/trades/{tid}')
        self.assertEqual(r_del_tr.status, 200)
        self.assertEqual(len((await r_del_tr.json())['trade_summary']['trades']), 0)

        # 4. Search modal includes NASDAQ category tab & backend returns NASDAQ instruments
        from terminal import POPULAR_NASDAQ_GLOBAL
        ui_txt = UI_PATH.read_text(encoding='utf-8')
        self.assertIn('data-mcat="nasdaq"', ui_txt)
        self.assertIn('id="portfolioHeroBox"', ui_txt)
        self.assertIn('id="pubModeGrid"', ui_txt)
        self.assertIn('id="modifyTradeModal"', ui_txt)
        self.assertGreaterEqual(len(POPULAR_NASDAQ_GLOBAL), 20)
        r_nasdaq = await client.get('/api/terminal/instruments?cat=nasdaq')
        self.assertEqual(r_nasdaq.status, 200)
        nasdaq_items = (await r_nasdaq.json())['items']
        self.assertGreaterEqual(len(nasdaq_items), 2)
        self.assertTrue(any(it['symbol'] == 'NASDAQ:NDX' for it in nasdaq_items))

    async def test_wave15_dot_money_chart_builder_replay_and_early_close(self):
        from terminal import UI_PATH

        t0 = now()
        member_uid = 929001
        self.db.grant(member_uid, 30, t0)
        admin_tok = self.db.get_or_create_terminal_token(ADMIN, t0)
        sub_tok = self.db.get_or_create_terminal_token(member_uid, t0)
        client = await self._make_client()

        # 1. Thousand/million dot-separated inputs ("10.000.000", "2.000.000", "500.000") work cleanly on Demo Account & Trade API
        r_demo = await client.post(
            '/api/terminal/demo-account',
            headers={'X-Terminal-Token': sub_tok, 'X-Device-Id': 'dev_sub_w15'},
            json={'starting_balance_rub': '10.000.000', 'default_order_rub': '2.000.000'},
        )
        self.assertEqual(r_demo.status, 200)
        demo_data = await r_demo.json()
        self.assertEqual(demo_data['account_config']['starting_balance_rub'], 10_000_000.0)

        # Subscriber opens a bare position (0 TPs, NO Stop-Loss) with dot-formatted "2.000.000" deposit
        r_bare = await client.post(
            '/api/terminal/trades',
            headers={'X-Terminal-Token': sub_tok, 'X-Device-Id': 'dev_sub_w15'},
            json={
                'symbol': 'MOEX:SBER',
                'tf': '1H',
                'direction': 'LONG',
                'market_now': True,
                'entry_price': 300.0,
                'tp1_price': 0,
                'tp2_price': 0,
                'tp_price': 0,
                'sl_price': 0,
                'deposit_rub': '2.000.000',
            },
        )
        self.assertEqual(r_bare.status, 200)
        bare_tr = (await r_bare.json())['trade']
        self.assertEqual(bare_tr['deposit_rub'], 2_000_000.0)
        self.assertEqual(bare_tr['tp_price'], 0.0)
        self.assertEqual(bare_tr['sl_price'], 0.0)
        self.assertEqual(bare_tr['status'], 'active')

        # 2. Author opens multi-TP (3 TPs + SL) AND bare (0 TP / 0 SL) trades + closes early at market -> counted in Author stats & broadcast!
        self.bot.send_message.reset_mock()
        r_own_3tp = await client.post(
            '/api/terminal/trades',
            headers={'X-Terminal-Token': admin_tok, 'X-Device-Id': 'dev_own_w15'},
            json={
                'symbol': 'MOEX:SBER',
                'tf': '1H',
                'direction': 'LONG',
                'market_now': True,
                'entry_price': 300.0,
                'tp1_price': 306.0,
                'tp2_price': 312.0,
                'tp_price': 320.0,
                'sl_price': 0,
                'notify_club': True,
            },
        )
        self.assertEqual(r_own_3tp.status, 200)
        own_tr = (await r_own_3tp.json())['trade']
        self.assertEqual(own_tr['tp1_price'], 306.0)
        self.assertEqual(own_tr['tp2_price'], 312.0)
        self.assertEqual(own_tr['tp_price'], 320.0)
        self.assertEqual(own_tr['sl_price'], 0.0)
        await asyncio.sleep(0.06)
        open_msgs = [c.args[1] for c in self.bot.send_message.call_args_list if len(c.args) >= 2]
        self.assertTrue(any('без авто-стопа' in m for m in open_msgs))

        # Author closes trade EARLY (before TP1/TP2/TP3 is reached) at 304.5 (+1.5% = +75,000 RUB gross)
        self.bot.send_message.reset_mock()
        r_early = await client.post(
            f'/api/terminal/trades/{own_tr["id"]}/close',
            headers={'X-Terminal-Token': admin_tok, 'X-Device-Id': 'dev_own_w15'},
            json={'close_price': 304.5},
        )
        self.assertEqual(r_early.status, 200)
        early_payload = await r_early.json()
        closed_tr = early_payload['trade']
        tsum = early_payload['trade_summary']
        self.assertEqual(closed_tr['status'], 'closed')
        self.assertAlmostEqual(closed_tr['close_price'], 304.5)
        self.assertGreater(closed_tr['pnl_rub'], 70_000.0)
        # Early close MUST be counted in Author's portfolio statistics!
        self.assertEqual(tsum['closed_count'], 1)
        self.assertEqual(tsum['early_closed_count'], 1)
        self.assertEqual(tsum['wins'], 1)
        self.assertEqual(tsum['winrate_pct'], 100.0)
        self.assertGreater(tsum['realized_pnl_rub'], 70_000.0)
        self.assertGreater(tsum['current_equity_rub'], 20_050_000.0)
        await asyncio.sleep(0.08)
        early_msgs = [c.args[1] for c in self.bot.send_message.call_args_list if len(c.args) >= 2]
        self.assertTrue(any('ДОСРОЧНО ЗАКРЫТА ПО РЫНКУ' in m and 'статистик' in m for m in early_msgs))

        # 3. Verify Wave-15 UI controls: Chart-first Position Builder Dock, dot-money formatter, Multi-TF Replay cutoffTs & Random Cut
        ui_txt = UI_PATH.read_text(encoding='utf-8')
        self.assertIn('id="tradeBuilderDock"', ui_txt)
        self.assertIn('id="topQuickLongBtn"', ui_txt)
        self.assertIn('id="topQuickShortBtn"', ui_txt)
        self.assertIn('id="repRandomCutBtn"', ui_txt)
        self.assertIn('function fmtDotMoney', ui_txt)
        self.assertIn('function syncReplayIdxFromCutoff', ui_txt)
        self.assertIn('function jumpReplayToRandomCut', ui_txt)
        self.assertIn('tradeDraftLevel', ui_txt)

    async def test_wave16_owner_custom_deposit_market_closed_guard_and_replay_pct(self):
        import terminal as _term_mod
        from terminal import UI_PATH, get_market_session_status

        t0 = now()
        sub_uid = 939001
        self.db.grant(sub_uid, 30, t0)
        owner_tok = self.db.get_or_create_terminal_token(ADMIN, t0)
        sub_tok = self.db.get_or_create_terminal_token(sub_uid, t0)
        client = await self._make_client()

        # 1. Both Owner AND Subscriber can choose any custom entry amount (including dot-formatted "2.500.000" / "750.000")
        r_own = await client.post(
            '/api/terminal/trades',
            headers={'X-Terminal-Token': owner_tok, 'X-Device-Id': 'w16_own'},
            json={
                'symbol': 'MOEX:SBER',
                'tf': '1H',
                'direction': 'LONG',
                'market_now': True,
                'entry_price': 300.0,
                'tp_price': 315.0,
                'sl_price': 294.0,
                'deposit_rub': '2.500.000',
                'notify_club': True,
            },
        )
        self.assertEqual(r_own.status, 200)
        own_data = await r_own.json()
        self.assertEqual(own_data['trade']['deposit_rub'], 2_500_000.0)
        self.assertEqual(own_data['trade_summary']['allocated_margin_rub'], 2_500_000.0)

        await client.post(
            '/api/terminal/demo-account',
            headers={'X-Terminal-Token': sub_tok, 'X-Device-Id': 'w16_sub'},
            json={'starting_balance_rub': '5.000.000'},
        )
        r_sub = await client.post(
            '/api/terminal/trades',
            headers={'X-Terminal-Token': sub_tok, 'X-Device-Id': 'w16_sub'},
            json={
                'symbol': 'MOEX:SBER',
                'tf': '1H',
                'direction': 'SHORT',
                'market_now': True,
                'entry_price': 300.0,
                'deposit_rub': '750.000',
            },
        )
        self.assertEqual(r_sub.status, 200)
        self.assertEqual((await r_sub.json())['trade']['deposit_rub'], 750_000.0)

        # 2. When MOEX/FORTS is CLOSED (weekend Saturday 2026-11-28 12:00 UTC = 15:00 MSK), MOEX/FORTS are blocked,
        # while NASDAQ / Gold / Oil (traded via futures) and Crypto remain open 24/7!
        sat_ts = 1_795_867_200.0  # Saturday 2026-11-28 12:00 UTC
        self.assertFalse(get_market_session_status('MOEX:SBER', sat_ts)['open'])
        self.assertFalse(get_market_session_status('FORTS:USDRUBF', sat_ts)['open'])
        self.assertTrue(get_market_session_status('NASDAQ:NVDA', sat_ts)['open'])
        self.assertTrue(get_market_session_status('NASDAQ:NDX', sat_ts)['open'])
        self.assertTrue(get_market_session_status('NASDAQ:XAUUSD', sat_ts)['open'])
        self.assertTrue(get_market_session_status('NASDAQ:UKOIL', sat_ts)['open'])
        self.assertTrue(get_market_session_status('CRYPTO:BTCUSDT', sat_ts)['open'])

        # Night hours on Wednesday (01:00 UTC = 04:00 MSK): MOEX & FORTS closed, NASDAQ & Gold 24/7 open!
        wed_night_ts = 1_795_568_400.0  # Wednesday 2026-11-25 01:00 UTC (04:00 MSK)
        self.assertFalse(get_market_session_status('MOEX:SBER', wed_night_ts)['open'])
        self.assertFalse(get_market_session_status('FORTS:USDRUBF', wed_night_ts)['open'])
        self.assertTrue(get_market_session_status('NASDAQ:NVDA', wed_night_ts)['open'])
        self.assertTrue(get_market_session_status('NASDAQ:XAUUSD', wed_night_ts)['open'])

        # Published MOEX holiday sessions are neither the normal weekday schedule nor fully closed.
        from datetime import datetime, timezone
        def _utc_ts(y, mo, d, h, minute=0):
            return datetime(y, mo, d, h, minute, tzinfo=timezone.utc).timestamp()
        may1_before = _utc_ts(2026, 5, 1, 6, 30)  # 09:30 MSK, before the additional session
        may1_open = _utc_ts(2026, 5, 1, 7, 15)    # 10:15 MSK
        may1_evening = _utc_ts(2026, 5, 1, 20, 0) # 23:00 MSK
        self.assertFalse(get_market_session_status('MOEX:SBER', may1_before)['open'])
        self.assertTrue(get_market_session_status('MOEX:SBER', may1_open)['open'])
        self.assertFalse(get_market_session_status('MOEX:SBER', may1_evening)['open'])
        self.assertTrue(get_market_session_status('FORTS:IMOEXF', may1_evening)['open'])
        self.assertFalse(get_market_session_status('MOEX:SBER', _utc_ts(2026, 12, 31, 9))['open'])
        jan7_open = _utc_ts(2027, 1, 7, 7, 15)
        self.assertTrue(get_market_session_status('MOEX:SBER', jan7_open)['open'])
        self.assertTrue(get_market_session_status('FORTS:IMOEXF', jan7_open)['open'])

        # Weekend DSVd sessions are open only on dates published by MOEX; holiday auction
        # opens at 09:50, while radar/trading checks become active at 10:00 MSK.
        sat_open_2026 = _utc_ts(2026, 11, 21, 12, 0)
        self.assertTrue(get_market_session_status('MOEX:SBER', sat_open_2026)['open'])
        self.assertTrue(get_market_session_status('FORTS:USDRUBF', sat_open_2026)['open'])
        self.assertFalse(get_market_session_status('MOEX:SBER', _utc_ts(2026, 12, 5, 12, 0))['open'])
        self.assertFalse(get_market_session_status('FORTS:USDRUBF', _utc_ts(2026, 11, 28, 12, 0))['open'])

        # On 20 Feb 2027 the exchange uses its standard weekday schedule, not weekend DSVd.
        working_sat = _utc_ts(2027, 2, 20, 7, 15)
        self.assertTrue(get_market_session_status('MOEX:SBER', working_sat)['open'])
        self.assertTrue(get_market_session_status('FORTS:IMOEXF', working_sat)['open'])
        self.assertIn('рабочая суббота', get_market_session_status('MOEX:SBER', working_sat)['schedule'])
        self.assertIn('рабочая суббота', get_market_session_status('FORTS:IMOEXF', working_sat)['schedule'])

        weekend_auction = get_market_session_status('MOEX:SBER', _utc_ts(2027, 2, 27, 6, 55))
        self.assertFalse(weekend_auction['open'])
        self.assertIn('Аукцион открытия', weekend_auction['label'])
        self.assertIn('09:50–19:00', weekend_auction['schedule'])
        sat_open_2027 = _utc_ts(2027, 2, 27, 7, 15)
        self.assertTrue(get_market_session_status('MOEX:SBER', sat_open_2027)['open'])
        self.assertTrue(get_market_session_status('FORTS:USDRUBF', sat_open_2027)['open'])
        self.assertFalse(get_market_session_status('MOEX:SBER', _utc_ts(2027, 2, 27, 17, 15))['open'])
        self.assertFalse(get_market_session_status('MOEX:SBER', _utc_ts(2027, 3, 20, 12, 0))['open'])
        self.assertFalse(get_market_session_status('FORTS:USDRUBF', _utc_ts(2027, 5, 8, 12, 0))['open'])

        _term_mod.MARKET_CLOCK_OVERRIDE = lambda: sat_ts
        r_closed_own = await client.post(
            '/api/terminal/trades',
            headers={'X-Terminal-Token': owner_tok, 'X-Device-Id': 'w16_own'},
            json={'symbol': 'MOEX:SBER', 'tf': '1H', 'direction': 'LONG', 'market_now': True, 'entry_price': 300.0, 'deposit_rub': '1.000.000'},
        )
        self.assertEqual(r_closed_own.status, 400)
        closed_err = await r_closed_own.json()
        self.assertTrue(closed_err['market_closed'])
        self.assertIn('закрыт', closed_err['error'])

        # NASDAQ & Gold are 24/7 open even on Saturday (for signals & futures trading)!
        r_nasdaq_ok = await client.post(
            '/api/terminal/trades',
            headers={'X-Terminal-Token': sub_tok, 'X-Device-Id': 'w16_sub'},
            json={'symbol': 'NASDAQ:NVDA', 'tf': '1H', 'direction': 'LONG', 'market_now': True, 'entry_price': 142.5, 'deposit_rub': '500.000'},
        )
        self.assertEqual(r_nasdaq_ok.status, 200)
        self.assertEqual((await r_nasdaq_ok.json())['trade']['deposit_rub'], 500_000.0)

        # Meanwhile Crypto 24/7 also remains open on Saturday!
        r_crypto_ok = await client.post(
            '/api/terminal/trades',
            headers={'X-Terminal-Token': owner_tok, 'X-Device-Id': 'w16_own'},
            json={'symbol': 'CRYPTO:BTCUSDT', 'tf': '1H', 'direction': 'LONG', 'market_now': True, 'entry_price': 94500.0, 'deposit_rub': '1.500.000'},
        )
        self.assertEqual(r_crypto_ok.status, 200)
        self.assertEqual((await r_crypto_ok.json())['trade']['deposit_rub'], 1_500_000.0)

        # Candles endpoint exposes live market_open=False on Saturday for MOEX:SBER and market_open=True for NASDAQ:NVDA
        c_meta = (await (await client.get('/api/terminal/candles?symbol=MOEX:SBER&tf=1H', headers={'X-Terminal-Token': owner_tok, 'X-Device-Id': 'w16_own'})).json())['meta']
        self.assertFalse(c_meta['market_open'])
        c_nasdaq_meta = (await (await client.get('/api/terminal/candles?symbol=NASDAQ:NVDA&tf=1H', headers={'X-Terminal-Token': owner_tok, 'X-Device-Id': 'w16_own'})).json())['meta']
        self.assertTrue(c_nasdaq_meta['market_open'])

        # 3. Wave-17: Send chart drawing PNG to chat (/api/terminal/send-chart) for both Owner and Subscriber
        tiny_png_b64 = (
            'data:image/png;base64,'
            'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC'
        )
        photo_calls = []

        async def _fake_send_photo(chat_id, photo=None, caption=None, parse_mode=None, reply_markup=None, **kw):
            photo_calls.append({'chat_id': chat_id, 'caption': caption or '', 'reply_markup': reply_markup})

        self.bot.send_photo.side_effect = _fake_send_photo

        # Owner sends chart drawing to club channel/chat + self
        r_send_own = await client.post(
            '/api/terminal/send-chart',
            headers={'X-Terminal-Token': owner_tok, 'X-Device-Id': 'w16_own'},
            json={
                'symbol': 'NASDAQ:NDX',
                'tf': '1H',
                'caption': 'Зона лонга по фьючерсу NASDAQ 100',
                'png_b64': tiny_png_b64,
                'channel_ids': [str(CHANNEL)],
                'to_self': True,
                'to_members': False,
            },
        )
        self.assertEqual(r_send_own.status, 200)
        res_send_own = await r_send_own.json()
        self.assertTrue(res_send_own['ok'])
        self.assertGreaterEqual(res_send_own['sent_count'], 2)
        self.assertTrue(any(int(c['chat_id']) == int(CHANNEL) and 'Зона лонга' in c['caption'] for c in photo_calls))

        # Subscriber bootstrap receives club_channels and sends chart drawing + question to Author & club chat
        sub_boot = await (await client.get('/api/terminal/bootstrap', headers={'X-Terminal-Token': sub_tok, 'X-Device-Id': 'w16_sub'})).json()
        self.assertTrue(isinstance(sub_boot.get('club_channels'), list))

        photo_calls.clear()
        r_send_sub = await client.post(
            '/api/terminal/send-chart',
            headers={'X-Terminal-Token': sub_tok, 'X-Device-Id': 'w16_sub'},
            json={
                'symbol': 'MOEX:SBER',
                'tf': '4H',
                'caption': 'Верно ли отметил уровень поддержки?',
                'png_b64': tiny_png_b64,
                'channel_ids': [str(CHANNEL)],
                'to_self': True,
                'to_author': True,
            },
        )
        self.assertEqual(r_send_sub.status, 200)
        res_send_sub = await r_send_sub.json()
        self.assertTrue(res_send_sub['ok'])
        self.assertTrue(any(int(c['chat_id']) == int(ADMIN) and 'Верно ли отметил уровень' in c['caption'] for c in photo_calls))

        # 4. Verify Wave-16, Wave-17 & Wave-18 UI controls (including Telegram Mini App swipe lock, sticky mobile trade dock & vertical squeeze)
        ui_txt = UI_PATH.read_text(encoding='utf-8')
        self.assertIn('id="repOrderRubInp"', ui_txt)
        self.assertIn('id="repBankPop"', ui_txt)
        self.assertIn('id="repCapInput"', ui_txt)
        self.assertIn('id="tdMarketClosedBox"', ui_txt)
        self.assertIn('id="sendChartChatBtn"', ui_txt)
        self.assertIn('id="sendChartModal"', ui_txt)
        self.assertIn('id="vSqueezeBtn"', ui_txt)
        self.assertIn('id="vExpandBtn"', ui_txt)
        self.assertIn('class="td-sticky-actions"', ui_txt)
        self.assertIn('disableVerticalSwipes', ui_txt)
        self.assertIn('web_app_setup_swipe_behavior', ui_txt)
        self.assertIn('function fmtRubWithPct', ui_txt)
        self.assertIn('function getExchangeSessionStatus', ui_txt)

    async def test_wave19_before_after_case_card_and_upcoming_event_warnings(self):
        from terminal import UI_PATH, MarketHub

        t0 = now()
        sub_uid = 939019
        self.db.grant(sub_uid, 30, t0)
        owner_tok = self.db.get_or_create_terminal_token(ADMIN, t0)
        client = await self._make_client()

        # 1. Corporate & Macro event calendar returns rich warnings across MOEX, NASDAQ & CRYPTO
        hub = MarketHub()
        try:
            nasdaq_evs = await hub.get_corporate_events('NASDAQ:NVDA', 142.0, include_macro=True)
            self.assertTrue(any(e['kind'] in {'fomc_rate', 'us_cpi', 'earnings'} and 'impact_hint' in e for e in nasdaq_evs))
            crypto_evs = await hub.get_corporate_events('CRYPTO:BTCUSDT', 95000.0, include_macro=True)
            self.assertTrue(any(e['kind'] in {'fomc_rate', 'us_cpi'} for e in crypto_evs))
            idx_evs = await hub.get_corporate_events('INDEX:IMOEX', 2800.0, include_macro=True)
            self.assertTrue(any(e['kind'] == 'cbr_rate' and 'hours_left' in e for e in idx_evs))
        finally:
            await hub.close()

        # 2. Before/After Case Card (#3) publishes to both paid club channel AND public free promo channel (@MyFreePromo)
        tiny_png_b64 = (
            'data:image/png;base64,'
            'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC'
        )
        sent_photos = []

        async def _fake_send_photo(chat_id, photo=None, caption=None, parse_mode=None, reply_markup=None, **kw):
            sent_photos.append({'chat_id': str(chat_id), 'caption': caption or '', 'reply_markup': reply_markup})

        self.bot.send_photo.side_effect = _fake_send_photo

        r_case = await client.post(
            '/api/terminal/send-chart',
            headers={'X-Terminal-Token': owner_tok, 'X-Device-Id': 'w19_own'},
            json={
                'symbol': 'MOEX:MTLR',
                'tf': '1H',
                'card_kind': 'case_card',
                'caption': '✅ Отработка идеи по #MTLR: вход 40.14 → выход 40.71 (+2.84%)',
                'png_b64': tiny_png_b64,
                'channel_ids': [str(CHANNEL)],
                'public_channel': '@MyFreePromo',
                'to_self': True,
            },
        )
        self.assertEqual(r_case.status, 200)
        case_json = await r_case.json()
        self.assertTrue(case_json['ok'])
        self.assertGreaterEqual(case_json['sent_count'], 3)
        self.assertTrue(any(p['chat_id'] == '@MyFreePromo' and 'ОТРАБОТКА СИГНАЛА КЛУБА: ДО / ПОСЛЕ' in p['caption'] for p in sent_photos))
        self.assertEqual(self.db.get('public_case_channel'), '@MyFreePromo')

        # 3. Approaching pending limit order notification ('near_entry')
        sent_msgs = []

        async def _fake_send_msg(chat_id, text='', **kw):
            sent_msgs.append({'chat_id': int(chat_id), 'text': text})

        self.bot.send_message.side_effect = _fake_send_msg
        await self.app.notify_trade_event(
            {
                'id': 777,
                'symbol': 'MOEX:MTLR',
                'timeframe': '1H',
                'direction': 'LONG',
                'entry_price': 40.00,
                'current_price': 40.11,
                'near_dist_pct': 0.28,
                'deposit_rub': 5_000_000,
                'leverage': 2.0,
                'is_demo': 0,
                'notify_club': 1,
            },
            event_override='near_entry',
        )
        self.assertTrue(any('ПРИГОТОВЬТЕСЬ: ЦЕНА У ЛИМИТНОГО УРОВНЯ АВТОРА' in m['text'] for m in sent_msgs))

        # 4. Verify UI elements for #3 and #7
        ui_txt = UI_PATH.read_text(encoding='utf-8')
        self.assertIn('id="caseCardModal"', ui_txt)
        self.assertIn('function buildBeforeAfterCasePngDataUrl', ui_txt)
        self.assertIn('id="tdEventWarnBox"', ui_txt)
        self.assertIn('function syncTradeDraftEventWarning', ui_txt)

    async def test_wave20_audit_fixes_24h_extremes_deeplinks_referral_and_ui_perf(self):
        import terminal as _term_mod
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from terminal import UI_PATH

        t0 = now()
        sub_uid = 959001
        self.db.grant(sub_uid, 30, t0)
        owner_tok = self.db.get_or_create_terminal_token(ADMIN, t0)
        sub_tok = self.db.get_or_create_terminal_token(sub_uid, t0)
        client = await self._make_client()

        # 1. Bootstrap returns working referral_code & referral_link matching /start ref_<uid>
        self.app.bot_username = AsyncMock(return_value='club_invest_bot')
        boot = await (await client.get(
            '/api/terminal/bootstrap',
            headers={'X-Terminal-Token': sub_tok, 'X-Device-Id': 'w20_sub'},
        )).json()
        self.assertTrue(boot['ok'])
        self.assertEqual(boot['referral_code'], str(sub_uid))
        self.assertEqual(boot['referral_link'], f'https://t.me/club_invest_bot?start=ref_{sub_uid}')

        # 2. Live 24h 'high'/'low' extremes in MarketHub quotes MUST NOT falsely stop out active trades
        #    or falsely fill pending limit orders before current live price crosses entry!
        tr_act = self.db.create_terminal_trade(
            ADMIN, 'CRYPTO:BTCUSDT', '1H', 'LONG',
            entry_price=95000.0, tp_price=99000.0, sl_price=93500.0,
            deposit_rub=2_000_000.0, current_price=95000.0, market_now=True, notify_club=False, at=t0,
        )
        tr_pend = self.db.create_terminal_trade(
            ADMIN, 'CRYPTO:ETHUSDT', '1H', 'LONG',
            entry_price=3100.0, tp_price=3400.0, sl_price=2980.0,
            deposit_rub=2_000_000.0, current_price=3250.0, market_now=False, notify_club=False, at=t0,
        )
        self.assertEqual(tr_pend['status'], 'pending')

        # Quote has 24h low=91000 (< SL 93500!) and 24h low=3020 (< pending entry 3100!),
        # while live prices are still 95100 and 3230 -> NEITHER should trigger!
        evs_stale = self.db.evaluate_active_trades({
            'CRYPTO:BTCUSDT': {'price': 95100.0, 'high': 97000.0, 'low': 91000.0},
            'CRYPTO:ETHUSDT': {'price': 3230.0, 'high': 3350.0, 'low': 3020.0},
        }, at=t0 + 10)
        self.assertEqual(evs_stale, [])
        self.assertEqual(self.db.get_terminal_trade(tr_act['id'])['status'], 'active')
        self.assertEqual(self.db.get_terminal_trade(tr_pend['id'])['status'], 'pending')

        # Now ETH gaps across pending limit 3100 (from 3230 down to 3085, >0.15% away) -> directional cross fills cleanly!
        evs_cross = self.db.evaluate_active_trades({
            'CRYPTO:ETHUSDT': {'price': 3085.0, 'high': 3350.0, 'low': 3020.0},
        }, at=t0 + 20)
        self.assertEqual(len(evs_cross), 1)
        self.assertEqual(evs_cross[0]['event'], 'entered')
        self.assertEqual(self.db.get_terminal_trade(tr_pend['id'])['status'], 'active')

        # 3. Auto Stop-Loss persists enriched loss_reason into DB (set_trade_loss_reason + event=='sl'),
        #    while closed MOEX session on Saturday protects MOEX trades from off-hours phantom triggers!
        tr_moex = self.db.create_terminal_trade(
            ADMIN, 'MOEX:SBER', '1H', 'LONG',
            entry_price=300.0, tp_price=320.0, sl_price=294.0,
            deposit_rub=5_000_000.0, current_price=300.0, market_now=True, notify_club=False, at=t0,
        )
        sat_ts = 1_795_867_200.0  # Saturday 2026-11-28 12:00 UTC (MOEX closed, CRYPTO/NASDAQ open 24/7)
        prev_clock = _term_mod.MARKET_CLOCK_OVERRIDE
        try:
            _term_mod.MARKET_CLOCK_OVERRIDE = lambda: sat_ts
            hub = client.app[_term_mod.HUB_KEY]
            orig_qm = hub.quotes_map

            async def _fake_qm(*_a, **_kw):
                return {
                    'MOEX:SBER': {'symbol': 'MOEX:SBER', 'price': 290.0, 'high': 305.0, 'low': 289.0, 'change_pct': -3.3},
                    'CRYPTO:BTCUSDT': {'symbol': 'CRYPTO:BTCUSDT', 'price': 93200.0, 'high': 97000.0, 'low': 91000.0, 'change_pct': -2.0},
                }

            hub.quotes_map = _fake_qm
            try:
                await client.get('/api/terminal/trades', headers={'X-Terminal-Token': owner_tok, 'X-Device-Id': 'w20_own'})
            finally:
                hub.quotes_map = orig_qm
        finally:
            _term_mod.MARKET_CLOCK_OVERRIDE = prev_clock

        # MOEX:SBER stayed active during Saturday market closure, while 24/7 CRYPTO:BTCUSDT hit SL and persisted loss_reason!
        self.assertEqual(self.db.get_terminal_trade(tr_moex['id'])['status'], 'active')
        btc_closed = self.db.get_terminal_trade(tr_act['id'])
        self.assertEqual(btc_closed['status'], 'sl')
        self.assertTrue(bool(btc_closed.get('loss_reason')), 'Auto SL must persist enriched loss_reason in DB')

        # 4. Deep-links: term_CRYPTO_FUT_BTCUSDT__15m -> CRYPTO_FUT:BTCUSDT & promo_case -> showcase + UTM
        captured_term = {}

        async def _spy_term_panel(_m, _uid, *, owner_mode=False, symbol='MOEX:SBER', tf='1H', edit=True):
            captured_term['symbol'] = symbol
            captured_term['tf'] = tf

        orig_tp = self.app.terminal_panel
        orig_show = self.app.live_results_showcase_panel
        showcase_called = []
        self.app.terminal_panel = _spy_term_panel
        self.app.live_results_showcase_panel = AsyncMock(side_effect=lambda *_a, **_kw: showcase_called.append(True))
        try:
            fake_user = SimpleNamespace(
                id=959099, username='fut_trader', first_name='Alex', last_name='',
                full_name='Alex', language_code='ru', is_premium=False,
            )
            fake_msg = SimpleNamespace(
                from_user=fake_user,
                chat=SimpleNamespace(id=959099, type='private'),
                answer=AsyncMock(),
            )
            await self.app.start(fake_msg, SimpleNamespace(args='term_CRYPTO_FUT_BTCUSDT__15m'))
            self.assertEqual(captured_term.get('symbol'), 'CRYPTO_FUT:BTCUSDT')
            self.assertEqual(captured_term.get('tf'), '15m')

            await self.app.start(fake_msg, SimpleNamespace(args='promo_case'))
            self.assertEqual(len(showcase_called), 1)
            u_row = self.db.one('SELECT slug FROM user_sources WHERE uid=?', 959099)
            self.assertEqual(u_row['slug'], 'promo_case')
        finally:
            self.app.terminal_panel = orig_tp
            self.app.live_results_showcase_panel = orig_show

        # 5. Dynamic portfolio % share in notify_trade_event (2M / 20M = 10%, not hardcoded 25%)
        sent_texts = []
        orig_send = self.app.bot.send_message

        async def _cap_send(chat_id, text, **kw):
            sent_texts.append(text)
            return SimpleNamespace(message_id=777)

        self.app.bot.send_message = _cap_send
        try:
            await self.app.notify_trade_event({
                **tr_act,
                'status': 'active',
                'deposit_rub': 2_000_000.0,
                'notify_club': 1,
                'event': 'entered',
            })
        finally:
            self.app.bot.send_message = orig_send
        self.assertTrue(any('10% от 20 млн ₽' in t for t in sent_texts))

        # 6. Verify frontend performance & safety guards in terminal_ui.html
        ui_txt = UI_PATH.read_text(encoding='utf-8')
        self.assertIn('function scheduleDraw(', ui_txt)
        self.assertIn('let _submittingTradeDraft = false;', ui_txt)
        self.assertNotIn('confirmNewTradeBtn">💼 Запустить сделку (5 млн ₽)', ui_txt)

    async def test_wave21_second_audit_pending_close_partial_signal_modify_and_case_delivery(self):
        import io
        import openpyxl

        t0 = now()
        sub_uid = 969001
        self.db.grant(sub_uid, 30, t0)
        owner_tok = self.db.get_or_create_terminal_token(ADMIN, t0)
        sub_tok = self.db.get_or_create_terminal_token(sub_uid, t0)
        client = await self._make_client()

        # 1. Pending limit order CANNOT be market-closed via /close to mint fake PnL!
        pend_tr = self.db.create_terminal_trade(
            sub_uid, 'CRYPTO:BTCUSDT', '1H', 'LONG',
            entry_price=80000.0, tp_price=92000.0, sl_price=76000.0,
            deposit_rub=500_000.0, current_price=95000.0, market_now=False,
            notify_club=False, at=t0, is_demo=True,
        )
        self.assertEqual(pend_tr['status'], 'pending')
        r_bad_close = await client.post(
            f'/api/terminal/trades/{pend_tr["id"]}/close',
            headers={'X-Terminal-Token': sub_tok, 'X-Device-Id': 'w21_sub'},
            json={'close_price': 95000.0},
        )
        self.assertEqual(r_bad_close.status, 400)
        # Defense-in-depth: direct DB close_terminal_trade on pending also enforces 0 PnL
        db_closed_pend = self.db.close_terminal_trade(pend_tr['id'], 95000.0, at=t0 + 5)
        self.assertEqual(db_closed_pend['pnl_rub'], 0.0)
        self.assertEqual(db_closed_pend['pnl_pct'], 0.0)
        self.assertEqual(db_closed_pend['opened_at'], 0)
        pending_summary = self.db.summarize_terminal_trades(
            [db_closed_pend], starting_balance_rub=1_000_000, is_demo=True,
        )
        self.assertEqual(pending_summary['total_fees_rub'], 0.0)
        self.assertEqual(pending_summary['net_realized_pnl_rub'], 0.0)

        # 2. Manual 50% partial close (/partial) emits 'partial' event ("ЗАФИКСИРОВАНО 50% ПО РЫНКУ"), NOT "ОТКРЫТА СДЕЛКА"!
        act_tr = self.db.create_terminal_trade(
            ADMIN, 'CRYPTO:BTCUSDT', '1H', 'LONG',
            entry_price=90000.0, tp_price=99000.0, sl_price=87000.0,
            deposit_rub=4_000_000.0, current_price=90000.0, market_now=True,
            notify_club=True, at=t0, title='Пробой базы BTC',
        )
        self.bot.send_message.reset_mock()
        r_part = await client.post(
            f'/api/terminal/trades/{act_tr["id"]}/partial',
            headers={'X-Terminal-Token': owner_tok, 'X-Device-Id': 'w21_own'},
            json={'mark_price': 94500.0, 'notify_club': True},
        )
        self.assertEqual(r_part.status, 200)
        part_json = await r_part.json()
        self.assertEqual(part_json['trade']['event'], 'partial')
        await asyncio.sleep(0.08)
        part_msgs = [c.args[1] for c in self.bot.send_message.call_args_list if len(c.args) >= 2]
        self.assertTrue(any('ЗАФИКСИРОВАНО 50% ПО РЫНКУ' in m for m in part_msgs))
        self.assertFalse(any('ОТКРЫТА СДЕЛКА АВТОРА' in m for m in part_msgs))

        # 3. Level modify hierarchy validation (TP1 >= TP rejected; pending SL >= entry rejected)
        pend2 = self.db.create_terminal_trade(
            ADMIN, 'CRYPTO:ETHUSDT', '1H', 'LONG',
            entry_price=3000.0, tp1_price=3150.0, tp_price=3300.0, sl_price=2900.0,
            deposit_rub=2_000_000.0, current_price=3180.0, market_now=False, notify_club=False, at=t0,
        )
        r_bad_tp1 = await client.post(
            f'/api/terminal/trades/{pend2["id"]}/modify',
            headers={'X-Terminal-Token': owner_tok, 'X-Device-Id': 'w21_own'},
            json={'tp1_price': 3400.0, 'tp_price': 3300.0},
        )
        self.assertEqual(r_bad_tp1.status, 400)

        r_bad_pend_sl = await client.post(
            f'/api/terminal/trades/{pend2["id"]}/modify',
            headers={'X-Terminal-Token': owner_tok, 'X-Device-Id': 'w21_own'},
            json={'sl_price': 3050.0},
        )
        self.assertEqual(r_bad_pend_sl.status, 400)

        # 4. Public channel https://t.me/... normalization + HTML entity caption safety
        self.bot.send_photo.reset_mock()
        res_pub = await self.app.send_chart_drawing_to_chat(
            uid=ADMIN,
            role='admin',
            symbol='CRYPTO:BTCUSDT',
            tf='1H',
            caption_text='Тест <уровня> & фильтра ' * 40,
            public_channel='https://t.me/my_public_cases?utm=1',
            card_kind='case_card',
        )
        self.assertEqual(res_pub['sent_count'], 1)
        sent_target = self.bot.send_photo.call_args.args[0]
        sent_cap = self.bot.send_photo.call_args.kwargs['caption']
        self.assertEqual(sent_target, '@my_public_cases')
        self.assertLessEqual(len(sent_cap), 1024)
        self.assertNotIn('&amp', sent_cap.replace('&amp;', ''))  # zero broken HTML entities!

        # 5. Excel .xlsx export includes custom trade title comment
        r_xlsx = await client.get(
            '/api/terminal/trades/export.xlsx?scope=owner',
            headers={'X-Terminal-Token': owner_tok, 'X-Device-Id': 'w21_own'},
        )
        self.assertEqual(r_xlsx.status, 200)
        wb = openpyxl.load_workbook(io.BytesIO(await r_xlsx.read()))
        ws = wb['Журнал сделок']
        comments_col = [ws.cell(row=r, column=22).value or '' for r in range(2, ws.max_row + 1)]
        self.assertTrue(any('Пробой базы BTC' in c for c in comments_col))

    async def test_wave22_no_silent_setup_auto_trade_closed_market_and_limit_fill_label(self):
        import terminal as _term_mod

        # 1. UI guard: publishSetupBtn must NEVER auto-check pubAddTrade behind the Author's back
        with open(os.path.join(os.path.dirname(__file__), 'terminal_ui.html'), encoding='utf-8') as f:
            ui_html = f.read()
        self.assertNotIn("getElementById('pubAddTrade').checked = true", ui_html)
        self.assertIn("getElementById('pubAddTrade').checked = false", ui_html)

        client = await self._make_client()
        t_now = now()
        owner_tok = self.db.get_or_create_terminal_token(ADMIN, t_now)

        # 2. Closed-market guard on POST /api/terminal/setups when trade.enabled=True (Saturday MSK)
        prev_clock = _term_mod.MARKET_CLOCK_OVERRIDE
        try:
            # 2026-11-28 15:09 MSK (Saturday)
            _term_mod.MARKET_CLOCK_OVERRIDE = lambda: 1_795_867_740.0
            r_sat = await client.post(
                '/api/terminal/setups',
                headers={'X-Terminal-Token': owner_tok, 'X-Device-Id': 'w22_own'},
                json={
                    'symbol': 'MOEX:GMKN', 'tf': '1H',
                    'title': 'GMKN выходной разбор', 'note': 'Тест защиты',
                    'drawings': [], 'indicators': {}, 'notify_club': False,
                    'trade': {
                        'enabled': True, 'direction': 'LONG', 'market_now': True,
                        'entry_price': 108.36, 'tp1_price': 108.74, 'tp_price': 109.87, 'sl_price': 107.69,
                    },
                },
            )
            self.assertEqual(r_sat.status, 400)
            sat_data = await r_sat.json()
            self.assertTrue(sat_data.get('market_closed'))
        finally:
            _term_mod.MARKET_CLOCK_OVERRIDE = prev_clock

        # 3. Pending limit order filling on live quote tick emits limit_filled=True, does NOT double-fire TP1 on entry tick,
        #    and formats Telegram notification explicitly as a triggered limit order
        lim_tr = self.db.create_terminal_trade(
            ADMIN, 'MOEX:GMKN', '1H', 'LONG',
            108.36, 109.87, 107.69, 5_000_000.0,
            current_price=109.20, market_now=False, notify_club=True, at=t_now, tp1_price=108.74,
        )
        self.assertEqual(lim_tr['status'], 'pending')
        evs_fill = self.db.evaluate_active_trades(
            {'MOEX:GMKN': {'price': 108.36, 'high': 110.50, 'low': 107.10}},
            t_now + 60,
        )
        self.assertEqual(len(evs_fill), 1)
        self.assertEqual(evs_fill[0]['event'], 'entered')
        self.assertTrue(evs_fill[0].get('limit_filled'))

        self.bot.send_message.reset_mock()
        await self.app.notify_trade_event(evs_fill[0])
        sent_txts = [c.args[1] for c in self.bot.send_message.call_args_list if len(c.args) >= 2]
        self.assertTrue(any('ИСПОЛНЕНА ЛИМИТНАЯ ЗАЯВКА АВТОРА' in t for t in sent_txts))
        self.assertTrue(any('отложенная заявка' in t for t in sent_txts))

    async def test_wave23_neon_render_quota_ref_code_cvd_yellow_line_smc_dash_and_publish_open_trade(self):
        with open(os.path.join(os.path.dirname(__file__), 'terminal_ui.html'), encoding='utf-8') as f:
            ui_html = f.read()

        # 1. UI checks: CVD yellow whale line is OFF by default, SMC Pro box has separate topbar/modal/[✕] toggle,
        #    and open trades have '📢 В клуб' button
        self.assertIn('cvdWhaleLine: false', ui_html)
        self.assertIn('if (S.indicators.cvdWhaleLine)', ui_html)
        self.assertIn('id="toggleSmcDashBtn"', ui_html)
        self.assertIn('S._smcDashCloseRect', ui_html)
        self.assertIn('data-pub-trade=', ui_html)
        self.assertIn('id="adminStorageBtn"', ui_html)
        self.assertIn('id="referralModal"', ui_html)

        t_now = now()
        defs = self.db.get_terminal_prefs(999123)
        self.assertFalse(defs['indicators']['cvdWhaleLine'])

        # 2. Multi-Neon (2 accounts) + Render RAM/Disk/Bandwidth telemetry + cache trim + low-space owner alert
        shard2 = Store(os.path.join(self.tmp.name, 'neon_acc2.sqlite'))
        self.addCleanup(shard2.close)
        self.db.attach_secondary_market_store(shard2)
        self.db.save_cvd_bars_batch([('MOEX:SBER', 3600, t_now - 30 * 86400, 100.0, 50.0, 60.0, -10.0)], at=t_now - 30 * 86400)
        self.db.add_outbound_bandwidth_bytes(12 * 1024 * 1024, at=t_now)

        client = await self._make_client()
        owner_tok = self.db.get_or_create_terminal_token(ADMIN, t_now)
        sub_uid = 7701
        friend_uid = 7702
        self.db.save_user_profile(_mk_user(sub_uid, 'newbie_u'), t_now)
        self.db.save_user_profile(_mk_user(friend_uid, 'friend_u'), t_now)
        self.db.grant(friend_uid, 30, t_now, actor=ADMIN)
        self.db.activate_terminal_trial(sub_uid, ADMIN, t_now)
        sub_tok = self.db.get_or_create_terminal_token(sub_uid, t_now)

        r_st = await client.get(
            '/api/terminal/admin/storage',
            headers={'X-Terminal-Token': owner_tok, 'X-Device-Id': 'w23_own'},
        )
        self.assertEqual(r_st.status, 200)
        st_json = await r_st.json()
        qrep = st_json['storage_quota']
        self.assertEqual(qrep['neon_count'], 2)
        self.assertEqual(len(qrep['neon_accounts']), 2)
        self.assertGreater(qrep['neon_accounts'][0]['free_mb'], 0)
        self.assertGreater(qrep['render']['ram_limit_mb'], 0)
        self.assertGreaterEqual(qrep['render']['bw_used_mb'], 11.5)

        # Non-admin cannot read admin storage telemetry
        r_st_forb = await client.get(
            '/api/terminal/admin/storage',
            headers={'X-Terminal-Token': sub_tok, 'X-Device-Id': 'w23_sub'},
        )
        self.assertEqual(r_st_forb.status, 403)

        # Trim stale CVD bars across all shards
        r_trim = await client.post(
            '/api/terminal/admin/storage/trim',
            headers={'X-Terminal-Token': owner_tok, 'X-Device-Id': 'w23_own'},
            json={'keep_cvd_days': 14, 'keep_mcache_hours': 24},
        )
        self.assertEqual(r_trim.status, 200)
        trim_json = await r_trim.json()
        self.assertGreaterEqual(trim_json['deleted_cvd_rows'], 1)

        # Bot storage panel formatting
        html_storage = self.app._format_storage_quota_html(qrep)
        self.assertIn('Neon #1', html_storage)
        self.assertIn('Neon #2', html_storage)
        self.assertIn('Осталось свободно', html_storage)
        self.assertIn('ОЗУ (RAM)', html_storage)

        # 3. Manual Friend Referral Code input (via Terminal endpoint & Bot /ref command)
        r_ref_self = await client.post(
            '/api/terminal/referral/redeem',
            headers={'X-Terminal-Token': sub_tok, 'X-Device-Id': 'w23_sub'},
            json={'code': str(sub_uid)},
        )
        self.assertEqual(r_ref_self.status, 400)

        r_ref_ok = await client.post(
            '/api/terminal/referral/redeem',
            headers={'X-Terminal-Token': sub_tok, 'X-Device-Id': 'w23_sub'},
            json={'code': str(friend_uid)},
        )
        self.assertEqual(r_ref_ok.status, 200)
        ref_data = await r_ref_ok.json()
        self.assertEqual(ref_data['bound_referrer_id'], friend_uid)
        bonus_res = self.db.claim_referral_bonus(sub_uid, t_now)
        self.assertIsNotNone(bonus_res)
        self.assertEqual(bonus_res['inviter_id'], friend_uid)

        # Also verify pasting 'https://t.me/bot?start=ref_<uid>' via bind_referral_code
        sub2_uid = 7703
        self.db.save_user_profile(_mk_user(sub2_uid, 'newbie_two'), t_now)
        st_b2, info_b2 = self.db.bind_referral_code(sub2_uid, f'https://t.me/PremiumTradepars_bot?start=ref_{friend_uid}', t_now)
        self.assertEqual(st_b2, 'ok')
        self.assertEqual(info_b2['inviter_id'], friend_uid)

        # 4. Open Author trade quietly (notify_club=False), then click '📢 Опубликовать для клуба' on the open trade!
        self.db.ensure_primary_channel(CHANNEL, 'Закрытый Клуб', t_now)
        self.bot.send_message.reset_mock()
        self.bot.send_photo = AsyncMock()

        r_open_quiet = await client.post(
            '/api/terminal/trades',
            headers={'X-Terminal-Token': owner_tok, 'X-Device-Id': 'w23_own'},
            json={
                'symbol': 'CRYPTO:BTCUSDT', 'tf': '1H', 'direction': 'LONG',
                'market_now': True, 'entry_price': 95000.0, 'tp1_price': 96500.0,
                'tp_price': 99000.0, 'sl_price': 93500.0, 'notify_club': False,
            },
        )
        self.assertEqual(r_open_quiet.status, 200)
        quiet_tr = (await r_open_quiet.json())['trade']
        self.assertEqual(int(quiet_tr['notify_club']), 0)

        r_pub_tr = await client.post(
            f'/api/terminal/trades/{quiet_tr["id"]}/publish_club',
            headers={'X-Terminal-Token': owner_tok, 'X-Device-Id': 'w23_own'},
            json={
                'title': 'BTCUSDT: вход от поддержки',
                'note': 'Публикуем уже открытую сделку для клуба',
                'notify_club': True,
                'post_to_channels': True,
                'channel_ids': [str(CHANNEL)],
            },
        )
        self.assertEqual(r_pub_tr.status, 200)
        pub_tr_data = await r_pub_tr.json()
        self.assertEqual(int(pub_tr_data['trade']['notify_club']), 1)
        self.assertGreater(int(pub_tr_data['setup_id']), 0)
        await asyncio.sleep(0.08)
        self.assertTrue(self.bot.send_photo.called)
        sent_club_msgs = [c.args[1] for c in self.bot.send_message.call_args_list if len(c.args) >= 2]
        self.assertTrue(any('ОТКРЫТА СДЕЛКА АВТОРА' in t and 'BTCUSDT' in t for t in sent_club_msgs))

    async def test_wave24_cbr_live_news_window_and_auto_sniper(self):
        from terminal import UI_PATH, parse_cbr_hd_base_html, parse_cbr_keypr_html

        # 1. Official Bank of Russia press release parser (cut by 50 bp from 14.00% to 13.50% + forward guidance)
        sample_cut_html = '''
        <html><head><title>Банк России принял решение снизить ключевую ставку на 50 б.п., до 13,50% годовых | Банк России</title></head>
        <body>
          <p>Совет директоров Банка России 18 декабря 2026 года принял решение снизить ключевую ставку на 50 б.п., до 13,50% годовых.
          Инфляционное давление продолжает устойчиво замедляться. Банк России будет оценивать целесообразность дальнейшего снижения ключевой ставки на ближайших заседаниях.</p>
          <p>Следующее заседание Совета директоров Банка России, на котором будет рассматриваться вопрос об уровне ключевой ставки, запланировано на 12 февраля 2027 года.</p>
        </body></html>
        '''
        parsed = parse_cbr_keypr_html(sample_cut_html)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed['release_date'], '2026-12-18')
        self.assertAlmostEqual(parsed['new_rate'], 13.5)
        self.assertAlmostEqual(parsed['prev_rate_inferred'], 14.0)
        self.assertEqual(parsed['bp_delta'], -50)
        self.assertEqual(parsed['action'], 'cut')
        self.assertIn('дальнейшего снижения', parsed['guidance'])
        self.assertEqual(parsed['next_meeting_from_press'], '2027-02-12')

        hd_rows = parse_cbr_hd_base_html('<table><tr><td>18.12.2026</td><td>13,50</td></tr><tr><td>17.12.2026</td><td>14,00</td></tr></table>')
        self.assertEqual(hd_rows, [('2026-12-18', 13.5), ('2026-12-17', 14.0)])

        # 2. Rule condition matcher checks
        self.assertTrue(Store.match_cbr_rule_condition('cut_by_gte', 0.5, 14.0, 13.5))
        self.assertTrue(Store.match_cbr_rule_condition('cut_by_gte', 0.5, 14.0, 13.0))
        self.assertFalse(Store.match_cbr_rule_condition('cut_by_gte', 0.5, 14.0, 13.75))
        self.assertTrue(Store.match_cbr_rule_condition('cut_exact', 0.5, 14.0, 13.5))
        self.assertFalse(Store.match_cbr_rule_condition('cut_exact', 0.5, 14.0, 13.0))
        self.assertTrue(Store.match_cbr_rule_condition('rate_lte', 13.5, 14.0, 13.5))
        self.assertTrue(Store.match_cbr_rule_condition('hike_by_gte', 0.5, 14.0, 14.5))
        self.assertTrue(Store.match_cbr_rule_condition('unchanged', 0.0, 14.0, 14.0))

        # 3. End-to-end API: create CBR auto-rule (if rate cut by 0.5% from 14% -> 13.5%, go LONG SBER & VTBR)
        t0 = now()
        owner_tok = self.db.get_or_create_terminal_token(ADMIN, t0)
        client = await self._make_client()

        r_create = await client.post(
            '/api/terminal/cbr/rules',
            headers={'X-Terminal-Token': owner_tok, 'X-Device-Id': 'w24_own'},
            json={
                'scope': 'owner',
                'condition_type': 'cut_by_gte',
                'target_value': 0.5,
                'ref_rate': 14.0,
                'direction': 'LONG',
                'symbols': ['MOEX:SBER', 'VTBR'],
                'timeframe': '15m',
                'deposit_rub': '3.000.000',
                'leverage': 1.0,
                'tp1_pct': 1.5,
                'tp_pct': 3.5,
                'sl_pct': 1.2,
                'notify_club': True,
            },
        )
        self.assertEqual(r_create.status, 200)
        created_data = await r_create.json()
        self.assertTrue(created_data['ok'])
        rule = created_data['rule']
        self.assertEqual(rule['symbols'], ['MOEX:SBER', 'MOEX:VTBR'])
        self.assertEqual(int(rule['active']), 1)

        # Dry-run preview (execute_trades=False): computes exact live prices without opening trades or disarming rule
        r_sim_dry = await client.post(
            '/api/terminal/cbr/simulate',
            headers={'X-Terminal-Token': owner_tok, 'X-Device-Id': 'w24_own'},
            json={'prev_rate': 14.0, 'new_rate': 13.5, 'execute_trades': False},
        )
        self.assertEqual(r_sim_dry.status, 200)
        dry_data = await r_sim_dry.json()
        self.assertEqual(dry_data['sniper_result']['matched_count'], 1)
        self.assertEqual(dry_data['sniper_result']['opened_count'], 0)
        self.assertEqual(len(dry_data['sniper_result']['preview_orders']), 2)
        self.assertEqual(int(dry_data['rules'][0]['active']), 1)

        # Non-matching release (rate unchanged at 14.0%): 0 matched, 0 opened
        r_sim_hold = await client.post(
            '/api/terminal/cbr/simulate',
            headers={'X-Terminal-Token': owner_tok, 'X-Device-Id': 'w24_own'},
            json={'prev_rate': 14.0, 'new_rate': 14.0, 'execute_trades': True},
        )
        hold_data = await r_sim_hold.json()
        self.assertEqual(hold_data['sniper_result']['matched_count'], 0)
        self.assertEqual(hold_data['sniper_result']['opened_count'], 0)

        # Matching live execution (14.0% -> 13.5%): opens LONG in SBER and VTBR immediately with setup_tag='cbr_auto'!
        r_sim_exec = await client.post(
            '/api/terminal/cbr/simulate',
            headers={'X-Terminal-Token': owner_tok, 'X-Device-Id': 'w24_own'},
            json={'prev_rate': 14.0, 'new_rate': 13.5, 'execute_trades': True, 'notify_tg_test': True},
        )
        self.assertEqual(r_sim_exec.status, 200)
        exec_data = await r_sim_exec.json()
        self.assertEqual(exec_data['sniper_result']['matched_count'], 1)
        self.assertEqual(exec_data['sniper_result']['opened_count'], 2)
        opened_syms = {t['symbol'] for t in exec_data['sniper_result']['opened_trades']}
        self.assertEqual(opened_syms, {'MOEX:SBER', 'MOEX:VTBR'})
        for t in exec_data['sniper_result']['opened_trades']:
            self.assertEqual(t['setup_tag'], 'cbr_auto')
            self.assertEqual(t['status'], 'active')
            self.assertGreater(float(t['tp_price']), float(t['entry_price']))
            self.assertLess(float(t['sl_price']), float(t['entry_price']))
        self.assertEqual(int(exec_data['rules'][0]['active']), 0)
        self.assertAlmostEqual(float(exec_data['rules'][0]['triggered_rate']), 13.5)

        # Idempotency: repeating the trigger does not fire already-triggered rule twice
        r_sim_again = await client.post(
            '/api/terminal/cbr/simulate',
            headers={'X-Terminal-Token': owner_tok, 'X-Device-Id': 'w24_own'},
            json={'prev_rate': 14.0, 'new_rate': 13.5, 'execute_trades': True},
        )
        again_data = await r_sim_again.json()
        self.assertEqual(again_data['sniper_result']['opened_count'], 0)

        # 4. Strict Author-only role enforcement + On-Chart Undo button verification
        r_admin_rule_default = await client.post(
            '/api/terminal/cbr/rules',
            headers={'X-Terminal-Token': owner_tok, 'X-Device-Id': 'w24_own'},
            json={
                'scope': 'demo',  # Author CBR rules always execute on Author live account (is_demo=0)
                'condition_type': 'cut_by_gte',
                'target_value': 0.5,
                'symbols': ['MOEX:SBER'],
            },
        )
        adm_r_data = await r_admin_rule_default.json()
        self.assertTrue(adm_r_data['ok'])
        self.assertEqual(int(adm_r_data['rule']['is_demo']), 0)

        # Ordinary paid subscriber MUST receive 403 admin_only on ALL CBR endpoints, case_card, and owner Excel export
        sub_uid_cbr = 777240
        self.db.grant(sub_uid_cbr, 30, t0, actor=ADMIN)
        sub_tok_cbr = self.db.get_or_create_terminal_token(sub_uid_cbr, t0)
        sub_hdr = {'X-Terminal-Token': sub_tok_cbr, 'X-Device-Id': 'w24_sub'}
        self.assertEqual((await client.get('/api/terminal/cbr/status', headers=sub_hdr)).status, 403)
        self.assertEqual((await client.post('/api/terminal/cbr/rules', headers=sub_hdr, json={'symbols': ['MOEX:SBER']})).status, 403)
        self.assertEqual((await client.delete(f'/api/terminal/cbr/rules/{rule["id"]}', headers=sub_hdr)).status, 403)
        self.assertEqual((await client.post('/api/terminal/cbr/simulate', headers=sub_hdr, json={'new_rate': 13.5})).status, 403)
        self.assertEqual((await client.get('/api/terminal/trades/export.xlsx?scope=owner', headers=sub_hdr)).status, 403)
        self.assertEqual((await client.post('/api/terminal/send-chart', headers=sub_hdr, json={'card_kind': 'case_card', 'png_b64': 'data:image/png;base64,iVBORw0KGgo='})).status, 403)

        ui_txt = UI_PATH.read_text('utf-8')
        self.assertIn('TradingGuru', ui_txt)
        self.assertNotIn('ClubView', ui_txt)
        self.assertNotIn('openNewTradeModal', ui_txt)
        self.assertIn('id="chartUndoBtn"', ui_txt)
        self.assertIn('id="cbrLiveBtn" style="display:none;', ui_txt)
        self.assertIn('id="cbrNewsOverlay"', ui_txt)
        self.assertIn('id="cbrAutoModal"', ui_txt)
        self.assertIn('value="cbr_auto"', ui_txt)

    async def test_setup_radar_rotation_market_scope_and_thresholds(self):
        import terminal as term_mod
        from terminal import MarketHub, _is_setup_radar_equity, _setup_radar_matching_signals

        self.assertTrue(_is_setup_radar_equity({
            'symbol': 'MOEX:SBER', 'ticker': 'SBER', 'cat': 'moex', 'class_code': 'TQBR', 'list_level': 1,
        }))
        self.assertTrue(_is_setup_radar_equity({
            'symbol': 'MOEX:SMLT', 'ticker': 'SMLT', 'cat': 'moex', 'class_code': 'TQBR', 'list_level': 3,
        }))
        self.assertFalse(_is_setup_radar_equity({
            'symbol': 'MOEX:OTC', 'ticker': 'OTC', 'cat': 'moex', 'class_code': 'TQBR', 'list_level': 4,
        }))
        self.assertFalse(_is_setup_radar_equity({
            'symbol': 'MOEX:ETF', 'ticker': 'ETF', 'cat': 'moex', 'class_code': 'TQTF',
        }))
        self.assertEqual(_setup_radar_matching_signals({
            'signals': ['ema_pullback', 'impulse', 'panic_rebound'], 'readiness_pct': 88, 'rvol': 2.0,
        }), ['impulse', 'panic_rebound'])
        self.assertEqual(_setup_radar_matching_signals({
            'signals': ['impulse'], 'readiness_pct': 87, 'rvol': 2.5,
        }), [])
        self.assertEqual(_setup_radar_matching_signals({
            'signals': ['panic_rebound'], 'readiness_pct': 91, 'rvol': 1.99,
        }), [])
        self.app.terminal_panel = AsyncMock()
        await self.app._dispatch_admin_button(self.m, 'toggle_setup_radar', '')
        self.assertEqual(self.db.get('terminal_setup_radar_enabled'), '1')
        await self.app._dispatch_admin_button(self.m, 'toggle_setup_radar', '')
        self.assertEqual(self.db.get('terminal_setup_radar_enabled'), '0')

        hub = MarketHub()
        hub.all_instruments = AsyncMock(return_value=[
            {'symbol': 'MOEX:SBER', 'ticker': 'SBER', 'cat': 'moex', 'class_code': 'TQBR', 'list_level': 1, 'price': 100, 'turnover': 100},
            {'symbol': 'MOEX:LKOH', 'ticker': 'LKOH', 'cat': 'moex', 'class_code': 'TQBR', 'list_level': 2, 'price': 200, 'turnover': 90},
            {'symbol': 'MOEX:OTC', 'ticker': 'OTC', 'cat': 'moex', 'class_code': 'TQBR', 'list_level': 4, 'price': 5, 'turnover': 1000},
            {'symbol': 'FORTS:SIH7', 'ticker': 'SIH7', 'cat': 'forts', 'price': 90, 'turnover': 20},
            {'symbol': 'FORTS:GLH7', 'ticker': 'GLH7', 'cat': 'commodity', 'price': 90, 'turnover': 10},
            {'symbol': 'NASDAQ:NVDA', 'ticker': 'NVDA', 'cat': 'nasdaq', 'price': 100, 'turnover': 9000},
        ])
        radar_now = float(term_mod.MARKET_CLOCK_OVERRIDE())
        radar_candle_start = int(radar_now // 900) * 900 - 39 * 900
        radar_candles = [
            {'t': radar_candle_start + i * 900, 'o': 100.0, 'h': 102.0, 'l': 99.0, 'c': 101.0, 'v': 1000.0}
            for i in range(40)
        ]
        hub.get_candles = AsyncMock(return_value=radar_candles)
        hub._analyze_screener_candles = lambda meta, candles, tf: {
            'symbol': meta['symbol'], 'signals': ['impulse'], 'readiness_pct': 90, 'rvol': 2.2,
        }
        cursors = {}
        first = await hub.scan_setup_radar(cursors, stock_batch=1, futures_batch=1)
        self.assertEqual(first['total_universe'], 4)
        self.assertEqual(first['scanned'], 2)
        self.assertEqual(
            {call.args[0] for call in hub.get_candles.await_args_list},
            {'MOEX:SBER', 'FORTS:SIH7'},
        )
        self.assertTrue(all(call.args[1] == '15m' for call in hub.get_candles.await_args_list))
        hub.get_candles.reset_mock()
        second = await hub.scan_setup_radar(cursors, stock_batch=1, futures_batch=1)
        self.assertEqual(
            {call.args[0] for call in hub.get_candles.await_args_list},
            {'MOEX:LKOH', 'FORTS:GLH7'},
        )
        self.assertEqual(len(first['items']) + len(second['items']), 4)

        # Closed MOEX/FORTS sessions are filtered before the radar fetches candles.
        hub.get_candles.reset_mock()
        term_mod.MARKET_CLOCK_OVERRIDE = lambda: 1_795_867_200.0  # Saturday 2026-11-28 12:00 UTC
        closed_scan = await hub.scan_setup_radar(cursors, stock_batch=1, futures_batch=1)
        self.assertEqual(closed_scan['scanned'], 0)
        self.assertEqual(closed_scan['closed_skipped'], 4)
        self.assertEqual(closed_scan['items'], [])
        self.assertIn('закрыт', closed_scan['closed_reason'].lower())
        hub.get_candles.assert_not_awaited()

        # A live session with stale 15m candles also cannot emit a new radar impulse.
        term_mod.MARKET_CLOCK_OVERRIDE = lambda: radar_now
        stale_start = int(radar_now) - 3 * 3600 - 39 * 900
        hub.get_candles.return_value = [
            {'t': stale_start + i * 900, 'o': 100.0, 'h': 102.0, 'l': 99.0, 'c': 101.0, 'v': 1000.0}
            for i in range(40)
        ]
        stale_scan = await hub.scan_setup_radar({'stocks': 0, 'futures': 0}, stock_batch=1, futures_batch=1)
        self.assertEqual(stale_scan['scanned'], 2)
        self.assertEqual(stale_scan['items'], [])

    async def test_screener_is_russian_only_and_always_offers_imoexf(self):
        import terminal as term_mod
        from terminal import MarketHub

        market = [
            {'symbol': 'MOEX:SBER', 'ticker': 'SBER', 'cat': 'moex', 'class_code': 'TQBR', 'list_level': 1, 'price': 100, 'turnover': 10},
            {'symbol': 'MOEX:OTC', 'ticker': 'OTC', 'cat': 'moex', 'class_code': 'TQBR', 'list_level': 4, 'price': 10, 'turnover': 9000},
            {'symbol': 'MOEX:ETF', 'ticker': 'ETF', 'cat': 'moex', 'class_code': 'TQTF', 'list_level': 1, 'price': 10, 'turnover': 9000},
            {'symbol': 'FORTS:MXH7', 'ticker': 'MXH7', 'cat': 'forts', 'price': 100, 'turnover': 900},
            {'symbol': 'FORTS:MMH7', 'ticker': 'MMH7', 'cat': 'forts', 'price': 100, 'turnover': 800},
            {'symbol': 'FORTS:RIH7', 'ticker': 'RIH7', 'cat': 'forts', 'price': 100, 'turnover': 700},
            {'symbol': 'FORTS:RMH7', 'ticker': 'RMH7', 'cat': 'forts', 'price': 100, 'turnover': 600},
            {'symbol': 'FORTS:RBH7', 'ticker': 'RBH7', 'cat': 'forts', 'price': 100, 'turnover': 500},
            {'symbol': 'FORTS:IMOEXF', 'ticker': 'IMOEXF', 'cat': 'forts', 'price': 100, 'turnover': 1},
            {'symbol': 'FORTS:SIH7', 'ticker': 'SIH7', 'cat': 'forts', 'price': 90, 'turnover': 10},
            {'symbol': 'FORTS:GLH7', 'ticker': 'GLH7', 'cat': 'commodity', 'is_commodity': True, 'price': 200, 'turnover': 50},
            {'symbol': 'NASDAQ:NVDA', 'ticker': 'NVDA', 'cat': 'nasdaq', 'price': 100, 'turnover': 99999},
            {'symbol': 'CRYPTO:BTCUSDT', 'ticker': 'BTCUSDT', 'cat': 'crypto', 'price': 100, 'turnover': 99999},
        ]
        hub = MarketHub()
        hub.all_instruments = AsyncMock(return_value=market)
        scan_now = float(term_mod.MARKET_CLOCK_OVERRIDE())
        candle_start = int(scan_now // 3600) * 3600 - 39 * 3600
        fresh_candles = [
            {'t': candle_start + i * 3600, 'o': 100.0, 'h': 102.0, 'l': 99.0, 'c': 101.0, 'v': 1000.0}
            for i in range(40)
        ]
        hub.get_candles = AsyncMock(return_value=fresh_candles)
        hub._analyze_screener_candles = lambda meta, _candles, _tf: {
            'symbol': meta['symbol'], 'signals': [], 'score': 0, 'readiness_pct': 0, 'rvol': 1,
        }

        all_result = await hub.scan_screener(cat='all', tf='1H')
        all_symbols = {item['symbol'] for item in all_result['items']}
        self.assertEqual(all_result['total_universe'], 8)  # 1 Russian share + 1 commodity + 6 Russian index futures
        self.assertIn('MOEX:SBER', all_symbols)
        self.assertIn('FORTS:GLH7', all_symbols)
        self.assertIn('FORTS:IMOEXF', all_symbols)  # pinned above higher-volume contracts in the combined view
        self.assertNotIn('MOEX:OTC', all_symbols)
        self.assertNotIn('MOEX:ETF', all_symbols)
        self.assertNotIn('FORTS:SIH7', all_symbols)
        self.assertFalse(any(s.startswith(('NASDAQ:', 'CRYPTO:')) for s in all_symbols))

        futures_result = await hub.scan_screener(cat='forts', tf='1H')
        futures_symbols = {item['symbol'] for item in futures_result['items']}
        self.assertIn('FORTS:IMOEXF', futures_symbols)
        self.assertNotIn('FORTS:GLH7', futures_symbols)
        self.assertNotIn('FORTS:SIH7', futures_symbols)

        legacy_cat_result = await hub.scan_screener(cat='nasdaq', tf='1H')
        self.assertEqual(legacy_cat_result['cat'], 'all')
        self.assertFalse(any(item['symbol'].startswith(('NASDAQ:', 'CRYPTO:')) for item in legacy_cat_result['items']))

        # Closed-session cache keys must not leak the last live impulses into the next scan.
        term_mod.MARKET_CLOCK_OVERRIDE = lambda: 1_795_867_200.0  # Saturday 2026-11-28 12:00 UTC
        closed_result = await hub.scan_screener(cat='all', tf='1H')
        self.assertEqual(closed_result['scanned'], 0)
        self.assertEqual(closed_result['closed_skipped'], 7)
        self.assertEqual(closed_result['items'], [])
        self.assertIn('закрыт', closed_result['closed_reason'].lower())
        term_mod.MARKET_CLOCK_OVERRIDE = lambda: scan_now

        from terminal import UI_PATH
        ui = UI_PATH.read_text('utf-8')
        cat_group = ui.split('id="scrCatGroup"', 1)[1].split('</div>', 1)[0]
        self.assertNotIn('data-scat="nasdaq"', cat_group)
        self.assertNotIn('data-scat="crypto"', cat_group)
        self.assertIn('data-scat="commodity"', cat_group)
        self.assertIn('data-scat="forts"', cat_group)
        await hub.close()

    async def test_wave25_live_move_screener_sniper_bounce_zones_and_pulse_clean_mode(self):
        from types import SimpleNamespace
        from aiogram.enums import ChatMemberStatus, ChatType
        from terminal import MarketHub, UI_PATH

        t0 = 1_765_000_000
        # 1) Sleepy/flat stock sitting near an old pivot low with tiny RVOL (0.4x) -> MUST be rejected ("анти-болото")
        flat_candles = []
        for i in range(40):
            if i == 12:
                flat_candles.append({'t': t0 + i * 3600, 'o': 100.2, 'h': 101.0, 'l': 98.5, 'c': 100.4, 'v': 1500.0})
            elif i >= 38:
                flat_candles.append({'t': t0 + i * 3600, 'o': 99.1, 'h': 99.2, 'l': 98.95, 'c': 99.0, 'v': 350.0})
            else:
                flat_candles.append({'t': t0 + i * 3600, 'o': 100.0, 'h': 101.2, 'l': 99.4, 'c': 100.1, 'v': 1000.0})
        dead_hit = MarketHub._analyze_screener_candles(
            {'symbol': 'MOEX:SBER', 'ticker': 'SBER', 'cat': 'moex', 'decimals': 2, 'change_pct': 0.05},
            flat_candles,
            '1H',
        )
        self.assertIsNone(dead_hit)

        # 2) Tight consolidation breakout on 2.4x RVOL -> MUST trigger 'impulse' LONG with live move_badge & readiness_pct
        imp_candles = [
            {'t': t0 + i * 3600, 'o': 250.0, 'h': 251.0, 'l': 249.2, 'c': 250.3, 'v': 1000.0}
            for i in range(38)
        ] + [
            {'t': t0 + 38 * 3600, 'o': 250.4, 'h': 253.8, 'l': 250.2, 'c': 253.5, 'v': 2450.0, 'bv': 1850.0, 'sv': 600.0, 'real_cvd': True},
        ]
        imp_hit = MarketHub._analyze_screener_candles(
            {'symbol': 'MOEX:LKOH', 'ticker': 'LKOH', 'cat': 'moex', 'decimals': 1, 'change_pct': 1.4},
            imp_candles,
            '1H',
        )
        self.assertIsNotNone(imp_hit)
        self.assertEqual(imp_hit['direction'], 'LONG')
        self.assertIn('impulse', imp_hit['signals'])
        self.assertEqual(imp_hit['signal_event_ts']['impulse'], imp_candles[-1]['t'])
        self.assertGreaterEqual(imp_hit['rvol'], 2.0)
        self.assertGreaterEqual(imp_hit['readiness_pct'], 75)

        # 3) Trend EMA pullback + buyer rejection + CVD/volume surge -> MUST trigger 'ema_pullback'
        ema_candles = []
        for i in range(38):
            base_p = 180.0 + i * 0.65
            ema_candles.append({'t': t0 + i * 3600, 'o': base_p - 0.3, 'h': base_p + 0.8, 'l': base_p - 0.7, 'c': base_p + 0.4, 'v': 1000.0})
        # Pullback bar touching EMA20 (~198-199) and bouncing strongly on 1.5x volume + 68% buy CVD
        ema_candles.append({
            't': t0 + 38 * 3600, 'o': 200.5, 'h': 202.8, 'l': 198.2, 'c': 202.4,
            'v': 1550.0, 'bv': 1060.0, 'sv': 490.0, 'real_cvd': True,
        })
        ema_hit = MarketHub._analyze_screener_candles(
            {'symbol': 'MOEX:T', 'ticker': 'T', 'cat': 'moex', 'decimals': 1, 'change_pct': 1.1},
            ema_candles,
            '1H',
        )
        self.assertIsNotNone(ema_hit)
        self.assertEqual(ema_hit['direction'], 'LONG')
        self.assertIn('ema_pullback', ema_hit['signals'])

        # 4) Non-shortable MOEX ticker (outside margin tiers or broker short_enabled=False) MUST never produce SHORT
        bear_candles = [
            {'t': t0 + i * 3600, 'o': 200.0, 'h': 201.0, 'l': 199.2, 'c': 200.0, 'v': 1000.0}
            for i in range(38)
        ] + [
            {'t': t0 + 38 * 3600, 'o': 199.5, 'h': 199.7, 'l': 195.8, 'c': 196.0, 'v': 2600.0},
        ]
        short_blocked = MarketHub._analyze_screener_candles(
            {'symbol': 'MOEX:AQUA', 'ticker': 'AQUA', 'cat': 'moex', 'decimals': 2, 'change_pct': -2.1},
            bear_candles,
            '1H',
        )
        self.assertIsNone(short_blocked)
        short_blocked_flag = MarketHub._analyze_screener_candles(
            {'symbol': 'MOEX:WUSH', 'ticker': 'WUSH', 'cat': 'moex', 'decimals': 2, 'change_pct': -2.1, 'dlong': 0.5, 'dshort': 0.0, 'short_enabled': False},
            bear_candles,
            '1H',
        )
        self.assertIsNone(short_blocked_flag)

        # 5) Security: non-admin stranger adding bot as channel admin MUST NOT pollute club_channels
        fake_ev = SimpleNamespace(
            chat=SimpleNamespace(id=-100999888777, type=ChatType.CHANNEL, title='Stranger Promo Channel'),
            new_chat_member=SimpleNamespace(status=ChatMemberStatus.ADMINISTRATOR, can_invite_users=True, can_restrict_members=True),
            from_user=SimpleNamespace(id=999111222),
        )
        await self.app.on_bot_chat_member(fake_ev)
        saved_ids = {int(ch['chat_id']) for ch in self.db.list_club_channels()}
        self.assertNotIn(-100999888777, saved_ids)

        # 6) UI markers for Sniper Bounce Rectangles, Impulse/EMA screener pills, and Pulse-clean screenshot mode
        ui_txt = UI_PATH.read_text('utf-8')
        for marker in ('data-ssig="impulse"', 'data-ssig="ema_pullback"', 'bouncePct', 'sendChartCleanPulseChk', 'caseCleanPulseChk'):
            self.assertIn(marker, ui_txt)

    async def test_wave26_subscriber_admin_dashboard_without_demo_journal_access(self):
        from terminal import UI_PATH

        client = await self._make_client()
        ts = now()
        sub_uid = 776041
        self.db.grant(sub_uid, 30, ts, actor=ADMIN)
        self.db.save_user_profile(_mk_user(sub_uid, 'demo_reader'), ts)
        sub_key = self.db.get_or_create_terminal_token(sub_uid, ts)
        owner_key = self.db.get_or_create_terminal_token(ADMIN, ts)
        sub_device = 'w26_subscriber_device'
        sub_headers = {'X-Terminal-Token': sub_key, 'X-Device-Id': sub_device}
        owner_headers = {'X-Terminal-Token': owner_key, 'X-Device-Id': 'w26_owner_device'}

        # The panel keeps the coarse heartbeat and key-login time, but no token/device secrets.
        r_login = await client.post(
            '/api/terminal/login',
            json={'token': sub_key, 'device_id': sub_device, 'remember': False},
        )
        self.assertEqual(r_login.status, 200)
        self.assertTrue((await r_login.json()).get('ok'))
        self.db.set_demo_account(sub_uid, 1_000_000, 100_000, at=ts)
        trade = self.db.create_terminal_trade(
            sub_uid, 'MOEX:SBER', '1H', 'LONG', 295.0, 320.0, 280.0,
            deposit_rub=100_000, current_price=295.4, market_now=True,
            is_demo=True, note='private note must not appear in admin overview', at=ts,
        )
        trade_before = self.db.get_terminal_trade(trade['id'])

        r_forbidden_list = await client.get('/api/terminal/admin/subscribers', headers=sub_headers)
        self.assertEqual(r_forbidden_list.status, 403)
        r_list = await client.get('/api/terminal/admin/subscribers?limit=50', headers=owner_headers)
        self.assertEqual(r_list.status, 200)
        list_data = await r_list.json()
        row = next(x for x in list_data['items'] if int(x['uid']) == sub_uid)
        self.assertEqual(int(row['key_count']), 1)
        self.assertEqual(int(row['device_count']), 1)
        self.assertGreaterEqual(int(row['last_key_login_at']), ts)
        self.assertTrue(row['online'])
        self.assertEqual(row['username'], 'demo_reader')
        self.assertEqual(row['membership_until'], ts + 30 * 86400)
        self.assertGreaterEqual(int(row['last_seen']), ts)
        for removed_field in (
            'demo_trade_count', 'demo_share_enabled', 'demo_view_allowed',
            'last_demo_viewed_at', 'access_active', 'device_id', 'secret',
        ):
            self.assertNotIn(removed_field, row)
        row_json = json.dumps(row, ensure_ascii=False)
        self.assertNotIn(sub_key, row_json)
        self.assertNotIn(sub_device, row_json)
        self.assertNotIn('private note', row_json)

        # Both retired routes are gone, and bootstrap/heartbeat expose no consent or view status.
        r_old_view = await client.get(
            f'/api/terminal/admin/subscribers/{sub_uid}/demo', headers=owner_headers,
        )
        self.assertEqual(r_old_view.status, 404)
        r_old_consent = await client.post(
            '/api/terminal/demo-share/consent', headers=sub_headers, json={'enabled': True},
        )
        self.assertEqual(r_old_consent.status, 404)
        r_presence = await client.post('/api/terminal/presence', headers=sub_headers, json={})
        self.assertEqual(r_presence.status, 200)
        self.assertNotIn('demo_share', await r_presence.json())
        boot = await (await client.get('/api/terminal/bootstrap', headers=sub_headers)).json()
        self.assertNotIn('demo_share', boot)
        self.assertEqual(self.db.get_terminal_trade(trade['id']), trade_before)

        ui_txt = UI_PATH.read_text('utf-8')
        for marker in (
            'data-stab="subscribers"', 'id="adminSubscribersList"',
            '/api/terminal/admin/subscribers', '/api/terminal/presence', 'Панель подписчиков · 4.1',
        ):
            self.assertIn(marker, ui_txt)
        for retired_marker in (
            'demoShareConsentBox', 'demoShareConsentToggle', 'adminSubscriberDemoView',
            'data-subscriber-demo', '/api/terminal/demo-share/consent',
            '/api/terminal/admin/subscribers/${encodeURIComponent(String(uid))}/demo',
        ):
            self.assertNotIn(retired_marker, ui_txt)

        # Upgrade a legacy SQLite file and confirm old consent/audit records are physically removed.
        import sqlite3
        legacy_path = os.path.join(self.tmp.name, 'legacy_demo_share.sqlite')
        with sqlite3.connect(legacy_path) as legacy:
            legacy.execute('CREATE TABLE terminal_demo_share (uid INTEGER PRIMARY KEY, enabled INTEGER, updated_at INTEGER, enabled_at INTEGER)')
            legacy.execute('CREATE TABLE terminal_demo_share_audit (id INTEGER PRIMARY KEY AUTOINCREMENT, admin_uid INTEGER, target_uid INTEGER, viewed_at INTEGER)')
            legacy.execute('INSERT INTO terminal_demo_share VALUES (776041, 1, 100, 100)')
            legacy.execute('INSERT INTO terminal_demo_share_audit(admin_uid, target_uid, viewed_at) VALUES (1, 776041, 101)')
        migrated = Store(legacy_path)
        self.assertIsNone(migrated.one(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('terminal_demo_share', 'terminal_demo_share_audit') LIMIT 1"
        ))
        migrated.close()


@unittest.skipUnless(os.getenv('TEST_DATABASE_URL'), 'TEST_DATABASE_URL not provided')
class TerminalPostgresTests(TerminalTests):
    def setUp(self):
        super().setUp()
        self.app.db = self.db = test_render.make_pg_store(self)
        self.db.set('freeze_max_days', '14')


if __name__ == '__main__':
    unittest.main()
