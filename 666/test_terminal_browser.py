"""Browser regression tests for chart pointer gestures on trade action pills.

Requires Python Playwright plus a Chromium build (`python -m playwright install chromium`).
The test is skipped automatically when either is missing. The served HTML is instrumented in
memory only (exposes the UI state object and records executed chart actions); the deliverable
terminal_ui.html is not modified.
"""
import json
import os
import time
import unittest

try:
    from playwright.sync_api import sync_playwright
except ImportError:  # pragma: no cover - environment dependent
    sync_playwright = None

UI_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'terminal_ui.html')
BASE_TS = 1_795_000_000


def _instrumented_html() -> str:
    with open(UI_PATH, encoding='utf-8') as f:
        src = f.read()
    html = src.replace('  const S = {', '  const S = window.__S = {', 1).replace(
        '  async function handleChartTradeAction(tr, action) {',
        '  async function handleChartTradeAction(tr, action) { '
        '(window.__actCalls = window.__actCalls || []).push(action);',
        1,
    )
    if 'window.__S' not in html or 'window.__actCalls' not in html:
        raise AssertionError('instrumentation anchors not found in terminal_ui.html')
    return html


def _candles(n=300):
    # Bounded oscillation around 100 so the visible price range is stable and the
    # trade levels below sit inside the chart.
    out = []
    for i in range(n):
        c = 100.0 + ((i * 7) % 11 - 5) * 0.1
        o = 100.0 + ((i * 7 + 3) % 11 - 5) * 0.1
        out.append({'t': BASE_TS + i * 3600, 'o': round(o, 2), 'h': round(max(o, c) + 0.4, 2),
                    'l': round(min(o, c) - 0.4, 2), 'c': round(c, 2), 'v': 1000 + i})
    return out


TRADE = {
    'id': 7, 'setup_id': 0, 'author_id': 1, 'symbol': 'MOEX:SBER', 'timeframe': '1H', 'direction': 'LONG',
    'status': 'active', 'is_demo': 0, 'entry_price': 99.5, 'tp1_price': 100.3, 'tp2_price': 0,
    'tp_price': 100.8, 'sl_price': 99.2, 'deposit_rub': 100000, 'leverage': 1, 'rem_share': 1,
    'realized_part_rub': 0, 'trail_pct': 0, 'peak_price': 99.5, 'current_price': 99.78,
    'opened_at': BASE_TS, 'created_at': BASE_TS, 'updated_at': BASE_TS, 'title': 'probe', 'note': '',
    'tp1_hit': 0, 'tp2_hit': 0, 'be_moved': 0, 'notify_club': 0,
}
SUMMARY = {'trades': [TRADE], 'open_count': 1, 'free_cash_rub': 0, 'free_after_pending_rub': 0}


MODIFY_CALLS: list = []  # payloads of POST /trades/{id}/modify seen by the stub server


def _browser_available() -> bool:
    if sync_playwright is None:
        return False
    try:
        with sync_playwright() as p:
            b = p.chromium.launch()
            b.close()
        return True
    except Exception:  # noqa: BLE001 - any launch failure means no usable browser -> skip
        return False


@unittest.skipUnless(sync_playwright is not None, 'Python Playwright not installed')
class TradePillPointerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not _browser_available():
            raise unittest.SkipTest('Chromium for Playwright is not installed')
        cls._html = _instrumented_html()
        cls._pw = sync_playwright().start()
        cls._browser = cls._pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls._browser.close()
        cls._pw.stop()

    def setUp(self):
        MODIFY_CALLS.clear()
        self.ctx = self._browser.new_context(viewport={'width': 1280, 'height': 800})
        self.addCleanup(self.ctx.close)
        self.page = self.ctx.new_page()
        self.errors = []
        self.page.on('pageerror', lambda e: self.errors.append(str(e)))
        self.page.route('https://terminal.test/**', self._route)
        self.page.goto('https://terminal.test/terminal', wait_until='domcontentloaded')
        time.sleep(2.5)
        self.page.evaluate(
            f'() => {{ window.__S.tradeSummary = {json.dumps(SUMMARY)}; window.__S.isAdmin = true; }}'
        )
        self.page.mouse.move(400, 300)
        time.sleep(1.0)
        info = self.page.evaluate("""() => {
            const acts = (window.__S._renderedTradeActions || []);
            const r = document.querySelectorAll('canvas')[0].getBoundingClientRect();
            return { left: r.left, top: r.top,
                     pills: acts.map(a => ({ action: a.action, x: a.x, y: a.y, w: a.w, h: a.h })) };
        }""")
        if not info['pills']:
            self.fail('no trade action pills rendered; cannot exercise pointer gestures')
        pill = info['pills'][0]
        self.pill_action = pill['action']
        self.cx = info['left'] + pill['x'] + pill['w'] / 2
        self.cy = info['top'] + pill['y'] + pill['h'] / 2

    @staticmethod
    def _route(route):
        url = route.request.url
        if url.startswith('https://terminal.test/api/'):
            path = url.split('/api/', 1)[1].split('?')[0]
            body = {'ok': True}
            if path == 'terminal/candles':
                body = {'ok': True, 'symbol': 'MOEX:SBER', 'tf': '1H', 'candles': _candles(), 'source': 'stub'}
            elif path == 'terminal/bootstrap':
                body = {'ok': True, 'role': 'admin', 'uid': 1, 'is_admin': True,
                        'trade_summary': SUMMARY, 'demo_trade_summary': SUMMARY}
            elif path == 'terminal/trades':
                body = {'ok': True, 'trade_summary': SUMMARY, 'trades': [TRADE], **SUMMARY}
            elif path.endswith('/modify') and route.request.method == 'POST':
                MODIFY_CALLS.append(json.loads(route.request.post_data or '{}'))
                body = {'ok': True, 'trade': TRADE, 'trade_summary': SUMMARY}
            return route.fulfill(status=200, content_type='application/json', body=json.dumps(body))
        return route.fulfill(status=200, content_type='text/html; charset=utf-8', body=TradePillPointerTests._html)

    def _reset_calls(self):
        self.page.evaluate('() => { window.__actCalls = []; }')

    def _calls(self):
        return self.page.evaluate('() => (window.__actCalls || []).slice()')

    def _drag_mode(self):
        return self.page.evaluate('() => (window.__S.drag ? window.__S.drag.mode : null)')

    def _pointer_event(self, kind, pointer_id, x, y, pointer_type='mouse', target='canvas'):
        self.page.evaluate(
            """([kind, pid, x, y, ptype, target]) => {
                const el = target === 'window' ? window : document.querySelectorAll('canvas')[0];
                el.dispatchEvent(new PointerEvent(kind, { pointerId: pid, pointerType: ptype,
                    bubbles: true, clientX: x, clientY: y }));
            }""",
            [kind, pointer_id, x, y, pointer_type, target],
        )

    def test_short_tap_stages_on_down_and_executes_once_on_up(self):
        self._reset_calls()
        self.page.mouse.move(self.cx, self.cy)
        self.page.mouse.down()
        self.assertEqual(self._drag_mode(), 'chartTradeAction')
        self.assertEqual(self._calls(), [])
        self.page.mouse.up()
        time.sleep(0.3)
        self.assertEqual(self._calls(), [self.pill_action])

    def test_pointercancel_clears_staged_gesture_without_executing(self):
        self._reset_calls()
        self.page.mouse.move(self.cx, self.cy)
        self.page.mouse.down()
        self._pointer_event('pointercancel', 1, self.cx, self.cy)
        self.assertIsNone(self._drag_mode())
        self.page.mouse.up()
        time.sleep(0.3)
        self.assertEqual(self._calls(), [])

    def test_movement_past_threshold_becomes_pan_and_never_executes(self):
        self._reset_calls()
        self.page.mouse.move(self.cx, self.cy)
        self.page.mouse.down()
        self.page.mouse.move(self.cx - 20, self.cy, steps=4)
        self.assertEqual(self._drag_mode(), 'pan')
        self.page.mouse.up()
        time.sleep(0.3)
        self.assertEqual(self._calls(), [])

    def test_foreign_pointer_up_does_not_complete_staged_action(self):
        self._reset_calls()
        self.page.mouse.move(self.cx, self.cy)
        self.page.mouse.down()
        self._pointer_event('pointerup', 99, self.cx, self.cy, pointer_type='touch', target='window')
        self.assertEqual(self._drag_mode(), 'chartTradeAction')
        self.assertEqual(self._calls(), [])
        self.page.mouse.up()
        time.sleep(0.3)
        self.assertEqual(self._calls(), [self.pill_action])

    def _level_badge(self, field):
        badges = self.page.evaluate(
            """(f) => (window.__S._renderedTradeLines || []).filter(l => l.field === f && l.bw)
                  .map(l => ({ x: l.bx, y: l.by, w: l.bw, h: l.bh }))""",
            field,
        )
        if not badges:
            self.fail(f'no rendered badge for {field}')
        b = badges[0]
        canvas = self.page.evaluate(
            "() => { const r = document.querySelectorAll('canvas')[0].getBoundingClientRect(); return [r.left, r.top]; }"
        )
        return canvas[0] + b['x'] + b['w'] / 2, canvas[1] + b['y'] + b['h'] / 2

    def test_mouse_jitter_on_level_badge_sends_nothing(self):
        # A click with a 2px wobble used to commit a level change and notify the club.
        x, y = self._level_badge('sl_price')
        self.page.mouse.move(x, y)
        self.page.mouse.down()
        self.page.mouse.move(x + 1, y + 2, steps=2)
        self.page.mouse.up()
        self.page.wait_for_timeout(600)  # pumps Playwright's event loop so route callbacks run
        self.assertEqual(MODIFY_CALLS, [])

    def test_real_drag_sends_only_the_dragged_level(self):
        x, y = self._level_badge('sl_price')
        self.page.mouse.move(x, y)
        self.page.mouse.down()
        time.sleep(0.1)  # let the staged drag register before moving
        self.page.mouse.move(x, y + 25, steps=5)
        time.sleep(0.1)
        self.assertEqual(self._drag_mode(), 'tradeLevel')
        self.page.mouse.up()
        self.page.wait_for_timeout(600)
        self.assertEqual(len(MODIFY_CALLS), 1, MODIFY_CALLS)
        payload = MODIFY_CALLS[0]
        self.assertIn('sl_price', payload)
        self.assertNotIn('tp_price', payload)
        self.assertNotIn('tp1_price', payload)
        self.assertNotIn('tp2_price', payload)

    def _open_edit_modal(self):
        pill = self.page.evaluate(
            """() => { const a = (window.__S._renderedTradeActions || []).find(p => p.action === 'edit');
                       if (!a) return null;
                       const r = document.querySelectorAll('canvas')[0].getBoundingClientRect();
                       return [r.left + a.x + a.w / 2, r.top + a.y + a.h / 2]; }"""
        )
        if not pill:
            self.fail('edit pill not rendered')
        self.page.mouse.move(pill[0], pill[1])
        self.page.mouse.down()
        self.page.mouse.up()
        self.page.wait_for_timeout(400)
        is_open = self.page.evaluate(
            "() => document.getElementById('modifyTradeModal').classList.contains('open')"
        )
        self.assertTrue(is_open, 'edit modal did not open')

    def test_modal_confirm_without_edits_sends_nothing(self):
        # Opening and confirming unchanged must not clear or re-send any level.
        self._open_edit_modal()
        self.page.click('#confirmModTrBtn')
        self.page.wait_for_timeout(500)
        self.assertEqual(MODIFY_CALLS, [])

    def test_modal_sends_only_the_edited_level(self):
        self._open_edit_modal()
        self.page.fill('#modTrSl', '99.10')
        self.page.click('#confirmModTrBtn')
        self.page.wait_for_timeout(600)
        self.assertEqual(len(MODIFY_CALLS), 1, MODIFY_CALLS)
        payload = MODIFY_CALLS[0]
        self.assertEqual(payload.get('sl_price'), 99.1)
        for untouched in ('tp_price', 'tp1_price', 'tp2_price', 'entry_price'):
            self.assertNotIn(untouched, payload)

    def test_no_page_errors(self):
        self.assertEqual(self.errors, [])


if __name__ == '__main__':
    unittest.main()
