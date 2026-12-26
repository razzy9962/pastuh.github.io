# Сайт «Торговый гуру» (Render, отдельный аккаунт)

Сервис `invest-site` на Render Free. Бот — отдельный репозиторий `invest-subscription-bot` на другом аккаунте Render.
Оба подключаются к одной базе Neon (`DATABASE_URL`), поэтому данные синхронизированы.

## Переменные (Render → invest-site → Environment, значения только здесь, не в GitHub)
- `BOT_TOKEN` — токен бота от @BotFather
- `ADMIN_ID` — Telegram ID администратора
- `DATABASE_URL` — строка подключения Neon с `sslmode=require` (та же, что у бота)
- `DATABASE_URL_2` … `DATABASE_URL_11` — необязательные шарды (те же, что у бота)
- `TERMINAL_AUTHOR_DESK` = `0` (уже в render.yaml)

`PORT` и `RENDER_EXTERNAL_URL` Render задаёт сам.

## Запуск
Build: `pip install -r requirements.txt`. Start: `python app.py` (слушает 0.0.0.0 и PORT). Проверка: `/healthz` должен отвечать `ok`.

## Бесплатный тариф
- 750 часов в месяц на аккаунт. Один сервис 24/7 = 744 ч в 31-дневном месяце, остаётся 6 ч. Два сервиса на одном аккаунте не потянут.
- Засыпает через 15 мин без входящих запросов. Держится UptimeRobot: монитор на `https://<адрес>/healthz`, интервал 5 мин.
- Локальные файлы теряются при перезапуске. Всё важное хранится в Neon.
