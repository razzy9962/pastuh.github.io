# Invest terminal — сайт (анализ и демо-счёт)

Отдельный сервис терминала. Бот живёт в отдельном репозитории (`render_app.py`) и работает с той же базой Neon.

## Что внутри
- `site_app.py` — точка входа сайта: `/terminal`, `/api/terminal/*`, `/robots.txt`, `/healthz`. Вебхук бота не ставит и фоновые задачи подписок не запускает.
- `terminal.py`, `terminal_ui.html` — терминал и его интерфейс.
- `storage.py`, `postgres_store.py`, `market_nodes.py`, `features.py` — хранилище и настройки.
- `Dockerfile`, `.dockerignore` — образ для контейнерного хостинга.
- `deploy_site/` — вариант для VPS: systemd-служба, Caddy и инструкция `SETUP.md`.

## Переменные окружения
| Имя | Обязательна | Назначение |
|---|---|---|
| `BOT_TOKEN` | да | токен бота (проверка входа через Telegram) |
| `ADMIN_ID` | да | числовой Telegram ID владельца |
| `DATABASE_URL` | да | строка подключения Neon (та же, что у бота) |
| `DATABASE_URL_2`…`DATABASE_URL_11` | нет | дополнительные базы Neon для шардов рынка |
| `PORT` | нет | порт, по умолчанию 10000 (в Dockerfile 8080) |
| `TERMINAL_TRADING` | нет | торговые функции, по умолчанию включены |
| `TERMINAL_AUTHOR_DESK` | нет | счёт автора и радар сетапов. На сайте оставить `0` |

## Запуск
```
pip install -r requirements.txt
python site_app.py
```
Или в Docker: `docker build -t invest-site . && docker run -p 8080:8080 --env-file .env invest-site`.

Файл `.env` в репозиторий не кладите: он исключён в `.dockerignore`.

## Тесты
Тесты лежат в репозитории бота: часть из них импортирует `interface.py`.
