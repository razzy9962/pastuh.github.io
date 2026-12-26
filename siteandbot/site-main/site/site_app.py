"""Отдельный сервис сайта (терминал). Бот остаётся в render_app.py.

Что делает:
- отдаёт /terminal, /api/terminal/*, /robots.txt и /healthz;
- подключается к той же базе Neon, что и бот (токен входа хранится в terminal_tokens);
- НЕ ставит вебхук Telegram и НЕ запускает задачи подписок (expire) — это работа бота.

Переменные окружения сервиса сайта:
- BOT_TOKEN — токен бота (нужен для проверки входа через Telegram);
- ADMIN_ID — ваш числовой Telegram ID;
- DATABASE_URL — строка Neon (та же, что у бота); DATABASE_URL_2…DATABASE_URL_11 — доп. базы шардов рынка;
- PORT — порт (хостинг обычно задаёт сам).
- TERMINAL_AUTHOR_DESK — оставьте 0 (по умолчанию): радар сетапов шлёт сообщения через бота, а на сайте бота нет.

Запуск: python3 site_app.py
"""
import asyncio
import logging
import os
from pathlib import Path

from aiohttp import web
from dotenv import load_dotenv

from postgres_store import PostgresStore
from terminal import STORE_KEY, register_terminal_routes


def normalize_dsn(raw: str) -> str:
    """Чистит строку подключения из Environment (кавычки, префиксы psql/DATABASE_URL=)."""
    dsn = raw.strip()
    if dsn.startswith('DATABASE_URL='):
        dsn = dsn[len('DATABASE_URL='):].strip()
    if dsn.startswith('psql '):
        dsn = dsn[5:].strip()
    if len(dsn) >= 2 and dsn[0] == dsn[-1] and dsn[0] in {'"', "'"}:
        dsn = dsn[1:-1].strip()
    return dsn


def read_site_env() -> tuple[str, int, str, list[str], list[str]]:
    """Читает переменные окружения и не падает: возвращает список проблем.

    Не падаем при импорте, потому что хостинг может импортировать приложение на этапе сборки,
    где переменных окружения ещё нет. Проблемы выдаются при запуске сервера.
    """
    load_dotenv(Path(__file__).with_name('.env'))
    problems: list[str] = []
    token = os.getenv('BOT_TOKEN', '').strip()
    admin_raw = os.getenv('ADMIN_ID', '').strip()
    dsn = normalize_dsn(os.getenv('DATABASE_URL', ''))
    if not token or ':' not in token:
        problems.append('нет BOT_TOKEN (токен бота от @BotFather)')
    if not admin_raw.isdigit():
        problems.append('нет ADMIN_ID (числовой Telegram ID владельца)')
    if not dsn.startswith(('postgresql://', 'postgres://')):
        problems.append('нет DATABASE_URL (строка подключения Neon, начинается с postgresql://)')
    extra: list[str] = []
    seen = {dsn}
    for idx_db in range(2, 12):
        cand = normalize_dsn(os.getenv(f'DATABASE_URL_{idx_db}', ''))
        if cand and cand not in seen:
            extra.append(cand)
            seen.add(cand)
    admin = int(admin_raw) if admin_raw.isdigit() else 0
    return token, admin, dsn, extra, problems


def site_config() -> tuple[str, int, str, list[str]]:
    """Строгая версия для запуска из командной строки: при ошибке конфигурации выходит с текстом."""
    token, admin, dsn, extra, problems = read_site_env()
    if problems:
        raise SystemExit('Сайт не запущен: ' + '; '.join(problems) + '.')
    return token, admin, dsn, extra


def make_site_app(strict: bool = True) -> web.Application:
    """Собирает приложение сайта.

    strict=True (python site_app.py): ошибка конфигурации сразу завершает запуск.
    strict=False (app.py для хостинга): приложение создаётся всегда, а ошибка конфигурации
    выдаётся при старте сервера, чтобы сборка не падала из-за отсутствующих переменных.
    """
    if strict:
        token, admin, dsn, extra_dsns = site_config()
        problems: list[str] = []
    else:
        token, admin, dsn, extra_dsns, problems = read_site_env()

    async def lifecycle(app: web.Application):
        if problems:
            raise RuntimeError(
                'Сайт не запущен: ' + '; '.join(problems) + '. Добавьте переменные окружения и сделайте новый деплой.'
            )
        store = await asyncio.to_thread(PostgresStore, dsn)
        app[STORE_KEY] = store
        for idx_sh, sh_dsn in enumerate(extra_dsns, start=2):
            if not sh_dsn.startswith(('postgresql://', 'postgres://')):
                continue
            try:
                sh_store = await asyncio.to_thread(lambda u=sh_dsn: PostgresStore(u, market_only=True))
                store.attach_secondary_market_store(sh_store, node_label=f'DATABASE_URL_{idx_sh}')
                logging.getLogger('site').info('Шард рынка DATABASE_URL_%d подключён.', idx_sh)
            except Exception as exc:  # noqa: BLE001 — одна недоступная база не должна ронять сайт
                logging.getLogger('site').warning('Шард DATABASE_URL_%d недоступен (%s), работаем без него.', idx_sh, type(exc).__name__)
        try:
            yield
        finally:
            await asyncio.to_thread(store.close)

    async def health(_request: web.Request) -> web.Response:
        return web.Response(text='ok\n')

    async def root_page(request: web.Request):
        if 'text/html' in (request.headers.get('Accept') or '').lower():
            raise web.HTTPFound('/terminal')
        return web.Response(text='ok\n')

    app = web.Application(client_max_size=10 * 1024 * 1024)
    app.cleanup_ctx.append(lifecycle)
    app.router.add_get('/', root_page)
    app.router.add_get('/healthz', health)
    register_terminal_routes(app, admin_id=admin, bot_token=token)
    return app


if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    web.run_app(make_site_app(), host='0.0.0.0', port=int(os.environ.get('PORT', '10000')), access_log=None)
