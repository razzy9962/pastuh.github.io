"""Точка входа для Layero (тип python_web).

- Платформа может импортировать объект `app` из этого файла.
- Или запускает `python app.py`: тогда сервер стартует сам на 0.0.0.0 и порту из переменной PORT.

strict=False: импорт не падает, если переменных окружения нет (например, на этапе сборки).
Ошибка конфигурации выводится при запуске в логи контейнера.
"""
import logging
import os

from aiohttp import web

from site_app import make_site_app

app = make_site_app(strict=False)

if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    web.run_app(app, host='0.0.0.0', port=int(os.environ.get('PORT', '8080')), access_log=None)
