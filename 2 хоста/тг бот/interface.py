"""Button-driven customer and owner flows; all settings live in the existing database."""
import asyncio
import base64
import contextvars
import csv
import gzip
import hashlib
import io
import json
import logging
import os
import re
import secrets
import struct
import time
import zlib
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from html import escape
from types import SimpleNamespace

from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramRetryAfter
from aiogram import F
from aiogram.filters import Command
from aiogram.types import (
    BufferedInputFile, ChatMemberUpdated, ForceReply, InlineKeyboardButton, InlineKeyboardMarkup,
    InputMediaPhoto, LinkPreviewOptions, WebAppInfo,
)

try:
    from pypdf import PdfReader
except ImportError:  # pragma: no cover
    PdfReader = None

from bot import App, DAY, FOREVER_DAYS, MSK, format_days, is_member, keyboard, profile, safe_answer, utc
from storage import now
from features import author_desk_enabled, trading_enabled

OWNER_MENU = keyboard(
    [('📈 Терминал (MOEX & Crypto)', 'a:terminal'), ('📺 Каналы в подписках', 'a:channels')],
    [('📊 Статистика и касса', 'a:stats'), ('📋 Варианты доступа', 'a:tariffs:0')],
    [('💳 Реквизиты оплаты', 'a:requisites'), ('📥 Заявки / Скрины', 'a:requests:0')],
    [('📊 Витрина (отзывы)', 'a:showcase:0'), ('📈 Источники (UTM)', 'a:sources')],
    [('🎟 Промокоды', 'a:promos'), ('🎁 Подарки-ссылки', 'a:gifts')],
    [('🤝 Рефералы', 'a:referrals'), ('📉 Отток и возврат', 'a:churn')],
    [('👥 Подписчики', 'a:people'), ('🎨 Дизайн и обложка', 'a:design')],
    [('📣 Рассылка', 'a:broadcast_ui'), ('💾 Бэкап базы', 'a:backup_panel')],
    [('🗄 Память Neon / Render', 'a:storage_quota'), ('📋 Журнал', 'a:audit:0')],
    [('🏆 Розыгрыш', 'a:giveaway'), ('👁 Предпросмотр', 'a:preview')],
    [('🗃 Архив оплат', 'a:payments')],
)
OWNER_BACK = [('‹ Управление', 'a:home')]
MENU_HOME = [('⌂ Главное меню', 'u:home')]
DESIGN = {
    'welcome': ('Приветствие', 'Добро пожаловать в закрытый клуб!\n\n📈 Здесь публикуются идеи и разборы рынка. Выберите вариант, чтобы оплатить по реквизитам и получить доступ.', 1500),
    'resource_label': ('Название закрытого ресурса', 'Приватный чат проекта', 80),
    'tariffs': ('Текст над вариантами доступа', 'Выберите тариф. После перевода по реквизитам отправьте скриншот чека на проверку.', 900),
    'requisites': ('Реквизиты для оплаты', 'Банк: Т-Банк / Сбербанк\nНомер карты: 2200 7000 1234 5678\nСБП (по номеру): +7 (999) 123-45-67\nПолучатель: Владелец проекта', 1000),
    'payment_note': ('Инструкция к оплате', 'Переведите точную сумму тарифа по реквизитам выше, затем отправьте скриншот чека (фото или документ) прямо в этот чат для проверки.', 800),
    'support': ('Текст поддержки', 'Напишите сюда свой вопрос. По оплате укажите, что случилось, без реквизитов и кодов.', 900),
    'paid': ('Ответ после оплаты', 'Оплата получена.', 450),
    'onboarding': ('Навигация после входа в чат', '🎉 Добро пожаловать в закрытый чат! Обязательно прочитайте закреплённое сообщение — там собрана навигация и правила клуба.', 1200),
    'faq': ('Текст своей страницы', '', 2500),
    'faq_label': ('Название своей кнопки', 'ℹ️ О проекте', 25),
    'menu_showcase': ('Кнопка «Результаты и отзывы»', '📊 Результаты и отзывы', 25),
    'menu_plans': ('Кнопка «Тарифы»', '📋 Варианты доступа', 25),
    'menu_access': ('Кнопка «Мой доступ»', '🔐 Мой доступ', 25),
    'menu_support': ('Кнопка «Поддержка»', '💬 Поддержка', 25),
}
PAGE = 6
LOG = logging.getLogger('invest_bot.renewal')
UI_LOG = logging.getLogger('invest_bot.telegram_ui')
AUDIT_FIELDS = {'title': 'Название', 'days': 'Срок в днях', 'stars': 'Цена (₽)',
                'old_price': 'Старая цена (₽)', 'enabled': 'Публикация', 'description': 'Описание'}
REASK_REASONS = {
    'sum': 'На чеке не видно сумму, дату или получателя перевода',
    'pdf': 'Пришлите полную PDF-квитанцию или чек из банковского приложения',
    'wait': 'Перевод пока не поступил — проверьте статус операции и пришлите чек',
    'any': 'Пожалуйста, отправьте чёткий скриншот или PDF-файл чека об оплате',
}
_COPYABLE_RE = re.compile(
    r'(?<!\d)(?:(?:\d{4}[\s-]){3}\d{4}|\d{16,19}|(?:\+\d|8(?=[\s(-]*9))[\s()-]*(?:\d[\s()-]*){9,13}\d)(?!\d)'
)
SEG_LABELS = {
    'all': '📣 Все пользователи бота',
    'unpaid': '🔥 Не покупали (дожим в оплату)',
    'expired': '🔄 Бывшие подписчики (возврат)',
    'active': '🟢 Только активные подписчики',
}


def format_requisites_html(raw: str) -> str:
    return _COPYABLE_RE.sub(lambda m: f'<code>{m.group(0)}</code>', escape(raw))


def check_pdf_amount(raw_bytes: bytes, expected_rub: int) -> str:
    if not PdfReader or not raw_bytes or expected_rub <= 0 or not raw_bytes.startswith(b'%PDF'):
        return ''
    try:
        reader = PdfReader(io.BytesIO(raw_bytes))
        chunks = [(page.extract_text() or '') for page in reader.pages[:4]]
        full_text = '\n'.join(chunks).strip()
        if not full_text:
            return 'scan'
        compact = re.sub(r'(?<=\d)[\s\xa0\u202f]+(?=\d{3}(?!\d))', '', full_text)
        if re.search(rf'(?<!\d){expected_rub}(?:[.,]00)?(?!\d)', compact):
            return 'found'
        return 'missing'
    except Exception:
        return ''


def format_pdf_status(status: str, price: int) -> str:
    if status == 'found' and price:
        return f'✅ Автопроверка PDF: сумма {price} ₽ найдена в чеке'
    if status == 'missing' and price:
        return f'⚠️ Автопроверка PDF: сумма {price} ₽ не найдена в тексте PDF (проверьте глазами)'
    if status == 'scan':
        return 'ℹ️ Автопроверка PDF: скан без текстового слоя (проверьте глазами)'
    return ''


MAX_BACKUP_FILE_BYTES = 20 * 1024 * 1024
MAX_BACKUP_EXPANDED_BYTES = 32 * 1024 * 1024


def _decode_backup_payload(raw_bytes, *, max_file_bytes=MAX_BACKUP_FILE_BYTES,
                           max_expanded_bytes=MAX_BACKUP_EXPANDED_BYTES):
    if not isinstance(raw_bytes, (bytes, bytearray)) or not raw_bytes:
        raise ValueError('Файл резервной копии пуст.')
    if len(raw_bytes) > max_file_bytes:
        raise ValueError('Файл резервной копии слишком велик.')
    raw = bytes(raw_bytes)
    if raw.startswith(b'\x1f\x8b'):
        expanded = bytearray()
        with gzip.GzipFile(fileobj=io.BytesIO(raw), mode='rb') as stream:
            while True:
                chunk = stream.read(min(1024 * 1024, max_expanded_bytes + 1 - len(expanded)))
                if not chunk:
                    break
                expanded.extend(chunk)
                if len(expanded) > max_expanded_bytes:
                    raise ValueError('Распакованный бэкап превышает допустимый размер.')
        raw = bytes(expanded)
    elif len(raw) > max_expanded_bytes:
        raise ValueError('Файл резервной копии слишком велик.')
    return json.loads(raw.decode('utf-8-sig'))


def decimal(raw, size=16):
    return int(raw) if raw and re.fullmatch(rf'[0-9]{{1,{size}}}', raw) else None


_NAV_CTX: contextvars.ContextVar[tuple[tuple[int, int], int] | None] = contextvars.ContextVar('_nav_ctx', default=None)


class InterfaceApp(App):
    def __init__(self, bot, db, admin, channel, public_url: str = ''):
        super().__init__(bot, db, admin, channel)
        self._panel_seq: dict[tuple[int, int], int] = {}
        self._cached_username: str | None = None
        self._profile_save_tasks: set[asyncio.Task] = set()
        self._profile_save_last: dict[int, float] = {}
        self.public_url = (public_url or '').strip().rstrip('/')
        self.private_router.message.register(self.terminal_command, Command('terminal'))
        self.private_router.message.register(self.ref_command, Command('ref'))
        self.private_router.message.register(self.storage_command, Command('storage'), F.from_user.id == admin)
        self.private_router.message.register(self.cancel_command, Command('cancel'), F.from_user.id == admin)
        self.private_router.message.register(self.owner_photo, F.from_user.id == admin, F.photo)
        self.private_router.message.register(self.owner_media, F.from_user.id == admin, ~F.text, ~F.photo)
        self.private_router.message.register(self.owner_text, F.from_user.id == admin, F.text)
        self.router.my_chat_member.register(self.on_bot_chat_member)
        # Parent router registers owner replies before its non-owner fallback.

    async def on_bot_chat_member(self, event: ChatMemberUpdated):
        chat = getattr(event, 'chat', None)
        new_m = getattr(event, 'new_chat_member', None)
        actor_u = getattr(event, 'from_user', None)
        actor_id = int(getattr(actor_u, 'id', 0) or 0)
        if not chat or not new_m or chat.type not in {ChatType.CHANNEL, ChatType.SUPERGROUP}:
            return
        if actor_id != self.admin and chat.id != self.channel:
            return
        if new_m.status == ChatMemberStatus.ADMINISTRATOR:
            title = (getattr(chat, 'title', None) or f'Канал {chat.id}').strip()
            can_inv = bool(getattr(new_m, 'can_invite_users', False))
            can_ban = bool(getattr(new_m, 'can_restrict_members', False))
            await asyncio.to_thread(
                self.db.save_club_channel,
                chat.id,
                title,
                is_primary=(chat.id == self.channel),
                enabled=True,
                actor=self.admin,
                at=now(),
            )
            warn = ''
            if not (can_inv and can_ban):
                warn = (
                    '\n\n⚠️ <b>Внимание:</b> включите боту в настройках администратора этого канала '
                    'галочки <b>«Пригласительные ссылки»</b> и <b>«Блокировка участников»</b>!'
                )
            await self.notify(
                f'📺 <b>Подключён закрытый ресурс:</b> «{escape(title)}»\n'
                f'ID: <code>{chat.id}</code>{warn}\n\n'
                'Теперь вы можете выбрать, в какие тарифы подписки включать доступ к этому каналу:',
                parse_mode='HTML',
                reply_markup=keyboard(
                    [('📺 Настроить тарифы для канала', f'a:ch_view:{chat.id}')],
                    [('📺 Все каналы клуба', 'a:channels')],
                ),
            )

    def terminal_base_url(self) -> str:
        raw = (
            os.getenv('SITE_PUBLIC_URL', '').strip()
            or self.public_url
            or os.getenv('PUBLIC_BASE_URL', '').strip()
            or os.getenv('RENDER_EXTERNAL_URL', '').strip()
            or self.db.get('public_base_url', '')
        )
        return raw.rstrip('/')

    def _schedule_profile_save(self, user):
        uid = int(getattr(user, 'id', 0) or 0)
        if uid <= 0:
            return
        now_mono = time.monotonic()
        if now_mono - self._profile_save_last.get(uid, 0.0) < 30.0:
            return
        self._profile_save_last[uid] = now_mono
        if len(self._profile_save_last) > 10000:
            cutoff = now_mono - 3600.0
            self._profile_save_last = {
                key: stamp for key, stamp in self._profile_save_last.items() if stamp >= cutoff
            }
        at = now()

        async def _save():
            try:
                await asyncio.to_thread(self.db.save_user_profile, user, at)
            except Exception:
                UI_LOG.debug('Asynchronous callback profile update failed', exc_info=True)

        task = asyncio.create_task(_save())
        self._profile_save_tasks.add(task)
        task.add_done_callback(self._profile_save_tasks.discard)

    async def terminal_command(self, m):
        uid = m.from_user.id
        await asyncio.to_thread(self.db.save_user_profile, m.from_user, now())
        return await self.terminal_panel(m, uid, owner_mode=(uid == self.admin), edit=False)

    async def terminal_panel(self, m, uid: int, *, owner_mode: bool = False, rotate: bool = False, symbol: str = '', tf: str = '', edit: bool = True):
        t_now = now()
        allowed, role = await asyncio.to_thread(self.db.can_access_terminal, uid, self.admin, t_now)
        if not allowed:
            if role == 'frozen':
                return await self.panel(
                    m,
                    '❄️ Ваша подписка сейчас поставлена на паузу (заморожена).\n\n'
                    'Нажмите «☀️ Разморозить», чтобы мгновенно вернуть доступ к закрытому чату и веб-терминалу графиков.',
                    [[('☀️ Разморозить и войти', 'u:unfreeze')], [('‹ Мой доступ', 'u:access')], MENU_HOME],
                    edit=edit,
                )
            can_trial = hasattr(self.db, 'can_claim_terminal_trial') and await asyncio.to_thread(
                self.db.can_claim_terminal_trial, uid, self.admin, t_now
            )
            if can_trial:
                return await self.panel(
                    m,
                    '📈 <b>Приватный веб-терминал TradingGuru (@TradingGuru)</b>\n\n'
                    '• Акции и индексные фьючерсы РФ, 🌎 NASDAQ, Золото/Серебро и Крипта Live в одном окне без VPN\n'
                    '• Smart-индикаторы (EMA 20/50/200, VWAP, Зоны ликвидности) + личный Демо-счёт до 500 млн ₽\n\n'
                    '🎁 <b>Вам доступен бесплатный Тест-драйв терминала на 24 часа!</b>\n'
                    '<i>В тест-драйве открыты все живые графики и Демо-торговля (разметка и сетапы Автора откроются после подписки).</i>',
                    [
                        [('🎁 Активировать тест-драйв 24ч (бесплатно)', 'u:terminal_trial')],
                        [('📋 Варианты полного доступа', 'u:plans')],
                        MENU_HOME,
                    ],
                    edit=edit,
                    html=True,
                )
            return await self.panel(
                m,
                '🔒 Приватный веб-терминал (акции и фьючерсы МосБиржи, NASDAQ + Крипта Live) доступен действующим участникам закрытого клуба.\n\n'
                'Оформите или продлите подписку — и персональный доступ (включая сетапы Автора) откроется автоматически:',
                [[('📋 Варианты доступа', 'u:plans')], MENU_HOME],
                edit=edit,
            )

        tok = await asyncio.to_thread(self.db.get_or_create_terminal_token, uid, t_now, rotate=rotate)
        dev_cnt = await asyncio.to_thread(self.db.count_terminal_devices, uid)
        base = self.terminal_base_url()
        q_parts = []
        if symbol:
            q_parts.append(f'symbol={symbol}')
        if tf:
            q_parts.append(f'tf={tf}')
        qs = ('?' + '&'.join(q_parts)) if q_parts else ''
        full_url = f'{base}/terminal{qs}' if base else ''

        is_trial = role == 'trial'
        trial_info = (await asyncio.to_thread(self.db.get_terminal_trial, uid, t_now)) if (is_trial and hasattr(self.db, 'get_terminal_trial')) else None
        kb_rows: list[list[InlineKeyboardButton]] = []
        if full_url.startswith('https://'):
            lbl = '👑 Открыть в Telegram (вход по ключу)' if owner_mode else '📱 Открыть терминал в Telegram (вход по ключу)'
            kb_rows.append([InlineKeyboardButton(text=lbl, web_app=WebAppInfo(url=full_url))])
        if full_url.startswith(('https://', 'http://')):
            kb_rows.append([InlineKeyboardButton(text='🖥 Открыть сайт терминала (ПК / телефон)', url=full_url)])
        if is_trial:
            kb_rows.append([InlineKeyboardButton(text='🔥 Полный доступ + Сетапы Автора', callback_data='u:plans')])
        rot_cb = 'a:terminal_rotate' if owner_mode else 'u:terminal_rotate'
        owner_hidden = self.db.is_owner_account_hidden()
        trades_btn_lbl = (
            '💼 Сделки Клуба'
            if (owner_mode or (not owner_hidden and not is_trial)) else
            '🎮 Мой Демо-счёт'
        )
        alert_row = [InlineKeyboardButton(text='🔔 Мои будильники', callback_data='u:terminal_alerts')]
        if trading_enabled():
            alert_row.append(InlineKeyboardButton(text=trades_btn_lbl, callback_data='u:terminal_trades'))
        kb_rows.append(alert_row)
        if owner_mode:
            vis_lbl = '👁 Счёт скрыт от клуба — Включить показ' if owner_hidden else '🙈 Скрыть мой счёт 20 млн ₽ от всех'
            kb_rows.append([InlineKeyboardButton(text=vis_lbl, callback_data='a:toggle_owner_acc')])
            tour_on = self.db.is_demo_tournament_enabled() if hasattr(self.db, 'is_demo_tournament_enabled') else False
            tour_lbl = '🏆 Турнир Демо-счетов: ВКЛЮЧЁН (выключить)' if tour_on else '🏆 Турнир Демо-счетов: ВЫКЛ (включить)'
            kb_rows.append([InlineKeyboardButton(text=tour_lbl, callback_data='a:toggle_demo_tour')])
            setup_radar_on = str(self.db.get('terminal_setup_radar_enabled', '0') or '0').strip().lower() in {'1', 'true', 'yes', 'on'}
            radar_lbl = '🛰 Telegram-радар: ВКЛ (выключить)' if setup_radar_on else '🛰 Telegram-радар: ВЫКЛ (включить)'
            kb_rows.append([InlineKeyboardButton(text=radar_lbl, callback_data='a:toggle_setup_radar')])
            ti_tok = self.db.get_tinkoff_token() or os.getenv('TINKOFF_TOKEN', '').strip() or os.getenv('TINVEST_TOKEN', '').strip()
            ti_btn_lbl = '🟡 API Т-Инвестиций: Live вкл.' if ti_tok else '🔑 Подключить токен Т-Инвестиций (Live)'
            kb_rows.append([InlineKeyboardButton(text=ti_btn_lbl, callback_data='a:tinvest_panel')])
            kb_rows.append([InlineKeyboardButton(text='📅 Итоги недели (PNG-отчёт + дожим)', callback_data='a:weekly_report')])
        kb_rows.append([InlineKeyboardButton(text=f'🔄 Перевыпустить ключ (сброс устройств: {dev_cnt}/3)', callback_data=rot_cb)])
        if owner_mode:
            kb_rows.append([InlineKeyboardButton(text='‹ Управление', callback_data='a:home')])
        else:
            kb_rows.append([
                InlineKeyboardButton(text='‹ Мой доступ', callback_data='u:access'),
                InlineKeyboardButton(text='⌂ Главное меню', callback_data='u:home'),
            ])

        rotated_note = '\n✅ <b>Старый ключ отозван, все привязанные устройства (0/3) сброшены!</b>\n' if rotate else ''
        link_block = (
            f'\n🔑 <b>Ваш личный ключ входа (нажмите, чтобы скопировать):</b>\n<code>{escape(tok)}</code>\n'
            f'📱 <b>Привязано устройств:</b> <b>{dev_cnt} из 3</b>\n'
            f'\n🌐 <b>Адрес сайта:</b> <code>{escape(full_url)}</code>\n'
            '<i>Готовых ссылок без пароля нет: при открытии сайта нужно вставить ваш ключ выше. Максимум 3 устройства на 1 ключ (сброс — кнопкой «Перевыпустить ключ»).</i>'
            if full_url else
            f'\n🔑 <b>Ваш личный ключ входа:</b>\n<code>{escape(tok)}</code>\n'
            f'📱 <b>Привязано устройств:</b> <b>{dev_cnt} из 3</b>\n'
            '\n⚠️ <i>Публичный HTTPS-домен ещё не задан в RENDER_EXTERNAL_URL / PUBLIC_BASE_URL.</i>'
        )
        if owner_mode:
            setups = await asyncio.to_thread(self.db.list_terminal_setups, None, 40)
            ti_tok = self.db.get_tinkoff_token() or os.getenv('TINKOFF_TOKEN', '').strip() or os.getenv('TINVEST_TOKEN', '').strip()
            feed_line = (
                '🟡 <b>Котировки РФ:</b> Т-Инвестиции Real-Time (0 сек задержки + торги выходного дня)'
                if ti_tok else
                '⚪ <b>Котировки РФ:</b> бесплатный MOEX ISS (задержка 15 мин · подключите токен Т-Инвестиций ниже для Live)'
            )
            radar_line = (
                '🛰 <b>Telegram-радар:</b> ВКЛ · акции 1–3 эшелона + фьючерсы · 15м · сила ≥88% · объём ≥2×'
                if setup_radar_on else
                '🛰 <b>Telegram-радар:</b> ВЫКЛ · акции 1–3 эшелона + фьючерсы · порог 88% / 2×'
            )
            text = (
                f'<b>👑 ТЕРМИНАЛ КЛУБА · РЕЖИМ АВТОРА</b>\n{rotated_note}\n'
                f'💼 <b>Ваш счёт по ключу Автора:</b> <b>20 000 000 ₽</b> (свободный выбор суммы входа в сделку)\n'
                f'Опубликовано авторских сетапов: <b>{len(setups)}</b>\n'
                f'{feed_line}\n{radar_line}\n\n'
                '• Инструменты рисования: трендовые, лучи, уровни, зоны покупателя/продавца, каналы, Фибоначчи, Long/Short R:R\n'
                '• Нажмите <b>«📢 Опубликовать для клуба»</b> прямо на графике, чтобы ваша разметка появилась у всех активных подписчиков!'
                f'{link_block}'
            )
        elif is_trial:
            sec_left = int((trial_info or {}).get('seconds_left') or 0)
            h_left, m_left = sec_left // 3600, (sec_left % 3600) // 60
            text = (
                f'<b>🎁 ТЕСТ-ДРАЙВ ТЕРМИНАЛА · 24 ЧАСА</b>\n{rotated_note}\n'
                f'⏳ <b>Осталось времени:</b> <b>{h_left} ч. {m_left:02d} мин.</b>\n\n'
                '• 🟢 <b>Открыто:</b> МосБиржа, Индексные Фьючерсы РФ, 🌎 NASDAQ, Золото/Серебро, Крипта, Smart-индикаторы и личный Демо-счёт с плечами Т-Инвестиций\n'
                '• 🔒 <b>По подписке клуба:</b> слой <b>«👑 Разметка и сетапы Автора»</b> + закрытый канал'
                f'{link_block}'
            )
        else:
            extra_club_line = (
                '• Слой <b>«👑 Разметка автора»</b> с актуальными идеями и уровнями клуба'
                if owner_hidden else
                '• Слой <b>«👑 Разметка автора»</b> и просмотр реального дневника Автора (счёт 20 млн ₽)'
            )
            text = (
                f'<b>📈 ПРИВАТНЫЙ ТЕРМИНАЛ ГРАФИКОВ</b>\n{rotated_note}\n'
                '• Акции и индексные фьючерсы РФ, 🌎 NASDAQ, Металлы + живая Крипта в одном окне без VPN\n'
                '• 🎮 <b>Личный Демо-счёт по вашему ключу:</b> от <b>10 000 ₽</b> до <b>500 000 000 ₽</b> с реальными плечами Т-Инвестиций\n'
                f'{extra_club_line}'
                f'{link_block}'
            )
        return await self.panel(m, text, markup=InlineKeyboardMarkup(inline_keyboard=kb_rows), edit=edit, html=True)

    @staticmethod
    def _format_setup_schedule_block(
        publish_mode: str = 'now',
        trigger_price: float = 0.0,
        trigger_side: str = '',
        ref_price: float = 0.0,
    ) -> str:
        mode = 'scheduled' if str(publish_mode or '').strip().lower() == 'scheduled' else 'now'
        trig_p = float(trigger_price or 0.0)
        ref_p = float(ref_price or 0.0)
        side = str(trigger_side or '').strip().lower()
        if side not in {'above', 'below'} and trig_p > 0 and ref_p > 0:
            if trig_p > ref_p * 1.0005:
                side = 'above'
            elif trig_p < ref_p * 0.9995:
                side = 'below'
        if mode == 'scheduled':
            if trig_p > 0 and ref_p > 0 and side == 'above':
                diff_pct = ((trig_p - ref_p) / ref_p) * 100.0
                return (
                    f'\n⏳ <b>ЗАПЛАНИРОВАННЫЙ ПРОГНОЗ (ожидание подхода цены)</b>\n'
                    f'📈 Вход/активация обозначены <b>ВЫШЕ</b> текущей цены '
                    f'(сейчас <b>{ref_p:.6g}</b> → ждём подход к <b>{trig_p:.6g}</b>, +{diff_pct:.2f}%). '
                    f'Сценарий вступает в силу, когда цена дойдёт до уровня!'
                )
            if trig_p > 0 and ref_p > 0 and side == 'below':
                diff_pct = abs(((trig_p - ref_p) / ref_p) * 100.0)
                return (
                    f'\n⏳ <b>ЗАПЛАНИРОВАННЫЙ ПРОГНОЗ (ожидание отката цены)</b>\n'
                    f'📉 Вход/активация обозначены <b>НИЖЕ</b> текущей цены '
                    f'(сейчас <b>{ref_p:.6g}</b> → ждём подход к <b>{trig_p:.6g}</b>, −{diff_pct:.2f}%). '
                    f'Сценарий вступает в силу, когда цена дойдёт до уровня!'
                )
            if trig_p > 0:
                return (
                    f'\n⏳ <b>ЗАПЛАНИРОВАННЫЙ ПРОГНОЗ</b>\n'
                    f'🎯 Ожидаем приход цены к уровню <b>{trig_p:.6g}</b> — сценарий активируется по достижении отметки.'
                )
            return (
                '\n⏳ <b>ЗАПЛАНИРОВАННЫЙ ПРОГНОЗ</b>\n'
                '🎯 Отложенный сценарий: ждём, пока цена дойдёт до обозначенной на графике зоны.'
            )
        return '\n⚡ <b>Режим идеи:</b> актуально сейчас по текущему рынку'

    async def notify_club_about_setup(
        self,
        _setup_id: int,
        symbol: str,
        tf: str,
        title: str,
        note: str,
        *,
        publish_mode: str = 'now',
        trigger_price: float = 0.0,
        trigger_side: str = '',
        ref_price: float = 0.0,
    ):
        t_now = now()
        active_rows = await asyncio.to_thread(
            self.db.all,
            '''SELECT uid FROM memberships
            WHERE uid<>? AND until>?
            AND NOT EXISTS (SELECT 1 FROM membership_freezes mf WHERE mf.uid=memberships.uid)''',
            self.admin, t_now,
        )
        wl_rows = await asyncio.to_thread(self.db.list_whitelist)
        recipients = sorted(
            {int(r['uid']) for r in active_rows}
            | {int(r['uid']) for r in wl_rows if int(r['uid']) != self.admin}
        )
        ticker = symbol.partition(':')[2] or symbol
        sched_block = self._format_setup_schedule_block(publish_mode, trigger_price, trigger_side, ref_price)
        hdr_prefix = '⏳ <b>Запланированный прогноз' if str(publish_mode or '').lower() == 'scheduled' else '👑 <b>Новый разбор на графике'
        note_part = f'\n\n{escape(note[:400])}' if note else ''
        msg_html = (
            f'{hdr_prefix} · {escape(ticker)} ({escape(tf)})</b>\n\n'
            f'📌 <b>{escape(title)}</b>{sched_block}{note_part}'
        )
        cb = f'u:terminal_sym:{symbol},{tf}'[:64]
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text='📈 Открыть разбор на графике', callback_data=cb),
        ]])
        for uid in recipients:
            try:
                await self.bot.send_message(uid, msg_html, parse_mode='HTML', reply_markup=kb)
            except TelegramRetryAfter as exc:
                await asyncio.sleep(min(exc.retry_after, 5))
                with suppress(TelegramAPIError):
                    await self.bot.send_message(uid, msg_html, parse_mode='HTML', reply_markup=kb)
            except TelegramAPIError:
                continue
            await asyncio.sleep(0.04)

    @staticmethod
    def _fmt_rub_signed(val: float) -> str:
        v = round(float(val or 0))
        sign = '+' if v > 0 else ('−' if v < 0 else '')
        grouped = f'{abs(v):,}'.replace(',', ' ')
        return f'{sign}{grouped} ₽'

    async def _club_recipients(self, include_admin: bool = True) -> list[int]:
        t_now = now()
        active_rows = await asyncio.to_thread(
            self.db.all,
            '''SELECT uid FROM memberships
            WHERE uid<>? AND until>?
            AND NOT EXISTS (SELECT 1 FROM membership_freezes mf WHERE mf.uid=memberships.uid)''',
            self.admin, t_now,
        )
        wl_rows = await asyncio.to_thread(self.db.list_whitelist)
        uids = {int(r['uid']) for r in active_rows} | {int(r['uid']) for r in wl_rows}
        if include_admin and self.admin:
            uids.add(int(self.admin))
        elif not include_admin:
            uids.discard(int(self.admin))
        return sorted(uids)

    async def notify_price_alert(self, alert: dict):
        uid = int(alert.get('uid') or 0)
        if not uid:
            return
        allowed, _ = await asyncio.to_thread(self.db.can_access_terminal, uid, self.admin, now())
        if not allowed:
            return
        sym = str(alert.get('symbol') or '')
        tf = str(alert.get('timeframe') or '1H')
        ticker = sym.partition(':')[2] or sym
        cond = alert.get('condition') or 'cross'
        tp = float(alert.get('target_price') or 0)
        zb = float(alert.get('zone_bot') or 0)
        zt = float(alert.get('zone_top') or 0)
        cur_p = float(alert.get('current_price') or tp)
        if cond == 'zone' and zt > 0:
            cond_txt = f'Вход в зону A+ [{zb:.4g} – {zt:.4g}]'
        elif cond == 'above':
            cond_txt = f'Цена ≥ {tp:.6g}'
        elif cond == 'below':
            cond_txt = f'Цена ≤ {tp:.6g}'
        else:
            cond_txt = f'Пересечение уровня {tp:.6g}'
        note = (alert.get('note') or '').strip()
        note_line = f'\n💬 <i>{escape(note)}</i>' if note else ''
        msg_html = (
            f'🔔 <b>Сработал будильник · {escape(ticker)} ({escape(tf)})</b>\n\n'
            f'🎯 Условие: <b>{escape(cond_txt)}</b>\n'
            f'💹 Текущая цена: <b>{cur_p:.6g}</b>{note_line}'
        )
        cb = f'u:terminal_sym:{sym},{tf}'[:64]
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=f'📈 Открыть {ticker} ({tf})', callback_data=cb),
        ]])
        with suppress(TelegramAPIError):
            await self.bot.send_message(uid, msg_html, parse_mode='HTML', reply_markup=kb)

    async def notify_demo_trade_event(self, trade: dict):
        """Send personal Telegram signal to subscriber when their own Demo trade opens/fills/closes."""
        if not trading_enabled():
            return
        uid = int(trade.get('author_id') or 0)
        if not uid or not int(trade.get('is_demo') or 0):
            return
        allowed, _ = await asyncio.to_thread(self.db.can_access_terminal, uid, self.admin, now())
        if not allowed:
            return
        sym = str(trade.get('symbol') or '')
        tf = str(trade.get('timeframe') or '1H')
        ticker = sym.partition(':')[2] or sym
        side = trade.get('direction') or 'LONG'
        side_lbl = '🟢 ЛОНГ' if side == 'LONG' else '🔴 ШОРТ'
        ev = str(trade.get('event') or trade.get('status') or '').lower()
        ep = float(trade.get('entry_price') or 0)
        tp = float(trade.get('tp_price') or 0)
        sl = float(trade.get('sl_price') or 0)
        dep_txt = self._fmt_rub_signed(float(trade.get('deposit_rub') or 100_000)).lstrip('+')
        if ev in {'created', 'pending'}:
            hdr = '⏳ <b>Демо-счёт: выставлена лимитная заявка</b>'
            tp_part = f' · TP: <b>{tp:.6g}</b>' if tp > 0 else ' · без TP'
            sl_part = f' · SL: <b>{sl:.6g}</b>' if sl > 0 else ' · без SL'
            body_txt = f'{side_lbl} · {dep_txt}\n📍 Вход: <b>{ep:.6g}</b>{tp_part}{sl_part}'
        elif ev in {'entered', 'active'}:
            hdr = (
                '⚡ <b>Демо-счёт: исполнена лимитная заявка!</b>'
                if trade.get('limit_filled') else
                '🚀 <b>Демо-счёт: открыта сделка!</b>'
            )
            body_txt = f'{side_lbl} · {dep_txt}\n📍 Вход: <b>{ep:.6g}</b>' + (f' · TP: <b>{tp:.6g}</b>' if tp > 0 else ' · без TP') + (f' · SL: <b>{sl:.6g}</b>' if sl > 0 else ' · без SL')
        elif ev in {'tp1', 'tp1_hit', 'tp2', 'tp2_hit', 'partial'}:
            part_rub = float(trade.get('part_pnl_rub') or trade.get('realized_part_rub') or 0)
            hdr = '🎯 <b>Демо-счёт: частичная фиксация прибыли!</b>'
            body_txt = f'{side_lbl} · Зафиксировано: <b>{self._fmt_rub_signed(part_rub)}</b> · Стоп в БУ'
        else:
            cp = float(trade.get('close_price') or ep)
            pnl_rub = float(trade.get('pnl_rub') or 0)
            pnl_pct = float(trade.get('pnl_pct') or 0)
            pct_str = f'{"+" if pnl_pct > 0 else ""}{pnl_pct:.2f}%'
            hdr = '✅ <b>Демо-счёт: сделка закрыта по тейку!</b>' if ev in {'tp', 'tp_hit'} else (
                '🛡 <b>Демо-счёт: сработал стоп-лосс</b>' if ev in {'sl', 'sl_hit'} else '🏁 <b>Демо-счёт: сделка закрыта</b>'
            )
            body_txt = f'{side_lbl} · {dep_txt}\n📍 Вход: <b>{ep:.6g}</b> → Выход: <b>{cp:.6g}</b>\n💰 Итог: <b>{self._fmt_rub_signed(pnl_rub)} ({pct_str})</b>'
        msg_html = f'{hdr} · <b>{escape(ticker)} ({escape(tf)})</b>\n\n{body_txt}'
        cb = f'u:terminal_sym:{sym},{tf}'[:64]
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=f'📈 Открыть {ticker} в терминале', callback_data=cb),
        ]])
        with suppress(TelegramAPIError):
            await self.bot.send_message(uid, msg_html, parse_mode='HTML', reply_markup=kb)

    async def notify_trade_event(self, trade: dict, event_override: str = '', changes: dict | None = None):
        if not trading_enabled():
            return
        if int(trade.get('is_demo') or 0):
            await self.notify_demo_trade_event(dict(trade, event=event_override or trade.get('event') or trade.get('status') or ''))
            return
        if not author_desk_enabled() or self.db.is_owner_account_hidden():
            return
        sym = str(trade.get('symbol') or '')
        tf = str(trade.get('timeframe') or '1H')
        ticker = sym.partition(':')[2] or sym
        side = trade.get('direction') or 'LONG'
        side_lbl = '🟢 ЛОНГ' if side == 'LONG' else '🔴 ШОРТ'
        ev_raw = (event_override or trade.get('event') or trade.get('status') or '').strip().lower()
        ev_alias = {
            'tp_hit': 'tp',
            'sl_hit': 'sl',
            'tp1_hit': 'tp1',
            'tp2_hit': 'tp2',
            'modify': 'modified',
            'filled': 'entered',
            'active': 'entered',
            'pending': 'created',
        }
        ev = ev_alias.get(ev_raw, ev_raw)
        ep = float(trade.get('entry_price') or 0)
        tp = float(trade.get('tp_price') or 0)
        sl = float(trade.get('sl_price') or 0)
        dep_val = float(trade.get('deposit_rub') or 5_000_000)
        dep_txt = self._fmt_rub_signed(dep_val).lstrip('+')

        lev = max(1.0, float(trade.get('leverage') or 1.0))
        lev_badge = f' · ⚡ <b>{lev:g}x</b>' if lev > 1.01 else ''

        if ev in {'created', 'entered'}:
            is_act = ev == 'entered' or trade.get('status') == 'active'
            is_limit_fill = bool(is_act and trade.get('limit_filled'))
            hdr = (
                '⚡ <b>СИГНАЛ КЛУБА: ИСПОЛНЕНА ЛИМИТНАЯ ЗАЯВКА АВТОРА</b>'
                if is_limit_fill else (
                    '🚀 <b>СИГНАЛ КЛУБА: ОТКРЫТА СДЕЛКА АВТОРА</b>'
                    if is_act else
                    '⏳ <b>СИГНАЛ КЛУБА: ВЫСТАВЛЕНА ЛИМИТНАЯ СДЕЛКА АВТОРА</b>'
                )
            )
            enr = self.db.summarize_terminal_trades([trade])['trades'][0]
            tp_rub = enr['tp_profit_rub']
            tp1 = float(trade.get('tp1_price') or 0)
            tp2 = float(trade.get('tp2_price') or 0)
            tp1_line = f'\n🎯 TP1: <b>{tp1:.6g}</b> ({self._fmt_rub_signed(enr["tp1_profit_rub"])})' if tp1 > 0 else ''
            tp2_line = f'\n🎯 TP2 (30%): <b>{tp2:.6g}</b>' if tp2 > 0 else ''
            tp_lbl = ('TP3 (финал)' if tp2 > 0 else ('TP2 (финал)' if tp1 > 0 else 'Тейк'))
            tp_line = f'\n🎯 {tp_lbl}: <b>{tp:.6g}</b> (итого {self._fmt_rub_signed(tp_rub)})' if tp > 0 else ('' if tp1 > 0 else '\n🎯 Тейк: <i>без ТП (ручное сопровождение)</i>')
            sl_line = f'\n🛡 Стоп: <b>{sl:.6g}</b>' if sl > 0 else '\n🛡 Стоп: <i>без авто-стопа</i>'
            tr_pct = float(trade.get('trail_pct') or 0)
            tr_line = f'\n🔥 Авто-трейлинг стопа: <b>{tr_pct:g}%</b>' if tr_pct > 0 else ''
            wait_line = (
                '\n📌 <i>Сработала ранее выставленная отложенная заявка по достижении цены входа.</i>'
                if is_limit_fill else (
                    '\n⏳ <i>Заявка в ожидании: сделка войдёт в рынок автоматически, когда цена дойдёт до уровня входа.</i>'
                    if not is_act else ''
                )
            )
            acc_share_pct = round((dep_val / 20_000_000.0) * 100.0, 1)
            msg_html = (
                f'{hdr} · <b>{escape(ticker)} ({escape(tf)})</b>\n\n'
                f'{side_lbl}{lev_badge} · Объём портфеля: <b>{dep_txt}</b> ({acc_share_pct:g}% от 20 млн ₽)\n'
                f'📍 Вход: <b>{ep:.6g}</b>{tp1_line}{tp2_line}{tp_line}{sl_line}{tr_line}{wait_line}'
            )
        elif ev in {'tp1', 'tp2', 'partial'}:
            part_p = float(trade.get('part_price') or trade.get('tp2_price') or trade.get('tp1_price') or ep)
            part_rub = float(trade.get('part_pnl_rub') or trade.get('realized_part_rub') or 0)
            if ev == 'tp2':
                hdr = '🎯 <b>TP2 ВЗЯТ · СНЯЛИ ЕЩЁ 30%, СТОП ПОДТЯНУТ К TP1!</b>'
                cut_lbl = 'Фиксация TP2 (30%)'
                rem_line = f'🛡 Стоп остатка (20%) подтянут в профит на TP1: <b>{float(trade.get("tp1_price") or ep):.6g}</b>'
            elif ev == 'tp1':
                hdr = '🎯 <b>TP1 ВЗЯТ · ЧАСТИЧНАЯ ФИКСАЦИЯ И СТОП В БУ!</b>'
                cut_lbl = 'Фиксация TP1'
                rem_line = f'🛡 Стоп остатка переведён в безубыток: <b>{ep:.6g}</b>'
            else:
                hdr = '✂️ <b>ЗАФИКСИРОВАНО 50% ПО РЫНКУ · СТОП В БУ!</b>'
                cut_lbl = 'Фиксация 50%'
                rem_line = f'🛡 Стоп остатка переведён в безубыток: <b>{ep:.6g}</b>'
            msg_html = (
                f'{hdr} · <b>{escape(ticker)} ({escape(tf)})</b>\n\n'
                f'{side_lbl}{lev_badge} · Депозит входа: <b>{dep_txt}</b>\n'
                f'📍 Вход: <b>{ep:.6g}</b> → {cut_lbl}: <b>{part_p:.6g}</b>\n'
                f'💰 Уже в кармане: <b>{self._fmt_rub_signed(part_rub)}</b>\n'
                f'{rem_line}'
            )
        elif ev == 'modified':
            sl_lock = float(trade.get('sl_locked_rub') or 0)
            tp1 = float(trade.get('tp1_price') or 0)
            tp2 = float(trade.get('tp2_price') or 0)
            diff_Map = changes or trade.get('level_changes') or {}
            diff_lines: list[str] = []
            lbl_names = {
                'sl_price': '🛡 Стоп-лосс передвинут',
                'tp_price': '🎯 Тейк-профит передвинут',
                'tp1_price': '🎯 TP1 передвинут',
                'tp2_price': '🎯 TP2 передвинут',
                'entry_price': '📍 Уровень входа передвинут',
            }
            for f_key in ('sl_price', 'tp_price', 'tp1_price', 'tp2_price', 'entry_price'):
                if f_key in diff_Map and isinstance(diff_Map[f_key], (list, tuple)) and len(diff_Map[f_key]) == 2:
                    old_v, new_v = float(diff_Map[f_key][0] or 0), float(diff_Map[f_key][1] or 0)
                    if abs(old_v - new_v) > 1e-9:
                        old_s = f'{old_v:.6g}' if old_v > 0 else '—'
                        new_s = f'{new_v:.6g}' if new_v > 0 else 'снят'
                        extra_be = ' (в БУ)' if (f_key == 'sl_price' and new_v > 0 and abs(new_v - ep) / max(ep, 1e-9) <= 0.0005) else ''
                        diff_lines.append(f'• {lbl_names[f_key]}: <b>{old_s} → {new_s}</b>{extra_be}')
            if sl > 0 and sl_lock > 0:
                hdr = '🔥 <b>СТОП ПОДТЯНУТ В ПЛЮС (ТРЕЙЛИНГ НА ГРАФИКЕ)</b>'
                lock_line = f'\n🔒 Гарантированный плюс по стопу: <b>{self._fmt_rub_signed(sl_lock)}</b>'
            elif sl > 0 and abs(sl - ep) / max(ep, 1e-9) <= 0.0005:
                hdr = '🛡 <b>СТОП ПЕРЕВЕДЁН В БЕЗУБЫТОК (БУ)</b>'
                lock_line = '\n🛡 Риск по сделке обнулён (стоп на цене входа)'
            elif 'tp_price' in diff_Map or 'tp1_price' in diff_Map:
                hdr = '🎯 <b>ПЕРЕДВИНУТ ТЕЙК / СТОП ПО СДЕЛКЕ АВТОРА</b>'
                lock_line = ''
            else:
                hdr = '🔄 <b>ОБНОВЛЕНЫ УРОВНИ СДЕЛКИ АВТОРА</b>'
                lock_line = ''
            diff_block = ('\n' + '\n'.join(diff_lines) + '\n') if diff_lines else ''
            tp1_s = f' · TP1: <b>{tp1:.6g}</b>' if (tp1 > 0 and not int(trade.get('tp1_hit') or 0)) else ''
            tp2_s = f' · TP2: <b>{tp2:.6g}</b>' if (tp2 > 0 and not int(trade.get('tp2_hit') or 0)) else ''
            tp_s = f' · TP: <b>{tp:.6g}</b>' if tp > 0 else ''
            sl_s = f'🛡 Актуальный стоп: <b>{sl:.6g}</b>' if sl > 0 else '🛡 Стоп: —'
            msg_html = (
                f'{hdr} · <b>{escape(ticker)} ({escape(tf)})</b>\n\n'
                f'{side_lbl}{lev_badge} · Объём: <b>{dep_txt}</b>{diff_block}\n'
                f'📍 Вход: <b>{ep:.6g}</b>{tp1_s}{tp2_s}{tp_s}\n'
                f'{sl_s}{lock_line}'
            )
        elif ev == 'near_entry':
            cur_p_near = float(trade.get('current_price') or ep)
            dist_pct = float(trade.get('near_dist_pct') or (abs(cur_p_near - ep) / max(ep, 1e-9) * 100.0))
            msg_html = (
                f'🔔 <b>ПРИГОТОВЬТЕСЬ: ЦЕНА У ЛИМИТНОГО УРОВНЯ АВТОРА!</b>\n'
                f'📊 Инструмент: <b>{escape(ticker)} ({escape(tf)})</b>\n\n'
                f'{side_lbl}{lev_badge} · Сумма входа Автора: <b>{dep_txt}</b>\n'
                f'📍 Лимитный уровень: <b>{ep:.6g}</b> · Сейчас цена: <b>{cur_p_near:.6g}</b> (осталось <b>{dist_pct:.2f}%</b>)\n'
                f'💡 Проверьте заявку в терминале или у брокера перед касанием уровня!'
            )
        else:
            cp = float(trade.get('close_price') or ep)
            enr = self.db.summarize_terminal_trades([trade])['trades'][0]
            pnl_rub = float(trade.get('pnl_rub') or 0)
            net_rub = float(enr.get('net_live_pnl_rub') or pnl_rub)
            fees_rub = float(enr.get('fees_rub') or 0)
            pnl_pct = float(trade.get('pnl_pct') or 0)
            pct_str = f'{"+" if pnl_pct > 0 else ""}{pnl_pct:.2f}%'
            if ev == 'be_after_tp1':
                hdr = '🛡 <b>СДЕЛКА ЗАКРЫТА В БУ ПОСЛЕ TP1 — ИТОГ В ПЛЮСЕ!</b>'
                stat_note = ''
            elif ev == 'tp':
                hdr = '✅ <b>СИГНАЛ КЛУБА: ТЕЙК-ПРОФИТ ВЗЯТ!</b>'
                stat_note = ''
            elif ev == 'sl':
                hdr = '🛡 <b>СИГНАЛ КЛУБА: СДЕЛКА ЗАКРЫТА ПО СТОП-ЛОССУ</b>'
                stat_note = ''
            else:
                hdr = '🏁 <b>СИГНАЛ КЛУБА: СДЕЛКА АВТОРА ДОСРОЧНО ЗАКРЫТА ПО РЫНКУ</b>'
                stat_note = '\n📊 <i>Результат зафиксирован и учтён в статистике портфеля Автора.</i>'
            net_line = f'\n💎 Чистыми (с комиссией {self._fmt_rub_signed(-fees_rub)}): <b>{self._fmt_rub_signed(net_rub)}</b>' if fees_rub > 0 else ''
            loss_diag = str(trade.get('loss_reason') or enr.get('loss_reason') or '').strip()
            diag_line = f'\n\n🧠 <b>Авто-разбор сделки:</b>\n<i>{escape(loss_diag)}</i>' if (net_rub < 0 and loss_diag) else ''
            msg_html = (
                f'{hdr} · <b>{escape(ticker)} ({escape(tf)})</b>\n\n'
                f'{side_lbl}{lev_badge} · Депозит входа: <b>{dep_txt}</b>\n'
                f'📍 Вход: <b>{ep:.6g}</b> → Выход: <b>{cp:.6g}</b>\n'
                f'💰 Результат: <b>{self._fmt_rub_signed(pnl_rub)} ({pct_str})</b>{net_line}{stat_note}{diag_line}'
            )

        notify_all = bool(int(trade.get('notify_club') if trade.get('notify_club') is not None else 1))

        # 1. Broadcast trade open / close / TP-SL move to all enabled PAID CLUB CHANNELS FIRST (zero queue delay!)
        if notify_all and hasattr(self.db, 'list_club_channels'):
            all_chs = await asyncio.to_thread(
                lambda: self.db.list_club_channels(
                    only_enabled=True, default_channel=self.channel, default_title=self.setting_text('resource_label')
                )
            )
            ch_targets = [int(c['chat_id']) for c in all_chs if int(c.get('chat_id') or 0) != 0]
            if ch_targets:
                ch_kb = None
                uname = await self.bot_username()
                if uname:
                    safe_slug = re.sub(r'[^A-Za-z0-9_-]', '_', f'{sym}__{tf}')[:54]
                    ch_kb = InlineKeyboardMarkup(inline_keyboard=[[
                        InlineKeyboardButton(text=f'📈 Открыть живой график {ticker}', url=f'https://t.me/{uname}?start=term_{safe_slug}'),
                    ]])
                for cid in ch_targets:
                    try:
                        await self.bot.send_message(cid, msg_html, parse_mode='HTML', reply_markup=ch_kb)
                    except TelegramRetryAfter as exc:
                        await asyncio.sleep(min(exc.retry_after, 5))
                        with suppress(TelegramAPIError):
                            await self.bot.send_message(cid, msg_html, parse_mode='HTML', reply_markup=ch_kb)
                    except TelegramAPIError:
                        continue

        # 2. Send personal bot push notifications to active club subscribers & Author
        recipients = await self._club_recipients(include_admin=True) if notify_all else ([int(self.admin)] if self.admin else [])
        cb = f'u:terminal_sym:{sym},{tf}'[:64]
        kb = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=f'📈 Открыть {ticker} в терминале', callback_data=cb),
        ]])
        for r_uid in recipients:
            try:
                await self.bot.send_message(r_uid, msg_html, parse_mode='HTML', reply_markup=kb)
            except TelegramRetryAfter as exc:
                await asyncio.sleep(min(exc.retry_after, 5))
                with suppress(TelegramAPIError):
                    await self.bot.send_message(r_uid, msg_html, parse_mode='HTML', reply_markup=kb)
            except TelegramAPIError:
                continue
            await asyncio.sleep(0.04)

    async def terminal_alerts_panel(self, m, uid: int):
        allowed, _role = await asyncio.to_thread(self.db.can_access_terminal, uid, self.admin, now())
        if not allowed:
            return await self.terminal_panel(m, uid, owner_mode=(uid == self.admin))
        alerts = await asyncio.to_thread(self.db.list_user_terminal_alerts, uid, False)
        lines = ['🔔 <b>МОИ ЦЕНОВЫЕ БУДИЛЬНИКИ</b>\n']
        kb = []
        if not alerts:
            lines.append('У вас пока нет активных будильников.\n\n<i>Нажмите правой кнопкой мыши (или кнопку «🔔 Алерт») на любом графике в веб-терминале, чтобы поставить уведомление на цену, уровень POC или зону A+ SMC Pro!</i>')
        else:
            for a in alerts[:15]:
                sym = a['symbol']
                ticker = sym.partition(':')[2] or sym
                cond = a['condition']
                if cond == 'zone' and a['zone_top'] > 0:
                    c_str = f'Зона A+ [{a["zone_bot"]:.4g}–{a["zone_top"]:.4g}]'
                elif cond == 'above':
                    c_str = f'≥ {a["target_price"]:.6g}'
                elif cond == 'below':
                    c_str = f'≤ {a["target_price"]:.6g}'
                else:
                    c_str = f'✕ {a["target_price"]:.6g}'
                note_s = f' · <i>{escape(a["note"])}</i>' if a.get('note') else ''
                lines.append(f'• <b>{escape(ticker)}</b> ({escape(a["timeframe"])}): {escape(c_str)}{note_s}')
                kb.append([(f'🗑 Удалить {ticker} ({c_str})', f'u:del_alert:{a["id"]}')])
        kb.append([('‹ Назад к терминалу', 'u:terminal')])
        kb.append(MENU_HOME)
        return await self.panel(m, '\n'.join(lines), kb, html=True)

    async def terminal_trades_panel(self, m, uid: int):
        allowed, role = await asyncio.to_thread(self.db.can_access_terminal, uid, self.admin, now())
        if not allowed:
            return await self.live_results_showcase_panel(m, uid)
        if uid != self.admin and (role == 'trial' or self.db.is_owner_account_hidden()):
            demo_acc = await asyncio.to_thread(self.db.get_demo_account, uid)
            trades = await asyncio.to_thread(lambda: self.db.list_terminal_trades(None, demo_uid=uid))
            summary = self.db.summarize_terminal_trades(
                trades,
                starting_balance_rub=float(demo_acc['starting_balance_rub']),
                deposit_per_trade=float(demo_acc['default_order_rub']),
                is_demo=True,
            )
            lines = [
                '🎮 <b>ВАШ ЛИЧНЫЙ ДЕМО-СЧЁТ В ТЕРМИНАЛЕ</b>\n',
                f'💼 Текущий капитал: <b>{round(summary["current_balance_rub"]):,} ₽</b> (старт {round(summary["starting_balance_rub"]):,} ₽)'.replace(',', ' '),
                f'💎 Чистый результат: <b>{self._fmt_rub_signed(summary["net_realized_pnl_rub"])}</b>',
                f'📊 Винрейт чистыми: <b>{summary["winrate_pct"]:.1f}%</b> ({summary["wins"]}+ / {summary["losses"]}−) · PF чистыми: <b>{summary["profit_factor"]:.2f}</b>',
                f'🔥 В работе: <b>{summary["active_count"]}</b> · Лимитных: <b>{summary["pending_count"]}</b>\n',
            ]
            if not trades:
                lines.append('<i>На вашем Демо-счёте пока нет сделок. Откройте веб-терминал по вашему ключу, выберите баланс от 10 000 ₽ до 500 000 000 ₽ и открывайте сделки!</i>')
            else:
                for tr in summary['trades'][:10]:
                    ticker = tr['symbol'].partition(':')[2] or tr['symbol']
                    side_i = '🟢 ЛОНГ' if tr['direction'] == 'LONG' else '🔴 ШОРТ'
                    st = tr['status']
                    if st in {'tp', 'sl', 'closed'}:
                        net_pnl = float(tr.get('net_live_pnl_rub') if tr.get('net_live_pnl_rub') is not None else tr.get('pnl_rub') or 0)
                        net_pct = float(tr.get('net_live_pnl_pct') if tr.get('net_live_pnl_pct') is not None else tr.get('pnl_pct') or 0)
                        gross_pnl = float(tr.get('pnl_rub') or 0)
                        res_s = f'{self._fmt_rub_signed(net_pnl)} чистыми · {self._fmt_rub_signed(gross_pnl)} брутто ({net_pct:+.2f}%)'
                        badge = '✅' if net_pnl > 0 else '🛡'
                    elif st == 'active':
                        res_s = f'в рынке от {tr["entry_price"]:.6g}'
                        badge = '🔥'
                    else:
                        res_s = f'лимит {tr["entry_price"]:.6g}'
                        badge = '⏳'
                    lines.append(f'{badge} <b>{escape(ticker)}</b> {side_i}: {escape(res_s)}')
            kb = [[('‹ Назад к терминалу', 'u:terminal')], MENU_HOME]
            return await self.panel(m, '\n'.join(lines), kb, html=True)

        trades = await asyncio.to_thread(self.db.list_terminal_trades, None)
        summary = self.db.summarize_terminal_trades(trades)
        lines = [
            '💼 <b>ДНЕВНИК СДЕЛОК КЛУБА (5 000 000 ₽ / вход)</b>\n',
            f'💰 Грязная прибыль: <b>{self._fmt_rub_signed(summary["realized_pnl_rub"])}</b>',
            f'💎 Чистыми (после комиссий): <b>{self._fmt_rub_signed(summary["net_realized_pnl_rub"])}</b>',
            f'📊 Винрейт чистыми: <b>{summary["winrate_pct"]:.1f}%</b> ({summary["wins"]}+ / {summary["losses"]}−) · PF чистыми: <b>{summary["profit_factor"]:.2f}</b>',
            f'🟢 ЛОНГ чистыми: <b>{self._fmt_rub_signed(summary["net_long_pnl_rub"])}</b> · 🔴 ШОРТ чистыми: <b>{self._fmt_rub_signed(summary["net_short_pnl_rub"])}</b>',
            f'🔥 В работе: <b>{summary["active_count"]}</b> · Лимитных: <b>{summary["pending_count"]}</b>\n',
        ]
        if not trades:
            lines.append('<i>Пока нет опубликованных сделок. В веб-терминале все сделки в ЛОНГ и ШОРТ рассчитываются от входа 5 000 000 ₽.</i>')
        else:
            for tr in summary['trades'][:10]:
                ticker = tr['symbol'].partition(':')[2] or tr['symbol']
                side_i = '🟢 ЛОНГ' if tr['direction'] == 'LONG' else '🔴 ШОРТ'
                st = tr['status']
                if st in {'tp', 'sl', 'closed'}:
                    net_pnl = float(tr.get('net_live_pnl_rub') if tr.get('net_live_pnl_rub') is not None else tr.get('pnl_rub') or 0)
                    net_pct = float(tr.get('net_live_pnl_pct') if tr.get('net_live_pnl_pct') is not None else tr.get('pnl_pct') or 0)
                    gross_pnl = float(tr.get('pnl_rub') or 0)
                    res_s = f'{self._fmt_rub_signed(net_pnl)} чистыми · {self._fmt_rub_signed(gross_pnl)} брутто ({net_pct:+.2f}%)'
                    badge = '✅' if net_pnl > 0 else '🛡'
                elif st == 'active':
                    be_tag = ' · БУ' if int(tr.get('be_moved') or 0) else ''
                    res_s = f'в рынке от {tr["entry_price"]:.6g}{be_tag}'
                    badge = '🔥'
                else:
                    res_s = f'лимит {tr["entry_price"]:.6g}'
                    badge = '⏳'
                lines.append(f'{badge} <b>{escape(ticker)}</b> {side_i}: {escape(res_s)}')
        kb = [[('‹ Назад к терминалу', 'u:terminal')], MENU_HOME]
        return await self.panel(m, '\n'.join(lines), kb, html=True)

    async def live_results_showcase_panel(self, m, uid: int):
        """Conversion showcase for non-subscribers: shows verified closed 5M RUB trades while keeping active ones private."""
        if uid != self.admin and self.db.is_owner_account_hidden():
            return await self.panel(
                m,
                '🔒 Публичный показ сделок сейчас отключён.',
                [[(self.setting_text('menu_plans'), 'u:plans')], MENU_HOME],
            )
        trades = await asyncio.to_thread(self.db.list_terminal_trades, None)
        summary = self.db.summarize_terminal_trades(trades)
        closed_list = [t for t in summary['trades'] if t['status'] in {'tp', 'sl', 'closed'}]
        open_total = int(summary['active_count']) + int(summary['pending_count'])

        lines = [
            '📊 <b>РЕАЛЬНЫЕ РЕЗУЛЬТАТЫ СДЕЛОК КЛУБА (LIVE)</b>',
            '<i>Прозрачная статистика из терминала клуба (расчёт от входа 5 000 000 ₽ на сделку · ЛОНГ и ШОРТ)</i>\n',
            f'💎 Чистая зафиксированная прибыль: <b>{self._fmt_rub_signed(summary["net_realized_pnl_rub"])}</b>',
            f'💰 Валовая прибыль: <b>{self._fmt_rub_signed(summary["realized_pnl_rub"])}</b>',
            f'🎯 Винрейт чистыми: <b>{summary["winrate_pct"]:.1f}%</b> ({summary["wins"]} плюс / {summary["losses"]} минус)',
            f'⚖️ Profit Factor чистыми: <b>{summary["profit_factor"]:.2f}</b>',
            f'🟢 ЛОНГ чистыми: <b>{self._fmt_rub_signed(summary["net_long_pnl_rub"])}</b> · 🔴 ШОРТ чистыми: <b>{self._fmt_rub_signed(summary["net_short_pnl_rub"])}</b>\n',
        ]
        if closed_list:
            lines.append('<b>Последние зафиксированные сделки (чистыми; брутто указано рядом):</b>')
            for tr in closed_list[:8]:
                tkr = tr['symbol'].partition(':')[2] or tr['symbol']
                side_i = '🟢 ЛОНГ' if tr['direction'] == 'LONG' else '🔴 ШОРТ'
                net_pnl = float(tr.get('net_live_pnl_rub') if tr.get('net_live_pnl_rub') is not None else tr.get('pnl_rub') or 0)
                net_pct = float(tr.get('net_live_pnl_pct') if tr.get('net_live_pnl_pct') is not None else tr.get('pnl_pct') or 0)
                gross_pnl = float(tr.get('pnl_rub') or 0)
                icon = '✅' if net_pnl > 0 else '🛡'
                lines.append(
                    f'{icon} <b>{escape(tkr)}</b> ({side_i}): '
                    f'{tr["entry_price"]:.6g} → {tr["close_price"]:.6g} · '
                    f'<b>{self._fmt_rub_signed(net_pnl)}</b> чистыми '
                    f'({self._fmt_rub_signed(gross_pnl)} брутто; {net_pct:+.2f}%)'
                )
        else:
            lines.append('<i>Закрытые сделки появятся здесь сразу после фиксации первых тейков.</i>')

        if open_total > 0:
            lines.append(
                f'\n🔒 <b>Прямо сейчас в работе ещё {open_total} сдел. клуба</b> '
                f'(в рынке: {summary["active_count"]}, лимитных: {summary["pending_count"]}).\n'
                '<i>Тикеры, точки входа, зоны A+ SMC Pro и живой терминал открываются сразу после оформления доступа!</i>'
            )

        allowed, _ = await asyncio.to_thread(self.db.can_access_terminal, uid, self.admin, now())
        kb = []
        if allowed:
            kb.append([('📈 Открыть живой терминал', 'u:terminal')])
        else:
            kb.append([('🔥 Оформить доступ в закрытый клуб', 'u:plans')])
        kb.append(MENU_HOME)
        return await self.panel(m, '\n'.join(lines), kb, html=True)

    @staticmethod
    def _render_setup_card_png(direction: str = 'LONG', width: int = 800, height: int = 420) -> bytes:
        """Pure-Python zero-dependency dark institutional PNG card fallback (fast row-slice encoder)."""
        is_long = str(direction or 'LONG').upper() != 'SHORT'
        accent = bytes((8, 153, 129) if is_long else (242, 54, 69))
        gold = bytes((245, 158, 11))
        bg = bytes((19, 23, 34))
        hdr = bytes((30, 34, 45))
        grid_px = bytes((32, 37, 50))
        green_zone = bytes((16, 48, 44))
        red_zone = bytes((48, 22, 30))
        entry_ln = bytes((230, 234, 242))

        x_lo, x_hi = 80, width - 80
        z_w = max(0, x_hi - x_lo + 1)
        rows = []
        for y in range(height):
            if y < 6:
                rows.append(b'\x00' + accent * width)
            elif y < 56:
                rows.append(b'\x00' + hdr * width)
            elif y == 56:
                rows.append(b'\x00' + gold * width)
            else:
                row = bytearray(b'\x00' + (grid_px * width if (y % 60 == 0 and 60 < y < height - 20) else bg * width))
                if 60 < y < height - 20 and y % 60 != 0:
                    for gx in range(0, width, 80):
                        off = 1 + gx * 3
                        row[off:off + 3] = grid_px
                if z_w > 0:
                    off0 = 1 + x_lo * 3
                    off1 = off0 + z_w * 3
                    if y == (250 if is_long else 160):
                        row[off0:off1] = entry_ln * z_w
                    elif is_long and 90 <= y <= 190:
                        row[off0:off1] = green_zone * z_w
                    elif is_long and 250 < y <= 320:
                        row[off0:off1] = red_zone * z_w
                    elif (not is_long) and 90 <= y < 160:
                        row[off0:off1] = red_zone * z_w
                    elif (not is_long) and 220 <= y <= 330:
                        row[off0:off1] = green_zone * z_w
                rows.append(bytes(row))
        raw_data = b''.join(rows)

        def _chunk(tag: bytes, data: bytes) -> bytes:
            return struct.pack('!I', len(data)) + tag + data + struct.pack('!I', zlib.crc32(tag + data) & 0xFFFFFFFF)

        ihdr = struct.pack('!IIBBBBB', width, height, 8, 2, 0, 0, 0)
        return (
            b'\x89PNG\r\n\x1a\n'
            + _chunk(b'IHDR', ihdr)
            + _chunk(b'IDAT', zlib.compress(raw_data, 6))
            + _chunk(b'IEND', b'')
        )

    async def publish_setup_card_to_channels(
        self, setup_id: int, symbol: str, tf: str, title: str, note: str,
        trade: dict | None = None, card_png_b64: str = '', channel_ids: list[int] | None = None,
        *,
        publish_mode: str = 'now',
        trigger_price: float = 0.0,
        trigger_side: str = '',
        ref_price: float = 0.0,
    ) -> int:
        if not author_desk_enabled():
            return 0
        all_chs = await asyncio.to_thread(
            lambda: self.db.list_club_channels(
                only_enabled=True, default_channel=self.channel, default_title=self.setting_text('resource_label')
            )
        )
        enabled_ids = [int(c['chat_id']) for c in all_chs if int(c.get('chat_id') or 0) != 0]
        if channel_ids:
            wanted = {int(x) for x in channel_ids}
            targets = [cid for cid in enabled_ids if cid in wanted]
        else:
            targets = enabled_ids
        if not targets:
            return 0

        png_bytes = b''
        if card_png_b64:
            raw_b64 = card_png_b64.split(',', 1)[-1].strip()
            with suppress(Exception):
                decoded = base64.b64decode(raw_b64)
                if decoded.startswith(b'\x89PNG'):
                    png_bytes = decoded
        if not png_bytes:
            png_bytes = await asyncio.to_thread(self._render_setup_card_png, (trade or {}).get('direction') or 'LONG')

        ticker = symbol.partition(':')[2] or symbol
        is_sched = str(publish_mode or '').strip().lower() == 'scheduled'
        head_tag = '⏳ ЗАПЛАНИРОВАННЫЙ ПРОГНОЗ КЛУБА' if is_sched else '👑 ИДЕЯ КЛУБА (АКТУАЛЬНО СЕЙЧАС)'
        lines = [
            f'<b>{head_tag} · {escape(ticker)} ({escape(tf)})</b>',
            f'📌 <b>{escape(title)}</b>',
            self._format_setup_schedule_block(publish_mode, trigger_price, trigger_side, ref_price).lstrip('\n'),
        ]
        if trade:
            enr = self.db.summarize_terminal_trades([trade])['trades'][0]
            side_lbl = '🟢 ЛОНГ' if trade['direction'] == 'LONG' else '🔴 ШОРТ'
            dep_s = self._fmt_rub_signed(float(trade.get('deposit_rub') or 5_000_000)).lstrip('+')
            ep = float(trade['entry_price'])
            tp1 = float(trade.get('tp1_price') or 0)
            tp = float(trade.get('tp_price') or 0)
            sl = float(trade.get('sl_price') or 0)
            lines.append(f'\n💼 <b>{side_lbl} на {dep_s}</b>')
            lines.append(f'• Вход: <b>{ep:.6g}</b>')
            if tp1 > 0:
                lines.append(f'• TP1 (50% + БУ): <b>{tp1:.6g}</b> ({self._fmt_rub_signed(enr["tp1_profit_rub"])})')
            if tp > 0:
                lines.append(f'• Тейк: <b>{tp:.6g}</b> ({self._fmt_rub_signed(enr["tp_profit_rub"])})')
            if sl > 0:
                lines.append(f'• Стоп: <b>{sl:.6g}</b> ({self._fmt_rub_signed(enr["sl_risk_rub"])})')
        if note:
            lines.append(f'\n💬 {escape(note[:450])}')
        caption = '\n'.join(lines)[:1020]

        uname = await self.bot_username()
        kb = None
        if uname:
            safe_slug = re.sub(r'[^A-Za-z0-9_-]', '_', f'{symbol}__{tf}')[:54]
            deep_url = f'https://t.me/{uname}?start=term_{safe_slug}'
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=f'📈 Открыть живой график {ticker}', url=deep_url),
            ]])

        sent = 0
        for cid in targets:
            photo_file = BufferedInputFile(png_bytes, filename=f'{ticker}_{tf}_clubview.png')
            try:
                await self.bot.send_photo(cid, photo=photo_file, caption=caption, parse_mode='HTML', reply_markup=kb)
                sent += 1
            except TelegramRetryAfter as exc:
                await asyncio.sleep(min(exc.retry_after, 5))
                with suppress(TelegramAPIError):
                    await self.bot.send_photo(cid, photo=photo_file, caption=caption, parse_mode='HTML', reply_markup=kb)
                    sent += 1
            except TelegramAPIError:
                continue
        return sent

    async def send_chart_drawing_to_chat(
        self,
        *,
        uid: int,
        role: str,
        symbol: str,
        tf: str,
        caption_text: str = '',
        png_b64: str = '',
        channel_ids: list[int] | None = None,
        public_channel: str = '',
        card_kind: str = 'drawing',
        to_self: bool = False,
        to_author: bool = False,
        to_members: bool = False,
    ) -> dict:
        """Send a live PNG screenshot of the chart & drawings (or Before/After Case Card) into Telegram chat(s)."""
        png_bytes = b''
        if png_b64:
            raw_b64 = png_b64.split(',', 1)[-1].strip()
            with suppress(Exception):
                decoded = base64.b64decode(raw_b64)
                if decoded.startswith(b'\x89PNG'):
                    png_bytes = decoded
        if not png_bytes:
            png_bytes = await asyncio.to_thread(self._render_setup_card_png, 'LONG')

        ticker = symbol.partition(':')[2] or symbol
        uname = await self.bot_username()
        deep_kb = None
        promo_kb = None
        if uname:
            safe_slug = re.sub(r'[^A-Za-z0-9_-]', '_', f'{symbol}__{tf}')[:54]
            deep_url = f'https://t.me/{uname}?start=term_{safe_slug}'
            deep_kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text=f'📈 Открыть живой график {ticker}', url=deep_url),
            ]])
            promo_kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text='🔥 Вступить в закрытый клуб и терминал', url=f'https://t.me/{uname}?start=promo_case'),
            ]])

        sent_count = 0
        is_owner = role == 'admin' or int(uid) == int(self.admin)
        safe_cap_raw = str(caption_text or '').strip()[:720]
        while safe_cap_raw and len(escape(safe_cap_raw)) > 820:
            safe_cap_raw = safe_cap_raw[:-20].rstrip()

        if is_owner:
            all_chs = await asyncio.to_thread(
                lambda: self.db.list_club_channels(
                    only_enabled=True, default_channel=self.channel, default_title=self.setting_text('resource_label')
                )
            )
            enabled_cids = [int(c['chat_id']) for c in all_chs if int(c.get('chat_id') or 0) != 0]
            target_cids = [int(c) for c in (channel_ids or []) if int(c) in enabled_cids]
            hdr_owner = (
                f'🏆 <b>ОТРАБОТКА СИГНАЛА КЛУБА: ДО / ПОСЛЕ · {escape(ticker)} ({escape(tf)})</b>'
                if card_kind == 'case_card'
                else f'📈 <b>РИСУНОК С ГРАФИКА · {escape(ticker)} ({escape(tf)})</b>'
            )
            lines = [hdr_owner]
            if safe_cap_raw:
                lines.append(f'\n{escape(safe_cap_raw)}' if card_kind == 'case_card' else f'\n💬 {escape(safe_cap_raw)}')
            cap_owner = '\n'.join(lines)

            for cid in target_cids:
                photo = BufferedInputFile(png_bytes, filename=f'{ticker}_{tf}_{card_kind}.png')
                try:
                    await self.bot.send_photo(cid, photo=photo, caption=cap_owner, parse_mode='HTML', reply_markup=deep_kb)
                    sent_count += 1
                except TelegramRetryAfter as exc:
                    await asyncio.sleep(min(exc.retry_after, 5))
                    with suppress(TelegramAPIError):
                        await self.bot.send_photo(cid, photo=photo, caption=cap_owner, parse_mode='HTML', reply_markup=deep_kb)
                        sent_count += 1
                except TelegramAPIError:
                    continue

            pub_target_raw = re.sub(r'^(?:https?://)?(?:www\.)?t\.me/', '', (public_channel or '').strip(), flags=re.I)
            pub_target_raw = pub_target_raw.strip('/').split('?')[0].strip()
            if pub_target_raw and not pub_target_raw.startswith('+'):
                pub_target: int | str = int(pub_target_raw) if pub_target_raw.lstrip('-').isdigit() else (
                    pub_target_raw if pub_target_raw.startswith('@') else f'@{pub_target_raw}'
                )
                photo_pub = BufferedInputFile(png_bytes, filename=f'{ticker}_{tf}_case_proof.png')
                with suppress(TelegramAPIError):
                    await self.bot.send_photo(pub_target, photo=photo_pub, caption=cap_owner, parse_mode='HTML', reply_markup=promo_kb or deep_kb)
                    sent_count += 1

            if to_self:
                photo_self = BufferedInputFile(png_bytes, filename=f'{ticker}_{tf}_drawing.png')
                with suppress(TelegramAPIError):
                    await self.bot.send_photo(int(uid), photo=photo_self, caption=cap_owner, parse_mode='HTML', reply_markup=deep_kb)
                    sent_count += 1

            if to_members:
                members = await asyncio.to_thread(self.db.active_member_ids, now())
                for m_uid in members:
                    if int(m_uid) == int(uid):
                        continue
                    photo_m = BufferedInputFile(png_bytes, filename=f'{ticker}_{tf}_drawing.png')
                    with suppress(TelegramAPIError):
                        await self.bot.send_photo(int(m_uid), photo=photo_m, caption=cap_owner, parse_mode='HTML', reply_markup=deep_kb)
                        sent_count += 1
            return {'sent_count': sent_count}

        # Subscriber / Member sending chart drawing + question/comment (ONLY to Author DM and/or own DM — never into Club Channels!)
        info = await asyncio.to_thread(self.db.user_summary, int(uid))
        prof = info.get('profile') if isinstance(info, dict) else None
        u_name = str((prof['full_name'] if prof else '') or f'Участник #{uid}').strip()
        u_tag = f' (@{prof["username"]})' if (prof and prof['username']) else ''
        sender_lbl = f'{escape(u_name)}{escape(u_tag)}'

        if to_author and int(self.admin) != 0 and role != 'trial':
            adm_lines = [
                '❓ <b>ВОПРОС / РИСУНОК С ГРАФИКА ОТ ПОДПИСЧИКА</b>',
                f'👤 От: <b>{sender_lbl}</b> (ID <code>{int(uid)}</code>)',
                f'📊 Инструмент: <b>{escape(ticker)} ({escape(tf)})</b>',
            ]
            if safe_cap_raw:
                adm_lines.append(f'\n💬 <b>Сообщение:</b>\n{escape(safe_cap_raw)}')
            adm_rows = [[InlineKeyboardButton(text='✉️ Ответить подписчику в боте', callback_data=f'a:dm_user:{int(uid)}')]]
            if uname:
                safe_slug = re.sub(r'[^A-Za-z0-9_-]', '_', f'{symbol}__{tf}')[:54]
                adm_rows.append([InlineKeyboardButton(text=f'📈 Открыть {ticker} ({tf})', url=f'https://t.me/{uname}?start=term_{safe_slug}')])
            adm_kb = InlineKeyboardMarkup(inline_keyboard=adm_rows)
            photo_adm = BufferedInputFile(png_bytes, filename=f'{ticker}_{tf}_question.png')
            with suppress(TelegramAPIError):
                await self.bot.send_photo(int(self.admin), photo=photo_adm, caption='\n'.join(adm_lines), parse_mode='HTML', reply_markup=adm_kb)
                sent_count += 1

        if to_self:
            self_lines = [f'📷 <b>Ваш рисунок с графика · {escape(ticker)} ({escape(tf)})</b>']
            if safe_cap_raw:
                self_lines.append(f'\n💬 {escape(safe_cap_raw)}')
            photo_me = BufferedInputFile(png_bytes, filename=f'{ticker}_{tf}_my_chart.png')
            with suppress(TelegramAPIError):
                await self.bot.send_photo(int(uid), photo=photo_me, caption='\n'.join(self_lines), parse_mode='HTML', reply_markup=deep_kb)
                sent_count += 1

        return {'sent_count': sent_count}

    @staticmethod
    def _render_weekly_report_png(report: dict, width: int = 840, height: int = 440) -> bytes:
        """Pure-Python zero-dependency dark institutional Weekly Equity Report PNG (840x440)."""
        net_val = float(report.get('net_pnl_rub') or report.get('all_time_net_rub') or 0.0)
        is_pos = net_val >= 0
        accent = (8, 153, 129) if is_pos else (242, 54, 69)
        gold = (245, 158, 11)

        buf = bytearray(width * height * 3)
        # Base background #131722, header #1b2030, accent top bar, gold separator, subtle grid
        for y in range(height):
            row_off = y * width * 3
            if y < 6:
                c_rgb = accent
                buf[row_off:row_off + width * 3] = bytes(c_rgb) * width
            elif y < 56:
                buf[row_off:row_off + width * 3] = bytes((27, 32, 48)) * width
            elif y == 56:
                buf[row_off:row_off + width * 3] = bytes(gold) * width
            else:
                buf[row_off:row_off + width * 3] = bytes((19, 23, 34)) * width
                if y % 55 == 0 and y < height - 55:
                    for x in range(44, width - 44):
                        idx = row_off + x * 3
                        buf[idx:idx + 3] = b'\x20\x25\x34'

        for x in range(60, width - 44, 90):
            for y in range(66, height - 62):
                idx = (y * width + x) * 3
                buf[idx:idx + 3] = b'\x20\x25\x34'

        # Plot Equity Curve polyline + soft gradient fill inside [x: 54..width-54, y: 84..330]
        eq_raw = report.get('equity_curve') or []
        vals = [float(p.get('cum_net_rub') if p.get('cum_net_rub') is not None else p.get('cum_rub', 0.0)) for p in eq_raw]
        if len(vals) < 2:
            vals = [0.0, net_val]

        x0, x1 = 56, width - 56
        y_top, y_bot = 86, 326
        v_min = min(0.0, min(vals))
        v_max = max(1000.0, max(vals))
        v_span = max(1.0, v_max - v_min)

        def _val_to_y(v: float) -> int:
            norm = (v - v_min) / v_span
            return int(round(y_bot - norm * (y_bot - y_top)))

        y_zero = _val_to_y(0.0)
        for x in range(x0, x1, 6):
            for dx in range(3):
                if x + dx < x1:
                    idx = (y_zero * width + (x + dx)) * 3
                    buf[idx:idx + 3] = b'\x52\x5b\x70'

        # Sample curve across each pixel X for clean area fill + 3px glowing stroke
        n_pts = len(vals)
        px_pts = [
            (int(round(x0 + (i / max(1, n_pts - 1)) * (x1 - x0))), _val_to_y(vals[i]))
            for i in range(n_pts)
        ]

        for seg_i in range(len(px_pts) - 1):
            ax, ay = px_pts[seg_i]
            bx, by = px_pts[seg_i + 1]
            span_x = max(1, bx - ax)
            for cx in range(ax, bx + 1):
                t = (cx - ax) / span_x
                cy = int(round(ay + (by - ay) * t))
                # Gradient fill between cy and y_zero
                lo_y, hi_y = (cy, y_zero) if cy <= y_zero else (y_zero, cy)
                fill_rgb = (8, 153, 129) if cy <= y_zero else (242, 54, 69)
                denom = max(1, hi_y - lo_y)
                for fy in range(max(y_top - 6, lo_y), min(y_bot + 6, hi_y + 1)):
                    alpha = 0.34 * (1.0 - 0.65 * abs(fy - cy) / denom)
                    idx = (fy * width + cx) * 3
                    buf[idx] = int(buf[idx] * (1 - alpha) + fill_rgb[0] * alpha)
                    buf[idx + 1] = int(buf[idx + 1] * (1 - alpha) + fill_rgb[1] * alpha)
                    buf[idx + 2] = int(buf[idx + 2] * (1 - alpha) + fill_rgb[2] * alpha)

            # Thick anti-aliased line segment
            steps = max(abs(bx - ax), abs(by - ay), 1)
            line_rgb = (52, 211, 153) if vals[-1] >= 0 else (248, 113, 113)
            for s_i in range(steps + 1):
                lx = int(round(ax + (bx - ax) * s_i / steps))
                ly = int(round(ay + (by - ay) * s_i / steps))
                for dy in (-1, 0, 1):
                    for dx in (-1, 0, 1):
                        px, py = lx + dx, ly + dy
                        if 0 <= px < width and 0 <= py < height:
                            idx = (py * width + px) * 3
                            buf[idx:idx + 3] = bytes(line_rgb)

        # Glowing node markers on curve vertices
        for vx, vy in px_pts:
            for dy in range(-3, 4):
                for dx in range(-3, 4):
                    if dx * dx + dy * dy <= 9 and 0 <= vx + dx < width and 0 <= vy + dy < height:
                        idx = ((vy + dy) * width + (vx + dx)) * 3
                        buf[idx:idx + 3] = bytes(gold if (dx * dx + dy * dy <= 4) else (255, 255, 255))

        # Bottom mini trade PnL bars (y: 350..418)
        p_trades = list(reversed(report.get('period_trades') or []))[:14]
        if p_trades:
            max_abs = max(max(abs(float(t.get('net_live_pnl_rub') or 0)) for t in p_trades), 1.0)
            slot_w = (x1 - x0) // max(1, len(p_trades))
            bar_w = max(8, min(36, slot_w - 8))
            mid_y = 384
            for i, tr in enumerate(p_trades):
                p_v = float(tr.get('net_live_pnl_rub') or 0)
                bh = max(3, int(round(abs(p_v) / max_abs * 28)))
                bx0 = x0 + i * slot_w + 4
                b_rgb = (8, 153, 129) if p_v >= 0 else (242, 54, 69)
                y_a, y_b = (mid_y - bh, mid_y) if p_v >= 0 else (mid_y, mid_y + bh)
                for by_i in range(y_a, y_b + 1):
                    for bx_i in range(bx0, min(x1, bx0 + bar_w)):
                        idx = (by_i * width + bx_i) * 3
                        buf[idx:idx + 3] = bytes(b_rgb)

        rows_bytes = b''.join(
            b'\x00' + bytes(buf[y * width * 3:(y + 1) * width * 3])
            for y in range(height)
        )

        def _chunk(tag: bytes, data: bytes) -> bytes:
            return struct.pack('!I', len(data)) + tag + data + struct.pack('!I', zlib.crc32(tag + data) & 0xFFFFFFFF)

        ihdr = struct.pack('!IIBBBBB', width, height, 8, 2, 0, 0, 0)
        return (
            b'\x89PNG\r\n\x1a\n'
            + _chunk(b'IHDR', ihdr)
            + _chunk(b'IDAT', zlib.compress(rows_bytes, 6))
            + _chunk(b'IEND', b'')
        )

    def _weekly_report_caption(self, rep: dict, *, for_leads: bool = False) -> str:
        days = int(rep.get('period_days') or 7)
        lines = [
            f'📅 <b>ИТОГИ СДЕЛОК КЛУБА ЗА {days} ДН.</b>',
            '<i>Прозрачный отчёт из терминала клуба (вход 5 000 000 ₽ на сделку · ЛОНГ и ШОРТ)</i>\n',
            f'💎 Чистая прибыль за период: <b>{self._fmt_rub_signed(rep["net_pnl_rub"])}</b>',
            f'💰 Валовая прибыль: <b>{self._fmt_rub_signed(rep["gross_pnl_rub"])}</b>',
            f'🎯 Закрыто сделок: <b>{rep["closed_count"]}</b> · Винрейт чистыми: <b>{rep["winrate_pct"]:.1f}%</b> ({rep["wins"]}+ / {rep["losses"]}−)',
            f'🟢 ЛОНГ чистыми: <b>{self._fmt_rub_signed(rep.get("net_long_pnl_rub", rep["long_pnl_rub"]))}</b> · 🔴 ШОРТ чистыми: <b>{self._fmt_rub_signed(rep.get("net_short_pnl_rub", rep["short_pnl_rub"]))}</b>',
        ]
        best = rep.get('best_trade')
        if best:
            b_tkr = best['symbol'].partition(':')[2] or best['symbol']
            b_side = 'ЛОНГ' if best.get('direction') != 'SHORT' else 'ШОРТ'
            b_pnl = float(best.get('net_live_pnl_rub') if best.get('net_live_pnl_rub') is not None else best.get('pnl_rub') or 0)
            b_pct = float(best.get('net_live_pnl_pct') if best.get('net_live_pnl_pct') is not None else best.get('pnl_pct') or 0)
            lines.append(
                f'🏆 Лучшая сделка чистыми: <b>{escape(b_tkr)} ({b_side})</b> — '
                f'<b>{self._fmt_rub_signed(b_pnl)}</b> ({b_pct:+.2f}%)'
            )
        lines.append(
            f'\n📈 Накопленный чистый итог клуба: <b>{self._fmt_rub_signed(rep["all_time_net_rub"])}</b> '
            f'(PF: <b>{rep["profit_factor"]:.2f}</b>)'
        )
        open_cnt = int(rep.get('active_count') or 0) + int(rep.get('pending_count') or 0)
        if for_leads:
            extra_open = f' Прямо сейчас в работе ещё <b>{open_cnt}</b> сдел. клуба!' if open_cnt > 0 else ''
            lines.append(
                f'\n🔥{extra_open} Оформите доступ, чтобы получать точки входа, живой терминал `TradingGuru` и закрытые каналы:'
            )
        return '\n'.join(lines)[:1020]

    def weekly_report_auto_enabled(self) -> bool:
        return self.db.get('weekly_report_auto', '1') == '1'

    async def weekly_report_panel(self, m, days: int = 7):
        rep, counts = await asyncio.gather(
            asyncio.to_thread(self.db.weekly_terminal_report, days),
            asyncio.to_thread(self.db.broadcast_counts, self.admin, now()),
        )
        auto_on = self.weekly_report_auto_enabled()
        leads_cnt = int(counts.get('unpaid', 0)) + int(counts.get('expired', 0))
        text = (
            f'{self._weekly_report_caption(rep, for_leads=False)}\n\n'
            f'⏰ <b>Авто-публикация по пятницам 19:15 МСК:</b> {"🟢 Включена" if auto_on else "⚪ Выключена"}\n'
            f'🎯 <b>База для дожима (не купили + истекшие):</b> {leads_cnt} чел.'
        )
        other_days = 30 if days == 7 else 7
        rows = [
            [('👁 Прислать PNG-превью мне', f'a:weekly_preview:{days}')],
            [('📺 Опубликовать PNG в каналы клуба', f'a:weekly_post_ch:{days}')],
            [(f'🔥 Дожим: разослать отчёт некупившим ({leads_cnt})', f'a:weekly_push_leads:{days}')],
            [
                (f'🔄 Период: {other_days} дн.', f'a:weekly_report:{other_days}'),
                ('🔕 Выкл. пятницу' if auto_on else '⏰ Вкл. пятницу 19:15', f'a:weekly_toggle:{days}'),
            ],
            [('‹ Терминал', 'a:terminal'), ('‹ Управление', 'a:home')],
        ]
        return await self.panel(m, text, rows, html=True)

    async def send_weekly_report_to_channels(self, days: int = 7) -> int:
        rep = await asyncio.to_thread(self.db.weekly_terminal_report, days)
        png_bytes = await asyncio.to_thread(self._render_weekly_report_png, rep)
        caption = self._weekly_report_caption(rep, for_leads=False)
        all_chs = await asyncio.to_thread(
            lambda: self.db.list_club_channels(
                only_enabled=True, default_channel=self.channel, default_title=self.setting_text('resource_label')
            )
        )
        targets = [int(c['chat_id']) for c in all_chs if int(c.get('chat_id') or 0) != 0]
        uname = await self.bot_username()
        kb = None
        if uname:
            kb = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text='📊 Статистика и доступ в клуб', url=f'https://t.me/{uname}?start=results'),
            ]])
        sent = 0
        for cid in targets:
            photo = BufferedInputFile(png_bytes, filename=f'club_report_{days}d.png')
            try:
                await self.bot.send_photo(cid, photo=photo, caption=caption, parse_mode='HTML', reply_markup=kb)
                sent += 1
            except TelegramAPIError:
                continue
        return sent

    async def push_weekly_report_to_leads(self, days: int = 7) -> int:
        t_now = now()
        rep = await asyncio.to_thread(self.db.weekly_terminal_report, days, t_now)
        png_bytes = await asyncio.to_thread(self._render_weekly_report_png, rep)
        caption = self._weekly_report_caption(rep, for_leads=True)
        unpaid = await asyncio.to_thread(self.db.broadcast_recipients, 'unpaid', self.admin, t_now)
        expired = await asyncio.to_thread(self.db.broadcast_recipients, 'expired', self.admin, t_now)
        raw_ids = [r['id'] if hasattr(r, '__getitem__') else r for r in (unpaid + expired)]
        recipients = sorted({int(u) for u in raw_ids if int(u) != self.admin})
        kb = keyboard(
            [('🔥 Выбрать тариф и войти в клуб', 'u:plans')],
            [('📊 Все закрытые сделки (Live)', 'u:live_results')],
        )
        sent = 0
        cached_file_id = ''
        for uid in recipients:
            try:
                if cached_file_id:
                    await self.bot.send_photo(uid, photo=cached_file_id, caption=caption, parse_mode='HTML', reply_markup=kb)
                else:
                    msg = await self.bot.send_photo(
                        uid,
                        photo=BufferedInputFile(png_bytes, filename=f'club_results_{days}d.png'),
                        caption=caption,
                        parse_mode='HTML',
                        reply_markup=kb,
                    )
                    if getattr(msg, 'photo', None):
                        cached_file_id = getattr(msg.photo[-1], 'file_id', '') or ''
                sent += 1
            except TelegramRetryAfter as exc:
                await asyncio.sleep(min(exc.retry_after, 5))
            except TelegramAPIError:
                continue
            await asyncio.sleep(0.04)
        return sent

    async def maybe_weekly_report(self):
        if not self.weekly_report_auto_enabled():
            return
        dt_msk = datetime.fromtimestamp(now(), MSK)
        # Friday (weekday == 4) at or after 19:15 MSK
        if dt_msk.weekday() != 4 or (dt_msk.hour < 19 or (dt_msk.hour == 19 and dt_msk.minute < 15)):
            return
        iso_y, iso_w, _ = dt_msk.isocalendar()
        week_key = f'{iso_y}-W{iso_w:02d}'
        if self.db.get('last_weekly_report_week', '') == week_key:
            return
        rep = await asyncio.to_thread(self.db.weekly_terminal_report, 7)
        await asyncio.to_thread(self.db.set, 'last_weekly_report_week', week_key)
        if rep['closed_count'] <= 0:
            return
        sent_ch = await self.send_weekly_report_to_channels(7)
        with suppress(TelegramAPIError):
            png_bytes = await asyncio.to_thread(self._render_weekly_report_png, rep)
            await self.bot.send_photo(
                self.admin,
                photo=BufferedInputFile(png_bytes, filename='friday_report.png'),
                caption=(
                    f'✅ <b>Пятничный авто-отчёт опубликован в каналы ({sent_ch} шт.)!</b>\n\n'
                    + self._weekly_report_caption(rep, for_leads=False)
                )[:1020],
                parse_mode='HTML',
                reply_markup=keyboard([('🔥 Дожать некупивших этим отчётом', 'a:weekly_push_leads:7')], OWNER_BACK),
            )

    async def bot_username(self) -> str:
        if self._cached_username is None:
            try:
                me = await self.bot.get_me()
                uname = getattr(me, 'username', None)
                if isinstance(uname, str) and uname:
                    self._cached_username = uname
                    return uname
            except TelegramAPIError:
                return ''
            return ''
        return self._cached_username

    def _mark_panel_click(self, m):
        mid = getattr(m, 'message_id', None)
        cid = getattr(getattr(m, 'chat', None), 'id', 0) or 0
        if not isinstance(mid, int):
            return None
        key = (cid if isinstance(cid, int) else 0, mid)
        seq = self._panel_seq.get(key, 0) + 1
        if len(self._panel_seq) > 512:
            self._panel_seq.clear()
        self._panel_seq[key] = seq
        return _NAV_CTX.set((key, seq))

    def setting_text(self, key):
        default = DESIGN[key][1]
        if key == 'welcome':
            return self.db.get('welcome', default)
        return self.text(key, default)

    def referral_bonus_days(self) -> int:
        raw = self.db.get('referral_days', '7')
        return int(raw) if raw and raw.isdecimal() else 7

    def loyalty_discount_pct(self) -> int:
        raw = self.db.get('loyalty_discount_pct', '0')
        val = int(raw) if raw and raw.isdecimal() else 0
        return val if 0 <= val <= 90 else 0

    def winback_discount_pct(self) -> int:
        raw = self.db.get('winback_discount_pct', '25')
        val = int(raw) if raw and raw.isdecimal() else 25
        return val if 0 <= val <= 90 else 25

    def freeze_max_days(self) -> int:
        raw = self.db.get('freeze_max_days', '0')
        val = int(raw) if raw and raw.isdecimal() else 0
        return val if 0 <= val <= 90 else 0

    def daily_digest_enabled(self) -> bool:
        return self.db.get('daily_digest_enabled', '1') == '1'

    async def maybe_demo_friday_digest(self, ts: int | None = None):
        """Г 5.3 — Personal Friday evening Demo trading digest sent to active Demo traders."""
        cur_ts = now() if ts is None else int(ts)
        dt_msk = datetime.fromtimestamp(cur_ts, MSK)
        if dt_msk.weekday() != 4 or (dt_msk.hour < 19 or (dt_msk.hour == 19 and dt_msk.minute < 25)):
            return
        iso_y, iso_w, _ = dt_msk.isocalendar()
        week_key = f'{iso_y}-W{iso_w:02d}'
        if self.db.get('last_demo_digest_week', '') == week_key:
            return
        await asyncio.to_thread(self.db.set, 'last_demo_digest_week', week_key)
        if not hasattr(self.db, 'demo_weekly_digest_summaries'):
            return
        rows = await asyncio.to_thread(self.db.demo_weekly_digest_summaries, 7, cur_ts)
        for item in rows:
            uid = int(item.get('uid') or 0)
            if not uid or uid == self.admin:
                continue
            allowed, role = await asyncio.to_thread(self.db.can_access_terminal, uid, self.admin, cur_ts)
            best_t = item.get('best_trade')
            worst_t = item.get('worst_trade')
            best_pnl = (
                float(best_t.get('net_live_pnl_rub') if best_t.get('net_live_pnl_rub') is not None else best_t.get('pnl_rub') or 0)
                if best_t else 0.0
            )
            best_line = (
                f'\n🏆 Лучшая сделка чистыми: <b>{escape(best_t["symbol"].partition(":")[2] or best_t["symbol"])}</b> '
                f'({self._fmt_rub_signed(best_pnl)})'
                if best_t else ''
            )
            worst_line = ''
            worst_pnl = (
                float(worst_t.get('net_live_pnl_rub') if worst_t.get('net_live_pnl_rub') is not None else worst_t.get('pnl_rub') or 0)
                if worst_t else 0.0
            )
            if worst_t and worst_pnl < 0:
                diag = str(worst_t.get('loss_reason') or '').strip()
                diag_s = f'\n<i>🧠 {escape(diag[:180])}</i>' if diag else ''
                worst_line = (
                    f'\n🛡 Разбор ошибки: <b>{escape(worst_t["symbol"].partition(":")[2] or worst_t["symbol"])}</b> '
                    f'({self._fmt_rub_signed(worst_pnl)} чистыми){diag_s}'
                )
            roi = float(item.get('roi_pct') if item.get('roi_pct') is not None else (item.get('return_pct') or 0.0))
            roi_s = f'{"+" if roi > 0 else ""}{roi:.2f}%'
            week_pnl = float(item.get('week_pnl_rub') if item.get('week_pnl_rub') is not None else (item.get('net_pnl_rub') or 0.0))
            cur_bal = float(item.get('balance_rub') or 1_000_000.0)
            rank_line = (
                f'\n🏆 Ваше место в ежемесячном турнире Демо: <b>#{item["tournament_rank"]}</b>'
                if item.get('tournament_enabled') and item.get('tournament_rank') else ''
            )
            cta_rows = (
                [[('📈 Открыть мой Демо-счёт', 'u:terminal')]]
                if (allowed and role != 'trial') else
                [[('🔥 Продлить доступ к Терминалу и Сетапам Автора', 'u:plans')]]
            )
            msg_html = (
                f'📊 <b>Ваш личный Демо-дайджест за неделю · TradingGuru (@TradingGuru)</b>\n\n'
                f'• Закрыто сделок: <b>{item["closed_count"]}</b> · Винрейт чистыми: <b>{item["winrate_pct"]:.1f}%</b>\n'
                f'• Чистый результат за неделю: <b>{self._fmt_rub_signed(week_pnl)} ({roi_s})</b>\n'
                f'• Текущий баланс Демо: <b>{self._fmt_rub_signed(cur_bal).lstrip("+")}</b>'
                f'{rank_line}{best_line}{worst_line}'
            )
            with suppress(TelegramAPIError):
                await self.bot.send_message(uid, msg_html, parse_mode='HTML', reply_markup=keyboard(*cta_rows))
            await asyncio.sleep(0.05)

    async def send_backup_to_owner(self, target_msg=None, *, auto=False):
        payload = await asyncio.to_thread(self.db.export_full_backup)
        json_bytes = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        gz_bytes = await asyncio.to_thread(gzip.compress, json_bytes, 6)
        fname = f'invest-backup-{datetime.now(MSK):%Y-%m-%d_%H-%M}.json.gz'
        doc = BufferedInputFile(gz_bytes, filename=fname)
        t = payload['tables']
        prefix = '📦 Авто-бэкап базы (раз в 3 дня · GZIP)' if auto else '💾 Полный бэкап базы данных (GZIP)'
        kb_sz = max(1, round(len(gz_bytes) / 1024))
        caption = (
            f'{prefix} ({utc(payload["exported_at"])} · {kb_sz} КБ)\n\n'
            f'• Пользователей: {len(t.get("users", []))} · Подписок: {len(t.get("memberships", []))}\n'
            f'• Оплат: {len(t.get("payments", []))} · Сделок: {len(t.get("terminal_trades", []))}\n'
            f'• Сетапов: {len(t.get("terminal_setups", []))} · Разметок: {len(t.get("terminal_drawings", []))}\n'
            f'• Тарифов: {len(t.get("plans", []))} · Промокодов: {len(t.get("promo_codes", []))}'
        )
        with suppress(TelegramAPIError):
            if target_msg is not None and hasattr(target_msg, 'answer_document'):
                return await target_msg.answer_document(doc, caption=caption)
            return await self.bot.send_document(self.admin, doc, caption=caption)

    async def maybe_auto_backup(self):
        t = now()
        raw = self.db.get('last_auto_backup', '0')
        last = int(raw) if raw and raw.isdecimal() else 0
        if last == 0:
            await asyncio.to_thread(self.db.set, 'last_auto_backup', str(t))
            return
        # Automatically send a compressed (not encrypted) full backup to the owner's Telegram DM every 3 days.
        if t - last >= 3 * DAY:
            sent = await self.send_backup_to_owner(auto=True)
            if sent is not None:
                await asyncio.to_thread(self.db.set, 'last_auto_backup', str(t))

    async def send_daily_digest(self, *, force=False):
        s, utm_rows = await asyncio.to_thread(self.db.daily_digest_stats, now(), self.admin)
        if not force and s['rub_24h'] == 0 and s['pending'] == 0 and s['new_users_24h'] == 0 and s['expiring_24h'] == 0:
            return False
        utm_part = (' (' + ', '.join(f'{r["slug"]}: {r["cnt"]}' for r in utm_rows) + ')') if utm_rows else ''
        fr_part = f' · Заморожено: {s["frozen_total"]}' if s['frozen_total'] else ''
        quota_line = ''
        if hasattr(self.db, 'get_storage_quota_report'):
            with suppress(Exception):
                qrep = await asyncio.to_thread(self.db.get_storage_quota_report)
                neon_short = ' | '.join(
                    f'Neon #{a["index"]}: своб. {a["free_mb"]:.0f} МБ ({a["free_pct"]:.0f}%)'
                    for a in qrep.get('neon_accounts', [])
                )
                rnd = qrep.get('render') or {}
                quota_line = f'\n🗄 {neon_short} · Render ОЗУ своб.: {rnd.get("ram_free_mb", 0):.0f} МБ'
        text = (
            '☀️ УТРЕННЯЯ СВОДКА ПРОЕКТА\n\n'
            f'💰 Касса за 24ч: {s["rub_24h"]} ₽ (оплат: {s["cnt_24h"]}) · На проверке: {s["pending"]}\n'
            f'👥 Новых за 24ч: {s["new_users_24h"]}{utm_part}\n'
            f'🟢 Активных подписок: {s["active_total"]}{fr_part}\n'
            f'⏳ Истекают в ближайшие 24ч: {s["expiring_24h"]}'
            f'{quota_line}'
        )
        try:
            await self.bot.send_message(
                self.admin,
                text,
                reply_markup=keyboard(
                    [('📥 Чеки на проверке', 'a:requests:0'), ('📊 Статистика', 'a:stats')],
                    [('🗄 Память Neon / Render', 'a:storage_quota')],
                ),
            )
            return True
        except TelegramAPIError:
            return None

    def _format_storage_quota_html(self, rep: dict, note_line: str = '') -> str:
        def _bar(used_pct: float) -> str:
            filled = max(0, min(10, round(used_pct / 10.0)))
            return '▓' * filled + '░' * (10 - filled)

        lines = ['🗄 <b>ПАМЯТЬ АККАУНТОВ NEON И РЕСУРСЫ RENDER</b>']
        if note_line:
            lines.append(f'\n{note_line}')
        lines.append('\n<b>🐘 Базы данных Neon (PostgreSQL):</b>')
        for acc in rep.get('neon_accounts', []):
            st_ico = '🔴' if acc['status'] == 'critical' else ('🟡' if acc['status'] == 'warn' else '🟢')
            lines.append(
                f'{st_ico} <b>{escape(acc["label"])}</b> (<code>{escape(acc["env_key"])}</code> · {escape(acc["host_hint"])})\n'
                f'   <code>[{_bar(acc["used_pct"])}]</code> Занято: <b>{acc["used_mb"]:.2f} МБ</b> из {acc["quota_mb"]:g} МБ\n'
                f'   ✅ <b>Осталось свободно: {acc["free_mb"]:.2f} МБ ({acc["free_pct"]:.1f}%)</b> · Кэш: {acc["cache_rows"]}'
            )
        if rep.get('neon_count', 0) > 1:
            lines.append(
                f'\n📦 <b>Суммарно по {rep["neon_count"]} акк. Neon:</b> '
                f'свободно <b>{rep["total_free_mb"]:.1f} МБ</b> из {rep["total_quota_mb"]:g} МБ ({rep["total_free_pct"]:.1f}%)'
            )
        else:
            lines.append(
                '\n💡 <i>Чтобы добавить 2-й или 3-й бесплатный аккаунт Neon (+512 МБ каждый), '
                'просто пропишите <code>DATABASE_URL_2</code> / <code>DATABASE_URL_3</code> в Render Environment.</i>'
            )

        rnd = rep.get('render') or {}
        lines.append(f'\n<b>☁️ Сервер {escape(str(rnd.get("service_name") or "Render"))}:</b>')
        lines.append(
            f'• 🧠 ОЗУ (RAM): <code>[{_bar(rnd.get("ram_used_pct", 0))}]</code> '
            f'занято <b>{rnd.get("ram_used_mb", 0):.1f} МБ</b> из {rnd.get("ram_limit_mb", 512):g} МБ → '
            f'<b>свободно {rnd.get("ram_free_mb", 0):.1f} МБ ({rnd.get("ram_free_pct", 0):.0f}%)</b>'
        )
        lines.append(
            f'• 🌐 Исходящий трафик (месяц): <b>{rnd.get("bw_used_mb", 0):.1f} МБ</b> → '
            f'<b>осталось {rnd.get("bw_free_gb", 100):.2f} ГБ</b> из {rnd.get("bw_limit_gb", 100):g} ГБ ({rnd.get("bw_free_pct", 100):.1f}%)'
        )
        lines.append(
            f'• 💿 Временный диск контейнера: свободно <b>{rnd.get("disk_free_gb", 0):.2f} ГБ</b> · '
            f'Аптайм: {rnd.get("uptime_min", 0)} мин.'
        )
        return '\n'.join(lines)

    async def storage_quota_panel(self, m, *, edit=True, note_line: str = ''):
        rep = await asyncio.to_thread(self.db.get_storage_quota_report)
        txt = self._format_storage_quota_html(rep, note_line=note_line)
        return await self.panel(
            m,
            txt,
            [
                [('🔄 Обновить остаток места', 'a:storage_quota')],
                [('🧹 Очистить старый кэш свечей', 'a:storage_trim')],
                [('💾 Полный бэкап базы (.json.gz)', 'a:backup_panel')],
                OWNER_BACK,
            ],
            edit=edit,
            html=True,
        )

    async def storage_command(self, m):
        return await self.storage_quota_panel(m, edit=False)

    async def maybe_notify_storage_low(self):
        if not self.admin or not hasattr(self.db, 'get_storage_quota_report'):
            return False
        rep = await asyncio.to_thread(self.db.get_storage_quota_report)
        low_accs = [a for a in rep.get('neon_accounts', []) if float(a.get('free_pct', 100.0)) < 15.0]
        if not low_accs:
            return False
        t_now = now()
        last_sent = decimal(self.db.get('last_storage_low_alert') or '', 14) or 0
        if (t_now - last_sent) < 12 * 3600:
            return False
        await asyncio.to_thread(self.db.set, 'last_storage_low_alert', str(t_now))
        warn_lines = '\n'.join(
            f'• <b>{escape(a["label"])}</b>: осталось всего <b>{a["free_mb"]:.1f} МБ ({a["free_pct"]:.1f}%)</b> из {a["quota_mb"]:g} МБ'
            for a in low_accs
        )
        with suppress(TelegramAPIError):
            await self.bot.send_message(
                self.admin,
                f'⚠️ <b>ВНИМАНИЕ АВТОРУ: МАЛО МЕСТА НА NEON!</b>\n\n{warn_lines}\n\n'
                'Нажмите кнопку ниже, чтобы в 1 клик очистить устаревший кэш котировок или подключите дополнительный шард <code>DATABASE_URL_2</code>.',
                parse_mode='HTML',
                reply_markup=keyboard(
                    [('🧹 Очистить старый кэш сейчас', 'a:storage_trim')],
                    [('🗄 Открыть отчёт Neon / Render', 'a:storage_quota')],
                ),
            )
        return True

    async def notify_cbr_decision(self, release_info: dict, opened_trades: list[dict] | None = None, *, broadcast_club: bool = False):
        if not self.admin:
            return 0
        if not author_desk_enabled():
            opened_trades = None  # author auto-trades are off: announce the rate only
        prev_r = float(release_info.get('prev_rate') or 0.0)
        new_r = float(release_info.get('new_rate') or 0.0)
        delta_r = round(new_r - prev_r, 2) if prev_r > 0 else 0.0
        bp = int(round(delta_r * 100))
        is_sim = bool(release_info.get('is_simulation'))
        if delta_r < -0.01:
            badge = f'🟢 СНИЖЕНИЕ СТАВКИ ({delta_r:+.2f}% / {bp:+d} б.п.)'
        elif delta_r > 0.01:
            badge = f'🔴 ПОВЫШЕНИЕ СТАВКИ ({delta_r:+.2f}% / {bp:+d} б.п.)'
        else:
            badge = '🟡 СТАВКА СОХРАНЕНА БЕЗ ИЗМЕНЕНИЙ'
        sim_tag = '🧪 <b>[ТЕСТ СЦЕНАРИЯ]</b> ' if is_sim else '⚡ <b>[СРОЧНО · ЦБ РФ LIVE]</b> '
        lead_txt = escape(str(release_info.get('lead') or release_info.get('headline') or '')[:320])
        guid_txt = escape(str(release_info.get('guidance') or '')[:340])
        lines = [
            f'{sim_tag}<b>КЛЮЧЕВАЯ СТАВКА БАНКА РОССИИ: {new_r:.2f}%</b>',
            f'<b>{badge}</b>' + (f' · Было: <b>{prev_r:.2f}%</b> → Стало: <b>{new_r:.2f}%</b>' if prev_r > 0 else ''),
        ]
        if lead_txt:
            lines.append(f'\n🏛 {lead_txt}')
        if guid_txt:
            lines.append(f'📡 <i>Сигнал ЦБ: {guid_txt}</i>')
        owner_trades = [t for t in (opened_trades or []) if not int(t.get('is_demo') or 0)]
        if owner_trades:
            lines.append('\n🎯 <b>АВТО-ВХОД ПО СЦЕНАРИЮ АВТОРА:</b>')
            for tr in owner_trades[:8]:
                sym_s = escape(str(tr.get('symbol') or '').partition(':')[2] or str(tr.get('symbol') or ''))
                lines.append(
                    f'• <b>{sym_s}</b> ({escape(str(tr.get("direction") or "LONG"))} {float(tr.get("leverage") or 1):g}x) '
                    f'вход <code>{float(tr.get("entry_price") or 0):g}</code> · '
                    f'TP <code>{float(tr.get("tp_price") or 0):g}</code> · SL <code>{float(tr.get("sl_price") or 0):g}</code>'
                )
        msg_html = '\n'.join(lines)
        sent = 0
        targets = [int(self.admin)]
        if broadcast_club and not is_sim:
            t_now = now()
            rows = await asyncio.to_thread(self.db.active_members, t_now)
            for r in rows:
                u_id = int(r['uid'])
                if u_id not in targets:
                    targets.append(u_id)
        for uid_t in targets:
            with suppress(TelegramAPIError):
                await self.bot.send_message(
                    uid_t,
                    msg_html,
                    parse_mode='HTML',
                    reply_markup=keyboard([('📈 Открыть терминал TradingGuru', 'u:terminal')]),
                )
                sent += 1
        return sent


    async def maybe_daily_digest(self):
        if not self.daily_digest_enabled():
            return
        dt_msk = datetime.fromtimestamp(now(), MSK)
        today_str = dt_msk.strftime('%Y-%m-%d')
        last_date = self.db.get('last_daily_digest_date', '')
        if not last_date and dt_msk.hour >= 11:
            await asyncio.to_thread(self.db.set, 'last_daily_digest_date', today_str)
            return
        if last_date != today_str and dt_msk.hour >= 10:
            outcome = await self.send_daily_digest(force=False)
            if outcome is not None:
                await asyncio.to_thread(self.db.set, 'last_daily_digest_date', today_str)

    async def on_channel_message(self, m):
        chat_obj = getattr(m, 'chat', None)
        cid = getattr(chat_obj, 'id', None) or self.channel
        if not self.db.is_club_channel(cid, default_channel=self.channel):
            return
        user = getattr(m, 'from_user', None)
        if not user or getattr(user, 'is_bot', False) or getattr(m, 'sender_chat', None):
            return
        uid = user.id
        if uid == self.admin:
            return
        t = now()
        if self.db.can_access_channel(uid, cid, admin=self.admin, default_channel=self.channel, at=t):
            return
        try:
            member = await self.bot.get_chat_member(cid, uid)
            if member.status in {ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR}:
                return
        except TelegramAPIError:
            pass
        allowed = await asyncio.to_thread(self.db.reserve_stowaway_alert, uid, t)
        if not allowed:
            return
        await asyncio.to_thread(self.db.save_user_profile, user, t)
        ch_title = getattr(chat_obj, 'title', None) or f'ID {cid}'
        await self.notify(
            f'🕵️ Участник без подписки в закрытом чате «{ch_title}»!\n\n{profile(user)}\n\n'
            'Он написал сообщение в чате, но активного доступа к этому ресурсу в боте нет.',
            reply_markup=keyboard(
                [('🛡 В белый список', f'a:wl_grant:{uid}'), ('➕ +30 дн.', f'a:quick_grant:{uid},30')],
                [('🚫 Кикнуть из чата', f'a:kick_stowaway:{uid},{cid}'), ('👤 Карточка', f'a:person:{uid}')],
            ),
        )

    async def on_member_joined(self, uid):
        text = (self.setting_text('onboarding') or '').strip()
        if not text:
            return
        with suppress(TelegramAPIError):
            await self.bot.send_message(uid, text, reply_markup=keyboard(MENU_HOME))

    async def on_membership_expired(self, uid):
        with suppress(TelegramAPIError):
            await self.bot.send_message(
                uid,
                '⏳ Срок вашей подписки завершился — доступ к закрытому чату приостановлен.\n\n'
                'Вы можете продлить подписку в 1 клик и сразу вернуться обратно:',
                reply_markup=self._renewal_markup(uid),
            )

    def home_keyboard(self):
        rows = [[(self.setting_text('menu_plans'), 'u:plans'), (self.setting_text('menu_access'), 'u:access')],
                [(self.setting_text('menu_support'), 'u:support')]]
        if self.db.has_terminal_trades():
            rows.append([('📊 Результаты сделок клуба (Live)', 'u:live_results')])
        if self.db.has_showcase_slides():
            rows.append([(self.setting_text('menu_showcase'), 'u:showcase:0')])
        if self.setting_text('faq'):
            rows.append([(self.setting_text('faq_label'), 'u:faq')])
        return keyboard(*rows)

    async def panel(self, m, text, rows=None, *, edit=True, markup=None, html=False):
        kb = markup if markup is not None else keyboard(*rows) if rows else None

        async def _edit_panel():
            edit_started = time.perf_counter()
            try:
                result = await m.edit_text(
                    text,
                    reply_markup=kb,
                    parse_mode='HTML' if html else None,
                    link_preview_options=LinkPreviewOptions(is_disabled=True),
                )
            except Exception as exc:
                elapsed_ms = (time.perf_counter() - edit_started) * 1000.0
                log = UI_LOG.info if elapsed_ms >= 250.0 else UI_LOG.debug
                log('telegram panel edit failed elapsed_ms=%.1f error=%s', elapsed_ms, type(exc).__name__)
                raise
            elapsed_ms = (time.perf_counter() - edit_started) * 1000.0
            log = UI_LOG.info if elapsed_ms >= 250.0 else UI_LOG.debug
            log('telegram panel edit elapsed_ms=%.1f', elapsed_ms)
            return result

        if edit:
            nav = _NAV_CTX.get()
            if nav is not None:
                key, seq = nav
                if getattr(m, 'message_id', None) == key[1] and self._panel_seq.get(key, 0) > seq:
                    return m
            if getattr(m, 'photo', None) or getattr(m, 'document', None):
                if hasattr(m, 'delete'):
                    with suppress(TelegramAPIError):
                        await m.delete()
            else:
                try:
                    return await _edit_panel()
                except TelegramRetryAfter as exc:
                    if exc.retry_after <= 2:
                        await asyncio.sleep(exc.retry_after)
                        if nav is not None and self._panel_seq.get(nav[0], 0) > nav[1]:
                            return m
                        with suppress(TelegramAPIError):
                            return await _edit_panel()
                    return m
                except TelegramBadRequest as exc:
                    low = str(exc).lower()
                    if 'message is not modified' in low:
                        return m
                    if 'message to edit not found' not in low and "message can't be edited" not in low:
                        LOG.warning('Не удалось обновить панель: %s', exc)
                        return m
        return await m.answer(text, reply_markup=kb, parse_mode='HTML' if html else None,
                              link_preview_options=LinkPreviewOptions(is_disabled=True))

    async def user_showcase(self, m, idx: int):
        slides = await asyncio.to_thread(self.db.list_showcase_slides)
        if not slides:
            return await self.panel(m, 'Слайды результатов пока не добавлены.', [MENU_HOME])
        pos = idx % len(slides)
        s = slides[pos]
        caption = f'📊 Результаты и отзывы · {pos + 1} из {len(slides)}'
        if s['caption']:
            caption += f'\n\n{s["caption"]}'
        rows = []
        if len(slides) > 1:
            rows.append([('‹ Пред.', f'u:showcase:{(pos - 1) % len(slides)}'),
                         ('След. ›', f'u:showcase:{(pos + 1) % len(slides)}')])
        rows.append([('🔥 Вступить в клуб', 'u:plans')])
        rows.append(MENU_HOME)
        kb = keyboard(*rows)
        if s['media_type'] == 'photo':
            if getattr(m, 'photo', None) and hasattr(m, 'edit_media'):
                with suppress(TelegramAPIError):
                    return await m.edit_media(InputMediaPhoto(media=s['file_id'], caption=caption), reply_markup=kb)
            if hasattr(m, 'answer_photo'):
                try:
                    sent = await m.answer_photo(s['file_id'], caption=caption, reply_markup=kb)
                    if hasattr(m, 'delete'):
                        with suppress(TelegramAPIError):
                            await m.delete()
                    return sent
                except TelegramAPIError:
                    return await self.panel(m, caption, rows, edit=True)
        if hasattr(m, 'answer_document'):
            try:
                sent = await m.answer_document(s['file_id'], caption=caption, reply_markup=kb)
                if hasattr(m, 'delete'):
                    with suppress(TelegramAPIError):
                        await m.delete()
                return sent
            except TelegramAPIError:
                return await self.panel(m, caption, rows, edit=True)
        return await self.panel(m, caption, rows, edit=False)

    def rate(self, ident, active=False):
        return self.db.one('''SELECT p.*, COALESCE(d.description, '') AS description,
            COALESCE(e.old_price, 0) AS old_price
            FROM plans p LEFT JOIN plan_details d ON d.plan_id=p.id
            LEFT JOIN plan_extras e ON e.plan_id=p.id
            WHERE p.id=? AND (?=0 OR p.enabled=1)''',
            ident, int(active))

    async def start(self, m, command=None):
        uid = m.from_user.id
        t = now()
        self.db.start(uid, t)
        self.db.save_user_profile(m.from_user, t)
        payload = (getattr(command, 'args', None) or '')
        src_note = ''
        if payload.startswith('ref_'):
            inviter_id = decimal(payload[4:], 16)
            if inviter_id:
                self.db.register_referral(uid, inviter_id, t)
        elif payload.startswith('src_'):
            slug = payload[4:].strip()
            if slug:
                self.db.register_user_source(uid, slug, t)
                src_note = f'\nИсточник (UTM): {slug[:32]}'
        elif payload.startswith('gift_'):
            gift_tok = payload[5:].strip()
            if uid == self.admin:
                g = self.db.get_gift_link(gift_tok)
                info_str = f'{format_days(g["days"])}' if g and not g['claimed_by'] else 'уже использована или не найдена'
                await self.show_home(m, edit=False)
                return await m.answer(
                    f'🎁 Это ваша подарочная ссылка ({info_str}).\n'
                    'Перешлите её получателю — владелец сам её не расходует.',
                )
            async with self.access_lock:
                res = await asyncio.to_thread(self.db.redeem_gift_link, uid, gift_tok, t)
                if res:
                    self.expiry_changed.set()
            if res:
                note_msg = f'\nКомментарий: {res["note"]}' if res['note'] else ''
                await m.answer(
                    f'🎉 Подарочный сертификат активирован!\n\n'
                    f'Вам начислен доступ: {format_days(res["days"])} (до {utc(res["until"])}).{note_msg}',
                )
                note = await self.notify(
                    f'🎁 Активирована подарочная ссылка (+{format_days(res["days"])})\n\n{profile(m.from_user)}',
                    reply_markup=keyboard([('👤 Открыть карточку', f'a:person:{uid}')]),
                )
                if note:
                    self.remember(note.message_id, uid)
                return await self.access(uid)
            await m.answer('⚠️ Эта подарочная ссылка уже была использована или недействительна.')
        if uid != self.admin:
            count = self.db.one('SELECT starts FROM users WHERE id=?', uid)['starts']
            note = await self.notify(f'👋 Запуск бота №{count}{src_note}\n\n{profile(m.from_user)}',
                                     reply_markup=keyboard([('👤 Открыть карточку', f'a:person:{uid}')]))
            if note:
                self.remember(note.message_id, uid)
        cover = self.db.get('welcome_photo')
        if cover:
            with suppress(TelegramAPIError):
                if cover.startswith('doc:') and hasattr(m, 'answer_document'):
                    await m.answer_document(cover[4:])
                elif hasattr(m, 'answer_photo'):
                    await m.answer_photo(cover)
        await self.show_home(m, edit=False)
        if payload.startswith('plan_'):
            ident = decimal(payload[5:], 10)
            if ident:
                await self.user_plan(m, ident, edit=False, uid=uid)
        elif payload in {'results', 'promo_case'}:
            if payload == 'promo_case':
                self.db.register_user_source(uid, 'promo_case', t)
            await self.live_results_showcase_panel(m, uid)
        elif payload.startswith('term_'):
            raw_slug = payload[5:]
            sym_part, _, tf_part = raw_slug.partition('__')
            # Restore exchange prefix accurately, including multi-segment CRYPTO_FUT_BTCUSDT -> CRYPTO_FUT:BTCUSDT
            up_sym = sym_part.upper()
            if ':' in sym_part:
                sym_clean = up_sym
            elif up_sym.startswith('CRYPTO_FUT_') and len(sym_part) > 11:
                sym_clean = f'CRYPTO_FUT:{up_sym[11:]}'
            elif '_' in sym_part:
                pfx, _, rest = up_sym.partition('_')
                sym_clean = f'{pfx}:{rest}'
            else:
                sym_clean = up_sym
            await self.terminal_panel(m, uid, owner_mode=(uid == self.admin), symbol=sym_clean, tf=tf_part or '1H', edit=False)

    async def show_home(self, m, *, edit=True, preview=False):
        headline, sep, intro = self.setting_text('welcome').partition('\n')
        text = f'<b>{escape(headline)}</b>' + ('\n\n' + escape(intro.strip()) if sep and intro.strip() else '')
        if preview:
            text = '👁 Предпросмотр главного меню\n\n' + text
            rows = self.home_keyboard().inline_keyboard + [[InlineKeyboardButton(text='‹ Управление', callback_data='a:home')]]
            markup = InlineKeyboardMarkup(inline_keyboard=rows)
        else:
            markup = self.home_keyboard()
        return await self.panel(m, text, edit=edit, markup=markup, html=True)

    async def user_plan(self, m, ident, *, edit=True, uid=0):
        p = self.rate(ident, active=True)
        if not p:
            return await self.panel(m, 'Этот тариф сейчас недоступен.', [[('‹ Тарифы', 'u:plans')], MENU_HOME], edit=edit)
        description = f'\n\n{escape(p["description"])}' if p['description'] else ''
        old_p = p['old_price'] or 0
        loy_pct = self.db.user_loyalty_discount(uid) if uid and p['stars'] else 0
        wb_pct = self.db.user_winback_discount(uid) if uid and p['stars'] else 0
        if p['stars'] and wb_pct > loy_pct:
            wb_price = max(1, (p['stars'] * (100 - wb_pct) + 50) // 100)
            price_line = (f'<b>Стоимость:</b> <s>{p["stars"]} ₽</s> <b>{wb_price} ₽</b> '
                          f'<i>(🎁 персональная скидка 24ч · −{wb_pct}%)</i>\n')
        elif p['stars'] and loy_pct > 0:
            loy_price = max(1, (p['stars'] * (100 - loy_pct) + 50) // 100)
            price_line = (f'<b>Стоимость:</b> <s>{p["stars"]} ₽</s> <b>{loy_price} ₽</b> '
                          f'<i>(🔥 ваша скидка продления −{loy_pct}%)</i>\n')
        elif p['stars'] and old_p > p['stars']:
            disc = round((old_p - p['stars']) * 100 / old_p)
            price_line = f'<b>Стоимость:</b> <s>{old_p} ₽</s> <b>{p["stars"]} ₽</b> <i>(выгода {old_p - p["stars"]} ₽ · −{disc}%)</i>\n'
        elif p['stars']:
            price_line = f'<b>Стоимость:</b> {p["stars"]} ₽\n'
        else:
            price_line = ''
        plan_chs = self.db.get_plan_channels(ident, default_channel=self.channel, default_title=self.setting_text('resource_label'))
        all_chs = self.db.list_club_channels(default_channel=self.channel, default_title=self.setting_text('resource_label'))
        if not plan_chs:
            res_lines = '• 📈 Приватный веб-терминал графиков (без чатов)'
        elif len(all_chs) <= 1 and len(plan_chs) == 1 and int(plan_chs[0]['chat_id']) == self.channel:
            res_lines = f'• {escape(self.setting_text("resource_label"))}'
        else:
            res_lines = '\n'.join(f'• 📺 {escape(c["title"])}' for c in plan_chs)
            res_lines += '\n• 📈 Приватный веб-терминал графиков'
        card = (f'<b>Вариант доступа: {escape(p["title"])}</b>\n'
                f'<b>Срок:</b> {format_days(p["days"])}\n'
                f'{price_line}\n'
                f'<b>Вы получите доступ к:</b>\n{res_lines}'
                f'{description}\n\n<b>Оплата по реквизитам</b>\n'
                'Переведите сумму по реквизитам и отправьте скриншот чека на проверку владельцу '
                '(без скриншота заявка не отправляется).')
        rows = [[('💳 Оплатить по реквизитам', f'u:request:{ident}')]]
        if p['stars']:
            rows.append([('🎟 Ввести промокод', f'u:promo:{ident}'), ('🎁 Реф-код друга', f'u:ref_enter:{ident}')])
            rows.append([('‹ Назад', 'u:plans')])
        else:
            rows.append([('‹ Назад', 'u:plans')])
        return await self.panel(m, card, rows, edit=edit, html=True)

    async def _apply_manual_ref_code_reply(self, m, uid: int, raw_text: str, plan_id: int = 0):
        status, info = await asyncio.to_thread(self.db.bind_referral_code, uid, raw_text, now())
        back_btn = [('💳 Перейти к оплате', f'u:request:{plan_id}')] if plan_id else [('📋 Варианты доступа', 'u:plans')]
        if status == 'ok':
            self.db.clear_user_state(uid)
            inv_id = (info or {}).get('inviter_id')
            b_days = (info or {}).get('bonus_days', 7)
            return await m.answer(
                f'🎉 Реф-код друга ({inv_id}) успешно привязан!\n'
                f'После подтверждения вашей первой оплаты пригласивший друг автоматически получит +{b_days} дн. к подписке.',
                reply_markup=keyboard(back_btn, MENU_HOME),
            )
        if status == 'already_same':
            self.db.clear_user_state(uid)
            return await m.answer('✅ Этот реф-код друга уже привязан к вашему профилю.', reply_markup=keyboard(back_btn, MENU_HOME))
        err_msg = {
            'invalid': '⚠️ Введите числовой код друга с карточки (например: 1714890961 или ref_1714890961).',
            'self': '⚠️ Нельзя указать собственный реферальный код.',
            'not_found': '⚠️ Участник с таким реф-кодом не найден. Проверьте цифры на карточке друга.',
            'already_member': 'ℹ️ Реферальный код друга можно привязать только новым участникам до первой оплаты подписки.',
            'already_bound': f'ℹ️ К вашему профилю уже привязан реф-код друга ({(info or {}).get("inviter_id", "")}).',
        }.get(status, '⚠️ Не удалось привязать реферальный код.')
        return await m.answer(err_msg, reply_markup=keyboard(back_btn, MENU_HOME))

    async def ref_command(self, m):
        uid = m.from_user.id
        await asyncio.to_thread(self.db.save_user_profile, m.from_user, now())
        raw_txt = (getattr(m, 'text', None) or '').strip()
        _, _, arg_part = raw_txt.partition(' ')
        if arg_part.strip():
            return await self._apply_manual_ref_code_reply(m, uid, arg_part.strip(), 0)
        self.db.set_user_state(uid, 'ref_code', 0)
        return await self.panel(
            m,
            '🎁 <b>ВВЕСТИ РЕФ-КОД ДРУГА</b>\n\n'
            'Отправьте одним сообщением цифровой код с карточки друга (например: <code>1714890961</code> или <code>ref_1714890961</code>), '
            'либо просто перейдите по его ссылке <code>t.me/...?start=ref_...</code>.',
            [[('🤝 Моя партнёрская ссылка', 'u:referral')], MENU_HOME],
            edit=False,
            html=True,
        )

    async def relay(self, m):
        uid = m.from_user.id
        self.db.save_user_profile(m.from_user, now())
        has_media = bool(getattr(m, 'photo', None) or getattr(m, 'document', None))
        if has_media:
            self.db.clear_user_state(uid)
            draft = self.db.get_payment_draft(uid)
            open_req = self.db.one("SELECT * FROM access_requests WHERE uid=? AND status='pending'", uid)
            if draft or open_req:
                return await self.handle_payment_screenshot(m)
            return await super().relay(m)
        state_row = self.db.get_user_state(uid)
        text = (getattr(m, 'text', None) or '').strip()
        if state_row and state_row['state'] == 'ref_code' and text:
            return await self._apply_manual_ref_code_reply(m, uid, text, int(state_row['plan_id'] or 0))
        if state_row and state_row['state'] == 'promo' and text:
            plan_id = state_row['plan_id']
            # Smart UX: if newcomer pasted ref_1714890961 or ?start=ref_... into Promo box, bind referral code seamlessly!
            low_t = text.lower()
            if low_t.startswith('ref_') or 'start=ref_' in low_t:
                return await self._apply_manual_ref_code_reply(m, uid, text, int(plan_id or 0))
            status, promo = await asyncio.to_thread(self.db.apply_user_promo, uid, text, now())
            back_btn = [('💳 Перейти к оплате', f'u:request:{plan_id}')] if plan_id else [('📋 Варианты доступа', 'u:plans')]
            if status == 'ok':
                self.db.clear_user_state(uid)
                return await m.answer(
                    f'✅ Промокод {promo["code"]} применён! Скидка −{promo["discount_pct"]}%.\n'
                    'Сумма к оплате пересчитана.',
                    reply_markup=keyboard(back_btn, MENU_HOME),
                )
            msg = {
                'already_used': 'Вы уже использовали этот промокод ранее.',
                'exhausted': 'Лимит активаций этого промокода исчерпан.',
                'not_found': 'Промокод не найден или неактивен. Проверьте написание или продолжите без промокода.',
            }[status]
            return await m.answer(msg, reply_markup=keyboard(back_btn, MENU_HOME))
        draft = self.db.get_payment_draft(uid)
        await super().relay(m)
        if draft:
            return await m.answer(
                '⚠️ Без скриншота или PDF-чека заявка на проверку не отправляется!\n\n'
                'Нажмите на скрепку 📎 и прикрепите фотографию или PDF-файл квитанции прямо в этот чат.',
                reply_markup=keyboard([('💳 Показать реквизиты', f'u:request:{draft["plan_id"]}')], MENU_HOME),
            )

    async def inspect_receipt_file(self, m, file_id: str, media_type: str, expected_price: int):
        obj = m.photo[-1] if getattr(m, 'photo', None) else getattr(m, 'document', None)
        file_unique_id = getattr(obj, 'file_unique_id', None) or file_id or ''
        file_size = getattr(obj, 'file_size', 0) or 0
        raw_bytes = getattr(obj, 'raw_bytes', None)
        if raw_bytes is None and file_id and (not isinstance(file_size, int) or file_size <= 10 * 1024 * 1024):
            try:
                f_info = await self.bot.get_file(file_id)
                f_path = getattr(f_info, 'file_path', None)
                if isinstance(f_path, str) and f_path:
                    buf = io.BytesIO()
                    await self.bot.download_file(f_path, destination=buf)
                    raw_bytes = buf.getvalue()
            except Exception:
                raw_bytes = None
        sha256_hex = hashlib.sha256(raw_bytes).hexdigest() if isinstance(raw_bytes, (bytes, bytearray)) and raw_bytes else ''
        pdf_status = ''
        if media_type == 'document' and isinstance(raw_bytes, (bytes, bytearray)) and raw_bytes:
            pdf_status = await asyncio.to_thread(check_pdf_amount, bytes(raw_bytes), expected_price)
        return file_unique_id, sha256_hex, pdf_status

    async def handle_payment_screenshot(self, m):
        uid = m.from_user.id
        file_id = ''
        media_type = 'photo'
        if getattr(m, 'photo', None):
            last_photo = m.photo[-1]
            file_id = getattr(last_photo, 'file_id', 'photo_attachment')
            media_type = 'photo'
        elif getattr(m, 'document', None):
            file_id = getattr(m.document, 'file_id', 'doc_attachment')
            media_type = 'document'
        caption = getattr(m, 'caption', None) or getattr(m, 'text', None) or ''
        sent_mid = 0
        try:
            sent = await self.bot.forward_message(self.admin, m.chat.id, m.message_id)
            sent_mid = getattr(sent, 'message_id', 0) or 0
        except TelegramAPIError:
            try:
                sent = await self.bot.copy_message(self.admin, m.chat.id, m.message_id)
                sent_mid = getattr(sent, 'message_id', 0) or 0
            except TelegramAPIError as exc:
                LOG.warning('Не удалось переслать скриншот %s: %s', m.message_id, type(exc).__name__)
        if sent_mid:
            self.remember(sent_mid, uid)
        t_now = now()
        state, item = await asyncio.to_thread(
            self.db.attach_payment_screenshot, uid, file_id, media_type, sent_mid, caption, t_now
        )
        if not item:
            return await m.answer(
                'Не удалось создать заявку на проверку. Если предыдущая заявка была отклонена, повторить можно через сутки.',
                reply_markup=keyboard([('📋 Варианты доступа', 'u:plans')], MENU_HOME),
            )
        ident = item['id']
        shot = self.db.get_request_screenshot(ident)
        rp = self.db.one('SELECT code FROM request_promos WHERE request_id=?', ident)
        price = shot['price'] if shot else 0
        fuid, sha256_hex, pdf_status = await self.inspect_receipt_file(m, file_id, media_type, price)
        dup = await asyncio.to_thread(
            self.db.save_receipt_fingerprint, ident, uid, fuid, sha256_hex, pdf_status, t_now
        )
        price_str = f' · {price} ₽' if price else ''
        promo_str = f' (промокод {rp["code"]})' if rp else ''
        comment_str = f'\nКомментарий: {caption[:200]}' if caption else ''
        extra_checks = []
        if dup:
            extra_checks.append(f'🚨 ВНИМАНИЕ: этот чек уже присылали ранее в заявке #{dup["request_id"]} (ID {dup["uid"]})!')
        pdf_line = format_pdf_status(pdf_status, price)
        if pdf_line:
            extra_checks.append(pdf_line)
        checks_block = ('\n\n' + '\n'.join(extra_checks)) if extra_checks else ''
        notice = await self.notify(
            f'🧾 Скриншот на проверку · Заявка #{ident}\n\n'
            f'{item["title"]} · {format_days(item["days"])}{price_str}{promo_str}{comment_str}{checks_block}\n\n{profile(m.from_user)}',
            reply_markup=keyboard(
                [('✅ Подтвердить оплату', f'a:request_approve:{ident}'),
                 ('🔄 Переслать чек', f'a:request_reask:{ident}')],
                [('✖️ Отклонить', f'a:request_deny:{ident}'),
                 ('📥 Очередь', 'a:requests:0')],
            ),
        )
        if notice:
            self.remember(notice.message_id, uid)
        return await m.answer(
            f'🧾 Скриншот получен и прикреплён к заявке #{ident}!\n\n'
            f'Тариф: {item["title"]} · {format_days(item["days"])}{price_str}{promo_str}\n'
            f'Статус: На проверке у владельца.\n\n'
            'Как только оплата будет проверена, бот пришлёт уведомление и откроет доступ к закрытому чату.',
            reply_markup=keyboard([('📨 Статус заявки', 'u:request_status')], MENU_HOME),
        )

    async def user_button(self, q):
        callback_started = time.perf_counter()
        act, _, arg = q.data[2:].partition(':')
        if act == 'announcement_off':
            await safe_answer(q)
            with suppress(TelegramAPIError):
                await q.message.edit_reply_markup(reply_markup=None)
            return
        if act not in {'home', 'plans', 'open', 'faq', 'news', 'news_on', 'news_off', 'trial', 'trial_yes', 'support',
                       'access', 'enter', 'renew', 'payments', 'payment_help', 'reminders', 'remind_on', 'remind_off', 'data',
                       'request', 'request_status', 'request_yes', 'cancel_draft', 'promo', 'promo_clear', 'referral', 'ref_enter', 'showcase',
                       'freeze', 'freeze_yes', 'unfreeze', 'churn',
                       'terminal', 'terminal_trial', 'terminal_rotate', 'terminal_sym', 'terminal_alerts', 'del_alert', 'terminal_trades', 'live_results'}:
            return await super().user_button(q)

        ack_started = time.perf_counter()
        if act == 'request_yes':
            await safe_answer(
                q,
                '⚠️ Без скриншота чека заявка не отправляется! Прикрепите фото или PDF-файл чека прямо в этот чат.',
                show_alert=True,
            )
        else:
            await safe_answer(q)
        ack_ms = (time.perf_counter() - ack_started) * 1000.0
        m, uid = q.message, q.from_user.id
        self._schedule_profile_save(q.from_user)
        nav_tok = self._mark_panel_click(m)
        dispatch_started = time.perf_counter()
        try:
            if act == 'request_yes':
                return await self.request_panel(q, act, decimal(arg, 10), callback_answered=True)
            return await self._dispatch_user_button(q, m, uid, act, arg)
        finally:
            dispatch_ms = (time.perf_counter() - dispatch_started) * 1000.0
            if nav_tok is not None:
                _NAV_CTX.reset(nav_tok)
            total_ms = (time.perf_counter() - callback_started) * 1000.0
            log = UI_LOG.info if total_ms >= 250.0 or ack_ms >= 150.0 else UI_LOG.debug
            log(
                'telegram callback user action=%s ack_ms=%.1f dispatch_ms=%.1f total_ms=%.1f',
                act, ack_ms, dispatch_ms, total_ms,
            )

    async def _dispatch_user_button(self, q, m, uid, act, arg):
        if act == 'terminal':
            return await self.terminal_panel(m, uid, owner_mode=(uid == self.admin), rotate=False)
        if act == 'terminal_trial':
            t_now = now()
            if hasattr(self.db, 'activate_terminal_trial'):
                await asyncio.to_thread(self.db.activate_terminal_trial, uid, self.admin, t_now)
            return await self.terminal_panel(m, uid, owner_mode=(uid == self.admin), rotate=False)
        if act == 'terminal_rotate':
            return await self.terminal_panel(m, uid, owner_mode=(uid == self.admin), rotate=True)
        if act == 'terminal_sym':
            sym, _, tf_val = (arg or '').partition(',')
            return await self.terminal_panel(m, uid, owner_mode=(uid == self.admin), symbol=sym, tf=tf_val or '1H')
        if act == 'terminal_alerts':
            return await self.terminal_alerts_panel(m, uid)
        if act == 'del_alert':
            aid = decimal(arg, 10) or 0
            if aid:
                await asyncio.to_thread(self.db.delete_terminal_alert, uid, aid, uid == self.admin)
            return await self.terminal_alerts_panel(m, uid)
        if act == 'terminal_trades':
            return await self.terminal_trades_panel(m, uid)
        if act == 'live_results':
            return await self.live_results_showcase_panel(m, uid)
        if act == 'showcase':
            return await self.user_showcase(m, decimal(arg, 6) or 0)
        if act == 'churn':
            res = await asyncio.to_thread(
                self.db.record_churn_answer, uid, arg, self.winback_discount_pct(), now()
            )
            if res and res['winback_pct'] > 0:
                return await self.panel(
                    m,
                    f'🤝 Спасибо за честный ответ!\n\n'
                    f'Специально для вас мы открыли разовую персональную скидку −{res["winback_pct"]}% на любой тариф — '
                    'она действует 24 часа и уже автоматически применена к ценам:',
                    [[(f'🔥 Выбрать тариф со скидкой −{res["winback_pct"]}%', 'u:plans')], MENU_HOME],
                )
            extra_hint = ''
            if arg == 'time' and self.freeze_max_days() > 0:
                extra_hint = f'\n\n💡 Кстати: в клубе доступна честная заморозка подписки до {self.freeze_max_days()} дн. на время отпуска или дел.'
            return await self.panel(
                m,
                '🙏 Спасибо за обратную связь! Мы обязательно учтём ваш ответ. '
                'Будем рады видеть вас снова в клубе в любое удобное время!' + extra_hint,
                [[('📋 Варианты доступа', 'u:plans')], MENU_HOME],
            )
        if act == 'freeze':
            st, info = self.db.can_freeze_membership(uid, now())
            if st != 'ok':
                reasons = {
                    'already_frozen': 'Ваша подписка уже заморожена.',
                    'whitelisted': 'У вас постоянный доступ из белого списка — заморозка не требуется.',
                    'disabled': 'Заморозка подписки сейчас отключена владельцем.',
                    'no_active': 'Заморозка доступна только для активной подписки.',
                    'forever': 'Для бессрочного доступа «Навсегда» заморозка не требуется.',
                    'too_short': 'Заморозка доступна, когда до конца подписки остаётся больше 24 часов.',
                    'already_used': 'Заморозку можно использовать 1 раз за оплаченный период.',
                }
                return await self.panel(m, '❄️ ' + reasons.get(st, 'Заморозка недоступна.'), [[('‹ Мой доступ', 'u:access')], MENU_HOME])
            rem_days = max(1, (info['remaining_sec'] + 43200) // DAY)
            return await self.panel(
                m,
                f'❄️ ЗАМОРОЗКА ПОДПИСКИ (до {info["max_days"]} дн.)\n\n'
                f'Сохраняемый остаток: ~{rem_days} дн.\n\n'
                '⚠️ Обратите внимание:\n'
                '• В момент заморозки бот СРАЗУ временно закроет доступ и исключит вас из закрытого чата на время паузы.\n'
                '• Ваш оплаченный остаток сохранится до секунды — когда вернётесь и нажмёте «☀️ Разморозить», бот сразу впустит вас обратно в чат.\n'
                f'• Заморозка доступна 1 раз за оплаченный период (через {info["max_days"]} дн. разморозится автоматически).',
                [
                    [('❄️ Подтвердить заморозку (выйти на паузу)', 'u:freeze_yes')],
                    [('‹ Мой доступ', 'u:access')],
                ],
            )
        if act == 'freeze_yes':
            async with self.access_lock:
                t_now = now()
                st, info = self.db.can_freeze_membership(uid, t_now)
                if st != 'ok':
                    return await self.panel(m, '❄️ Заморозка недоступна или уже была использована.', [[('‹ Мой доступ', 'u:access')], MENU_HOME])
                if uid != self.admin:
                    club_cids = [int(c['chat_id']) for c in self.db.list_club_channels(default_channel=self.channel)]
                    for cid in club_cids:
                        try:
                            me = await self.bot.get_chat_member(cid, uid)
                            if is_member(me):
                                if me.status in {ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR}:
                                    if cid == self.channel:
                                        return await self.panel(
                                            m,
                                            '⚠️ Администратора закрытого чата нельзя временно исключить — заморозка не требуется.',
                                            [[('‹ Мой доступ', 'u:access')], MENU_HOME],
                                        )
                                    continue
                                await self.bot.ban_chat_member(cid, uid)
                                with suppress(TelegramAPIError):
                                    await self.bot.unban_chat_member(cid, uid, only_if_banned=True)
                        except TelegramAPIError:
                            if cid == self.channel:
                                return await self.panel(
                                    m,
                                    '⚠️ Не удалось временно приостановить участие в закрытом чате. Попробуйте чуть позже.',
                                    [[('‹ Мой доступ', 'u:access')], MENU_HOME],
                                )
                fr = await asyncio.to_thread(self.db.freeze_membership, uid, info['max_days'], t_now)
                if fr:
                    self.expiry_changed.set()
            if not fr:
                return await self.panel(m, '❄️ Не удалось включить заморозку.', [[('‹ Мой доступ', 'u:access')], MENU_HOME])
            return await self.panel(
                m,
                f'❄️ Подписка поставлена на паузу!\n\n'
                'Участие в закрытом чате временно приостановлено, а ваш остаток дней полностью сохранён '
                f'(авто-разморозка не позднее {utc(fr["max_until"])}).\n\n'
                'Когда будете готовы вернуться в клуб — нажмите кнопку ниже:',
                [[('☀️ Разморозить и войти в чат', 'u:unfreeze')], MENU_HOME],
            )
        if act == 'unfreeze':
            async with self.access_lock:
                res = await asyncio.to_thread(self.db.unfreeze_membership, uid, now(), auto=False)
                if res:
                    self.expiry_changed.set()
            if not res:
                return await self.panel(m, 'Активной заморозки нет.', [[('‹ Мой доступ', 'u:access')], MENU_HOME])
            await self.panel(
                m,
                f'☀️ Подписка разморожена!\nВаш доступ снова активен до {utc(res["until"])}.',
                [[('🔐 Открыть мой доступ', 'u:access')], MENU_HOME],
            )
            return await self.access(uid, '☀️ С возвращением! ')
        if act == 'home':
            self.db.clear_user_state(uid)
            return await self.show_home(m)
        if act == 'cancel_draft':
            self.db.clear_user_state(uid)
            self.db.clear_payment_draft(uid)
            return await self.panel(m, 'Оформление оплаты отменено.', [[('📋 Варианты доступа', 'u:plans')], MENU_HOME])
        if act == 'promo':
            pid = decimal(arg, 10) or 0
            self.db.set_user_state(uid, 'promo', pid)
            back = [('‹ Назад к оплате', f'u:request:{pid}')] if pid else [('‹ Тарифы', 'u:plans')]
            return await self.panel(m, '🎟 ВВЕСТИ ПРОМОКОД\n\nОтправьте промокод одним текстовым сообщением в этот чат.',
                                    [back, MENU_HOME])
        if act == 'promo_clear':
            pid = decimal(arg, 10) or 0
            self.db.clear_user_state(uid)
            self.db.clear_user_promo(uid)
            if pid:
                return await self.request_panel(q, 'request', pid)
            return await self.panel(m, 'Промокод сброшен.', [[('📋 Варианты доступа', 'u:plans')], MENU_HOME])
        if act == 'ref_enter':
            pid = decimal(arg, 10) or 0
            self.db.set_user_state(uid, 'ref_code', pid)
            back = [('‹ Назад к оплате', f'u:request:{pid}')] if pid else [('‹ Партнёрская программа', 'u:referral')]
            return await self.panel(
                m,
                '🎁 <b>ВВЕСТИ РЕФ-КОД ДРУГА</b>\n\n'
                'Отправьте одним сообщением цифровой код друга с его PnL-карточки '
                '(например: <code>1714890961</code> или <code>ref_1714890961</code>).\n\n'
                '<i>💡 Если вы переходили сразу по реферальной ссылке друга <code>t.me/...?start=ref_...</code>, код уже привязался автоматически!</i>',
                [back, MENU_HOME],
                html=True,
            )
        if act == 'referral':
            bonus = self.referral_bonus_days()
            username = await self.bot_username()
            link = f'https://t.me/{username}?start=ref_{uid}' if username else '—'
            stats = await asyncio.to_thread(self.db.referral_stats, uid)
            bound = await asyncio.to_thread(self.db.get_bound_referrer, uid) if hasattr(self.db, 'get_bound_referrer') else None
            bound_line = f'\n🤝 <i>Привязан код пригласившего друга:</i> <code>{bound["inviter_id"]}</code>\n' if bound else ''
            ref_kb = []
            if not bound:
                ref_kb.append([('🎁 У меня есть реф-код друга', 'u:ref_enter:0')])
            ref_kb.append([('‹ Мой доступ', 'u:access')])
            ref_kb.append(MENU_HOME)
            return await self.panel(
                m,
                f'🤝 <b>ПАРТНЁРСКАЯ ПРОГРАММА</b>\n\n'
                f'Ваша личная ссылка для приглашения:\n<code>{escape(link)}</code>\n'
                f'Ваш цифровой реф-код (на PnL-карточках): <code>{uid}</code>\n\n'
                f'🎁 Бонус за первую оплату друга: <b>+{bonus} дн.</b> к вашей подписке.\n'
                f'<i>Как другу активировать код с картинки: нажать на ссылку ИЛИ ввести код кнопкой «🎁 Реф-код друга» при выборе тарифа (либо командой <code>/ref {uid}</code>).</i>\n'
                f'{bound_line}\n'
                f'Переходов / привязок: {stats["invited"]}\n'
                f'Оплатили подписку: {stats["paid_referrals"]}\n'
                f'Начислено бонусных дней: {stats["bonus_days"]}',
                ref_kb,
                html=True,
            )
        if act in {'request', 'request_status'}:
            return await self.request_panel(q, act, decimal(arg, 10))
        if act == 'access':
            def _fetch_user_access():
                t_cur = now()
                r_m = self.db.one('SELECT until FROM memberships WHERE uid=?', uid)
                fr_m = self.db.get_freeze(uid)
                wl_m = self.db.is_whitelisted(uid)
                can_fr = self.db.can_freeze_membership(uid, t_cur)[0] == 'ok' if (r_m and r_m['until'] > t_cur and not fr_m and not wl_m) else False
                has_pay = bool(self.db.one('''SELECT 1 FROM payments p JOIN orders o ON o.token=p.token
                    WHERE o.uid=? AND p.stats_excluded=0 LIMIT 1''', uid))
                return r_m, fr_m, wl_m, can_fr, has_pay

            row, freeze, whitelisted, can_fr, has_pay = await asyncio.to_thread(_fetch_user_access)
            active = bool(row and row['until'] > now())
            rows = []
            if freeze:
                rem_days = max(1, (freeze['remaining_sec'] + 43200) // DAY)
                status = (
                    f'❄️ На паузе (сохранено ~{rem_days} дн. · авто-разморозка {utc(freeze["max_until"])})\n'
                    'На время заморозки вход в закрытый чат закрыт.'
                )
                rows.append([('☀️ Разморозить и войти в чат', 'u:unfreeze')])
            elif active:
                status = f'✅ Действует до {utc(row["until"])}'
                rows.append([('🔐 Войти в закрытый чат', 'u:enter')])
                rows.append([('📈 Терминал графиков (MOEX & Crypto)', 'u:terminal')])
                if can_fr:
                    rows.append([('❄️ Заморозить подписку', 'u:freeze')])
            elif whitelisted:
                status = '🛡 Постоянный доступ (белый список).'
                rows.append([('🔐 Войти в закрытый чат', 'u:enter')])
                rows.append([('📈 Терминал графиков (MOEX & Crypto)', 'u:terminal')])
            elif row:
                status = f'🕓 Истекла {utc(row["until"])}'
                if hasattr(self.db, 'get_terminal_trial') and self.db.get_terminal_trial(uid, now()):
                    rows.append([('📈 Веб-терминал (Тест-драйв 24ч)', 'u:terminal')])
                elif hasattr(self.db, 'can_claim_terminal_trial') and self.db.can_claim_terminal_trial(uid, self.admin, now()):
                    rows.append([('🎁 Тест-драйв веб-терминала 24ч', 'u:terminal_trial')])
            else:
                status = 'У вас пока нет подписки.'
                if hasattr(self.db, 'get_terminal_trial') and self.db.get_terminal_trial(uid, now()):
                    rows.append([('📈 Веб-терминал (Тест-драйв 24ч)', 'u:terminal')])
                elif hasattr(self.db, 'can_claim_terminal_trial') and self.db.can_claim_terminal_trial(uid, self.admin, now()):
                    rows.append([('🎁 Тест-драйв веб-терминала 24ч', 'u:terminal_trial')])
            rows += [[('🔄 Запросить продление' if (row or freeze) else '📋 Варианты доступа', 'u:plans')],
                     [('📨 Моя заявка', 'u:request_status'), ('🔔 Напоминания', 'u:reminders')]]
            bonus = self.referral_bonus_days()
            if bonus > 0:
                rows.append([(f'🤝 Пригласить друга (+{bonus} дн.)', 'u:referral')])
            if has_pay:
                rows.append([('🗃 Старые оплаты', 'u:payments')])
            rows.append(MENU_HOME)
            return await self.panel(m, f'🔐 МОЙ ДОСТУП\n\n{status}\n\nАвтосписаний нет.', rows)
        if act == 'enter':
            return await self.access(uid)
        if act == 'renew':
            return await self.user_renew(m, uid)
        if act == 'payments':
            rows = await asyncio.to_thread(
                self.db.all,
                '''SELECT p.paid,p.charge,o.title,o.stars
                FROM payments p JOIN orders o ON o.token=p.token WHERE o.uid=? AND p.stats_excluded=0
                ORDER BY p.paid DESC,p.charge LIMIT 5''',
                uid,
            )
            text = '\n\n'.join(
                f'{utc(r["paid"])} · {r["stars"]} {"₽" if str(r["charge"]).startswith("req-") else "⭐"}\n{r["title"]}\nID: {r["charge"]}'
                for r in rows
            )
            return await self.panel(m, '💰 ПОСЛЕДНИЕ ОПЛАТЫ\n\n' + (text or 'Подтверждённых оплат пока нет.'),
                                    [[('Проблема с оплатой', 'u:payment_help')], [('‹ Мой доступ', 'u:access')]])
        if act == 'payment_help':
            return await self.panel(m, 'Опишите проблему следующим сообщением. Укажите ID из истории оплат, если он есть. '
                                    'Владелец получит ваше сообщение. Не отправляйте пароли, карты или коды.',
                                    [[('‹ Мои оплаты', 'u:payments')], MENU_HOME])
        if act in {'reminders', 'remind_on', 'remind_off'}:
            if act == 'remind_on':
                await asyncio.to_thread(self.db.run, 'DELETE FROM renewal_optouts WHERE uid=?', uid)
                self.expiry_changed.set()
            if act == 'remind_off':
                await asyncio.to_thread(self.db.run, 'INSERT INTO renewal_optouts VALUES (?) ON CONFLICT(uid) DO NOTHING', uid)
                self.expiry_changed.set()
            optout = await asyncio.to_thread(self.db.one, 'SELECT 1 FROM renewal_optouts WHERE uid=?', uid)
            on = not optout
            return await self.panel(m, f'🔔 НАПОМИНАНИЯ: {"ВКЛЮЧЕНЫ" if on else "ВЫКЛЮЧЕНЫ"}\n\n'
                                    'Бот напомнит за 3 дня и за сутки до окончания доступа. Это не рассылка и не автопродление.',
                                    [[('Выключить' if on else 'Включить', 'u:remind_off' if on else 'u:remind_on')], [('‹ Мой доступ', 'u:access')]])
        if act == 'data':
            return await self.show_home(m)
        if act == 'support':
            return await self.panel(m, self.setting_text('support') + '\n\nВаше сообщение получит владелец.',
                                    [MENU_HOME])
        if act == 'faq':
            return await self.panel(m, self.setting_text('faq') or 'Информация пока не добавлена.', [MENU_HOME])
        if act == 'plans':
            def _fetch_user_plans():
                pls = self.db.all('''SELECT p.id, p.title, p.days, p.stars, COALESCE(e.old_price, 0) AS old_price
                    FROM plans p LEFT JOIN plan_extras e ON e.plan_id=p.id
                    WHERE p.enabled=1 ORDER BY p.days, p.id LIMIT 30''')
                can_trial = (
                    self.db.get('trial_enabled') == '1'
                    and uid != self.admin
                    and not self.db.one('SELECT 1 FROM memberships WHERE uid=?', uid)
                )
                return pls, can_trial

            items, can_trial = await asyncio.to_thread(_fetch_user_plans)
            rows = []
            for p in items:
                old_p = p['old_price'] or 0
                dur = format_days(p['days'])
                if p['stars'] and old_p > p['stars']:
                    disc = round((old_p - p['stars']) * 100 / old_p)
                    label = f'🔥 {p["title"]} · {dur} · {p["stars"]} ₽ (−{disc}%)'
                else:
                    label = f'{p["title"]} · {dur}' + (f' · {p["stars"]} ₽' if p['stars'] else '')
                rows.append([(label, f'u:open:{p["id"]}')])
            if can_trial:
                rows.insert(0, [('🎁 Попробовать 1 день бесплатно', 'u:trial')])
            caption = self.setting_text('tariffs') if rows else 'Сейчас нет доступных тарифов. Напишите в поддержку.'
            return await self.panel(m, f'📋 ВАРИАНТЫ ДОСТУПА\n\n{caption}', rows + [MENU_HOME])
        if act == 'open':
            ident = decimal(arg, 10)
            if ident:
                return await self.user_plan(m, ident, uid=uid)
        if act in {'news', 'news_on', 'news_off'}:
            return await self.show_home(m)
        if act == 'trial':
            return await self.panel(m, '🎁 Пробный доступ на 1 день\n\nБесплатно, один раз для нового подписчика. Автосписаний нет.',
                                    [[('Активировать', 'u:trial_yes')], [('‹ Тарифы', 'u:plans')]])
        if act == 'trial_yes':
            async with self.access_lock:
                end = None if uid == self.admin else self.db.claim_trial(uid, now())
                if end is not None:
                    self.expiry_changed.set()
            if end is None:
                return await self.panel(m, 'Пробный доступ недоступен или уже был использован.', [[('‹ Тарифы', 'u:plans')], MENU_HOME])
            await self.panel(m, f'🎁 Пробный доступ активирован до {utc(end)}.', [[('🔐 Открыть мой доступ', 'u:access')], MENU_HOME])
            return await self.access(uid)

    async def user_renew(self, m, uid):
        last_plan = self.db.last_user_plan(uid)
        loy_pct = self.db.user_loyalty_discount(uid)
        rows = []
        if last_plan:
            base = last_plan['stars']
            shown = max(1, (base * (100 - loy_pct) + 50) // 100) if (base and loy_pct > 0) else base
            rows.append([(f'💳 Продлить «{last_plan["title"]}» ({shown} ₽)', f'u:request:{last_plan["id"]}')])
        rows += [[('📋 Варианты доступа', 'u:plans')], [('‹ Мой доступ', 'u:access')]]
        loy_note = f'\n\n🔥 Пока подписка активна, за вами закреплена скидка −{loy_pct}% на продление!' if loy_pct > 0 else ''
        return await self.panel(m, 'Выберите срок для новой заявки. Уже выданный доступ не изменится, а после одобрения новый срок прибавится к действующему.' + loy_note, rows)

    def _renewal_markup(self, uid):
        last_plan = self.db.last_user_plan(uid)
        rows = []
        if last_plan:
            rows.append([(f'💳 Продлить «{last_plan["title"]}»', f'u:request:{last_plan["id"]}')])
        rows.append([('🔄 Запросить продление', 'u:renew')])
        rows.append([('🔔 Настроить напоминания', 'u:reminders')])
        return keyboard(*rows)

    async def renewal_tick(self):
        t = now()
        loy_pct = self.loyalty_discount_pct()
        loy_banner = (f'\n\n🔥 Пока ваш доступ активен, за вами закреплена скидка −{loy_pct}% на продление — '
                      'если срок выйдет, она сгорит!') if loy_pct > 0 else ''
        draft_rows = await asyncio.to_thread(self.db.due_draft_reminders, self.admin, t, 1800)
        for d in draft_rows:
            uid = d['uid']
            allowed = await asyncio.to_thread(
                self.db.reserve_draft_reminder, uid, d['plan_id'], d['created_at'], now()
            )
            if not allowed:
                continue
            try:
                await self.bot.send_message(
                    uid,
                    f'💳 Вы открывали реквизиты для тарифа «{d["title"]}», но чек ещё не прикреплён.\n\n'
                    'Если вы уже сделали перевод — просто отправьте сюда скриншот или PDF-чек 📎, '
                    'чтобы я сразу передал его на проверку.',
                    reply_markup=keyboard([('💳 Показать реквизиты', f'u:request:{d["plan_id"]}')], MENU_HOME),
                )
            except TelegramAPIError:
                LOG.info('Напоминание о незавершённой оплате не доставлено')
            await asyncio.sleep(0.08)

        early_rows = await asyncio.to_thread(self.db.due_early_renewals, self.admin, t, DAY, 3 * DAY, 3)
        for row in early_rows:
            uid, end = row['uid'], row['until']
            async with self.access_lock:
                allowed = await asyncio.to_thread(self.db.reserve_stage_reminder, uid, end, 3, now())
            if not allowed:
                continue
            try:
                await self.bot.send_message(
                    uid,
                    f'⏳ До окончания подписки осталось менее 3 дней (до {utc(end)}). '
                    f'Продлите заранее — новые дни прибавятся к текущему сроку.{loy_banner}',
                    reply_markup=self._renewal_markup(uid),
                )
            except TelegramAPIError:
                LOG.info('Раннее уведомление о продлении не доставлено')
            await asyncio.sleep(0.08)

        rows = await asyncio.to_thread(self.db.due_renewals, self.admin, now(), DAY)
        for row in rows:
            uid, end = row['uid'], row['until']
            async with self.access_lock:
                allowed = await asyncio.to_thread(self.db.reserve_reminder, uid, end, now())
            if not allowed:
                continue
            try:
                await self.bot.send_message(uid, f'⏳ Доступ действует до {utc(end)}. Хотите остаться? Отправьте заявку на продление.{loy_banner}',
                                            reply_markup=self._renewal_markup(uid))
            except TelegramAPIError:
                LOG.info('Уведомление о продлении не доставлено')
            await asyncio.sleep(0.08)

        unfreezes = await asyncio.to_thread(self.db.due_auto_unfreezes, now())
        for fr in unfreezes:
            uid = fr['uid']
            async with self.access_lock:
                res = await asyncio.to_thread(self.db.unfreeze_membership, uid, now(), auto=True)
                if res:
                    self.expiry_changed.set()
            if not res:
                continue
            with suppress(TelegramAPIError):
                await self.bot.send_message(
                    uid,
                    f'☀️ Максимальный срок заморозки завершился — ваша подписка снова активна до {utc(res["until"])}!\n\n'
                    'Нажмите кнопку ниже, чтобы снова войти в закрытый чат:',
                    reply_markup=keyboard([('🔐 Войти в закрытый чат', 'u:enter')], MENU_HOME),
                )
            await asyncio.sleep(0.08)

        churn_rows = await asyncio.to_thread(self.db.due_churn_surveys, self.admin, now())
        for row in churn_rows:
            uid, exp_until = row['uid'], row['until']
            allowed = await asyncio.to_thread(self.db.reserve_churn_survey, uid, exp_until, now())
            if not allowed:
                continue
            try:
                await self.bot.send_message(
                    uid,
                    '👋 Мы заметили, что ваша подписка завершилась.\n'
                    'Подскажите в 1 нажатие, почему решили сделать паузу? Это поможет сделать клуб лучше:',
                    reply_markup=keyboard(
                        [('💸 Сейчас дороговато', 'u:churn:price')],
                        [('⏳ Нет времени следить', 'u:churn:time')],
                        [('📉 Не подошёл формат', 'u:churn:format')],
                        [('🔄 Вернусь чуть позже', 'u:churn:later')],
                    ),
                )
            except TelegramAPIError:
                LOG.info('Опрос оттока не доставлен')
            await asyncio.sleep(0.08)

        t_after = now()
        candidates = []
        upcoming = await asyncio.to_thread(self.db.next_renewal, self.admin, t_after)
        if upcoming is not None:
            candidates.append(min(upcoming - DAY, upcoming - 3 * DAY if upcoming - 3 * DAY > t_after else upcoming - DAY))
        next_draft = await asyncio.to_thread(self.db.next_draft_reminder, self.admin, t_after, 1800)
        if next_draft is not None:
            candidates.append(next_draft)
        next_fr = await asyncio.to_thread(self.db.one, 'SELECT MIN(max_until) AS mu FROM membership_freezes')
        if next_fr and next_fr['mu'] is not None:
            candidates.append(next_fr['mu'])
        if self.daily_digest_enabled():
            dt_m = datetime.fromtimestamp(t_after, MSK)
            target_m = dt_m.replace(hour=10, minute=0, second=5, microsecond=0)
            if dt_m >= target_m:
                target_m = target_m + timedelta(days=1)
            candidates.append(int(target_m.timestamp()))
        if not candidates:
            return None
        return max(t_after + 60, min(candidates))

    async def admin_home(self, m):
        return await self.panel(m, '⚙️ УПРАВЛЕНИЕ ПРОЕКТОМ\n\nТарифы, реквизиты, промокоды, рефералы и проверка чеков.',
                                edit=False, markup=OWNER_MENU)

    def _fetch_tariffs_page(self, page: int):
        total = self.db.one('SELECT COUNT(*) AS n FROM plans')['n']
        last = max(0, (total - 1) // PAGE)
        clamped = min(page, last)
        plans = self.db.all('''SELECT p.*, COALESCE(e.old_price, 0) AS old_price
            FROM plans p LEFT JOIN plan_extras e ON e.plan_id=p.id
            ORDER BY p.id DESC LIMIT ? OFFSET ?''', PAGE, clamped * PAGE)
        return clamped, last, plans

    async def tariffs(self, m, page=0, *, edit=True):
        page, last, plans = await asyncio.to_thread(self._fetch_tariffs_page, page)
        rows = []
        for p in plans:
            old_str = f' (было {p["old_price"]} ₽)' if p['old_price'] and p['old_price'] > p['stars'] else ''
            rows.append([(f'{"●" if p["enabled"] else "○"} {p["title"]} · {format_days(p["days"])}' + (f' · {p["stars"]} ₽{old_str}' if p['stars'] else ''), f'a:rate:{p["id"]}')])
        nav = []
        if page:
            nav.append(('‹', f'a:tariffs:{page-1}'))
        if page < last:
            nav.append(('›', f'a:tariffs:{page+1}'))
        if nav:
            rows.append(nav)
        state = 'вкл.' if self.db.get('trial_enabled') == '1' else 'выкл.'
        loy = self.loyalty_discount_pct()
        loy_lbl = f'🔥 Продление: −{loy}%' if loy else '🔥 Скидка продления: выкл.'
        fr_days = self.freeze_max_days()
        fr_lbl = f'❄️ Заморозка: до {fr_days} дн.' if fr_days else '❄️ Заморозка: выкл.'
        rows += [
            [('＋ Новый вариант', 'a:new_rate'), (f'🎁 Пробный: {state}', 'a:trial_setup')],
            [(loy_lbl, 'a:loyalty_setup'), (fr_lbl, 'a:freeze_setup')],
            OWNER_BACK,
        ]
        return await self.panel(m, f'📋 ВАРИАНТЫ ДОСТУПА · {page+1}/{last+1}\n\n● Видно подписчикам   ○ Скрыто', rows, edit=edit)

    async def admin_rate(self, m, ident, *, edit=True):
        p = await asyncio.to_thread(self.rate, ident)
        if not p:
            return await self.panel(m, 'Тариф не найден.', [[('‹ Тарифы', 'a:tariffs:0')]], edit=edit)
        username = await self.bot_username()
        state = 'виден подписчикам' if p['enabled'] else 'скрыт (черновик)'
        link = f'https://t.me/{username}?start=plan_{ident}' if username else '—'
        old_line = f'\nСтарая зачёркнутая цена: {p["old_price"]} ₽' if p['old_price'] else ''
        plan_chs = await asyncio.to_thread(
            self.db.get_plan_channels, ident, self.channel, self.setting_text('resource_label')
        )
        if plan_chs:
            ch_names = ', '.join(c['title'] for c in plan_chs)
            ch_line = f'\n📺 Каналы в подписке ({len(plan_chs)}): {ch_names}'
        else:
            ch_line = '\n📺 Каналы в подписке: нет (только веб-терминал графиков)'
        return await self.panel(m, f'💳 {p["title"]}\nТариф #{ident} · {state}\n\n'
                                f'Описание: {p["description"] or "—"}\nСрок: {format_days(p["days"])}\nСтоимость: {p["stars"]} ₽{old_line}{ch_line}\n\n'
                                f'Прямая ссылка для опубликованного тарифа:\n{link}', [
                                    [(f'📺 Каналы в подписке ({len(plan_chs)})', f'a:rate_channels:{ident}')],
                                    [('✏️ Название', f'a:field:{ident},title'), ('📝 Описание', f'a:field:{ident},description')],
                                    [('⏳ Срок', f'a:field:{ident},days'), ('♾ Сделать «Навсегда»', f'a:forever_plan:{ident}')],
                                    [('💰 Цена (₽)', f'a:field:{ident},stars'), ('🏷 Старая цена', f'a:field:{ident},old_price')],
                                    [('🙈 Скрыть' if p['enabled'] else '✅ Опубликовать', f'a:toggle:{ident},{0 if p["enabled"] else 1}')],
                                    [('‹ Тарифы', 'a:tariffs:0')],
                                ], edit=edit)

    async def _sync_primary_channel_title(self):
        cur = self.db.one('SELECT title FROM club_channels WHERE chat_id=?', self.channel)
        if cur and cur['title'] and cur['title'] != 'Основной закрытый канал':
            return
        try:
            chat = await self.bot.get_chat(self.channel)
            title = (getattr(chat, 'title', None) or '').strip()
            if title:
                await asyncio.to_thread(self.db.ensure_primary_channel, self.channel, title)
            else:
                await asyncio.to_thread(self.db.ensure_primary_channel, self.channel)
        except Exception:
            await asyncio.to_thread(self.db.ensure_primary_channel, self.channel)

    async def channels_panel(self, m, *, edit=True):
        await self._sync_primary_channel_title()
        channels = await asyncio.to_thread(
            self.db.list_club_channels, default_channel=self.channel, default_title=self.setting_text('resource_label')
        )
        plans = await asyncio.to_thread(self.db.all, 'SELECT id, title, enabled FROM plans ORDER BY id DESC')
        lines = []
        rows = []
        for ch in channels:
            cid = int(ch['chat_id'])
            badge = '👑' if int(ch.get('is_primary') or 0) else ('🟢' if int(ch.get('enabled') or 0) else '⚪')
            used_in = 0
            for pl in plans:
                if cid in self.db.get_plan_channel_ids(pl['id'], default_channel=self.channel):
                    used_in += 1
            lines.append(
                f'{badge} <b>{escape(ch["title"])}</b>\n'
                f'   ID: <code>{cid}</code> · включён в тарифах: <b>{used_in} из {len(plans)}</b>'
            )
            rows.append([(f'{badge} {ch["title"][:34]} (тарифы: {used_in}/{len(plans)})', f'a:ch_view:{cid}')])
        rows.append([('＋ Подключить канал или чат', 'a:ch_add')])
        rows.append([('📋 Открыть тарифы', 'a:tariffs:0'), ('‹ Управление', 'a:home')])
        body = '\n\n'.join(lines) if lines else 'Каналы пока не добавлены.'
        return await self.panel(
            m,
            f'<b>📺 КАНАЛЫ И ЧАТЫ В ПОДПИСКАХ</b>\n\n{body}\n\n'
            '<i>Нажмите на канал, чтобы выбрать, в какие тарифы он входит, либо подключите дополнительный закрытый канал или чат.</i>',
            rows,
            edit=edit,
            html=True,
        )

    async def channel_detail_panel(self, m, chat_id: int, *, edit=True):
        await self._sync_primary_channel_title()
        channels = await asyncio.to_thread(
            self.db.list_club_channels, default_channel=self.channel, default_title=self.setting_text('resource_label')
        )
        ch = next((c for c in channels if int(c['chat_id']) == int(chat_id)), None)
        if not ch:
            return await self.channels_panel(m, edit=edit)
        plans = await asyncio.to_thread(self.db.all, 'SELECT id, title, days, stars, enabled FROM plans ORDER BY id DESC LIMIT 20')
        rows = []
        for pl in plans:
            included = int(chat_id) in self.db.get_plan_channel_ids(pl['id'], default_channel=self.channel)
            mark = '✅' if included else '⬜'
            vis = '' if pl['enabled'] else ' [черновик]'
            rows.append([(f'{mark} Тариф «{pl["title"]}»{vis}', f'a:ch_plan_tog:{chat_id},{pl["id"]}')])
        ctrl_row = [
            ('⚪ Отключить' if int(ch['enabled']) else '🟢 Включить', f'a:ch_tog:{chat_id}'),
            ('🔄 Новая ссылка', f'a:ch_rot:{chat_id}'),
        ]
        rows.append(ctrl_row)
        if not int(ch.get('is_primary') or 0):
            rows.append([('🗑 Убрать канал из бота', f'a:ch_del:{chat_id}')])
        rows.append([('‹ Все каналы клуба', 'a:channels')])
        prim_note = '👑 Основной ресурс клуба' if int(ch.get('is_primary') or 0) else ('🟢 Активен' if int(ch['enabled']) else '⚪ Временно отключён')
        return await self.panel(
            m,
            f'<b>📺 {escape(ch["title"])}</b>\n'
            f'ID: <code>{chat_id}</code> · {prim_note}\n\n'
            'Отметьте галочками, <b>в какие варианты подписки</b> входит доступ к этому каналу/чату (изменения сохраняются мгновенно):',
            rows,
            edit=edit,
            html=True,
        )

    async def rate_channels_panel(self, m, plan_id: int, *, edit=True):
        await self._sync_primary_channel_title()
        p = await asyncio.to_thread(self.rate, plan_id)
        if not p:
            return await self.tariffs(m, edit=edit)
        channels = await asyncio.to_thread(
            self.db.list_club_channels, default_channel=self.channel, default_title=self.setting_text('resource_label')
        )
        selected = set(await asyncio.to_thread(self.db.get_plan_channel_ids, plan_id, self.channel))
        rows = []
        for ch in channels:
            cid = int(ch['chat_id'])
            mark = '✅' if cid in selected else '⬜'
            off_tag = ' (выкл.)' if not int(ch['enabled']) else ''
            rows.append([(f'{mark} {ch["title"][:38]}{off_tag}', f'a:rate_ch_tog:{plan_id},{cid}')])
        rows.append([
            ('✅ Выбрать все', f'a:rate_ch_all:{plan_id}'),
            ('⬜ Только терминал', f'a:rate_ch_none:{plan_id}'),
        ])
        rows.append([('＋ Подключить новый канал', 'a:ch_add')])
        rows.append([('‹ Назад к тарифу', f'a:rate:{plan_id}')])
        return await self.panel(
            m,
            f'<b>📺 КАНАЛЫ В ТАРИФЕ «{escape(p["title"])}»</b>\n\n'
            f'Выбрано каналов: <b>{len(selected)} из {len(channels)}</b>\n\n'
            'Нажимайте на каналы ниже, чтобы включать или выключать доступ к ним при покупке этого тарифа:',
            rows,
            edit=edit,
            html=True,
        )

    async def tinvest_panel(self, m, *, notice: str = '', edit: bool = True):
        db_tok = self.db.get_tinkoff_token()
        env_tok = (os.getenv('TINKOFF_TOKEN', '') or os.getenv('TINVEST_TOKEN', '')).strip()
        active_tok = db_tok or env_tok
        if active_tok:
            masked = (active_tok[:4] + '…' + active_tok[-4:]) if len(active_tok) >= 10 else '***'
            src_lbl = 'сохранён в базе бота' if db_tok else 'задан через Render Environment'
            status_line = f'🟢 <b>Статус:</b> подключён (<code>{escape(masked)}</code>, {src_lbl})'
        else:
            status_line = '⚪ <b>Статус:</b> не подключён (сейчас используется бесплатный MOEX ISS с задержкой 15 мин)'
        extra_note = f'\n\n{notice}' if notice else ''
        rows = [
            [('🔑 Вставить / заменить токен', 'a:tinvest_set')],
        ]
        if active_tok:
            rows.append([('🩺 Проверить связь Live', 'a:tinvest_test'), ('🗑 Отключить токен', 'a:tinvest_clear')])
        rows.append([('‹ Назад в Терминал', 'a:terminal'), ('‹ Управление', 'a:home')])
        return await self.panel(
            m,
            f'<b>🔑 КОТИРОВКИ Т-ИНВЕСТИЦИЙ (T-Invest API Real-Time)</b>\n\n'
            f'{status_line}{extra_note}\n\n'
            '<b>Что даёт подключение токена:</b>\n'
            '• Живые свечи и цены МосБиржи и FORTS <b>без 15-минутной задержки</b> (0 сек)\n'
            '• <b>Торги выходного дня</b> (суббота / воскресенье) и утренние/вечерние сессии\n'
            '<b>Как выпустить безопасный токен за 30 секунд:</b>\n'
            '1. Откройте сайт Т-Банка → Инвестиции → Настройки → <b>Токены T-Invest API</b>\n'
            '2. Выберите тип доступа <b>«Только для чтения»</b> (с ним невозможно выставлять заявки или трогать счёт)\n'
            '3. Нажмите «🔑 Вставить / заменить токен» ниже и отправьте токен (<code>t.xxx…</code>) — бот сам удалит сообщение из чата ради безопасности.',
            rows,
            edit=edit,
            html=True,
        )

    async def _handle_channel_add_message(self, m) -> bool:
        fwd_chat = getattr(m, 'forward_from_chat', None)
        if fwd_chat is None:
            origin = getattr(m, 'forward_origin', None)
            fwd_chat = getattr(origin, 'chat', None) if origin is not None else None
        text = ((getattr(m, 'text', None) or getattr(m, 'caption', None)) or '').strip()

        target_cid = None
        fallback_title = ''
        if fwd_chat is not None and getattr(fwd_chat, 'id', None):
            target_cid = int(fwd_chat.id)
            fallback_title = (getattr(fwd_chat, 'title', None) or '').strip()
        elif text:
            parts = text.split(maxsplit=1)
            first = parts[0].strip()
            custom_title = parts[1].strip() if len(parts) > 1 else ''
            if re.fullmatch(r'-100[0-9]{5,15}', first):
                target_cid = int(first)
                fallback_title = custom_title
            elif first.startswith('@') and len(first) > 2:
                try:
                    ch_obj = await self.bot.get_chat(first)
                    target_cid = int(ch_obj.id)
                    fallback_title = custom_title or (getattr(ch_obj, 'title', None) or first)
                except TelegramAPIError:
                    await m.answer('⚠️ Бот не видит этот @канал. Сначала добавьте бота в администраторы канала и перешлите из него любой пост.')
                    return True

        if target_cid is None:
            return False

        title = fallback_title
        rights_warn = ''
        try:
            ch_info = await self.bot.get_chat(target_cid)
            if not title:
                title = (getattr(ch_info, 'title', None) or '').strip()
            me = await self.bot.get_me()
            mem = await self.bot.get_chat_member(target_cid, me.id)
            if mem.status != ChatMemberStatus.ADMINISTRATOR or not (
                getattr(mem, 'can_invite_users', False) and getattr(mem, 'can_restrict_members', False)
            ):
                rights_warn = (
                    '\n⚠️ Проверьте права бота в этом канале: нужны галочки '
                    '«Пригласительные ссылки» и «Блокировка участников».'
                )
        except TelegramAPIError:
            rights_warn = (
                '\n⚠️ Бот пока не назначен администратором этого канала — обязательно выдайте ему права '
                '«Пригласительные ссылки» и «Блокировка участников», чтобы ссылки входа работали.'
            )

        saved = await asyncio.to_thread(
            self.db.save_club_channel,
            target_cid,
            title or f'Канал {target_cid}',
            is_primary=(target_cid == self.channel),
            enabled=True,
            actor=self.admin,
            at=now(),
        )
        self.db.run('DELETE FROM settings WHERE key=?', 'owner_prompt')
        await m.answer(f'✅ Канал «{saved["title"]}» (ID {target_cid}) подключён к боту!{rights_warn}')
        await self.channel_detail_panel(m, target_cid, edit=False)
        return True

    async def requisites_panel(self, m, *, edit=True):
        req = format_requisites_html(self.setting_text('requisites'))
        note = escape(self.setting_text('payment_note'))
        text = (f'<b>💳 РЕКВИЗИТЫ ДЛЯ ОПЛАТЫ</b>\n<i>(у подписчика номера копируются нажатием)</i>\n\n{req}\n\n'
                f'<b>📸 Инструкция для подписчика:</b>\n{note}')
        return await self.panel(m, text, [
            [('✏️ Изменить реквизиты', 'a:text:requisites')],
            [('📝 Изменить инструкцию', 'a:text:payment_note')],
            OWNER_BACK,
        ], edit=edit, html=True)

    async def design(self, m, *, edit=True):
        has_cover = 'установлена ✅' if self.db.get('welcome_photo') else 'нет'
        return await self.panel(m, f'🎨 ДИЗАЙН И ОБЛОЖКА\n\nОбложка приветствия: {has_cover}.\n'
                                'Настройте тексты ответов, реквизиты, баннер /start и кнопки.', [
            [('🖼 Обложка приветствия', 'a:cover'), ('✉️ Тексты ответов', 'a:texts')],
            [('🔳 Главное меню', 'a:menu_design'), ('💳 Реквизиты оплаты', 'a:requisites')],
            [('👁 Предпросмотр', 'a:preview')],
            OWNER_BACK], edit=edit)

    async def cover_panel(self, m, *, edit=True):
        has_cover = bool(self.db.get('welcome_photo'))
        rows = [[('📤 Загрузить новую обложку', 'a:cover_upload')]]
        if has_cover:
            rows.append([('🗑 Удалить обложку', 'a:cover_delete')])
        rows.append([('‹ Дизайн', 'a:design')])
        return await self.panel(
            m,
            f'🖼 ОБЛОЖКА ПРИВЕТСТВИЯ (/start)\n\nСтатус: {"установлена ✅" if has_cover else "не установлена"}.\n'
            'Баннер показывается подписчику при запуске /start и повышает доверие к проекту.',
            rows, edit=edit,
        )

    async def promos_panel(self, m, *, edit=True):
        promos = await asyncio.to_thread(self.db.all, 'SELECT * FROM promo_codes ORDER BY created_at DESC LIMIT 15')
        lines = []
        rows = []
        for p in promos:
            lim = f'{p["used_count"]}/{p["max_uses"]}' if p['max_uses'] else f'{p["used_count"]}/∞'
            icon = '🟢' if p['enabled'] else '⚪'
            lines.append(f'{icon} <code>{escape(p["code"])}</code> — скидка <b>−{p["discount_pct"]}%</b> (исп.: {lim})')
            toggle_lbl = f'Выкл. {p["code"]}' if p['enabled'] else f'Вкл. {p["code"]}'
            rows.append([(toggle_lbl, f'a:promo_toggle:{p["code"]}')])
        rows.append([('＋ Создать промокод', 'a:promo_new')])
        rows.append(OWNER_BACK)
        body = '\n'.join(lines) if lines else 'Промокодов пока нет.'
        return await self.panel(
            m,
            f'<b>🎟 ПРОМОКОДЫ НА СКИДКУ</b>\n\n{body}\n\n'
            '<i>Быстрая команда: /promo КОД СКИДКА_% [ЛИМИТ]</i>',
            rows, edit=edit, html=True,
        )

    async def referrals_panel(self, m, *, edit=True):
        bonus = self.referral_bonus_days()
        total = await asyncio.to_thread(
            self.db.one,
            '''SELECT COUNT(*) AS invited,
            COALESCE(SUM(CASE WHEN rewarded_at IS NOT NULL THEN 1 ELSE 0 END), 0) AS paid,
            COALESCE(SUM(rewarded_days), 0) AS days
            FROM referrals''',
        )
        status = f'+{bonus} дн. за оплатившего друга' if bonus > 0 else 'выключена (0 дн.)'
        return await self.panel(
            m,
            f'🤝 РЕФЕРАЛЬНАЯ ПРОГРАММА\n\nНаграда сейчас: {status}\n\n'
            f'Всего приглашено по ссылкам: {total["invited"]}\n'
            f'Оплатили подписку: {total["paid"]}\n'
            f'Выдано бонусных дней: {total["days"]}\n\n'
            'Бонус начисляется пригласившему автоматически, когда вы подтверждаете первый чек его друга.',
            [[('✏️ Изменить бонусные дни', 'a:ref_days')], OWNER_BACK],
            edit=edit,
        )

    async def showcase_panel(self, m, idx: int = 0, *, edit=True):
        slides = await asyncio.to_thread(self.db.list_showcase_slides)
        if not slides:
            return await self.panel(
                m,
                '📊 ВИТРИНА РЕЗУЛЬТАТОВ И ОТЗЫВОВ\n\n'
                'Слайдов пока нет.\n'
                'Как только вы добавите хотя бы 1 скриншот (доходность, сделки или отзыв участника), '
                'в главном меню у подписчиков автоматически появится кнопка «📊 Результаты и отзывы».',
                [[('＋ Добавить слайд', 'a:showcase_add')], OWNER_BACK],
                edit=edit,
            )
        total = len(slides)
        idx = max(0, min(idx, total - 1))
        slide = slides[idx]
        cap = (f'📊 ВИТРИНА · Слайд {idx + 1} из {total} (ID #{slide["id"]})\n\n'
               f'{slide["caption"] or "(без подписи)"}')[:1024]
        rows = []
        if total > 1:
            rows.append([
                ('‹ Пред.', f'a:showcase:{(idx - 1) % total}'),
                (f'{idx + 1} / {total}', f'a:showcase:{(idx + 1) % total}'),
                ('След. ›', f'a:showcase:{(idx + 1) % total}'),
            ])
        rows.append([('＋ Добавить слайд', 'a:showcase_add'), ('🗑 Удалить слайд', f'a:showcase_del:{slide["id"]}')])
        rows.append(OWNER_BACK)
        kb = keyboard(*rows)
        is_doc = slide['media_type'] == 'document'
        if edit and getattr(m, 'photo', None) and not is_doc:
            try:
                return await m.edit_media(
                    InputMediaPhoto(media=slide['file_id'], caption=cap),
                    reply_markup=kb,
                )
            except TelegramAPIError:
                pass
        try:
            sender = m.answer_document if is_doc else m.answer_photo
            sent = await sender(slide['file_id'], caption=cap, reply_markup=kb)
            if edit and hasattr(m, 'delete') and (getattr(m, 'photo', None) or getattr(m, 'document', None) or getattr(m, 'text', None)):
                with suppress(TelegramAPIError):
                    await m.delete()
            return sent
        except TelegramAPIError:
            return await self.panel(m, cap, rows, edit=edit)

    async def sources_panel(self, m, *, edit=True):
        stats = await asyncio.to_thread(self.db.traffic_source_stats)
        username = await self.bot_username()
        lines = []
        rows = []
        for s in stats[:15]:
            link = f'https://t.me/{username}?start=src_{s["slug"]}' if username else f'?start=src_{s["slug"]}'
            head = f'<b>{escape(s["title"])}</b> (<code>{escape(s["slug"])}</code>)' if s['title'] else f'<b>{escape(s["slug"])}</b>'
            lines.append(
                f'🔗 {head}\n'
                f'<code>{escape(link)}</code>\n'
                f'👥 Старт: {s["starts"]} · 💳 Открыли оплату: {s["checkouts"]} · '
                f'✅ Оплат: {s["buyers"]} (<b>{s["revenue"]} ₽</b>)'
            )
            rows.append([(f'🗑 Удалить {s["slug"]}', f'a:source_del:{s["slug"]}')])
        rows.append([('＋ Новая UTM-ссылка', 'a:source_new')])
        rows.append(OWNER_BACK)
        body = '\n\n'.join(lines) if lines else (
            'Меток пока нет.\nСоздайте уникальную ссылку для канала, поста, YouTube или закупа рекламы — '
            'бот покажет точную воронку от нажатия /start до кассы в рублях.'
        )
        return await self.panel(
            m,
            f'<b>🔗 ИСТОЧНИКИ ТРАФИКА (UTM)</b>\n\n{body}',
            rows,
            edit=edit,
            html=True,
        )

    async def loyalty_panel(self, m, *, edit=True):
        pct = self.loyalty_discount_pct()
        status = f'включена (−{pct}%)' if pct > 0 else 'выключена (0%)'
        return await self.panel(
            m,
            f'🔥 АВТО-СКИДКА ЗА ПРОДЛЕНИЕ ВОВРЕМЯ\n\n'
            f'Сейчас: {status}\n\n'
            'Как работает:\n'
            '• Пока у участника подписка ещё активна, бот автоматически снижает для него цену продления.\n'
            '• В напоминаниях за 3 дня и за 24 часа бот предупреждает, что после окончания срока скидка сгорит.\n'
            '• Если участник вводит промокод, применяется наибольшая из двух скидок (скидки не складываются).',
            [
                [('Выкл (0%)', 'a:loyalty_set:0'), ('−10%', 'a:loyalty_set:10'),
                 ('−15%', 'a:loyalty_set:15'), ('−20%', 'a:loyalty_set:20')],
                [('✏️ Указать свой %', 'a:loyalty_custom')],
                [('‹ Тарифы', 'a:tariffs:0')],
            ],
            edit=edit,
        )

    async def freeze_panel(self, m, *, edit=True):
        days = self.freeze_max_days()
        status = f'включена (до {days} дн.)' if days > 0 else 'выключена (0 дн.)'
        frozen_row = await asyncio.to_thread(self.db.one, 'SELECT COUNT(*) AS n FROM membership_freezes')
        frozen_cnt = frozen_row['n']
        return await self.panel(
            m,
            f'❄️ ЗАМОРОЗКА ПОДПИСКИ («КАНИКУЛЫ»)\n\n'
            f'Сейчас: {status} · На паузе сейчас: {frozen_cnt}\n\n'
            'Защита от хитростей (без бесплатных дней):\n'
            '• При нажатии «Заморозить» бот СРАЗУ временно исключает участника из закрытого чата — читать материалы на паузе невозможно.\n'
            '• При нажатии «☀️ Разморозить» (или по истечении лимита дней) бот возвращает остаток подписки и снова пускает в чат.\n'
            '• Доступно максимум 1 раз за оплаченный период (и не доступно, если осталось менее 24 часов).',
            [
                [('Выкл (0)', 'a:freeze_set:0'), ('До 7 дн.', 'a:freeze_set:7'),
                 ('До 14 дн.', 'a:freeze_set:14'), ('До 30 дн.', 'a:freeze_set:30')],
                [('✏️ Указать свой лимит дней', 'a:freeze_custom')],
                [('‹ Тарифы', 'a:tariffs:0')],
            ],
            edit=edit,
        )

    async def gifts_panel(self, m, *, edit=True):
        items = await asyncio.to_thread(self.db.list_gift_links, 12)
        username = await self.bot_username()
        lines = []
        del_rows = []
        for g in items:
            link = f'https://t.me/{username}?start=gift_{g["token"]}' if username else f'?start=gift_{g["token"]}'
            note_part = f' · <i>{escape(g["note"])}</i>' if g['note'] else ''
            if g['claimed_by'] is None:
                lines.append(
                    f'🟢 <b>{format_days(g["days"])}</b>{note_part}\n'
                    f'<code>{escape(link)}</code>'
                )
                del_rows.append([(f'🗑 Удалить {g["token"][:6]}… ({format_days(g["days"])})', f'a:gift_del:{g["token"]}')])
            else:
                lines.append(
                    f'✅ <b>{format_days(g["days"])}</b> — активировал ID {g["claimed_by"]} ({utc(g["claimed_at"])}){note_part}'
                )
        body = '\n\n'.join(lines) if lines else (
            'Одноразовых ссылок пока нет.\n'
            'Создайте подарочную ссылку для розыгрыша, бартера или подарка — '
            'получатель активирует доступ в 1 нажатие без отправки чеков.'
        )
        rows = [
            [('➕ На 7 дн.', 'a:gift_make:7'), ('➕ На 30 дн.', 'a:gift_make:30'),
             ('➕ Навсегда', f'a:gift_make:{FOREVER_DAYS}')],
            [('✏️ Свой срок и пометка', 'a:gift_custom')],
            *del_rows[:6],
            OWNER_BACK,
        ]
        return await self.panel(
            m,
            f'<b>🎁 ОДНОРАЗОВЫЕ ПОДАРОЧНЫЕ ССЫЛКИ</b>\n\n{body}',
            rows,
            edit=edit,
            html=True,
        )

    async def churn_panel(self, m, *, edit=True):
        st = await asyncio.to_thread(self.db.churn_stats)
        wb = self.winback_discount_pct()
        wb_status = f'авто-скидка −{wb}% на 24ч' if wb > 0 else 'выключен (0%)'
        return await self.panel(
            m,
            f'📉 ОПРОС ОТТОКА И УМНЫЙ ВОЗВРАТ\n\n'
            f'Оффер на ответ «Дорого»: {wb_status}\n\n'
            f'📊 Статистика ответов бывших участников (отправлено опросов: {st["sent"]}):\n'
            f'• 💸 Сейчас дороговато: {st["price"]}\n'
            f'• ⏳ Нет времени следить: {st["time"]}\n'
            f'• 📉 Не подошёл формат: {st["format"]}\n'
            f'• 🔄 Вернусь чуть позже: {st["later"]}\n\n'
            'Как работает:\n'
            'Если через 24 часа после окончания подписки участник не продлил доступ, бот спрашивает причину в 1 клик. '
            'При выборе «💸 Сейчас дороговато» бот тут же включает ему разовую спец-скидку на 24 часа.',
            [
                [('Выкл (0%)', 'a:wb_set:0'), ('−15%', 'a:wb_set:15'),
                 ('−25%', 'a:wb_set:25'), ('−30%', 'a:wb_set:30')],
                [('✏️ Указать свой %', 'a:wb_custom')],
                OWNER_BACK,
            ],
            edit=edit,
        )

    async def whitelist_panel(self, m, *, edit=True):
        items = await asyncio.to_thread(self.db.list_whitelist)
        lines = []
        rows = []
        for w in items[:15]:
            who_parts = []
            if w['full_name']:
                who_parts.append(escape(w['full_name']))
            if w['username']:
                who_parts.append(f'@{escape(w["username"])}')
            if w['note']:
                who_parts.append(f'<i>{escape(w["note"])}</i>')
            who_str = (' — ' + ' · '.join(who_parts)) if who_parts else ''
            lines.append(f'🛡 <code>{w["uid"]}</code>{who_str}')
            rows.append([(f'✖️ Убрать ID {w["uid"]}', f'a:wl_del:{w["uid"]}')])
        rows.append([('＋ Добавить ID в белый список', 'a:wl_add')])
        rows.append([('‹ Подписчики', 'a:people')])
        body = '\n'.join(lines) if lines else 'В белом списке пока никого нет.'
        return await self.panel(
            m,
            f'<b>🛡 БЕЛЫЙ СПИСОК (ИММУНИТЕТ И АНТИ-ЗАЯЦ)</b>\n\n{body}\n\n'
            '• Участников из белого списка бот никогда не удаляет из закрытого чата и всегда пускает по ссылке.\n'
            '• Если в закрытом чате напишет человек без подписки и без белого списка («заяц»), бот пришлёт вам уведомление с кнопкой кика.',
            rows,
            edit=edit,
            html=True,
        )

    async def digest_panel(self, m, *, edit=True):
        on = self.daily_digest_enabled()
        return await self.panel(
            m,
            f'☀️ УТРЕННЯЯ СВОДКА КАССЫ: {"ВКЛЮЧЕНА ✅" if on else "ВЫКЛЮЧЕНА"}\n\n'
            'Каждый день в 10:00 МСК бот присылает короткий отчёт на 5 строк (выручка за 24ч, чеки на проверке, новые переходы по UTM и истекающие подписки).\n'
            'Если за сутки не было событий и нет чеков в очереди — бот не беспокоит пустыми сообщениями.',
            [
                [('📨 Прислать сводку прямо сейчас', 'a:digest_now')],
                [('Выключить' if on else 'Включить', 'a:digest_toggle')],
                [('‹ Статистика', 'a:stats')],
            ],
            edit=edit,
        )

    async def backup_panel(self, m, *, edit=True):
        cnts = await asyncio.to_thread(
            self.db.one,
            '''SELECT
                (SELECT COUNT(*) FROM users) AS u_cnt,
                (SELECT COUNT(*) FROM memberships WHERE until > ?) AS m_cnt,
                (SELECT COUNT(*) FROM payments) AS p_cnt,
                (SELECT COUNT(*) FROM plans) AS pl_cnt''',
            now(),
        )
        u_cnt, m_cnt, p_cnt, pl_cnt = cnts['u_cnt'], cnts['m_cnt'], cnts['p_cnt'], cnts['pl_cnt']
        last_auto = decimal(self.db.get('last_auto_backup') or '', 12) or 0
        auto_line = f'Последний авто-бэкап: {utc(last_auto)}' if last_auto else 'Авто-бэкап: раз в 3 дня (.json.gz) в личку владельцу ✅'
        return await self.panel(
            m,
            f'💾 ПОЛНЫЙ БЭКАП И ВОССТАНОВЛЕНИЕ\n\n'
            f'В базе сейчас:\n'
            f'• Пользователей: {u_cnt} (активных подписок: {m_cnt})\n'
            f'• Тарифов: {pl_cnt} · Подтверждённых оплат: {p_cnt}\n'
            f'• {auto_line}\n\n'
            'Сжатый GZIP-бэкап (.json.gz) сохраняет всю базу целиком (подписки, оплаты, тарифы, сделки, сетапы, настройки, промокоды, рефералов и UTM-метки).\n'
            'Быстрая команда в любой момент: /backup',
            [
                [('📥 Скачать полный бэкап (.json.gz)', 'a:backup_download')],
                [('🗄 Остаток памяти Neon / Render', 'a:storage_quota')],
                [('♻️ Восстановить из файла (.json.gz / .json)', 'a:backup_restore')],
                [('📊 Скачать список подписчиков (.csv)', 'a:export')],
                OWNER_BACK,
            ],
            edit=edit,
        )

    async def _save_showcase_from_message(self, m) -> bool:
        photos = getattr(m, 'photo', None)
        doc = getattr(m, 'document', None)
        file_id = ''
        media_type = 'photo'
        if photos:
            file_id = getattr(photos[-1], 'file_id', '') or ''
            media_type = 'photo'
        elif doc:
            mime = (getattr(doc, 'mime_type', '') or '').lower()
            fname = (getattr(doc, 'file_name', '') or '').lower()
            if mime.startswith('image/') or fname.endswith(('.jpg', '.jpeg', '.png', '.webp', '.gif')):
                file_id = getattr(doc, 'file_id', '') or ''
                media_type = 'document'
        if not file_id:
            return False
        caption = ((getattr(m, 'caption', None) or '')).strip()[:900]
        await asyncio.to_thread(self.db.add_showcase_slide, file_id, media_type, caption, now(), actor=self.admin)
        self.db.run('DELETE FROM settings WHERE key=?', 'owner_prompt')
        slides = self.db.list_showcase_slides()
        await m.answer('✅ Слайд добавлен в витрину!')
        await self.showcase_panel(m, max(0, len(slides) - 1), edit=False)
        return True

    async def _restore_backup_from_message(self, m) -> bool:
        doc = getattr(m, 'document', None)
        if not doc:
            return False
        fname = (getattr(doc, 'file_name', '') or '').lower()
        if fname and not fname.endswith(('.json', '.json.gz', '.gz')):
            await m.answer('⚠️ Нужен файл резервной копии в формате .json или .json.gz.')
            return True
        file_size = getattr(doc, 'file_size', 0) or 0
        if isinstance(file_size, int) and file_size > MAX_BACKUP_FILE_BYTES:
            await m.answer('⚠️ Файл резервной копии превышает лимит 20 МБ.')
            return True
        raw = getattr(doc, 'raw_bytes', None)
        file_id = getattr(doc, 'file_id', '') or ''
        if raw is None and file_id:
            try:
                f_info = await self.bot.get_file(file_id)
                info_size = getattr(f_info, 'file_size', 0) or 0
                if isinstance(info_size, int) and info_size > MAX_BACKUP_FILE_BYTES:
                    await m.answer('⚠️ Файл резервной копии превышает лимит 20 МБ.')
                    return True
                f_path = getattr(f_info, 'file_path', None)
                if isinstance(f_path, str) and f_path:
                    buf = io.BytesIO()
                    await self.bot.download_file(f_path, destination=buf)
                    raw = buf.getvalue()
            except Exception:
                raw = None
        if not isinstance(raw, (bytes, bytearray)) or not raw:
            await m.answer('⚠️ Не удалось прочитать файл. Отправьте .json / .json.gz документ ещё раз.')
            return True
        try:
            payload = await asyncio.to_thread(_decode_backup_payload, raw)
            counts = await asyncio.to_thread(self.db.import_full_backup, payload, self.admin)
        except (OSError, EOFError, UnicodeDecodeError, json.JSONDecodeError, ValueError, zlib.error) as exc:
            await m.answer(f'⚠️ Файл не распознан как корректный бэкап бота ({exc}).')
            return True
        self.db.run('DELETE FROM settings WHERE key=?', 'owner_prompt')
        self.expiry_changed.set()
        await m.answer(
            '✅ База данных полностью восстановлена из бэкапа!\n\n'
            f'• Пользователей: {counts.get("users", 0)}\n'
            f'• Подписок: {counts.get("memberships", 0)}\n'
            f'• Тарифов: {counts.get("plans", 0)}\n'
            f'• Оплат: {counts.get("payments", 0)}'
        )
        await self.backup_panel(m, edit=False)
        return True

    async def _prepare_segmented_broadcast(self, m, source_mid: int, segment: str):
        seg = segment if segment in SEG_LABELS else 'all'
        count = len(self.db.broadcast_recipients(seg, self.admin, now()))
        label = SEG_LABELS[seg]
        msg = await m.answer(
            f'📣 Подтверждение рассылки\n'
            f'Аудитория: {label}\n'
            f'Получателей: {count}',
            reply_markup=keyboard(
                [('🚀 Отправить рассылку', f'a:confirm_bcast_seg:{seg},{source_mid},0')],
                [('💳 Отправить + кнопка «Выбрать тариф»', f'a:confirm_bcast_seg:{seg},{source_mid},1')],
                [('✖️ Отмена', 'a:broadcast_ui')],
            ),
        )
        self.db.set('broadcast_seg_confirmation', f'{msg.message_id}:{seg}:{source_mid}')
        return msg

    async def _save_cover_from_message(self, m) -> bool:
        photos = getattr(m, 'photo', None)
        doc = getattr(m, 'document', None)
        saved_val = ''
        if photos:
            saved_val = getattr(photos[-1], 'file_id', '') or ''
        elif doc:
            mime = (getattr(doc, 'mime_type', '') or '').lower()
            fname = (getattr(doc, 'file_name', '') or '').lower()
            if mime.startswith('image/') or fname.endswith(('.jpg', '.jpeg', '.png', '.webp', '.gif')):
                fid = getattr(doc, 'file_id', '') or ''
                if fid:
                    saved_val = f'doc:{fid}'
        if not saved_val:
            return False
        self.db.set('welcome_photo', saved_val)
        self.db.run('DELETE FROM settings WHERE key=?', 'owner_prompt')
        await m.answer('✅ Обложка приветствия сохранена!')
        await self.cover_panel(m, edit=False)
        return True

    async def owner_photo(self, m):
        raw = self.db.get('owner_prompt')
        data = json.loads(raw) if raw else None
        if not data or data['expires'] <= now():
            return
        if data['act'] == 'channel_add':
            if not await self._handle_channel_add_message(m):
                await m.answer('Перешлите пост напрямую из вашего закрытого канала или отправьте его ID (-100...).')
        elif data['act'] == 'cover':
            await self._save_cover_from_message(m)
        elif data['act'] == 'showcase_add':
            await self._save_showcase_from_message(m)
        elif data['act'] in {'broadcast', 'broadcast_seg'}:
            self.db.run('DELETE FROM settings WHERE key=?', 'owner_prompt')
            await self._prepare_segmented_broadcast(m, m.message_id, data.get('segment', 'all'))

    async def owner_media(self, m):
        raw = self.db.get('owner_prompt')
        data = json.loads(raw) if raw else None
        if not data or data['expires'] <= now():
            return
        if data['act'] == 'channel_add':
            if not await self._handle_channel_add_message(m):
                await m.answer('Перешлите пост напрямую из вашего закрытого канала или отправьте его ID (-100...).')
        elif data['act'] == 'cover':
            if not await self._save_cover_from_message(m):
                await m.answer('Пришлите картинку (фотографию или изображение JPG/PNG) либо отправьте дефис (-), чтобы удалить обложку.')
        elif data['act'] == 'showcase_add':
            if not await self._save_showcase_from_message(m):
                await m.answer('Пришлите скриншот (фотографию или изображение JPG/PNG). Можно добавить описание прямо в подписи к фото.')
        elif data['act'] == 'restore_backup':
            if not await self._restore_backup_from_message(m):
                await m.answer('Пришлите файл резервной копии (.json.gz или старый .json), скачанный ранее через /backup.')
        elif data['act'] in {'broadcast', 'broadcast_seg'}:
            if getattr(m, 'video', None) or getattr(m, 'document', None) or getattr(m, 'animation', None) or getattr(m, 'audio', None) or getattr(m, 'voice', None) or getattr(m, 'sticker', None):
                self.db.run('DELETE FROM settings WHERE key=?', 'owner_prompt')
                await self._prepare_segmented_broadcast(m, m.message_id, data.get('segment', 'all'))

    async def person(self, m, uid, *, edit=True):
        info = await asyncio.to_thread(self.db.user_summary, uid)
        u, prof, r = info['user'], info['profile'], info['membership']
        wl = info.get('whitelisted', False)
        fr = info.get('freeze')
        if not u and not r and not prof and not wl:
            return await self.panel(m, 'Нет записи с таким ID. Попросите пользователя запустить бота.', [[('‹ Подписчики', 'a:people')]], edit=edit)
        name_parts = []
        if prof and prof['full_name']:
            name_parts.append(prof['full_name'])
        if prof and prof['username']:
            name_parts.append(f'@{prof["username"]}')
        who = (' · '.join(name_parts) + '\n') if name_parts else ''
        if fr:
            rem_days = max(1, (fr['remaining_sec'] + 43200) // DAY)
            status = f'❄️ На паузе (~{rem_days} дн. сохранено · авто-разморозка {utc(fr["max_until"])})'
        elif r:
            status = f'{"🟢 Активна: " if r["until"] > now() else "⚪ Истекла: "}{utc(r["until"])}'
        else:
            status = 'Подписки ещё не было.'
        if wl:
            status += '\n🛡 Белый список: ДА (иммунитет от удаления)'
        act_chs = await asyncio.to_thread(
            self.db.user_active_channels, uid, self.admin, self.channel, self.setting_text('resource_label'), now()
        )
        if act_chs:
            status += '\n📺 Доступ к каналам: ' + ', '.join(c['title'] for c in act_chs)
        rub_str = f' ({info["paid_rub"]} ₽)' if info['paid_rub'] else ''
        wl_lbl = '🛡 Убрать из белого списка' if wl else '🛡 В белый список'
        return await self.panel(
            m,
            f'👤 КАРТОЧКА УЧАСТНИКА · ID {uid}\n{who}\n'
            f'{status}\n'
            f'Оплат: {info["paid_count"]}{rub_str}\n'
            f'Запусков /start: {u["starts"] if u else 0}',
            [
                [('➕ +7 дн.', f'a:quick_grant:{uid},7'),
                 ('➕ +30 дн.', f'a:quick_grant:{uid},30'),
                 ('♾ Навсегда', f'a:quick_grant:{uid},{FOREVER_DAYS}')],
                [('✉️ Написать от бота', f'a:dm_user:{uid}'),
                 ('🚫 Забрать доступ', f'a:revoke_user:{uid}')],
                [('📝 Свой срок (дней)', f'a:grant_for:{uid}'),
                 (wl_lbl, f'a:wl_toggle:{uid}')],
                [('‹ Подписчики', 'a:people')],
            ],
            edit=edit,
        )

    async def prompt(self, m, act, text, **payload):
        # A single owner draft, tied to a reply to this exact message, survives redeploys.
        item = await m.answer(text + '\n\nОтветьте на это сообщение. Отмена: /cancel',
                              reply_markup=ForceReply(input_field_placeholder='Введите значение'))
        self.db.set('owner_prompt', json.dumps(dict(act=act, mid=item.message_id, expires=now()+1800, **payload)))

    async def owner_text(self, m):
        if m.text == '/cancel':
            return await self.cancel_command(m)
        raw = self.db.get('owner_prompt')
        data = json.loads(raw) if raw else None
        if data and data['expires'] > now():
            return await self._process_owner_prompt(m, data)

    async def cancel_command(self, m):
        if m.from_user.id == self.admin:
            self.db.run('DELETE FROM settings WHERE key=?', 'owner_prompt')
            return await self.panel(m, 'Ввод отменён. Уже сохранённые изменения остались.', [OWNER_BACK], edit=False)

    async def admin_reply(self, m):
        if m.text == '/cancel':
            return await self.cancel_command(m)
        raw = self.db.get('owner_prompt')
        data = json.loads(raw) if raw else None
        if not data or data['mid'] != m.reply_to_message.message_id:
            return await super().admin_reply(m)
        if data['expires'] <= now():
            self.db.run('DELETE FROM settings WHERE key=?', 'owner_prompt')
            return await m.answer('Время ввода истекло. Откройте нужный раздел ещё раз.')
        return await self._process_owner_prompt(m, data)

    async def _process_owner_prompt(self, m, data):
        act = data['act']
        text = ((getattr(m, 'text', None) or getattr(m, 'caption', None)) or '').strip()
        if act == 'channel_add':
            if await self._handle_channel_add_message(m):
                return
            return await m.answer(
                'Перешлите сюда любое сообщение из вашего закрытого канала (где бот назначен админом) '
                'или отправьте его числовой ID в формате -1001234567890 Название.'
            )
        if act == 'tinvest_token':
            if not text:
                return await m.answer('Отправьте Read-Only токен Т-Инвестиций (начинается с t.) одним сообщением.')
            if hasattr(m, 'delete'):
                with suppress(TelegramAPIError):
                    await m.delete()
            if text == '-':
                await asyncio.to_thread(self.db.set_tinkoff_token, '', actor=self.admin, at=now())
                self.db.run('DELETE FROM settings WHERE key=?', 'owner_prompt')
                return await self.tinvest_panel(m, notice='⚪ Токен Т-Инвестиций отключён.', edit=False)
            from terminal import MarketHub
            hub = MarketHub()
            try:
                chk = await hub.verify_tinkoff_token(text)
            finally:
                await hub.close()
            if not chk.get('ok'):
                return await m.answer(
                    f'⚠️ {chk.get("error")}\n\nПроверьте токен и отправьте его ещё раз (или /cancel для отмены).'
                )
            await asyncio.to_thread(self.db.set_tinkoff_token, text, actor=self.admin, at=now())
            self.db.run('DELETE FROM settings WHERE key=?', 'owner_prompt')
            sber_str = f' (проверка SBER: {chk["sber_price"]} ₽)' if chk.get('sber_price') else ''
            return await self.tinvest_panel(
                m,
                notice=f'✅ <b>Токен Т-Инвестиций проверен и подключён!</b>{escape(sber_str)}\nСообщение с ключом удалено из чата для безопасности.',
                edit=False,
            )
        if act == 'cover':
            if await self._save_cover_from_message(m):
                return
            if text == '-':
                self.db.run("DELETE FROM settings WHERE key='welcome_photo'")
                self.db.run('DELETE FROM settings WHERE key=?', 'owner_prompt')
                await m.answer('Обложка приветствия удалена.')
                return await self.cover_panel(m, edit=False)
            return await m.answer('Пришлите фотографию (картинку) в этот чат или отправьте дефис (-), чтобы удалить обложку.')
        if act == 'showcase_add':
            if await self._save_showcase_from_message(m):
                return
            return await m.answer('Пришлите фотографию (скриншот сделок или отзыва). Описание можно написать прямо в подписи к картинке.')
        if act == 'restore_backup':
            if await self._restore_backup_from_message(m):
                return
            return await m.answer('Прикрепите и отправьте файл резервной копии (.json.gz или старый .json), скачанный ранее через /backup.')
        if act in {'broadcast', 'broadcast_seg'}:
            if not (getattr(m, 'text', None) or getattr(m, 'photo', None) or getattr(m, 'video', None)
                    or getattr(m, 'document', None) or getattr(m, 'animation', None)
                    or getattr(m, 'audio', None) or getattr(m, 'voice', None) or getattr(m, 'sticker', None)):
                return await m.answer('Для рассылки отправьте текст, фото, видео, голосовое или файл.')
            self.db.run('DELETE FROM settings WHERE key=?', 'owner_prompt')
            return await self._prepare_segmented_broadcast(m, m.message_id, data.get('segment', 'all'))
        if not text:
            return await m.answer('Для этого действия нужен текст. Ответьте на исходное приглашение ещё раз.')
        reply = None
        if act == 'new_title':
            if len(text) > 32 or '\n' in text:
                return await m.answer('Название — одна строка, до 32 символов. Ответьте на приглашение ещё раз.')
            return await self.prompt(m, 'new_days', 'Шаг 2/3. На сколько дней выдавать доступ? Введите число от 1 до 365 (или 0 = ♾ Навсегда).', title=text)
        elif act == 'new_days':
            raw_days = decimal(text, 5)
            if raw_days is None or not (raw_days == 0 or raw_days == FOREVER_DAYS or 1 <= raw_days <= 365):
                return await m.answer('Введите число от 1 до 365 (или 0 для тарифа «Навсегда»).')
            days = FOREVER_DAYS if raw_days == 0 else raw_days
            return await self.prompt(m, 'new_description', 'Шаг 3/3. Опишите доступ (до 800 символов). Чтобы пропустить, отправьте дефис: -',
                                     title=data['title'], days=days)
        elif act == 'new_description':
            if len(text) > 800:
                return await m.answer('В описании может быть до 800 символов.')
            ident = self.db.create_plan(data['title'], data['days'], 0, '' if text == '-' else text, actor=self.admin)
            await m.answer('Черновик создан. Проверьте детали, укажите цену и нажмите «Опубликовать», когда будете готовы.')
            reply = self.admin_rate(m, ident, edit=False)
        elif act == 'field':
            ident, name = data['ident'], data['name']
            if not self.rate(ident):
                return await m.answer('Тариф больше не найден.')
            if name == 'description':
                if len(text) > 800:
                    return await m.answer('Описание: не больше 800 символов.')
                self.db.edit_plan(ident, {'description': '' if text == '-' else text}, self.admin)
            elif name == 'title':
                if len(text) > 32 or '\n' in text:
                    return await m.answer('Название: одна строка, до 32 символов.')
                self.db.edit_plan(ident, {'title': text}, self.admin)
            elif name == 'days':
                raw_val = decimal(text, 5)
                if raw_val is None or not (raw_val == 0 or raw_val == FOREVER_DAYS or 1 <= raw_val <= 365):
                    return await m.answer('Введите число от 1 до 365 (или 0 для «Навсегда»).')
                value = FOREVER_DAYS if raw_val == 0 else raw_val
                self.db.edit_plan(ident, {name: value}, self.admin)
            elif name == 'stars':
                value = decimal(text, 7)
                if value is None or value > 1000000:
                    return await m.answer('Введите стоимость в рублях от 0 до 1000000.')
                self.db.edit_plan(ident, {'stars': value}, self.admin)
            elif name == 'old_price':
                value = decimal(text, 7)
                if value is None or value > 1000000:
                    return await m.answer('Введите старую цену в рублях от 0 до 1000000 (0 — убрать зачёркнутую цену).')
                self.db.edit_plan(ident, {'old_price': value}, self.admin)
            reply = self.admin_rate(m, ident, edit=False)
        elif act == 'promo_new_code':
            if not re.fullmatch(r'[A-Za-zА-Яа-яЁё0-9_-]{2,24}', text):
                return await m.answer('Код должен быть от 2 до 24 символов (буквы, цифры, дефис) без пробелов.')
            return await self.prompt(m, 'promo_new_pct', f'Промокод {text.upper()} · Шаг 2/3.\nВведите процент скидки от 1 до 99:',
                                     code=text.upper())
        elif act == 'promo_new_pct':
            pct = decimal(text, 2)
            if not pct or not (1 <= pct <= 99):
                return await m.answer('Введите число от 1 до 99 (процент скидки).')
            return await self.prompt(m, 'promo_new_limit',
                                     f'Промокод {data["code"]} (−{pct}%) · Шаг 3/3.\nВведите лимит использований (0 — без лимита):',
                                     code=data['code'], pct=pct)
        elif act == 'promo_new_limit':
            limit = decimal(text, 6)
            if limit is None:
                return await m.answer('Введите целое число от 0 до 999999.')
            self.db.create_promo(data['code'], data['pct'], limit, now(), actor=self.admin)
            await m.answer(f'✅ Промокод {data["code"]} (−{data["pct"]}%) сохранён и включён.')
            reply = self.promos_panel(m, edit=False)
        elif act == 'ref_days':
            days = decimal(text, 2)
            if days is None or days > 90:
                return await m.answer('Введите число бонусных дней от 0 до 90 (0 выключает реферальную награду).')
            self.db.set('referral_days', str(days))
            await m.answer('✅ Настройка реферальной программы сохранена.')
            reply = self.referrals_panel(m, edit=False)
        elif act == 'source_new':
            parts = text.split(maxsplit=1)
            raw_slug = parts[0].lower() if parts else ''
            if raw_slug.startswith('src_'):
                raw_slug = raw_slug[4:]
            if not re.fullmatch(r'[a-z0-9_-]{2,32}', raw_slug):
                return await m.answer('Метка должна быть на латинице (2–32 символа: a-z, 0-9, _ или -). Пример: youtube Ютуб-обзор')
            title = parts[1].strip()[:64] if len(parts) > 1 else ''
            self.db.create_traffic_source(raw_slug, title, now(), actor=self.admin)
            username = await self.bot_username()
            link = f'https://t.me/{username}?start=src_{raw_slug}' if username else f'?start=src_{raw_slug}'
            await m.answer(
                f'✅ UTM-ссылка создана:\n<code>{escape(link)}</code>',
                parse_mode='HTML',
            )
            reply = self.sources_panel(m, edit=False)
        elif act == 'loyalty_pct':
            pct = decimal(text, 2)
            if pct is None or pct > 90:
                return await m.answer('Введите процент скидки от 0 до 90 (0 = выключить авто-скидку).')
            self.db.set('loyalty_discount_pct', str(pct))
            await m.answer(f'✅ Авто-скидка продления сохранена ({pct}%).')
            reply = self.loyalty_panel(m, edit=False)
        elif act == 'freeze_days':
            days = decimal(text, 2)
            if days is None or days > 90:
                return await m.answer('Введите максимальное число дней заморозки от 0 до 90 (0 = выключить).')
            self.db.set('freeze_max_days', str(days))
            await m.answer(f'✅ Лимит заморозки сохранён ({days} дн.).')
            reply = self.freeze_panel(m, edit=False)
        elif act == 'wb_pct':
            pct = decimal(text, 2)
            if pct is None or pct > 90:
                return await m.answer('Введите процент спец-скидки возврата от 0 до 90 (0 = выключить).')
            self.db.set('winback_discount_pct', str(pct))
            await m.answer(f'✅ Авто-оффер возврата сохранён ({pct}%).')
            reply = self.churn_panel(m, edit=False)
        elif act == 'gift_custom':
            parts = text.split(maxsplit=1)
            raw_days = decimal(parts[0], 5) if parts else None
            if raw_days is None or not (raw_days == 0 or raw_days == FOREVER_DAYS or 1 <= raw_days <= 365):
                return await m.answer('Введите срок в днях от 1 до 365 (или 0 = Навсегда) и по желанию комментарий. Пример: 14 Для победителя')
            days = FOREVER_DAYS if raw_days == 0 else raw_days
            note = parts[1].strip()[:64] if len(parts) > 1 else ''
            tok = self.db.create_gift_link(days, note, now(), actor=self.admin)
            username = await self.bot_username()
            link = f'https://t.me/{username}?start=gift_{tok}' if username else f'?start=gift_{tok}'
            await m.answer(
                f'🎁 Подарочная ссылка на <b>{format_days(days)}</b> готова:\n<code>{escape(link)}</code>',
                parse_mode='HTML',
            )
            reply = self.gifts_panel(m, edit=False)
        elif act == 'wl_add':
            parts = text.split(maxsplit=1)
            raw_id = parts[0].strip() if parts else ''
            uid = decimal(raw_id, 16)
            if not uid and raw_id.startswith('@'):
                matches = self.db.search_users(raw_id)
                if len(matches) == 1:
                    uid = matches[0]['uid']
            if not uid:
                return await m.answer('Введите числовой Telegram ID (или известный боту @username) и при желании пометку. Пример: 123456789 Модератор')
            note = parts[1].strip()[:64] if len(parts) > 1 else ''
            self.db.add_whitelist(uid, note, now(), actor=self.admin)
            await m.answer(f'🛡 ID {uid} добавлен в белый список.')
            reply = self.whitelist_panel(m, edit=False)
        elif act == 'design':
            key = data['key']
            cap = DESIGN[key][2]
            if len(text) > cap or (cap == 25 and '\n' in text):
                return await m.answer(f'Введите не более {cap} символов. Для названия кнопки нужна одна строка.')
            dbkey = 'welcome' if key == 'welcome' else 'text:' + key
            if text == '-':
                self.db.run('DELETE FROM settings WHERE key=?', dbkey)
            else:
                self.db.set(dbkey, text)
            await m.answer('Настройка сохранена.')
            reply = self.requisites_panel(m, edit=False) if key in {'requisites', 'payment_note'} else self.design(m, edit=False)
        elif act == 'payment_find':
            if len(text) > 256 or '\n' in text:
                return await m.answer('Введите ID одной строкой (до 256 символов).')
            reply = self.payment_detail(m, text, edit=False)
        elif act == 'find':
            matches = self.db.search_users(text)
            if not matches:
                if text.isdecimal():
                    reply = self.person(m, int(text), edit=False)
                else:
                    reply = self.panel(m, f'🔎 По запросу «{text[:64]}» ничего не найдено.',
                                       [[('🔎 Искать снова', 'a:find')], [('‹ Подписчики', 'a:people')]], edit=False)
            elif len(matches) == 1:
                reply = self.person(m, matches[0]['uid'], edit=False)
            else:
                rows = []
                for item in matches[:10]:
                    lbl = f'ID {item["uid"]}'
                    if item['username']:
                        lbl = f'@{item["username"]} · ' + lbl
                    elif item['full_name']:
                        lbl = f'{item["full_name"][:20]} · ' + lbl
                    rows.append([(lbl, f'a:person:{item["uid"]}')])
                rows.append([('‹ Подписчики', 'a:people')])
                reply = self.panel(m, f'🔎 Найдено совпадений: {len(matches)}\nВыберите карточку:', rows, edit=False)
        elif act == 'dm_user':
            target_uid = data['uid']
            try:
                await self.bot.send_message(target_uid, f'✉️ Сообщение от владельца проекта:\n\n{text}',
                                            reply_markup=keyboard(MENU_HOME))
                await m.answer(f'✅ Сообщение доставлено пользователю ID {target_uid}.')
            except TelegramAPIError:
                await m.answer(f'⚠️ Не удалось доставить сообщение пользователю ID {target_uid}.')
            reply = self.person(m, target_uid, edit=False)
        elif act in {'grant', 'grant_for', 'extend'}:
            if act == 'grant':
                if not re.fullmatch(r'[0-9]{1,16}\s+[0-9]{1,5}', text):
                    return await m.answer('Введите ID и срок через пробел (0 = Навсегда). Пример: 123456789 30')
                values = text.split()
            elif act == 'grant_for':
                values = [str(data['uid']), text]
            else:
                values = [text]
            last_num = decimal(values[-1], 5)
            if act == 'extend':
                if not last_num or last_num > 365:
                    return await m.answer('Введите срок от 1 до 365 дней.')
            elif last_num is None or not (last_num == 0 or last_num == FOREVER_DAYS or 1 <= last_num <= 365):
                return await m.answer('Введите срок от 1 до 365 дней (или 0 = Навсегда).')
            reply = self.admin_command(m, SimpleNamespace(command='extend' if act == 'extend' else 'grant', args=' '.join(values)))
        self.db.run('DELETE FROM settings WHERE key=?', 'owner_prompt')
        if reply:
            await reply

    async def admin_button(self, q):
        callback_started = time.perf_counter()
        if q.from_user.id != self.admin:
            return await safe_answer(q, 'Нет доступа.', show_alert=True)
        act, _, arg = q.data[2:].partition(':')
        extra = {
            'home', 'stats', 'tariffs', 'settings', 'rate', 'toggle', 'new_rate', 'field', 'forever_plan',
            'trial_setup', 'trial_set', 'people', 'person', 'find', 'active', 'soon', 'expired',
            'grant', 'grant_for', 'quick_grant', 'revoke_user', 'dm_user', 'extend',
            'design', 'texts', 'menu_design', 'text', 'preview',
            'broadcast_ui', 'broadcast', 'bcast_seg', 'confirm_bcast_seg',
            'reviews', 'review', 'close', 'export', 'giveaway', 'giveaway_prepare', 'giveaway_draw',
            'payments', 'payment_find', 'payment_detail', 'payment_exclude', 'payment_restore', 'sales_pause', 'audit', 'audit_one', 'audit_csv',
            'requests', 'request_detail', 'request_approve', 'request_deny', 'request_reask', 'reask_r',
            'requisites', 'promos', 'promo_new', 'promo_toggle',
            'referrals', 'ref_days', 'cover', 'cover_upload', 'cover_delete',
            'showcase', 'showcase_add', 'showcase_del',
            'sources', 'source_new', 'source_del',
            'loyalty_setup', 'loyalty_set', 'loyalty_custom',
            'freeze_setup', 'freeze_set', 'freeze_custom',
            'gifts', 'gift_make', 'gift_custom', 'gift_del',
            'churn', 'wb_set', 'wb_custom',
            'whitelist', 'wl_add', 'wl_del', 'wl_toggle', 'wl_grant', 'kick_stowaway',
            'digest_panel', 'digest_toggle', 'digest_now',
            'backup_panel', 'backup_download', 'backup_restore',
            'storage_quota', 'storage_trim',
            'terminal', 'terminal_rotate', 'toggle_owner_acc', 'toggle_demo_tour', 'toggle_setup_radar',
            'weekly_report', 'weekly_toggle', 'weekly_preview', 'weekly_post_ch', 'weekly_push_leads',
            'tinvest_panel', 'tinvest_set', 'tinvest_test', 'tinvest_clear',
            'channels', 'ch_add', 'ch_view', 'ch_tog', 'ch_rot', 'ch_del', 'ch_plan_tog',
            'rate_channels', 'rate_ch_tog', 'rate_ch_all', 'rate_ch_none',
        }
        if act not in extra:
            return await super().admin_button(q)
        ack_started = time.perf_counter()
        await safe_answer(q)
        ack_ms = (time.perf_counter() - ack_started) * 1000.0
        m = q.message
        token = self._mark_panel_click(m)
        dispatch_started = time.perf_counter()
        try:
            return await self._dispatch_admin_button(m, act, arg)
        finally:
            dispatch_ms = (time.perf_counter() - dispatch_started) * 1000.0
            if token is not None:
                _NAV_CTX.reset(token)
            total_ms = (time.perf_counter() - callback_started) * 1000.0
            log = UI_LOG.info if total_ms >= 250.0 or ack_ms >= 150.0 else UI_LOG.debug
            log(
                'telegram callback admin action=%s ack_ms=%.1f dispatch_ms=%.1f total_ms=%.1f',
                act, ack_ms, dispatch_ms, total_ms,
            )

    async def _dispatch_admin_button(self, m, act: str, arg: str):
        if act == 'home':
            return await self.panel(m, '⚙️ УПРАВЛЕНИЕ ПРОЕКТОМ\n\nТарифы, реквизиты, промокоды, рефералы и проверка чеков.', markup=OWNER_MENU)
        if act == 'terminal':
            return await self.terminal_panel(m, self.admin, owner_mode=True, rotate=False)
        if act == 'weekly_report':
            d_val = decimal(arg, 4) or 7
            return await self.weekly_report_panel(m, d_val)
        if act == 'weekly_toggle':
            d_val = decimal(arg, 4) or 7
            new_v = '0' if self.weekly_report_auto_enabled() else '1'
            await asyncio.to_thread(self.db.set, 'weekly_report_auto', new_v)
            return await self.weekly_report_panel(m, d_val)
        if act == 'weekly_preview':
            d_val = decimal(arg, 4) or 7
            rep = await asyncio.to_thread(self.db.weekly_terminal_report, d_val)
            png_bytes = await asyncio.to_thread(self._render_weekly_report_png, rep)
            with suppress(TelegramAPIError):
                await self.bot.send_photo(
                    self.admin,
                    photo=BufferedInputFile(png_bytes, filename=f'preview_{d_val}d.png'),
                    caption=self._weekly_report_caption(rep, for_leads=False),
                    parse_mode='HTML',
                )
            return await self.weekly_report_panel(m, d_val)
        if act == 'weekly_post_ch':
            d_val = decimal(arg, 4) or 7
            sent_n = await self.send_weekly_report_to_channels(d_val)
            return await self.panel(
                m,
                f'✅ PNG-отчёт итогов за {d_val} дн. опубликован в закрытые каналы клуба (отправлено: {sent_n}).',
                [[('‹ Назад к отчёту', f'a:weekly_report:{d_val}')], OWNER_BACK],
            )
        if act == 'weekly_push_leads':
            d_val = decimal(arg, 4) or 7
            sent_n = await self.push_weekly_report_to_leads(d_val)
            return await self.panel(
                m,
                f'🔥 Конверсионный PNG-отчёт за {d_val} дн. с кнопкой «Выбрать тариф» доставлен {sent_n} чел. (не покупавшим и с истекшей подпиской)!',
                [[('‹ Назад к отчёту', f'a:weekly_report:{d_val}')], OWNER_BACK],
            )
        if act == 'terminal_rotate':
            return await self.terminal_panel(m, self.admin, owner_mode=True, rotate=True)
        if act == 'toggle_owner_acc':
            next_hidden = not self.db.is_owner_account_hidden()
            await asyncio.to_thread(self.db.set_owner_account_hidden, next_hidden)
            return await self.terminal_panel(m, self.admin, owner_mode=True, rotate=False)
        if act == 'toggle_demo_tour':
            next_tour = not self.db.is_demo_tournament_enabled()
            await asyncio.to_thread(self.db.set_demo_tournament_enabled, next_tour)
            return await self.terminal_panel(m, self.admin, owner_mode=True, rotate=False)
        if act == 'toggle_setup_radar':
            current = str(self.db.get('terminal_setup_radar_enabled', '0') or '0').strip().lower() in {'1', 'true', 'yes', 'on'}
            await asyncio.to_thread(self.db.set, 'terminal_setup_radar_enabled', '0' if current else '1')
            return await self.terminal_panel(m, self.admin, owner_mode=True, rotate=False)
        if act == 'tinvest_panel':
            return await self.tinvest_panel(m)
        if act == 'tinvest_set':
            return await self.prompt(
                m,
                'tinvest_token',
                '🔑 Отправьте Read-Only токен T-Invest API («Только для чтения», начинается с t.).\n'
                'Бот сразу проверит связь с Т-Инвестициями, сохранит токен в базе и удалит ваше сообщение с ключом из истории чата.',
            )
        if act == 'tinvest_clear':
            await asyncio.to_thread(self.db.set_tinkoff_token, '', actor=self.admin, at=now())
            return await self.tinvest_panel(m, notice='⚪ Токен Т-Инвестиций удалён из базы.')
        if act == 'tinvest_test':
            cur_tok = self.db.get_tinkoff_token() or (os.getenv('TINKOFF_TOKEN', '') or os.getenv('TINVEST_TOKEN', '')).strip()
            if not cur_tok:
                return await self.tinvest_panel(m, notice='⚠️ Токен ещё не задан.')
            from terminal import MarketHub
            hub = MarketHub()
            try:
                chk = await hub.verify_tinkoff_token(cur_tok)
            finally:
                await hub.close()
            if chk.get('ok'):
                msg_ok = f'✅ Связь с T-Invest API отличная! Последняя цена SBER: <b>{chk.get("sber_price") or "OK"} ₽</b>'
                return await self.tinvest_panel(m, notice=msg_ok)
            return await self.tinvest_panel(m, notice=f'⚠️ {escape(str(chk.get("error") or "Ошибка"))}')
        if act == 'channels':
            return await self.channels_panel(m)
        if act == 'ch_add':
            return await self.prompt(
                m,
                'channel_add',
                '📺 ПОДКЛЮЧЕНИЕ НОВОГО КАНАЛА ИЛИ ЧАТА\n\n'
                '1. Добавьте этого бота в администраторы вашего закрытого канала или супергруппы '
                '(включите права «Пригласительные ссылки» и «Блокировка участников»).\n'
                '2. Перешлите сюда ЛЮБОЕ сообщение из этого канала ИЛИ отправьте его ID в формате:\n'
                '-1001234567890 Название канала',
            )
        if act == 'ch_view':
            if re.fullmatch(r'-?[0-9]{1,18}', arg):
                return await self.channel_detail_panel(m, int(arg))
            return await self.channels_panel(m)
        if act == 'ch_tog':
            if re.fullmatch(r'-?[0-9]{1,18}', arg):
                cid = int(arg)
                cur = await asyncio.to_thread(self.db.one, 'SELECT enabled FROM club_channels WHERE chat_id=?', cid)
                new_en = not bool(cur['enabled']) if cur else True
                await asyncio.to_thread(self.db.toggle_club_channel, cid, new_en, actor=self.admin, at=now())
                return await self.channel_detail_panel(m, cid)
            return await self.channels_panel(m)
        if act == 'ch_rot':
            if re.fullmatch(r'-?[0-9]{1,18}', arg):
                cid = int(arg)
                try:
                    async with self.access_lock:
                        await self.invite(cid, rotate=True)
                    await m.answer('✅ Пригласительная ссылка для этого канала перевыпущена.')
                except TelegramAPIError:
                    await m.answer('⚠️ Не удалось перевыпустить ссылку. Проверьте права бота в этом канале.')
                return await self.channel_detail_panel(m, cid)
            return await self.channels_panel(m)
        if act == 'ch_del':
            if re.fullmatch(r'-?[0-9]{1,18}', arg):
                await asyncio.to_thread(self.db.delete_club_channel, int(arg), actor=self.admin, at=now())
            return await self.channels_panel(m)
        if act == 'ch_plan_tog':
            raw_cid, _, raw_pid = arg.partition(',')
            if re.fullmatch(r'-?[0-9]{1,18}', raw_cid) and raw_pid.isdecimal():
                cid, pid = int(raw_cid), int(raw_pid)
                await asyncio.to_thread(
                    self.db.toggle_plan_channel, pid, cid, default_channel=self.channel, actor=self.admin, at=now()
                )
                return await self.channel_detail_panel(m, cid)
            return await self.channels_panel(m)
        if act == 'rate_channels':
            pid = decimal(arg, 10)
            if pid:
                return await self.rate_channels_panel(m, pid)
            return await self.tariffs(m)
        if act == 'rate_ch_tog':
            raw_pid, _, raw_cid = arg.partition(',')
            pid = decimal(raw_pid, 10)
            if pid and re.fullmatch(r'-?[0-9]{1,18}', raw_cid):
                await asyncio.to_thread(
                    self.db.toggle_plan_channel, pid, int(raw_cid), default_channel=self.channel, actor=self.admin, at=now()
                )
                return await self.rate_channels_panel(m, pid)
            return await self.tariffs(m)
        if act in {'rate_ch_all', 'rate_ch_none'}:
            pid = decimal(arg, 10)
            if pid:
                if act == 'rate_ch_all':
                    chs = await asyncio.to_thread(
                        self.db.list_club_channels, only_enabled=True, default_channel=self.channel, default_title=self.setting_text('resource_label')
                    )
                    cids = [int(c['chat_id']) for c in chs]
                else:
                    cids = []
                await asyncio.to_thread(self.db.set_plan_channels, pid, cids, actor=self.admin, at=now())
                return await self.rate_channels_panel(m, pid)
            return await self.tariffs(m)
        if act == 'freeze_setup':
            return await self.freeze_panel(m)
        if act == 'freeze_set':
            days = decimal(arg, 2)
            if days is not None and days <= 90:
                await asyncio.to_thread(self.db.set, 'freeze_max_days', str(days))
            return await self.freeze_panel(m)
        if act == 'freeze_custom':
            return await self.prompt(
                m,
                'freeze_days',
                f'Сейчас лимит заморозки: {self.freeze_max_days()} дн.\n'
                'Введите максимальное число дней от 0 до 90 (0 = выключить заморозку):',
            )
        if act == 'gifts':
            return await self.gifts_panel(m)
        if act == 'gift_make':
            days = decimal(arg, 5)
            if days:
                tok = await asyncio.to_thread(self.db.create_gift_link, days, '', now(), actor=self.admin)
                username = await self.bot_username()
                link = f'https://t.me/{username}?start=gift_{tok}' if username else f'?start=gift_{tok}'
                await m.answer(
                    f'🎁 Одноразовая ссылка на <b>{format_days(days)}</b> готова:\n<code>{escape(link)}</code>',
                    parse_mode='HTML',
                )
            return await self.gifts_panel(m)
        if act == 'gift_custom':
            return await self.prompt(
                m,
                'gift_custom',
                '🎁 Введите срок в днях (1–365 или 0 = Навсегда) и через пробел пометку для себя.\n'
                'Примеры:\n'
                '• 14 Розыгрыш в канале\n'
                '• 0 Подарок другу',
            )
        if act == 'gift_del':
            if arg:
                await asyncio.to_thread(self.db.delete_gift_link, arg, actor=self.admin)
            return await self.gifts_panel(m)
        if act == 'churn':
            return await self.churn_panel(m)
        if act == 'wb_set':
            pct = decimal(arg, 2)
            if pct is not None and pct <= 90:
                await asyncio.to_thread(self.db.set, 'winback_discount_pct', str(pct))
            return await self.churn_panel(m)
        if act == 'wb_custom':
            return await self.prompt(
                m,
                'wb_pct',
                f'Сейчас авто-скидка при ответе «Дорого»: {self.winback_discount_pct()}%.\n'
                'Введите новый процент от 0 до 90 (0 = выключить авто-оффер):',
            )
        if act == 'whitelist':
            return await self.whitelist_panel(m)
        if act == 'wl_add':
            return await self.prompt(
                m,
                'wl_add',
                '🛡 Введите Telegram ID (или известный боту @username) и через пробел комментарий.\n'
                'Пример: 123456789 Модератор чата',
            )
        if act == 'wl_del':
            uid = decimal(arg, 16)
            if uid:
                await asyncio.to_thread(self.db.remove_whitelist, uid, actor=self.admin)
            return await self.whitelist_panel(m)
        if act == 'wl_toggle':
            uid = decimal(arg, 16)
            if uid:
                await asyncio.to_thread(self.db.toggle_whitelist, uid, actor=self.admin)
                return await self.person(m, uid)
        if act == 'wl_grant':
            uid = decimal(arg, 16)
            if uid:
                await asyncio.to_thread(self.db.add_whitelist, uid, 'Из уведомления чата', now(), actor=self.admin)
                return await self.panel(
                    m,
                    f'🛡 Пользователь ID {uid} добавлен в белый список — бот больше не будет его беспокоить или исключать.',
                    [[('👤 Карточка участника', f'a:person:{uid}')], OWNER_BACK],
                )
        if act == 'kick_stowaway':
            raw_uid, _, raw_cid = arg.partition(',')
            uid = decimal(raw_uid, 16)
            target_cid = int(raw_cid) if re.fullmatch(r'-?[0-9]{1,18}', raw_cid) else self.channel
            if uid and uid != self.admin:
                try:
                    member = await self.bot.get_chat_member(target_cid, uid)
                    if member.status in {ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR}:
                        return await self.panel(m, f'⚠️ ID {uid} является администратором закрытого чата — бот не может его удалить.', [OWNER_BACK])
                    await self.bot.ban_chat_member(target_cid, uid)
                    with suppress(TelegramAPIError):
                        await self.bot.unban_chat_member(target_cid, uid, only_if_banned=True)
                    return await self.panel(
                        m,
                        f'🚫 Пользователь ID {uid} мягко исключён из закрытого чата (без чёрного списка).',
                        [[('👤 Карточка', f'a:person:{uid}')], OWNER_BACK],
                    )
                except TelegramAPIError as exc:
                    return await self.panel(m, f'⚠️ Не удалось исключить ID {uid} ({type(exc).__name__}). Проверьте права бота в чате.', [OWNER_BACK])
        if act == 'digest_panel':
            return await self.digest_panel(m)
        if act == 'digest_toggle':
            new_val = '0' if self.daily_digest_enabled() else '1'
            await asyncio.to_thread(self.db.set, 'daily_digest_enabled', new_val)
            self.expiry_changed.set()
            return await self.digest_panel(m)
        if act == 'digest_now':
            await self.send_daily_digest(force=True)
            return await self.digest_panel(m)
        if act == 'showcase':
            return await self.showcase_panel(m, decimal(arg, 6) or 0)
        if act == 'showcase_add':
            return await self.prompt(
                m,
                'showcase_add',
                '📸 Пришлите фотографию (скриншот сделок, доходности или отзыв участника).\n'
                'Текст описания напишите прямо в подписи к картинке (до 900 символов).',
            )
        if act == 'showcase_del':
            ident = decimal(arg, 12)
            if ident:
                await asyncio.to_thread(self.db.delete_showcase_slide, ident, actor=self.admin)
            return await self.showcase_panel(m, 0)
        if act == 'sources':
            return await self.sources_panel(m)
        if act == 'source_new':
            return await self.prompt(
                m,
                'source_new',
                '🔗 Введите короткую метку на латинице и (через пробел) понятное название канала/рекламы.\n'
                'Примеры:\n'
                '• youtube Ютуб-обзор\n'
                '• tg_posev Закуп в каналах',
            )
        if act == 'source_del':
            if arg:
                await asyncio.to_thread(self.db.delete_traffic_source, arg, actor=self.admin)
            return await self.sources_panel(m)
        if act == 'loyalty_setup':
            return await self.loyalty_panel(m)
        if act == 'loyalty_set':
            pct = decimal(arg, 2)
            if pct is not None and pct <= 90:
                await asyncio.to_thread(self.db.set, 'loyalty_discount_pct', str(pct))
            return await self.loyalty_panel(m)
        if act == 'loyalty_custom':
            return await self.prompt(
                m,
                'loyalty_pct',
                f'Сейчас авто-скидка за раннее продление: {self.loyalty_discount_pct()}%.\n'
                'Введите новое число от 0 до 90 (0 = выключить):',
            )
        if act == 'backup_panel':
            return await self.backup_panel(m)
        if act == 'storage_quota':
            return await self.storage_quota_panel(m)
        if act == 'storage_trim':
            res = await asyncio.to_thread(self.db.trim_market_storage_cache, 24)
            note = (
                f'🧹 <b>Очистка выполнена:</b> удалено устаревших записей кэша свечей: <b>{res["deleted_cache_rows"]}</b>.'
            )
            return await self.storage_quota_panel(m, note_line=note)
        if act == 'backup_download':
            return await self.send_backup_to_owner(m)
        if act == 'backup_restore':
            return await self.prompt(
                m,
                'restore_backup',
                '♻️ Прикрепите и отправьте файл полного бэкапа (.json.gz или старый .json), скачанный кнопкой «Скачать полный бэкап» или командой /backup.\n\n'
                '⚠️ Данные из бэкапа заменят текущие; таблицы новых функций, отсутствующие в старом файле, могут очиститься. Убедитесь, что выбрана нужная база!',
            )
        if act == 'forever_plan':
            ident = decimal(arg, 10)
            if ident and await asyncio.to_thread(self.rate, ident):
                await asyncio.to_thread(self.db.edit_plan, ident, {'days': FOREVER_DAYS}, self.admin)
                return await self.admin_rate(m, ident)
            return await self.tariffs(m)
        if act == 'quick_grant':
            raw_uid, _, raw_days = arg.partition(',')
            uid, days = decimal(raw_uid, 16), decimal(raw_days, 5)
            if uid and days:
                await asyncio.to_thread(
                    self.db.run,
                    'INSERT INTO users(id,first_seen,last_start,starts) VALUES (?, ?, ?, 0) ON CONFLICT(id) DO NOTHING',
                    uid, now(), now(),
                )
                async with self.access_lock:
                    await asyncio.to_thread(self.db.grant, uid, days, now(), actor=self.admin)
                    self.expiry_changed.set()
                with suppress(TelegramAPIError):
                    await self.access(uid, '🎁 Владелец продлил ваш доступ! ')
                return await self.person(m, uid)
        if act == 'revoke_user':
            uid = decimal(arg, 16)
            if uid and uid != self.admin:
                async with self.access_lock:
                    revoked = await asyncio.to_thread(self.db.revoke_membership, uid, self.admin, now())
                    if revoked:
                        club_cids = [int(c['chat_id']) for c in self.db.list_club_channels(default_channel=self.channel)]
                        for cid in club_cids:
                            with suppress(TelegramAPIError):
                                member = await self.bot.get_chat_member(cid, uid)
                                if is_member(member) and member.status not in {ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR}:
                                    await self.bot.ban_chat_member(cid, uid)
                                    await self.bot.unban_chat_member(cid, uid, only_if_banned=True)
                return await self.person(m, uid)
        if act == 'dm_user':
            uid = decimal(arg, 16)
            if uid:
                return await self.prompt(m, 'dm_user', f'Введите текст сообщения для подписчика ID {uid} (бот доставит его в личку):', uid=uid)
        if act == 'requisites':
            return await self.requisites_panel(m)
        if act == 'promos':
            return await self.promos_panel(m)
        if act == 'promo_new':
            return await self.prompt(m, 'promo_new_code', 'Шаг 1/3. Введите код промокода (например: START15):')
        if act == 'promo_toggle':
            def _flip_promo():
                row = self.db.one('SELECT enabled FROM promo_codes WHERE code=?', arg.upper())
                if row:
                    self.db.toggle_promo(arg, 0 if row['enabled'] else 1, actor=self.admin)
            await asyncio.to_thread(_flip_promo)
            return await self.promos_panel(m)
        if act == 'referrals':
            return await self.referrals_panel(m)
        if act == 'ref_days':
            return await self.prompt(m, 'ref_days', f'Сейчас награда: {self.referral_bonus_days()} дн.\nВведите новое число бонусных дней от 0 до 90 (0 = выключить):')
        if act == 'cover':
            return await self.cover_panel(m)
        if act == 'cover_upload':
            return await self.prompt(m, 'cover', 'Пришлите картинку (фотографию), которая будет показываться подписчикам при /start.')
        if act == 'cover_delete':
            await asyncio.to_thread(self.db.run, "DELETE FROM settings WHERE key='welcome_photo'")
            return await self.cover_panel(m)
        if act == 'stats':
            # Update the visible panel before the aggregate DB query so the button never
            # appears stuck while payments and audience totals are being calculated.
            await self.panel(
                m,
                '⏳ Загружаю статистику и кассу…',
                [OWNER_BACK],
            )
            try:
                s, by_plan = await asyncio.wait_for(
                    asyncio.to_thread(self.db.revenue_stats, now(), self.admin),
                    timeout=15.0,
                )
            except asyncio.TimeoutError:
                UI_LOG.exception('telegram stats panel timed out')
                return await self.panel(
                    m,
                    '⏳ Статистика загружается слишком долго. Данные не потеряны — попробуйте ещё раз через несколько секунд.',
                    [[('🔄 Повторить загрузку', 'a:stats')], OWNER_BACK],
                )
            except Exception:
                UI_LOG.exception('telegram stats panel failed')
                return await self.panel(
                    m,
                    '⚠️ Не удалось открыть статистику из-за ошибки чтения базы данных. Ошибка записана в журнал; попробуйте загрузить ещё раз.',
                    [[('🔄 Повторить загрузку', 'a:stats')], OWNER_BACK],
                )
            plan_lines = '\n'.join(f'• {p["title"]}: {p["sales"]} шт. · {p["revenue"]} ₽' for p in by_plan)
            top_block = f'\n\n🏆 Продажи по тарифам:\n{plan_lines}' if plan_lines else ''
            return await self.panel(
                m,
                f'📊 СТАТИСТИКА И КАССА\n\n'
                f'💰 Выручка по реквизитам:\n'
                f'• За 24 часа: {s["rub_day"]} ₽ (оплат: {s["cnt_day"]})\n'
                f'• За 7 дней: {s["rub_week"]} ₽ (оплат: {s["cnt_week"]})\n'
                f'• За 30 дней: {s["rub_month"]} ₽ (оплат: {s["cnt_month"]})\n'
                f'• За всё время: {s["rub_all"]} ₽ (всего оплат: {s["paid_total"]})\n'
                f'• Исключено вручную из статистики: {s["excluded_total"]} записей'
                f'{top_block}\n\n'
                f'👥 Аудитория:\n'
                f'• Пользователей: {s["users"]} (запусков: {s["starts"]})\n'
                f'• Активные подписки: {s["active"]}\n'
                f'• Пробных выдано: {s["trials"]} · Промокодов исп.: {s["promo_used"]} · Рефералов оплачено: {s["ref_rewarded"]}\n'
                f'• Чеков на проверке сейчас: {s["pending"]}',
                [[('📥 Заявки / Скрины', 'a:requests:0'), ('🧾 Архив обращений', 'a:reviews:0')],
                 [('📅 Итоги сделок (PNG)', 'a:weekly_report:7'), ('☀️ Утренняя сводка', 'a:digest_panel')],
                 [('📉 Отток и возврат', 'a:churn'), ('👥 Подписчики', 'a:people')],
                 [('🗃 Архив оплат', 'a:payments')], OWNER_BACK],
            )
        if act == 'reask_r':
            raw_id, _, reason_key = arg.partition(',')
            return await self.owner_request_panel(m, act, decimal(raw_id, 12) or 0, reason_key=reason_key)
        if act in {'requests', 'request_detail', 'request_approve', 'request_deny', 'request_reask'}:
            return await self.owner_request_panel(m, act, decimal(arg, 12) or 0)
        if act in {'tariffs', 'settings'}:
            return await self.tariffs(m, decimal(arg, 6) or 0)
        if act == 'rate':
            ident = decimal(arg, 10)
            if ident:
                return await self.admin_rate(m, ident)
        if act == 'new_rate':
            return await self.prompt(m, 'new_title', 'Шаг 1/3. Как называется вариант доступа? Введите одну строку до 32 символов.')
        if act in {'field', 'toggle'}:
            raw, _, val = arg.partition(',')
            ident = decimal(raw, 10)
            p = await asyncio.to_thread(self.rate, ident) if ident else None
            if not p:
                return await self.tariffs(m)
            if act == 'toggle' and val in {'0', '1'}:
                if val == '1' and not p['enabled']:
                    enabled_cnt = await asyncio.to_thread(self.db.one, 'SELECT COUNT(*) AS n FROM plans WHERE enabled=1')
                    if enabled_cnt['n'] >= 30:
                        return await m.answer('Можно показать не больше 30 тарифов. Сначала скройте один из действующих.')
                await asyncio.to_thread(self.db.edit_plan, ident, {'enabled': int(val)}, self.admin)
                return await self.admin_rate(m, ident)
            rules = {'title': 'Введите новое название — одна строка до 32 символов.',
                     'description': 'Введите описание до 800 символов. Один дефис (-) убирает описание.',
                     'days': 'Введите срок в днях от 1 до 365 (или 0 для бессрочного тарифа «Навсегда»).',
                     'stars': 'Введите стоимость тарифа в рублях (от 0 до 1000000).',
                     'old_price': 'Введите старую цену в рублях для зачёркнутого ценника со скидкой (или 0, чтобы убрать).',
                     }
            if act == 'field' and val in rules:
                return await self.prompt(m, 'field', f'Тариф #{ident} · {p["title"]}\n\n{rules[val]}', ident=ident, name=val)
        if act in {'trial_setup', 'trial_set'}:
            if act == 'trial_set' and arg in {'0', '1'}:
                await asyncio.to_thread(self.db.set, 'trial_enabled', arg)
            enabled = self.db.get('trial_enabled') == '1'
            return await self.panel(m, f'🎁 ПРОБНЫЙ ДОСТУП: {"ВКЛЮЧЁН" if enabled else "ВЫКЛЮЧЕН"}\n\n'
                                    '24 часа бесплатно. Доступен один раз на аккаунт, если подписки ещё не было. '
                                    'Выключение скрывает предложение, но не отзывает уже выданные дни.',
                                    [[('Выключить' if enabled else 'Включить', f'a:trial_set:{0 if enabled else 1}')], [('‹ Тарифы', 'a:tariffs:0')]])
        if act == 'people':
            return await self.panel(m, '👥 ПОДПИСЧИКИ И ПОИСК\n\nНайдите участника по @username, имени или Telegram ID.', [
                [('🔎 Найти (@ник / имя / ID)', 'a:find'), ('📝 Выдать доступ', 'a:grant')],
                [('🟢 Активные', 'a:active:0'), ('⏳ Истекают за 7 дней', 'a:soon:0')],
                [('🕓 Последние истечения', 'a:expired'), ('＋ Продлить всем', 'a:extend')],
                [('🛡 Белый список', 'a:whitelist'), ('📥 Скачать CSV', 'a:export')],
                OWNER_BACK])
        if act == 'person':
            uid = decimal(arg)
            if uid:
                return await self.person(m, uid)
        if act == 'find':
            return await self.prompt(m, 'find', 'Введите @username, имя или числовой Telegram ID участника:')
        if act in {'grant', 'grant_for', 'extend'}:
            if act == 'grant':
                return await self.prompt(m, 'grant', 'Введите Telegram ID и число дней через пробел (0 = Навсегда). Пример: 123456789 30.')
            if act == 'extend':
                return await self.prompt(m, 'extend', 'На сколько дней продлить все действующие подписки? Введите число от 1 до 365. Перед изменением будет подтверждение.')
            uid = decimal(arg)
            if uid:
                return await self.prompt(m, 'grant_for', f'На сколько дней выдать или продлить доступ для ID {uid}? Введите 1–365 или 0 (= Навсегда).', uid=uid)
        if act in {'active', 'soon', 'expired'}:
            page = decimal(arg, 6) or 0
            t = now()
            if act == 'soon':
                found = await asyncio.to_thread(
                    self.db.all,
                    'SELECT uid,until FROM memberships WHERE until>? AND until<=? ORDER BY until,uid LIMIT ? OFFSET ?',
                    t, t + 7 * DAY, PAGE + 1, page * PAGE,
                )
                title = 'ИСТЕКАЮТ В БЛИЖАЙШИЕ 7 ДНЕЙ'
            elif act == 'active':
                found = await asyncio.to_thread(
                    self.db.all,
                    'SELECT uid,until FROM memberships WHERE until>? ORDER BY until,uid LIMIT ? OFFSET ?',
                    t, PAGE + 1, page * PAGE,
                )
                title = 'АКТИВНЫЕ ПОДПИСКИ'
            else:
                page = 0
                found = await asyncio.to_thread(
                    self.db.all,
                    'SELECT uid,until FROM memberships WHERE until<=? ORDER BY until DESC,uid LIMIT 5',
                    t,
                )
                title = 'ПОСЛЕДНИЕ ИСТЕЧЕНИЯ'
            rows = [[(f'{r["uid"]} · {utc(r["until"])}', f'a:person:{r["uid"]}')] for r in found[:PAGE]]
            nav = []
            if page:
                nav.append(('‹', f'a:{act}:{page-1}'))
            if len(found) > PAGE:
                nav.append(('›', f'a:{act}:{page+1}'))
            if nav:
                rows.append(nav)
            return await self.panel(m, f'👥 {title}\n\n' + ('Нажмите на Telegram ID, чтобы открыть карточку.' if found else 'Нет записей на этой странице.'),
                                    rows + [[('‹ Подписчики', 'a:people')]])
        if act == 'design':
            return await self.design(m)
        if act in {'texts', 'menu_design'}:
            keys = ('welcome', 'onboarding', 'tariffs', 'requisites', 'payment_note', 'resource_label', 'support', 'paid') if act == 'texts' else ('menu_plans', 'menu_access', 'menu_support', 'menu_showcase', 'faq_label', 'faq')
            rows = [[(DESIGN[key][0], f'a:text:{key}')] for key in keys]
            title = 'ТЕКСТЫ ОТВЕТОВ' if act == 'texts' else 'ГЛАВНОЕ МЕНЮ'
            subtitle = 'Выберите ответ для редактирования.' if act == 'texts' else 'Переименуйте кнопки. Чтобы добавить свою кнопку, сначала напишите текст её страницы.'
            return await self.panel(m, f'🎨 {title}\n\n{subtitle}', rows + [[('‹ Дизайн', 'a:design')]])
        if act == 'text' and arg in DESIGN:
            label, _, cap = DESIGN[arg]
            current = self.setting_text(arg)
            if len(current) > 450:
                current = current[:450] + '…'
            return await self.prompt(m, 'design', f'{label}\n\nСейчас: {current or "не задано"}\n\n'
                                     f'Введите новый текст (до {cap} символов). Один дефис (-) вернёт стандартный вариант.', key=arg)
        if act == 'preview':
            return await self.show_home(m, preview=True)
        if act == 'bcast_seg' and arg in SEG_LABELS:
            recipients = await asyncio.to_thread(self.db.broadcast_recipients, arg, self.admin, now())
            cnt = len(recipients)
            return await self.prompt(
                m, 'broadcast_seg',
                f'{SEG_LABELS[arg]}\nПолучателей: {cnt}.\n\n'
                'Отправьте сюда текст, фото, видео, голосовое или файл будущей рассылки (уйдёт только после вашего подтверждения).',
                segment=arg,
            )
        if act == 'confirm_bcast_seg':
            parts = arg.split(',')
            if len(parts) == 3 and parts[0] in SEG_LABELS and parts[1].isdecimal() and parts[2] in {'0', '1'}:
                seg, src_mid, cta_flag = parts[0], int(parts[1]), parts[2] == '1'
                expected = f'{m.message_id}:{seg}:{src_mid}'
                if self.db.get('broadcast_seg_confirmation') != expected:
                    return await m.answer('Рассылка уже запущена или подтверждение устарело.')
                await asyncio.to_thread(self.db.run, "DELETE FROM settings WHERE key='broadcast_seg_confirmation'")
                task = asyncio.create_task(self.broadcast(src_mid, segment=seg, with_cta=cta_flag))
                self.broadcasts.add(task)
                task.add_done_callback(self.broadcasts.discard)
                return await self.panel(m, f'🚀 Рассылка запущена ({SEG_LABELS[seg]}). По завершении придёт отчёт.', [OWNER_BACK])
        if act in {'broadcast', 'broadcast_ui'}:
            c = await asyncio.to_thread(self.db.broadcast_counts, self.admin, now())
            if act == 'broadcast':
                return await self.prompt(m, 'broadcast_seg', f'Получателей: {c["all"]}. Отправьте текст или медиафайл для рассылки.', segment='all')
            return await self.panel(
                m,
                f'📣 РАССЫЛКА ПО СЕГМЕНТАМ\n\n'
                f'Выберите аудиторию рассылки:\n'
                f'• Все в боте: {c["all"]} чел.\n'
                f'• 🔥 Запустили, но не покупали: {c["unpaid"]} чел.\n'
                f'• 🔄 Бывшие подписчики (истекла): {c["expired"]} чел.\n'
                f'• 🟢 Активные подписчики: {c["active"]} чел.\n\n'
                'После отправки поста можно добавить под него кнопку «📋 Выбрать тариф» в 1 клик.',
                [
                    [(f'🔥 Не покупали — дожим ({c["unpaid"]})', 'a:bcast_seg:unpaid')],
                    [(f'🔄 Бывшие — возврат ({c["expired"]})', 'a:bcast_seg:expired')],
                    [(f'🟢 Только активные ({c["active"]})', 'a:bcast_seg:active')],
                    [(f'📣 Всем пользователям ({c["all"]})', 'a:bcast_seg:all')],
                    OWNER_BACK,
                ],
            )
        if act in {'payments', 'sales_pause'}:
            page = decimal(arg, 6) or 0
            totals = await asyncio.to_thread(
                self.db.one,
                '''SELECT COUNT(*) AS total,
                    COALESCE(SUM(CASE WHEN stats_excluded=0 THEN 1 ELSE 0 END),0) AS included,
                    COALESCE(SUM(CASE WHEN stats_excluded=1 THEN 1 ELSE 0 END),0) AS excluded
                    FROM payments''',
            )
            last = await asyncio.to_thread(
                self.db.all,
                '''SELECT p.paid,p.charge,p.stats_excluded,o.uid,o.title,o.days,o.stars
                FROM payments p JOIN orders o ON o.token=p.token
                ORDER BY p.paid DESC,p.charge LIMIT ? OFFSET ?''',
                PAGE + 1, page * PAGE,
            )
            buttons = []
            for r in last[:PAGE]:
                unit = '₽' if str(r['charge']).startswith('req-') else '⭐'
                mark = '🚫' if int(r['stats_excluded'] or 0) else '✅'
                label = f'{mark} {r["stars"]} {unit} · {str(r["title"] or "Оплата")[:18]} · ID {r["uid"]}'
                callback = f'a:payment_detail:{r["charge"]}'
                if len(callback.encode('utf-8')) > 64:
                    callback = 'a:payment_find'
                buttons.append([(label[:60], callback)])
            nav = []
            if page:
                nav.append(('‹ Назад', f'a:payments:{page-1}'))
            if len(last) > PAGE:
                nav.append(('Дальше ›', f'a:payments:{page+1}'))
            if nav:
                buttons.append(nav)
            buttons.extend([[('🔎 Поиск по ID платежа', 'a:payment_find')], OWNER_BACK])
            text = (
                '🗃 АРХИВ ОПЛАТ И УЧЁТ\n\n'
                f'Всего записей: {totals["total"]} · В статистике: {totals["included"]} · Исключено вручную: {totals["excluded"]}\n\n'
                'Выберите запись, чтобы убрать её из статистики или вернуть обратно. '
                'Исключение не удаляет запись и не меняет срок доступа пользователя; действие можно отменить.\n\n'
                + ('Записей на этой странице нет.' if not last else '✅ учитывается · 🚫 исключено из статистики.')
            )
            return await self.panel(m, text, buttons)
        if act == 'payment_detail':
            return await self.payment_detail(m, arg)
        if act in {'payment_exclude', 'payment_restore'}:
            charge = arg.strip()
            updated = await asyncio.to_thread(
                self.db.set_payment_stats_excluded,
                charge,
                act == 'payment_exclude',
                actor=self.admin,
            )
            if not updated:
                return await self.panel(m, 'Запись не найдена или ID некорректен.', [[('‹ Архив оплат', 'a:payments:0')]])
            return await self.payment_detail(m, charge)
        if act == 'payment_find':
            return await self.prompt(m, 'payment_find', 'Вставьте полный ID платежа из уведомления или из истории оплат подписчика.')
        if act in {'audit', 'audit_one', 'audit_csv'}:
            return await self.audit_panel(m, act, decimal(arg, 12) or 0)
        if act == 'export':
            rows = self.db.all('SELECT uid,until FROM memberships ORDER BY uid')
            output = io.StringIO(newline='')
            writer = csv.writer(output, delimiter=';')
            writer.writerow(['Telegram ID', 'Действует до (UTC)', 'Статус'])
            t = now()
            for r in rows:
                dt = datetime.fromtimestamp(r['until'], timezone.utc).isoformat()
                writer.writerow([r['uid'], dt, 'Активна' if r['until'] > t else 'Истекла'])
            path = f'podpiski-{datetime.now(timezone.utc):%Y-%m-%d}.csv'
            doc = BufferedInputFile(output.getvalue().encode('utf-8-sig'), filename=path)
            return await m.answer_document(doc, caption=f'Записей: {len(rows)}. Это список подписок, а не резервная копия Neon.')
        if act in {'giveaway', 'giveaway_prepare', 'giveaway_draw'}:
            eligibility = '''FROM memberships m WHERE m.uid<>? AND m.until>?
                AND EXISTS (SELECT 1 FROM orders o JOIN payments p ON p.token=o.token
                    WHERE o.uid=m.uid AND p.stats_excluded=0)'''
            if act == 'giveaway_prepare':
                ticket = secrets.token_urlsafe(10)
                self.db.set('giveaway_confirmation', f'{ticket}:{now()+600}')
                return await self.panel(m, 'Выбрать одного случайного победителя? Результат увидите только вы. '
                                        'Бот ничего не отправляет подписчикам и не списывает Stars.',
                                        [[('🎲 Выбрать', f'a:giveaway_draw:{ticket}')], [('Отмена', 'a:giveaway')]])
            if act == 'giveaway_draw':
                raw = self.db.get('giveaway_confirmation', '')
                expected, _, expiry = raw.partition(':')
                if not expected or arg != expected or not expiry.isdecimal() or int(expiry) <= now():
                    return await self.panel(m, 'Это подтверждение больше не действует.', [[('‹ Розыгрыш', 'a:giveaway')]])
                roster = await asyncio.to_thread(self.db.all, 'SELECT m.uid ' + eligibility + ' ORDER BY m.uid', self.admin, now())
                def _commit_draw():
                    with self.db.connection() as db:
                        result = db.execute('''DELETE FROM settings WHERE key='giveaway_confirmation' AND value=?''', (raw,))
                        if result.rowcount and roster:
                            uid = secrets.choice(roster)['uid']
                            label = f'ID {uid} · {utc(now())} · участников: {len(roster)}'
                            db.execute('''INSERT INTO settings VALUES ('last_giveaway', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value''', (label,))
                    self.db.invalidate_caches()
                await asyncio.to_thread(_commit_draw)
                if not roster:
                    return await self.panel(m, 'Нет подходящих участников.', [[('‹ Розыгрыш', 'a:giveaway')]])
                return await self.panel(m, f'🏆 Последний результат\n\n{self.db.get("last_giveaway", "—")}', [[('‹ Розыгрыш', 'a:giveaway')]])
            self.db.run('DELETE FROM settings WHERE key=?', 'giveaway_confirmation')
            n = self.db.one('SELECT COUNT(*) AS n ' + eligibility, self.admin, now())['n']
            previous = self.db.get('last_giveaway', 'ещё не проводился')
            return await self.panel(m, f'🏆 РОЗЫГРЫШ\n\nУчастников сейчас: {n}. Учитываются пользователи с активным доступом '
                                    f'и хотя бы одной оплатой в боте.\n\nПоследний результат: {previous}',
                                    [[('Подготовить розыгрыш', 'a:giveaway_prepare')], OWNER_BACK] if n else [OWNER_BACK])
        if act == 'reviews':
            page = decimal(arg, 6) or 0
            rows = await asyncio.to_thread(
                self.db.all,
                'SELECT id,uid FROM reviews WHERE closed=0 ORDER BY id LIMIT ? OFFSET ?',
                PAGE + 1, page * PAGE,
            )
            buttons = [[(f'#{r["id"]} · ID {r["uid"]}', f'a:review:{r["id"]}')] for r in rows[:PAGE]]
            nav = []
            if page:
                nav.append(('‹', f'a:reviews:{page-1}'))
            if len(rows) > PAGE:
                nav.append(('›', f'a:reviews:{page+1}'))
            if nav:
                buttons.append(nav)
            return await self.panel(m, '🧾 СКРИНШОТЫ НА ПРОВЕРКЕ\n\n' + ('Выберите обращение.' if rows else 'Открытых обращений на этой странице нет.'), buttons + [OWNER_BACK])
        if act in {'review', 'close'}:
            ident = decimal(arg, 12)
            r = await asyncio.to_thread(self.db.one, 'SELECT * FROM reviews WHERE id=?', ident) if ident else None
            if not r:
                return await self.panel(m, 'Обращение не найдено.', [[('‹ Обращения', 'a:reviews:0')]])
            if act == 'close':
                count, _ = await asyncio.to_thread(self.db.run, 'UPDATE reviews SET closed=1 WHERE id=? AND closed=0', ident)
                return await self.panel(m, ('Отмечено проверенным.' if count else 'Уже проверено.') +
                                        '\nЧтобы сообщить результат, ответьте реплаем на карточку обращения.', [[('‹ Обращения', 'a:reviews:0')]])
            paid = await asyncio.to_thread(self.db.one, 'SELECT 1 FROM payments WHERE token=?', r['token'])
            try:
                attachment = await self.bot.copy_message(self.admin, self.admin, r['admin_mid'])
                self.remember(attachment.message_id, r['uid'])
            except TelegramAPIError:
                pass
            req_buttons = [('✅ Проверено', f'a:close:{ident}')]
            if r['token'].startswith('req_'):
                req_id = decimal(r['token'][4:], 12)
                if req_id:
                    req_buttons.insert(0, ('📨 Открыть заявку', f'a:request_detail:{req_id}'))
            card = await m.answer(f'🧾 ОБРАЩЕНИЕ #{ident}\n\nОт ID {r["uid"]} · {utc(r["created"])}\n'
                                  f'Оплата в боте: {"подтверждена" if paid else "на проверке"}.\n'
                                  'Ответьте на карточку, чтобы написать подписчику.',
                                  reply_markup=keyboard(req_buttons, [('‹ Обращения', 'a:reviews:0')]))
            self.remember(card.message_id, r['uid'])
            return card

    async def payment_detail(self, m, charge, *, edit=True):
        r = await asyncio.to_thread(
            self.db.one,
            '''SELECT p.paid,p.charge,p.stats_excluded,o.uid,o.title,o.days,o.stars FROM payments p
            JOIN orders o ON o.token=p.token WHERE p.charge=?''',
            charge,
        )
        if not r:
            return await self.panel(m, 'Запись с таким ID не найдена.', [[('‹ Архив оплат', 'a:payments:0')]], edit=edit)
        unit = '₽' if str(r['charge']).startswith('req-') else '⭐'
        excluded = bool(int(r['stats_excluded'] or 0))
        state = '🚫 Исключена вручную из статистики' if excluded else '✅ Учитывается в статистике'
        toggle = ('↩️ Вернуть в статистику', f'a:payment_restore:{r["charge"]}') if excluded else (
            '🚫 Не учитывать в статистике', f'a:payment_exclude:{r["charge"]}'
        )
        if len(toggle[1].encode('utf-8')) > 64:
            toggle = ('🔎 Управление через поиск по ID', 'a:payment_find')
        return await self.panel(
            m,
            f'🧾 ЗАПИСЬ В АРХИВЕ ОПЛАТ\n\nДата: {utc(r["paid"])}\nПользователь: {r["uid"]}\n'
            f'Тариф: {r["title"]}\nСрок: {r["days"]} дн.\nСумма: {r["stars"]} {unit}\nID: {r["charge"]}\n\n'
            f'{state}. Исключение влияет на кассу и отчёты, но не меняет доступ или срок подписки. '
            'Запись можно вернуть обратно.',
            [[('👤 Подписчик', f'a:person:{r["uid"]}')], [toggle], [('‹ Архив оплат', 'a:payments:0')]],
            edit=edit,
        )

    @staticmethod
    def audit_title(r):
        subject = r['subject']
        return {'grant': f'Ручная выдача · ID {subject}', 'revoke': f'Отзыв доступа · ID {subject}',
                'extend_all': 'Массовое продление',
                'plan_create': f'Создан тариф #{subject}', 'plan_edit': f'Изменён тариф #{subject}',
                'promo_save': 'Сохранён промокод', 'promo_toggle': 'Статус промокода',
                'showcase_add': f'Добавлен слайд витрины #{subject}', 'showcase_del': f'Удалён слайд витрины #{subject}',
                'source_save': 'Создана UTM-ссылка', 'source_del': 'Удалена UTM-ссылка',
                'gift_create': 'Создана подарочная ссылка', 'gift_delete': 'Удалена подарочная ссылка',
                'wl_add': f'Белый список · ID {subject}', 'wl_del': f'Убран из белого списка · ID {subject}',
                'backup_restore': 'Восстановление базы из бэкапа',
                'payment_stats_exclude': f'Оплата исключена из статистики · ID {subject}',
                'payment_stats_restore': f'Оплата возвращена в статистику · ID {subject}',
                'setup_publish': f'Опубликован сетап #{subject}',
                'setup_delete': f'Удалён сетап #{subject}',
                'tinvest_token': 'Настройка API Т-Инвестиций',
                'channel_save': f'Подключён канал {subject}',
                'channel_toggle': f'Статус канала {subject}',
                'channel_delete': f'Отключён канал {subject}',
                'plan_channels': f'Каналы тарифа #{subject}',
                'access_reask': f'Повторный запрос чека · ID {subject}',
                'access_approved': f'Одобрена заявка · ID {subject}', 'access_denied': f'Отклонена заявка · ID {subject}'}.get(r['action'], r['action'])

    async def audit_panel(self, m, act, ident):
        back = [('‹ Журнал', 'a:audit:0')]
        if act == 'audit':
            page = min(ident, 100000)
            rows = await asyncio.to_thread(
                self.db.all,
                'SELECT * FROM owner_audit ORDER BY id DESC LIMIT ? OFFSET ?',
                PAGE + 1, page * PAGE,
            )
            buttons = [[(self.audit_title(r), f'a:audit_one:{r["id"]}')] for r in rows[:PAGE]]
            nav = []
            if page:
                nav.append(('‹', f'a:audit:{page-1}'))
            if len(rows) > PAGE:
                nav.append(('›', f'a:audit:{page+1}'))
            if nav:
                buttons.append(nav)
            return await self.panel(m, '📋 ЖУРНАЛ ДЕЙСТВИЙ\n\nЗдесь записываются изменения после установки обновления. '
                                    + ('Выберите запись.' if rows else 'На этой странице записей нет.'), buttons + [OWNER_BACK])
        r = await asyncio.to_thread(self.db.one, 'SELECT * FROM owner_audit WHERE id=?', ident)
        if not r:
            return await self.panel(m, 'Запись не найдена.', [back])
        details = json.loads(r['details'])
        buttons = [back]
        if r['action'] == 'grant':
            content = f'Добавлено дней: {details["days"]}\nДоступ до: {utc(details["until"])}'
            buttons.insert(0, [('👤 Подписчик', f'a:person:{r["subject"]}')])
        elif r['action'] in {'access_approved', 'access_denied'}:
            content = f'Заявка #{details["request"]}, срок: {details["days"]} дн.'
            if details['until']:
                content += f'\nДоступ до: {utc(details["until"])}'
            buttons.insert(0, [('📨 Карточка заявки', f'a:request_detail:{details["request"]}')])
        elif r['action'] == 'access_reask':
            reason_lbl = REASK_REASONS.get(details.get('reason', ''), details.get('reason', '—'))
            content = f'Заявка #{details["request"]}\nПричина: {reason_lbl}'
            buttons.insert(0, [('📨 Карточка заявки', f'a:request_detail:{details["request"]}')])
        elif r['action'] == 'extend_all':
            if act == 'audit_csv':
                rows = self.db.all('SELECT uid FROM owner_audit_users WHERE audit_id=? ORDER BY uid', ident)
                csv_bytes = ('Telegram ID\r\n' + ''.join(f'{row["uid"]}\r\n' for row in rows)).encode('utf-8-sig')
                return await m.answer_document(BufferedInputFile(csv_bytes, filename=f'extend-{ident}.csv'),
                                               caption=f'Пользователей в этом продлении: {len(rows)}')
            count = self.db.one('SELECT COUNT(*) AS n FROM owner_audit_users WHERE audit_id=?', ident)['n']
            content = f'Добавлено дней каждому: {details["days"]}\nИзменено подписок: {count}'
            buttons.insert(0, [('📥 Скачать ID пользователей', f'a:audit_csv:{ident}')])
        elif r['action'] == 'plan_edit':
            content = '\n\n'.join(f'{AUDIT_FIELDS.get(key,key)}: {str(delta["before"])[:340] or "—"} → '
                                  f'{str(delta["after"])[:340] or "—"}' for key, delta in details.items())
        else:
            content = '\n'.join(f'{AUDIT_FIELDS.get(key,key)}: {val}' for key, val in details.items())
        return await self.panel(m, f'📋 {self.audit_title(r)}\n{utc(r["happened"])} · владелец {r["actor"]}\n\n{content}', buttons)

    async def request_panel(self, q, act, plan_id, *, callback_answered=False):
        m, uid = q.message, q.from_user.id
        menu = [[('‹ Мой доступ', 'u:access')], MENU_HOME]
        if act == 'request_status':
            def _fetch_request_status():
                row = self.db.one('SELECT * FROM access_requests WHERE uid=? ORDER BY id DESC LIMIT 1', uid)
                if not row:
                    return None, self.db.get_payment_draft(uid), False
                row = dict(row)
                shot = self.db.get_request_screenshot(row['id'])
                return row, None, bool(shot and shot['file_id'])

            row, draft, has_screenshot = await asyncio.to_thread(_fetch_request_status)
            if not row:
                if draft:
                    requisites = await asyncio.to_thread(self.setting_text, 'requisites')
                    req_html = format_requisites_html(requisites)
                    return await self.panel(
                        m,
                        f'<b>💳 Ожидается скриншот чека</b>\n\n'
                        f'Тариф: {escape(draft["title"])} · {draft["days"]} дн. (<b>{draft["price"]} ₽</b>)\n\n'
                        f'<b>Реквизиты:</b>\n{req_html}\n\n'
                        '⚠️ <b>Заявка ещё не отправлена:</b> прикрепите и отправьте скриншот или PDF-файл чека в этот чат.',
                        [[('💳 Открыть оплату', f'u:request:{draft["plan_id"]}')], *menu],
                        html=True,
                    )
                return await self.panel(m, 'У вас пока нет отправленных чеков на проверку.', [[('📋 Варианты доступа', 'u:plans')], *menu])
            state = {'pending': 'На рассмотрении', 'approved': 'Одобрена', 'denied': 'Отклонена'}[row['status']]
            shot_line = '\nСкриншот чека: прикреплён ✅' if has_screenshot else '\nСкриншот чека: ожидается повторная отправка 📸'
            rows = [[('🔐 Войти в закрытый чат', 'u:enter')], [('🔐 Мой доступ', 'u:access')], MENU_HOME] if row['status'] == 'approved' else menu
            return await self.panel(m, f'📨 Заявка #{row["id"]}\n\n{row["title"]} · {row["days"]} дн.\nСтатус: {state}.{shot_line}', rows)

        plan = await asyncio.to_thread(self.rate, plan_id, True) if plan_id else None
        if not plan:
            if act == 'request_yes' and not callback_answered:
                await safe_answer(q)
            return await self.panel(m, 'Вариант недоступен. Выберите другой.', [[('‹ Варианты доступа', 'u:plans')], MENU_HOME])

        denied_recent = await asyncio.to_thread(
            self.db.one,
            "SELECT 1 FROM access_requests WHERE uid=? AND status='denied' AND decided_at>?",
            uid,
            now() - 86400,
        )
        if denied_recent:
            message = 'Предыдущая заявка была отклонена. Повторить попытку можно через сутки.'
            if act == 'request_yes' and not callback_answered:
                await safe_answer(q, message, show_alert=True)
                return None
            return await self.panel(m, message, menu)

        draft = await asyncio.to_thread(self.db.save_payment_draft, uid, plan_id, now())
        self.expiry_changed.set()

        def _fetch_payment_context():
            promo = self.db.get_user_promo(uid)
            loy_pct = self.db.user_loyalty_discount(uid)
            wb_pct = self.db.user_winback_discount(uid)
            requisites = self.setting_text('requisites')
            payment_note = self.setting_text('payment_note')
            bound_ref = (
                self.db.get_bound_referrer(uid)
                if act != 'request_yes' and hasattr(self.db, 'get_bound_referrer') else None
            )
            return promo, loy_pct, wb_pct, requisites, payment_note, bound_ref

        promo, loy_pct, wb_pct, requisites, payment_note, bound_ref = await asyncio.to_thread(_fetch_payment_context)
        final_price = draft['price'] if draft else plan['stars']
        if plan['stars']:
            if promo and final_price < plan['stars'] and promo['discount_pct'] >= max(loy_pct, wb_pct):
                price_line = (f'<b>Сумма к оплате:</b> <s>{plan["stars"]} ₽</s> <b>{final_price} ₽</b> '
                              f'<i>(промокод {escape(promo["code"])} · −{promo["discount_pct"]}%)</i>\n\n')
            elif wb_pct > loy_pct and final_price < plan['stars']:
                price_line = (f'<b>Сумма к оплате:</b> <s>{plan["stars"]} ₽</s> <b>{final_price} ₽</b> '
                              f'<i>(🎁 персональная скидка возврата · −{wb_pct}%)</i>\n\n')
            elif loy_pct > 0 and final_price < plan['stars']:
                price_line = (f'<b>Сумма к оплате:</b> <s>{plan["stars"]} ₽</s> <b>{final_price} ₽</b> '
                              f'<i>(🔥 ваша скидка за продление вовремя · −{loy_pct}%)</i>\n\n')
            else:
                price_line = f'<b>Сумма к оплате:</b> <b>{final_price} ₽</b>\n\n'
        else:
            price_line = ''

        req_html = format_requisites_html(requisites)
        note_html = escape(payment_note)

        if act == 'request_yes':
            if not callback_answered:
                await safe_answer(q)
            return await self.panel(
                m,
                f'<b>📸 ПРИКРЕПИТЕ СКРИНШОТ ЧЕКА</b>\n\n'
                f'Тариф: <b>{escape(plan["title"])} · {format_days(plan["days"])}</b>\n'
                f'{price_line}'
                '⚠️ <b>Без скриншота или PDF-квитанции запрос на проверку не отправляется.</b>\n\n'
                'Нажмите на скрепку 📎 внизу экрана, выберите фото скриншота или PDF-чек из банка и отправьте его в этот чат — '
                'бот сразу создаст заявку и передаст чек владельцу.',
                [[('‹ Назад к реквизитам', f'u:request:{plan_id}'), ('✖️ Отменить', 'u:cancel_draft')], MENU_HOME],
                html=True,
            )

        promo_row = ([('✖️ Убрать промокод', f'u:promo_clear:{plan_id}')] if promo
                     else ([('🎟 Ввести промокод', f'u:promo:{plan_id}')] if plan['stars'] else []))
        if plan['stars'] and not bound_ref:
            promo_row = [*promo_row, ('🎁 Реф-код друга', f'u:ref_enter:{plan_id}')]
        ref_line = f'🤝 <b>Реф-код друга привязан:</b> <code>{bound_ref["inviter_id"]}</code>\n' if bound_ref else ''
        buttons = [[('📸 Я оплатил — прикрепить скриншот', f'u:request_yes:{plan_id}')]]
        if promo_row:
            buttons.append(promo_row)
        buttons.append([('‹ Назад', f'u:open:{plan_id}'), ('✖️ Отменить', 'u:cancel_draft')])
        return await self.panel(
            m,
            f'<b>💳 Оплата по реквизитам: {escape(plan["title"])} · {format_days(plan["days"])}</b>\n'
            f'{ref_line}'
            f'{price_line}'
            f'<b>📋 Реквизиты для перевода</b> <i>(нажмите на номер, чтобы скопировать)</i>:\n{req_html}\n\n'
            f'📸 {note_html}\n\n'
            '<i>⚠️ Обязательно отправьте скриншот или PDF-чек в этот чат — без чека заявка не отправляется.</i>',
            buttons,
            html=True,
        )

    def _fetch_owner_request_detail(self, ident: int):
        r = self.db.one('SELECT * FROM access_requests WHERE id=?', ident)
        if not r:
            return None, None, None, None, None
        shot = self.db.get_request_screenshot(ident)
        rp = self.db.one('SELECT code FROM request_promos WHERE request_id=?', ident)
        fp, dup = self.db.get_receipt_check(ident)
        return r, shot, rp, fp, dup

    async def owner_request_panel(self, m, act, ident, *, reason_key=''):
        nav = [('‹ Заявки на доступ', 'a:requests:0')]
        if act == 'requests':
            page = min(ident, 100000)
            rows = await asyncio.to_thread(
                self.db.all,
                '''SELECT r.*, COALESCE(s.file_id, '') AS shot_file_id
                   FROM access_requests r
                   LEFT JOIN request_screenshots s ON s.request_id = r.id
                   WHERE r.status='pending'
                   ORDER BY r.id LIMIT ? OFFSET ?''',
                PAGE + 1, page * PAGE,
            )
            buttons = []
            for r in rows[:PAGE]:
                icon = '🧾 ' if r['shot_file_id'] else '⏳ '
                buttons.append([(f'{icon}#{r["id"]} · {r["uid"]} · {format_days(r["days"])}', f'a:request_detail:{r["id"]}')])
            pagination = []
            if page:
                pagination.append(('‹', f'a:requests:{page-1}'))
            if len(rows) > PAGE:
                pagination.append(('›', f'a:requests:{page+1}'))
            if pagination:
                buttons.append(pagination)
            return await self.panel(m, '📥 ЗАЯВКИ И СКРИНШОТЫ НА ПРОВЕРКЕ\n\n' + ('Выберите заявку для проверки.' if rows else 'Нет ожидающих заявок на этой странице.'),
                                    buttons + [OWNER_BACK])
        r = await asyncio.to_thread(self.db.one, 'SELECT * FROM access_requests WHERE id=?', ident)
        if not r:
            return await self.panel(m, 'Заявка не найдена.', [nav])
        if act == 'request_reask' and r['status'] == 'pending':
            return await self.panel(
                m,
                f'🔄 ЗАПРОСИТЬ ЧЕК ПОВТОРНО · Заявка #{ident}\n\n'
                f'Подписчик ID {r["uid"]} получит уведомление и сможет сразу отправить новый чек без блокировки на 24 часа.\n\n'
                'Выберите причину:',
                [
                    [('🔍 Не видно сумму / дату', f'a:reask_r:{ident},sum')],
                    [('📄 Нужен PDF-чек из банка', f'a:reask_r:{ident},pdf')],
                    [('⏳ Перевод ещё не поступил', f'a:reask_r:{ident},wait')],
                    [('🔄 Просто попросить новый чек', f'a:reask_r:{ident},any')],
                    [('‹ Назад к заявке', f'a:request_detail:{ident}')],
                ],
            )
        if act == 'reask_r' and r['status'] == 'pending':
            reason_text = REASK_REASONS.get(reason_key, REASK_REASONS['any'])
            updated = await asyncio.to_thread(self.db.reask_request_screenshot, ident, self.admin, reason_key or 'any', now())
            if updated:
                try:
                    await self.bot.send_message(
                        r['uid'],
                        f'🔄 По вашей заявке #{ident} ({r["title"]} · {format_days(r["days"])}) нужно прислать чек повторно.\n\n'
                        f'Причина: {reason_text}.\n\n'
                        'Пожалуйста, прикрепите и отправьте чёткий скриншот или PDF-файл квитанции прямо в этот чат.',
                        reply_markup=keyboard([('💳 Показать реквизиты', f'u:request:{r["plan_id"]}')], MENU_HOME),
                    )
                except TelegramAPIError:
                    await m.answer('Запрос сохранён, но личное сообщение подписчику не доставлено.')
        if act in {'request_approve', 'request_deny'} and r['status'] == 'pending':
            approve = act == 'request_approve'
            ref_bonus = None
            async with self.access_lock:
                t_decided = now()
                changed, end = await asyncio.to_thread(self.db.decide_access_request, ident, self.admin, approve, t_decided)
                if changed and approve:
                    ref_bonus = await asyncio.to_thread(self.db.claim_referral_bonus, r['uid'], t_decided)
                    self.expiry_changed.set()
            if changed:
                user_text = (f'✅ Оплата подтверждена! Заявка #{ident} одобрена. Доступ действует: {utc(end)}.' if approve else
                             f'Заявка #{ident} отклонена (оплата не подтверждена). Если у вас уже есть подписка, её срок не изменился.')
                user_kb = (keyboard([('🔐 Войти в закрытый чат', 'u:enter')], [('🔐 Мой доступ', 'u:access')])
                           if approve else keyboard([('🔐 Мой доступ', 'u:access')]))
                try:
                    await self.bot.send_message(r['uid'], user_text, reply_markup=user_kb)
                except TelegramAPIError:
                    await m.answer('Решение сохранено, но личное уведомление не доставлено.')
                if ref_bonus:
                    try:
                        await self.bot.send_message(
                            ref_bonus['inviter_id'],
                            f'🎉 Друг оплатил подписку по вашей ссылке!\n'
                            f'Вам начислено +{ref_bonus["bonus_days"]} дн. бонусного доступа ({utc(ref_bonus["until"])}).',
                            reply_markup=keyboard([('🔐 Мой доступ', 'u:access')]),
                        )
                    except TelegramAPIError:
                        pass
        r, shot, rp, fp, dup = await asyncio.to_thread(self._fetch_owner_request_detail, ident)
        if not r:
            return await self.panel(m, 'Заявка не найдена.', [nav])
        if act == 'request_detail' and shot:
            shown = False
            if shot['admin_mid']:
                try:
                    copied = await self.bot.copy_message(self.admin, self.admin, shot['admin_mid'])
                    if copied:
                        self.remember(copied.message_id, r['uid'])
                        shown = True
                except TelegramAPIError:
                    pass
            if not shown and shot['file_id']:
                try:
                    sender = self.bot.send_document if shot['media_type'] == 'document' else self.bot.send_photo
                    sent = await sender(self.admin, shot['file_id'], caption=shot['caption'] or None)
                    if sent:
                        self.remember(sent.message_id, r['uid'])
                except TelegramAPIError:
                    pass
        state = {'pending': 'На рассмотрении', 'approved': 'Одобрена', 'denied': 'Отклонена'}[r['status']]
        promo_note = f', промокод {rp["code"]}' if rp else ''
        shot_info = f'\nСкриншот чека: {"прикреплён (" + str(shot["price"]) + " ₽" + promo_note + ")" if shot and shot["file_id"] else "ожидается повторный чек"}'
        check_lines = []
        if dup:
            check_lines.append(f'🚨 ДУБЛИКАТ ЧЕКА: такой же файл был в заявке #{dup["request_id"]} (ID {dup["uid"]})!')
        if fp and fp.get('pdf_status') and shot:
            pdf_msg = format_pdf_status(fp['pdf_status'], shot['price'])
            if pdf_msg:
                check_lines.append(pdf_msg)
        checks_str = ('\n' + '\n'.join(check_lines)) if check_lines else ''
        rows = []
        if r['status'] == 'pending':
            rows.append([('✅ Одобрить', f'a:request_approve:{ident}'), ('🔄 Переслать чек', f'a:request_reask:{ident}')])
            rows.append([('✖️ Отклонить', f'a:request_deny:{ident}')])
        return await self.panel(m, f'📨 ЗАЯВКА #{ident}\n\nTelegram ID: {r["uid"]}\n{r["title"]} · {format_days(r["days"])}{shot_info}{checks_str}\n'
                                f'Получена: {utc(r["created_at"])}\nСтатус: {state}.',
                                rows + [[('👤 Подписчик', f'a:person:{r["uid"]}')], nav])
