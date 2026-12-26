"""Render web service entry point. No polling and no local persistent state."""
import asyncio
import hashlib
import hmac
import logging
import os
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from contextlib import suppress
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web
from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import Update
from pydantic import ValidationError

from bot import env_config, init_bot, stop_tasks
from interface import InterfaceApp
from postgres_store import PostgresStore
from storage import now
from terminal import CTRL_KEY, STORE_KEY, register_terminal_routes

LOG = logging.getLogger('render_bot')
ROUTE = '/telegram/webhook'
HANDLER = web.AppKey('handler', Callable[[web.Request], Awaitable[web.Response]])


def telegram_handler(bot, dispatcher, store, secret):
    inflight: dict[int, asyncio.Lock] = {}
    inflight_refs: dict[int, int] = {}
    seen_recent: OrderedDict[int, None] = OrderedDict()
    max_seen_id: int | None = None

    async def webhook(request):
        nonlocal max_seen_id
        supplied = request.headers.get('X-Telegram-Bot-Api-Secret-Token', '')
        if not hmac.compare_digest(supplied.encode(), secret.encode()):
            raise web.HTTPForbidden()
        try:
            raw = await request.json()
            update = Update.model_validate(raw, context={'bot': bot})
        except (ValidationError, ValueError, UnicodeError):
            raise web.HTTPBadRequest() from None
        uid = update.update_id
        if uid in seen_recent:
            return web.Response(text='ok\n')
        uid_lock = inflight.setdefault(uid, asyncio.Lock())
        inflight_refs[uid] = inflight_refs.get(uid, 0) + 1
        try:
            async with uid_lock:
                if uid in seen_recent:
                    return web.Response(text='ok\n')
                try:
                    if max_seen_id is None:
                        row = await asyncio.to_thread(
                            store.one, 'SELECT COALESCE(MAX(update_id), -1) AS m FROM webhook_updates'
                        )
                        max_seen_id = int(row['m']) if row and row['m'] is not None else -1
                    if uid <= max_seen_id:
                        seen = await asyncio.to_thread(
                            store.one, 'SELECT 1 FROM webhook_updates WHERE update_id=?', uid
                        )
                    else:
                        seen = None
                    if not seen:
                        try:
                            await dispatcher.feed_update(bot, update)
                        except TelegramBadRequest as exc:
                            LOG.warning('Пропущена устаревшая команда Telegram update %s: %s', uid, exc)
                        await asyncio.to_thread(
                            store.run,
                            'INSERT INTO webhook_updates VALUES (?, ?) ON CONFLICT(update_id) DO NOTHING',
                            uid,
                            now(),
                        )
                    seen_recent[uid] = None
                    if len(seen_recent) > 2048:
                        seen_recent.popitem(last=False)
                    if uid > max_seen_id:
                        max_seen_id = uid
                except Exception:
                    LOG.exception('Ошибка обработки Telegram update %s', uid)
                    raise web.HTTPServiceUnavailable() from None
        finally:
            rem = inflight_refs.get(uid, 1) - 1
            if rem <= 0:
                inflight_refs.pop(uid, None)
                inflight.pop(uid, None)
            else:
                inflight_refs[uid] = rem
        return web.Response(text='ok\n')

    return webhook


async def keep_warm(store, health_url: str):
    """Prune old webhook IDs and ping own /healthz.

    No periodic SELECT against Neon here: a query every 2 minutes keeps the compute awake 24/7,
    which exhausts the free 100 CU-hour allowance. The pool reconnects on demand instead.
    """
    ticks = 0
    timeout = aiohttp.ClientTimeout(total=8)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        while True:
            await asyncio.sleep(120)
            ticks += 1
            if ticks % 30 == 0:
                with suppress(Exception):
                    await asyncio.to_thread(
                        store.run,
                        '''DELETE FROM webhook_updates
                        WHERE seen < ?
                        AND update_id < COALESCE((SELECT MAX(update_id) FROM webhook_updates), 0)''',
                        now() - 7 * 86400,
                    )
            # UptimeRobot already keeps the Render service awake. A second
            # self-ping doubles egress and is disabled unless explicitly enabled.
            if ticks % 3 == 0 and health_url and os.getenv('BOT_SELF_PING', '0').strip() == '1':
                with suppress(Exception):
                    async with session.get(health_url):
                        pass


def normalize_dsn(raw: str) -> str:
    dsn = raw.strip()
    if dsn.startswith('DATABASE_URL='):
        dsn = dsn[len('DATABASE_URL='):].strip()
    if dsn.startswith('psql '):
        dsn = dsn[5:].strip()
    if len(dsn) >= 2 and dsn[0] == dsn[-1] and dsn[0] in {'"', "'"}:
        dsn = dsn[1:-1].strip()
    return dsn


def make_app():
    token, admin, channel = env_config()
    url = os.getenv('PUBLIC_BASE_URL', '').strip() or os.getenv('RENDER_EXTERNAL_URL', '').strip()
    dsn = normalize_dsn(os.getenv('DATABASE_URL', ''))
    # SERVE_SITE=0: бот отдельно от сайта (сайт — site_app.py). Тогда терминал и шарды рынка не нужны боту.
    serve_site = os.getenv('SERVE_SITE', '1').strip() != '0'
    extra_dsns: list[str] = []
    seen_dsns = {dsn}
    for idx_db in ([2] + list(range(3, 12))) if serve_site else []:
        cand_dsn = normalize_dsn(os.getenv(f'DATABASE_URL_{idx_db}', ''))
        if cand_dsn and cand_dsn not in seen_dsns:
            extra_dsns.append(cand_dsn)
            seen_dsns.add(cand_dsn)
    seed = os.getenv('WEBHOOK_SECRET', '').strip()
    parts = urlsplit(url)
    if (parts.scheme != 'https' or not parts.hostname or parts.username or parts.password or
            parts.path.rstrip('/') or parts.query or parts.fragment):
        raise SystemExit('Нужен публичный HTTPS-адрес сервиса в RENDER_EXTERNAL_URL или PUBLIC_BASE_URL.')
    if not dsn.startswith(('postgresql://', 'postgres://')):
        raise SystemExit('Добавьте строку PostgreSQL (Neon) в DATABASE_URL. SQLite на Render не используется.')
    if seed:
        if len(seed) < 16:
            raise SystemExit('WEBHOOK_SECRET: укажите секрет не короче 16 символов или оставьте переменную пустой для автогенерации.')
        # Render can generate base64 secrets with characters Telegram does not accept.
        secret = hashlib.sha256(seed.encode()).hexdigest()
    else:
        secret = hmac.new(token.encode(), b'render-telegram-webhook-v1:' + dsn.encode(), hashlib.sha256).hexdigest()

    async def lifecycle(app):
        store = None
        bot = Bot(token, session=AiohttpSession(timeout=15))
        try:
            try:
                store = await asyncio.to_thread(PostgresStore, dsn)
            except Exception as exc:
                diag_msg = getattr(getattr(exc, 'diag', None), 'message_primary', None) or ''
                detail = f': {diag_msg[:140]}' if diag_msg else ''
                raise RuntimeError(f'Не удалось открыть PostgreSQL ({type(exc).__name__}{detail}). Проверьте DATABASE_URL в Render.') from None
            for idx_sh, sh_dsn in enumerate(extra_dsns, start=2):
                if sh_dsn.startswith(('postgresql://', 'postgres://')):
                    try:
                        sh_store = await asyncio.to_thread(lambda u=sh_dsn: PostgresStore(u, market_only=True))
                        store.attach_secondary_market_store(sh_store, node_label=f'DATABASE_URL_{idx_sh}')
                        LOG.info('Дополнительная база Neon (DATABASE_URL_%d) подключена! Активно шардов рынка: %d.', idx_sh, 1 + len(store.market_shards()))
                    except Exception as exc:
                        LOG.warning('Не удалось подключить дополнительную базу DATABASE_URL_%d (%s) — работаем на доступных базах.', idx_sh, type(exc).__name__)
            await init_bot(bot, admin, channel)
            controller = InterfaceApp(bot, store, admin, channel, public_url=url.rstrip('/'))
            app[STORE_KEY] = store
            app[CTRL_KEY] = controller
            dispatcher = Dispatcher()
            dispatcher.include_router(controller.router)
            app[HANDLER] = telegram_handler(bot, dispatcher, store, secret)
            await bot.set_webhook(
                url=url.rstrip('/') + ROUTE, secret_token=secret,
                allowed_updates=dispatcher.resolve_used_update_types(), drop_pending_updates=False,
                max_connections=20,
            )
            LOG.info('Вебхук зарегистрирован. Подписки хранятся в PostgreSQL.')
            worker = asyncio.create_task(controller.expire())
            warmer = asyncio.create_task(keep_warm(store, url.rstrip('/') + '/healthz'))
            try:
                yield
            finally:
                warmer.cancel()
                with suppress(asyncio.CancelledError):
                    await warmer
                await stop_tasks(controller, worker)
        finally:
            await bot.session.close()
            if store:
                await asyncio.to_thread(store.close)

    async def health(_request):
        return web.Response(text='ok\n')

    async def root_page(request):
        accept = (request.headers.get('Accept') or '').lower()
        if serve_site and 'text/html' in accept:
            raise web.HTTPFound('/terminal')
        return web.Response(text='ok\n')

    async def webhook(request):
        return await request.app[HANDLER](request)

    app = web.Application(client_max_size=10 * 1024 * 1024)
    app.cleanup_ctx.append(lifecycle)
    app.router.add_get('/', root_page)
    app.router.add_get('/healthz', health)
    app.router.add_post(ROUTE, webhook)
    if serve_site:
        register_terminal_routes(app, admin_id=admin, bot_token=token)
    return app


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    web.run_app(make_app(), host='0.0.0.0', port=int(os.environ.get('PORT', '10000')), access_log=None)
