"""TERMINAL_TRADING is on by default; set to 0 as an emergency switch (no trading routes, notifications or loops)."""
import os
import unittest
from unittest import mock

from aiohttp import web

import features


class TradingSwitchTests(unittest.TestCase):
    def setUp(self):
        self._old = os.environ.get('TERMINAL_TRADING')
        self.addCleanup(self._restore)

    def _restore(self):
        if self._old is None:
            os.environ.pop('TERMINAL_TRADING', None)
        else:
            os.environ['TERMINAL_TRADING'] = self._old

    def test_default_is_on_and_values_parse(self):
        os.environ.pop('TERMINAL_TRADING', None)
        self.assertTrue(features.trading_enabled())
        for val, want in [('1', True), ('true', True), ('ON', True), ('0', False), ('no', False)]:
            os.environ['TERMINAL_TRADING'] = val
            self.assertEqual(features.trading_enabled(), want, val)

    def test_routes_are_not_registered_when_off(self):
        from terminal import register_terminal_routes
        os.environ['TERMINAL_TRADING'] = '0'
        app = web.Application()
        register_terminal_routes(app, store=None, admin_id=0, bot_token='')
        paths = {getattr(r.resource, 'canonical', '') for r in app.router.routes()}
        self.assertNotIn('/api/terminal/trades', paths)
        self.assertNotIn('/api/terminal/setups', paths)
        self.assertNotIn('/api/terminal/demo-account', paths)
        self.assertNotIn('/api/terminal/cbr/simulate', paths)
        self.assertIn('/api/terminal/alerts', paths)
        self.assertIn('/api/terminal/candles', paths)

    def test_trade_notifications_are_silent_when_off(self):
        from interface import InterfaceApp
        os.environ['TERMINAL_TRADING'] = '0'
        ctrl = InterfaceApp.__new__(InterfaceApp)  # no bot, no db: any access would raise
        import asyncio
        asyncio.run(ctrl.notify_trade_event({'author_id': 1, 'is_demo': 0, 'symbol': 'MOEX:SBER'}))
        asyncio.run(ctrl.notify_demo_trade_event({'author_id': 1, 'is_demo': 1, 'symbol': 'MOEX:SBER'}))


if __name__ == '__main__':
    unittest.main()
