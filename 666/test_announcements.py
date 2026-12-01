import os
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

from aiogram.enums import ChatMemberStatus, ChatType

import test_interface
import test_render
from bot import init_bot
from storage import now


class AnnouncementTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        test_interface.InterfaceTests.setUp(self)

    async def test_broadcast_always_enabled_and_no_optout_buttons(self):
        # Main menu has NO «Объявления» / u:news button
        home_cbs = [btn.callback_data for row in self.app.home_keyboard().inline_keyboard for btn in row]
        home_lbls = [btn.text for row in self.app.home_keyboard().inline_keyboard for btn in row]
        self.assertNotIn('u:news', home_cbs)
        self.assertFalse(any('объявлен' in lbl.lower() for lbl in home_lbls))

        t = now()
        self.db.run('INSERT INTO users(id,first_seen,last_start,news) VALUES (?, ?, ?, 0)', 2, t, t)
        self.db.start(2, t)  # Automatically enabled on /start
        self.db.start(3, t)
        self.db.start(4, t)
        self.db.start(self.app.admin, t)
        self.db.run('INSERT INTO users(id,first_seen,last_start,starts,news) VALUES (?, ?, ?, 0, 1)', 5, t, t)

        # Clicking legacy u:announcement_off or u:news_off cannot turn off broadcasts
        self.q.from_user.id = 4
        self.q.data = 'u:announcement_off'
        self.m.edit_reply_markup = AsyncMock()
        await self.app.user_button(self.q)
        self.q.data = 'u:news_off'
        await self.app.user_button(self.q)

        await self.app.broadcast(678)
        delivered_to = sorted(c.args[0] for c in self.bot.copy_message.call_args_list)
        self.assertEqual(delivered_to, [2, 3, 4])
        # Broadcast messages do NOT include an opt-out button
        for c in self.bot.copy_message.call_args_list:
            self.assertIsNone(c.kwargs['reply_markup'])

    async def test_public_menu_no_privacy_command(self):
        self.bot.get_chat.return_value = Obj(type=ChatType.SUPERGROUP, username=None)
        self.bot.get_chat_member.return_value = Obj(status=ChatMemberStatus.ADMINISTRATOR,
                                                     can_invite_users=True, can_restrict_members=True)
        self.bot.get_me.return_value = Obj(id=100)
        await init_bot(self.bot, self.app.admin, self.app.channel)
        public = self.bot.set_my_commands.call_args_list[0].args[0]
        self.assertNotIn('privacy', [v.command for v in public])
        self.q.from_user.id = 2
        self.q.data = 'u:support'
        await self.app.user_button(self.q)
        kb = self.m.edit_text.call_args.kwargs['reply_markup']
        labels = [btn.text for row in kb.inline_keyboard for btn in row]
        self.assertFalse(any('обрабатываются данные' in lbl.lower() for lbl in labels))
        await self.app.support(self.m)
        kb_cmd = self.m.answer.call_args.kwargs['reply_markup']
        cmd_labels = [btn.text for row in kb_cmd.inline_keyboard for btn in row]
        self.assertFalse(any('обрабатываются данные' in lbl.lower() for lbl in cmd_labels))

    async def test_plan_card_formats_and_escapes_owner_text(self):
        self.db.edit_plan(1, {'title': '<Новое>', 'description': 'Обзор A & B'}, 1)
        self.db.set('text:resource_label', 'Чат <VIP>')
        await self.app.user_plan(self.m, 1)
        markup = self.m.edit_text.call_args.kwargs['reply_markup']
        self.assertFalse(any(row[0].callback_data.startswith('u:buy:') for row in markup.inline_keyboard))
        self.db.set('sales_paused', '0')
        await self.app.user_plan(self.m, 1)
        text = self.m.edit_text.call_args.args[0]
        self.assertIn('<b>Стоимость:</b> 250 ₽', text)
        self.assertIn('Оплата по реквизитам', text)
        self.assertIn('Чат &lt;VIP&gt;', text)
        self.assertIn('A &amp; B', text)
        self.assertIn('Вариант доступа: &lt;Новое&gt;', text)


@unittest.skipUnless(os.getenv('TEST_DATABASE_URL'), 'TEST_DATABASE_URL not provided')
class AnnouncementPostgresTests(AnnouncementTests):
    def setUp(self):
        super().setUp()
        self.app.db = self.db = test_render.make_pg_store(self)
