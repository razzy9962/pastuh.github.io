# Сайт на отдельном сервере (VPS в РФ)

Бот остаётся на Render (`render_app.py`), сайт работает отдельно (`site_app.py`). Обе части читают одну базу Neon.

## Переменные
Render (бот):
- `SERVE_SITE=0` — бот больше не отдаёт терминал;
- `SITE_PUBLIC_URL=https://ваш-домен-сайта` — ссылки «открыть график» в боте ведут на сайт;
- остальные переменные как раньше (`BOT_TOKEN`, `ADMIN_ID`, `CHANNEL_ID`, `DATABASE_URL`, `PUBLIC_BASE_URL`).

Сервер сайта (`/opt/invest-bot/.env`):
- `BOT_TOKEN`, `ADMIN_ID`, `DATABASE_URL` (и `DATABASE_URL_2…11` для шардов);
- `TERMINAL_AUTHOR_DESK=0` (не менять).

## Установка
```
sudo useradd -r -m site && sudo mkdir -p /opt/invest-bot && sudo chown site /opt/invest-bot
# скопируйте файлы проекта в /opt/invest-bot, затем:
cd /opt/invest-bot && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
sudo cp deploy_site/invest-site.service /etc/systemd/system/ && sudo systemctl enable --now invest-site
sudo cp deploy_site/Caddyfile /etc/caddy/Caddyfile && sudo systemctl reload caddy
```
Проверка: `curl https://ваш-домен/healthz` → `ok`.
