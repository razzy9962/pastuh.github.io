import os
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

import test_interface
import test_render
from storage import now


class RequestTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        test_interface.InterfaceTests.setUp(self)
        self.bot.send_message.return_value = Obj(message_id=678)
        self.bot.forward_message.return_value = Obj(message_id=777)

    async def test_request_requires_screenshot_and_only_owner_can_approve(self):
        self.db.start(2, now())
        user = Obj(id=2, full_name='Test Member', username='tester', language_code='ru', is_premium=False)
        self.q.from_user = user
        self.q.data = 'u:request_yes:1'
        await self.app.user_button(self.q)
        # Without a screenshot, NO request is created and admin is NOT notified!
        self.assertIsNone(self.db.one('SELECT * FROM access_requests WHERE uid=2'))
        self.bot.send_message.assert_not_awaited()
        self.q.answer.assert_awaited()
        self.assertTrue(self.q.answer.call_args.kwargs.get('show_alert'))

        # Plain text also does NOT create a request without a screenshot
        txt_msg = Obj(from_user=user, chat=Obj(id=2), message_id=40, text='Я перевёл!',
                      photo=None, document=None, answer=AsyncMock())
        await self.app.relay(txt_msg)
        self.assertIsNone(self.db.one('SELECT * FROM access_requests WHERE uid=2'))
        self.assertIn('Без скриншота', txt_msg.answer.call_args.args[0])

        # Sending an actual screenshot creates the request and notifies admin
        self.bot.send_message.reset_mock()
        shot_msg = Obj(from_user=user, chat=Obj(id=2), message_id=41,
                       photo=[Obj(file_id='shot_41')], document=None, caption='', answer=AsyncMock())
        await self.app.relay(shot_msg)
        self.bot.send_message.assert_awaited_once()
        call = self.bot.send_message.call_args
        self.assertEqual(call.args[0], 1)
        self.assertIn('Test Member', call.args[1])
        approval = call.kwargs['reply_markup'].inline_keyboard[0][0].callback_data
        self.assertIsNone(self.db.one('SELECT * FROM memberships WHERE uid=2'))
        self.q.data = approval
        await self.app.admin_button(self.q)
        self.q.answer.assert_awaited_with('Нет доступа.', show_alert=True)
        self.q.from_user = Obj(id=1)
        await self.app.admin_button(self.q)
        end = self.db.one('SELECT until FROM memberships WHERE uid=2')['until']
        await self.app.admin_button(self.q)
        self.assertEqual(self.db.one('SELECT until FROM memberships WHERE uid=2')['until'], end)
        self.assertEqual(self.bot.send_message.await_count, 2)
        self.assertIn('одобрена', self.bot.send_message.call_args.args[1])
        self.assertEqual(self.db.one('SELECT action FROM owner_audit')['action'], 'access_approved')

    async def test_request_yes_ack_precedes_slow_db_lookup(self):
        import time

        user = Obj(id=7003, full_name='Receipt Flow', username='receipt_flow', language_code='ru', is_premium=False)
        self.q.from_user = user
        self.q.data = 'u:request_yes:1'
        events = []
        original_rate = self.app.rate

        def _slow_rate(*args, **kwargs):
            events.append('db-lookup')
            time.sleep(0.04)
            return original_rate(*args, **kwargs)

        async def _ack(*_args, **_kwargs):
            events.append('callback-ack')

        self.app.rate = _slow_rate
        self.q.answer = AsyncMock(side_effect=_ack)
        try:
            await self.app.user_button(self.q)
        finally:
            self.app.rate = original_rate
        self.assertLess(events.index('callback-ack'), events.index('db-lookup'))
        self.assertTrue(self.q.answer.call_args.kwargs.get('show_alert'))
        self.m.edit_text.assert_awaited_once()

    async def test_stats_button_shows_loading_panel_before_slow_database_read(self):
        import asyncio
        import threading

        original_stats = self.db.revenue_stats
        query_started = threading.Event()
        release_query = threading.Event()

        def _slow_stats(*args, **kwargs):
            query_started.set()
            release_query.wait(2.0)
            return original_stats(*args, **kwargs)

        self.db.revenue_stats = _slow_stats
        self.q.from_user = Obj(id=1)
        self.q.data = 'a:stats'
        task = asyncio.create_task(self.app.admin_button(self.q))
        try:
            self.assertTrue(await asyncio.to_thread(query_started.wait, 1.0))
            self.assertIn('Загружаю статистику', self.m.edit_text.call_args.args[0])
            release_query.set()
            await asyncio.wait_for(task, timeout=2.0)
        finally:
            release_query.set()
            self.db.revenue_stats = original_stats

        self.assertIn('СТАТИСТИКА И КАССА', self.m.edit_text.call_args.args[0])

    async def test_stats_button_shows_retry_if_database_read_fails(self):
        original_stats = self.db.revenue_stats

        def _fail_stats(*_args, **_kwargs):
            raise RuntimeError('simulated stats query failure')

        self.db.revenue_stats = _fail_stats
        self.q.from_user = Obj(id=1)
        self.q.data = 'a:stats'
        try:
            with self.assertLogs('invest_bot.telegram_ui', level='ERROR'):
                await self.app.admin_button(self.q)
        finally:
            self.db.revenue_stats = original_stats

        visible_text = self.m.edit_text.call_args.args[0]
        self.assertIn('Не удалось открыть статистику', visible_text)
        buttons = self.m.edit_text.call_args.kwargs['reply_markup'].inline_keyboard
        self.assertEqual(buttons[0][0].callback_data, 'a:stats')
        self.q.answer.assert_awaited_once()

    async def test_request_context_uses_personal_loyalty_eligibility(self):
        uid = 7004
        self.db.start(uid, now())
        self.db.set('loyalty_discount_pct', '20')
        self.db.create_promo('LOW10', 10, 0, now(), actor=1)
        status, _ = self.db.apply_user_promo(uid, 'LOW10', now())
        self.assertEqual(status, 'ok')
        self.assertEqual(self.db.user_loyalty_discount(uid), 0)

        self.q.from_user = Obj(id=uid, full_name='No Active Membership', username='no_loyalty',
                               language_code='ru', is_premium=False)
        self.q.data = 'u:request:1'
        await self.app.user_button(self.q)

        self.assertEqual(self.db.get_payment_draft(uid)['price'], 225)
        payment_text = self.m.edit_text.call_args.args[0]
        self.assertIn('промокод LOW10 · −10%', payment_text)
        self.assertNotIn('продление вовремя', payment_text)

    async def test_user_button_ack_and_panel_are_not_blocked_by_profile_write(self):
        import asyncio
        import threading

        user = Obj(id=7002, full_name='Quick Click', username='quick_click', language_code='ru', is_premium=False)
        self.q.from_user = user
        self.q.data = 'u:home'
        events = []
        profile_started = threading.Event()
        profile_release = threading.Event()
        original_save = self.db.save_user_profile

        async def _ack(*_args, **_kwargs):
            events.append('ack')

        def _slow_profile_save(*args, **kwargs):
            events.append('profile-start')
            profile_started.set()
            profile_release.wait(2.0)
            return original_save(*args, **kwargs)

        self.q.answer = AsyncMock(side_effect=_ack)
        self.db.save_user_profile = _slow_profile_save
        try:
            # The callback must finish its actual panel action while the optional profile write is still blocked.
            await asyncio.wait_for(self.app.user_button(self.q), timeout=0.3)
            self.assertTrue(await asyncio.to_thread(profile_started.wait, 0.5))
            self.assertEqual(events[0], 'ack')
            self.m.edit_text.assert_awaited_once()
            self.assertTrue(self.m.edit_text.call_args.kwargs.get('reply_markup'))
            self.assertFalse(profile_release.is_set())
        finally:
            profile_release.set()
            self.db.save_user_profile = original_save
            await asyncio.gather(*list(self.app._profile_save_tasks), return_exceptions=True)
        saved_profile = self.db.one('SELECT username FROM user_profiles WHERE uid=?', user.id)
        self.assertEqual(saved_profile['username'], 'quick_click')

    async def test_owner_can_exclude_free_friend_payment_from_stats_without_changing_access(self):
        t = now()
        self.db.start(2, t)
        _, request = self.db.submit_access_request(2, 1, t)
        status, attached = self.db.attach_payment_screenshot(2, 'friend-receipt', 'photo', 0, '', t)
        self.assertIn(status, {'created', 'attached'})
        self.assertEqual(attached['id'], request['id'])
        _, until = self.db.decide_access_request(request['id'], 1, True, t + 1)
        charge = f'req-{request["id"]}'

        summary_before, _ = self.db.revenue_stats(t + 2, 1)
        self.assertEqual(summary_before['paid_total'], 1)
        self.assertEqual(summary_before['rub_all'], 250)
        self.assertEqual(self.db.user_summary(2)['paid_count'], 1)

        self.q.from_user = Obj(id=1)
        self.q.data = 'a:payments:0'
        await self.app.admin_button(self.q)
        callbacks = [
            button.callback_data
            for row in self.m.edit_text.call_args.kwargs['reply_markup'].inline_keyboard
            for button in row
        ]
        self.assertIn(f'a:payment_detail:{charge}', callbacks)

        self.q.data = f'a:payment_detail:{charge}'
        await self.app.admin_button(self.q)
        detail_kb = self.m.edit_text.call_args.kwargs['reply_markup']
        detail_callbacks = [button.callback_data for row in detail_kb.inline_keyboard for button in row]
        self.assertIn(f'a:payment_exclude:{charge}', detail_callbacks)

        self.q.data = f'a:payment_exclude:{charge}'
        await self.app.admin_button(self.q)
        self.assertIn('Исключена вручную из статистики', self.m.edit_text.call_args.args[0])
        payment = self.db.one('SELECT stats_excluded FROM payments WHERE charge=?', charge)
        self.assertEqual(payment['stats_excluded'], 1)
        self.assertEqual(self.db.one('SELECT until FROM memberships WHERE uid=2')['until'], until)

        summary_after, by_plan_after = self.db.revenue_stats(t + 2, 1)
        self.assertEqual(summary_after['paid_total'], 0)
        self.assertEqual(summary_after['excluded_total'], 1)
        self.assertEqual(summary_after['rub_all'], 0)
        self.assertEqual(summary_after['rub_day'], 0)
        self.assertEqual(by_plan_after, [])
        self.assertEqual(self.db.user_summary(2)['paid_count'], 0)
        digest, _ = self.db.daily_digest_stats(t + 2, 1)
        self.assertEqual(digest['rub_24h'], 0)
        self.assertEqual(digest['cnt_24h'], 0)
        self.assertEqual(self.db.one('SELECT action FROM owner_audit ORDER BY id DESC LIMIT 1')['action'], 'payment_stats_exclude')

        self.q.data = f'a:payment_restore:{charge}'
        await self.app.admin_button(self.q)
        self.assertEqual(self.db.one('SELECT stats_excluded FROM payments WHERE charge=?', charge)['stats_excluded'], 0)
        self.assertEqual(self.db.revenue_stats(t + 2, 1)[0]['paid_total'], 1)

    async def test_requisites_and_screenshot_verification_flow(self):
        t = now()
        self.db.start(2, t)
        self.db.set('text:requisites', 'Сбербанк: 2200 7000 9999 8888\nСБП: +7 900 111-22-33')
        self.q.from_user = Obj(id=2, full_name='Иван Петров', username='ivan_p', language_code='ru', is_premium=False)
        self.q.data = 'u:request:1'
        await self.app.user_button(self.q)
        panel_text = self.m.edit_text.call_args.args[0]
        self.assertIn('2200 7000 9999 8888', panel_text)
        self.assertIsNotNone(self.db.get_payment_draft(2))

        photo_msg = Obj(
            from_user=self.q.from_user,
            chat=Obj(id=2),
            message_id=55,
            photo=[Obj(file_id='receipt_photo_123')],
            document=None,
            caption='Оплатил 250 ₽ с Т-Банка',
            answer=AsyncMock(),
        )
        await self.app.relay(photo_msg)
        self.bot.forward_message.assert_awaited_once_with(1, 2, 55)
        photo_msg.answer.assert_awaited_once()
        self.assertIn('Скриншот получен', photo_msg.answer.call_args.args[0])

        req = self.db.one("SELECT * FROM access_requests WHERE uid=2 AND status='pending'")
        self.assertIsNotNone(req)
        shot = self.db.get_request_screenshot(req['id'])
        self.assertEqual(shot['file_id'], 'receipt_photo_123')
        self.assertEqual(shot['price'], 250)

        self.q.from_user = Obj(id=1)
        self.q.data = f'a:request_approve:{req["id"]}'
        await self.app.admin_button(self.q)
        self.assertIsNotNone(self.db.one('SELECT until FROM memberships WHERE uid=2'))
        self.assertIsNotNone(self.db.one('SELECT * FROM payments WHERE charge=?', f'req-{req["id"]}'))

    async def test_document_receipt_and_direct_owner_requisites_edit(self):
        self.m.answer.return_value = Obj(message_id=91)
        self.q.from_user = Obj(id=1)
        self.q.data = 'a:text:requisites'
        await self.app.admin_button(self.q)
        direct_msg = Obj(text='Т-Банк: 2200 7000 5555 4444', from_user=Obj(id=1), reply_to_message=None,
                         answer=AsyncMock(return_value=Obj(message_id=92)))
        await self.app.owner_text(direct_msg)
        self.assertEqual(self.db.get('text:requisites'), 'Т-Банк: 2200 7000 5555 4444')

        t = now()
        self.db.start(3, t)
        unsolicited = Obj(
            from_user=Obj(id=3, full_name='Анна', username='anna', language_code='ru', is_premium=False),
            chat=Obj(id=3), message_id=70, photo=[Obj(file_id='p1')], document=None, caption='', answer=AsyncMock(),
        )
        await self.app.relay(unsolicited)
        # Bot stays completely silent to user and forwards message to owner; no payment request created
        unsolicited.answer.assert_not_awaited()
        self.bot.forward_message.assert_awaited_once_with(1, 3, 70)
        self.assertIsNone(self.db.one("SELECT * FROM access_requests WHERE uid=3"))

        self.db.save_payment_draft(3, 1, t)
        pdf_msg = Obj(
            from_user=unsolicited.from_user, chat=Obj(id=3), message_id=71,
            photo=None, document=Obj(file_id='pdf_receipt_99'), caption='Чек PDF', answer=AsyncMock(),
        )
        await self.app.relay(pdf_msg)
        req = self.db.one("SELECT * FROM access_requests WHERE uid=3 AND status='pending'")
        self.assertIsNotNone(req)
        shot = self.db.get_request_screenshot(req['id'])
        self.assertEqual(shot['media_type'], 'document')
        self.assertEqual(shot['file_id'], 'pdf_receipt_99')

    async def test_rejection_preserves_existing_membership_and_has_cooldown(self):
        t = now()
        self.db.start(2, t)
        end = self.db.grant(2, 10, t)
        res, r = self.db.submit_access_request(2, 1, t)
        self.assertEqual(res, 'created')
        status, access = self.db.decide_access_request(r['id'], 1, False, t)
        self.assertEqual(status['status'], 'denied')
        self.assertIsNone(access)
        self.assertEqual(self.db.one('SELECT until FROM memberships WHERE uid=2')['until'], end)
        self.assertEqual(self.db.submit_access_request(2, 1, t+30)[0], 'unavailable')
        self.assertEqual(self.db.submit_access_request(2, 1, t+86400)[0], 'created')

    async def test_request_dates_are_snapshots(self):
        t = now()
        self.db.start(2, t)
        _, r = self.db.submit_access_request(2, 1, t)
        self.db.edit_plan(1, {'days': 14, 'enabled': 0}, 1)
        _, until = self.db.decide_access_request(r['id'], 1, True, t)
        self.assertEqual(until, t+30*86400)
        self.assertEqual(self.db.submit_access_request(2, 1, t)[0], 'unavailable')

    async def test_promos_referrals_reask_cover_oldprice_and_cashbox(self):
        t = now()
        # 1. Old price & 1-tap copyable requisites
        self.db.edit_plan(1, {'stars': 1000, 'old_price': 1250}, 1)
        await self.app.user_plan(self.m, 1)
        card_html = self.m.edit_text.call_args.args[0]
        self.assertIn('<s>1250 ₽</s>', card_html)
        self.assertIn('−20%', card_html)

        self.db.set('text:requisites', 'Карта: 2200 7000 1234 5678\nСБП: +7 (999) 123-45-67')
        # 2. Inviter 10 and referred friend 20
        self.db.start(10, t)
        friend = Obj(id=20, full_name='Друг', username='friend20', language_code='ru', is_premium=False)
        start_msg = Obj(from_user=friend, chat=Obj(id=20), message_id=80,
                        answer=AsyncMock(), answer_photo=AsyncMock())
        # Upload cover banner first
        self.m.answer.return_value = Obj(message_id=500)
        self.q.from_user = Obj(id=1)
        self.q.data = 'a:cover_upload'
        await self.app.admin_button(self.q)
        await self.app.owner_photo(Obj(from_user=Obj(id=1), photo=[Obj(file_id='banner_file_1')],
                                       answer=AsyncMock()))
        await self.app.start(start_msg, Obj(args='ref_10'))
        start_msg.answer_photo.assert_awaited_once_with('banner_file_1')

        # 3. Promo code START20 (-20%)
        self.db.create_promo('START20', 20, 5, t, actor=1)
        self.q.from_user = friend
        self.q.data = 'u:promo:1'
        await self.app.user_button(self.q)
        promo_msg = Obj(from_user=friend, chat=Obj(id=20), message_id=81, text='start20',
                        photo=None, document=None, answer=AsyncMock())
        await self.app.relay(promo_msg)
        self.assertIn('START20', promo_msg.answer.call_args.args[0])

        self.q.data = 'u:request:1'
        await self.app.user_button(self.q)
        req_panel_html = self.m.edit_text.call_args.args[0]
        self.assertIn('<code>2200 7000 1234 5678</code>', req_panel_html)
        self.assertIn('<code>+7 (999) 123-45-67</code>', req_panel_html)
        self.assertIn('<b>800 ₽</b>', req_panel_html)

        # 4. Friend sends blurry screenshot -> Admin clicks Re-ask (no 24h ban!) -> Friend resends clear screenshot
        blurry = Obj(from_user=friend, chat=Obj(id=20), message_id=82,
                     photo=[Obj(file_id='blurry_1')], document=None, caption='', answer=AsyncMock())
        await self.app.relay(blurry)
        req = self.db.one("SELECT * FROM access_requests WHERE uid=20 AND status='pending'")
        self.assertIsNotNone(req)

        self.q.from_user = Obj(id=1)
        self.q.data = f'a:reask_r:{req["id"]},sum'
        await self.app.admin_button(self.q)
        # Still pending, no 24h cooldown, draft restored
        self.assertEqual(self.db.one('SELECT status FROM access_requests WHERE id=?', req['id'])['status'], 'pending')
        self.assertIsNotNone(self.db.get_payment_draft(20))

        good_shot = Obj(from_user=friend, chat=Obj(id=20), message_id=83,
                        photo=[Obj(file_id='clear_2')], document=None, caption='', answer=AsyncMock())
        await self.app.relay(good_shot)
        self.assertEqual(self.db.get_request_screenshot(req['id'])['file_id'], 'clear_2')

        # 5. Admin approves -> Friend gets access, promo count = 1, Inviter 10 gets +7 bonus days!
        self.q.data = f'a:request_approve:{req["id"]}'
        await self.app.admin_button(self.q)
        self.assertEqual(self.db.one("SELECT used_count FROM promo_codes WHERE code='START20'")['used_count'], 1)
        inviter_mem = self.db.one('SELECT until FROM memberships WHERE uid=10')
        self.assertIsNotNone(inviter_mem)

        # 6. Cashbox stats shows 800 ₽ revenue
        self.q.data = 'a:stats'
        await self.app.admin_button(self.q)
        stats_text = self.m.edit_text.call_args.args[0]
        self.assertIn('800 ₽', stats_text)

    async def test_seven_power_features(self):
        from aiogram.enums import ChatMemberStatus
        from bot import FOREVER_DAYS, utc
        from interface import check_pdf_amount

        t = now()
        # 1. Clean /start screen & MSK time + Forever VIP formatting
        await self.app.show_home(self.m)
        home_html = self.m.edit_text.call_args.args[0]
        self.assertNotIn('Данные профиля', home_html)
        self.assertIn('МСК', utc(t))
        self.assertIn('Навсегда', utc(t + FOREVER_DAYS * 86400))

        # 2. Duplicate receipt detection + PDF amount check
        self.db.edit_plan(1, {'stars': 2500}, 1)
        u1 = Obj(id=101, full_name='Алексей Смирнов', username='alex_s', language_code='ru', is_premium=False)
        u2 = Obj(id=102, full_name='Борис Козлов', username='boris_k', language_code='ru', is_premium=False)
        self.db.start(101, t)
        self.db.start(102, t)
        self.db.save_payment_draft(101, 1, t)
        self.db.save_payment_draft(102, 1, t)

        # Build a valid single-page PDF in memory containing "2 500,00 RUB"
        pdf_stream = (
            b"%PDF-1.4\n1 0 obj<< /Type /Catalog /Pages 2 0 R >>endobj\n"
            b"2 0 obj<< /Type /Pages /Kids [3 0 R] /Count 1 >>endobj\n"
            b"3 0 obj<< /Type /Page /Parent 2 0 R /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>endobj\n"
            b"4 0 obj<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>endobj\n"
            b"5 0 obj<< /Length 51 >>stream\nBT /F1 12 Tf 72 720 Td (Summa: 2 500,00 RUB) Tj ET\nendstream\nendobj\n"
            b"xref\n0 6\n0000000000 65535 f \n0000000009 00000 n \n0000000058 00000 n \n"
            b"0000000115 00000 n \n0000000216 00000 n \n0000000284 00000 n \n"
            b"trailer<< /Size 6 /Root 1 0 R >>\nstartxref\n386\n%%EOF"
        )
        self.assertEqual(check_pdf_amount(pdf_stream, 2500), 'found')
        self.assertEqual(check_pdf_amount(pdf_stream, 9999), 'missing')

        msg1 = Obj(from_user=u1, chat=Obj(id=101), message_id=201, photo=None,
                   document=Obj(file_id='doc_same', file_unique_id='uniq_abc', raw_bytes=pdf_stream),
                   caption='', answer=AsyncMock())
        await self.app.relay(msg1)
        self.assertIn('2500 ₽ найдена', self.bot.send_message.call_args.args[1])

        # Second user sends exact same receipt -> duplicate warning triggered!
        msg2 = Obj(from_user=u2, chat=Obj(id=102), message_id=202, photo=None,
                   document=Obj(file_id='doc_same_2', file_unique_id='uniq_abc', raw_bytes=pdf_stream),
                   caption='', answer=AsyncMock())
        await self.app.relay(msg2)
        self.assertIn('ВНИМАНИЕ: этот чек уже присылали', self.bot.send_message.call_args.args[1])

        # 3. Gentle expiry kick (ban + immediate unban + return notification)
        self.db.grant(103, 1, t - 2 * 86400)
        self.bot.get_chat_member.return_value = Obj(status=ChatMemberStatus.MEMBER, is_member=True)
        self.bot.send_message.reset_mock()
        await self.app.expire_once()
        self.bot.ban_chat_member.assert_awaited_once_with(-100123, 103)
        self.bot.unban_chat_member.assert_awaited_once_with(-100123, 103, only_if_banned=True)
        self.assertEqual(self.bot.send_message.call_args.args[0], 103)
        self.assertIn('приостановлен', self.bot.send_message.call_args.args[1])

        # 4. Segmented broadcasts (unpaid vs expired vs active) + CTA button
        self.db.start(104, t)  # unpaid user
        self.db.start(103, t)  # expired user (from above)
        self.db.grant(101, 30, t)  # active user
        counts = self.db.broadcast_counts(1, t)
        self.assertIn(104, [r['id'] for r in self.db.broadcast_recipients('unpaid', 1, t)])
        self.assertNotIn(101, [r['id'] for r in self.db.broadcast_recipients('unpaid', 1, t)])
        self.assertGreaterEqual(counts['active'], 1)
        await self.app.broadcast(555, segment='unpaid', with_cta=True)
        bcast_kb = self.bot.copy_message.call_args.kwargs['reply_markup']
        self.assertEqual(bcast_kb.inline_keyboard[0][0].callback_data, 'u:plans')

        # 5. Abandoned payment draft reminder after 30 minutes
        self.db.save_payment_draft(104, 1, t - 1900)
        self.bot.send_message.reset_mock()
        await self.app.renewal_tick()
        sent_to = [c.args[0] for c in self.bot.send_message.call_args_list]
        self.assertIn(104, sent_to)

        # 6. Search by @username + Mini-CRM quick grant Forever & revoke
        self.m.answer.return_value = Obj(message_id=700)
        self.q.from_user = Obj(id=1)
        self.q.data = 'a:find'
        await self.app.admin_button(self.q)
        owner_find_msg = Obj(text='@alex_s', from_user=Obj(id=1),
                             answer=AsyncMock(return_value=Obj(message_id=701)))
        await self.app.owner_text(owner_find_msg)
        found_card = owner_find_msg.answer.call_args.args[0]
        self.assertIn('ID 101', found_card)
        self.assertIn('@alex_s', found_card)

        self.q.data = 'a:forever_plan:1'
        await self.app.admin_button(self.q)
        self.assertEqual(self.app.rate(1)['days'], FOREVER_DAYS)

        # 7. Onboarding welcome message on joining private channel
        self.db.set('invite:-100123', 'https://t.me/+club_join')
        self.bot.send_message.reset_mock()
        join_ev = Obj(from_user=u1, invite_link=Obj(invite_link='https://t.me/+club_join'),
                      approve=AsyncMock(), decline=AsyncMock())
        await self.app.join(join_ev)
        join_ev.approve.assert_awaited_once()
        self.assertEqual(self.bot.send_message.call_args.args[0], 101)
        self.assertIn('Добро пожаловать в закрытый чат', self.bot.send_message.call_args.args[1])

    async def test_cover_reply_photo_and_stale_callback_resilience(self):
        from aiogram.exceptions import TelegramBadRequest
        from aiogram.methods import AnswerCallbackQuery

        # 1. Exact reproduction of image-5.png: replying with a photo to ForceReply prompt!
        self.m.answer.return_value = Obj(message_id=900)
        self.q.from_user = Obj(id=1)
        self.q.data = 'a:cover_upload'
        await self.app.admin_button(self.q)

        reply_photo_msg = Obj(
            text=None,
            caption=None,
            photo=[Obj(file_id='candles_chart_photo_id')],
            document=None,
            from_user=Obj(id=1),
            reply_to_message=Obj(message_id=900),
            answer=AsyncMock(return_value=Obj(message_id=901)),
        )
        await self.app.admin_reply(reply_photo_msg)
        self.assertEqual(self.db.get('welcome_photo'), 'candles_chart_photo_id')
        self.assertIn('сохранена', reply_photo_msg.answer.call_args_list[0].args[0])

        # 2. Uncompressed PNG document reply also works!
        self.m.answer.return_value = Obj(message_id=910)
        await self.app.admin_button(self.q)
        reply_doc_msg = Obj(
            text=None,
            caption=None,
            photo=None,
            document=Obj(file_id='png_banner_id', mime_type='image/png', file_name='banner.png'),
            from_user=Obj(id=1),
            reply_to_message=Obj(message_id=910),
            answer=AsyncMock(return_value=Obj(message_id=911)),
        )
        await self.app.admin_reply(reply_doc_msg)
        self.assertEqual(self.db.get('welcome_photo'), 'doc:png_banner_id')

        # 3. Stale callback_query ("query is too old") does NOT crash button clicks!
        self.q.answer.side_effect = TelegramBadRequest(
            AnswerCallbackQuery(callback_query_id='1'), 'Bad Request: query is too old'
        )
        self.q.data = 'a:home'
        await self.app.admin_button(self.q)
        self.assertIn('УПРАВЛЕНИЕ ПРОЕКТОМ', self.m.edit_text.call_args.args[0])

    async def test_showcase_utm_loyalty_and_full_backup_restore(self):
        t = now()
        self.db.edit_plan(1, {'stars': 2500}, 1)
        self.bot.send_document = AsyncMock(return_value=Obj(message_id=950))
        self.m.answer_photo = AsyncMock(return_value=Obj(message_id=951))
        self.m.answer_document = AsyncMock(return_value=Obj(message_id=952))
        self.m.delete = AsyncMock()
        self.m.edit_media = AsyncMock(return_value=Obj(message_id=953))

        # ── 1. Showcase Slider («📊 Результаты и отзывы») ──
        # Hidden by default when 0 slides exist
        self.assertEqual(len(self.app.home_keyboard().inline_keyboard), 2)

        # Owner adds slide #1 via ForceReply photo + caption
        self.m.answer.return_value = Obj(message_id=800)
        self.q.from_user = Obj(id=1)
        self.q.data = 'a:showcase_add'
        await self.app.admin_button(self.q)

        slide1_msg = Obj(
            text=None,
            caption='📈 +42% к депозиту за ноябрь',
            photo=[Obj(file_id='slide_photo_1')],
            document=None,
            from_user=Obj(id=1),
            reply_to_message=Obj(message_id=800),
            answer=AsyncMock(return_value=Obj(message_id=801)),
            answer_photo=AsyncMock(return_value=Obj(message_id=802)),
        )
        await self.app.admin_reply(slide1_msg)

        # Owner adds slide #2 as PNG document
        self.m.answer.return_value = Obj(message_id=810)
        await self.app.admin_button(self.q)
        slide2_msg = Obj(
            text=None,
            caption='💬 Отзыв участника клуба',
            photo=None,
            document=Obj(file_id='slide_doc_2', mime_type='image/png', file_name='review.png'),
            from_user=Obj(id=1),
            reply_to_message=Obj(message_id=810),
            answer=AsyncMock(return_value=Obj(message_id=811)),
            answer_document=AsyncMock(return_value=Obj(message_id=812)),
        )
        await self.app.admin_reply(slide2_msg)

        slides = self.db.list_showcase_slides()
        self.assertEqual(len(slides), 2)
        # Main menu now shows the Showcase button!
        home_kb = self.app.home_keyboard().inline_keyboard
        self.assertEqual(len(home_kb), 3)
        self.assertEqual(home_kb[2][0].callback_data, 'u:showcase:0')

        # User flips through slides in showcase
        u201 = Obj(id=201, full_name='Pavel', username='pavel_tr', language_code='ru', is_premium=False)
        self.q.from_user = u201
        self.q.data = 'u:showcase:0'
        await self.app.user_button(self.q)
        self.m.answer_photo.assert_awaited()
        cap0 = self.m.answer_photo.call_args.kwargs['caption']
        kb0 = self.m.answer_photo.call_args.kwargs['reply_markup']
        self.assertIn('1 из 2', cap0)
        self.assertIn('+42%', cap0)
        flat_cb = [b.callback_data for row in kb0.inline_keyboard for b in row]
        self.assertIn('u:showcase:1', flat_cb)
        self.assertIn('u:plans', flat_cb)

        self.q.data = 'u:showcase:1'
        await self.app.user_button(self.q)
        self.m.answer_document.assert_awaited()
        self.assertIn('2 из 2', self.m.answer_document.call_args.kwargs['caption'])

        # ── 2. UTM Traffic Sources (?start=src_<slug>) ──
        self.m.answer.return_value = Obj(message_id=820)
        self.q.from_user = Obj(id=1)
        self.q.data = 'a:source_new'
        await self.app.admin_button(self.q)
        src_msg = Obj(
            text='youtube Ютуб-обзор',
            from_user=Obj(id=1),
            answer=AsyncMock(return_value=Obj(message_id=821)),
        )
        await self.app.owner_text(src_msg)
        self.assertIn('?start=src_youtube', src_msg.answer.call_args_list[0].args[0])

        # User 202 enters via ?start=src_youtube
        u202 = Obj(id=202, full_name='Maxim', username='maxim_yt', language_code='ru', is_premium=False)
        start_m = Obj(from_user=u202, chat=Obj(id=202), text='/start src_youtube',
                      answer=AsyncMock(return_value=Obj(message_id=830)))
        await self.app.start(start_m, Obj(args='src_youtube'))
        # Re-entering with another tag keeps first-touch attribution
        await self.app.start(start_m, Obj(args='src_other_channel'))

        # User 202 (no active subscription) opens requisites -> exact price 2500 ₽ (NO random tail!)
        self.q.from_user = u202
        self.q.data = 'u:request:1'
        await self.app.user_button(self.q)
        draft_202 = self.db.get_payment_draft(202)
        self.assertEqual(draft_202['price'], 2500)

        # User 202 sends receipt & owner approves -> revenue attributed to 'youtube'
        shot_202 = Obj(
            from_user=u202, chat=Obj(id=202), message_id=835,
            photo=[Obj(file_id='shot_202_fid', file_unique_id='uniq_202')],
            document=None, caption='', answer=AsyncMock(),
        )
        await self.app.relay(shot_202)
        req_202 = self.db.one('SELECT id FROM access_requests WHERE uid=202 ORDER BY id DESC LIMIT 1')['id']
        self.q.from_user = Obj(id=1)
        self.q.data = f'a:request_approve:{req_202}'
        await self.app.admin_button(self.q)

        utm_stats = {s['slug']: s for s in self.db.traffic_source_stats()}
        self.assertIn('youtube', utm_stats)
        self.assertEqual(utm_stats['youtube']['starts'], 1)
        self.assertEqual(utm_stats['youtube']['checkouts'], 1)
        self.assertEqual(utm_stats['youtube']['buyers'], 1)
        self.assertEqual(utm_stats['youtube']['revenue'], 2500)

        self.q.from_user = Obj(id=1)
        self.q.data = 'a:sources'
        await self.app.admin_button(self.q)
        self.assertIn('2500 ₽', self.m.edit_text.call_args.args[0])

        # ── 3. Auto-Loyalty Early-Renewal Discount («Для своих») ──
        self.q.from_user = Obj(id=1)
        self.q.data = 'a:loyalty_set:20'
        await self.app.admin_button(self.q)
        self.assertEqual(self.app.loyalty_discount_pct(), 20)

        # User 202 now has an ACTIVE subscription -> sees automatic -20% (2000 ₽ instead of 2500 ₽)
        self.q.from_user = u202
        self.q.data = 'u:open:1'
        await self.app.user_button(self.q)
        self.assertIn('2000 ₽', self.m.edit_text.call_args.args[0])
        self.assertIn('−20%', self.m.edit_text.call_args.args[0])

        self.q.data = 'u:request:1'
        await self.app.user_button(self.q)
        self.assertEqual(self.db.get_payment_draft(202)['price'], 2000)
        self.assertIn('продление вовремя · −20%', self.m.edit_text.call_args.args[0])

        # Lower promo (10%) does NOT reduce loyalty (20% wins -> 2000 ₽); higher promo (30%) wins -> 1750 ₽!
        self.db.create_promo('SMALL10', 10, 0, t, actor=1)
        self.db.create_promo('BIG30', 30, 0, t, actor=1)
        status, _ = self.db.apply_user_promo(202, 'SMALL10', now())
        self.assertEqual(status, 'ok')
        self.assertEqual(self.db.get_payment_draft(202)['price'], 2000)
        status, _ = self.db.apply_user_promo(202, 'BIG30', now())
        self.assertEqual(status, 'ok')
        self.assertEqual(self.db.get_payment_draft(202)['price'], 1750)
        self.db.clear_user_promo(202)

        # Renewal reminder warns active user that the -20% discount burns if subscription expires
        self.db.run('UPDATE memberships SET until=? WHERE uid=202', now() + 2 * 86400)
        self.bot.send_message.reset_mock()
        await self.app.renewal_tick()
        reminder_texts = [c.args[1] for c in self.bot.send_message.call_args_list if c.args[0] == 202]
        self.assertTrue(any('скидка −20%' in txt and 'сгорит' in txt for txt in reminder_texts))

        # Expired user (until <= now) does NOT get loyalty discount -> back to 2500 ₽
        self.db.run('UPDATE memberships SET until=? WHERE uid=202', now() - 100)
        self.assertEqual(self.db.user_loyalty_discount(202), 0)
        self.db.save_payment_draft(202, 1, now())
        self.assertEqual(self.db.get_payment_draft(202)['price'], 2500)

        # ── 4. Full 1-Click JSON Backup & Restore + /backup + Auto-Backup ──
        # /backup command delivers immediate JSON backup
        backup_cmd_msg = Obj(
            from_user=Obj(id=1),
            answer=AsyncMock(),
            answer_document=AsyncMock(return_value=Obj(message_id=875)),
        )
        await self.app.admin_command(backup_cmd_msg, Obj(command='backup', args=''))
        backup_cmd_msg.answer_document.assert_awaited_once()

        # Weekly auto-backup: first run seeds timestamp, after 8 days sends backup to owner DM
        self.bot.send_document.reset_mock()
        await self.app.maybe_auto_backup()
        self.bot.send_document.assert_not_awaited()
        self.db.set('last_auto_backup', str(now() - 8 * 86400))
        await self.app.maybe_auto_backup()
        self.bot.send_document.assert_awaited_once()
        backup_file = self.bot.send_document.call_args.args[1]
        backup_bytes = backup_file.data
        self.assertTrue(backup_file.filename.startswith('invest-backup-'))
        # Calling maybe_auto_backup again right away does NOT spam a second backup
        self.bot.send_document.reset_mock()
        await self.app.maybe_auto_backup()
        self.bot.send_document.assert_not_awaited()

        # Simulate complete database wipe (e.g. fresh Neon DB) and 1-click restore via /admin
        self.db.run('DELETE FROM reviews')
        self.db.run('DELETE FROM payments')
        self.db.run('DELETE FROM order_plans')
        self.db.run('DELETE FROM orders')
        self.db.run('DELETE FROM memberships')
        self.db.run('DELETE FROM showcase_slides')
        self.db.run('DELETE FROM user_sources')
        self.db.run('DELETE FROM traffic_sources')
        self.assertEqual(len(self.db.list_showcase_slides()), 0)
        self.assertIsNone(self.db.one('SELECT * FROM memberships WHERE uid=202'))

        self.m.answer.return_value = Obj(message_id=880)
        self.q.from_user = Obj(id=1)
        self.q.data = 'a:backup_restore'
        await self.app.admin_button(self.q)

        restore_msg = Obj(
            text=None,
            caption=None,
            photo=None,
            document=Obj(file_id='backup_json_fid', file_name='backup.json', raw_bytes=backup_bytes),
            from_user=Obj(id=1),
            reply_to_message=Obj(message_id=880),
            answer=AsyncMock(return_value=Obj(message_id=881)),
        )
        await self.app.admin_reply(restore_msg)
        self.assertIn('восстановлена из бэкапа', restore_msg.answer.call_args_list[0].args[0])

        # Verify everything came back intact + sequences allow inserting new records cleanly
        self.assertEqual(len(self.db.list_showcase_slides()), 2)
        self.assertIsNotNone(self.db.one('SELECT * FROM memberships WHERE uid=202'))
        restored_utm = {s['slug']: s for s in self.db.traffic_source_stats()}
        self.assertEqual(restored_utm['youtube']['revenue'], 2500)
        new_plan_id = self.db.create_plan('После бэкапа', 30, 3000, 'ok', actor=1)
        self.assertGreater(new_plan_id, 1)

    async def test_gifts_churn_whitelist_honest_freeze_and_digest(self):
        from aiogram.enums import ChatMemberStatus

        t = now()
        self.db.edit_plan(1, {'stars': 2000}, 1)
        self.db.set('invite:-100123', 'https://t.me/+club_invite')
        self.bot.get_chat_member = AsyncMock(return_value=Obj(status=ChatMemberStatus.LEFT, is_member=False))
        self.bot.ban_chat_member = AsyncMock()
        self.bot.unban_chat_member = AsyncMock()

        # ── 5 (pre-check). Silent morning digest when 0 events happened ──
        sent_empty = await self.app.send_daily_digest(force=False)
        self.assertFalse(sent_empty)

        # ── 1. One-time Gift Links (?start=gift_<token>) ──
        self.m.answer.return_value = Obj(message_id=920)
        self.q.from_user = Obj(id=1)
        self.q.data = 'a:gift_custom'
        await self.app.admin_button(self.q)
        gift_prompt_msg = Obj(
            text='14 Победитель конкурса',
            from_user=Obj(id=1),
            answer=AsyncMock(return_value=Obj(message_id=921)),
        )
        await self.app.owner_text(gift_prompt_msg)
        gifts = self.db.list_gift_links()
        self.assertEqual(len(gifts), 1)
        tok = gifts[0]['token']

        # Owner clicking own gift link does NOT burn it
        admin_start = Obj(from_user=Obj(id=1, full_name='Owner', username='owner'), chat=Obj(id=1),
                          text=f'/start gift_{tok}', answer=AsyncMock(return_value=Obj(message_id=922)))
        await self.app.start(admin_start, Obj(args=f'gift_{tok}'))
        self.assertIsNone(self.db.get_gift_link(tok)['claimed_by'])

        # User 301 activates gift link -> gets 14 days immediately
        u301 = Obj(id=301, full_name='Winner', username='winner_1', language_code='ru', is_premium=False)
        u301_start = Obj(from_user=u301, chat=Obj(id=301), text=f'/start gift_{tok}',
                         answer=AsyncMock(return_value=Obj(message_id=923)))
        await self.app.start(u301_start, Obj(args=f'gift_{tok}'))
        self.assertEqual(self.db.get_gift_link(tok)['claimed_by'], 301)
        mem_301 = self.db.one('SELECT until FROM memberships WHERE uid=301')
        self.assertGreater(mem_301['until'], now() + 13 * 86400)

        # User 302 tries the same gift link -> rejected
        u302 = Obj(id=302, full_name='Late', username='late_2', language_code='ru', is_premium=False)
        u302_start = Obj(from_user=u302, chat=Obj(id=302), text=f'/start gift_{tok}',
                         answer=AsyncMock(return_value=Obj(message_id=924)))
        await self.app.start(u302_start, Obj(args=f'gift_{tok}'))
        self.assertIn('уже была использована', u302_start.answer.call_args_list[0].args[0])
        self.assertIsNone(self.db.one('SELECT * FROM memberships WHERE uid=302'))

        # ── 2. Churn Survey + Smart 24h Auto-Offer on «Дорого» ──
        u303 = Obj(id=303, full_name='ExMember', username='ex_303', language_code='ru', is_premium=False)
        self.db.start(303, t - 40 * 86400)
        self.db.run('INSERT INTO memberships(uid, until, removed) VALUES (303, ?, 1)', now() - 2 * 86400)
        self.bot.send_message.reset_mock()
        await self.app.renewal_tick()
        survey_msgs = [c.args[1] for c in self.bot.send_message.call_args_list if c.args[0] == 303]
        self.assertEqual(len(survey_msgs), 1)
        self.assertIn('почему решили сделать паузу', survey_msgs[0])

        # User 303 taps «💸 Сейчас дороговато» -> gets -25% for 24h (2000 ₽ -> 1500 ₽)
        self.q.from_user = u303
        self.q.data = 'u:churn:price'
        await self.app.user_button(self.q)
        self.assertIn('−25%', self.m.edit_text.call_args.args[0])
        self.assertEqual(self.db.user_winback_discount(303), 25)

        self.q.data = 'u:request:1'
        await self.app.user_button(self.q)
        self.assertEqual(self.db.get_payment_draft(303)['price'], 1500)
        self.assertIn('персональная скидка возврата · −25%', self.m.edit_text.call_args.args[0])
        self.assertEqual(self.db.churn_stats()['price'], 1)
        # Once renewed/granted, one-time winback discount is consumed
        self.db.grant(303, 30, now())
        self.assertEqual(self.db.user_winback_discount(303), 0)

        # ── 3. Whitelist (Kick Immunity) + Anti-Stowaway («Анти-заяц») ──
        self.db.start(304, t)
        self.db.run('INSERT INTO memberships(uid, until, removed) VALUES (304, ?, 0)', now() - 500)
        self.q.from_user = Obj(id=1)
        self.q.data = 'a:wl_toggle:304'
        await self.app.admin_button(self.q)
        self.assertTrue(self.db.is_whitelisted(304))

        # Whitelisted user is NOT kicked on expire_once and IS approved on join
        self.bot.get_chat_member.return_value = Obj(status=ChatMemberStatus.MEMBER, is_member=True)
        self.bot.ban_chat_member.reset_mock()
        await self.app.expire_once()
        self.bot.ban_chat_member.assert_not_awaited()
        join_wl = Obj(
            from_user=Obj(id=304, full_name='Mod', username='mod304'),
            invite_link=Obj(invite_link='https://t.me/+club_invite'),
            approve=AsyncMock(), decline=AsyncMock(),
        )
        await self.app.join(join_wl)
        join_wl.approve.assert_awaited_once()

        # Unsubscribed stowaway (305) writes in closed chat -> owner gets alert -> kicks in 1 click
        stowaway = Obj(id=305, full_name='Stowaway', username='hare305',
                       language_code='ru', is_premium=False, is_bot=False)
        self.bot.send_message.reset_mock()
        chan_msg = Obj(from_user=stowaway, sender_chat=None, chat=Obj(id=-100123), text='Привет всем!')
        await self.app.on_channel_message(chan_msg)
        self.assertEqual(self.bot.send_message.call_args.args[0], 1)
        self.assertIn('без подписки в закрытом чате', self.bot.send_message.call_args.args[1])

        self.q.from_user = Obj(id=1)
        self.q.data = 'a:kick_stowaway:305'
        await self.app.admin_button(self.q)
        self.bot.ban_chat_member.assert_awaited_once_with(-100123, 305)
        self.bot.unban_chat_member.assert_awaited_once_with(-100123, 305, only_if_banned=True)

        # ── 4. Honest Subscription Freeze («Каникулы» with Immediate Chat Removal) ──
        # Disabled by default
        self.assertEqual(self.db.can_freeze_membership(301, now())[0], 'disabled')
        self.q.from_user = Obj(id=1)
        self.q.data = 'a:freeze_set:14'
        await self.app.admin_button(self.q)
        self.assertEqual(self.app.freeze_max_days(), 14)

        # User 301 is currently a member of closed chat -> clicks freeze_yes -> IMMEDIATELY soft-kicked!
        self.bot.get_chat_member.return_value = Obj(status=ChatMemberStatus.MEMBER, is_member=True)
        self.bot.ban_chat_member.reset_mock()
        self.bot.unban_chat_member.reset_mock()
        self.q.from_user = u301
        self.q.data = 'u:freeze_yes'
        await self.app.user_button(self.q)
        self.bot.ban_chat_member.assert_awaited_once_with(-100123, 301)
        self.bot.unban_chat_member.assert_awaited_once_with(-100123, 301, only_if_banned=True)
        self.assertIsNotNone(self.db.get_freeze(301))

        # While frozen, User 301 CANNOT sneak back into the chat via invite link!
        join_frozen = Obj(
            from_user=u301,
            invite_link=Obj(invite_link='https://t.me/+club_invite'),
            approve=AsyncMock(), decline=AsyncMock(),
        )
        await self.app.join(join_frozen)
        join_frozen.decline.assert_awaited_once()
        join_frozen.approve.assert_not_awaited()

        # User 301 clicks unfreeze -> saved days restored + invited back + cannot freeze a 2nd time in same cycle!
        self.bot.get_chat_member.return_value = Obj(status=ChatMemberStatus.LEFT, is_member=False)
        self.q.from_user = u301
        self.q.data = 'u:unfreeze'
        await self.app.user_button(self.q)
        self.assertIsNone(self.db.get_freeze(301))
        self.assertGreater(self.db.one('SELECT until FROM memberships WHERE uid=301')['until'], now() + 13 * 86400)
        self.assertEqual(self.db.can_freeze_membership(301, now())[0], 'already_used')

        # Auto-unfreeze when max_until elapses
        self.db.freeze_membership(303, 7, now() - 8 * 86400)
        self.assertIsNotNone(self.db.get_freeze(303))
        await self.app.renewal_tick()
        self.assertIsNone(self.db.get_freeze(303))
        self.assertGreater(self.db.one('SELECT until FROM memberships WHERE uid=303')['until'], now() + 20 * 86400)

        # ── 5. Morning Digest with activity + Backup round-trip of new tables ──
        self.bot.send_message.reset_mock()
        sent_digest = await self.app.send_daily_digest(force=False)
        self.assertTrue(sent_digest)
        self.assertIn('УТРЕННЯЯ СВОДКА', self.bot.send_message.call_args.args[1])

        snap = self.db.export_full_backup()
        self.assertEqual(len(snap['tables']['whitelist']), 1)
        self.assertEqual(len(snap['tables']['gift_links']), 1)
        self.db.run('DELETE FROM whitelist')
        self.db.import_full_backup(snap, actor=1)
        self.assertTrue(self.db.is_whitelisted(304))

    async def test_rapid_multi_click_admin_panel_latest_wins_and_cache_speed(self):
        import asyncio
        import time as _time
        from aiogram.exceptions import TelegramRetryAfter
        from aiogram.methods import EditMessageText

        # 1. Settings & showcase RAM caches avoid repeated DB round-trips and stay coherent
        self.assertFalse(self.db.has_showcase_slides())
        sid = self.db.add_showcase_slide('slide_fid_1', 'photo', 'Кейс +40%', now(), actor=1)
        self.assertTrue(self.db.has_showcase_slides())
        self.db.delete_showcase_slide(sid, actor=1)
        self.assertFalse(self.db.has_showcase_slides())

        self.db.set('loyalty_discount_pct', '15')
        self.assertEqual(self.db.get('loyalty_discount_pct'), '15')
        self.db.run("DELETE FROM settings WHERE key='loyalty_discount_pct'")
        self.assertEqual(self.db.get('loyalty_discount_pct', '0'), '0')

        # 2. bot.get_me() is cached across multiple panels (gifts, sources, rate)
        self.bot.get_me.reset_mock()
        self.bot.get_me.return_value = Obj(username='invest_club_bot')
        panel_msg = Obj(
            chat=Obj(id=1),
            message_id=777,
            edit_text=AsyncMock(),
            answer=AsyncMock(return_value=Obj(message_id=778)),
            delete=AsyncMock(),
        )
        for cb_data in ('a:gifts', 'a:sources', 'a:rate:1', 'a:gifts'):
            q = Obj(from_user=Obj(id=1), message=panel_msg, data=cb_data, answer=AsyncMock())
            await self.app.admin_button(q)
        self.assertEqual(self.bot.get_me.await_count, 1)

        # 3. Rapid simultaneous multi-clicks on the same message:
        #    slow earlier query finishes AFTER a fast later click -> stale edit_text is skipped!
        panel_msg.edit_text.reset_mock()
        orig_rev = self.db.revenue_stats

        def slow_revenue_stats(*args, **kwargs):
            _time.sleep(0.08)
            return orig_rev(*args, **kwargs)

        self.db.revenue_stats = slow_revenue_stats
        try:
            q_slow = Obj(from_user=Obj(id=1), message=panel_msg, data='a:stats', answer=AsyncMock())
            q_mid = Obj(from_user=Obj(id=1), message=panel_msg, data='a:tariffs:0', answer=AsyncMock())
            q_last = Obj(from_user=Obj(id=1), message=panel_msg, data='a:people', answer=AsyncMock())

            t1 = asyncio.create_task(self.app.admin_button(q_slow))
            await asyncio.sleep(0.005)
            t2 = asyncio.create_task(self.app.admin_button(q_mid))
            await asyncio.sleep(0.005)
            t3 = asyncio.create_task(self.app.admin_button(q_last))
            await asyncio.gather(t1, t2, t3)
        finally:
            self.db.revenue_stats = orig_rev

        # All 3 spinners were answered immediately, and the final visible screen is 'ПОДПИСЧИКИ И ПОИСК' (not overwritten by slow stats!)
        q_slow.answer.assert_awaited_once()
        q_mid.answer.assert_awaited_once()
        q_last.answer.assert_awaited_once()
        final_text = panel_msg.edit_text.call_args.args[0]
        self.assertIn('ПОДПИСЧИКИ И ПОИСК', final_text)
        rendered_texts = [c.args[0] for c in panel_msg.edit_text.call_args_list]
        self.assertNotIn('СТАТИСТИКА И КАССА', rendered_texts)

        # 4. TelegramRetryAfter on rapid button mashing does NOT crash webhook handler with 503
        panel_msg.edit_text.side_effect = TelegramRetryAfter(
            method=EditMessageText(chat_id=1, message_id=777, text='x'),
            message='Flood control exceeded',
            retry_after=3,
        )
        q_flood = Obj(from_user=Obj(id=1), message=panel_msg, data='a:home', answer=AsyncMock())
        await self.app.admin_button(q_flood)
        q_flood.answer.assert_awaited_once()

    async def test_data_safety_backup_atomicity_freeze_edges_and_resilience(self):
        from aiogram.exceptions import TelegramBadRequest
        from aiogram.methods import SendDocument, SendPhoto

        t = now()
        self.db.start(401, t)
        self.db.start(402, t)
        self.db.grant(401, 20, t, actor=1)
        self.db.grant(402, 10, t, actor=1)
        self.db.set('freeze_max_days', '14')

        # 1. Freeze user 401 -> excluded from 'expired'/'unpaid' broadcasts AND included in extend_all!
        fr = self.db.freeze_membership(401, 14, t)
        self.assertIsNotNone(fr)
        expired_ids = {r['id'] for r in self.db.broadcast_recipients('expired', 1, t + 10)}
        unpaid_ids = {r['id'] for r in self.db.broadcast_recipients('unpaid', 1, t + 10)}
        self.assertNotIn(401, expired_ids)
        self.assertNotIn(401, unpaid_ids)

        self.db.set('extend_confirmation', '999:5')
        extended_cnt = self.db.extend_all(1, '999:5', 5, t + 1)
        self.assertEqual(extended_cnt, 2)
        self.assertEqual(self.db.get_freeze(401)['remaining_sec'], fr['remaining_sec'] + 5 * 86400)

        # 2. Whitelisted user cannot enter contradictory freeze state
        self.db.add_whitelist(402, 'VIP', t, actor=1)
        self.assertEqual(self.db.can_freeze_membership(402, t)[0], 'whitelisted')

        # 3. Backup safety: wrong JSON & corrupted mid-import rollback 100% without losing data
        snap = self.db.export_full_backup()
        with self.assertRaises(ValueError):
            self.db.import_full_backup({'format': 'other-app', 'tables': {'users': []}})
        with self.assertRaises(ValueError):
            self.db.import_full_backup({'tables': {}})

        # Add an accidental post-backup grant & junk plan, then verify corrupted import rolls back
        self.db.grant(499, 365, t, actor=1)
        junk_plan = self.db.create_plan('Лишний тариф', 30, 9999, '', actor=1, enabled=1)
        broken_snap = {
            'format': 'invest-bot-backup',
            'version': 2,
            'tables': {
                'settings': snap['tables']['settings'],
                'plans': [{'id': 'NOT_AN_INT_OR_MISSING_TITLE'}],
            },
        }
        with self.assertRaises(ValueError):
            self.db.import_full_backup(broken_snap, actor=1)
        # Existing DB is 100% untouched after rollback!
        self.assertIsNotNone(self.db.one('SELECT * FROM memberships WHERE uid=499'))

        # Valid restore cleanly removes post-backup mistakes (499 & junk_plan) and restores exact snapshot
        self.db.import_full_backup(snap, actor=1)
        self.assertIsNone(self.db.one('SELECT * FROM memberships WHERE uid=499'))
        self.assertIsNone(self.db.rate(junk_plan) if hasattr(self.db, 'rate') else self.app.rate(junk_plan))
        self.assertIsNotNone(self.db.get_freeze(401))
        self.assertTrue(self.db.is_whitelisted(402))

        # 4. Auto-backup retries if Telegram API fails instead of silently skipping 7 days
        old_ts = str(t - 8 * 86400)
        self.db.set('last_auto_backup', old_ts)
        self.bot.send_document = AsyncMock(
            side_effect=TelegramBadRequest(method=SendDocument(chat_id=1, document='x'), message='Temporary fail')
        )
        await self.app.maybe_auto_backup()
        self.assertEqual(self.db.get('last_auto_backup'), old_ts)

        self.bot.send_document = AsyncMock(return_value=Obj(message_id=990))
        await self.app.maybe_auto_backup()
        self.assertGreater(int(self.db.get('last_auto_backup')), int(old_ts))

        # 5. Customer showcase survives invalid file_id (e.g., after BOT_TOKEN change) without deleting menu
        self.db.add_showcase_slide('old_token_file_id', 'photo', 'Отзыв клиента', t, actor=1)
        sc_msg = Obj(
            chat=Obj(id=402),
            message_id=555,
            answer_photo=AsyncMock(
                side_effect=TelegramBadRequest(method=SendPhoto(chat_id=402, photo='x'), message='wrong file identifier')
            ),
            delete=AsyncMock(),
            edit_text=AsyncMock(),
            answer=AsyncMock(),
        )
        await self.app.user_showcase(sc_msg, 0)
        sc_msg.delete.assert_not_awaited()
        sc_msg.edit_text.assert_awaited_once()
        self.assertIn('Отзыв клиента', sc_msg.edit_text.call_args.args[0])

    async def test_backup_restore_rejects_partial_and_oversized_input(self):
        import gzip
        import json

        from interface import MAX_BACKUP_FILE_BYTES, _decode_backup_payload

        at = now()
        self.db.grant(700, 30, at, actor=1)
        existing = self.db.one('SELECT until FROM memberships WHERE uid=700')['until']

        partial_full_tables = {
            table: [] for table, _primary_keys, _columns in self.db.BACKUP_SPECS if table != 'payments'
        }
        invalid_payloads = (
            {'format': 'invest-bot-backup', 'version': 2, 'tables': {'users': []}},
            {'format': 'invest-bot-backup', 'version': 2, 'tables': partial_full_tables},
            {
                'format': 'invest-bot-backup',
                'version': 2,
                'tables': {'settings': [], 'users': [{}], 'plans': [], 'memberships': []},
            },
            {
                'format': 'invest-bot-backup',
                'version': 2,
                'tables': {'settings': [], 'users': [], 'plans': [], 'memberships': [], 'terminal_trades': {}},
            },
        )
        for payload in invalid_payloads:
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                self.db.import_full_backup(payload, actor=1)
            self.assertEqual(self.db.one('SELECT until FROM memberships WHERE uid=700')['until'], existing)

        payload = {'format': 'invest-bot-backup', 'version': 2, 'tables': {'settings': []}}
        encoded = json.dumps(payload).encode('utf-8')
        self.assertEqual(_decode_backup_payload(gzip.compress(encoded)), payload)
        with self.assertRaisesRegex(ValueError, 'допустимый размер'):
            _decode_backup_payload(gzip.compress(b'x' * 33), max_file_bytes=128, max_expanded_bytes=32)
        with self.assertRaisesRegex(ValueError, 'слишком велик'):
            _decode_backup_payload(b'x' * 11, max_file_bytes=10, max_expanded_bytes=32)

        too_large_msg = Obj(
            document=Obj(file_name='backup.json', file_size=MAX_BACKUP_FILE_BYTES + 1),
            answer=AsyncMock(),
        )
        self.assertTrue(await self.app._restore_backup_from_message(too_large_msg))
        self.bot.get_file.assert_not_awaited()
        too_large_msg.answer.assert_awaited_once()
        self.assertEqual(self.db.one('SELECT until FROM memberships WHERE uid=700')['until'], existing)


@unittest.skipUnless(os.getenv('TEST_DATABASE_URL'), 'TEST_DATABASE_URL not provided')
class RequestPostgresTests(RequestTests):
    def setUp(self):
        super().setUp()
        self.app.db = self.db = test_render.make_pg_store(self)
