"""Isolated, non-production live preview launcher for the terminal UI."""

import asyncio

from aiohttp import web

from storage import Store
from terminal import AUTH_COOKIE_NAME, DEV_COOKIE_NAME, register_terminal_routes


PREVIEW_ADMIN_ID = 1001
PREVIEW_DEVICE_ID = 'arena_preview_device_0001'


async def main():
    db = Store("/tmp/tradingguru_preview.db")
    # Discard stale browser bindings left by a previous preview process.
    await asyncio.to_thread(db.clear_terminal_devices, PREVIEW_ADMIN_ID)
    app = web.Application()

    async def preview_home(request):
        # This launcher uses its own throwaway /tmp database and synthetic admin account.
        # Issue an HttpOnly cookie so the normal anti-sharing /terminal auth flow stays intact.
        token = db.get_or_create_terminal_token(PREVIEW_ADMIN_ID)
        device_id = PREVIEW_DEVICE_ID
        await asyncio.to_thread(
            db.bind_terminal_device,
            PREVIEW_ADMIN_ID,
            device_id,
            'Arena live preview',
            3,
            login=True,
        )
        response = web.HTTPFound('/terminal')
        response.set_cookie(
            DEV_COOKIE_NAME,
            device_id,
            max_age=3600,
            httponly=True,
            samesite='Lax',
            secure=request.scheme == 'https',
            path='/',
        )
        response.set_cookie(
            AUTH_COOKIE_NAME,
            token,
            max_age=3600,
            httponly=True,
            samesite='Lax',
            secure=request.scheme == 'https',
            path='/',
        )
        return response

    app.router.add_get('/', preview_home)
    register_terminal_routes(
        app,
        store=db,
        admin_id=PREVIEW_ADMIN_ID,
        bot_token='123:preview',
    )
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '0.0.0.0', 8090)
    await site.start()
    print('TradingGuru Terminal preview listening on 0.0.0.0:8090', flush=True)
    await asyncio.Event().wait()


if __name__ == '__main__':
    asyncio.run(main())
