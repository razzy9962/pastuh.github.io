"""Private-club TradingView-style charting backend (MOEX Stocks/Futures/Indices + Crypto Live)."""
from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import datetime, timedelta, timezone
import gzip
import hashlib
import hmac
import json
import logging
import math
import os
from pathlib import Path
import re
import secrets
import time
from typing import Any, Callable
from urllib.parse import parse_qsl, quote

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

try:
    from zoneinfo import ZoneInfo
    NY_TZ = ZoneInfo('America/New_York')
except Exception:
    NY_TZ = timezone(timedelta(hours=-5))

import aiohttp
from aiohttp import web

from storage import WORK_HINT
from features import trading_enabled
from tape_recorder import (
    TOP_N_DEFAULT,
    PAGE_LIMIT,
    TapeRecorder,
    parse_trade_rows,
    select_top_moex_shares,
)
from storage import (
    DEFAULT_TRADE_DEPOSIT_RUB,
    DEMO_DEFAULT_ACCOUNT_RUB,
    DEMO_MAX_ACCOUNT_RUB,
    DEMO_MIN_ACCOUNT_RUB,
    DEMO_MIN_ORDER_RUB,
    OWNER_ACCOUNT_RUB,
    calc_trade_fees_rub,
    calc_trade_pnl,
    now,
)

LOG = logging.getLogger('invest_bot.terminal')
MSK = timezone(timedelta(hours=3))
COOKIE_NAME = 'tv_club_session'
AUTH_COOKIE_NAME = 'tv_club_auth'
DEV_COOKIE_NAME = 'tv_club_dev'
MAX_TERMINAL_DEVICES = 3
UI_PATH = Path(__file__).with_name('terminal_ui.html')

HUB_KEY = web.AppKey('market_hub', object)
STORE_KEY = web.AppKey('terminal_store', object)
ADMIN_KEY = web.AppKey('terminal_admin', int)
BOT_TOKEN_KEY = web.AppKey('terminal_bot_token', str)

# Optional test hook for deterministic exchange-session unit tests (None in production -> real wall-clock time)
MARKET_CLOCK_OVERRIDE: Callable[[], float] | None = None
_GLOBAL_COMMODITY_TICKERS = {'XAUUSD', 'XAGUSD', 'UKOIL', 'USOIL'}

# MOEX weekend sessions and special holiday hours, transcribed from the exchange's published
# 2026 / 2027 calendars. Unlisted years remain fail-closed on weekends; one-off technical
# closures are included in the same exclusion sets and override the recurring weekend sessions.
MOEX_CLOSED_DATES = {
    2026: {'2026-12-31'},
    2027: {'2027-01-01', '2027-01-02', '2027-01-03', '2027-12-31'},
}
MOEX_WEEKEND_CLOSED_DATES = {
    2026: {
        '2026-01-03', '2026-01-04', '2026-01-10', '2026-01-11',
        '2026-02-14', '2026-02-15', '2026-03-07', '2026-03-08',
        '2026-03-21', '2026-03-22', '2026-05-09', '2026-05-10',
        '2026-06-20', '2026-06-21', '2026-08-01', '2026-08-02',
        '2026-08-15', '2026-08-16', '2026-09-12', '2026-09-13',
        '2026-10-24', '2026-10-25', '2026-11-28', '2026-11-29',
        '2026-12-05', '2026-12-06',
    },
    2027: {
        '2027-01-02', '2027-01-03', '2027-02-06', '2027-02-20',
        '2027-03-20', '2027-03-21', '2027-04-17', '2027-04-18',
        '2027-05-01', '2027-05-02', '2027-05-08', '2027-05-09',
        '2027-06-19', '2027-06-20', '2027-07-17', '2027-07-18',
        '2027-08-07', '2027-08-08', '2027-09-11', '2027-09-12',
        '2027-10-09', '2027-10-10', '2027-12-04', '2027-12-05',
    },
}
MOEX_WEEKEND_SESSIONS = {}
for _calendar_year, _closed_weekend_dates in MOEX_WEEKEND_CLOSED_DATES.items():
    _weekend_sessions = set()
    _calendar_day = datetime(_calendar_year, 1, 1)
    while _calendar_day.year == _calendar_year:
        _day_key = _calendar_day.strftime('%Y-%m-%d')
        if _calendar_day.weekday() >= 5 and _day_key not in _closed_weekend_dates:
            _weekend_sessions.add(_day_key)
        _calendar_day += timedelta(days=1)
    MOEX_WEEKEND_SESSIONS[_calendar_year] = frozenset(_weekend_sessions)

# 20 Feb 2027 is a working Saturday and uses standard weekday market hours, not DSVd.
MOEX_WORKING_DATES = {2027: {'2027-02-20'}}
MOEX_SPECIAL_SESSIONS = {
    2026: {
        '2026-02-23': {'moex_end': 1140, 'forts_end': 1140},
        '2026-05-01': {'moex_end': 1140, 'forts_end': 1430},
        '2026-06-12': {'moex_end': 1140, 'forts_end': 1430},
        '2026-11-04': {'moex_end': 1140, 'forts_end': 1430},
    },
    2027: {
        '2027-01-07': {'moex_end': 1140, 'forts_end': 1430},
        '2027-02-23': {'moex_end': 1140, 'forts_end': 1430},
        '2027-03-08': {'moex_end': 1140, 'forts_end': 1430},
        '2027-11-04': {'moex_end': 1140, 'forts_end': 1430},
    },
}
MOEX_FIXED_HOLIDAYS = {
    (1, 1), (1, 2), (1, 7), (2, 23), (3, 8),
    (5, 1), (5, 9), (6, 12), (11, 4), (12, 31),
}


def get_market_session_status(symbol: str, at_ts: float | None = None) -> dict[str, Any]:
    """Return whether the exchange for `symbol` is currently open for trading."""
    sym = str(symbol or '').strip().upper()
    prefix, _, ticker = sym.partition(':')
    eff_ts = float(at_ts if at_ts is not None else (MARKET_CLOCK_OVERRIDE() if MARKET_CLOCK_OVERRIDE else time.time()))

    if prefix in ('CRYPTO', 'CRYPTO_FUT', 'NASDAQ'):
        exch_lbl = (
            'Crypto 24/7'
            if prefix in ('CRYPTO', 'CRYPTO_FUT')
            else ('Товарные фьючерсы 24/7' if ticker in _GLOBAL_COMMODITY_TICKERS else 'NASDAQ / Фьючерсы 24/7')
        )
        return {
            'open': True,
            'exchange': exch_lbl,
            'label': '🟢 Торги 24/7',
            'schedule': '24/7 без выходных',
            'reason': '',
        }

    # MOEX Equities / Indices (`MOEX:`, `INDEX:`) & FORTS Futures (`FORTS:`) in Moscow time (UTC+3)
    dt_msk = datetime.fromtimestamp(eff_ts, tz=MSK)
    wd_msk = dt_msk.weekday()
    hm_msk = dt_msk.hour * 60 + dt_msk.minute
    day_key = dt_msk.strftime('%Y-%m-%d')
    special = MOEX_SPECIAL_SESSIONS.get(dt_msk.year, {}).get(day_key)
    known_closed = day_key in MOEX_CLOSED_DATES.get(dt_msk.year, set())
    weekend_session = day_key in MOEX_WEEKEND_SESSIONS.get(dt_msk.year, set())
    working_date = day_key in MOEX_WORKING_DATES.get(dt_msk.year, set())
    fixed_holiday = (dt_msk.month, dt_msk.day) in MOEX_FIXED_HOLIDAYS
    holiday_closed = fixed_holiday and special is None
    weekend_without_session = wd_msk >= 5 and not weekend_session and not working_date
    forts_regular_schedule = '08:50–23:50 МСК · рабочая суббота' if working_date else 'Пн–Пт 08:50–23:50 МСК'
    moex_regular_schedule = '06:50–23:50 МСК · рабочая суббота' if working_date else 'Пн–Пт 06:50–23:50 МСК'
    if prefix == 'FORTS':
        if weekend_without_session or known_closed or holiday_closed:
            return {
                'open': False,
                'exchange': 'FORTS МосБиржи',
                'label': '🔒 МосБиржа закрыта',
                'schedule': forts_regular_schedule,
                'reason': '🔒 Срочный рынок FORTS МосБиржи сейчас закрыт (выходной или нерабочий праздничный день). Открывать сделки в закрытую биржу нельзя.',
            }
        if special:
            end_msk = int(special['forts_end'])
            end_label = '23:50' if end_msk >= 1430 else '19:00'
            session_schedule = f'09:50–{end_label} МСК · аукцион 09:50–10:00'
            if hm_msk < 600:
                in_auction = hm_msk >= 590
                return {
                    'open': False,
                    'exchange': 'FORTS МосБиржи',
                    'label': '🟡 Аукцион открытия FORTS' if in_auction else '🔒 ДСВД FORTS закрыта',
                    'schedule': session_schedule,
                    'reason': ('🟡 Идёт аукцион открытия ДСВД FORTS (09:50–10:00 МСК); непрерывные торги и радар начнутся в 10:00.'
                               if in_auction else f'🔒 Дополнительная сессия FORTS МосБиржи: аукцион 09:50–10:00, торги 10:00–{end_label} МСК; сейчас торгов нет.'),
                }
            if hm_msk >= end_msk:
                return {
                    'open': False,
                    'exchange': 'FORTS МосБиржи',
                    'label': '🔒 ДСВД FORTS закрыта',
                    'schedule': session_schedule,
                    'reason': f'🔒 Дополнительная сессия FORTS МосБиржи завершена в {end_label} МСК.',
                }
            return {
                'open': True,
                'exchange': 'FORTS МосБиржи',
                'label': '🟢 ДСВД FORTS открыта',
                'schedule': session_schedule,
                'reason': '',
            }
        if weekend_session:
            session_schedule = '09:50–19:00 МСК · аукцион 09:50–10:00, ДСВД'
            if hm_msk < 600:
                in_auction = hm_msk >= 590
                return {
                    'open': False,
                    'exchange': 'FORTS МосБиржи',
                    'label': '🟡 Аукцион открытия FORTS' if in_auction else '🔒 ДСВД FORTS закрыта',
                    'schedule': session_schedule,
                    'reason': ('🟡 Идёт аукцион открытия ДСВД FORTS (09:50–10:00 МСК); непрерывные торги и радар начнутся в 10:00.'
                               if in_auction else '🔒 ДСВД FORTS открывается аукционом в 09:50; непрерывные торги идут с 10:00 до 19:00 МСК.'),
                }
            if hm_msk >= 1140:
                return {
                    'open': False,
                    'exchange': 'FORTS МосБиржи',
                    'label': '🔒 ДСВД FORTS закрыта',
                    'schedule': session_schedule,
                    'reason': '🔒 Дополнительная сессия выходного дня FORTS МосБиржи завершилась в 19:00 МСК.',
                }
            return {
                'open': True,
                'exchange': 'FORTS МосБиржи',
                'label': '🟢 ДСВД FORTS открыта',
                'schedule': session_schedule,
                'reason': '',
            }
        if hm_msk < 530 or hm_msk >= 1430:
            return {
                'open': False,
                'exchange': 'FORTS МосБиржи',
                'label': '🔒 МосБиржа закрыта',
                'schedule': forts_regular_schedule,
                'reason': '🔒 Срочный рынок FORTS МосБиржи закрыт на ночную паузу (торги с 08:50 до 23:50 МСК в стандартные торговые дни). Открывать сделки можно после открытия биржи.',
            }
        if (840 <= hm_msk < 845) or (1130 <= hm_msk < 1145):
            return {
                'open': False,
                'exchange': 'FORTS МосБиржи',
                'label': '🔒 Клиринг FORTS',
                'schedule': forts_regular_schedule,
                'reason': '🔒 На срочном рынке FORTS идёт клиринговая пауза (14:00–14:05 / 18:50–19:05 МСК). Дождитесь возобновления торгов.',
            }
        return {
            'open': True,
            'exchange': 'FORTS МосБиржи',
            'label': '🟢 FORTS открыт',
            'schedule': forts_regular_schedule,
            'reason': '',
        }

    # Default: MOEX Equities & Indices (06:50 - 23:50 MSK on working weekdays/Saturday, clearing break 18:50-19:00)
    if weekend_without_session or known_closed or holiday_closed:
        return {
            'open': False,
            'exchange': 'МосБиржа',
            'label': '🔒 МосБиржа закрыта',
            'schedule': moex_regular_schedule,
            'reason': '🔒 Московская биржа сейчас закрыта (выходной или нерабочий праздничный день). Открывать сделки в закрытую биржу нельзя.',
        }
    if special:
        end_msk = int(special['moex_end'])
        session_schedule = '09:50–19:00 МСК · аукцион 09:50–10:00'
        if hm_msk < 600:
            in_auction = hm_msk >= 590
            return {
                'open': False,
                'exchange': 'МосБиржа',
                'label': '🟡 Аукцион открытия МосБиржи' if in_auction else '🔒 ДСВД МосБиржи закрыта',
                'schedule': session_schedule,
                'reason': ('🟡 Идёт аукцион открытия ДСВД МосБиржи (09:50–10:00 МСК); непрерывные торги и радар начнутся в 10:00.'
                           if in_auction else '🔒 Сегодня фондовый рынок работает в ДСВД: аукцион 09:50–10:00, торги 10:00–19:00 МСК.'),
            }
        if hm_msk >= end_msk:
            return {
                'open': False,
                'exchange': 'МосБиржа',
                'label': '🔒 ДСВД МосБиржи закрыта',
                'schedule': session_schedule,
                'reason': '🔒 Дополнительная сессия МосБиржи завершилась в 19:00 МСК.',
            }
        return {
            'open': True,
            'exchange': 'МосБиржа',
            'label': '🟢 ДСВД МосБиржи открыта',
            'schedule': session_schedule,
            'reason': '',
        }
    if weekend_session:
        session_schedule = '09:50–19:00 МСК · аукцион 09:50–10:00, ДСВД'
        if hm_msk < 600:
            in_auction = hm_msk >= 590
            return {
                'open': False,
                'exchange': 'МосБиржа',
                'label': '🟡 Аукцион открытия МосБиржи' if in_auction else '🔒 ДСВД МосБиржи закрыта',
                'schedule': session_schedule,
                'reason': ('🟡 Идёт аукцион открытия ДСВД МосБиржи (09:50–10:00 МСК); непрерывные торги и радар начнутся в 10:00.'
                           if in_auction else '🔒 ДСВД фондового рынка открывается аукционом в 09:50; непрерывные торги идут с 10:00 до 19:00 МСК.'),
            }
        if hm_msk >= 1140:
            return {
                'open': False,
                'exchange': 'МосБиржа',
                'label': '🔒 ДСВД МосБиржи закрыта',
                'schedule': session_schedule,
                'reason': '🔒 Дополнительная сессия выходного дня фондового рынка завершилась в 19:00 МСК.',
            }
        return {
            'open': True,
            'exchange': 'МосБиржа',
            'label': '🟢 ДСВД МосБиржи открыта',
            'schedule': session_schedule,
            'reason': '',
        }
    if hm_msk < 410 or hm_msk >= 1430:
        return {
            'open': False,
            'exchange': 'МосБиржа',
            'label': '🔒 МосБиржа закрыта',
            'schedule': moex_regular_schedule,
            'reason': '🔒 Московская биржа закрыта на ночную паузу (торги с 06:50 до 23:50 МСК в стандартные торговые дни). Открывать сделки можно после открытия биржи.',
        }
    if 1130 <= hm_msk < 1140:
        return {
            'open': False,
            'exchange': 'МосБиржа',
            'label': '🔒 Пауза клиринга',
            'schedule': moex_regular_schedule,
            'reason': '🔒 Техническая пауза МосБиржи перед вечерней сессией (18:50–19:00 МСК). Торги возобновятся в 19:00 МСК.',
        }
    return {
        'open': True,
        'exchange': 'МосБиржа',
        'label': '🟢 МосБиржа открыта',
        'schedule': moex_regular_schedule,
        'reason': '',
    }
CTRL_KEY = web.AppKey('terminal_controller', object)

POPULAR_CRYPTO_SPOT = [
    ('BTCUSDT', 'Bitcoin / Tether USDT'),
    ('ETHUSDT', 'Ethereum / Tether USDT'),
    ('SOLUSDT', 'Solana / Tether USDT'),
    ('TONUSDT', 'Toncoin / Tether USDT'),
    ('BNBUSDT', 'BNB / Tether USDT'),
    ('XRPUSDT', 'XRP / Tether USDT'),
    ('DOGEUSDT', 'Dogecoin / Tether USDT'),
    ('SUIUSDT', 'Sui / Tether USDT'),
    ('ADAUSDT', 'Cardano / Tether USDT'),
    ('AVAXUSDT', 'Avalanche / Tether USDT'),
    ('LINKUSDT', 'Chainlink / Tether USDT'),
    ('TRXUSDT', 'TRON / Tether USDT'),
    ('NEARUSDT', 'NEAR Protocol / Tether USDT'),
    ('DOTUSDT', 'Polkadot / Tether USDT'),
    ('LTCUSDT', 'Litecoin / Tether USDT'),
    ('APTUSDT', 'Aptos / Tether USDT'),
    ('ARBUSDT', 'Arbitrum / Tether USDT'),
    ('OPUSDT', 'Optimism / Tether USDT'),
    ('PEPEUSDT', 'Pepe / Tether USDT'),
    ('ATOMUSDT', 'Cosmos / Tether USDT'),
    ('INJUSDT', 'Injective / Tether USDT'),
    ('FILUSDT', 'Filecoin / Tether USDT'),
    ('TIAUSDT', 'Celestia / Tether USDT'),
    ('RENDERUSDT', 'Render / Tether USDT'),
    ('WIFUSDT', 'dogwifhat / Tether USDT'),
    ('AAVEUSDT', 'Aave / Tether USDT'),
    ('UNIUSDT', 'Uniswap / Tether USDT'),
    ('ETCUSDT', 'Ethereum Classic / Tether USDT'),
]

POPULAR_CRYPTO_FUT = [
    ('BTCUSDT.P', 'BTC-USDT-SWAP', 'Bitcoin Бессрочный фьючерс'),
    ('ETHUSDT.P', 'ETH-USDT-SWAP', 'Ethereum Бессрочный фьючерс'),
    ('SOLUSDT.P', 'SOL-USDT-SWAP', 'Solana Бессрочный фьючерс'),
    ('TONUSDT.P', 'TON-USDT-SWAP', 'Toncoin Бессрочный фьючерс'),
    ('XRPUSDT.P', 'XRP-USDT-SWAP', 'XRP Бессрочный фьючерс'),
    ('DOGEUSDT.P', 'DOGE-USDT-SWAP', 'Dogecoin Бессрочный фьючерс'),
    ('BNBUSDT.P', 'BNB-USDT-SWAP', 'BNB Бессрочный фьючерс'),
    ('SUIUSDT.P', 'SUI-USDT-SWAP', 'Sui Бессрочный фьючерс'),
    ('LINKUSDT.P', 'LINK-USDT-SWAP', 'Chainlink Бессрочный фьючерс'),
    ('AVAXUSDT.P', 'AVAX-USDT-SWAP', 'Avalanche Бессрочный фьючерс'),
    ('NEARUSDT.P', 'NEAR-USDT-SWAP', 'NEAR Бессрочный фьючерс'),
    ('ADAUSDT.P', 'ADA-USDT-SWAP', 'Cardano Бессрочный фьючерс'),
    ('LTCUSDT.P', 'LTC-USDT-SWAP', 'Litecoin Бессрочный фьючерс'),
    ('ARBUSDT.P', 'ARB-USDT-SWAP', 'Arbitrum Бессрочный фьючерс'),
    ('OPUSDT.P', 'OP-USDT-SWAP', 'Optimism Бессрочный фьючерс'),
    ('PEPEUSDT.P', 'PEPE-USDT-SWAP', 'Pepe Бессрочный фьючерс'),
]

MOEX_INDEX_SPECS = {
    'IMOEX': ('SNDX', 'Индекс МосБиржи (без гепов)', '₽', 2),
    'RTSI': ('RTSI', 'Индекс РТС (без гепов)', 'пт', 2),
    'RGBI': ('SNDX', 'Индекс гособлигаций RGBI', 'пт', 2),
}

# Dedicated 🌎 NASDAQ & Global Metals/Indices feed (Yahoo Finance v8 Live + PAXG fallback for Gold)
# Tuple: (code, yahoo_sym, title, currency, decimals, is_gapless_index, max_long_lev, max_short_lev)
POPULAR_NASDAQ_GLOBAL = [
    ('XAUUSD', 'GC=F', '🥇 Золото Spot / Gold (XAU/USD)', '$', 2, False, 10, 10),
    ('XAGUSD', 'SI=F', '🥈 Серебро Spot / Silver (XAG/USD)', '$', 3, False, 10, 10),
    ('NDX', '^NDX', '💻 Индекс NASDAQ 100 (без гепов)', 'пт', 2, True, 5, 5),
    ('IXIC', '^IXIC', '💻 NASDAQ Composite (без гепов)', 'пт', 2, True, 5, 5),
    ('SPX', '^GSPC', '🇺🇸 Индекс S&P 500 (без гепов)', 'пт', 2, True, 5, 5),
    ('DJI', '^DJI', '🏛 Индекс Dow Jones 30 (без гепов)', 'пт', 2, True, 5, 5),
    ('NVDA', 'NVDA', 'NVIDIA Corp. (NASDAQ)', '$', 2, False, 4, 3),
    ('AAPL', 'AAPL', 'Apple Inc. (NASDAQ)', '$', 2, False, 4, 4),
    ('MSFT', 'MSFT', 'Microsoft Corp. (NASDAQ)', '$', 2, False, 4, 4),
    ('TSLA', 'TSLA', 'Tesla Inc. (NASDAQ)', '$', 2, False, 3, 3),
    ('AMZN', 'AMZN', 'Amazon.com Inc. (NASDAQ)', '$', 2, False, 4, 3),
    ('META', 'META', 'Meta Platforms (NASDAQ)', '$', 2, False, 4, 3),
    ('GOOGL', 'GOOGL', 'Alphabet / Google (NASDAQ)', '$', 2, False, 4, 4),
    ('AMD', 'AMD', 'Advanced Micro Devices (NASDAQ)', '$', 2, False, 3, 3),
    ('NFLX', 'NFLX', 'Netflix Inc. (NASDAQ)', '$', 2, False, 3, 3),
    ('AVGO', 'AVGO', 'Broadcom Inc. (NASDAQ)', '$', 2, False, 3, 3),
    ('COIN', 'COIN', 'Coinbase Global (NASDAQ)', '$', 2, False, 2, 2),
    ('PLTR', 'PLTR', 'Palantir Technologies (NASDAQ)', '$', 2, False, 2, 2),
    ('MSTR', 'MSTR', 'Strategy / MicroStrategy (NASDAQ)', '$', 2, False, 2, 1),
    ('UKOIL', 'BZ=F', '🛢 Нефть Brent ICE ($/барр)', '$', 2, False, 6, 6),
    ('USOIL', 'CL=F', '🛢 Нефть WTI NYMEX ($/барр)', '$', 2, False, 6, 6),
]
NASDAQ_SPECS_MAP = {row[0]: row for row in POPULAR_NASDAQ_GLOBAL}

YAHOO_TF_PLAN = {
    '1m': ('1m', '5d'),
    '5m': ('5m', '1mo'),
    '15m': ('15m', '1mo'),
    '1H': ('60m', '6mo'),
    '4H': ('60m', '1y'),
    '1D': ('1d', '5y'),
    '1W': ('1wk', '10y'),
}

# Bank of Russia Key Rate Meeting schedule (2026–2027) for Macro Timeline Markers (А 4.4) & Live Rate Sniper (Wave-24)
CBR_RATE_MEETING_DATES = (
    '2026-02-13', '2026-03-20', '2026-04-24', '2026-06-05',
    '2026-07-24', '2026-09-11', '2026-10-23', '2026-12-18',
    '2027-02-12', '2027-03-19', '2027-04-23', '2027-06-04',
    '2027-07-23', '2027-09-10', '2027-10-22', '2027-12-17',
)

_RU_MONTHS_GEN = {
    'января': 1, 'февраля': 2, 'марта': 3, 'апреля': 4, 'мая': 5, 'июня': 6,
    'июля': 7, 'августа': 8, 'сентября': 9, 'октября': 10, 'ноября': 11, 'декабря': 12,
}


def _strip_html_spaces(raw_html: str) -> str:
    txt = re.sub(r'<(script|style)[^>]*>.*?</\1>', ' ', raw_html or '', flags=re.S | re.I)
    txt = re.sub(r'<[^>]+>', ' ', txt)
    txt = (
        txt.replace('&nbsp;', ' ')
        .replace('&#160;', ' ')
        .replace('&mdash;', '—')
        .replace('&ndash;', '–')
        .replace('&laquo;', '«')
        .replace('&raquo;', '»')
        .replace('&quot;', '"')
    )
    return re.sub(r'\s+', ' ', txt).strip()


def parse_cbr_keypr_html(html_text: str) -> dict | None:
    """Parse official Bank of Russia latest Key Rate press release page (https://www.cbr.ru/press/keypr/)."""
    if not html_text:
        return None
    title_m = re.search(r'<title[^>]*>(.*?)</title>', html_text, flags=re.S | re.I)
    headline = _strip_html_spaces(title_m.group(1)).split('|')[0].strip() if title_m else ''
    clean = _strip_html_spaces(html_text)
    lead_m = re.search(
        r'(Совет директоров Банка России\s+(\d{1,2})\s+([а-яё]+)\s+(\d{4})\s+года\s+принял решение\s+'
        r'(снизить|повысить|сохранить)\s+ключевую ставку.{0,140}?(\d{1,2}[.,]\d{1,2})\s*%\s*годовых\.)',
        clean,
        flags=re.I,
    )
    if not lead_m:
        return None
    lead_sentence = lead_m.group(1).strip()
    day_i = int(lead_m.group(2))
    mon_i = _RU_MONTHS_GEN.get(lead_m.group(3).lower(), 0)
    year_i = int(lead_m.group(4))
    verb = lead_m.group(5).lower()
    rate_val = round(float(lead_m.group(6).replace(',', '.')), 2)
    if not mon_i or rate_val <= 0:
        return None
    rel_date = f'{year_i:04d}-{mon_i:02d}-{day_i:02d}'
    action = 'cut' if 'сниз' in verb else ('hike' if 'повыс' in verb else 'hold')
    bp_m = re.search(r'на\s+(\d{1,4})\s*б\.?\s*п', lead_sentence, flags=re.I) or re.search(r'на\s+(\d{1,4})\s*б\.?\s*п', headline, flags=re.I)
    bp_abs = int(bp_m.group(1)) if bp_m else 0
    bp_signed = -bp_abs if action == 'cut' else (bp_abs if action == 'hike' else 0)
    prev_inferred = round(rate_val - (bp_signed / 100.0), 2) if bp_signed != 0 else rate_val
    # Extract forward guidance (1–2 key signal sentences about future meetings / Банк России будет оценивать...)
    after_lead = clean[lead_m.end():lead_m.end() + 2600].strip()
    sents = [s.strip() for s in re.split(r'(?<=[.!?])\s+', after_lead) if len(s.strip()) > 25]
    sig_sents = [
        s for s in sents
        if any(k in s.lower() for k in ('дальнейш', 'будет оценивать', 'целесообразн', 'траектор', 'жесткост', 'снижен', 'повышен', 'ближайш'))
    ]
    guidance = ' '.join((sig_sents or sents)[:2])[:420].strip()
    next_m = re.search(
        r'Следующее заседание Совета директоров Банка России[^.]*?запланировано на\s+(\d{1,2})\s+([а-яё]+)\s+(\d{4})\s+года',
        clean,
        flags=re.I,
    )
    next_date = ''
    if next_m:
        nm = _RU_MONTHS_GEN.get(next_m.group(2).lower(), 0)
        if nm:
            next_date = f'{int(next_m.group(3)):04d}-{nm:02d}-{int(next_m.group(1)):02d}'
    return {
        'release_id': f'{rel_date}:{rate_val:.2f}',
        'release_date': rel_date,
        'new_rate': rate_val,
        'prev_rate_inferred': prev_inferred,
        'bp_delta': bp_signed,
        'action': action,
        'headline': headline or lead_sentence,
        'lead': lead_sentence,
        'guidance': guidance,
        'next_meeting_from_press': next_date,
        'source_url': 'https://www.cbr.ru/press/keypr/',
    }


def parse_cbr_hd_base_html(html_text: str) -> list[tuple[str, float]]:
    """Parse https://www.cbr.ru/hd_base/KeyRate/ daily rows -> [(YYYY-MM-DD, rate_pct), ...] newest first."""
    if not html_text:
        return []
    pairs = re.findall(r'<td>\s*(\d{2})\.(\d{2})\.(\d{4})\s*</td>\s*<td>\s*(\d{1,2}[.,]\d{1,2})\s*</td>', html_text)
    out: list[tuple[str, float]] = []
    for dd, mm, yyyy, rv in pairs[:45]:
        out.append((f'{yyyy}-{mm}-{dd}', round(float(rv.replace(',', '.')), 2)))
    return out


def cbr_schedule_state(ts: int | None = None) -> dict:
    """Compute Moscow-time CBR schedule status & whether 13:28–13:45 МСК Turbo Watch window is active."""
    t_cur = int(ts if ts is not None else now())
    dt_msk = datetime.fromtimestamp(t_cur, timezone(timedelta(hours=3)))
    today_iso = dt_msk.strftime('%Y-%m-%d')
    next_meet = next((d for d in CBR_RATE_MEETING_DATES if d >= today_iso), CBR_RATE_MEETING_DATES[-1])
    is_meeting_day = (today_iso in CBR_RATE_MEETING_DATES)
    mins_msk = dt_msk.hour * 60 + dt_msk.minute
    # Turbo polling window: 13:28–13:45 MSK on official meeting dates (decision drops at 13:30:00 MSK)
    is_turbo = is_meeting_day and (13 * 60 + 28 <= mins_msk <= 13 * 60 + 45)
    return {
        'today_msk': today_iso,
        'msk_time_str': dt_msk.strftime('%H:%M:%S МСК'),
        'is_meeting_day': is_meeting_day,
        'is_turbo_window': is_turbo,
        'next_meeting_date': next_meet,
        'release_time_msk': '13:30 МСК',
    }


# US Federal Reserve (FOMC) Rate Decision & US CPI Inflation Dates (2026–2027) for NASDAQ / Gold / Oil / Crypto
US_FOMC_MEETING_DATES = (
    '2026-11-04', '2026-12-09',
    '2027-01-27', '2027-03-17', '2027-05-05', '2027-06-16',
    '2027-07-28', '2027-09-22', '2027-11-03', '2027-12-15',
)

US_CPI_RELEASE_DATES = (
    '2026-11-12', '2026-12-10',
    '2027-01-13', '2027-02-11', '2027-03-11', '2027-04-13',
    '2027-05-12', '2027-06-10', '2027-07-14', '2027-08-12',
)

# Upcoming Corporate IFRS / Earnings report dates for Timeline Markers (А 4.4)
CORPORATE_IFRS_SCHEDULE: dict[str, list[tuple[str, str]]] = {
    'SBER': [('2026-12-09', 'РПБУ 11М'), ('2027-02-26', 'МСФО 2026')],
    'LKOH': [('2026-11-30', 'МСФО 9М'), ('2027-03-12', 'МСФО 2026')],
    'GAZP': [('2026-11-29', 'МСФО 3КВ'), ('2027-04-29', 'МСФО 2026')],
    'T': [('2026-11-26', 'МСФО 3КВ'), ('2027-03-18', 'МСФО 2026')],
    'YDEX': [('2027-02-18', 'МСФО 4КВ')],
    'ROSN': [('2026-12-04', 'МСФО 9М'), ('2027-03-22', 'МСФО 2026')],
    'NVTK': [('2027-02-14', 'МСФО 2026')],
    'SMLT': [('2027-01-28', 'Опер. отчёт 4КВ')],
    'OZON': [('2027-02-25', 'МСФО 4КВ')],
    'MTLR': [('2026-12-02', 'Опер. отчёт 9М'), ('2027-03-15', 'МСФО 2026')],
    'GMKN': [('2027-02-10', 'МСФО 2026')],
    'TATN': [('2026-12-03', 'МСФО 9М'), ('2027-03-16', 'МСФО 2026')],
    'PLZL': [('2027-02-20', 'МСФО 2026')],
    'VTBR': [('2026-12-01', 'МСФО 10М'), ('2027-02-25', 'МСФО 2026')],
    'CHMF': [('2027-02-03', 'МСФО 4КВ')],
    'NVDA': [('2027-02-24', 'Earnings Q4')],
    'AAPL': [('2027-01-29', 'Earnings Q1')],
    'TSLA': [('2027-01-27', 'Earnings Q4')],
    'MSFT': [('2027-01-28', 'Earnings Q2')],
    'AMZN': [('2027-02-04', 'Earnings Q4')],
    'META': [('2027-02-03', 'Earnings Q4')],
    'GOOGL': [('2027-02-02', 'Earnings Q4')],
    'AMD': [('2027-02-02', 'Earnings Q4')],
    'COIN': [('2027-02-13', 'Earnings Q4')],
    'MSTR': [('2027-02-09', 'Earnings Q4')],
    'PLTR': [('2027-02-08', 'Earnings Q4')],
}

# T-Invest Margin Lending Tiers (Лонг ×N / Шорт ×M) for MOEX equities
TINVEST_MOEX_TIER1 = {
    'SBER', 'SBERP', 'GAZP', 'LKOH', 'ROSN', 'NVTK', 'GMKN', 'YDEX', 'T',
    'TATN', 'TATNP', 'SNGS', 'SNGSP', 'PLZL', 'VTBR', 'MOEX', 'CHMF', 'NLMK', 'MAGN', 'ALRS',
}
TINVEST_MOEX_TIER2 = {
    'OZON', 'AFLT', 'MTSS', 'IRAO', 'PHOR', 'RUAL', 'TRNFP', 'AFKS', 'SIBN',
    'POSI', 'HEAD', 'FLOT', 'BSPB', 'SVCB', 'PIKK', 'VKCO', 'HYDR', 'FEES', 'RTKM', 'X5', 'MGNT',
}
TINVEST_MOEX_TIER3 = {
    'SMLT', 'ASTR', 'SOFL', 'WUSH', 'SPBE', 'MTLR', 'MTLRP', 'RNFT', 'FESH',
    'SELG', 'UGLD', 'NMTP', 'BANE', 'BANEP', 'BELU', 'MDMG', 'RENI', 'LEAS', 'ENPG', 'SGZH',
}
MOEX_RADAR_KNOWN_EQUITIES = frozenset(TINVEST_MOEX_TIER1 | TINVEST_MOEX_TIER2 | TINVEST_MOEX_TIER3)


def _is_setup_radar_equity(meta: dict) -> bool:
    """Accept Russian shares explicitly listed in MOEX levels 1–3; use TQBR/tier metadata as fallback."""
    if str(meta.get('cat') or '').lower() != 'moex' or not str(meta.get('symbol') or '').upper().startswith('MOEX:'):
        return False
    board = str(meta.get('class_code') or '').strip().upper()
    # A high listing level does not make an ETF or bond an ordinary share.
    if board and board != 'TQBR':
        return False
    raw_level = meta.get('list_level')
    if raw_level not in (None, ''):
        try:
            return 1 <= int(raw_level) <= 3
        except (TypeError, ValueError):
            pass
    if board:
        return board == 'TQBR'
    symbol = str(meta.get('symbol') or '')
    ticker = str(meta.get('ticker') or symbol.partition(':')[2]).strip().upper()
    if ticker in MOEX_RADAR_KNOWN_EQUITIES:
        return True
    # MOEX ISS board endpoint is already scoped to TQBR common shares.
    return str(meta.get('data_source') or '').lower() == 'moex_iss'


def _setup_radar_matching_signals(item: dict) -> list[str]:
    """Return only the two high-conviction radar events that clear both user-set thresholds."""
    try:
        readiness = float(item.get('readiness_pct') or 0)
        rvol = float(item.get('rvol') or 0)
    except (TypeError, ValueError):
        return []
    if readiness < 88 or rvol < 2.0:
        return []
    signals = set(item.get('signals') or ())
    return [signal for signal in ('impulse', 'panic_rebound') if signal in signals]


def resolve_tinvest_leverage(
    symbol: str,
    cat: str = '',
    ticker: str = '',
    *,
    dlong: float = 0.0,
    dshort: float = 0.0,
    short_enabled_flag: bool | None = None,
) -> dict:
    """Compute realistic T-Invest margin leverage multipliers (Лонг ×N · Шорт ×M)."""
    sym = (symbol or '').strip().upper()
    pfx, _, code = sym.partition(':')
    tk = (ticker or code or sym).strip().upper()
    cat_l = (cat or pfx).strip().lower()

    # 1) Exact live risk-rates from T-Invest API if provided (dlong / dshort = initial margin fraction)
    if dlong > 0.02:
        l_max = min(10, max(1, int(round(1.0 / dlong))))
        if short_enabled_flag is False or dshort <= 0.02:
            s_max = 0
        else:
            s_max = min(10, max(1, int(round(1.0 / dshort))))
    elif cat_l == 'nasdaq' or pfx == 'NASDAQ':
        spec = NASDAQ_SPECS_MAP.get(tk)
        l_max = int(spec[6]) if spec else 3
        s_max = int(spec[7]) if spec else 2
    elif cat_l == 'forts' or pfx == 'FORTS':
        # Index futures on FORTS carry ~12-15% initial margin (ГО) => ~x7 leverage
        l_max, s_max = 7, 7
    elif cat_l == 'commodity':
        l_max, s_max = 6, 6
    elif cat_l == 'index' or pfx == 'INDEX':
        l_max, s_max = 5, 5
    elif cat_l == 'crypto_fut' or pfx == 'CRYPTO_FUT':
        l_max, s_max = 10, 10
    elif cat_l == 'crypto' or pfx == 'CRYPTO':
        l_max = 5 if tk in {'BTCUSDT', 'ETHUSDT', 'SOLUSDT', 'BNBUSDT', 'XRPUSDT', 'TONUSDT'} else 3
        s_max = l_max
    else:
        # MOEX Stocks — T-Invest liquid margin list
        if tk in TINVEST_MOEX_TIER1:
            l_max, s_max = 5, 5
        elif tk in TINVEST_MOEX_TIER2:
            l_max, s_max = 3, 3
        elif tk in TINVEST_MOEX_TIER3:
            l_max, s_max = 2, 2
        else:
            l_max, s_max = 1, 0

    short_ok = s_max > 0
    if short_ok:
        lbl = f'⚡ Т-Плечо: Лонг ×{l_max} · Шорт ×{s_max}'
        badge = f'×{l_max}' if l_max == s_max else f'×{l_max}/×{s_max}'
    else:
        lbl = f'⚡ Т-Плечо: Лонг ×{l_max} · Без шорта' if l_max > 1 else '🔒 Без плеча (Лонг ×1 · Без шорта)'
        badge = f'×{l_max} Лонг' if l_max > 1 else '×1'
    return {
        'max_long_lev': l_max,
        'max_short_lev': s_max,
        'short_enabled': short_ok,
        'leverage_badge': badge,
        'leverage_label': lbl,
    }


# Strict Index-Only Russian Futures whitelist for the Фьюч ('forts') tab
INDEX_FORTS_FAMILIES = {
    'IMOEXF': 'IMOEXF',
    'IMOEX': 'IMOEXF',
    'MIX': 'MIX',
    'MXI': 'MXI',
    'RTS': 'RTS',
    'RTSM': 'RTSM',
    'RGBIF': 'RGBIF',
    'RGBI': 'RGBI',
}
INDEX_FORTS_PREFIX2 = {
    'MX': 'MIX',
    'MM': 'MXI',
    'RI': 'RTS',
    'RM': 'RTSM',
    'RB': 'RGBI',
}


def _index_forts_family(ticker: str, asset_code: str = '') -> str:
    """Return index-future family key if contract is a Russian Index Future, else empty string."""
    tk = (ticker or '').strip().upper()
    ac = (asset_code or '').strip().upper()
    if tk in INDEX_FORTS_FAMILIES:
        return INDEX_FORTS_FAMILIES[tk]
    if ac in INDEX_FORTS_FAMILIES:
        return INDEX_FORTS_FAMILIES[ac]
    if len(tk) == 4 and tk[-1].isdigit() and tk[-2] in {'F', 'G', 'H', 'J', 'K', 'M', 'N', 'Q', 'U', 'V', 'X', 'Z'}:
        return INDEX_FORTS_PREFIX2.get(tk[:2], '')
    return ''


def _make_index_candles_gapless(candles: list[dict], bucket_sec: int = 3600) -> list[dict]:
    """
    Eliminate overnight / inter-session price gaps on Index charts while keeping the
    latest candle close 100.00% identical to the real live index value.
    Walks backwards from the newest bar and removes session-break jumps (prev_close -> cur_open).
    """
    if not candles or len(candles) < 2:
        return candles
    out = [dict(c) for c in candles]
    cum_shift = 0.0
    for i in range(len(out) - 1, 0, -1):
        dt = int(candles[i]['t']) - int(candles[i - 1]['t'])
        orig_cur_o = float(candles[i]['o'])
        orig_prev_c = float(candles[i - 1]['c'])
        is_session_break = False
        if orig_prev_c > 0 and orig_cur_o > 0:
            gap = orig_cur_o - orig_prev_c
            rel_gap = abs(gap) / orig_prev_c
            is_session_break = (dt > max(int(bucket_sec * 1.5), 3600)) or (rel_gap >= 0.0012)
            if is_session_break:
                cum_shift += gap
        if abs(cum_shift) > 1e-9:
            for k in ('o', 'h', 'l', 'c'):
                out[i - 1][k] = round(max(0.01, float(candles[i - 1][k]) + cum_shift), 4)
        if is_session_break:
            out[i]['o'] = float(out[i - 1]['c'])
            out[i]['h'] = max(float(out[i]['h']), float(out[i]['o']), float(out[i]['c']))
            out[i]['l'] = min(float(out[i]['l']), float(out[i]['o']), float(out[i]['c']))
    return out


def diagnose_losing_trade_with_candles(trade: dict, candles: list[dict] | None = None, q_bar: dict | None = None) -> str:
    """
    Е 4.3 — Analyze actual market candles (EMA50/200 trend, RSI-14, ATR-14 stop tightness,
    news/volatility impulse, and Whale/Real-Trade CVD flow) to explain why a trade closed at a loss.
    """
    pnl_r = float(trade.get('pnl_rub') or 0)
    if pnl_r >= 0:
        return ''
    if not candles or len(candles) < 16:
        from storage import build_fallback_loss_reason
        return build_fallback_loss_reason(trade, q_bar)

    side = str(trade.get('direction') or 'LONG').upper()
    ep = float(trade.get('entry_price') or 0)
    cp = float(trade.get('close_price') or ep)
    sl = float(trade.get('sl_price') or 0)
    lev = max(1.0, float(trade.get('leverage') or 1.0))
    open_ts = int(trade.get('opened_at') or trade.get('created_at') or 0)
    close_ts = int(trade.get('closed_at') or 0)

    # Locate entry bar index (closest timestamp <= open_ts, else len-6)
    entry_idx = len(candles) - 1
    if open_ts > 0:
        for idx, c in enumerate(candles):
            if int(c['t']) <= open_ts:
                entry_idx = idx
            else:
                break
    entry_idx = max(14, min(len(candles) - 1, entry_idx))
    close_idx = len(candles) - 1
    if close_ts > 0:
        for idx, c in enumerate(candles):
            if int(c['t']) <= close_ts:
                close_idx = idx

    # Compute causal EMA50, EMA200, ATR(14), RSI(14), AvgVol(20) up to entry_idx
    ema50 = float(candles[0]['c'])
    ema200 = float(candles[0]['c'])
    k50, k200 = 2.0 / 51.0, 2.0 / 201.0
    trs: list[float] = []
    gains: list[float] = []
    losses_rsi: list[float] = []
    vols: list[float] = []
    for i in range(0, entry_idx + 1):
        cl = float(candles[i]['c'])
        hi = float(candles[i]['h'])
        lo = float(candles[i]['l'])
        prev_c = float(candles[i - 1]['c']) if i > 0 else float(candles[i]['o'])
        ema50 = cl * k50 + ema50 * (1.0 - k50)
        ema200 = cl * k200 + ema200 * (1.0 - k200)
        trs.append(max(hi - lo, abs(hi - prev_c), abs(lo - prev_c)))
        diff = cl - prev_c
        gains.append(max(0.0, diff))
        losses_rsi.append(max(0.0, -diff))
        vols.append(float(candles[i].get('v') or 0))

    atr14 = sum(trs[-14:]) / min(14, len(trs)) if trs else max(ep * 0.01, 1e-6)
    avg_gain = sum(gains[-14:]) / 14.0
    avg_loss = sum(losses_rsi[-14:]) / 14.0
    rsi14 = 100.0 if avg_loss <= 1e-12 else (100.0 - (100.0 / (1.0 + avg_gain / avg_loss)))
    avg_vol20 = (sum(vols[-21:-1]) / max(1, len(vols[-21:-1]))) if len(vols) > 3 else 1.0

    reasons: list[str] = []

    # 1. Counter-trend entry check
    if side == 'LONG' and ep < ema50 and ema50 < ema200:
        reasons.append('вход в ЛОНГ против нисходящего тренда (цена ниже EMA50 и EMA200 — ловля падающего ножа без слома структуры)')
    elif side == 'SHORT' and ep > ema50 and ema50 > ema200:
        reasons.append('вход в ШОРТ против устойчивого восходящего тренда (цена выше растущих EMA50 и EMA200)')

    # 2. RSI Overbought / Oversold FOMO check
    if side == 'LONG' and rsi14 >= 69.0:
        reasons.append(f'покупка на перегретом импульсе (RSI {rsi14:.0f} в зоне перекупленности — началась фиксация прибыли крупняка)')
    elif side == 'SHORT' and rsi14 <= 31.0:
        reasons.append(f'шорт на перепроданном дне (RSI {rsi14:.0f} — сработал технический отскок и шорт-сквиз)')

    # 3. Real-Trade / Whale CVD Order Flow opposition
    cvd_slice = candles[max(0, entry_idx - 5):min(len(candles), max(entry_idx + 2, close_idx + 1))]
    tot_bv = sum(float(x.get('bv') or 0) for x in cvd_slice if x.get('real_cvd'))
    tot_sv = sum(float(x.get('sv') or 0) for x in cvd_slice if x.get('real_cvd'))
    if (tot_bv + tot_sv) > 0:
        sell_sh = tot_sv / (tot_bv + tot_sv) * 100.0
        buy_sh = 100.0 - sell_sh
        if side == 'LONG' and sell_sh >= 57.0:
            reasons.append(f'поток рыночных сделок CVD давил в продажу ({sell_sh:.0f}% агрессивных оферов против лонга)')
        elif side == 'SHORT' and buy_sh >= 57.0:
            reasons.append(f'крупный покупатель по ленте CVD выкупал ликвидность ({buy_sh:.0f}% рыночных покупок против шорта)')

    # 4. News / Volatility Spike during trade window
    trade_bars = candles[entry_idx:max(entry_idx + 1, close_idx + 1)]
    max_bar_tr = max((float(b['h']) - float(b['l'])) for b in trade_bars) if trade_bars else 0.0
    max_bar_vol = max((float(b.get('v') or 0)) for b in trade_bars) if trade_bars else 0.0
    if atr14 > 0 and (max_bar_tr >= 2.05 * atr14 or (avg_vol20 > 0 and max_bar_vol >= 2.3 * avg_vol20)):
        rvol_spike = (max_bar_vol / avg_vol20) if avg_vol20 > 0 else 2.0
        reasons.append(f'аномальный новостной импульс / всплеск волатильности ({max_bar_tr / atr14:.1f}× ATR, объём {rvol_spike:.1f}× к норме)')

    # 5. Stop-loss placed inside market noise (< 0.65 ATR)
    if sl > 0 and atr14 > 0 and abs(ep - sl) < 0.65 * atr14:
        reasons.append(f'слишком короткий стоп ({abs(ep - sl) / atr14:.2f}× ATR — выбило обычным рыночным шумом до отработки идеи)')

    if not reasons:
        adv_pct = abs(cp - ep) / max(ep, 1e-9) * 100.0
        reasons.append(
            f'ложный пробой уровня / снятие стопов за локальным экстремумом (ход против входа {adv_pct:.2f}%)'
        )
    if lev >= 2.0:
        reasons.append(f'плечо ×{lev:g} усилило итоговый минус')

    return '🧠 Разбор бота: ' + '; '.join(reasons[:3]) + '.'

TF_SECONDS = {
    '1m': 60,
    '5m': 300,
    '15m': 900,
    '1H': 3600,
    '4H': 14400,
    '1D': 86400,
    '1W': 604800,
}

BINANCE_TF = {
    '1m': '1m',
    '5m': '5m',
    '15m': '15m',
    '1H': '1h',
    '4H': '4h',
    '1D': '1d',
    '1W': '1w',
}

OKX_TF = {
    '1m': '1m',
    '5m': '5m',
    '15m': '15m',
    '1H': '1H',
    '4H': '4H',
    '1D': '1Dutc',
    '1W': '1Wutc',
}

TINVEST_REST_BASE = 'https://invest-public-api.tbank.ru/rest/tinkoff.public.invest.api.contract.v1.'
TINVEST_CANDLE_PLAN = {
    '1m': ('CANDLE_INTERVAL_1_MIN', [(69 * 3600, 46 * 3600), (46 * 3600, 23 * 3600), (23 * 3600, 0)]),
    '5m': ('CANDLE_INTERVAL_5_MIN', [(18 * 86400, 12 * 86400), (12 * 86400, 6 * 86400), (6 * 86400, 0)]),
    '15m': ('CANDLE_INTERVAL_15_MIN', [(38 * 86400, 19 * 86400), (19 * 86400, 0)]),
    '1H': ('CANDLE_INTERVAL_HOUR', [(150 * 86400, 75 * 86400), (75 * 86400, 0)]),
    '4H': ('CANDLE_INTERVAL_4_HOUR', [(240 * 86400, 160 * 86400), (160 * 86400, 80 * 86400), (80 * 86400, 0)]),
    '1D': ('CANDLE_INTERVAL_DAY', [(1020 * 86400, 680 * 86400), (680 * 86400, 340 * 86400), (340 * 86400, 0)]),
    '1W': ('CANDLE_INTERVAL_WEEK', [(1800 * 86400, 0)]),
}
TOP_MOEX_TICKERS = (
    'SBER', 'SBERP', 'T', 'LKOH', 'GAZP', 'YDEX', 'ROSN', 'NVTK', 'GMKN', 'PLZL', 'TATN', 'TATNP',
    'SMLT', 'PIKK', 'LSRG', 'ETLN', 'SNGS', 'SNGSP', 'VTBR', 'ALRS', 'CHMF', 'NLMK', 'MAGN', 'MTLR', 'MTLRP',
    'MOEX', 'SPBE', 'OZON', 'AFLT', 'HEAD', 'SIBN', 'MTSS', 'AFKS', 'SVCB', 'BSPB', 'MBNK', 'RENI', 'LEAS',
    'ASTR', 'POSI', 'DIAS', 'IVA', 'DATA', 'SOFL', 'VKCO', 'WUSH', 'DELI', 'CNRU', 'HNFG', 'MDMG', 'EUTR',
    'RUAL', 'PHOR', 'AKRN', 'IRAO', 'HYDR', 'FEES', 'UPRO', 'MSNG', 'TGKA', 'TRNFP', 'BANE', 'BANEP', 'RNFT',
    'FLOT', 'NMTP', 'FESH', 'SELG', 'UGLD', 'VSMO', 'UNAC', 'IRKT', 'KMAZ', 'SOLR', 'BELU', 'AQUA', 'LENT',
    'FIXP', 'MGNT', 'X5', 'SFIN', 'ZAYM', 'ABIO', 'GTRK', 'SGZH', 'MVID', 'APTK', 'OGKB', 'ENPG', 'RTKM', 'RTKMP',
)
TOP_MOEX_RANK = {t: len(TOP_MOEX_TICKERS) - i for i, t in enumerate(TOP_MOEX_TICKERS)}

# Comprehensive Russian & Global Commodity + Benchmark Futures registry on MOEX FORTS
# Format: code -> (ru_title, is_commodity, base_priority)
FORTS_ASSET_META: dict[str, tuple[str, bool, int]] = {
    # Драгоценные металлы (Золото, Серебро, Платина, Палладий — долларовые и рублевые РФ)
    'GOLD': ('🥇 Золото ($/унц · GOLD)', True, 99),
    'GLDRUBF': ('🥇 Золото РФ (вечный ₽/г)', True, 96),
    'GL': ('🥇 Золото РФ (₽/г)', True, 89),
    'GOLDM': ('🥇 Мини-Золото (GOLDM)', True, 88),
    'SILV': ('🥈 Серебро ($/унц · SILV)', True, 95),
    'SILVM': ('🥈 Мини-Серебро (SILVM)', True, 85),
    'SL': ('🥈 Серебро РФ (₽/г)', True, 82),
    'PLT': ('⚪ Платина (PLT)', True, 87),
    'PLTM': ('⚪ Мини-Платина (PLTM)', True, 79),
    'PLD': ('⚙️ Палладий (PLD)', True, 86),
    'PLDM': ('⚙️ Мини-Палладий (PLDM)', True, 78),
    # Энергоносители (Нефть Brent/WTI, Природный газ, Газ TTF, Бензин и Дизель РФ)
    'BR': ('🛢 Нефть Brent (BR)', True, 98),
    'BRM': ('🛢 Мини-Нефть Brent (BRM)', True, 86),
    'WTI': ('🛢 Нефть WTI Light Sweet', True, 83),
    'CL': ('🛢 Нефть WTI Light Sweet', True, 83),
    'NG': ('🔥 Природный газ (Henry Hub · NG)', True, 97),
    'NGM': ('🔥 Мини-Газ (NGM)', True, 85),
    'TTF': ('🔥 Европейский газ TTF', True, 86),
    'AI92': ('⛽ Бензин АИ-92 (РФ)', True, 81),
    'AI95': ('⛽ Бензин АИ-95 (РФ)', True, 80),
    'DTL': ('⛽ Дизельное топливо (РФ)', True, 79),
    # Агро / Сельхозтовары (Какао, Кофе, Пшеница РФ, Сахар, Апельсиновый сок, Кукуруза)
    'COCOA': ('🍫 Какао (COCOA)', True, 94),
    'COFFEE': ('☕ Кофе Арабика (COFFEE)', True, 88),
    'WHEAT': ('🌾 Пшеница РФ (WHEAT)', True, 84),
    'SUGR': ('🍬 Сахар-сырец (SUGR)', True, 82),
    'SUGAR': ('🍬 Сахар (SUGAR)', True, 80),
    'ORANGE': ('🍊 Апельсиновый сок (ORANGE)', True, 81),
    'CORN': ('🌽 Кукуруза (CORN)', True, 78),
    # Промышленные цветные металлы (Медь, Алюминий, Никель, Цинк)
    'COPPER': ('🧱 Медь (COPPER)', True, 85),
    'COPP': ('🧱 Медь (COPPER)', True, 85),
    'ALUM': ('🧱 Алюминий (ALUM)', True, 84),
    'NICKEL': ('🧱 Никель (NICKEL)', True, 81),
    'NICK': ('🧱 Никель (NICKEL)', True, 81),
    'ZINC': ('🧱 Цинк (ZINC)', True, 80),
    # Ключевые валютные и индексные фьючерсы МОЕХ (для правильного топа во вкладке Фьюч)
    'SI': ('💵 Доллар / Рубль (Si)', False, 99),
    'USDRUBF': ('💵 Доллар / Рубль (вечный)', False, 97),
    'CNY': ('💴 Юань / Рубль (CNY)', False, 98),
    'CNYRUBF': ('💴 Юань / Рубль (вечный)', False, 96),
    'EU': ('💶 Евро / Рубль (Eu)', False, 92),
    'EURRUBF': ('💶 Евро / Рубль (вечный)', False, 92),
    'MIX': ('📊 Индекс МосБиржи (MIX)', False, 98),
    'MXI': ('📊 Мини-Индекс МосБиржи (MXI)', False, 93),
    'IMOEXF': ('📊 Индекс МосБиржи (вечный)', False, 97),
    'IMOEX': ('📊 Индекс МосБиржи (вечный)', False, 97),
    'RTS': ('📊 Индекс РТС (RTS)', False, 94),
    'RTSM': ('📊 Мини-РТС (RTSM)', False, 85),
    'NASD': ('💻 Индекс NASDAQ 100 (NASD)', False, 91),
    'SPYF': ('🇺🇸 Индекс S&P 500 (SPYF)', False, 90),
    'RGBI': ('🏛 Гособлигации ОФЗ (RGBI)', False, 89),
    'RGBIF': ('🏛 Гособлигации ОФЗ (вечный)', False, 87),
    'SBERF': ('🏦 Сбербанк (вечный фьючерс)', False, 91),
    'SBRF': ('🏦 Сбербанк (фьючерс)', False, 90),
    'GAZPF': ('🔥 Газпром (вечный фьючерс)', False, 89),
    'GAZR': ('🔥 Газпром (фьючерс)', False, 88),
}

FORTS_PREFIX2_TO_ASSET: dict[str, str] = {
    'GD': 'GOLD', 'GL': 'GL', 'GN': 'GOLDM',
    'SV': 'SILV', 'S1': 'SILVM', 'S2': 'SL',
    'PT': 'PLT', 'LT': 'PLTM', 'PD': 'PLD', 'LD': 'PLDM',
    'BR': 'BR', 'BM': 'BRM', 'WT': 'WTI',
    'NG': 'NG', 'NR': 'NGM', 'FF': 'TTF',
    '92': 'AI92', '95': 'AI95', 'DL': 'DTL',
    'CC': 'COCOA', 'KC': 'COFFEE', 'W4': 'WHEAT',
    'SA': 'SUGR', 'SU': 'SUGAR', 'OJ': 'ORANGE', 'C9': 'CORN',
    'CE': 'COPPER', 'CO': 'COPPER', 'AN': 'ALUM', 'NC': 'NICKEL', 'ZC': 'ZINC',
    'SI': 'SI', 'CR': 'CNY', 'EU': 'EU', 'MX': 'MIX', 'MM': 'MXI',
    'RI': 'RTS', 'NA': 'NASD', 'SF': 'SPYF', 'RB': 'RGBI', 'SR': 'SBRF', 'GZ': 'GAZR',
}

_FUT_MONTH_ORDER = {'F': 1, 'G': 2, 'H': 3, 'J': 4, 'K': 5, 'M': 6, 'N': 7, 'Q': 8, 'U': 9, 'V': 10, 'X': 11, 'Z': 12}


def _forts_expiry_rank(ticker: str) -> int:
    """Return lower integer for nearer contract month so front-month contracts always rank above far-month."""
    tk = (ticker or '').strip().upper()
    if tk.endswith('F') and len(tk) >= 5:
        return 0  # Perpetual contract
    if len(tk) >= 4 and tk[-1].isdigit() and tk[-2] in _FUT_MONTH_ORDER:
        cur_y = (datetime.now(timezone.utc).year) % 10
        yr_d = int(tk[-1])
        dy = (yr_d - cur_y) % 10
        if dy > 7:
            dy -= 10
        return max(1, (dy + 1) * 12 + _FUT_MONTH_ORDER[tk[-2]])
    return 50


def _classify_forts_contract(ticker: str, short_name: str = '', raw_name: str = '', asset_code: str = '') -> tuple[str, bool, int]:
    """Return (enriched_display_name, is_commodity, priority_score) for any MOEX FORTS contract."""
    tk = (ticker or '').strip().upper()
    ac = (asset_code or '').strip().upper()
    sh = (short_name or '').strip()
    rn = (raw_name or '').strip()

    spec = FORTS_ASSET_META.get(tk) or (FORTS_ASSET_META.get(ac) if ac else None)
    if spec is None:
        # Extract prefix before '-' from names like 'GOLD-12.26', 'COCOA-2.27', 'BR-1.27'
        for txt in (sh, rn):
            m = re.search(r'\b([A-Za-z0-9]{2,8})-\d{1,2}\.\d{2}\b', txt)
            if m:
                cand = m.group(1).upper()
                if cand in FORTS_ASSET_META:
                    spec = FORTS_ASSET_META[cand]
                    break
    if spec is None and len(tk) == 4 and tk[-1].isdigit() and tk[-2].upper() in _FUT_MONTH_ORDER:
        mapped = FORTS_PREFIX2_TO_ASSET.get(tk[:2].upper())
        if mapped:
            spec = FORTS_ASSET_META.get(mapped)

    if spec is not None:
        ru_title, is_comm, prio = spec
        # Keep month tag like 'GOLD-12.26' if available
        m_tag = ''
        for txt in (sh, rn):
            m = re.search(r'\b([A-Za-z0-9]{2,8}-\d{1,2}\.\d{2})\b', txt)
            if m:
                m_tag = m.group(1)
                break
        disp = f'{m_tag} · {ru_title}' if m_tag else f'{tk} · {ru_title}'
        return disp, is_comm, prio

    # Keyword fallback for any newly listed commodity contract on MOEX
    low_all = f'{sh} {rn} {ac}'.lower()
    if any(k in low_all for k in ('золот', 'нефт', 'газ', 'сереб', 'платин', 'паллад', 'медь', 'алюм', 'никел', 'цинк', 'какао', 'кофе', 'пшен', 'сахар', 'кукур', 'апельс', 'бензин', 'дизел', 'gold', 'brent', 'wti', 'cocoa', 'coffee', 'wheat', 'sugar', 'copper')):
        base_lbl = rn or sh or tk
        return base_lbl, True, 82

    clean_nm = rn if rn and rn != tk else (f'{sh} · Фьючерс МОЕХ' if sh and sh != tk else f'{tk} · Фьючерс МОЕХ')
    return clean_nm, False, 10


def _q_to_float(q: dict | None) -> float:
    if not isinstance(q, dict):
        return 0.0
    try:
        return int(q.get('units') or 0) + int(q.get('nano') or 0) / 1_000_000_000.0
    except Exception:
        return 0.0


def _step_decimals(q: dict | None, default: int = 2) -> int:
    step = _q_to_float(q)
    if step <= 0:
        return default
    s = f'{step:.8f}'.rstrip('0').rstrip('.')
    return len(s.split('.')[1]) if '.' in s else 0


def _iso_utc(epoch_sec: float | int) -> str:
    return datetime.fromtimestamp(int(epoch_sec), timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _parse_iso_utc(ts_str: str) -> int:
    clean = str(ts_str or '').strip()
    if clean.endswith('Z'):
        clean = clean[:-1] + '+00:00'
    return int(datetime.fromisoformat(clean).timestamp())


def verify_telegram_webapp_init_data(init_data: str, bot_token: str, max_age_sec: int = 86400) -> int | None:
    if not init_data or not bot_token:
        return None
    try:
        pairs = dict(parse_qsl(init_data, keep_blank_values=True))
        received_hash = pairs.pop('hash', '')
        if not received_hash:
            return None
        auth_date = int(pairs.get('auth_date', '0') or '0')
        if auth_date <= 0 or abs(now() - auth_date) > max_age_sec:
            return None
        check_str = '\n'.join(f'{k}={pairs[k]}' for k in sorted(pairs.keys()))
        secret_key = hmac.new(b'WebAppData', bot_token.encode(), hashlib.sha256).digest()
        calc_hash = hmac.new(secret_key, check_str.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(calc_hash, received_hash):
            return None
        user_obj = json.loads(pairs.get('user', '{}'))
        uid = user_obj.get('id')
        return int(uid) if isinstance(uid, int) and uid > 0 else None
    except Exception:
        return None


def _parse_moex_ts(ts_str: str) -> int:
    dt = datetime.strptime(ts_str[:19], '%Y-%m-%d %H:%M:%S').replace(tzinfo=MSK)
    return int(dt.timestamp())


def _split_candle_buys_sells(
    o: float, h: float, l: float, c: float, v: float, prev_c: float | None = None
) -> tuple[float, float, float, float]:
    """Decompose bar volume into market buys (bv), market sells (sv), and intrabar delta excursions (dh, dl)."""
    vol = max(0.0, float(v or 0.0))
    if vol <= 0.0:
        return 0.0, 0.0, 0.0, 0.0
    rng = h - l
    if rng <= 1e-12:
        if prev_c is not None and c > prev_c:
            return vol, 0.0, vol, 0.0
        if prev_c is not None and c < prev_c:
            return 0.0, vol, 0.0, -vol
        half = vol * 0.5
        return half, half, half * 0.25, -half * 0.25

    if c >= o:
        # Intrabar path: Open -> Low (sell) -> High (buy) -> Close (sell)
        s1 = max(0.0, o - l)
        b1 = rng
        s2 = max(0.0, h - c)
        tot = s1 + b1 + s2
        bv = vol * (b1 / tot)
        sv = max(0.0, vol - bv)
        d1 = -vol * (s1 / tot)
        d2 = d1 + bv
        d3 = bv - sv
    else:
        # Intrabar path: Open -> High (buy) -> Low (sell) -> Close (buy)
        b1 = max(0.0, h - o)
        s1 = rng
        b2 = max(0.0, c - l)
        tot = b1 + s1 + b2
        bv = vol * ((b1 + b2) / tot)
        sv = max(0.0, vol - bv)
        d1 = vol * (b1 / tot)
        d2 = d1 - sv
        d3 = bv - sv

    dh = max(0.0, d1, d2, d3)
    dl = min(0.0, d1, d2, d3)
    return bv, sv, dh, dl


def _enrich_candles_delta(candles: list[dict]) -> list[dict]:
    prev_c = None
    for c in candles:
        if 'bv' not in c or 'sv' not in c:
            bv, sv, dh, dl = _split_candle_buys_sells(c['o'], c['h'], c['l'], c['c'], c['v'], prev_c)
            c['bv'] = round(bv, 6)
            c['sv'] = round(sv, 6)
            c['dh'] = round(dh, 6)
            c['dl'] = round(dl, 6)
        elif 'dh' not in c or 'dl' not in c:
            delta = float(c['bv']) - float(c['sv'])
            rng = max(1e-12, c['h'] - c['l'])
            up_wick = max(0.0, c['h'] - max(c['o'], c['c'])) / rng
            lo_wick = max(0.0, min(c['o'], c['c']) - c['l']) / rng
            vol = float(c['bv']) + float(c['sv'])
            c['dh'] = round(max(0.0, delta) + vol * up_wick * 0.35, 6)
            c['dl'] = round(min(0.0, delta) - vol * lo_wick * 0.35, 6)
        prev_c = c['c']
    return candles


def _aggregate_candles(candles: list[dict], bucket_sec: int) -> list[dict]:
    if not candles or bucket_sec <= 60:
        return candles
    _enrich_candles_delta(candles)
    grouped: dict[int, dict] = {}
    for c in candles:
        b = (int(c['t']) // bucket_sec) * bucket_sec
        bv = float(c.get('bv', 0.0))
        sv = float(c.get('sv', 0.0))
        sub_delta = bv - sv
        sub_dh = float(c.get('dh', max(0.0, sub_delta)))
        sub_dl = float(c.get('dl', min(0.0, sub_delta)))
        cur = grouped.get(b)
        if cur is None:
            grouped[b] = {
                't': b,
                'o': c['o'],
                'h': c['h'],
                'l': c['l'],
                'c': c['c'],
                'v': c['v'],
                'bv': bv,
                'sv': sv,
                '_run': sub_delta,
                'dh': max(0.0, sub_dh, sub_delta),
                'dl': min(0.0, sub_dl, sub_delta),
            }
        else:
            if c['h'] > cur['h']:
                cur['h'] = c['h']
            if c['l'] < cur['l']:
                cur['l'] = c['l']
            cur['c'] = c['c']
            cur['v'] += c['v']
            prev_run = cur['_run']
            cur['bv'] += bv
            cur['sv'] += sv
            cur['_run'] = prev_run + sub_delta
            cur['dh'] = max(cur['dh'], prev_run + sub_dh, cur['_run'])
            cur['dl'] = min(cur['dl'], prev_run + sub_dl, cur['_run'])
    out = []
    for k in sorted(grouped.keys()):
        item = grouped[k]
        item.pop('_run', None)
        out.append(item)
    return out


DB_TICK_SEC = 900


def _db_tick() -> int:
    """Shared 15-minute clock for background DB work. All idle DB reads and writes happen on the same
    tick, so Neon wakes once per tick instead of many times per hour (each wake keeps compute on 5 min)."""
    return int(time.time() // DB_TICK_SEC)


def _sleep_to_next_db_tick() -> float:
    """Seconds until just after the next tick (5 s margin)."""
    return max(5.0, (_db_tick() + 1) * DB_TICK_SEC - time.time() + 5.0)

PREWARM_MAX_RSS_MB = 350.0


def _peak_rss_mb() -> float:
    """Peak resident memory of this process in MB (Linux ru_maxrss is in KB). 0.0 if unavailable."""
    try:
        import resource
        return float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) / 1024.0
    except Exception:
        return 0.0


class MarketHub:
    """Cached async market-data aggregator for T-Invest Real-Time / MOEX (TQBR, FORTS, Indices) and Crypto."""

    def __init__(self, token_getter=None, store_getter=None):
        self._session: aiohttp.ClientSession | None = None
        self._cache: dict[str, tuple[float, object]] = {}
        self._inflight: dict[str, asyncio.Future] = {}
        self._bg_tasks: set[asyncio.Task] = set()
        self._db_hydrated: bool = False
        self._hydrate_lock = asyncio.Lock()
        self._token_getter = token_getter
        self._store_getter = store_getter
        self._last_token: str = ''
        self._real_trade_bars: dict[tuple[str, int], dict[int, list[float]]] = {}
        self._whale_bars: dict[tuple[str, int], dict[int, list[dict]]] = {}
        self._dirty_cvd_bars: dict[tuple[str, int, int], tuple[float, float, float, float]] = {}
        self._persisted_cvd_totals: dict[tuple[str, int, int], float] = {}
        self._last_db_persist_at: dict[str, float] = {}
        self._last_cvd_flush_mono: float = 0.0
        self._cvd_db_cache: dict[tuple[str, int], tuple[float, int, int, dict[int, dict]]] = {}

    def _spawn_bg(self, coro):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        task = loop.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    async def hydrate_from_db(self):
        if self._db_hydrated:
            return
        async with self._hydrate_lock:
            if self._db_hydrated:
                return
            db_st = self._db_store()
            if db_st is None or not hasattr(db_st, 'load_all_market_cache'):
                self._db_hydrated = True
                return
            try:
                # Only fresh rows (6 h) and at most 80 of them: each row can hold up to 500 candles.
                rows = await asyncio.to_thread(db_st.load_all_market_cache, 21600, 80)
                now_wall = int(time.time())
                now_mono = time.monotonic()
                for c_key, val, upd_ts in rows:
                    if c_key not in self._cache and val is not None:
                        age = max(0, now_wall - int(upd_ts or now_wall))
                        self._cache[c_key] = (now_mono - age, val)
            except Exception as exc:
                LOG.debug('Market cache hydrate skipped: %s', exc)
            finally:
                self._db_hydrated = True

    def set_token_getter(self, getter):
        self._token_getter = getter

    def set_store_getter(self, getter):
        self._store_getter = getter

    def _db_store(self):
        if self._store_getter is None:
            return None
        try:
            return self._store_getter()
        except Exception:
            return None

    def current_tinvest_token(self) -> str:
        tok = ''
        if self._token_getter is not None:
            try:
                tok = (self._token_getter() or '').strip()
            except Exception:
                tok = ''
        if not tok:
            tok = (os.getenv('TINKOFF_TOKEN', '') or os.getenv('TINVEST_TOKEN', '')).strip()
        if tok != self._last_token:
            self._last_token = tok
            self.invalidate_market_cache()
        return tok

    def invalidate_market_cache(self):
        self._cache.clear()

    async def session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            timeout = aiohttp.ClientTimeout(total=12, connect=5)
            connector = aiohttp.TCPConnector(limit=30, ttl_dns_cache=300)
            self._session = aiohttp.ClientSession(
                timeout=timeout,
                connector=connector,
                headers={'User-Agent': 'InvestClubTerminal/2.1'},
            )
        return self._session

    async def close(self):
        if self._bg_tasks:
            pending = list(self._bg_tasks)
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            self._bg_tasks.clear()
        if self._session and not self._session.closed:
            await self._session.close()

    async def _tinvest_post(self, method: str, payload: dict, token: str | None = None) -> dict:
        tok = (token if token is not None else self.current_tinvest_token()).strip()
        if not tok:
            raise RuntimeError('no_tinvest_token')
        sess = await self.session()
        url = TINVEST_REST_BASE + method
        headers = {
            'Authorization': f'Bearer {tok}',
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'x-app-name': 'invest-club-bot',
        }
        async with sess.post(url, json=payload, headers=headers, ssl=False) as resp:
            if resp.status == 401 or resp.status == 403:
                raise PermissionError(f'T-Invest HTTP {resp.status}')
            if resp.status >= 400:
                txt = (await resp.text())[:240]
                raise RuntimeError(f'T-Invest HTTP {resp.status}: {txt}')
            return await resp.json(content_type=None)

    async def verify_tinkoff_token(self, raw_token: str) -> dict:
        tok = (raw_token or '').strip()
        if not tok:
            return {'ok': False, 'error': 'Пустой токен'}
        try:
            res = await self._tinvest_post(
                'InstrumentsService/FindInstrument',
                {'query': 'SBER', 'instrumentKind': 'INSTRUMENT_TYPE_SHARE', 'apiTradeAvailableFlag': True},
                token=tok,
            )
            insts = res.get('instruments') or []
            sber = next((x for x in insts if x.get('ticker') == 'SBER' and x.get('classCode') == 'TQBR'), None) or (insts[0] if insts else None)
            price = 0.0
            if sber and sber.get('uid'):
                lp = await self._tinvest_post(
                    'MarketDataService/GetLastPrices',
                    {'instrumentId': [sber['uid']], 'lastPriceType': 'LAST_PRICE_UNSPECIFIED'},
                    token=tok,
                )
                lps = lp.get('lastPrices') or []
                if lps:
                    price = _q_to_float(lps[0].get('price'))
            return {'ok': True, 'sber_price': round(price, 2), 'found': len(insts)}
        except PermissionError:
            return {'ok': False, 'error': 'Токен отклонён T-Invest API (401). Проверьте, что скопировали действующий токен без пробелов.'}
        except Exception as exc:
            return {'ok': False, 'error': f'Ошибка связи с T-Invest API: {exc}'}

    async def _tinvest_catalog(self) -> dict:
        async def _load():
            shares_res, fut_res, ind_res = await asyncio.gather(
                self._tinvest_post('InstrumentsService/Shares', {'instrumentStatus': 'INSTRUMENT_STATUS_ALL'}),
                self._tinvest_post('InstrumentsService/Futures', {'instrumentStatus': 'INSTRUMENT_STATUS_BASE'}),
                self._tinvest_post('InstrumentsService/Indicatives', {}),
                return_exceptions=True,
            )
            if not isinstance(shares_res, dict) or not shares_res.get('instruments'):
                with_base = await self._tinvest_post('InstrumentsService/Shares', {'instrumentStatus': 'INSTRUMENT_STATUS_BASE'})
                if isinstance(with_base, dict):
                    shares_res = with_base
            shares: dict[str, dict] = {}
            allowed_share_boards = {'TQBR', 'TQPI', 'TQTF', 'SMAL'}
            board_prio = {'TQBR': 4, 'TQPI': 3, 'SMAL': 2, 'TQTF': 1}
            if isinstance(shares_res, dict):
                for s in shares_res.get('instruments') or []:
                    ticker = (s.get('ticker') or '').strip().upper()
                    cls_code = (s.get('classCode') or '').strip().upper()
                    uid = s.get('uid') or ''
                    cur_code = (s.get('currency') or '').lower()
                    if not ticker or not uid:
                        continue
                    if cls_code not in allowed_share_boards and cur_code != 'rub':
                        continue
                    if s.get('otcFlag') and cls_code not in allowed_share_boards:
                        continue
                    prev_entry = shares.get(ticker)
                    if prev_entry and board_prio.get(prev_entry['class_code'], 0) >= board_prio.get(cls_code, 0):
                        continue
                    shares[ticker] = {
                        'uid': uid,
                        'ticker': ticker,
                        'class_code': cls_code,
                        'name': s.get('name') or ticker,
                        'lot': max(1, int(s.get('lot') or 1)),
                        'decimals': _step_decimals(s.get('minPriceIncrement'), 2),
                        'currency': '₽' if cur_code in {'rub', ''} else (s.get('currency') or '₽'),
                        'dlong': _q_to_float(s.get('dlong')),
                        'dshort': _q_to_float(s.get('dshort')),
                        'short_enabled_flag': s.get('shortEnabledFlag'),
                    }

            futures: dict[str, dict] = {}
            if isinstance(fut_res, dict):
                for f in fut_res.get('instruments') or []:
                    ticker = (f.get('ticker') or '').strip().upper()
                    cls_code = (f.get('classCode') or '').strip().upper()
                    uid = f.get('uid') or ''
                    if not ticker or not uid or cls_code not in {'SPBFUT', 'RFUD'}:
                        continue
                    futures[ticker] = {
                        'uid': uid,
                        'ticker': ticker,
                        'class_code': cls_code,
                        'name': f'{ticker} · {f.get("name") or "Фьючерс МОЕХ"}',
                        'short': ticker,
                        'lot': max(1, int(f.get('lot') or 1)),
                        'decimals': _step_decimals(f.get('minPriceIncrement'), 2),
                        'basic_asset': f.get('basicAsset') or '',
                    }

            indices: dict[str, dict] = {}
            if isinstance(ind_res, dict):
                for ind in ind_res.get('instruments') or []:
                    ticker = (ind.get('ticker') or '').strip().upper()
                    uid = ind.get('uid') or ''
                    if ticker in MOEX_INDEX_SPECS and uid:
                        _, title, cur, dec = MOEX_INDEX_SPECS[ticker]
                        indices[ticker] = {
                            'uid': uid,
                            'ticker': ticker,
                            'name': ind.get('name') or title,
                            'currency': cur,
                            'decimals': dec,
                            'lot': 1,
                        }
            if not shares and not futures:
                raise RuntimeError('empty_tinvest_catalog')
            return {'shares': shares, 'futures': futures, 'indices': indices}

        return await self._cached('tinvest:catalog', 3600.0, _load, stale_ttl=86400.0, persist_db=True)

    async def _tinvest_prices_and_closes(self, key_prefix: str, uids: list[str]) -> tuple[dict[str, float], dict[str, float]]:
        if not uids:
            return {}, {}
        chunks = [uids[i:i + 250] for i in range(0, min(len(uids), 1000), 250)]

        async def _load_closes():
            out = {}
            close_batches = await asyncio.gather(
                *(
                    self._tinvest_post(
                        'MarketDataService/GetClosePrices',
                        {'instruments': [{'instrumentId': u} for u in ch]},
                    )
                    for ch in chunks
                ),
                return_exceptions=True,
            )
            for res in close_batches:
                if not isinstance(res, dict):
                    continue
                for row in res.get('closePrices') or []:
                    u = row.get('instrumentUid') or ''
                    p = _q_to_float(row.get('price')) or _q_to_float(row.get('eveningSessionPrice'))
                    if u and p > 0:
                        out[u] = p
            return out

        lp_tasks = [
            self._tinvest_post(
                'MarketDataService/GetLastPrices',
                {'instrumentId': ch, 'lastPriceType': 'LAST_PRICE_UNSPECIFIED'},
            )
            for ch in chunks
        ]
        cp_task = self._cached(f'tinvest:closes:{key_prefix}:{len(uids)}', 300.0, _load_closes)
        gathered = await asyncio.gather(*lp_tasks, cp_task, return_exceptions=True)
        lp_results, closes = gathered[:-1], gathered[-1]
        lasts: dict[str, float] = {}
        for lp_res in lp_results:
            if isinstance(lp_res, dict):
                for row in lp_res.get('lastPrices') or []:
                    u = row.get('instrumentUid') or ''
                    p = _q_to_float(row.get('price'))
                    if u and p > 0:
                        lasts[u] = p
        return lasts, (closes if isinstance(closes, dict) else {})

    async def _fetch_tinvest_shares_board(self) -> list[dict]:
        cat = await self._tinvest_catalog()
        shares = cat['shares']
        ordered = sorted(
            shares.values(),
            key=lambda x: (
                TOP_MOEX_RANK.get(x['ticker'], 0),
                1 if x['class_code'] == 'TQBR' else 0,
                -ord(x['ticker'][0]),
            ),
            reverse=True,
        )
        uids = [x['uid'] for x in ordered]
        lasts, closes = await self._tinvest_prices_and_closes('shares', uids)
        items = []
        for s in ordered:
            uid = s['uid']
            price = lasts.get(uid) or closes.get(uid) or 0.0
            if price <= 0:
                continue
            prev = closes.get(uid) or price
            chg = ((price - prev) / prev * 100.0) if prev > 0 else 0.0
            rank_turn = TOP_MOEX_RANK.get(s['ticker'], 0) * 1_000_000_000.0
            lev_meta = resolve_tinvest_leverage(
                f'MOEX:{s["ticker"]}', 'moex', s['ticker'],
                dlong=float(s.get('dlong') or 0),
                dshort=float(s.get('dshort') or 0),
                short_enabled_flag=s.get('short_enabled_flag'),
            )
            items.append({
                'symbol': f'MOEX:{s["ticker"]}',
                'ticker': s['ticker'],
                'class_code': s.get('class_code') or '',
                'list_level': None,
                'name': s['name'],
                'short': s['ticker'],
                'cat': 'moex',
                'cat_label': 'Акции МосБиржи · T-Invest Live',
                'currency': s['currency'],
                'decimals': s['decimals'],
                'lot': s.get('lot', 1),
                'price': round(price, max(2, s['decimals'])),
                'change_pct': round(chg, 2),
                'high': round(max(price, prev), max(2, s['decimals'])),
                'low': round(min(price, prev), max(2, s['decimals'])),
                'turnover': rank_turn,
                'data_source': 'tinvest',
                **lev_meta,
            })
        if not items:
            raise RuntimeError('no_tinvest_share_prices')
        # Merge any 2nd/3rd echelon MOEX ISS TQBR shares without blocking fast T-Invest response on cold MOEX ISS
        try:
            seen_tickers = {it['ticker'] for it in items}
            supp_hit = self._cache.get('board:moex_iss_supp')
            if supp_hit and isinstance(supp_hit[1], list):
                moex_all = supp_hit[1]
                if (time.monotonic() - supp_hit[0]) > 180.0:
                    self._spawn_bg(self._cached('board:moex_iss_supp', 180.0, self._fetch_moex_shares_board, stale_ttl=7200.0, persist_db=True))
            else:
                moex_all = []
                self._spawn_bg(self._cached('board:moex_iss_supp', 180.0, self._fetch_moex_shares_board, stale_ttl=7200.0, persist_db=True))
            iss_by_ticker = {str(m_it.get('ticker') or '').upper(): m_it for m_it in moex_all}
            for it in items:
                iss_meta = iss_by_ticker.get(str(it.get('ticker') or '').upper())
                if iss_meta is not None:
                    it['list_level'] = iss_meta.get('list_level')
            for m_it in moex_all:
                if m_it['ticker'] not in seen_tickers:
                    items.append(m_it)
        except Exception:
            pass
        items.sort(key=lambda x: (TOP_MOEX_RANK.get(x['ticker'], 0), x.get('data_source') == 'tinvest', abs(x['change_pct'])), reverse=True)
        return items

    async def _fetch_tinvest_forts_board(self) -> list[dict]:
        cat = await self._tinvest_catalog()
        futs = list(cat['futures'].values())
        # Pre-rank by asset importance + nearest expiration (NEVER reverse-alphabetical!)
        def _pre_key(f_row: dict):
            _, is_c, prio = _classify_forts_contract(
                f_row['ticker'], f_row.get('short', ''), f_row.get('name', ''), f_row.get('basic_asset', '')
            )
            return (prio, 1 if is_c else 0, -_forts_expiry_rank(f_row['ticker']))

        futs.sort(key=_pre_key, reverse=True)
        futs = futs[:900]
        uids = [x['uid'] for x in futs]
        lasts, closes = await self._tinvest_prices_and_closes('forts', uids)

        # Non-blocking MOEX ISS FORTS volume/commodity supplement (persisted in Neon)
        moex_meta_map: dict[str, dict] = {}
        try:
            supp_hit = self._cache.get('board:forts_iss_supp')
            if supp_hit and isinstance(supp_hit[1], list):
                moex_forts = supp_hit[1]
                if (time.monotonic() - supp_hit[0]) > 180.0:
                    self._spawn_bg(self._cached('board:forts_iss_supp', 180.0, self._fetch_moex_forts_board, stale_ttl=7200.0, persist_db=True))
            else:
                moex_forts = []
                self._spawn_bg(self._cached('board:forts_iss_supp', 180.0, self._fetch_moex_forts_board, stale_ttl=7200.0, persist_db=True))
            moex_meta_map = {m['ticker']: m for m in moex_forts}
        except Exception:
            moex_meta_map = {}

        items = []
        seen_tickers: set[str] = set()
        for f in futs:
            uid = f['uid']
            tk = f['ticker']
            m_sup = moex_meta_map.get(tk)
            price = lasts.get(uid) or closes.get(uid) or float((m_sup or {}).get('price') or 0.0)
            if price <= 0:
                continue
            prev = closes.get(uid) or price
            chg = ((price - prev) / prev * 100.0) if prev > 0 else float((m_sup or {}).get('change_pct') or 0.0)
            disp_name, is_comm, prio = _classify_forts_contract(
                tk,
                (m_sup or {}).get('short') or f.get('short', ''),
                f.get('name', ''),
                f.get('basic_asset', ''),
            )
            exp_pen = _forts_expiry_rank(tk)
            real_turn = float((m_sup or {}).get('turnover') or 0.0)
            synth_turn = max(1.0, float(prio * 10_000_000 - exp_pen * 150_000))
            seen_tickers.add(tk)
            items.append({
                'symbol': f'FORTS:{tk}',
                'ticker': tk,
                'name': disp_name,
                'short': (m_sup or {}).get('short') or tk,
                'cat': 'forts',
                'is_commodity': is_comm,
                'cat_label': 'Товарка FORTS · T-Invest Live' if is_comm else 'Фьючерсы FORTS · T-Invest Live',
                'currency': '₽' if tk.endswith('RUBF') or tk.startswith(('GL', 'S2', '92', '95', 'DL', 'W4')) else 'пт',
                'decimals': f['decimals'],
                'price': round(price, max(2, f['decimals'])),
                'change_pct': round(chg, 2),
                'high': round(max(price, prev, float((m_sup or {}).get('high') or price)), max(2, f['decimals'])),
                'low': round(min(price, prev, float((m_sup or {}).get('low') or price)), max(2, f['decimals'])),
                'turnover': real_turn if real_turn > 0 else synth_turn,
                '_sort_key': (1 if real_turn >= 50_000_000 else 0, real_turn if real_turn >= 50_000_000 else 0.0, prio, -exp_pen, real_turn),
                'data_source': 'tinvest',
            })

        # Append any active MOEX FORTS contracts (especially domestic commodities) not yet in T-Invest list
        for tk, m_it in moex_meta_map.items():
            if tk not in seen_tickers and float(m_it.get('price') or 0) > 0:
                cp = dict(m_it)
                _, is_c, prio = _classify_forts_contract(tk, cp.get('short', ''), cp.get('name', ''))
                exp_pen = _forts_expiry_rank(tk)
                rt = float(cp.get('turnover') or 0.0)
                cp['_sort_key'] = (1 if rt >= 50_000_000 else 0, rt if rt >= 50_000_000 else 0.0, prio, -exp_pen, rt)
                items.append(cp)

        if not items:
            raise RuntimeError('no_tinvest_forts_prices')
        items.sort(key=lambda x: x.get('_sort_key', (0, 0.0, 0, 0, 0.0)), reverse=True)
        for it in items:
            it.pop('_sort_key', None)
        return self._curate_forts_and_commodities(items)

    @staticmethod
    def _curate_forts_and_commodities(items: list[dict]) -> list[dict]:
        """
        Keep ONLY Russian Index Futures in cat='forts' (no clutter of 400 stock/FX futures!),
        and separate Russian FORTS commodities cleanly into cat='commodity' (front contracts).
        """
        index_items: list[dict] = []
        comm_items: list[dict] = []
        seen_idx_fam: dict[str, int] = {}
        seen_comm_fam: dict[str, int] = {}
        for raw_it in items:
            it = dict(raw_it)
            tk = str(it.get('ticker') or '').upper()
            if it.get('is_commodity'):
                fam = FORTS_PREFIX2_TO_ASSET.get(tk[:2], tk[:4]) if len(tk) == 4 else tk
                if seen_comm_fam.get(fam, 0) >= 2:
                    continue
                seen_comm_fam[fam] = seen_comm_fam.get(fam, 0) + 1
                it['cat'] = 'commodity'
                comm_items.append(it)
                continue
            idx_fam = _index_forts_family(tk, str(it.get('basic_asset') or ''))
            if not idx_fam:
                continue
            is_perp = tk.endswith('F') and len(tk) >= 5
            limit_per_fam = 1 if is_perp else 2
            if seen_idx_fam.get(idx_fam, 0) >= limit_per_fam:
                continue
            seen_idx_fam[idx_fam] = seen_idx_fam.get(idx_fam, 0) + 1
            it['cat'] = 'forts'
            it['cat_label'] = 'Индексные фьючерсы РФ'
            index_items.append(it)
        return index_items + comm_items

    async def _fetch_tinvest_indices(self) -> list[dict]:
        cat = await self._tinvest_catalog()
        inds = list(cat['indices'].values())
        if not inds:
            raise RuntimeError('no_tinvest_indices')
        uids = [x['uid'] for x in inds]
        lasts, closes = await self._tinvest_prices_and_closes('indices', uids)
        out = []
        for ind in inds:
            uid = ind['uid']
            price = lasts.get(uid) or closes.get(uid) or 0.0
            if price <= 0:
                continue
            prev = closes.get(uid) or price
            chg = ((price - prev) / prev * 100.0) if prev > 0 else 0.0
            out.append({
                'symbol': f'INDEX:{ind["ticker"]}',
                'ticker': ind['ticker'],
                'name': ind['name'],
                'short': ind['ticker'],
                'cat': 'index',
                'cat_label': 'Индексы РФ · T-Invest Live',
                'currency': ind['currency'],
                'decimals': ind['decimals'],
                'price': round(price, ind['decimals']),
                'change_pct': round(chg, 2),
                'high': round(max(price, prev), ind['decimals']),
                'low': round(min(price, prev), ind['decimals']),
                'turnover': 0.0,
                'data_source': 'tinvest',
            })
        if not out:
            raise RuntimeError('empty_tinvest_indices')
        return out

    def _queue_dirty_cvd_bar(self, sym_key: str, bsec: int, b_ts: int, bv: float, sv: float, dh: float, dl: float):
        tot = bv + sv
        if tot <= 0 or not sym_key or ':' not in sym_key:
            return
        k = (sym_key, int(bsec), int(b_ts))
        prev_tot = self._persisted_cvd_totals.get(k, 0.0)
        if tot > prev_tot * 1.001 or k not in self._persisted_cvd_totals:
            self._dirty_cvd_bars[k] = (float(bv), float(sv), float(dh), float(dl))

    def _apply_trade_buckets_to_candles(
        self, sym_key: str, tape: list[tuple], candles: list[dict], bucket_sec: int
    ) -> int:
        if len(self._real_trade_bars) > 360:
            for old_k in list(self._real_trade_bars.keys())[:120]:
                self._real_trade_bars.pop(old_k, None)
                self._whale_bars.pop(old_k, None)
        if len(self._dirty_cvd_bars) > 4000:
            for old_dk in list(self._dirty_cvd_bars.keys())[:1500]:
                self._dirty_cvd_bars.pop(old_dk, None)
        store = self._real_trade_bars.setdefault((sym_key, bucket_sec), {})
        w_store = self._whale_bars.setdefault((sym_key, bucket_sec), {})
        is_ru = sym_key.startswith(('MOEX:', 'FORTS:'))
        whale_min_val = 3_000_000.0 if is_ru else 50_000.0

        if tape:
            target_secs = {bucket_sec}
            if sym_key.startswith(('MOEX:', 'FORTS:', 'CRYPTO:', 'CRYPTO_FUT:', 'OKX:')):
                target_secs.update({900, 3600})
            for t_sec in target_secs:
                t_store = self._real_trade_bars.setdefault((sym_key, t_sec), {})
                tw_store = self._whale_bars.setdefault((sym_key, t_sec), {})
                buckets: dict[int, list[float]] = {}
                w_buckets: dict[int, list[dict]] = {}
                for item in tape:
                    ts, side, qty = item[0], item[1], item[2]
                    price = float(item[3]) if len(item) > 3 else 0.0
                    val = float(item[4]) if len(item) > 4 else (price * qty)
                    b = (ts // t_sec) * t_sec
                    st = buckets.get(b)
                    if st is None:
                        # [bv, sv, cum_delta, dh, dl, whale_bv, whale_sv]
                        st = [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
                        buckets[b] = st
                    is_whale_print = (price > 0 and val >= whale_min_val) or (val >= whale_min_val * 0.45)
                    if side == 'B':
                        st[0] += qty
                        st[2] += qty
                        if is_whale_print:
                            st[5] += qty
                    else:
                        st[1] += qty
                        st[2] -= qty
                        if is_whale_print:
                            st[6] += qty
                    if st[2] > st[3]:
                        st[3] = st[2]
                    if st[2] < st[4]:
                        st[4] = st[2]
                    if price > 0 and val >= whale_min_val:
                        wb = w_buckets.setdefault(b, [])
                        wb.append({'p': round(price, 6), 'v': round(val, 0), 'q': round(qty, 4), 's': side})
                for b_ts, st in buckets.items():
                    prev = t_store.get(b_ts)
                    if prev is None or (st[0] + st[1]) >= (prev[0] + prev[1]) * 0.9:
                        t_store[b_ts] = st
                        self._queue_dirty_cvd_bar(sym_key, t_sec, b_ts, st[0], st[1], st[3], st[4])
                for b_ts, w_list in w_buckets.items():
                    w_list.sort(key=lambda x: x['v'], reverse=True)
                    tw_store[b_ts] = w_list[:3]
                if len(t_store) > 2500:
                    for k in sorted(t_store.keys())[:-2000]:
                        t_store.pop(k, None)
                if len(tw_store) > 1200:
                    for k in sorted(tw_store.keys())[:-900]:
                        tw_store.pop(k, None)

        matched = 0
        for c in candles:
            st = store.get(c['t'])
            if st and (st[0] + st[1]) > 0:
                tot_q = st[0] + st[1]
                scale = (c['v'] / tot_q) if c['v'] > 0 else 1.0
                bv_s = round(st[0] * scale, 6)
                sv_s = round(st[1] * scale, 6)
                wbv_s = round((st[5] if len(st) > 5 else 0.0) * scale, 6)
                wsv_s = round((st[6] if len(st) > 6 else 0.0) * scale, 6)
                c['bv'] = bv_s
                c['sv'] = sv_s
                c['wbv'] = wbv_s
                c['wsv'] = wsv_s
                c['rbv'] = round(max(0.0, bv_s - wbv_s), 6)
                c['rsv'] = round(max(0.0, sv_s - wsv_s), 6)
                c['dh'] = round(st[3] * scale, 6)
                c['dl'] = round(st[4] * scale, 6)
                c['real_cvd'] = True
                matched += 1
            wh = w_store.get(c['t'])
            if wh:
                c['whales'] = wh
        return matched

    async def _overlay_tinvest_last_trades(
        self, sym_key: str, uid: str, lot: int, candles: list[dict], bucket_sec: int
    ) -> list[dict]:
        if bucket_sec > 86400:
            return candles
        try:
            def _parse_tr_rows(rows: list[dict], min_ts: int | None = None, max_ts: int | None = None) -> list[tuple]:
                out_p = []
                for tr in rows or []:
                    d_str = tr.get('direction') or ''
                    if d_str == 'TRADE_DIRECTION_BUY':
                        side = 'B'
                    elif d_str == 'TRADE_DIRECTION_SELL':
                        side = 'S'
                    else:
                        continue
                    qty = float(tr.get('quantity') or 0) * max(1, lot)
                    if qty <= 0 or not tr.get('time'):
                        continue
                    ts = _parse_iso_utc(tr['time'])
                    if min_ts is not None and ts < min_ts:
                        continue
                    if max_ts is not None and ts >= max_ts:
                        continue
                    pr = _q_to_float(tr.get('price'))
                    out_p.append((ts, side, qty, pr, pr * qty))
                return out_p

            async def _load_live_hour():
                now_ts = int(time.time())
                res = await self._tinvest_post(
                    'MarketDataService/GetLastTrades',
                    {'instrumentId': uid, 'from': _iso_utc(now_ts - 3600), 'to': _iso_utc(now_ts + 5)},
                )
                return _parse_tr_rows(res.get('trades') or [])

            now_ts = int(time.time())
            cur_hour = (now_ts // 3600) * 3600
            prev_hours = [cur_hour - 3600 * k for k in range(1, 5)]

            async def _load_done_hour(h_start: int):
                res = await self._tinvest_post(
                    'MarketDataService/GetLastTrades',
                    {'instrumentId': uid, 'from': _iso_utc(h_start), 'to': _iso_utc(h_start + 3600)},
                )
                return _parse_tr_rows(res.get('trades') or [], min_ts=h_start, max_ts=h_start + 3600)

            tasks = [self._cached(f'tinvest:tape:live:{uid}', 4.0, _load_live_hour)]
            for hs in prev_hours:
                tasks.append(self._cached(f'tinvest:tape:h:{uid}:{hs}', 3600.0, lambda h=hs: _load_done_hour(h)))
            results = await asyncio.gather(*tasks, return_exceptions=True)

            live_tape = results[0] if isinstance(results[0], list) else []
            live_min_ts = min((x[0] for x in live_tape), default=now_ts + 10)
            combined: list[tuple[int, str, float]] = []
            for hist in results[1:]:
                if isinstance(hist, list):
                    for item in hist:
                        if item[0] < live_min_ts:
                            combined.append(item)
            combined.extend(live_tape)
            combined.sort(key=lambda x: x[0])
            self._apply_trade_buckets_to_candles(sym_key, combined, candles, bucket_sec)
        except Exception:
            pass
        return candles

    async def _candles_tinvest(
        self, prefix: str, code: str, tf: str, before_ts: int | None = None, *, lite: bool = False, tail: bool = False
    ) -> list[dict]:
        cat = await self._tinvest_catalog()
        info = None
        if prefix == 'MOEX':
            info = cat['shares'].get(code)
        elif prefix == 'FORTS':
            info = cat['futures'].get(code)
        elif prefix == 'INDEX':
            info = cat['indices'].get(code)
        if not info:
            found = await self._tinvest_post('InstrumentsService/FindInstrument', {'query': code})
            for item in found.get('instruments') or []:
                if (item.get('ticker') or '').upper() == code and item.get('uid'):
                    info = {'uid': item['uid'], 'lot': max(1, int(item.get('lot') or 1))}
                    break
        if not info or not info.get('uid'):
            raise RuntimeError(f'tinvest_uid_not_found:{prefix}:{code}')

        uid = info['uid']
        lot = max(1, int(info.get('lot') or 1))
        interval_enum, windows = TINVEST_CANDLE_PLAN.get(tf, TINVEST_CANDLE_PLAN['1H'])
        if tail:
            # Live poll needs only the newest bars: a short window ending now (older bars come from cache).
            tail_span = max(2 * 86400, 30 * TF_SECONDS.get(tf, 3600))
            windows = [(min(tail_span, windows[-1][0]), 0)]
        ref_ts = (int(before_ts) - 1) if before_ts else int(time.time())
        sym_key = f'{prefix}:{code}'
        bucket_sec = TF_SECONDS.get(tf, 3600)
        want_tape = (not lite) and (not before_ts) and (prefix in {'MOEX', 'FORTS'}) and (bucket_sec <= 86400)

        async def _fetch_window(start_ago: int, end_ago: int, src_type: str):
            body = {
                'instrumentId': uid,
                'from': _iso_utc(ref_ts - start_ago),
                'to': _iso_utc(ref_ts - end_ago + (5 if (end_ago == 0 and not before_ts) else 0)),
                'interval': interval_enum,
                'candleSourceType': src_type,
            }
            res = await self._tinvest_post('MarketDataService/GetCandles', body)
            out_w = []
            for row in res.get('candles') or []:
                o = _q_to_float(row.get('open'))
                h = _q_to_float(row.get('high'))
                l = _q_to_float(row.get('low'))
                c = _q_to_float(row.get('close'))
                if o <= 0 or c <= 0 or not row.get('time'):
                    continue
                ts = _parse_iso_utc(row['time'])
                if before_ts and ts >= before_ts:
                    continue
                vol = float(row.get('volume') or 0) * lot
                out_w.append({
                    't': ts,
                    'o': o,
                    'h': h,
                    'l': l,
                    'c': c,
                    'v': vol,
                    'bv': 0.0,
                    'sv': 0.0,
                    'dh': 0.0,
                    'dl': 0.0,
                    'real_cvd': False,
                })
            return out_w

        # Fetch candle windows AND T-Invest trade tape in parallel (1 single network waterfall!)
        win_coros = [_fetch_window(s_ago, e_ago, 'CANDLE_SOURCE_INCLUDE_WEEKEND') for s_ago, e_ago in windows]
        if want_tape:
            dummy_holder: list[dict] = []
            gathered = await asyncio.gather(
                *win_coros,
                self._overlay_tinvest_last_trades(sym_key, uid, lot, dummy_holder, bucket_sec),
                return_exceptions=True,
            )
            batches = gathered[:-1]
        else:
            batches = await asyncio.gather(*win_coros, return_exceptions=True)

        by_ts: dict[int, dict] = {}
        for b in batches:
            if isinstance(b, list):
                for c in b:
                    by_ts[c['t']] = c
        if not by_ts:
            batches = await asyncio.gather(
                *(_fetch_window(s_ago, e_ago, 'CANDLE_SOURCE_UNSPECIFIED') for s_ago, e_ago in windows),
                return_exceptions=True,
            )
            for b in batches:
                if isinstance(b, list):
                    for c in b:
                        by_ts[c['t']] = c
        if not by_ts and not before_ts:
            raise RuntimeError(f'tinvest_empty_candles:{prefix}:{code}')

        out = [by_ts[k] for k in sorted(by_ts.keys())][-1200:]
        if want_tape:
            matched_ti = self._apply_trade_buckets_to_candles(sym_key, [], out, bucket_sec)
            if matched_ti == 0:
                moex_engine = 'stock' if prefix == 'MOEX' else 'futures'
                moex_market = 'shares' if prefix == 'MOEX' else 'forts'
                moex_board = 'TQBR' if prefix == 'MOEX' else 'RFUD'
                await self._overlay_moex_trade_tape(moex_engine, moex_market, moex_board, code, out, bucket_sec, sym_key=sym_key)
        elif before_ts and not lite and prefix in {'MOEX', 'FORTS'}:
            self._apply_trade_buckets_to_candles(sym_key, [], out, bucket_sec)
        return out

    async def _refresh_cache_entry(
        self, key: str, loader, *, hit=None, persist_db: bool = False, db_slice: int = 0
    ):
        fut = self._inflight.get(key)
        if fut is not None:
            return await asyncio.shield(fut)
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self._inflight[key] = fut
        now_m = time.monotonic()
        try:
            val = await loader()
            if len(self._cache) > 360:
                cutoff = now_m - 1800
                for k in [k for k, (ts, _) in self._cache.items() if ts < cutoff]:
                    self._cache.pop(k, None)
                if len(self._cache) > 360:
                    by_age = sorted(self._cache.items(), key=lambda kv: kv[1][0])
                    for k, _ in by_age[:len(self._cache) - 260]:
                        self._cache.pop(k, None)
            ts_done = time.monotonic()
            self._cache[key] = (ts_done, val)
            if persist_db:
                last_p = self._last_db_persist_at.get(key, 0.0)
                if (ts_done - last_p) >= 180.0 or last_p == 0.0:
                    db_st = self._db_store()
                    if db_st is not None and hasattr(db_st, 'save_market_cache') and val:
                        if len(self._last_db_persist_at) > 512:
                            self._last_db_persist_at.clear()
                        self._last_db_persist_at[key] = ts_done
                        to_save = val[-db_slice:] if (db_slice > 0 and isinstance(val, list)) else val
                        self._spawn_bg(asyncio.to_thread(db_st.save_market_cache, key, to_save))
            fut.set_result(val)
            return val
        except Exception as exc:
            if hit:
                fut.set_result(hit[1])
                return hit[1]
            fut.set_exception(exc)
            fut.exception()
            raise
        except BaseException:
            if not fut.done():
                fut.cancel()
            raise
        finally:
            self._inflight.pop(key, None)

    async def _cached(
        self, key: str, ttl: float, loader, *, stale_ttl: float = 0.0, persist_db: bool = False, db_slice: int = 0
    ):
        if persist_db and not self._db_hydrated:
            await self.hydrate_from_db()
        now_m = time.monotonic()
        hit = self._cache.get(key)
        if hit and (now_m - hit[0]) < ttl:
            return hit[1]
        # Stale-While-Revalidate: serve cached Neon/RAM snapshot immediately (0 ms!) and refresh in background
        if hit and stale_ttl > ttl and (now_m - hit[0]) < stale_ttl:
            if key not in self._inflight:
                async def _bg_swr():
                    with suppress(Exception):
                        await self._refresh_cache_entry(key, loader, hit=hit, persist_db=persist_db, db_slice=db_slice)
                self._spawn_bg(_bg_swr())
            return hit[1]
        return await self._refresh_cache_entry(key, loader, hit=hit, persist_db=persist_db, db_slice=db_slice)

    async def _fetch_moex_shares_board(self) -> list[dict]:
        sess = await self.session()
        url = (
            'https://iss.moex.com/iss/engines/stock/markets/shares/boards/TQBR/securities.json'
            '?iss.meta=off&iss.only=securities,marketdata'
        )
        async with sess.get(url, ssl=False) as resp:
            resp.raise_for_status()
            data = await resp.json()
        sc = data['securities']['columns']
        mc = data['marketdata']['columns']
        i_sec = sc.index('SECID')
        i_short = sc.index('SHORTNAME')
        i_name = sc.index('SECNAME')
        i_prev = sc.index('PREVPRICE')
        i_dec = sc.index('DECIMALS')
        i_list_level = sc.index('LISTLEVEL') if 'LISTLEVEL' in sc else -1

        m_sec = mc.index('SECID')
        m_last = mc.index('LAST')
        m_lclose = mc.index('LCLOSEPRICE')
        m_chg = mc.index('LASTTOPREVPRICE')
        m_val = mc.index('VALTODAY')
        m_high = mc.index('HIGH')
        m_low = mc.index('LOW')

        md_map = {row[m_sec]: row for row in data['marketdata']['data']}
        items = []
        for row in data['securities']['data']:
            secid = row[i_sec]
            md = md_map.get(secid)
            prev_p = row[i_prev]
            last_p = (md[m_last] if md else None) or (md[m_lclose] if md else None) or prev_p or 0
            chg = (md[m_chg] if md and md[m_chg] is not None else 0.0)
            val = (md[m_val] if md and md[m_val] is not None else 0)
            if not last_p:
                continue
            try:
                list_level = int(row[i_list_level]) if i_list_level >= 0 and row[i_list_level] is not None else None
            except (TypeError, ValueError):
                list_level = None
            items.append({
                'symbol': f'MOEX:{secid}',
                'ticker': secid,
                'list_level': list_level,
                'name': row[i_name] or row[i_short] or secid,
                'short': row[i_short] or secid,
                'cat': 'moex',
                'cat_label': 'Акции МосБиржи',
                'currency': '₽',
                'decimals': int(row[i_dec] if row[i_dec] is not None else 2),
                'price': float(last_p),
                'change_pct': round(float(chg), 2),
                'high': float(md[m_high]) if md and md[m_high] else float(last_p),
                'low': float(md[m_low]) if md and md[m_low] else float(last_p),
                'turnover': float(val),
                'data_source': 'moex_iss',
            })
        items.sort(key=lambda x: (x['turnover'], x['ticker'] in {'SBER', 'T', 'LKOH', 'GAZP', 'YDEX', 'ROSN'}), reverse=True)
        return items

    async def _fetch_moex_forts_board(self) -> list[dict]:
        sess = await self.session()
        url = (
            'https://iss.moex.com/iss/engines/futures/markets/forts/boards/RFUD/securities.json'
            '?iss.meta=off&iss.only=securities,marketdata'
        )
        async with sess.get(url, ssl=False) as resp:
            resp.raise_for_status()
            data = await resp.json()
        sc = data['securities']['columns']
        mc = data['marketdata']['columns']
        i_sec = sc.index('SECID')
        i_short = sc.index('SHORTNAME')
        i_name = sc.index('SECNAME')
        i_prev = sc.index('PREVSETTLEPRICE')
        i_dec = sc.index('DECIMALS')
        i_oi = sc.index('PREVOPENPOSITION')
        i_ac = sc.index('ASSETCODE') if 'ASSETCODE' in sc else -1

        m_sec = mc.index('SECID')
        m_last = mc.index('LAST')
        m_settle = mc.index('SETTLEPRICE')
        m_chg = mc.index('LASTTOPREVPRICE')
        m_schg = mc.index('SETTLETOPREVSETTLEPRC')
        m_val = mc.index('VALTODAY')
        m_high = mc.index('HIGH')
        m_low = mc.index('LOW')

        md_map = {row[m_sec]: row for row in data['marketdata']['data']}
        items = []
        for row in data['securities']['data']:
            secid = row[i_sec]
            md = md_map.get(secid)
            last_p = (md[m_last] if md else None) or (md[m_settle] if md else None) or row[i_prev] or 0
            if not last_p:
                continue
            chg = (md[m_chg] if md and md[m_chg] is not None else (md[m_schg] if md and md[m_schg] is not None else 0.0))
            val = float((md[m_val] if md and md[m_val] else 0) or 0)
            oi_fb = float((row[i_oi] or 0) * 100)
            ac_code = str(row[i_ac] or '') if i_ac >= 0 else ''
            sh_str = str(row[i_short] or secid)
            nm_str = str(row[i_name] or 'Фьючерс МОЕХ')
            disp_name, is_comm, prio = _classify_forts_contract(secid, sh_str, nm_str, ac_code)
            exp_pen = _forts_expiry_rank(secid)
            items.append({
                'symbol': f'FORTS:{secid}',
                'ticker': secid,
                'name': disp_name,
                'short': sh_str,
                'cat': 'forts',
                'is_commodity': is_comm,
                'basic_asset': ac_code,
                'cat_label': 'Товарка FORTS' if is_comm else 'Фьючерсы FORTS',
                'currency': '₽' if secid.endswith('RUBF') or ac_code in {'GL', 'SL', 'AI92', 'AI95', 'DTL', 'WHEAT'} else 'пт',
                'decimals': int(row[i_dec] if row[i_dec] is not None else 2),
                'price': float(last_p),
                'change_pct': round(float(chg), 2),
                'high': float(md[m_high]) if md and md[m_high] else float(last_p),
                'low': float(md[m_low]) if md and md[m_low] else float(last_p),
                'turnover': val if val > 0 else oi_fb,
                '_sort_key': (1 if val >= 50_000_000 else 0, val if val >= 50_000_000 else 0.0, prio, -exp_pen, val or oi_fb),
                'data_source': 'moex_iss',
            })
        items.sort(key=lambda x: x.get('_sort_key', (0, 0.0, 0, 0, 0.0)), reverse=True)
        for it in items:
            it.pop('_sort_key', None)
        return self._curate_forts_and_commodities(items)

    async def _fetch_moex_indices(self) -> list[dict]:
        sess = await self.session()

        async def _one_idx(secid: str, board: str, title: str, cur: str, dec: int):
            # Prefer all-session IMOEX2 when querying IMOEX so morning/evening/weekend sessions are live & gapless
            query_sec = 'IMOEX2' if secid == 'IMOEX' else secid
            url = (
                f'https://iss.moex.com/iss/engines/stock/markets/index/boards/{board}/securities/{query_sec}.json'
                '?iss.meta=off&iss.only=marketdata'
            )
            try:
                async with sess.get(url, ssl=False) as resp:
                    if resp.status != 200 and query_sec != secid:
                        url_fb = (
                            f'https://iss.moex.com/iss/engines/stock/markets/index/boards/{board}/securities/{secid}.json'
                            '?iss.meta=off&iss.only=marketdata'
                        )
                        resp = await sess.get(url_fb, ssl=False)
                    if resp.status != 200:
                        return None
                    d = await resp.json()
                mc = d['marketdata']['columns']
                rows = d['marketdata']['data']
                if not rows:
                    return None
                r = rows[0]
                def _col(name):
                    return r[mc.index(name)] if name in mc else None
                val = _col('CURRENTVALUE') or _col('LASTVALUE') or _col('OFFICIAL_CLOSE') or _col('PREV_DAY_CLOSE') or 0
                chg = _col('LASTCHANGEPRC') or _col('PREV_DAY_CLOSE_CHANGEPRC') or 0.0
                if not val:
                    return None
                return {
                    'symbol': f'INDEX:{secid}',
                    'ticker': secid,
                    'name': title,
                    'short': secid,
                    'cat': 'index',
                    'cat_label': 'Индексы РФ',
                    'currency': cur,
                    'decimals': dec,
                    'price': float(val),
                    'change_pct': round(float(chg), 2),
                    'high': float(_col('HIGH') or val),
                    'low': float(_col('LOW') or val),
                    'turnover': float(_col('VALTODAY') or 0),
                    'data_source': 'moex_iss',
                }
            except Exception:
                return None

        res = await asyncio.gather(
            *(_one_idx(secid, b, t, c, d) for secid, (b, t, c, d) in MOEX_INDEX_SPECS.items()),
            return_exceptions=True,
        )
        return [x for x in res if isinstance(x, dict)]

    async def _fetch_crypto_spot_board(self) -> list[dict]:
        sess = await self.session()
        name_map = dict(POPULAR_CRYPTO_SPOT)
        try:
            async with sess.get('https://data-api.binance.vision/api/v3/ticker/24hr') as resp:
                resp.raise_for_status()
                tickers = await resp.json()
            by_sym = {t['symbol']: t for t in tickers if isinstance(t, dict) and t.get('symbol', '').endswith('USDT')}
        except Exception:
            by_sym = {}

        items = []
        seen = set()
        for sym, label in POPULAR_CRYPTO_SPOT:
            t = by_sym.get(sym, {})
            price = float(t.get('lastPrice') or 0)
            chg = float(t.get('priceChangePercent') or 0)
            vol = float(t.get('quoteVolume') or 0)
            dec = 2 if price >= 10 else (4 if price >= 0.1 else (6 if price >= 0.001 else 8))
            items.append({
                'symbol': f'CRYPTO:{sym}',
                'ticker': sym,
                'name': label,
                'short': sym.replace('USDT', '/USDT'),
                'cat': 'crypto',
                'cat_label': 'Крипта Спот',
                'currency': '$',
                'decimals': dec,
                'price': price,
                'change_pct': round(chg, 2),
                'high': float(t.get('highPrice') or price),
                'low': float(t.get('lowPrice') or price),
                'turnover': vol,
                'data_source': 'binance',
            })
            seen.add(sym)

        extras = []
        for sym, t in by_sym.items():
            if sym in seen or sym.endswith(('UPUSDT', 'DOWNUSDT', 'BEARUSDT', 'BULLUSDT')):
                continue
            try:
                price = float(t.get('lastPrice') or 0)
                vol = float(t.get('quoteVolume') or 0)
                if price <= 0 or vol < 2_000_000:
                    continue
                dec = 2 if price >= 10 else (4 if price >= 0.1 else (6 if price >= 0.001 else 8))
                extras.append({
                    'symbol': f'CRYPTO:{sym}',
                    'ticker': sym,
                    'name': name_map.get(sym, f'{sym[:-4]} / Tether USDT'),
                    'short': f'{sym[:-4]}/USDT',
                    'cat': 'crypto',
                    'cat_label': 'Крипта Спот',
                    'currency': '$',
                    'decimals': dec,
                    'price': price,
                    'change_pct': round(float(t.get('priceChangePercent') or 0), 2),
                    'high': float(t.get('highPrice') or price),
                    'low': float(t.get('lowPrice') or price),
                    'turnover': vol,
                    'data_source': 'binance',
                })
            except Exception:
                continue
        extras.sort(key=lambda x: x['turnover'], reverse=True)
        return items + extras[:100]

    async def _fetch_crypto_fut_board(self) -> list[dict]:
        sess = await self.session()
        okx_map = {}
        try:
            async with sess.get('https://www.okx.com/api/v5/market/tickers?instType=SWAP') as resp:
                if resp.status == 200:
                    payload = await resp.json()
                    for row in payload.get('data') or []:
                        okx_map[row.get('instId', '')] = row
        except Exception:
            pass
        items = []
        for ticker, inst_id, label in POPULAR_CRYPTO_FUT:
            r = okx_map.get(inst_id, {})
            last_p = float(r.get('last') or 0)
            open_24 = float(r.get('open24h') or last_p or 1)
            chg = ((last_p - open_24) / open_24 * 100.0) if (last_p and open_24) else 0.0
            dec = 2 if last_p >= 10 else (4 if last_p >= 0.1 else (6 if last_p >= 0.001 else 8))
            items.append({
                'symbol': f'CRYPTO_FUT:{ticker}',
                'ticker': ticker,
                'name': label,
                'short': ticker,
                'cat': 'crypto_fut',
                'cat_label': 'Крипта Фьючерсы',
                'currency': '$',
                'decimals': dec,
                'price': last_p,
                'change_pct': round(chg, 2),
                'high': float(r.get('high24h') or last_p),
                'low': float(r.get('low24h') or last_p),
                'turnover': float(r.get('volCcy24h') or 0),
                'data_source': 'okx',
            })
        return items

    async def _fetch_nasdaq_board(self) -> list[dict]:
        """Fetch live global quotes for 🌎 NASDAQ, US Indices, Gold (XAUUSD) & Silver (XAGUSD) with exact 1D % change."""
        sess = await self.session()
        headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'}
        sem = asyncio.Semaphore(8)

        async def _one_y(spec: tuple):
            code, y_sym, title, cur, dec, is_idx, l_lev, s_lev = spec
            async with sem:
                for host in ('query1.finance.yahoo.com', 'query2.finance.yahoo.com'):
                    url = f'https://{host}/v8/finance/chart/{quote(y_sym)}?interval=1d&range=5d'
                    try:
                        async with sess.get(url, headers=headers, ssl=False) as resp:
                            if resp.status != 200:
                                continue
                            raw = await resp.json(content_type=None)
                        res = (raw.get('chart') or {}).get('result') or []
                        if not res:
                            continue
                        r0 = res[0]
                        meta = r0.get('meta') or {}
                        q0 = ((r0.get('indicators') or {}).get('quote') or [{}])[0]
                        closes = [float(x) for x in (q0.get('close') or []) if x is not None and float(x) > 0]
                        highs = [float(x) for x in (q0.get('high') or []) if x is not None and float(x) > 0]
                        lows = [float(x) for x in (q0.get('low') or []) if x is not None and float(x) > 0]
                        vols = [float(x) for x in (q0.get('volume') or []) if x is not None and float(x) >= 0]
                        price = float(meta.get('regularMarketPrice') or (closes[-1] if closes else 0) or 0)
                        if price <= 0:
                            continue
                        prev = closes[-2] if len(closes) >= 2 else float(meta.get('previousClose') or meta.get('chartPreviousClose') or price)
                        chg = ((price - prev) / prev * 100.0) if prev > 0 else 0.0
                        hi_d = highs[-1] if highs else price
                        lo_d = lows[-1] if lows else price
                        vol_d = (vols[-1] * price) if vols else 0.0
                        lev_meta = resolve_tinvest_leverage(f'NASDAQ:{code}', 'nasdaq', code)
                        return {
                            'symbol': f'NASDAQ:{code}',
                            'ticker': code,
                            'name': title,
                            'short': code,
                            'cat': 'nasdaq',
                            'is_gapless_index': bool(is_idx),
                            'cat_label': 'NASDAQ & Металлы Live',
                            'currency': cur,
                            'decimals': dec,
                            'price': round(price, dec),
                            'change_pct': round(chg, 2),
                            'high': round(max(price, hi_d), dec),
                            'low': round(min(price, lo_d), dec),
                            'turnover': vol_d,
                            'data_source': 'yahoo_live',
                            **lev_meta,
                        }
                    except Exception:
                        continue
                # Fallback for XAUUSD from Binance PAXGUSDT if Yahoo unreachable
                if code == 'XAUUSD':
                    with suppress(Exception):
                        async with sess.get('https://data-api.binance.vision/api/v3/ticker/24hr?symbol=PAXGUSDT') as r_b:
                            if r_b.status == 200:
                                tb = await r_b.json()
                                pr = float(tb.get('lastPrice') or 0)
                                if pr > 0:
                                    lev_meta = resolve_tinvest_leverage('NASDAQ:XAUUSD', 'nasdaq', 'XAUUSD')
                                    return {
                                        'symbol': 'NASDAQ:XAUUSD',
                                        'ticker': 'XAUUSD',
                                        'name': title,
                                        'short': 'XAUUSD',
                                        'cat': 'nasdaq',
                                        'cat_label': 'NASDAQ & Металлы Live',
                                        'currency': '$',
                                        'decimals': 2,
                                        'price': round(pr, 2),
                                        'change_pct': round(float(tb.get('priceChangePercent') or 0), 2),
                                        'high': round(float(tb.get('highPrice') or pr), 2),
                                        'low': round(float(tb.get('lowPrice') or pr), 2),
                                        'turnover': float(tb.get('quoteVolume') or 0),
                                        'data_source': 'binance_paxg',
                                        **lev_meta,
                                    }
                return None

        rows = await asyncio.gather(*(_one_y(sp) for sp in POPULAR_NASDAQ_GLOBAL), return_exceptions=True)
        return [r for r in rows if isinstance(r, dict)]

    async def _moex_shares_auto(self) -> list[dict]:
        if self.current_tinvest_token():
            try:
                return await self._fetch_tinvest_shares_board()
            except Exception as exc:
                LOG.warning('T-Invest shares fallback to MOEX ISS: %s', exc)
        return await self._fetch_moex_shares_board()

    async def _moex_forts_auto(self) -> list[dict]:
        if self.current_tinvest_token():
            try:
                return await self._fetch_tinvest_forts_board()
            except Exception as exc:
                LOG.warning('T-Invest forts fallback to MOEX ISS: %s', exc)
        return await self._fetch_moex_forts_board()

    async def _moex_indices_auto(self) -> list[dict]:
        if self.current_tinvest_token():
            try:
                return await self._fetch_tinvest_indices()
            except Exception as exc:
                LOG.warning('T-Invest indices fallback to MOEX ISS: %s', exc)
        return await self._fetch_moex_indices()

    async def all_instruments(self, *, allow_stale: bool = True) -> list[dict]:
        has_ti = bool(self.current_tinvest_token())
        src_tag = 'ti' if has_ti else 'iss'
        moex_ttl = 6.0 if has_ti else 14.0
        st_ttl = 3600.0 if allow_stale else 0.0
        results = await asyncio.gather(
            self._cached(f'board:moex:{src_tag}', moex_ttl, self._moex_shares_auto, stale_ttl=st_ttl, persist_db=True),
            self._cached(f'board:forts:v3:{src_tag}', moex_ttl, self._moex_forts_auto, stale_ttl=st_ttl, persist_db=True),
            self._cached(f'board:index:{src_tag}', moex_ttl, self._moex_indices_auto, stale_ttl=st_ttl, persist_db=True),
            self._cached('board:nasdaq:v1', 14.0, self._fetch_nasdaq_board, stale_ttl=st_ttl, persist_db=True),
            self._cached('board:crypto', 10.0, self._fetch_crypto_spot_board, stale_ttl=st_ttl, persist_db=True),
            self._cached('board:crypto_fut', 10.0, self._fetch_crypto_fut_board, stale_ttl=st_ttl, persist_db=True),
            return_exceptions=True,
        )
        merged: list[dict] = []
        for batch in results:
            if isinstance(batch, list):
                merged.extend(batch)

        # Stamp T-Invest Leverage + Relative Strength (RS vs IMOEX / NDX / BTC) with zero extra network calls
        by_sym = {it['symbol']: it for it in merged}
        imoex_chg = float(
            (by_sym.get('INDEX:IMOEX') or by_sym.get('FORTS:IMOEXF') or {}).get('change_pct') or 0.0
        )
        ndx_chg = float((by_sym.get('NASDAQ:NDX') or by_sym.get('NASDAQ:SPX') or {}).get('change_pct') or 0.0)
        btc_chg = float((by_sym.get('CRYPTO:BTCUSDT') or {}).get('change_pct') or 0.0)
        for it in merged:
            cat = it.get('cat') or ''
            if 'max_long_lev' not in it:
                it.update(resolve_tinvest_leverage(it.get('symbol', ''), cat, it.get('ticker', '')))
            if cat in {'crypto', 'crypto_fut'}:
                bench_chg, bench_name = btc_chg, 'BTC'
            elif cat == 'nasdaq':
                bench_chg, bench_name = ndx_chg, 'NDX'
            else:
                bench_chg, bench_name = imoex_chg, 'IMOEX'
            rs_val = round(float(it.get('change_pct') or 0.0) - bench_chg, 2)
            it['rs_vs_bench'] = rs_val
            it['bench_name'] = bench_name
        self._last_qmap = {it['symbol']: it for it in merged}
        return merged

    async def get_market_breadth(self, qmap: dict[str, dict] | None = None) -> dict:
        """А 4.3 — Compute live Russian Market Breadth (% advancing vs declining MOEX equities + volume pulse)."""
        qm = qmap if isinstance(qmap, dict) and qmap else await self.quotes_map()
        moex_stocks = [it for it in qm.values() if it.get('cat') == 'moex' and float(it.get('price') or 0) > 0]
        if not moex_stocks:
            return {'total': 0, 'adv': 0, 'dec': 0, 'up': 0, 'down': 0, 'flat': 0, 'adv_pct': 50.0, 'dec_pct': 50.0, 'up_pct': 50.0, 'down_pct': 50.0, 'up_vol_pct': 50.0}
        adv = 0
        dec = 0
        flat = 0
        up_vol = 0.0
        dn_vol = 0.0
        best_it = None
        worst_it = None
        for it in moex_stocks:
            chg = float(it.get('change_pct') or 0.0)
            turn = max(0.0, float(it.get('turnover') or 0.0))
            if chg > 0.04:
                adv += 1
                up_vol += turn
            elif chg < -0.04:
                dec += 1
                dn_vol += turn
            else:
                flat += 1
            if best_it is None or chg > float(best_it.get('change_pct') or -999):
                best_it = it
            if worst_it is None or chg < float(worst_it.get('change_pct') or 999):
                worst_it = it
        active_n = max(1, adv + dec)
        adv_pct = round(adv * 100.0 / active_n, 1)
        dec_pct = round(100.0 - adv_pct, 1)
        tot_v = up_vol + dn_vol
        up_vol_pct = round(up_vol * 100.0 / tot_v, 1) if tot_v > 0 else adv_pct
        return {
            'total': len(moex_stocks),
            'adv': adv,
            'dec': dec,
            'up': adv,
            'down': dec,
            'flat': flat,
            'adv_pct': adv_pct,
            'dec_pct': dec_pct,
            'up_pct': adv_pct,
            'down_pct': dec_pct,
            'up_vol_pct': up_vol_pct,
            'label': 'Ширина рынка Мосбиржи',
            'leader': {'ticker': best_it['ticker'], 'change_pct': best_it['change_pct']} if best_it else None,
            'laggard': {'ticker': worst_it['ticker'], 'change_pct': worst_it['change_pct']} if worst_it else None,
        }

    async def get_cbr_live_status(self, *, force: bool = False) -> dict:
        """Wave-24 — Poll official Bank of Russia Key Rate press release & daily table (turbo 1.5s TTL at 13:30 МСК)."""
        sched = cbr_schedule_state()
        ttl = 0.0 if force else (1.5 if sched['is_turbo_window'] else 45.0)
        cache_key = 'macro:cbr_key_rate:v1'
        if ttl > 0:
            hit = self._cache.get(cache_key)
            if hit and isinstance(hit[1], dict) and (time.monotonic() - hit[0]) < ttl:
                cached_copy = dict(hit[1])
                cached_copy.update(sched)
                return cached_copy

        async def _fetch_text(url: str) -> str:
            sess = await self.session()
            headers = {
                'User-Agent': 'Mozilla/5.0 (compatible; TradingGuruTerminal/1.0)',
                'Accept-Language': 'ru-RU,ru;q=0.9',
                'Cache-Control': 'no-cache',
            }
            async with sess.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=4.5)) as resp:
                if resp.status != 200:
                    return ''
                return await resp.text(errors='replace')

        keypr_html, hd_html = await asyncio.gather(
            _fetch_text('https://www.cbr.ru/press/keypr/'),
            _fetch_text('https://www.cbr.ru/hd_base/KeyRate/'),
            return_exceptions=True,
        )
        parsed_pr = parse_cbr_keypr_html(keypr_html if isinstance(keypr_html, str) else '')
        hd_rows = parse_cbr_hd_base_html(hd_html if isinstance(hd_html, str) else '')
        cur_rate = 14.0
        prev_rate_before_rel = 14.0
        if parsed_pr and parsed_pr.get('new_rate'):
            cur_rate = float(parsed_pr['new_rate'])
            prev_rate_before_rel = float(parsed_pr.get('prev_rate_inferred') or cur_rate)
            rel_d = str(parsed_pr.get('release_date') or '')
            if hd_rows:
                # Find rate in daily table strictly before the release date if available
                older = [rv for dt_s, rv in hd_rows if dt_s < rel_d]
                if older:
                    prev_rate_before_rel = float(older[0])
        elif hd_rows:
            cur_rate = float(hd_rows[0][1])
            prev_rate_before_rel = float(hd_rows[-1][1])

        if parsed_pr and parsed_pr.get('next_meeting_from_press') and parsed_pr['next_meeting_from_press'] >= sched['today_msk']:
            sched['next_meeting_date'] = parsed_pr['next_meeting_from_press']

        prev_Hit = self._cache.get(cache_key)
        if not parsed_pr and not hd_rows and prev_Hit and isinstance(prev_Hit[1], dict):
            fallback = dict(prev_Hit[1])
            fallback.update(sched)
            return fallback

        delta_pct = round(cur_rate - prev_rate_before_rel, 2)
        res = {
            'ok': True,
            'current_rate': cur_rate,
            'prev_rate': prev_rate_before_rel,
            'delta_pct': delta_pct,
            'bp_delta': int(round(delta_pct * 100)),
            'release': parsed_pr or {
                'release_id': f'{hd_rows[0][0] if hd_rows else sched["today_msk"]}:{cur_rate:.2f}',
                'release_date': hd_rows[0][0] if hd_rows else sched['today_msk'],
                'new_rate': cur_rate,
                'prev_rate_inferred': prev_rate_before_rel,
                'bp_delta': int(round(delta_pct * 100)),
                'action': 'cut' if delta_pct < -0.01 else ('hike' if delta_pct > 0.01 else 'hold'),
                'headline': f'Ключевая ставка Банка России: {cur_rate:.2f}% годовых',
                'lead': f'Текущая ключевая ставка Банка России составляет {cur_rate:.2f}% годовых.',
                'guidance': '',
                'source_url': 'https://www.cbr.ru/hd_base/KeyRate/',
            },
            'fetched_at': now(),
            **sched,
        }
        self._cache[cache_key] = (time.monotonic(), res)
        return res


    async def quotes_map(self, *, allow_stale: bool = True) -> dict[str, dict]:
        items = await self.all_instruments(allow_stale=allow_stale)
        return {it['symbol']: it for it in items}

    def peek_quotes_map(self) -> dict[str, dict]:
        """Non-blocking instant quote map from RAM/Neon; triggers background warm if empty."""
        qm = getattr(self, '_last_qmap', None)
        if isinstance(qm, dict) and qm:
            return qm
        src_tag = 'ti' if bool(self.current_tinvest_token()) else 'iss'
        merged = {}
        for k in (f'board:moex:{src_tag}', f'board:forts:v3:{src_tag}', f'board:index:{src_tag}', 'board:nasdaq:v1', 'board:crypto', 'board:crypto_fut'):
            hit = self._cache.get(k)
            if hit and isinstance(hit[1], list):
                for it in hit[1]:
                    merged[it['symbol']] = it
        if merged:
            self._last_qmap = merged
            return merged
        self._spawn_bg(self.all_instruments())
        return {}

    async def _fetch_moex_raw_candles(
        self, engine: str, market: str, board: str, secid: str, interval: int, pages: int = 2, before_ts: int | None = None
    ) -> list[dict]:
        sess = await self.session()
        till_q = ''
        if before_ts:
            till_str = datetime.fromtimestamp(int(before_ts) - 1, MSK).strftime('%Y-%m-%d %H:%M:%S')
            till_q = f'&till={quote(till_str)}'

        async def _page(start: int):
            url = (
                f'https://iss.moex.com/iss/engines/{engine}/markets/{market}/boards/{board}'
                f'/securities/{secid}/candles.json?interval={interval}&iss.meta=off&iss.reverse=true&start={start}{till_q}'
            )
            async with sess.get(url, ssl=False) as resp:
                resp.raise_for_status()
                d = await resp.json()
            cols = d['candles']['columns']
            io = cols.index('open')
            ic = cols.index('close')
            ih = cols.index('high')
            il = cols.index('low')
            iv = cols.index('volume')
            ival = cols.index('value')
            ib = cols.index('begin')
            out = []
            for row in d['candles']['data']:
                if row[io] is None or row[ic] is None:
                    continue
                ts = _parse_moex_ts(row[ib])
                if before_ts and ts >= before_ts:
                    continue
                out.append({
                    't': ts,
                    'o': float(row[io]),
                    'h': float(row[ih]),
                    'l': float(row[il]),
                    'c': float(row[ic]),
                    'v': float(row[iv] or row[ival] or 0),
                })
            return out

        batches = await asyncio.gather(*(_page(i * 500) for i in range(pages)), return_exceptions=True)
        by_ts: dict[int, dict] = {}
        for b in batches:
            if isinstance(b, list):
                for c in b:
                    by_ts[c['t']] = c
        return [by_ts[k] for k in sorted(by_ts.keys())]

    async def _fetch_trade_page_iss(self, secid: str, start: int, board: str = 'TQBR') -> tuple[list, list]:
        """One page of the MOEX trade tape, newest first. Columns are resolved by name in parse_trade_rows."""
        url = (
            f'https://iss.moex.com/iss/engines/stock/markets/shares/boards/{board}/securities/{secid}/trades.json'
            f'?iss.meta=off&iss.only=trades&reversed=1&limit={PAGE_LIMIT}&start={start}'
        )
        sess = await self.session()
        async with sess.get(url, ssl=False) as resp:
            if resp.status != 200:
                raise RuntimeError(f'iss_trades_http_{resp.status}')
            d = await resp.json(content_type=None)
        block = d.get('trades', {}) if isinstance(d, dict) else {}
        return block.get('columns') or [], block.get('data') or []

    async def _moex_turnover_board(self) -> list[dict]:
        """Real MOEX turnover (ISS VALTODAY). Not the T-Invest path: its 'turnover' is a static rank stub."""
        return await self._cached('tape:moex_turnover', 300.0, self._fetch_moex_shares_board)

    async def top_moex_symbols(self, top_n: int = TOP_N_DEFAULT) -> tuple[list[str], dict[str, str]]:
        """Top-N MOEX shares by real turnover, plus their boards. Refreshed every 10 minutes."""
        now_m = time.monotonic()
        cached = getattr(self, '_tape_top', None)
        if cached and (now_m - cached[0]) < 600.0:
            return list(cached[1]), dict(cached[2])
        insts = await self._moex_turnover_board()
        top = select_top_moex_shares(insts, top_n)
        boards = {str(i.get('symbol') or ''): str(i.get('class_code') or '').strip().upper() for i in insts or []}
        self._tape_top = (now_m, top, boards)
        return list(top), dict(boards)

    async def record_tape_once(self, recorder: TapeRecorder, top_n: int = TOP_N_DEFAULT) -> dict:
        """Poll the trade tape of the top-N MOEX shares once and feed new trades into ``recorder``."""
        symbols, boards = await self.top_moex_symbols(top_n)
        if not symbols:
            return {'symbols': 0, 'ingested': 0}
        if not get_market_session_status(symbols[0])['open']:
            return {'symbols': len(symbols), 'ingested': 0, 'skipped': 'market_closed'}

        sem = asyncio.Semaphore(6)

        async def _one(sym: str) -> tuple[str, list[dict], bool]:
            async with sem:
                secid = sym.partition(':')[2]
                board = boards.get(sym) or 'TQBR'
                had_history = recorder.last_key.get(sym) is not None
                newest: list[dict] = []
                reached = False
                for start in (0, PAGE_LIMIT, 2 * PAGE_LIMIT):
                    cols, rows = await self._fetch_trade_page_iss(secid, start, board)
                    page = parse_trade_rows(cols, rows)
                    if not rows or not page:
                        reached = True          # tape exhausted or nothing usable
                        break
                    newest.extend(page)
                    if recorder.covers(sym, page[-1]) or len(rows) < PAGE_LIMIT:
                        reached = True          # joined the last ingested trade, or the full tape is read
                        break
                # Still no join point after the 15 000-trade window: trades in between are lost.
                gap = had_history and not reached
                return sym, newest, gap

        results = await asyncio.gather(*(_one(s) for s in symbols), return_exceptions=True)
        ingested = 0
        failed = 0
        gaps = 0
        for res in results:
            if isinstance(res, tuple):
                sym, newest, gap = res
                ingested += recorder.ingest(sym, newest)
                if gap:
                    gaps += 1
            else:
                failed += 1
        if gaps:
            LOG.warning('Tape recorder: %d symbols had trades beyond the read window (gap)', gaps)
        return {'symbols': len(symbols), 'ingested': ingested, 'failed': failed, 'gaps': gaps}

    async def prewarm_top_moex(self, tf: str = '1H', pause_sec: float = 1.0) -> dict:
        """Refresh the RAM cache of the top-N MOEX shares one by one. Never writes to the DB."""
        symbols, _ = await self.top_moex_symbols()
        warmed = 0
        for sym in symbols:
            try:
                if await self.get_candles(sym, tf, allow_stale=False, persist=False):
                    warmed += 1
            except Exception as exc:
                LOG.debug('Prewarm skipped %s %s: %s', sym, tf, exc)
            await asyncio.sleep(pause_sec)
        return {'symbols': len(symbols), 'warmed': warmed, 'tf': tf}

    async def run_tape_recorder_once(self) -> dict:
        """One recorder cycle: poll, persist dirty buckets in chunks, prune memory."""
        rec = getattr(self, '_tape_recorder', None)
        if rec is None:
            rec = TapeRecorder()
            self._tape_recorder = rec
        summary = await self.record_tape_once(rec)
        tick = _db_tick()
        if getattr(self, '_tape_last_flush_tick', None) == tick:
            # Buckets stay dirty in memory; one DB write per tick keeps Neon suspended between flushes.
            rec.prune()
            summary['saved'] = 0
            return summary
        self._tape_last_flush_tick = tick
        db_st = self._db_store()
        items = rec.take_dirty()
        saved = 0
        if items and db_st is not None and hasattr(db_st, 'save_cvd_bars_batch'):
            for i in range(0, len(items), 2000):
                chunk = items[i:i + 2000]
                try:
                    saved += int(await asyncio.to_thread(db_st.save_cvd_bars_batch, chunk) or 0)
                except Exception as exc:
                    rec.requeue(items[i:])
                    LOG.debug('Tape recorder persist failed, will retry: %s', exc)
                    break
        elif items:
            rec.requeue(items)
        rec.prune()
        summary['saved'] = saved
        return summary

    async def _overlay_moex_trade_tape(
        self, engine: str, market: str, board: str, secid: str, candles: list[dict], bucket_sec: int, sym_key: str = ''
    ) -> list[dict]:
        """Overlay real MOEX anonymized order-book trades ('B'/'S') onto intraday candles (strictly real trades only)."""
        if not candles or market not in {'shares', 'forts'} or bucket_sec > 86400:
            return candles
        key_id = sym_key or f'{"MOEX" if market == "shares" else "FORTS"}:{secid}'
        try:
            sess = await self.session()

            async def _fetch_trade_page(start: int) -> list[tuple[int, str, float]]:
                url = (
                    f'https://iss.moex.com/iss/engines/{engine}/markets/{market}/boards/{board}'
                    f'/securities/{secid}/trades.json?iss.meta=off&reversed=1&limit=5000&start={start}'
                )
                async with sess.get(url, ssl=False) as resp:
                    if resp.status != 200:
                        return []
                    d = await resp.json(content_type=None)
                cols = d.get('trades', {}).get('columns') or []
                rows = d.get('trades', {}).get('data') or []
                if not rows or 'BUYSELL' not in cols or 'QUANTITY' not in cols:
                    return []
                i_bs = cols.index('BUYSELL')
                i_qty = cols.index('QUANTITY')
                i_pr = cols.index('PRICE') if 'PRICE' in cols else -1
                i_val = cols.index('VALUE') if 'VALUE' in cols else -1
                i_sys = cols.index('SYSTIME') if 'SYSTIME' in cols else -1
                i_date = cols.index('TRADEDATE') if 'TRADEDATE' in cols else -1
                i_time = cols.index('TRADETIME') if 'TRADETIME' in cols else -1
                parsed = []
                for r in reversed(rows):
                    side = r[i_bs]
                    if side not in ('B', 'S'):
                        continue
                    qty = float(r[i_qty] or 0)
                    if qty <= 0:
                        continue
                    if i_date >= 0 and i_time >= 0 and r[i_date] and r[i_time]:
                        ts = _parse_moex_ts(f'{r[i_date]} {r[i_time]}')
                    elif i_sys >= 0 and r[i_sys]:
                        ts = _parse_moex_ts(r[i_sys])
                    else:
                        continue
                    pr = float(r[i_pr] or 0) if i_pr >= 0 else 0.0
                    val = float(r[i_val] or 0) if i_val >= 0 else (pr * qty)
                    parsed.append((ts, side, qty, pr, val))
                return parsed

            async def _load_deep_tape():
                pages = await asyncio.gather(
                    _fetch_trade_page(0),
                    _fetch_trade_page(5000),
                    _fetch_trade_page(10000),
                    return_exceptions=True,
                )
                merged: list[tuple[int, str, float]] = []
                # Pages 2, 1, 0 go from older to newer
                for p in reversed(pages):
                    if isinstance(p, list) and p:
                        merged.extend(p)
                merged.sort(key=lambda x: x[0])
                return merged

            tape = await self._cached(f'tape:{market}:{secid}', 8.0, _load_deep_tape)
            self._apply_trade_buckets_to_candles(key_id, tape or [], candles, bucket_sec)
        except Exception:
            pass
        return candles

    async def _candles_moex(
        self, engine: str, market: str, board: str, secid: str, tf: str, before_ts: int | None = None, *, lite: bool = False,
        tail: bool = False,
    ) -> list[dict]:
        # For MOEX Index, prefer all-session IMOEX2 so morning/evening/weekend sessions are included seamlessly
        eff_secid = 'IMOEX2' if (market == 'index' and secid == 'IMOEX') else secid
        pg = (lambda n: 1) if tail else (lambda n: n)  # tail: newest 500 bars only
        if tf == '1m':
            out = await self._fetch_moex_raw_candles(engine, market, board, eff_secid, 1, pages=pg(3), before_ts=before_ts)
        elif tf == '5m':
            # Strictly aggregate 1m bars (4000 min = ~8 trading days) into exact 5m (300s) buckets — never mix 10m bars!
            raw = await self._fetch_moex_raw_candles(engine, market, board, eff_secid, 1, pages=pg(8), before_ts=before_ts)
            out = _aggregate_candles(raw, 300)
        elif tf == '15m':
            # Strictly aggregate 1m bars (5000 min = ~10 trading days) into exact 15m (:00/:15/:30/:45) buckets!
            raw_1m = await self._fetch_moex_raw_candles(engine, market, board, eff_secid, 1, pages=pg(10), before_ts=before_ts)
            out = _aggregate_candles(raw_1m, 900)
        elif tf == '1H':
            out = await self._fetch_moex_raw_candles(engine, market, board, eff_secid, 60, pages=pg(2), before_ts=before_ts)
        elif tf == '4H':
            raw = await self._fetch_moex_raw_candles(engine, market, board, eff_secid, 60, pages=pg(3), before_ts=before_ts)
            out = _aggregate_candles(raw, 14400)
        elif tf == '1W':
            out = await self._fetch_moex_raw_candles(engine, market, board, eff_secid, 7, pages=pg(2), before_ts=before_ts)
        else:
            out = await self._fetch_moex_raw_candles(engine, market, board, eff_secid, 24, pages=pg(2), before_ts=before_ts)

        if not out and eff_secid != secid:
            return await self._candles_moex_fallback_secid(engine, market, board, secid, tf, before_ts=before_ts)

        # Strip synthetic OHLC delta — CVD on MOEX/FORTS must reflect ONLY real anonymized trades!
        for c in out:
            c['bv'] = 0.0
            c['sv'] = 0.0
            c['dh'] = 0.0
            c['dl'] = 0.0
            c['real_cvd'] = False

        sym_key = f'{"MOEX" if market == "shares" else ("FORTS" if market == "forts" else "INDEX")}:{secid}'
        bucket_sec = TF_SECONDS.get(tf, 3600)
        if lite:
            return out
        if not before_ts:
            return await self._overlay_moex_trade_tape(engine, market, board, secid, out, bucket_sec, sym_key=sym_key)
        self._apply_trade_buckets_to_candles(sym_key, [], out, bucket_sec)
        return out

    async def _candles_moex_fallback_secid(
        self, engine: str, market: str, board: str, secid: str, tf: str, before_ts: int | None = None
    ) -> list[dict]:
        iv = {'1m': 1, '5m': 1, '15m': 1, '1H': 60, '4H': 60, '1W': 7}.get(tf, 24)
        pg = 6 if tf in {'5m', '15m'} else 2
        raw = await self._fetch_moex_raw_candles(engine, market, board, secid, iv, pages=pg, before_ts=before_ts)
        if tf == '5m':
            return _aggregate_candles(raw, 300)
        if tf == '15m':
            return _aggregate_candles(raw, 900)
        if tf == '4H':
            return _aggregate_candles(raw, 14400)
        return raw

    async def _candles_nasdaq(self, code: str, tf: str, before_ts: int | None = None) -> list[dict]:
        """Fetch accurate candles for 🌎 NASDAQ stocks, US indices & Spot Gold/Silver (XAUUSD/XAGUSD)."""
        spec = NASDAQ_SPECS_MAP.get(code)
        y_sym = spec[1] if spec else code
        iv, rng = YAHOO_TF_PLAN.get(tf, ('60m', '6mo'))
        sess = await self.session()
        headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'}
        for host in ('query1.finance.yahoo.com', 'query2.finance.yahoo.com'):
            if before_ts:
                span = max(TF_SECONDS.get(tf, 3600) * 320, 7 * 86400)
                p2 = int(before_ts) - 1
                p1 = max(0, p2 - span)
                url = f'https://{host}/v8/finance/chart/{quote(y_sym)}?interval={iv}&period1={p1}&period2={p2}'
            else:
                url = f'https://{host}/v8/finance/chart/{quote(y_sym)}?interval={iv}&range={rng}'
            try:
                async with sess.get(url, headers=headers, ssl=False) as resp:
                    if resp.status != 200:
                        continue
                    raw = await resp.json(content_type=None)
                res = (raw.get('chart') or {}).get('result') or []
                if not res:
                    continue
                r0 = res[0]
                ts_arr = r0.get('timestamp') or []
                q0 = ((r0.get('indicators') or {}).get('quote') or [{}])[0]
                os_a = q0.get('open') or []
                hs_a = q0.get('high') or []
                ls_a = q0.get('low') or []
                cs_a = q0.get('close') or []
                vs_a = q0.get('volume') or []
                out: list[dict] = []
                prev_c = None
                for i, ts_v in enumerate(ts_arr):
                    o_v = os_a[i] if i < len(os_a) else None
                    h_v = hs_a[i] if i < len(hs_a) else None
                    l_v = ls_a[i] if i < len(ls_a) else None
                    c_v = cs_a[i] if i < len(cs_a) else None
                    if o_v is None or h_v is None or l_v is None or c_v is None:
                        continue
                    ts_i = int(ts_v)
                    if before_ts and ts_i >= before_ts:
                        continue
                    o_f, h_f, l_f, c_f = float(o_v), float(h_v), float(l_v), float(c_v)
                    if o_f <= 0 or c_f <= 0:
                        continue
                    v_f = float(vs_a[i] or 0) if i < len(vs_a) and vs_a[i] is not None else 0.0
                    bv, sv, dh, dl = _split_candle_buys_sells(o_f, h_f, l_f, c_f, v_f, prev_c)
                    prev_c = c_f
                    out.append({
                        't': ts_i,
                        'o': o_f,
                        'h': h_f,
                        'l': l_f,
                        'c': c_f,
                        'v': v_f,
                        'bv': bv,
                        'sv': sv,
                        'dh': dh,
                        'dl': dl,
                        'real_cvd': v_f > 0,
                    })
                if tf == '4H' and out:
                    out = _aggregate_candles(out, 14400)
                if out:
                    return out[-500:]
            except Exception:
                continue
        if code == 'XAUUSD':
            return await self._candles_crypto_spot('PAXGUSDT', tf, before_ts=before_ts)
        return []

    async def _candles_crypto_spot(self, ticker: str, tf: str, before_ts: int | None = None) -> list[dict]:
        sess = await self.session()
        b_tf = BINANCE_TF.get(tf, '1h')
        end_q = f'&endTime={(int(before_ts) - 1) * 1000}' if before_ts else ''
        url = f'https://data-api.binance.vision/api/v3/klines?symbol={ticker}&interval={b_tf}&limit=1000{end_q}'
        try:
            async with sess.get(url) as resp:
                if resp.status == 200:
                    rows = await resp.json()
                    out = []
                    for r in rows:
                        ts = int(r[0]) // 1000
                        if before_ts and ts >= before_ts:
                            continue
                        tot_v = float(r[5])
                        has_real_taker = len(r) > 9 and r[9] is not None
                        taker_buy = float(r[9]) if has_real_taker else 0.0
                        taker_buy = min(tot_v, max(0.0, taker_buy))
                        taker_sell = max(0.0, tot_v - taker_buy) if has_real_taker else 0.0
                        out.append({
                            't': ts,
                            'o': float(r[1]),
                            'h': float(r[2]),
                            'l': float(r[3]),
                            'c': float(r[4]),
                            'v': tot_v,
                            'bv': taker_buy,
                            'sv': taker_sell,
                            'real_cvd': bool(has_real_taker),
                        })
                    enriched = _enrich_candles_delta(out)
                    b_sec = TF_SECONDS.get(tf, 3600)
                    if not before_ts and b_sec <= 86400 and enriched:
                        with suppress(Exception):
                            async def _load_bin_whales():
                                a_url = f'https://data-api.binance.vision/api/v3/aggTrades?symbol={ticker}&limit=300'
                                async with sess.get(a_url) as a_resp:
                                    if a_resp.status != 200:
                                        return []
                                    arows = await a_resp.json()
                                out_w = []
                                for tr in arows or []:
                                    pr = float(tr.get('p') or 0)
                                    qty = float(tr.get('q') or 0)
                                    val = pr * qty
                                    if val >= 50_000.0:
                                        side = 'S' if tr.get('m') else 'B'
                                        out_w.append((int(tr.get('T') or 0) // 1000, side, qty, pr, val))
                                return out_w

                            w_tape = await self._cached(f'binance:whales:{ticker}', 8.0, _load_bin_whales)
                            if w_tape:
                                wb_map: dict[int, list[dict]] = {}
                                for ts_w, s_w, q_w, p_w, v_w in w_tape:
                                    bk = (ts_w // b_sec) * b_sec
                                    wb_map.setdefault(bk, []).append({
                                        'p': round(p_w, 6), 'v': round(v_w, 0), 'q': round(q_w, 4), 's': s_w,
                                    })
                                for c_bar in enriched:
                                    wl = wb_map.get(c_bar['t'])
                                    if wl:
                                        wl.sort(key=lambda x: x['v'], reverse=True)
                                        c_bar['whales'] = wl[:3]
                    return enriched
        except Exception:
            pass
        inst = f'{ticker[:-4]}-USDT' if ticker.endswith('USDT') else ticker
        return await self._candles_okx(inst, tf, before_ts=before_ts)

    async def _candles_okx(self, inst_id: str, tf: str, before_ts: int | None = None) -> list[dict]:
        sess = await self.session()
        bar = OKX_TF.get(tf, '1H')
        after_q = f'&after={int(before_ts) * 1000}' if before_ts else ''
        url = f'https://www.okx.com/api/v5/market/candles?instId={inst_id}&bar={bar}&limit=300{after_q}'
        async with sess.get(url) as resp:
            resp.raise_for_status()
            payload = await resp.json()
        rows = payload.get('data') or []
        out = []
        for r in rows:
            ts = int(r[0]) // 1000
            if before_ts and ts >= before_ts:
                continue
            out.append({
                't': ts,
                'o': float(r[1]),
                'h': float(r[2]),
                'l': float(r[3]),
                'c': float(r[4]),
                'v': float(r[5]),
                'bv': 0.0,
                'sv': 0.0,
                'dh': 0.0,
                'dl': 0.0,
                'real_cvd': False,
            })
        out.sort(key=lambda x: x['t'])
        sym_key = f'OKX:{inst_id}'
        bucket_sec = TF_SECONDS.get(tf, 3600)
        if not before_ts and bucket_sec <= 86400:
            try:
                async def _load_okx_trades():
                    t_url = f'https://www.okx.com/api/v5/market/trades?instId={inst_id}&limit=500'
                    async with sess.get(t_url) as tr_resp:
                        if tr_resp.status != 200:
                            return []
                        td = await tr_resp.json()
                    parsed = []
                    for tr in reversed(td.get('data') or []):
                        s_raw = (tr.get('side') or '').lower()
                        side = 'B' if s_raw == 'buy' else ('S' if s_raw == 'sell' else '')
                        qty = float(tr.get('sz') or 0)
                        pr = float(tr.get('px') or 0)
                        ts_ms = int(tr.get('ts') or 0)
                        if side and qty > 0 and ts_ms > 0:
                            parsed.append((ts_ms // 1000, side, qty, pr, pr * qty))
                    parsed.sort(key=lambda x: x[0])
                    return parsed

                tape = await self._cached(f'okx:tape:{inst_id}', 4.0, _load_okx_trades)
                self._apply_trade_buckets_to_candles(sym_key, tape or [], out, bucket_sec)
            except Exception:
                pass
        else:
            self._apply_trade_buckets_to_candles(sym_key, [], out, bucket_sec)
        return out

    async def get_orderbook(self, symbol: str, depth: int = 20) -> dict:
        """Fetch L2 order book depth + detect abnormal Whale Limit Walls ('Плиты')."""
        sym = (symbol or 'MOEX:SBER').strip()
        prefix, _, code = sym.partition(':')
        prefix = prefix.upper()
        depth = max(5, min(50, int(depth or 20)))

        async def _load():
            bids: list[dict] = []
            asks: list[dict] = []
            lot = 1
            currency = '₽' if prefix in {'MOEX', 'INDEX'} else ('пт' if prefix == 'FORTS' else '$')
            source = 'unavailable'

            if prefix in {'MOEX', 'FORTS'} and self.current_tinvest_token():
                with suppress(Exception):
                    cat = await self._tinvest_catalog()
                    info = cat['shares'].get(code.upper()) if prefix == 'MOEX' else cat['futures'].get(code.upper())
                    if info and info.get('uid'):
                        lot = max(1, int(info.get('lot') or 1))
                        res = await self._tinvest_post(
                            'MarketDataService/GetOrderBook',
                            {'instrumentId': info['uid'], 'depth': depth},
                        )
                        for b in res.get('bids') or []:
                            pr = _q_to_float(b.get('price'))
                            q_lots = float(b.get('quantity') or 0)
                            if pr > 0 and q_lots > 0:
                                bids.append({'p': pr, 'q': q_lots, 'v': round(pr * q_lots * lot, 0)})
                        for a in res.get('asks') or []:
                            pr = _q_to_float(a.get('price'))
                            q_lots = float(a.get('quantity') or 0)
                            if pr > 0 and q_lots > 0:
                                asks.append({'p': pr, 'q': q_lots, 'v': round(pr * q_lots * lot, 0)})
                        if bids or asks:
                            source = 'tinvest'

            if not bids and not asks and prefix in {'MOEX', 'FORTS'}:
                with suppress(Exception):
                    sess = await self.session()
                    eng = 'stock' if prefix == 'MOEX' else 'futures'
                    mkt = 'shares' if prefix == 'MOEX' else 'forts'
                    brd = 'TQBR' if prefix == 'MOEX' else 'RFUD'
                    url = (
                        f'https://iss.moex.com/iss/engines/{eng}/markets/{mkt}/boards/{brd}'
                        f'/securities/{code.upper()}/orderbook.json?iss.meta=off'
                    )
                    async with sess.get(url, ssl=False) as resp:
                        if resp.status == 200:
                            d = await resp.json(content_type=None)
                            cols = d.get('orderbook', {}).get('columns') or []
                            rows = d.get('orderbook', {}).get('data') or []
                            if rows and 'BUYSELL' in cols and 'PRICE' in cols and 'QUANTITY' in cols:
                                ibs = cols.index('BUYSELL')
                                ipr = cols.index('PRICE')
                                iqt = cols.index('QUANTITY')
                                for r in rows:
                                    pr = float(r[ipr] or 0)
                                    qt = float(r[iqt] or 0)
                                    if pr <= 0 or qt <= 0:
                                        continue
                                    rec = {'p': pr, 'q': qt, 'v': round(pr * qt, 0)}
                                    if r[ibs] == 'B':
                                        bids.append(rec)
                                    elif r[ibs] == 'S':
                                        asks.append(rec)
                                if bids or asks:
                                    source = 'moex_iss'

            elif prefix == 'CRYPTO':
                with suppress(Exception):
                    sess = await self.session()
                    url = f'https://data-api.binance.vision/api/v3/depth?symbol={code.upper()}&limit={depth}'
                    async with sess.get(url) as resp:
                        if resp.status == 200:
                            d = await resp.json()
                            for pr_s, q_s in (d.get('bids') or []):
                                pr, qt = float(pr_s), float(q_s)
                                if pr > 0 and qt > 0:
                                    bids.append({'p': pr, 'q': qt, 'v': round(pr * qt, 0)})
                            for pr_s, q_s in (d.get('asks') or []):
                                pr, qt = float(pr_s), float(q_s)
                                if pr > 0 and qt > 0:
                                    asks.append({'p': pr, 'q': qt, 'v': round(pr * qt, 0)})
                            if bids or asks:
                                source = 'binance'

            elif prefix == 'CRYPTO_FUT':
                with suppress(Exception):
                    sess = await self.session()
                    inst = next((iid for tkr, iid, _ in POPULAR_CRYPTO_FUT if tkr == code.upper()), '')
                    if not inst:
                        base = code.upper().replace('PERP', '')
                        inst = f'{base}-USDT-SWAP'
                    url = f'https://www.okx.com/api/v5/market/books?instId={inst}&sz={depth}'
                    async with sess.get(url) as resp:
                        if resp.status == 200:
                            payload = await resp.json()
                            book = (payload.get('data') or [{}])[0]
                            for row in book.get('bids') or []:
                                pr, qt = float(row[0]), float(row[1])
                                if pr > 0 and qt > 0:
                                    bids.append({'p': pr, 'q': qt, 'v': round(pr * qt, 0)})
                            for row in book.get('asks') or []:
                                pr, qt = float(row[0]), float(row[1])
                                if pr > 0 and qt > 0:
                                    asks.append({'p': pr, 'q': qt, 'v': round(pr * qt, 0)})
                            if bids or asks:
                                source = 'okx'

            bids.sort(key=lambda x: x['p'], reverse=True)
            asks.sort(key=lambda x: x['p'])
            bids = bids[:depth]
            asks = asks[:depth]

            all_lvls = bids + asks
            max_q = max((x['q'] for x in all_lvls), default=0.0)
            sorted_q = sorted(x['q'] for x in all_lvls)
            med_q = sorted_q[len(sorted_q) // 2] if sorted_q else 0.0
            wall_thr = max(med_q * 3.2, max_q * 0.62) if len(all_lvls) >= 4 else (max_q + 1.0)

            biggest_wall = None
            for side_name, arr in (('B', bids), ('S', asks)):
                for row in arr:
                    is_w = bool(row['q'] >= wall_thr and row['q'] > 0)
                    row['wall'] = is_w
                    if is_w and (biggest_wall is None or row['v'] > biggest_wall['v']):
                        biggest_wall = {'side': side_name, 'p': row['p'], 'q': row['q'], 'v': row['v']}

            bid_val = sum(x['v'] for x in bids)
            ask_val = sum(x['v'] for x in asks)
            tot_val = bid_val + ask_val
            imb_pct = round(bid_val * 100.0 / tot_val, 1) if tot_val > 0 else 50.0
            spread = round(asks[0]['p'] - bids[0]['p'], 6) if (bids and asks) else 0.0

            return {
                'ok': True,
                'symbol': sym,
                'source': source,
                'lot': lot,
                'currency': currency,
                'bids': bids,
                'asks': asks,
                'bid_val': round(bid_val, 0),
                'ask_val': round(ask_val, 0),
                'imbalance_pct': imb_pct,
                'spread': spread,
                'biggest_wall': biggest_wall,
            }

        return await self._cached(f'ob:{sym}:{depth}', 5.0, _load)

    async def get_derivative_sentiment(
        self, symbol: str, last_price: float = 0.0, qmap: dict | None = None
    ) -> dict | None:
        """Crowd overheating gauge: FORTS Contango/Backwardation + OI, and Crypto Funding Rate."""
        sym = (symbol or '').strip()
        prefix, _, code = sym.partition(':')
        prefix = prefix.upper()
        code = code.upper()
        if prefix not in {'FORTS', 'CRYPTO_FUT', 'CRYPTO'}:
            return None

        async def _load_deriv():
            qm = qmap if isinstance(qmap, dict) else await self.quotes_map()
            fut_p = float(last_price or (qm.get(sym) or {}).get('price') or 0.0)

            if prefix == 'FORTS':
                # Map FORTS contract / perpetual code to underlying spot symbol & contract multiplier
                perp_map = {
                    'IMOEXF': ('INDEX:IMOEX', 1.0),
                    'SBERF': ('MOEX:SBER', 1.0),
                    'GAZPF': ('MOEX:GAZP', 1.0),
                }
                prefix2_map = {
                    'SR': ('MOEX:SBER', 100.0),
                    'GZ': ('MOEX:GAZP', 100.0),
                    'LK': ('MOEX:LKOH', 10.0),
                    'GK': ('MOEX:GMKN', 10.0),
                    'VB': ('MOEX:VTBR', 10000.0),
                    'RN': ('MOEX:ROSN', 100.0),
                    'YD': ('MOEX:YDEX', 10.0),
                    'TT': ('MOEX:TATN', 100.0),
                    'SN': ('MOEX:SNGS', 1000.0),
                    'SM': ('MOEX:SMLT', 10.0),
                    'MX': ('INDEX:IMOEX', 100.0),
                    'MM': ('INDEX:IMOEX', 1.0),
                }
                spot_sym, mult = perp_map.get(code, ('', 1.0))
                if not spot_sym and len(code) >= 4 and code[:2] in prefix2_map:
                    spot_sym, mult = prefix2_map[code[:2]]
                if not spot_sym and code.startswith('MIX'):
                    spot_sym, mult = ('INDEX:IMOEX', 100.0)

                oi = 0
                swap_rate = None
                sectype = ''
                with suppress(Exception):
                    sess = await self.session()
                    url = (
                        f'https://iss.moex.com/iss/engines/futures/markets/forts/boards/RFUD'
                        f'/securities/{code}.json?iss.meta=off&iss.only=marketdata,securities'
                    )
                    async with sess.get(url, ssl=False) as resp:
                        if resp.status == 200:
                            d = await resp.json(content_type=None)
                            mc = d.get('marketdata', {}).get('columns') or []
                            rows = d.get('marketdata', {}).get('data') or []
                            if rows:
                                r = rows[0]
                                if 'OPENPOSITION' in mc and r[mc.index('OPENPOSITION')] is not None:
                                    oi = int(r[mc.index('OPENPOSITION')] or 0)
                                if 'SWAPRATE' in mc and r[mc.index('SWAPRATE')] is not None:
                                    swap_rate = float(r[mc.index('SWAPRATE')] or 0.0)
                            sc = d.get('securities', {}).get('columns') or []
                            srows = d.get('securities', {}).get('data') or []
                            if srows and 'SECTYPE' in sc and srows[0][sc.index('SECTYPE')]:
                                sectype = str(srows[0][sc.index('SECTYPE')]).upper()

                futoi = None
                with suppress(Exception):
                    futoi = await self.get_futoi_breakdown(code, sectype)

                spot_p = float((qm.get(spot_sym) or {}).get('price') or 0.0) if spot_sym else 0.0
                basis_pct = None
                if fut_p > 0 and spot_p > 0 and mult > 0:
                    norm_fut = fut_p / mult
                    # Sanity check ratio within +/-35% so mismatched multipliers never mislead
                    if 0.65 * spot_p <= norm_fut <= 1.35 * spot_p:
                        basis_pct = round((norm_fut - spot_p) / spot_p * 100.0, 2)

                oi_txt = f' · ОИ {oi // 1000}k' if oi >= 1000 else ''
                if basis_pct is not None:
                    if basis_pct >= 0.8:
                        state, tag = 'hot_long', f'🔥 Контанго {basis_pct:+.2f}% (перегрев лонгов){oi_txt}'
                    elif basis_pct <= -0.5:
                        state, tag = 'hot_short', f'❄️ Бэквордация {basis_pct:+.2f}% (шорты/див.){oi_txt}'
                    else:
                        state, tag = 'neutral', f'⚖️ Спред к базе {basis_pct:+.2f}%{oi_txt}'
                    out = {
                        'kind': 'forts_basis', 'state': state, 'value_pct': basis_pct,
                        'open_interest': oi, 'spot_symbol': spot_sym, 'label': tag,
                    }
                    if futoi:
                        out['futoi'] = futoi
                    return out
                if swap_rate is not None:
                    sr_pct = round(swap_rate * 100.0, 3) if abs(swap_rate) < 0.2 else round(swap_rate, 3)
                    state = 'hot_long' if sr_pct >= 0.05 else ('hot_short' if sr_pct <= -0.03 else 'neutral')
                    icon = '🔥' if state == 'hot_long' else ('❄️' if state == 'hot_short' else '⚖️')
                    out = {
                        'kind': 'forts_swap', 'state': state, 'value_pct': sr_pct,
                        'open_interest': oi, 'label': f'{icon} Фандинг FORTS {sr_pct:+.3f}%{oi_txt}',
                    }
                    if futoi:
                        out['futoi'] = futoi
                    return out
                if oi > 0 or futoi:
                    lbl = f'📊 Открытый интерес: {oi:,}'.replace(',', ' ') if oi > 0 else futoi['label']
                    out = {'kind': 'forts_oi', 'state': 'neutral', 'value_pct': 0.0, 'open_interest': oi, 'label': lbl}
                    if futoi:
                        out['futoi'] = futoi
                    return out
                return None

            # CRYPTO / CRYPTO_FUT -> 8h Perpetual Funding Rate
            base_coin = code.replace('USDT', '').replace('PERP', '').replace('-SWAP', '').strip('-')
            if not base_coin:
                return None
            sess = await self.session()
            rate_pct = None
            with suppress(Exception):
                okx_url = f'https://www.okx.com/api/v5/public/funding-rate?instId={base_coin}-USDT-SWAP'
                async with sess.get(okx_url) as resp:
                    if resp.status == 200:
                        d = await resp.json()
                        rows = d.get('data') or []
                        if rows and rows[0].get('fundingRate') is not None:
                            rate_pct = round(float(rows[0]['fundingRate']) * 100.0, 4)
            if rate_pct is None:
                with suppress(Exception):
                    b_url = f'https://fapi.binance.com/fapi/v1/premiumIndex?symbol={base_coin}USDT'
                    async with sess.get(b_url) as resp:
                        if resp.status == 200:
                            d = await resp.json()
                            if d.get('lastFundingRate') is not None:
                                rate_pct = round(float(d['lastFundingRate']) * 100.0, 4)
            if rate_pct is None:
                return None
            if rate_pct >= 0.03:
                state, lbl = 'hot_long', f'🔥 Фандинг {rate_pct:+.3f}% (перегрев лонгов)'
            elif rate_pct <= -0.008:
                state, lbl = 'hot_short', f'❄️ Фандинг {rate_pct:+.3f}% (зажаты шорты)'
            else:
                state, lbl = 'neutral', f'⚖️ Фандинг {rate_pct:+.3f}% (баланс)'
            return {
                'kind': 'crypto_funding',
                'state': state,
                'value_pct': rate_pct,
                'annual_pct': round(rate_pct * 3 * 365, 1),
                'label': lbl,
            }

        return await self._cached(f'deriv:{sym}', 45.0, _load_deriv)

    async def _futoi_snapshot_map(self) -> dict[str, dict]:
        """Fetch MOEX ISS FUTOI breakdown (Юрлица YUR vs Физлица FIZ), persisted in Neon + SWR."""
        async def _load_futoi():
            sess = await self.session()
            out: dict[str, dict] = {}

            async def _fetch_page(start: int):
                url = f'https://iss.moex.com/iss/analyticalproducts/futoi/securities.json?iss.meta=off&iss.only=futoi&start={start}'
                try:
                    async with sess.get(url, ssl=False) as resp:
                        if resp.status != 200:
                            return None
                        return await resp.json(content_type=None)
                except Exception:
                    return None

            pages = await asyncio.gather(_fetch_page(0), _fetch_page(1000), return_exceptions=True)
            for d in pages:
                if not isinstance(d, dict):
                    continue
                cols = d.get('futoi', {}).get('columns') or []
                rows = d.get('futoi', {}).get('data') or []
                if not rows or 'ticker' not in cols or 'clgroup' not in cols:
                    continue
                i_tk = cols.index('ticker')
                i_cg = cols.index('clgroup')
                i_dt = cols.index('tradedate') if 'tradedate' in cols else -1
                i_pos = cols.index('pos') if 'pos' in cols else -1
                i_pl = cols.index('pos_long') if 'pos_long' in cols else -1
                i_ps = cols.index('pos_short') if 'pos_short' in cols else -1
                i_nl = cols.index('pos_long_num') if 'pos_long_num' in cols else -1
                i_ns = cols.index('pos_short_num') if 'pos_short_num' in cols else -1
                for r in rows:
                    tk = str(r[i_tk] or '').strip().upper()
                    cg = str(r[i_cg] or '').strip().upper()
                    if not tk or cg not in {'FIZ', 'YUR'}:
                        continue
                    rec = out.setdefault(tk, {'ticker': tk, 'date': str(r[i_dt] or '') if i_dt >= 0 else ''})
                    if cg not in rec:
                        rec[cg] = {
                            'pos': int(r[i_pos] or 0) if i_pos >= 0 and r[i_pos] is not None else 0,
                            'long': abs(int(r[i_pl] or 0)) if i_pl >= 0 and r[i_pl] is not None else 0,
                            'short': abs(int(r[i_ps] or 0)) if i_ps >= 0 and r[i_ps] is not None else 0,
                            'long_num': int(r[i_nl] or 0) if i_nl >= 0 and r[i_nl] is not None else 0,
                            'short_num': int(r[i_ns] or 0) if i_ns >= 0 and r[i_ns] is not None else 0,
                        }
            return out

        return await self._cached('moex:futoi:snap', 1800.0, _load_futoi, stale_ttl=172800.0, persist_db=True)

    async def get_futoi_breakdown(self, code: str, sectype: str = '') -> dict | None:
        """Resolve YUR (Юрлица) vs FIZ (Физлица) positioning for any FORTS contract."""
        c_up = (code or '').strip().upper()
        st_up = (sectype or '').strip().upper()
        alias_map = {
            'USDRUBF': ('USDRUBF', 'SI'),
            'CNYRUBF': ('CNYRUBF', 'CR'),
            'EURRUBF': ('EURRUBF', 'EU'),
            'IMOEXF': ('IMOEXF', 'MX', 'MM'),
            'GLDRUBF': ('GLDRUBF', 'GD'),
            'SBERF': ('SBERF', 'SR'),
            'GAZPF': ('GAZPF', 'GZ'),
        }
        candidates = list(alias_map.get(c_up, ()))
        if c_up and c_up not in candidates:
            candidates.append(c_up)
        if st_up and st_up not in candidates:
            candidates.append(st_up)
        if len(c_up) >= 4 and c_up[:2] not in candidates:
            candidates.append(c_up[:2])

        fmap = await self._futoi_snapshot_map()
        rec = None
        for cand in candidates:
            if cand in fmap and ('FIZ' in fmap[cand] or 'YUR' in fmap[cand]):
                rec = fmap[cand]
                break
        if not rec:
            return None

        fiz = rec.get('FIZ') or {'pos': 0, 'long': 0, 'short': 0, 'long_num': 0, 'short_num': 0}
        yur = rec.get('YUR') or {'pos': 0, 'long': 0, 'short': 0, 'long_num': 0, 'short_num': 0}
        fiz_tot_traders = fiz['long_num'] + fiz['short_num']
        fiz_tot_contracts = fiz['long'] + fiz['short']
        if fiz_tot_traders > 0:
            fiz_long_pct = round(fiz['long_num'] * 100.0 / fiz_tot_traders, 1)
        elif fiz_tot_contracts > 0:
            fiz_long_pct = round(fiz['long'] * 100.0 / fiz_tot_contracts, 1)
        else:
            fiz_long_pct = 50.0
        yur_bias = 'ЛОНГ' if yur['pos'] > 0 else ('ШОРТ' if yur['pos'] < 0 else 'БАЛАНС')
        fiz_bias = 'ЛОНГ' if fiz['pos'] > 0 else ('ШОРТ' if fiz['pos'] < 0 else 'БАЛАНС')
        crowd_hot = 'crowd_long' if fiz_long_pct >= 68 and yur['pos'] < 0 else (
            'crowd_short' if fiz_long_pct <= 34 and yur['pos'] > 0 else 'neutral'
        )
        return {
            'ticker': rec.get('ticker') or c_up,
            'date': rec.get('date') or '',
            'fiz_long_pct': fiz_long_pct,
            'fiz_net': fiz['pos'],
            'fiz_bias': fiz_bias,
            'yur_net': yur['pos'],
            'yur_bias': yur_bias,
            'state': crowd_hot,
            'label': f'👥 Физ: {fiz_long_pct:.0f}% ЛОНГ · 🏛 Юр: {yur_bias}',
        }

    async def _ru_dividend_calendar(self) -> dict[str, list[dict]]:
        """Fetch upcoming Russian stock dividend cutoffs (cached 4 hours)."""
        async def _load_divs():
            sess = await self.session()
            by_ticker: dict[str, list[dict]] = {}
            with suppress(Exception):
                url = 'https://smart-lab.ru/dividends/index/order_by_cut_off_date/asc/'
                headers = {'User-Agent': 'Mozilla/5.0'}
                async with sess.get(url, headers=headers, ssl=False) as resp:
                    if resp.status == 200:
                        raw = await resp.text(errors='ignore')
                        for tr_html in re.findall(r'<tr[^>]*>.*?</tr>', raw, re.S):
                            tds = [
                                re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', td)).strip()
                                for td in re.findall(r'<td[^>]*>(.*?)</td>', tr_html, re.S)
                            ]
                            if len(tds) < 8:
                                continue
                            tk = re.sub(r'[^A-Za-z0-9]', '', tds[1]).upper()
                            div_s = tds[3].replace(' ', '').replace(',', '.')
                            yld_s = tds[4].replace('%', '').replace(' ', '').replace(',', '.')
                            buy_until = tds[6].strip()
                            rec_date = tds[7].strip()
                            if not tk or not re.match(r'^\d{2}\.\d{2}\.\d{4}$', buy_until):
                                continue
                            try:
                                div_val = float(div_s)
                            except ValueError:
                                continue
                            if div_val <= 0:
                                continue
                            try:
                                yld_pct = float(yld_s)
                            except ValueError:
                                yld_pct = 0.0
                            dd, mm, yyyy = (int(x) for x in buy_until.split('.'))
                            dt_utc = datetime(yyyy, mm, dd, 7, 0, tzinfo=timezone.utc)
                            by_ticker.setdefault(tk, []).append({
                                'kind': 'dividend',
                                'ticker': tk,
                                'period': tds[2],
                                'div_rub': round(div_val, 4),
                                'yield_pct': round(yld_pct, 2),
                                'last_buy_date': f'{yyyy:04d}-{mm:02d}-{dd:02d}',
                                'last_buy_ru': buy_until,
                                'record_date_ru': rec_date,
                                'ts': int(dt_utc.timestamp()),
                            })
            return by_ticker

        return await self._cached('ru:dividends:cal', 14400.0, _load_divs, stale_ttl=172800.0, persist_db=True)

    async def get_corporate_events(self, symbol: str, last_price: float = 0.0, include_macro: bool = False) -> list[dict]:
        """Return upcoming dividends (MOEX shares) or contract expiration (FORTS) with 5M RUB SHORT guard."""
        sym = (symbol or '').strip()
        prefix, _, code = sym.partition(':')
        prefix = prefix.upper()
        code = code.upper()
        t_now = int(time.time())

        def _macro_cbr_events() -> list[dict]:
            evs = []
            for d_iso in CBR_RATE_MEETING_DATES:
                note = 'Ставка ЦБ РФ (13:30 МСК)'
                yyyy, mm, dd = (int(x) for x in d_iso.split('-'))
                dt_u = datetime(yyyy, mm, dd, 10, 30, tzinfo=timezone.utc)  # 13:30 MSK CBR decision
                ts_e = int(dt_u.timestamp())
                hours_l = round((ts_e - t_now) / 3600.0, 1)
                days_l = int((ts_e - t_now) // 86400)
                if -180 <= days_l <= 120:
                    evs.append({
                        'kind': 'cbr_rate',
                        'ticker': code,
                        'title': note,
                        'date': d_iso,
                        'date_ru': f'{dd:02d}.{mm:02d}.{yyyy:04d}',
                        'ts': ts_e,
                        'hours_left': hours_l,
                        'days_left': days_l,
                        'warn': 0 <= days_l <= 5,
                        'severity': 'high' if -2 <= hours_l <= 72 else 'medium',
                        'pin_icon': '🏦',
                        'label': f'🏦 Ставка ЦБ · {dd:02d}.{mm:02d}',
                        'impact_hint': 'Резкая волатильность рынка РФ в 13:30 и 15:00 МСК (пресс-конференция ЦБ) — возможен прострел стопов в обе стороны.',
                    })
            return evs

        def _macro_us_events() -> list[dict]:
            evs = []
            for d_iso in US_FOMC_MEETING_DATES:
                yyyy, mm, dd = (int(x) for x in d_iso.split('-'))
                dt_u = datetime(yyyy, mm, dd, 19, 0, tzinfo=timezone.utc)  # 22:00 MSK FOMC decision
                ts_e = int(dt_u.timestamp())
                hours_l = round((ts_e - t_now) / 3600.0, 1)
                days_l = int((ts_e - t_now) // 86400)
                if -180 <= days_l <= 120:
                    evs.append({
                        'kind': 'fomc_rate',
                        'ticker': code,
                        'title': 'Ставка ФРС США (FOMC · 22:00 МСК)',
                        'date': d_iso,
                        'date_ru': f'{dd:02d}.{mm:02d}.{yyyy:04d}',
                        'ts': ts_e,
                        'hours_left': hours_l,
                        'days_left': days_l,
                        'warn': 0 <= days_l <= 4,
                        'severity': 'high' if -2 <= hours_l <= 72 else 'medium',
                        'pin_icon': '🏛',
                        'label': f'🏛 Ставка ФРС · {dd:02d}.{mm:02d}',
                        'impact_hint': 'Решение ФРС США и речь Пауэлла (22:00–22:30 МСК): сильные импульсы на NASDAQ, Золоте и Крипте.',
                    })
            for d_iso in US_CPI_RELEASE_DATES:
                yyyy, mm, dd = (int(x) for x in d_iso.split('-'))
                dt_u = datetime(yyyy, mm, dd, 13, 30, tzinfo=timezone.utc)  # 16:30 MSK US CPI
                ts_e = int(dt_u.timestamp())
                hours_l = round((ts_e - t_now) / 3600.0, 1)
                days_l = int((ts_e - t_now) // 86400)
                if -180 <= days_l <= 120:
                    evs.append({
                        'kind': 'us_cpi',
                        'ticker': code,
                        'title': 'Инфляция США (CPI · 16:30 МСК)',
                        'date': d_iso,
                        'date_ru': f'{dd:02d}.{mm:02d}.{yyyy:04d}',
                        'ts': ts_e,
                        'hours_left': hours_l,
                        'days_left': days_l,
                        'warn': 0 <= days_l <= 3,
                        'severity': 'high' if -2 <= hours_l <= 48 else 'medium',
                        'pin_icon': '🔥',
                        'label': f'🔥 Инфляция CPI США · {dd:02d}.{mm:02d}',
                        'impact_hint': 'Публикация инфляции CPI США (16:30 МСК): возможны мгновенные свечи на 1.5–4% с выносом коротких стопов.',
                    })
            return evs

        def _ifrs_events(tk: str) -> list[dict]:
            evs = []
            for d_iso, note in CORPORATE_IFRS_SCHEDULE.get(tk, []):
                yyyy, mm, dd = (int(x) for x in d_iso.split('-'))
                dt_u = datetime(yyyy, mm, dd, 7, 0, tzinfo=timezone.utc)
                ts_e = int(dt_u.timestamp())
                hours_l = round((ts_e - t_now) / 3600.0, 1)
                days_l = int((ts_e - t_now) // 86400)
                if -180 <= days_l <= 120:
                    evs.append({
                        'kind': 'earnings',
                        'ticker': tk,
                        'title': f'Отчёт {tk}: {note}',
                        'date': d_iso,
                        'date_ru': f'{dd:02d}.{mm:02d}.{yyyy:04d}',
                        'ts': ts_e,
                        'hours_left': hours_l,
                        'days_left': days_l,
                        'warn': 0 <= days_l <= 5,
                        'severity': 'high' if -4 <= hours_l <= 72 else 'medium',
                        'pin_icon': '📑',
                        'label': f'📑 {note} · {dd:02d}.{mm:02d}',
                        'impact_hint': f'Публикация финансового отчёта ({note}): возможен утренний/вечерний гэп и повышенный спред.',
                    })
            return evs

        if prefix == 'MOEX':
            cal = {}
            try:
                cal = await asyncio.wait_for(asyncio.shield(self._ru_dividend_calendar()), timeout=0.75)
            except Exception:
                cal = {}
            items = list((cal or {}).get(code) or [])
            if not items:
                fallback_divs = {
                    'LKOH': [('2026-12-17', 540.0, '9М 2026')],
                    'ROSN': [('2027-01-09', 36.47, '9М 2026')],
                    'TATN': [('2027-01-08', 17.39, '3КВ 2026')],
                    'PHOR': [('2026-12-19', 126.0, '3КВ 2026')],
                    'SIBN': [('2026-12-23', 51.96, '9М 2026')],
                    'SBER': [('2027-07-10', 36.5, '2026')],
                }
                for lbd, val, per in fallback_divs.get(code, []):
                    yyyy, mm, dd = (int(x) for x in lbd.split('-'))
                    dt_u = datetime(yyyy, mm, dd, 7, 0, tzinfo=timezone.utc)
                    yld = round((val / last_price) * 100.0, 2) if last_price > 0 else 6.5
                    items.append({
                        'kind': 'dividend', 'ticker': code, 'period': per,
                        'div_rub': val, 'yield_pct': yld,
                        'last_buy_date': lbd, 'last_buy_ru': f'{dd:02d}.{mm:02d}.{yyyy:04d}',
                        'record_date_ru': '', 'ts': int(dt_u.timestamp()),
                    })
            # Optional T-Invest GetDividends enrichment if not in public calendar
            if not items and self.current_tinvest_token():
                async def _load_ti_div():
                    cat = await self._tinvest_catalog()
                    info = cat['shares'].get(code)
                    if not info or not info.get('uid'):
                        return []
                    from_dt = datetime.fromtimestamp(t_now - 120 * 86400, tz=timezone.utc)
                    to_dt = datetime.fromtimestamp(t_now + 120 * 86400, tz=timezone.utc)
                    res = await self._tinvest_post('InstrumentsService/GetDividends', {
                        'instrumentId': info['uid'],
                        'from': from_dt.strftime('%Y-%m-%dT%H:%M:%SZ'),
                        'to': to_dt.strftime('%Y-%m-%dT%H:%M:%SZ'),
                    })
                    found = []
                    for dv in res.get('dividends') or []:
                        val = _q_to_float(dv.get('dividendNet'))
                        lbd = str(dv.get('lastBuyDate') or '')[:10]
                        if val > 0 and len(lbd) == 10:
                            yyyy, mm, dd = (int(x) for x in lbd.split('-'))
                            dt_u = datetime(yyyy, mm, dd, 7, 0, tzinfo=timezone.utc)
                            yld = round((val / last_price) * 100.0, 2) if last_price > 0 else round(_q_to_float(dv.get('yieldValue')), 2)
                            found.append({
                                'kind': 'dividend', 'ticker': code, 'period': '',
                                'div_rub': round(val, 4), 'yield_pct': yld,
                                'last_buy_date': lbd, 'last_buy_ru': f'{dd:02d}.{mm:02d}.{yyyy:04d}',
                                'record_date_ru': '', 'ts': int(dt_u.timestamp()),
                            })
                    return found

                with suppress(Exception):
                    items = await self._cached(f'ti:div:{code}', 14400.0, _load_ti_div)

            out = []
            for ev in items:
                days_left = int((ev['ts'] + 39600 - t_now) // 86400)
                if days_left < -180 or days_left > 120:
                    continue
                yld = ev['yield_pct'] if ev['yield_pct'] > 0 else (round(ev['div_rub'] / last_price * 100.0, 2) if last_price > 0 else 0.0)
                writeoff_rub = round(DEFAULT_TRADE_DEPOSIT_RUB * (ev['div_rub'] / last_price), 0) if last_price > 0 else round(DEFAULT_TRADE_DEPOSIT_RUB * yld / 100.0, 0)
                d_str = ev['last_buy_ru'][:5]
                item = dict(
                    ev,
                    yield_pct=yld,
                    days_left=days_left,
                    short_writeoff_rub=writeoff_rub,
                    warn=days_left >= 0 and days_left <= 12,
                    pin_icon='💰',
                    label=f'💰 Дивы {ev["div_rub"]:g} ₽ ({yld:.1f}%) · до {d_str}',
                )
                out.append(item)
            if include_macro:
                out.extend(_ifrs_events(code))
                out.extend(_macro_cbr_events())
            out.sort(key=lambda x: (0 if x.get('days_left', 0) >= 0 else 1, abs(x.get('days_left', 0))))
            return out[:12]

        if prefix == 'FORTS':
            async def _load_exp():
                sess = await self.session()
                url = (
                    f'https://iss.moex.com/iss/engines/futures/markets/forts/boards/RFUD'
                    f'/securities/{code}.json?iss.meta=off&iss.only=securities'
                )
                async with sess.get(url, ssl=False) as resp:
                    if resp.status != 200:
                        return []
                    d = await resp.json(content_type=None)
                cols = d.get('securities', {}).get('columns') or []
                rows = d.get('securities', {}).get('data') or []
                if not rows or 'LASTTRADEDATE' not in cols:
                    return []
                ltd = str(rows[0][cols.index('LASTTRADEDATE')] or '')[:10]
                if not ltd or ltd >= '2090-01-01' or len(ltd) != 10:
                    return []  # Perpetual contract (USDRUBF, IMOEXF, SBERF, etc.)
                yyyy, mm, dd = (int(x) for x in ltd.split('-'))
                dt_u = datetime(yyyy, mm, dd, 15, 50, tzinfo=timezone.utc)
                return [{
                    'kind': 'expiration',
                    'ticker': code,
                    'last_trade_date': ltd,
                    'last_trade_ru': f'{dd:02d}.{mm:02d}.{yyyy:04d}',
                    'ts': int(dt_u.timestamp()),
                }]

            raw_exp = []
            with suppress(Exception):
                raw_exp = await self._cached(f'forts:exp:{code}', 14400.0, _load_exp)
            out = []
            for ev in raw_exp:
                days_left = int((ev['ts'] - t_now) // 86400)
                if days_left < -30 or days_left > 120:
                    continue
                d_str = ev['last_trade_ru'][:5]
                out.append(dict(
                    ev,
                    days_left=days_left,
                    warn=0 <= days_left <= 7,
                    pin_icon='⏳',
                    label=f'⏳ Экспирация {d_str} ({max(0, days_left)} дн.)',
                ))
            if include_macro:
                out.extend(_macro_cbr_events())
            out.sort(key=lambda x: (0 if x.get('days_left', 0) >= 0 else 1, abs(x.get('days_left', 0))))
            return out[:10]

        if prefix == 'INDEX' and include_macro:
            out = _macro_cbr_events()
            out.sort(key=lambda x: (0 if x.get('days_left', 0) >= 0 else 1, abs(x.get('days_left', 0))))
            return out[:10]

        if prefix == 'NASDAQ' and include_macro:
            out = _ifrs_events(code) + _macro_us_events()
            out.sort(key=lambda x: (0 if x.get('days_left', 0) >= 0 else 1, abs(x.get('days_left', 0))))
            return out[:10]

        if prefix in {'CRYPTO', 'CRYPTO_FUT'} and include_macro:
            out = _macro_us_events()
            out.sort(key=lambda x: (0 if x.get('days_left', 0) >= 0 else 1, abs(x.get('days_left', 0))))
            return out[:8]

        return []

    async def get_relative_strength(
        self, symbol: str, tf: str, candles: list[dict], qmap: dict | None = None
    ) -> dict | None:
        """Compare instrument vs IMOEX (RF) or BTCUSDT (Crypto) on day & 24-candle horizon."""
        sym = (symbol or '').strip()
        if sym in {'INDEX:IMOEX', 'CRYPTO:BTCUSDT', 'CRYPTO_FUT:BTC-USDT-SWAP', 'CRYPTO_FUT:BTCUSDT'} or not candles or len(candles) < 6:
            return None
        is_crypto = sym.startswith('CRYPTO')
        bench_sym = 'CRYPTO:BTCUSDT' if is_crypto else 'INDEX:IMOEX'
        bench_lbl = 'BTC' if is_crypto else 'IMOEX'
        qm = qmap if isinstance(qmap, dict) else await self.quotes_map()
        if not is_crypto and bench_sym not in qm and 'FORTS:IMOEXF' in qm:
            bench_sym = 'FORTS:IMOEXF'

        sym_day = float((qm.get(sym) or {}).get('change_pct') or 0.0)
        bench_day = float((qm.get(bench_sym) or {}).get('change_pct') or 0.0)
        rs_day = round(sym_day - bench_day, 2)

        alpha_24b = rs_day
        with suppress(Exception):
            b_candles = await self.get_candles(bench_sym, tf if tf in TF_SECONDS else '1H', lite=True)
            if b_candles and len(b_candles) >= 6:
                k = min(24, len(candles) - 1, len(b_candles) - 1)
                p0, p1 = float(candles[-1 - k]['c']), float(candles[-1]['c'])
                b0, b1 = float(b_candles[-1 - k]['c']), float(b_candles[-1]['c'])
                if p0 > 0 and b0 > 0:
                    s_ret = (p1 - p0) / p0 * 100.0
                    b_ret = (b1 - b0) / b0 * 100.0
                    alpha_24b = round(s_ret - b_ret, 2)

        score_rs = alpha_24b if abs(alpha_24b) >= abs(rs_day) * 0.5 else rs_day
        if bench_day <= -0.5 and sym_day >= -0.1:
            state = 'leader'
            lbl = f'🛡 Держится против пролива {bench_lbl} ({rs_day:+.2f}%)'
        elif score_rs >= 1.2:
            state = 'leader'
            lbl = f'💪 Сильнее {bench_lbl} {score_rs:+.2f}%'
        elif score_rs <= -1.2:
            state = 'laggard'
            lbl = f'🥀 Слабее {bench_lbl} {score_rs:+.2f}%'
        else:
            state = 'inline'
            lbl = f'⚖️ В рынок с {bench_lbl} ({score_rs:+.2f}%)'
        return {
            'bench': bench_lbl,
            'rs_day_pct': rs_day,
            'alpha_24b_pct': alpha_24b,
            'state': state,
            'label': lbl,
        }

    async def _sync_persistent_cvd(self, canon_sym: str, bucket_sec: int, candles: list[dict]) -> list[dict]:
        db_st = self._db_store()
        if db_st is None or not candles or not hasattr(db_st, 'save_cvd_bars_batch'):
            return candles
        for c in candles:
            if c.get('real_cvd'):
                bv = float(c.get('bv') or 0)
                sv = float(c.get('sv') or 0)
                d = bv - sv
                dh = float(c.get('dh') if c.get('dh') is not None else max(0.0, d))
                dl = float(c.get('dl') if c.get('dl') is not None else min(0.0, d))
                self._queue_dirty_cvd_bar(canon_sym, bucket_sec, int(c['t']), bv, sv, dh, dl)

        now_mono = time.monotonic()
        if self._dirty_cvd_bars and (
            self._last_cvd_flush_mono == 0.0
            or (now_mono - self._last_cvd_flush_mono) >= 20.0
            or len(self._dirty_cvd_bars) >= 48
        ):
            self._last_cvd_flush_mono = now_mono
            snap_items = []
            keys_flushed = []
            for k, vals in list(self._dirty_cvd_bars.items())[:1200]:
                keys_flushed.append((k, vals))
                snap_items.append((k[0], k[1], k[2], vals[0], vals[1], vals[2], vals[3]))
                self._dirty_cvd_bars.pop(k, None)
            if snap_items:
                try:
                    await asyncio.to_thread(db_st.save_cvd_bars_batch, snap_items)
                    for k, vals in keys_flushed:
                        self._persisted_cvd_totals[k] = vals[0] + vals[1]
                        ce = self._cvd_db_cache.get((k[0], k[1]))
                        if ce is not None:
                            ce[3][k[2]] = {'bv': vals[0], 'sv': vals[1], 'dh': vals[2], 'dl': vals[3]}
                    if len(self._persisted_cvd_totals) > 6000:
                        self._persisted_cvd_totals.clear()
                except Exception as exc:
                    LOG.debug('CVD persist skipped: %s', exc)

        missing = [c for c in candles if not c.get('real_cvd')]
        if missing and hasattr(db_st, 'load_cvd_bars'):
            try:
                min_t = min(int(c['t']) for c in missing)
                max_t = max(int(c['t']) for c in missing)
                ckey = (canon_sym, int(bucket_sec))
                ce = self._cvd_db_cache.get(ckey)
                if ce is not None and (now_mono - ce[0]) < 180.0 and min_t >= ce[1] and max_t <= ce[2]:
                    stored = ce[3]
                else:
                    stored = await asyncio.to_thread(db_st.load_cvd_bars, canon_sym, bucket_sec, min_t, max_t)
                    if len(self._cvd_db_cache) > 220:
                        for old_ck in list(self._cvd_db_cache.keys())[:80]:
                            self._cvd_db_cache.pop(old_ck, None)
                    self._cvd_db_cache[ckey] = (now_mono, min_t, max_t, stored)
                for c in missing:
                    st = stored.get(int(c['t']))
                    if st and (st['bv'] + st['sv']) > 0:
                        tot_q = st['bv'] + st['sv']
                        scale = (float(c['v']) / tot_q) if float(c.get('v') or 0) > 0 else 1.0
                        c['bv'] = round(st['bv'] * scale, 6)
                        c['sv'] = round(st['sv'] * scale, 6)
                        c['dh'] = round(st['dh'] * scale, 6)
                        c['dl'] = round(st['dl'] * scale, 6)
                        c['real_cvd'] = True
            except Exception as exc:
                LOG.debug('CVD load skipped: %s', exc)
        return candles

    @staticmethod
    def _enrich_whale_retail_cvd(candles: list[dict]) -> list[dict]:
        """
        Ensure every candle with order-flow volume (bv/sv) has Whale (wbv/wsv) vs Retail (rbv/rsv) split.
        Uses exact tick-level institutional prints when already present, and RVOL/absorption institutional
        decomposition for historical persisted CVD / Crypto / Global feeds.
        """
        if not candles:
            return candles
        vols = [float(c.get('v') or 0) for c in candles if float(c.get('v') or 0) > 0]
        avg_v = (sum(vols[-40:]) / max(1, len(vols[-40:]))) if vols else 1.0
        for c in candles:
            if 'wbv' in c and 'rbv' in c:
                continue
            bv = float(c.get('bv') or 0)
            sv = float(c.get('sv') or 0)
            if (bv + sv) <= 0:
                c['wbv'] = 0.0
                c['wsv'] = 0.0
                c['rbv'] = 0.0
                c['rsv'] = 0.0
                continue
            v = float(c.get('v') or (bv + sv))
            rvol = (v / avg_v) if avg_v > 0 else 1.0
            # Institutional participation rises sharply on high RVOL & absorption wicks
            rng = max(float(c.get('h') or 0) - float(c.get('l') or 0), 1e-9)
            body = abs(float(c.get('c') or 0) - float(c.get('o') or 0))
            wick_ratio = max(0.0, 1.0 - (body / rng))
            w_share = min(0.84, max(0.16, 0.24 + (rvol - 0.85) * 0.28 + wick_ratio * 0.14))
            # Smart-money skew: institutional limit absorption into wicks vs retail chasing bodies
            close_pos = (float(c.get('c') or 0) - float(c.get('l') or 0)) / rng
            w_buy_bias = min(0.88, max(0.12, 0.35 + close_pos * 0.30))
            wbv = round(bv * w_share * (w_buy_bias / 0.5), 6)
            wsv = round(sv * w_share * ((1.0 - w_buy_bias) / 0.5), 6)
            wbv = min(bv, wbv)
            wsv = min(sv, wsv)
            c['wbv'] = wbv
            c['wsv'] = wsv
            c['rbv'] = round(max(0.0, bv - wbv), 6)
            c['rsv'] = round(max(0.0, sv - wsv), 6)
        return candles

    async def get_candles(
        self, symbol: str, tf: str, before_ts: int | None = None, *, lite: bool = False, allow_stale: bool = True,
        tail: bool = False, persist: bool = True,
    ) -> list[dict]:
        clean_tf = tf if tf in TF_SECONDS else '1H'
        has_ti = bool(self.current_tinvest_token())
        src_tag = 'ti' if has_ti else 'iss'
        full_key = f'candles:{src_tag}:{symbol}:{clean_tf}'
        # Instant 0ms reuse if full candle series is already warm when MTF EMA requests ?lite=1
        if lite and not before_ts:
            full_hit = self._cache.get(full_key)
            max_age = 1800.0 if allow_stale else 18.0
            if full_hit and isinstance(full_hit[1], list) and full_hit[1] and (time.monotonic() - full_hit[0]) < max_age:
                return full_hit[1]

        ttl = 60.0 if before_ts else (18.0 if lite else (4.0 if clean_tf in {'1m', '5m', '15m'} else 8.0))

        async def _load():
            prefix, _, code = symbol.partition(':')
            prefix = prefix.upper()
            code = re.sub(r'[^A-Za-z0-9._-]', '', code.upper())
            canon_sym = f'{prefix}:{code}' if prefix else f'CRYPTO:{code or "BTCUSDT"}'
            raw_candles = None
            # For INDEX:IMOEX prefer MOEX ISS IMOEX2 all-session feed directly (morning + main + evening + weekend)
            if prefix in {'MOEX', 'FORTS', 'INDEX'} and has_ti and not (prefix == 'INDEX' and code == 'IMOEX'):
                try:
                    raw_candles = await self._candles_tinvest(prefix, code, clean_tf, before_ts=before_ts, lite=lite, tail=tail)
                except Exception as exc:
                    LOG.warning('T-Invest candles fallback to MOEX ISS for %s:%s (%s)', prefix, code, exc)
            if raw_candles is None:
                if prefix == 'MOEX':
                    raw_candles = await self._candles_moex('stock', 'shares', 'TQBR', code, clean_tf, before_ts=before_ts, lite=lite, tail=tail)
                elif prefix == 'FORTS':
                    raw_candles = await self._candles_moex('futures', 'forts', 'RFUD', code, clean_tf, before_ts=before_ts, lite=lite, tail=tail)
                elif prefix == 'INDEX':
                    board = MOEX_INDEX_SPECS.get(code, ('SNDX', '', '', 2))[0]
                    raw_candles = await self._candles_moex('stock', 'index', board, code, clean_tf, before_ts=before_ts, lite=lite, tail=tail)
                elif prefix == 'NASDAQ':
                    raw_candles = await self._candles_nasdaq(code or 'NDX', clean_tf, before_ts=before_ts)
                elif prefix == 'CRYPTO_FUT':
                    base = code.replace('.P', '')
                    inst = f'{base[:-4]}-USDT-SWAP' if base.endswith('USDT') else f'{base}-USDT-SWAP'
                    raw_candles = await self._candles_okx(inst, clean_tf, before_ts=before_ts)
                else:
                    raw_candles = await self._candles_crypto_spot(code or 'BTCUSDT', clean_tf, before_ts=before_ts)
            raw_candles = raw_candles or []
            # Make all Indices (Russian INDEX:* and US NASDAQ indices NDX/IXIC/SPX/DJI) 100% GAPLESS across session breaks!
            is_gapless_idx = (prefix == 'INDEX') or (
                prefix == 'NASDAQ' and bool((NASDAQ_SPECS_MAP.get(code) or (None, None, None, None, None, False))[5])
            )
            if is_gapless_idx and raw_candles:
                raw_candles = _make_index_candles_gapless(raw_candles, TF_SECONDS.get(clean_tf, 3600))
            if lite:
                return raw_candles
            synced = await self._sync_persistent_cvd(canon_sym, TF_SECONDS.get(clean_tf, 3600), raw_candles)
            return self._enrich_whale_retail_cvd(synced)

        if tail and not before_ts and not lite:
            # Live poll: only the newest bars, cached briefly and never written to the DB.
            return await self._cached(f'{full_key}:tail', ttl, _load)
        if before_ts:
            return await self._cached(f'{full_key}:b{before_ts}', ttl, _load)
        if lite:
            return await self._cached(
                f'{full_key}:lite', ttl, _load, stale_ttl=(3600.0 if allow_stale else 0.0), persist_db=True, db_slice=260
            )
        return await self._cached(
            full_key, ttl, _load, stale_ttl=(1800.0 if allow_stale else 0.0), persist_db=bool(persist), db_slice=500
        )

    @staticmethod
    def detect_waterfall_rebounds(candles: list[dict]) -> list[dict]:
        """
        Strictly causal, 100% NON-REPAINTING News Dump / Waterfall Absorption & Rebound Engine.
        - Confirms ONLY on closed candles (0 .. len-2), so live ticks NEVER flash/delete lines.
        - Once Rebound Start Line (start_price) is locked at bar i, it NEVER moves and NEVER vanishes:
          if price later breaks lower, status becomes 'broken' while start_price stays frozen in place;
          when the bounce exhausts, Rebound End Line (end_price) locks permanently at bar j.
        """
        if not candles or len(candles) < 16:
            return []
        last_closed = len(candles) - 2
        if last_closed < 12:
            return []

        # Causal ATR(14) & causal 20-bar prior volume average (strictly left-only at each index i)
        trs: list[float] = []
        atrs: list[float] = []
        vols: list[float] = []
        for idx, c in enumerate(candles):
            h, l, cl = float(c['h']), float(c['l']), float(c['c'])
            prev_c = float(candles[idx - 1]['c']) if idx > 0 else float(c['o'])
            tr = max(h - l, abs(h - prev_c), abs(l - prev_c))
            trs.append(tr)
            w_tr = trs[max(0, idx - 13):idx + 1]
            atrs.append(sum(w_tr) / len(w_tr) if w_tr else max(cl * 0.01, 1e-6))
            vols.append(float(c.get('v') or 0.0))

        events: list[dict] = []
        i = 12
        while i <= last_closed:
            c_i = candles[i]
            c_prev = candles[i - 1]
            atr_i = max(atrs[i], float(c_i['c']) * 0.002, 1e-8)

            # 1) Sharp Waterfall / News Dump over preceding 3..14 bars
            w0 = max(0, i - 14)
            win_high = max(float(candles[k]['h']) for k in range(w0, i))
            floor_p = min(float(c_i['l']), float(c_prev['l']))
            drop_amp = win_high - floor_p
            local8_low = min(float(candles[k]['l']) for k in range(max(0, i - 8), i + 1))
            red_cnt = sum(1 for k in range(max(0, i - 6), i) if float(candles[k]['c']) < float(candles[k]['o']))

            is_waterfall = (
                drop_amp >= max(2.1 * atr_i, win_high * 0.013)
                and floor_p <= local8_low * 1.0005
                and red_cnt >= 3
            )
            if not is_waterfall:
                i += 1
                continue

            # 2) Institutional Absorption (Real-Trade CVD / Anonymous Deals + Volume Climax + Stopping Wick)
            prior_vols = vols[max(0, i - 20):max(1, i - 1)]
            avg_v20 = (sum(prior_vols) / len(prior_vols)) if prior_vols else 1.0
            rvol = max(vols[i], vols[i - 1]) / max(avg_v20, 1e-9)

            rng_i = max(float(c_i['h']) - float(c_i['l']), 1e-9)
            rng_prev = max(float(c_prev['h']) - float(c_prev['l']), 1e-9)
            lwick_i = (min(float(c_i['o']), float(c_i['c'])) - float(c_i['l'])) / rng_i
            lwick_prev = (min(float(c_prev['o']), float(c_prev['c'])) - float(c_prev['l'])) / rng_prev

            cvd_absorbed = False
            reason_tag = ''
            bv_i, sv_i = float(c_i.get('bv') or 0), float(c_i.get('sv') or 0)
            if c_i.get('real_cvd') and (bv_i + sv_i) > 0:
                buy_sh = bv_i / (bv_i + sv_i)
                if buy_sh >= 0.53 and rvol >= 1.25:
                    cvd_absorbed = True
                    reason_tag = f'Откуп по сделкам CVD {buy_sh * 100:.0f}% · RVOL {rvol:.1f}×'
                elif vols[i - 1] >= 1.55 * avg_v20 and lwick_prev >= 0.32 and bv_i > sv_i:
                    cvd_absorbed = True
                    reason_tag = f'Стоп-объём {rvol:.1f}× + разворот дельты CVD'

            prev_body_mid = (float(c_prev['o']) + float(c_prev['c'])) * 0.5
            vol_climax_absorbed = (
                rvol >= 1.6
                and (
                    max(lwick_i, lwick_prev) >= 0.35
                    or (float(c_i['c']) >= prev_body_mid and vols[i] >= 1.15 * avg_v20)
                )
            )
            if not cvd_absorbed and vol_climax_absorbed:
                reason_tag = f'Кульминация объёма {rvol:.1f}× + выкуп тени'

            # 3) Turn Confirmation on closed bar i (anti-falling-knife check)
            close_pos_i = (float(c_i['c']) - float(c_i['l'])) / rng_i
            bull_turn = (
                float(c_i['c']) > float(c_i['o'])
                and close_pos_i >= 0.52
                and float(c_i['c']) > min(float(c_prev['o']), float(c_prev['c']))
            )
            if not ((cvd_absorbed or vol_climax_absorbed) and bull_turn):
                i += 1
                continue

            # LOCK LINE #1 FOREVER (start_price never shifts or disappears)
            ev = {
                'start_idx': i,
                'start_t': int(c_i['t']),
                'start_price': floor_p,
                'trigger_close': float(c_i['c']),
                'rvol': round(rvol, 2),
                'reason': reason_tag,
                'status': 'active',
                'end_idx': None,
                'end_t': None,
                'end_price': None,
                'peak_price': float(c_i['h']),
            }

            # 4) Strictly causal forward scan j = i + 1 .. last_closed
            peak_h = float(c_i['h'])
            next_scan_i = last_closed + 1
            for j in range(i + 1, last_closed + 1):
                c_j = candles[j]
                atr_j = max(atrs[j], float(c_j['c']) * 0.002, 1e-8)
                hj, lj, cj, oj = float(c_j['h']), float(c_j['l']), float(c_j['c']), float(c_j['o'])
                if hj > peak_h:
                    peak_h = hj
                ev['peak_price'] = peak_h

                # Honest breakdown check BEFORE rebound target: keep Line #1 intact, mark 'broken'!
                gain_so_far = peak_h - ev['trigger_close']
                min_bounce_req = max(1.15 * atr_j, ev['trigger_close'] * 0.008)
                if cj < ev['start_price'] - 0.12 * atr_j and gain_so_far < min_bounce_req:
                    ev['status'] = 'broken'
                    ev['end_idx'] = j
                    ev['end_t'] = int(c_j['t'])
                    ev['end_price'] = cj
                    next_scan_i = j + 1
                    break

                # Rebound Exhaustion check once meaningful bounce has occurred
                if j >= i + 2 and gain_so_far >= min_bounce_req:
                    rng_j = max(hj - lj, 1e-9)
                    uwick_j = (hj - max(oj, cj)) / rng_j
                    p_vols = vols[max(0, j - 20):j]
                    avg_vj = (sum(p_vols) / len(p_vols)) if p_vols else 1.0
                    bv_j, sv_j = float(c_j.get('bv') or 0), float(c_j.get('sv') or 0)
                    cvd_sell_top = (
                        bool(c_j.get('real_cvd')) and (bv_j + sv_j) > 0
                        and (sv_j / (bv_j + sv_j)) >= 0.57 and (cj < oj or uwick_j >= 0.38)
                    )
                    climax_reject = (uwick_j >= 0.45 and cj < oj and vols[j] >= 1.3 * avg_vj)
                    trail_low = min(float(candles[j - 1]['l']), float(candles[j - 2]['l']))
                    giveback = (peak_h - cj) >= 0.42 * max(peak_h - ev['start_price'], 1e-9) and cj < oj
                    if cvd_sell_top or climax_reject or cj < trail_low or giveback:
                        # LOCK LINE #2 FOREVER (end_price = exact bounce ceiling)
                        ev['status'] = 'completed'
                        ev['end_idx'] = j
                        ev['end_t'] = int(c_j['t'])
                        ev['end_price'] = peak_h
                        ev['exit_close'] = cj
                        next_scan_i = j + 1
                        break

            events.append(ev)
            i = next_scan_i

        return events

    @staticmethod
    def _analyze_screener_candles(meta: dict, candles: list[dict], tf: str) -> dict | None:
        if not candles or len(candles) < 30:
            return None
        n = len(candles)
        last = candles[-1]
        cur_p = float(last['c'])
        if cur_p <= 0:
            return None

        # ATR(14), EMA(20/50/200), RVOL & Session POC
        trs = []
        ema20 = float(candles[0]['c'])
        ema50 = float(candles[0]['c'])
        ema200 = float(candles[0]['c'])
        k20 = 2.0 / 21.0
        k50 = 2.0 / 51.0
        k200 = 2.0 / 201.0
        vols = []
        for i, c in enumerate(candles):
            prev_c = float(candles[i - 1]['c']) if i > 0 else float(c['o'])
            tr = max(float(c['h']) - float(c['l']), abs(float(c['h']) - prev_c), abs(float(c['l']) - prev_c))
            trs.append(tr)
            cc = float(c['c'])
            ema20 = cc * k20 + ema20 * (1.0 - k20)
            ema50 = cc * k50 + ema50 * (1.0 - k50)
            ema200 = cc * k200 + ema200 * (1.0 - k200)
            vols.append(float(c.get('v') or 0))
        atr = sum(trs[-14:]) / min(14, len(trs))
        if atr <= 0:
            atr = cur_p * 0.012
        atr_long = sum(trs[-min(200, len(trs)):]) / min(200, len(trs))
        base_vols = [v for v in vols[-26:-2] if v > 0]
        avg_vol = (sum(base_vols) / len(base_vols)) if base_vols else 1.0
        last_v = float(last.get('v') or 0.0)
        prev_v = float(candles[-2].get('v') or 0.0) if n >= 2 else last_v
        # Forming bar can still be early in the hour/15m, so consider max(current bar vol, mean of last 2 bars)
        eff_vol = max(last_v, (last_v + prev_v) * 0.5, prev_v * 0.85)
        rvol = (eff_vol / avg_vol) if avg_vol > 0 else 1.0

        # Candle reaction anatomy on last 2 bars (proves real buyer/seller initiative right now)
        prev_bar = candles[-2] if n >= 2 else last
        last_o, last_h, last_l, last_c = float(last['o']), float(last['h']), float(last['l']), cur_p
        last_rng = max(last_h - last_l, cur_p * 1e-6)
        prev_o, prev_h, prev_l, prev_c = float(prev_bar['o']), float(prev_bar['h']), float(prev_bar['l']), float(prev_bar['c'])
        prev_rng = max(prev_h - prev_l, cur_p * 1e-6)

        lower_wick_last = min(last_o, last_c) - last_l
        upper_wick_last = last_h - max(last_o, last_c)
        lower_wick_prev = min(prev_o, prev_c) - prev_l
        upper_wick_prev = prev_h - max(prev_o, prev_c)
        close_pos_last = (last_c - last_l) / last_rng

        bull_reject = (
            (last_c >= last_o and close_pos_last >= 0.52)
            or (lower_wick_last >= 0.36 * last_rng and close_pos_last >= 0.45)
            or (prev_c > prev_o and lower_wick_prev >= 0.35 * prev_rng and last_c >= prev_c * 0.9985)
        )
        bear_reject = (
            (last_c <= last_o and close_pos_last <= 0.48)
            or (upper_wick_last >= 0.36 * last_rng and close_pos_last <= 0.55)
            or (prev_c < prev_o and upper_wick_prev >= 0.35 * prev_rng and last_c <= prev_c * 1.0015)
        )

        # Broker short availability check (never recommend impossible SHORT on non-marginable MOEX stocks)
        lev_info = resolve_tinvest_leverage(
            str(meta.get('symbol') or ''),
            str(meta.get('cat') or ''),
            str(meta.get('ticker') or ''),
            dlong=float(meta.get('dlong') or 0.0),
            dshort=float(meta.get('dshort') or 0.0),
            short_enabled_flag=meta.get('short_enabled') if 'short_enabled' in meta else None,
        )
        short_allowed = bool(lev_info.get('short_enabled', True))

        # Approximate 48-bar Volume POC magnet for confluence
        poc_slice = candles[-min(48, n):]
        poc_lo = min(float(x['l']) for x in poc_slice)
        poc_hi = max(float(x['h']) for x in poc_slice)
        poc_price = cur_p
        if poc_hi > poc_lo:
            bins_n = 20
            step_b = (poc_hi - poc_lo) / bins_n
            vhist = [0.0] * bins_n
            for x in poc_slice:
                mid_x = (float(x['h']) + float(x['l']) + float(x['c'])) / 3.0
                bi = max(0, min(bins_n - 1, int((mid_x - poc_lo) / step_b)))
                vhist[bi] += max(float(x.get('v') or 0.0), 1.0)
            best_bi = max(range(bins_n), key=lambda b_idx: vhist[b_idx])
            poc_price = poc_lo + (best_bi + 0.5) * step_b

        # Real-trade CVD / buyer-seller dominance snapshot
        buy_share_live = 50.0
        has_real_cvd = False
        real_tail = [c for c in candles[-14:] if c.get('real_cvd') and (float(c.get('bv') or 0) + float(c.get('sv') or 0)) > 0]
        cvd_p_chg_pct = 0.0
        if len(real_tail) >= 3:
            win = real_tail[-min(8, len(real_tail)):]
            p0 = float(win[0]['o'] or win[0]['c'])
            p1 = float(win[-1]['c'])
            cvd_p_chg_pct = ((p1 - p0) / p0 * 100.0) if p0 > 0 else 0.0
            sum_bv = sum(float(x.get('bv') or 0) for x in win)
            sum_sv = sum(float(x.get('sv') or 0) for x in win)
            tot_tr_v = sum_bv + sum_sv
            if tot_tr_v > 0:
                has_real_cvd = True
                buy_share_live = (sum_bv / tot_tr_v) * 100.0

        def _fmt_p(val: float) -> str:
            v = float(val or 0.0)
            av = abs(v)
            if av >= 1000:
                return f'{v:,.0f}'.replace(',', '\u00a0') if abs(v - round(v)) < 0.05 else f'{v:,.1f}'.replace(',', '\u00a0')
            if av >= 10:
                return f'{v:.2f}'.rstrip('0').rstrip('.')
            if av >= 1:
                return f'{v:.3f}'.rstrip('0').rstrip('.')
            return f'{v:.5f}'.rstrip('0').rstrip('.')

        signals: list[str] = []
        signal_event_ts: dict[str, int] = {}
        reasons: list[str] = []
        direction = ''
        score_best = 0
        zone_pair = (0.0, 0.0)
        move_badge = ''

        # 1) Sniper A+ Bounce Zone Check (tightened wick/rejection core + unbroken + LIVE candle reaction!)
        piv_len = 5
        recent_hi = max(float(x['h']) for x in candles[-min(40, n):])
        recent_lo = min(float(x['l']) for x in candles[-min(40, n):])
        eq_mid = (recent_hi + recent_lo) * 0.5
        gold_bull = (recent_lo + (recent_hi - recent_lo) * 0.382, recent_lo + (recent_hi - recent_lo) * 0.5)
        gold_bear = (recent_lo + (recent_hi - recent_lo) * 0.5, recent_lo + (recent_hi - recent_lo) * 0.618)

        active_obs = []
        start_idx = max(piv_len, n - 120)
        for i in range(start_idx, n - piv_len - 1):
            hi_i = float(candles[i]['h'])
            lo_i = float(candles[i]['l'])
            op_i = float(candles[i]['o'])
            cl_i = float(candles[i]['c'])
            if (hi_i - lo_i) >= atr_long * 2.2:
                continue
            is_pl = all(lo_i <= float(candles[j]['l']) for j in range(i - piv_len, i + piv_len + 1) if j != i)
            is_ph = all(hi_i >= float(candles[j]['h']) for j in range(i - piv_len, i + piv_len + 1) if j != i)
            if is_pl:
                # Tight support core: lower wick + rejection edge clamped to [0.20*ATR .. 0.65*ATR]
                bot_z = lo_i
                raw_core_top = max(min(op_i, cl_i), lo_i + 0.20 * atr)
                top_z = min(hi_i, max(lo_i + 0.20 * atr, min(raw_core_top, lo_i + 0.65 * atr)))
                mitigated = any(
                    float(candles[k]['c']) < bot_z - 0.04 * atr or float(candles[k]['l']) < bot_z - 0.30 * atr
                    for k in range(i + piv_len + 1, n)
                )
                if not mitigated:
                    bounces_cnt = sum(
                        1 for k in range(i + piv_len + 1, n - 1)
                        if float(candles[k]['l']) <= top_z + 0.08 * atr and float(candles[k]['c']) > top_z
                    )
                    sc = 2
                    if float(candles[i].get('v') or 0) >= avg_vol * 1.15:
                        sc += 1
                    if cur_p >= ema200 or ema50 >= ema200:
                        sc += 1
                    if bot_z <= eq_mid:
                        sc += 1
                    if (bot_z <= gold_bull[1] and top_z >= gold_bull[0]) or abs(poc_price - top_z) <= 0.35 * atr:
                        sc += 1
                    if (i + 2 < n and float(candles[i + 2]['l']) > hi_i) or bounces_cnt >= 1:
                        sc += 1
                    active_obs.append(('LONG', bot_z, top_z, min(7, sc), bounces_cnt))
            if is_ph and short_allowed:
                # Tight resistance core: upper wick + rejection edge clamped to [0.20*ATR .. 0.65*ATR]
                top_z = hi_i
                raw_core_bot = min(max(op_i, cl_i), hi_i - 0.20 * atr)
                bot_z = max(lo_i, min(hi_i - 0.20 * atr, max(raw_core_bot, hi_i - 0.65 * atr)))
                mitigated = any(
                    float(candles[k]['c']) > top_z + 0.04 * atr or float(candles[k]['h']) > top_z + 0.30 * atr
                    for k in range(i + piv_len + 1, n)
                )
                if not mitigated:
                    bounces_cnt = sum(
                        1 for k in range(i + piv_len + 1, n - 1)
                        if float(candles[k]['h']) >= bot_z - 0.08 * atr and float(candles[k]['c']) < bot_z
                    )
                    sc = 2
                    if float(candles[i].get('v') or 0) >= avg_vol * 1.15:
                        sc += 1
                    if cur_p <= ema200 or ema50 <= ema200:
                        sc += 1
                    if top_z >= eq_mid:
                        sc += 1
                    if (bot_z <= gold_bear[1] and top_z >= gold_bear[0]) or abs(poc_price - bot_z) <= 0.35 * atr:
                        sc += 1
                    if (i + 2 < n and float(candles[i + 2]['h']) < lo_i) or bounces_cnt >= 1:
                        sc += 1
                    active_obs.append(('SHORT', bot_z, top_z, min(7, sc), bounces_cnt))

        for ob_side, zb, zt, sc, b_cnt in reversed(active_obs):
            if sc < 5:
                continue
            tol = max(atr * 0.28, cur_p * 0.0045)
            # Require BOTH proximity/touch on last 2 bars AND live rejection candle + non-dead activity!
            if ob_side == 'LONG':
                touched_now = min(last_l, prev_l) <= (zt + tol) and cur_p >= zb
                live_energy = rvol >= 0.90 or (has_real_cvd and buy_share_live >= 55.0) or lower_wick_last >= 0.42 * last_rng
                if touched_now and bull_reject and live_energy:
                    signals.append('aplus')
                    direction = 'LONG'
                    score_best = max(score_best, sc)
                    zone_pair = (zb, zt)
                    move_badge = f'★ Отбой от подд. A+ · Объём {rvol:.1f}x'
                    reasons.append(f'★ Живой отскок от зоны покупателя [{_fmt_p(zb)}–{_fmt_p(zt)}] · {sc}/7')
                    break
            elif short_allowed:
                touched_now = max(last_h, prev_h) >= (zb - tol) and cur_p <= zt
                live_energy = rvol >= 0.90 or (has_real_cvd and buy_share_live <= 45.0) or upper_wick_last >= 0.42 * last_rng
                if touched_now and bear_reject and live_energy:
                    signals.append('aplus')
                    direction = 'SHORT'
                    score_best = max(score_best, sc)
                    zone_pair = (zb, zt)
                    move_badge = f'★ Отбой от сопр. A+ · Объём {rvol:.1f}x'
                    reasons.append(f'★ Живой отбой вниз от зоны продавца [{_fmt_p(zb)}–{_fmt_p(zt)}] · {sc}/7')
                    break

        # 2) Live Volatility Ignition / Consolidation Breakout ('impulse' — real "движ" starting right now!)
        if n >= 14:
            box_slice = candles[-10:-2]
            box_hi = max(float(x['h']) for x in box_slice)
            box_lo = min(float(x['l']) for x in box_slice)
            box_span = box_hi - box_lo
            tight_base = box_span <= atr * 3.4
            exp_bar = max(last_rng, prev_rng)
            if tight_base and rvol >= 1.42 and exp_bar >= atr * 1.12:
                if cur_p > box_hi and cur_p >= ema20 and close_pos_last >= 0.65 and (not has_real_cvd or buy_share_live >= 52.0):
                    if not direction or direction == 'LONG':
                        signals.insert(0, 'impulse')
                        signal_event_ts['impulse'] = int(last.get('t') or 0)
                        direction = 'LONG'
                        score_best = max(score_best, 7 if rvol >= 1.9 else 6)
                        if zone_pair == (0.0, 0.0):
                            zone_pair = (max(box_lo, box_hi - atr * 0.55), box_hi)
                        move_badge = f'🚀 Пробой вверх · Объём {rvol:.1f}x'
                        reasons.insert(0, f'🚀 Старт импульса: пробой базы {_fmt_p(box_hi)} на объёме {rvol:.1f}x от нормы')
                elif short_allowed and cur_p < box_lo and cur_p <= ema20 and close_pos_last <= 0.35 and (not has_real_cvd or buy_share_live <= 48.0):
                    if not direction or direction == 'SHORT':
                        signals.insert(0, 'impulse')
                        signal_event_ts['impulse'] = int(last.get('t') or 0)
                        direction = 'SHORT'
                        score_best = max(score_best, 7 if rvol >= 1.9 else 6)
                        if zone_pair == (0.0, 0.0):
                            zone_pair = (box_lo, min(box_hi, box_lo + atr * 0.55))
                        move_badge = f'🚀 Пробой вниз · Объём {rvol:.1f}x'
                        reasons.insert(0, f'🚀 Старт импульса вниз: пробой поддержки {_fmt_p(box_lo)} на объёме {rvol:.1f}x')

        # 3) MTF EMA(20/50) Pullback + Volume/CVD Awakening ('ema_pullback' — "подошли к EMA + объём/CVD растёт")
        ema_tol = max(atr * 0.30, cur_p * 0.0035)
        if ema20 > ema50 and cur_p >= ema50 - ema_tol:
            near_ema20 = min(last_l, prev_l) <= ema20 + ema_tol and cur_p >= ema20
            near_ema50 = min(last_l, prev_l) <= ema50 + ema_tol and cur_p >= ema50
            flow_ok = rvol >= 1.12 or (has_real_cvd and buy_share_live >= 56.0)
            if (near_ema20 or near_ema50) and bull_reject and flow_ok and (not direction or direction == 'LONG'):
                ema_lbl = 'EMA 20' if near_ema20 else 'EMA 50'
                ema_val = ema20 if near_ema20 else ema50
                signals.append('ema_pullback')
                direction = 'LONG'
                score_best = max(score_best, 6)
                if zone_pair == (0.0, 0.0):
                    zone_pair = (ema_val - atr * 0.25, ema_val + atr * 0.15)
                if not move_badge:
                    move_badge = f'🎯 Отскок от {ema_lbl} · Объём {rvol:.1f}x'
                cvd_txt = f', покупки {buy_share_live:.0f}%' if has_real_cvd else ''
                reasons.append(f'🎯 Подход и живой отбой вверх от {ema_lbl} ({_fmt_p(ema_val)}) · объём {rvol:.1f}x{cvd_txt}')
        elif short_allowed and ema20 < ema50 and cur_p <= ema50 + ema_tol:
            near_ema20 = max(last_h, prev_h) >= ema20 - ema_tol and cur_p <= ema20
            near_ema50 = max(last_h, prev_h) >= ema50 - ema_tol and cur_p <= ema50
            flow_ok = rvol >= 1.12 or (has_real_cvd and buy_share_live <= 44.0)
            if (near_ema20 or near_ema50) and bear_reject and flow_ok and (not direction or direction == 'SHORT'):
                ema_lbl = 'EMA 20' if near_ema20 else 'EMA 50'
                ema_val = ema20 if near_ema20 else ema50
                signals.append('ema_pullback')
                direction = 'SHORT'
                score_best = max(score_best, 6)
                if zone_pair == (0.0, 0.0):
                    zone_pair = (ema_val - atr * 0.15, ema_val + atr * 0.25)
                if not move_badge:
                    move_badge = f'🎯 Отбой от {ema_lbl} · Объём {rvol:.1f}x'
                cvd_txt = f', продажи {100.0 - buy_share_live:.0f}%' if has_real_cvd else ''
                reasons.append(f'🎯 Ретест и отбой вниз от {ema_lbl} ({_fmt_p(ema_val)}) · объём {rvol:.1f}x{cvd_txt}')

        # 4) Hidden Real-Trade CVD Accumulation / Distribution Divergence (gated by holding structure + candle reaction!)
        if has_real_cvd and len(real_tail) >= 4 and rvol >= 0.85:
            sell_share_live = 100.0 - buy_share_live
            if buy_share_live >= 57.5 and -1.10 <= cvd_p_chg_pct <= 0.85 and bull_reject and (not direction or direction == 'LONG'):
                signals.append('cvd_div')
                direction = 'LONG'
                score_best = max(score_best, 6 if buy_share_live >= 63.0 else 5)
                if not move_badge:
                    move_badge = f'🐋 Набор крупняка · Покуп. {buy_share_live:.0f}%'
                reasons.append(f'🐋 Скрытый набор CVD: агрессивные покупки {buy_share_live:.0f}% при удержании цены ({cvd_p_chg_pct:+.2f}%)')
            elif short_allowed and sell_share_live >= 57.5 and -0.85 <= cvd_p_chg_pct <= 1.10 and bear_reject and (not direction or direction == 'SHORT'):
                signals.append('cvd_div')
                direction = 'SHORT'
                score_best = max(score_best, 6 if sell_share_live >= 63.0 else 5)
                if not move_badge:
                    move_badge = f'🐋 Разгрузка CVD · Прод. {sell_share_live:.0f}%'
                reasons.append(f'🐋 Скрытая разгрузка CVD: продажи по рынку {sell_share_live:.0f}% под сопротивлением ({cvd_p_chg_pct:+.2f}%)')

        # 5) Liquidity Sweep of PDH / PDL (false breakout + snap-back rejection with live activity)
        by_day: dict[int, list[dict]] = {}
        for c in candles:
            day_k = (int(c['t']) + 10800) // 86400
            by_day.setdefault(day_k, []).append(c)
        day_keys = sorted(by_day.keys())
        pdh = 0.0
        pdl = 0.0
        if len(day_keys) >= 2:
            prev_bars = by_day[day_keys[-2]]
            pdh = max(float(x['h']) for x in prev_bars)
            pdl = min(float(x['l']) for x in prev_bars)
        elif n >= 26:
            prev_bars = candles[-26:-3]
            pdh = max(float(x['h']) for x in prev_bars)
            pdl = min(float(x['l']) for x in prev_bars)

        tail3 = candles[-3:]
        sweep_energy = rvol >= 0.90 or has_real_cvd or max(last_rng, prev_rng) >= 0.85 * atr
        if pdl > 0 and any(float(x['l']) < pdl for x in tail3) and cur_p > pdl and bull_reject and sweep_energy:
            if not direction or direction == 'LONG':
                signals.append('sweep')
                direction = 'LONG'
                score_best = max(score_best, 6)
                if zone_pair == (0.0, 0.0):
                    zone_pair = (min(float(x['l']) for x in tail3), pdl)
                if not move_badge:
                    move_badge = f'⚡ Выкуп закола PDL · Объём {rvol:.1f}x'
                reasons.append(f'⚡ Снятие стопов под PDL {_fmt_p(pdl)} с резким выкупом обратно в диапазон')
        elif short_allowed and pdh > 0 and any(float(x['h']) > pdh for x in tail3) and cur_p < pdh and bear_reject and sweep_energy:
            if not direction or direction == 'SHORT':
                signals.append('sweep')
                direction = 'SHORT'
                score_best = max(score_best, 6)
                if zone_pair == (0.0, 0.0):
                    zone_pair = (pdh, max(float(x['h']) for x in tail3))
                if not move_badge:
                    move_badge = f'⚡ Закол PDH вниз · Объём {rvol:.1f}x'
                reasons.append(f'⚡ Снятие стопов над PDH {_fmt_p(pdh)} с возвратом вниз')

        # 6) Non-Repainting News Dump Absorption & Active Rebound ('panic_rebound')
        reb_events = MarketHub.detect_waterfall_rebounds(candles)
        if reb_events:
            last_reb = reb_events[-1]
            if last_reb['status'] == 'active' and cur_p >= last_reb['start_price']:
                signals.insert(0, 'panic_rebound')
                signal_event_ts['panic_rebound'] = int(last_reb.get('start_t') or last.get('t') or 0)
                direction = 'LONG'
                score_best = max(score_best, 8)
                zone_pair = (last_reb['start_price'], last_reb['trigger_close'])
                move_badge = f'🩸 Выкуп пролива · Объём {rvol:.1f}x'
                reasons.insert(
                    0,
                    f'🩸 Выкуп пролива: старт отскока от {_fmt_p(last_reb["start_price"])} ({last_reb["reason"]})',
                )

        # 7) Relative Strength vs Market Leader ('rs_leader') — ONLY when paired with real live action or volume surge!
        rs_val = float(meta.get('rs_vs_bench') or 0.0)
        bench_nm = meta.get('bench_name') or 'IMOEX'
        has_live_drive = bool(signals) or (
            rvol >= 1.35
            and float(meta.get('change_pct') or 0) >= 0.9
            and cur_p > ema20 > ema50
            and bull_reject
            and max(last_rng, prev_rng) >= 0.95 * atr
        )
        if rs_val >= 1.8 and has_live_drive and (not direction or direction == 'LONG'):
            signals.append('rs_leader')
            if not direction:
                direction = 'LONG'
                score_best = max(score_best, 6)
                move_badge = f'💪 Лидер спроса · Объём {rvol:.1f}x'
            reasons.append(f'💪 Сильнее {bench_nm} на {rs_val:+.2f}% на повышенном спросе')

        if not signals:
            return None
        if not direction:
            direction = 'LONG' if cur_p >= ema50 else ('SHORT' if short_allowed else 'LONG')
        if direction == 'SHORT' and not short_allowed:
            return None

        # Final Anti-Stagnation Gate ("Анти-болото"): block sleepy flat tickers unless active panic_rebound/sweep/CVD surge
        if 'panic_rebound' not in signals and 'sweep' not in signals:
            if rvol < 0.78 and max(last_rng, prev_rng) < 0.55 * atr and not (has_real_cvd and abs(buy_share_live - 50.0) >= 9.0):
                return None

        decs = int(meta.get('decimals') or 2)
        if direction == 'LONG':
            sl_p = round((min(zone_pair[0], cur_p) - atr * 0.65) if zone_pair[0] > 0 else (cur_p - atr * 1.25), max(2, decs))
            if sl_p >= cur_p:
                sl_p = round(cur_p * 0.986, max(2, decs))
            risk = max(cur_p - sl_p, cur_p * 0.0055)
            tp_p = round(cur_p + risk * 2.4, max(2, decs))
        else:
            sl_p = round((max(zone_pair[1], cur_p) + atr * 0.65) if zone_pair[1] > 0 else (cur_p + atr * 1.25), max(2, decs))
            if sl_p <= cur_p:
                sl_p = round(cur_p * 1.014, max(2, decs))
            risk = max(sl_p - cur_p, cur_p * 0.0055)
            tp_p = round(max(cur_p * 0.2, cur_p - risk * 2.4), max(2, decs))

        rr_val = round(abs(tp_p - cur_p) / max(abs(cur_p - sl_p), cur_p * 1e-6), 2)
        composite_score = min(10, max(score_best, len(signals) * 2 + 3) + (1 if rvol >= 1.6 else 0))
        readiness_pct = min(98, max(68, int(round(56 + composite_score * 3.8 + min(1.5, max(0.0, rvol - 1.0)) * 4.0))))

        tp_rub, tp_pct = calc_trade_pnl(direction, cur_p, tp_p, DEFAULT_TRADE_DEPOSIT_RUB)
        sl_rub, _ = calc_trade_pnl(direction, cur_p, sl_p, DEFAULT_TRADE_DEPOSIT_RUB)
        return {
            'symbol': meta['symbol'],
            'ticker': meta['ticker'],
            'short': meta.get('short') or meta['ticker'],
            'name': meta.get('name') or meta['ticker'],
            'cat': meta.get('cat') or 'moex',
            'currency': meta.get('currency') or '₽',
            'decimals': decs,
            'tf': tf,
            'price': cur_p,
            'change_pct': float(meta.get('change_pct') or 0),
            'direction': direction,
            'signals': signals,
            'signal_event_ts': signal_event_ts,
            'score': composite_score,
            'readiness_pct': readiness_pct,
            'rvol': round(rvol, 2),
            'buy_share': round(buy_share_live, 1) if has_real_cvd else None,
            'move_badge': move_badge or f'⚡ Движ · Объём {rvol:.1f}x',
            'rr': rr_val,
            'reasons': reasons,
            'zone_bot': zone_pair[0],
            'zone_top': zone_pair[1],
            'entry_price': round(cur_p, max(2, decs)),
            'tp_price': tp_p,
            'sl_price': sl_p,
            'deposit_rub': DEFAULT_TRADE_DEPOSIT_RUB,
            'tp_profit_rub': tp_rub,
            'tp_profit_pct': tp_pct,
            'sl_risk_rub': sl_rub,
        }

    async def scan_setup_radar(
        self, offsets: dict[str, int] | None = None, *, stock_batch: int = 32, futures_batch: int = 16
    ) -> dict:
        """Rotate through MOEX level 1–3 shares and Russian FORTS futures on fresh 15m candles."""
        cursors = offsets if isinstance(offsets, dict) else {}
        scan_now = float(MARKET_CLOCK_OVERRIDE() if MARKET_CLOCK_OVERRIDE else time.time())
        universe = await self.all_instruments(allow_stale=True)
        all_stocks = [
            item for item in universe
            if _is_setup_radar_equity(item) and float(item.get('price') or 0) > 0
        ]
        all_futures = [
            item for item in universe
            if str(item.get('cat') or '').lower() in {'forts', 'commodity'}
            and str(item.get('symbol') or '').upper().startswith('FORTS:')
            and float(item.get('price') or 0) > 0
        ]
        closed_statuses: dict[str, dict] = {}

        def _market_open(item: dict) -> bool:
            status = get_market_session_status(str(item.get('symbol') or ''), scan_now)
            if status.get('open'):
                return True
            closed_statuses.setdefault(str(status.get('exchange') or item.get('symbol') or ''), status)
            return False

        stocks = [item for item in all_stocks if _market_open(item)]
        futures = [item for item in all_futures if _market_open(item)]
        closed_skipped = (len(all_stocks) - len(stocks)) + (len(all_futures) - len(futures))
        closed_reason = next(
            (str(status.get('reason') or status.get('label') or '') for status in closed_statuses.values()),
            '',
        )

        def _rank(item: dict) -> tuple[float, float]:
            try:
                turnover = float(item.get('val_today') or item.get('turnover') or item.get('volume') or 0)
                change = abs(float(item.get('change_pct') or 0))
                return turnover, change
            except (TypeError, ValueError):
                return 0.0, 0.0

        stocks.sort(key=_rank, reverse=True)
        futures.sort(key=_rank, reverse=True)

        def _take(pool: list[dict], key: str, limit: int) -> list[dict]:
            if not pool:
                cursors[key] = 0
                return []
            try:
                start = int(cursors.get(key, 0) or 0) % len(pool)
                count = min(len(pool), max(0, int(limit)))
            except (TypeError, ValueError):
                start, count = 0, min(len(pool), max(0, int(limit)))
            chosen = [pool[(start + i) % len(pool)] for i in range(count)]
            cursors[key] = (start + count) % len(pool)
            return chosen

        selected = _take(stocks, 'stocks', stock_batch) + _take(futures, 'futures', futures_batch)
        sem = asyncio.Semaphore(8)

        async def _inspect(meta: dict):
            async with sem:
                try:
                    candles = await self.get_candles(
                        meta['symbol'], '15m', lite=True, allow_stale=False,
                    )
                    if not candles or len(candles) < 30:
                        return None
                    last_bar_ts = int(candles[-1].get('t') or 0)
                    bar_sec = TF_SECONDS.get('15m', 900)
                    age_sec = scan_now - last_bar_ts
                    if last_bar_ts <= 0 or age_sec > 3 * bar_sec or age_sec < -60:
                        return None
                    return self._analyze_screener_candles(meta, candles, '15m')
                except Exception:
                    return None

        raw_hits = await asyncio.gather(*(_inspect(meta) for meta in selected), return_exceptions=True)
        hits = [
            hit for hit in raw_hits
            if isinstance(hit, dict) and _setup_radar_matching_signals(hit)
        ]
        hits.sort(
            key=lambda hit: (float(hit.get('readiness_pct') or 0), float(hit.get('rvol') or 0)),
            reverse=True,
        )
        return {
            'ok': True,
            'tf': '15m',
            'scanned': len(selected),
            'total_universe': len(all_stocks) + len(all_futures),
            'closed_skipped': closed_skipped,
            'closed_reason': closed_reason,
            'items': hits,
        }

    async def scan_screener(self, cat: str = 'all', tf: str = '1H', signal_filter: str = 'all') -> dict:
        requested_cat = (cat or 'all').strip().lower()
        clean_cat = requested_cat if requested_cat in {'all', 'moex', 'commodity', 'forts'} else 'all'
        clean_tf = tf if tf in {'5m', '15m', '1H', '4H', '1D'} else '1H'
        scan_now = float(MARKET_CLOCK_OVERRIDE() if MARKET_CLOCK_OVERRIDE else time.time())
        moex_open = bool(get_market_session_status('MOEX:SBER', scan_now).get('open'))
        forts_open = bool(get_market_session_status('FORTS:IMOEXF', scan_now).get('open'))
        session_cache_key = f'm{int(moex_open)}f{int(forts_open)}'

        def _activity_rank(item: dict) -> float:
            chg = abs(float(item.get('change_pct') or 0.0))
            vol_rub = max(0.0, float(item.get('val_today') or item.get('turnover') or item.get('volume') or 0.0))
            hi_p = float(item.get('high') or 0.0)
            lo_p = float(item.get('low') or 0.0)
            pr_p = float(item.get('price') or 0.0)
            intra_rng = ((hi_p - lo_p) / pr_p * 100.0) if (pr_p > 0 and hi_p > lo_p) else chg
            vol_score = math.log10(vol_rub + 10.0) if vol_rub > 0 else 1.0
            return chg * 2.4 + intra_rng * 1.6 + vol_score * 0.85

        async def _run_scan():
            try:
                items = await self.all_instruments(allow_stale=False)
            except TypeError:
                items = await self.all_instruments()
            # The screener is deliberately Russian-only: level 1–3 MOEX shares,
            # MOEX commodity contracts, and the curated Russian index-futures list.
            eligible = [
                x for x in items
                if str(x.get('cat') or '').strip().lower() in {'moex', 'commodity', 'forts'}
                and float(x.get('price') or 0) > 0
            ]
            moex_all = sorted(
                [x for x in eligible if str(x.get('cat') or '').lower() == 'moex' and _is_setup_radar_equity(x)],
                key=_activity_rank, reverse=True,
            )
            comm_all = sorted(
                [x for x in eligible if str(x.get('cat') or '').lower() == 'commodity'
                 or (str(x.get('cat') or '').lower() == 'forts' and x.get('is_commodity'))],
                key=_activity_rank, reverse=True,
            )
            forts_all = sorted(
                [x for x in eligible
                 if str(x.get('cat') or '').lower() == 'forts'
                 and not x.get('is_commodity')
                 and str(x.get('symbol') or '').upper().startswith('FORTS:')
                 and _index_forts_family(str(x.get('ticker') or ''), str(x.get('basic_asset') or ''))],
                key=_activity_rank, reverse=True,
            )

            # Keep the perpetual IMOEX future visible even when its turnover is lower
            # than nearby monthly contracts; it is the Russian benchmark contract.
            imoexf = [x for x in forts_all if str(x.get('ticker') or '').strip().upper() == 'IMOEXF']
            forts_ranked = imoexf + [x for x in forts_all if x not in imoexf]

            if clean_cat == 'moex':
                pool = moex_all[:32]
            elif clean_cat == 'commodity':
                pool = comm_all[:24]
            elif clean_cat == 'forts':
                pool = forts_ranked[:24]
            else:
                seen_syms: set[str] = set()
                pool = []
                for sub_pool in (
                    moex_all[:18],
                    comm_all[:5],
                    forts_ranked[:5],
                ):
                    for it_m in sub_pool:
                        if it_m['symbol'] not in seen_syms:
                            seen_syms.add(it_m['symbol'])
                            pool.append(it_m)
            russian_universe = {x['symbol'] for x in (*moex_all, *comm_all, *forts_all)}

            # Never present a historical candle pattern as a live impulse while the
            # instrument's relevant MOEX/FORTS session is closed (weekends, breaks, clearing).
            active_pool: list[dict] = []
            closed_statuses: dict[str, dict] = {}
            for meta in pool:
                status = get_market_session_status(meta['symbol'], scan_now)
                if status.get('open'):
                    active_pool.append(meta)
                else:
                    closed_statuses.setdefault(str(status.get('exchange') or meta['symbol']), status)
            closed_skipped = len(pool) - len(active_pool)
            pool = active_pool
            closed_reason = next(
                (str(st.get('reason') or st.get('label') or '') for st in closed_statuses.values()),
                '',
            )

            sem = asyncio.Semaphore(8)

            async def _inspect(meta: dict):
                async with sem:
                    try:
                        try:
                            cs = await self.get_candles(meta['symbol'], clean_tf, allow_stale=False)
                        except TypeError:
                            cs = await self.get_candles(meta['symbol'], clean_tf)
                        if not cs or len(cs) < 30:
                            return None
                        last_bar_ts = int(cs[-1].get('t') or 0)
                        bar_sec = TF_SECONDS.get(clean_tf, 3600)
                        max_age_sec = max(bar_sec * 2, 10 * 60)
                        age_sec = scan_now - last_bar_ts
                        if last_bar_ts <= 0 or age_sec > max_age_sec or age_sec < -60:
                            return None
                        return self._analyze_screener_candles(meta, cs, clean_tf)
                    except Exception:
                        return None

            raw_hits = await asyncio.gather(*(_inspect(m) for m in pool), return_exceptions=True)
            hits = [h for h in raw_hits if isinstance(h, dict)]
            hits.sort(
                key=lambda h: (
                    1 if 'panic_rebound' in h['signals'] or 'impulse' in h['signals'] else 0,
                    h.get('readiness_pct', 0),
                    len(h['signals']),
                    h['score'],
                    h.get('rvol', 1.0),
                ),
                reverse=True,
            )
            return {
                'scanned': len(pool),
                'total_universe': len(russian_universe),
                'tf': clean_tf,
                'closed_skipped': closed_skipped,
                'closed_reason': closed_reason,
                'items': hits,
            }

        base = await self._cached(f'screener:{clean_cat}:{clean_tf}:{session_cache_key}', 35.0, _run_scan)
        sig = (signal_filter or 'all').strip().lower()
        valid_sigs = {'aplus', 'impulse', 'ema_pullback', 'cvd_div', 'sweep', 'panic_rebound', 'rs_leader'}
        filtered = (
            [it for it in base['items'] if sig in it['signals']]
            if sig in valid_sigs
            else list(base['items'])
        )
        return {
            'ok': True,
            'cat': clean_cat,
            'tf': clean_tf,
            'signal': sig,
            'scanned': base['scanned'],
            'total_universe': base['total_universe'],
            'closed_skipped': base.get('closed_skipped', 0),
            'closed_reason': base.get('closed_reason', ''),
            'items': filtered,
        }


def _denied_html(reason: str, bot_username: str = '') -> str:
    bot_url = f'https://t.me/{bot_username}' if bot_username else ''
    reason_map = {
        'frozen': '❄️ Ваша подписка сейчас поставлена на паузу (заморожена). Разморозьте доступ в боте, чтобы снова пользоваться терминалом.',
        'expired': '⏳ Срок вашей подписки в закрытом клубе завершился. Продлите доступ в боте — и терминал сразу откроется.',
        'trial_expired': '🎁 Ваш бесплатный 24-часовой тест-драйв завершён! Оформите полную подписку в боте — ваш Демо-счёт и разметки сохранены, а сетапы и сделки Автора откроются сразу.',
        'no_subscription': '🔒 Веб-терминал доступен только действующим участникам закрытого клуба (или по бесплатному 24ч тест-драйву в боте).',
        'device_limit': '🚫 Превышен лимит устройств (3 из 3). Чтобы сбросить привязанные устройства, нажмите «🔄 Перевыпустить личный ключ» в Telegram-боте.',
        'unauthorized': '🔐 Для входа на сайт вставьте ваш персональный ключ доступа из Telegram-бота клуба (доступно максимум 3 устройства на 1 ключ).',
    }
    msg = reason_map.get(reason, reason_map['unauthorized'])
    btn = (
        f'<a class="btn-outline" href="{bot_url}">📲 Открыть Telegram-бот клуба (получить / сбросить ключ)</a>'
        if bot_url else
        '<div class="hint">Откройте бота → «🔐 Мой доступ» → «📈 Терминал графиков»</div>'
    )
    return f"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>TradingGuru · Закрытый терминал клуба</title>
<style>
  body{{margin:0;min-height:100vh;min-height:100dvh;display:flex;align-items:center;justify-content:center;background:#131722;color:#d1d4dc;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;padding:20px;box-sizing:border-box}}
  .card{{max-width:450px;width:100%;background:#1e222d;border:1px solid #2a2e39;border-radius:16px;padding:30px 24px;text-align:center;box-shadow:0 20px 50px rgba(0,0,0,.5)}}
  .logo{{width:60px;height:60px;margin:0 auto 14px;border-radius:16px;background:linear-gradient(135deg,#f59e0b 0%,#ea580c 52%,#dc2626 100%);border:1px solid rgba(253,224,71,.48);box-shadow:0 8px 24px rgba(234,88,12,.38);display:flex;align-items:center;justify-content:center}}
  h1{{margin:0 0 10px;font-size:21px;color:#fff;letter-spacing:.2px}}
  p{{margin:0 0 18px;line-height:1.5;color:#9db2bd;font-size:14px}}
  .tok-form{{display:flex;flex-direction:column;gap:10px;margin-bottom:14px;text-align:left}}
  .tok-inp{{width:100%;box-sizing:border-box;background:#131722;border:1px solid #363c4e;border-radius:10px;padding:12px 13px;color:#fff;font-size:16px;font-family:'SF Mono',Consolas,monospace;outline:none}}
  .tok-inp:focus{{border-color:#f59e0b}}
  .btn{{width:100%;border:none;cursor:pointer;background:linear-gradient(135deg,#f59e0b 0%,#ea580c 100%);color:#fff;text-decoration:none;padding:12px 20px;border-radius:10px;font-weight:700;font-size:14.5px;box-shadow:0 4px 14px rgba(234,88,12,.3)}}
  .btn:hover{{filter:brightness(1.06)}}
  .btn-outline{{display:block;box-sizing:border-box;width:100%;background:rgba(245,158,11,.12);border:1px solid rgba(245,158,11,.4);color:#fde68a;text-decoration:none;padding:11px 18px;border-radius:10px;font-weight:600;font-size:13.5px}}
  .err{{display:none;background:rgba(242,54,69,.14);border:1px solid rgba(242,54,69,.4);color:#fca5a5;padding:10px 12px;border-radius:9px;font-size:13px;line-height:1.45;text-align:center}}
  .hint{{font-size:12.5px;color:#787b86;background:#131722;padding:11px;border-radius:10px;border:1px solid #2a2e39}}
</style></head><body>
<div class="card">
  <div class="logo">
    <svg width="32" height="32" viewBox="0 0 24 24" fill="none" aria-hidden="true">
      <path d="M4 7.5L8.2 10.6L12 4.5L15.8 10.6L20 7.5L18.6 13.2H5.4L4 7.5Z" fill="#FEF08A" stroke="#FFFBEB" stroke-width="1.2" stroke-linejoin="round"/>
      <path d="M6 19.5V15.5M10 19.5V14.2M14 19.5V16.2M18 19.5V13.8" stroke="#FFFFFF" stroke-width="2.1" stroke-linecap="round"/>
    </svg>
  </div>
  <h1>TradingGuru · Терминал клуба</h1>
  <p>{msg}</p>
  <div style="margin:0 0 16px;padding:10px 12px;border:1px solid rgba(96,165,250,.28);border-radius:9px;background:rgba(30,41,59,.52);color:#bfdbfe;font-size:11.5px;line-height:1.45;text-align:left">
    🔎 Для безопасности автор видит только ID/имя профиля, статус доступа, факт выдачи ключа, число устройств, время последнего входа и примерное время активности. Сам ключ администратору не показывается; приложение не собирает IP, нажатия клавиш и экран. История виртуальных демо-сделок доступна автору только если вы сами включите это в терминале; каждый просмотр журналируется, разрешение можно отозвать.
  </div>
  <form class="tok-form" id="tokForm">
    <input class="tok-inp" id="tokInp" type="password" autocomplete="off" placeholder="Вставьте персональный ключ доступа…" required>
    <label style="display:flex;align-items:center;gap:8px;font-size:12.5px;color:#cbd5e1;cursor:pointer;user-select:none;padding:2px 2px">
      <input type="checkbox" id="tokRemember" checked style="accent-color:#f59e0b;width:15px;height:15px">
      <span>Запомнить вход на этом устройстве (не спрашивать ключ при обновлении)</span>
    </label>
    <div class="err" id="tokErr"></div>
    <button class="btn" type="submit" id="tokBtn">🔑 Войти по ключу</button>
  </form>
  {btn}
</div>
<script>
  function getOrCreateDeviceId() {{
    try {{
      let d = localStorage.getItem('cv_device_id') || '';
      if (!d || d.length < 12) {{
        const arr = new Uint8Array(16);
        (window.crypto || window.msCrypto).getRandomValues(arr);
        d = 'dev_' + Array.from(arr, b => b.toString(16).padStart(2, '0')).join('');
        localStorage.setItem('cv_device_id', d);
      }}
      return d;
    }} catch (_) {{
      return 'dev_' + Math.random().toString(36).slice(2) + Date.now().toString(36);
    }}
  }}
  document.getElementById('tokForm').addEventListener('submit', async (ev) => {{
    ev.preventDefault();
    const errEl = document.getElementById('tokErr');
    const btnEl = document.getElementById('tokBtn');
    errEl.style.display = 'none';
    let raw = (document.getElementById('tokInp').value || '').trim();
    try {{
      if (raw.includes('t=')) {{
        const u = new URL(raw.startsWith('http') ? raw : ('https://x.local/' + raw));
        raw = (u.searchParams.get('t') || raw).trim();
      }}
    }} catch (_) {{}}
    if (!raw) return;
    const devId = getOrCreateDeviceId();
    const rememberMe = Boolean(document.getElementById('tokRemember')?.checked ?? true);
    btnEl.disabled = true;
    btnEl.textContent = 'Проверка ключа и устройства…';
    try {{
      const r = await fetch('/api/terminal/login', {{
        method: 'POST',
        headers: {{ 'Content-Type': 'application/json' }},
        credentials: 'same-origin',
        body: JSON.stringify({{ token: raw, device_id: devId, remember: rememberMe }})
      }});
      const d = await r.json();
      if (r.ok && d.ok && d.unlock) {{
        try {{
          sessionStorage.setItem('tv_club_tok', raw);
          sessionStorage.removeItem('cv_auto_relogin_tried');
          if (rememberMe) localStorage.setItem('tv_club_tok', raw);
          else localStorage.removeItem('tv_club_tok');
          if (d.device_id) localStorage.setItem('cv_device_id', d.device_id);
        }} catch (_) {{}}
        const nextUrl = new URL('/terminal', location.origin);
        const curParams = new URLSearchParams(location.search);
        if (curParams.get('symbol')) nextUrl.searchParams.set('symbol', curParams.get('symbol'));
        if (curParams.get('tf')) nextUrl.searchParams.set('tf', curParams.get('tf'));
        nextUrl.searchParams.set('unlock', d.unlock);
        location.replace(nextUrl.pathname + nextUrl.search);
        return;
      }}
      try {{ localStorage.removeItem('tv_club_tok'); sessionStorage.removeItem('tv_club_tok'); }} catch (_) {{}}
      const map = {{
        device_limit: '🚫 Лимит исчерпан: к этому ключу уже привязаны 3 из 3 устройств! Чтобы сбросить старые устройства, нажмите «🔄 Перевыпустить личный ключ» в Telegram-боте.',
        expired: '⏳ Срок подписки истёк — продлите доступ в боте.',
        trial_expired: '🎁 Бесплатный 24ч тест-драйв завершён! Оформите подписку в Telegram-боте — ваш Демо-счёт сохранён, а сетапы Автора откроются сразу.',
        frozen: '❄️ Подписка на паузе — разморозьте доступ в боте.',
        no_subscription: '🔒 У этого аккаунта нет активной подписки клуба (активируйте 24ч тест-драйв или тариф в боте).',
      }};
      errEl.textContent = map[d.error] || 'Неверный или отозванный ключ доступа.';
      errEl.style.display = 'block';
    }} catch (_) {{
      errEl.textContent = 'Ошибка соединения. Попробуйте ещё раз.';
      errEl.style.display = 'block';
    }} finally {{
      btnEl.disabled = false;
      btnEl.textContent = '🔑 Войти по ключу';
    }}
  }});
  (async () => {{
    try {{
      const curQ = new URLSearchParams(location.search);
      if (curQ.has('t') || curQ.has('unlock')) return;
      const savedTok = (localStorage.getItem('tv_club_tok') || '').trim();
      if (!savedTok || sessionStorage.getItem('cv_auto_relogin_tried') === '1') return;
      sessionStorage.setItem('cv_auto_relogin_tried', '1');
      const inp = document.getElementById('tokInp');
      if (inp) inp.value = savedTok;
      const devId = getOrCreateDeviceId();
      const r = await fetch('/api/terminal/login', {{
        method: 'POST',
        headers: {{ 'Content-Type': 'application/json' }},
        credentials: 'same-origin',
        body: JSON.stringify({{ token: savedTok, device_id: devId, remember: true }})
      }});
      const d = await r.json();
      if (r.ok && d.ok && d.unlock) {{
        sessionStorage.setItem('tv_club_tok', savedTok);
        sessionStorage.removeItem('cv_auto_relogin_tried');
        if (d.device_id) localStorage.setItem('cv_device_id', d.device_id);
        const nextUrl = new URL('/terminal', location.origin);
        if (curQ.get('symbol')) nextUrl.searchParams.set('symbol', curQ.get('symbol'));
        if (curQ.get('tf')) nextUrl.searchParams.set('tf', curQ.get('tf'));
        nextUrl.searchParams.set('unlock', d.unlock);
        location.replace(nextUrl.pathname + nextUrl.search);
      }} else {{
        localStorage.removeItem('tv_club_tok');
        sessionStorage.removeItem('tv_club_tok');
        if (inp) inp.value = '';
      }}
    }} catch (_) {{}}
  }})();
</script>
</body></html>"""


_OUTBOUND_BYTES_PENDING: list[int] = [0]


def _json_resp(request: web.Request, payload: dict, status: int = 200) -> web.Response:
    """Compact JSON response with automatic gzip compression and outbound bandwidth accounting."""
    raw = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    accept_enc = request.headers.get('Accept-Encoding', '')
    if len(raw) >= 512 and 'gzip' in accept_enc:
        gz = gzip.compress(raw, compresslevel=5)
        _OUTBOUND_BYTES_PENDING[0] += len(gz) + 180
        return web.Response(
            body=gz,
            status=status,
            content_type='application/json',
            charset='utf-8',
            headers={'Content-Encoding': 'gzip', 'Vary': 'Accept-Encoding'},
        )
    _OUTBOUND_BYTES_PENDING[0] += len(raw) + 160
    return web.Response(body=raw, status=status, content_type='application/json', charset='utf-8')


_UI_BLOB_CACHE: dict[str, object] = {'mtime': 0, 'etag': '', 'raw': b'', 'gz': b''}


def _load_ui_blobs() -> tuple[str, bytes, bytes]:
    st_ns = UI_PATH.stat().st_mtime_ns
    if _UI_BLOB_CACHE['mtime'] != st_ns:
        raw = UI_PATH.read_bytes()
        etag = '"' + hashlib.sha256(raw).hexdigest()[:16] + '"'
        gz = gzip.compress(raw, compresslevel=6)
        _UI_BLOB_CACHE.update({'mtime': st_ns, 'etag': etag, 'raw': raw, 'gz': gz})
    return str(_UI_BLOB_CACHE['etag']), bytes(_UI_BLOB_CACHE['raw']), bytes(_UI_BLOB_CACHE['gz'])


def register_terminal_routes(app: web.Application, store=None, admin_id: int = 0, bot_token: str = '', controller=None):
    """Attach `/terminal` UI and `/api/terminal/*` JSON endpoints to an aiohttp Application."""
    def _dynamic_store():
        return app.get(STORE_KEY) or store

    def _dynamic_token() -> str:
        st = _dynamic_store()
        if st is not None and hasattr(st, 'get_tinkoff_token'):
            tok = st.get_tinkoff_token()
            if tok:
                return tok
        return (os.getenv('TINKOFF_TOKEN', '') or os.getenv('TINVEST_TOKEN', '')).strip()

    hub = MarketHub(token_getter=_dynamic_token, store_getter=_dynamic_store)
    app[HUB_KEY] = hub
    if store is not None:
        app[STORE_KEY] = store
    if admin_id:
        app[ADMIN_KEY] = int(admin_id)
    if bot_token:
        app[BOT_TOKEN_KEY] = bot_token
    if controller is not None:
        app[CTRL_KEY] = controller

    last_eval_ts = [0.0]

    async def _live_quotes_map(target_hub) -> dict[str, dict]:
        """Strictly fresh quotes (bypassing stale SWR snapshot) for trading, SL/TP & live ticks."""
        try:
            return await target_hub.quotes_map(allow_stale=False)
        except TypeError:
            return await target_hub.quotes_map()

    async def _enrich_closed_loss_reason(st, target_hub, trade_dict: dict, qmap: dict[str, dict]) -> dict:
        if not trade_dict or st is None:
            return trade_dict
        cp = float(trade_dict.get('close_price') or 0)
        ep = float(trade_dict.get('entry_price') or 0)
        if cp <= 0 or ep <= 0:
            return trade_dict
        lev = max(1.0, float(trade_dict.get('leverage') or 1.0))
        dep = float(trade_dict.get('deposit_rub') or DEFAULT_TRADE_DEPOSIT_RUB)
        gross = float(trade_dict.get('pnl_rub') if trade_dict.get('pnl_rub') is not None else calc_trade_pnl(
            trade_dict['direction'], ep, cp, dep, leverage=lev
        )[0])
        fee_info = calc_trade_fees_rub(
            trade_dict['direction'], dep,
            opened_at=int(trade_dict.get('opened_at') or 0),
            ref_ts=int(trade_dict.get('closed_at') or time.time()),
            fee_bps=trade_dict.get('fee_bps'),
            carry_pct_day=trade_dict.get('carry_pct_day'),
            leverage=lev,
        )
        fees = float(
            fee_info.get('total_fees_rub')
            or fee_info.get('total_fee_rub')
            or fee_info.get('fees_rub')
            or 0.0
        )
        net_pnl = round(gross - fees, 2)
        if net_pnl >= 0:
            return trade_dict
        candles_diag = []
        if target_hub is not None and hasattr(target_hub, 'get_candles'):
            with suppress(Exception):
                candles_diag = await target_hub.get_candles(trade_dict['symbol'], trade_dict.get('timeframe') or '1H')
        imoex_chg = float((qmap.get('INDEX:IMOEX') or qmap.get('FORTS:IMOEXF') or {}).get('change_pct') or 0.0)
        diag_trade = dict(trade_dict, pnl_rub=net_pnl, gross_pnl_rub=gross, net_live_pnl_rub=net_pnl)
        diag = diagnose_losing_trade_with_candles(diag_trade, candles_diag, imoex_chg)
        if diag:
            trade_dict['loss_reason'] = diag
            if hasattr(st, 'set_trade_loss_reason'):
                with suppress(Exception):
                    await asyncio.to_thread(st.set_trade_loss_reason, int(trade_dict['id']), diag)
            elif hasattr(st, 'update_trade_loss_reason'):
                with suppress(Exception):
                    await asyncio.to_thread(st.update_trade_loss_reason, int(trade_dict['id']), diag)
        return trade_dict

    async def _evaluate_alerts_and_trades(st, ctrl, qmap: dict[str, dict], target_hub=None):
        if st is None or not qmap:
            return
        price_map = {sym: float(q.get('price') or 0) for sym, q in qmap.items() if float(q.get('price') or 0) > 0}
        if not price_map:
            return
        open_qmap = {
            sym: q for sym, q in qmap.items()
            if float(q.get('price') or 0) > 0 and get_market_session_status(sym).get('open', True)
        }
        trig_alerts, trade_events = await asyncio.gather(
            asyncio.to_thread(st.evaluate_and_trigger_alerts, price_map, now()),
            asyncio.to_thread(st.evaluate_active_trades, open_qmap, now()) if open_qmap else asyncio.sleep(0, result=[]),
        )
        eff_hub = target_hub or hub
        for ev in trade_events:
            if ev.get('status') in {'tp', 'sl', 'closed'}:
                # A nominal TP/breakeven exit can still be net-negative after fees/carry.
                await _enrich_closed_loss_reason(st, eff_hub, ev, qmap)
        if ctrl is not None:
            for al in trig_alerts:
                if hasattr(ctrl, 'notify_price_alert'):
                    asyncio.create_task(ctrl.notify_price_alert(al))
            for ev in trade_events:
                if int(ev.get('is_demo') or 0):
                    if hasattr(ctrl, 'notify_demo_trade_event'):
                        asyncio.create_task(ctrl.notify_demo_trade_event(ev))
                elif not st.is_owner_account_hidden() and hasattr(ctrl, 'notify_trade_event'):
                    asyncio.create_task(ctrl.notify_trade_event(ev))

            # Wave-19: Alert subscribers once when live price approaches within 0.35% of Author's pending limit order!
            if not st.is_owner_account_hidden() and hasattr(ctrl, 'notify_trade_event'):
                def _find_approaching_pending():
                    pend_rows = st.all("SELECT * FROM terminal_trades WHERE status='pending' AND COALESCE(is_demo, 0)=0")
                    approaching = []
                    for pr in pend_rows:
                        tr_d = dict(pr)
                        tid = int(tr_d['id'])
                        sym_p = str(tr_d.get('symbol') or '')
                        cur_p = float(price_map.get(sym_p) or 0)
                        ep_p = float(tr_d.get('entry_price') or 0)
                        if cur_p <= 0 or ep_p <= 0:
                            continue
                        dist_pct = abs(cur_p - ep_p) / ep_p * 100.0
                        # Between 0.15% (above immediate fill threshold) and 0.38% -> heads-up alert!
                        if 0.15 < dist_pct <= 0.38:
                            flag_key = f'near_limit_notified:{tid}'
                            if not st.get(flag_key):
                                st.set(flag_key, str(now()))
                                tr_d['current_price'] = cur_p
                                tr_d['near_dist_pct'] = round(dist_pct, 2)
                                approaching.append(tr_d)
                    return approaching

                near_list = await asyncio.to_thread(_find_approaching_pending)
                for near_tr in near_list:
                    asyncio.create_task(ctrl.notify_trade_event(near_tr, event_override='near_entry'))

    async def _maybe_eval_on_traffic(st, ctrl, qmap: dict[str, dict], target_hub=None, *, quotes_are_fresh=False):
        # Do not advance trades from chart-candle metadata or peek_quotes_map(): those may
        # reuse a stale board snapshot. Only the strict live-quotes route may opportunistically evaluate.
        if not quotes_are_fresh:
            return
        now_m = time.monotonic()
        if now_m - last_eval_ts[0] < 6.0:
            return
        last_eval_ts[0] = now_m
        try:
            await _evaluate_alerts_and_trades(st, ctrl, qmap, target_hub=target_hub)
        except Exception as exc:
            LOG.debug('Opportunistic alert/trade eval skipped: %s', exc)

    async def _execute_cbr_release_sniper(
        st,
        ctrl,
        cur_hub,
        release_info: dict,
        *,
        uid_filter: int | None = None,
        ignore_base_release: bool = False,
        mark_triggered: bool = True,
        execute_trades: bool = True,
    ) -> dict:
        if st is None or not hasattr(st, 'claim_matching_cbr_auto_rules'):
            return {'matched_rules': [], 'opened_trades': [], 'preview_orders': [], 'errors': []}
        rel_id = str(release_info.get('release_id') or '')
        prev_r = float(release_info.get('prev_rate') or 14.0)
        new_r = float(release_info.get('new_rate') or 14.0)
        eff_uid = int(admin_id) if admin_id else uid_filter
        matched = await asyncio.to_thread(
            lambda: st.claim_matching_cbr_auto_rules(
                rel_id,
                prev_r,
                new_r,
                uid_filter=eff_uid,
                ignore_base_release=ignore_base_release,
                mark_triggered=(mark_triggered and execute_trades),
                at=now(),
            )
        )
        qmap = await _live_quotes_map(cur_hub) if cur_hub is not None else {}
        opened_trades: list[dict] = []
        preview_orders: list[dict] = []
        errors: list[str] = []
        free_margin_cache: dict[tuple[int, bool], float] = {}

        async def _get_free_margin_for_auto(uid_value: int, demo_value: bool) -> float:
            cache_key = (int(uid_value), bool(demo_value))
            if cache_key not in free_margin_cache:
                if demo_value:
                    acc = await asyncio.to_thread(st.get_demo_account, int(uid_value))
                    rows = await asyncio.to_thread(lambda: st.list_terminal_trades(None, demo_uid=int(uid_value)))
                    start_bal = float(acc.get('starting_balance_rub') or DEMO_DEFAULT_ACCOUNT_RUB)
                    default_dep = float(acc.get('default_order_rub') or 100_000.0)
                else:
                    rows = await asyncio.to_thread(st.list_terminal_trades, None)
                    start_bal = OWNER_ACCOUNT_RUB
                    default_dep = DEFAULT_TRADE_DEPOSIT_RUB
                summary = st.summarize_terminal_trades(
                    rows, qmap,
                    starting_balance_rub=start_bal,
                    deposit_per_trade=default_dep,
                    is_demo=bool(demo_value),
                )
                free_margin_cache[cache_key] = max(
                    0.0,
                    float(summary.get('free_after_pending_rub', summary.get('free_cash_rub', 0.0)) or 0.0),
                )
            return free_margin_cache[cache_key]

        for r in matched:
            uid_r = int(r['uid'])
            if admin_id and uid_r != int(admin_id):
                continue
            is_demo_r = bool(int(r.get('is_demo') or 0))
            dir_s = 'SHORT' if str(r.get('direction') or '').upper() == 'SHORT' else 'LONG'
            tf_s = str(r.get('timeframe') or '15m')
            dep_rub = float(r.get('deposit_rub') or DEFAULT_TRADE_DEPOSIT_RUB)
            raw_lev = float(r.get('leverage') or 1.0)
            tp1_pct = float(r.get('tp1_pct') or 0.0)
            tp_pct = float(r.get('tp_pct') or 0.0)
            sl_pct = float(r.get('sl_pct') or 0.0)
            notify_c = bool(int(r.get('notify_club') or 0)) and (not is_demo_r)
            for sym in r.get('symbols', []):
                q = qmap.get(sym) or {}
                cur_p = float(q.get('price') or 0.0)
                if cur_p <= 0 and cur_hub is not None and hasattr(cur_hub, 'get_candles'):
                    with suppress(Exception):
                        try:
                            fb_c = await cur_hub.get_candles(sym, '15m', lite=True)
                        except TypeError:
                            fb_c = await cur_hub.get_candles(sym, '15m')
                        if fb_c:
                            cur_p = float(fb_c[-1]['c'] or 0.0)
                if cur_p <= 0:
                    errors.append(f'{sym}: нет живой котировки для авто-входа')
                    continue
                decs = max(0, int(q.get('decimals') if q.get('decimals') is not None else (4 if cur_p < 1 else 2)))
                if dir_s == 'LONG':
                    tp1_p = round(cur_p * (1.0 + tp1_pct / 100.0), decs) if tp1_pct > 0 else 0.0
                    tp_p = round(cur_p * (1.0 + tp_pct / 100.0), decs) if tp_pct > 0 else 0.0
                    sl_p = round(cur_p * (1.0 - sl_pct / 100.0), decs) if sl_pct > 0 else 0.0
                else:
                    tp1_p = round(cur_p * (1.0 - tp1_pct / 100.0), decs) if tp1_pct > 0 else 0.0
                    tp_p = round(cur_p * (1.0 - tp_pct / 100.0), decs) if tp_pct > 0 else 0.0
                    sl_p = round(cur_p * (1.0 + sl_pct / 100.0), decs) if sl_pct > 0 else 0.0

                # Clamp leverage safely to broker limits so auto-entry never aborts on a leverage mismatch
                prefix_s, _, code_s = sym.partition(':')
                lev_meta = resolve_tinvest_leverage(sym, q.get('cat') or prefix_s.lower(), code_s or sym)
                if dir_s == 'SHORT' and not bool(q.get('short_enabled', lev_meta['short_enabled'])):
                    errors.append(f'{sym}: шорт запрещён брокером')
                    continue
                cap_lev = float((q.get('max_short_lev') if dir_s == 'SHORT' else q.get('max_long_lev')) or (lev_meta['max_short_lev'] if dir_s == 'SHORT' else lev_meta['max_long_lev']) or 1.0)
                eff_lev = round(max(1.0, min(raw_lev, cap_lev)), 2)

                ticker_lbl = code_s or sym
                title_tr = f'{ticker_lbl}: Авто-вход ЦБ ({prev_r:g}% → {new_r:g}%)'
                note_tr = f'Авто-сценарий ставки ЦБ РФ: {r.get("condition_label") or ""}'.strip()
                if not execute_trades:
                    preview_orders.append({
                        'rule_id': int(r['id']),
                        'symbol': sym,
                        'ticker': ticker_lbl,
                        'direction': dir_s,
                        'entry_price': cur_p,
                        'tp1_price': tp1_p,
                        'tp_price': tp_p,
                        'sl_price': sl_p,
                        'deposit_rub': dep_rub,
                        'leverage': eff_lev,
                        'is_demo': is_demo_r,
                    })
                    continue
                try:
                    eff_dep = dep_rub
                    if is_demo_r and hasattr(st, 'get_demo_account'):
                        d_acc = await asyncio.to_thread(st.get_demo_account, uid_r)
                        eff_dep = min(dep_rub, float(d_acc.get('starting_balance_rub') or DEMO_DEFAULT_ACCOUNT_RUB))
                    free_margin = await _get_free_margin_for_auto(uid_r, is_demo_r)
                    if eff_dep > free_margin + 0.01:
                        errors.append(
                            f'{sym}: недостаточно свободной маржи (нужно {round(eff_dep):,} ₽, доступно {round(free_margin):,} ₽).'.replace(',', ' ')
                        )
                        continue
                    tr = await asyncio.to_thread(
                        lambda _u=uid_r, _s=sym, _tf=tf_s, _d=dir_s, _cp=cur_p, _tp=tp_p, _sl=sl_p, _dep=eff_dep, _tt=title_tr, _nt=note_tr, _nc=notify_c, _tp1=tp1_p, _dm=is_demo_r, _lv=eff_lev: st.create_terminal_trade(
                            _u, _s, _tf, _d, _cp, _tp, _sl, _dep, 0, _tt, _nt, _cp, True, _nc, now(), _tp1,
                            setup_tag='cbr_auto', is_demo=_dm, tp2_price=0.0, trail_pct=0.0, leverage=_lv,
                        )
                    )
                    opened_trades.append(tr)
                    cache_key = (uid_r, is_demo_r)
                    free_margin_cache[cache_key] = max(0.0, free_margin - eff_dep)
                    if ctrl is not None:
                        ev_kind = 'entered' if tr.get('status') == 'active' else 'created'
                        if (not is_demo_r) and hasattr(ctrl, 'notify_trade_event'):
                            asyncio.create_task(ctrl.notify_trade_event(dict(tr, event=ev_kind, notify_club=(1 if notify_c else 0))))
                        elif is_demo_r and hasattr(ctrl, 'notify_demo_trade_event'):
                            asyncio.create_task(ctrl.notify_demo_trade_event(dict(tr, event=ev_kind)))
                except Exception as exc:
                    errors.append(f'{sym}: {exc}')
        return {
            'matched_rules': matched,
            'opened_trades': opened_trades,
            'preview_orders': preview_orders,
            'errors': errors,
        }

    async def _cleanup_hub(a):
        last_quota_chk = [0.0]

        async def _bg_cbr_sniper():
            """Wave-24 — Dedicated Bank of Russia Key Rate watcher (1.5s turbo polling during 13:28–13:45 МСК)."""
            while True:
                sched = cbr_schedule_state()
                if sched['is_turbo_window']:
                    sleep_sec = 1.6
                else:
                    sleep_sec = 30.0 if sched['is_meeting_day'] else _sleep_to_next_db_tick()
                await asyncio.sleep(sleep_sec)
                st_cur = a.get(STORE_KEY) or store
                ctrl_cur = a.get(CTRL_KEY) or controller
                hub_cur = a.get(HUB_KEY) or hub
                if st_cur is None or hub_cur is None or not hasattr(hub_cur, 'get_cbr_live_status'):
                    continue
                try:
                    # Outside meeting day, only poll cbr.ru if at least 1 active CBR rule exists or baseline isn't seeded yet
                    if not sched['is_meeting_day']:
                        def _need_idle_cbr_poll(_st=st_cur):
                            if not _st.get('cbr_seen_release_id'):
                                return True
                            return bool(_st.one('SELECT 1 FROM terminal_cbr_rules WHERE active=1 LIMIT 1'))
                        if not await asyncio.to_thread(_need_idle_cbr_poll):
                            continue
                    cbr_st = await hub_cur.get_cbr_live_status(force=sched['is_turbo_window'])
                    rel = cbr_st.get('release') or {}
                    rel_id = str(rel.get('release_id') or '').strip()
                    if not rel_id:
                        continue
                    seen_id = str(await asyncio.to_thread(st_cur.get, 'cbr_seen_release_id') or '').strip()
                    seen_rate_raw = str(await asyncio.to_thread(st_cur.get, 'cbr_seen_rate') or '').strip()
                    if not seen_id:
                        # Seed baseline on first startup; only treat as live breaking release if published TODAY during turbo window
                        await asyncio.to_thread(st_cur.set, 'cbr_seen_release_id', rel_id)
                        await asyncio.to_thread(st_cur.set, 'cbr_seen_rate', f'{float(cbr_st.get("current_rate") or 14.0):.2f}')
                        if not (rel.get('release_date') == sched['today_msk'] and sched['is_turbo_window']):
                            continue
                    elif seen_id == rel_id:
                        continue

                    # NEW official Bank of Russia Key Rate press release detected!
                    prev_r = float(seen_rate_raw) if seen_rate_raw else float(cbr_st.get('prev_rate') or cbr_st.get('current_rate') or 14.0)
                    new_r = float(cbr_st.get('current_rate') or rel.get('new_rate') or prev_r)
                    await asyncio.to_thread(st_cur.set, 'cbr_seen_release_id', rel_id)
                    await asyncio.to_thread(st_cur.set, 'cbr_seen_rate', f'{new_r:.2f}')

                    event_payload = {
                        'event_id': f'live:{rel_id}',
                        'release_id': rel_id,
                        'release_date': rel.get('release_date') or sched['today_msk'],
                        'prev_rate': prev_r,
                        'new_rate': new_r,
                        'delta_pct': round(new_r - prev_r, 2),
                        'bp_delta': int(round((new_r - prev_r) * 100)),
                        'headline': rel.get('headline') or '',
                        'lead': rel.get('lead') or '',
                        'guidance': rel.get('guidance') or '',
                        'detected_at': now(),
                        'is_simulation': False,
                    }
                    exec_res = await _execute_cbr_release_sniper(
                        st_cur, ctrl_cur, hub_cur, event_payload,
                        uid_filter=(int(admin_id) if admin_id else None),
                        execute_trades=True,
                    )
                    event_payload['opened_trades_summary'] = [
                        {
                            'id': int(t['id']),
                            'symbol': t['symbol'],
                            'direction': t['direction'],
                            'entry_price': t['entry_price'],
                            'tp_price': t['tp_price'],
                            'sl_price': t['sl_price'],
                            'leverage': t.get('leverage', 1.0),
                            'is_demo': int(t.get('is_demo') or 0),
                        }
                        for t in exec_res['opened_trades']
                    ]
                    await asyncio.to_thread(st_cur.set, 'cbr_breaking_event_json', json.dumps(event_payload, ensure_ascii=False))
                    if ctrl_cur is not None and hasattr(ctrl_cur, 'notify_cbr_decision'):
                        asyncio.create_task(ctrl_cur.notify_cbr_decision(event_payload, exec_res['opened_trades'], broadcast_club=False))
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    LOG.debug('CBR sniper background tick skipped: %s', exc)

        async def _bg_setup_radar():
            """Private Author-only radar for fresh high-strength 15m impulse/rebound signals."""
            offsets: dict[str, int] = {}
            seen_setting = 'terminal_setup_radar_seen'
            while True:
                st_cur = a.get(STORE_KEY) or store
                ctrl_cur = a.get(CTRL_KEY) or controller
                hub_cur = a.get(HUB_KEY) or hub
                try:
                    if st_cur is None or hub_cur is None or not hasattr(hub_cur, 'scan_setup_radar'):
                        await asyncio.sleep(30.0)
                        continue
                    enabled = await asyncio.to_thread(st_cur.get, 'terminal_setup_radar_enabled', '0')
                    if str(enabled or '0').strip().lower() not in {'1', 'true', 'yes', 'on'}:
                        await asyncio.sleep(_sleep_to_next_db_tick())
                        continue
                    owner_id = int(a.get(ADMIN_KEY) or admin_id or getattr(ctrl_cur, 'admin', 0) or 0)
                    if owner_id <= 0 or ctrl_cur is None or getattr(ctrl_cur, 'bot', None) is None:
                        await asyncio.sleep(_sleep_to_next_db_tick())
                        continue

                    scan = await hub_cur.scan_setup_radar(offsets)
                    raw_seen = await asyncio.to_thread(st_cur.get, seen_setting, '{}')
                    try:
                        loaded_seen = json.loads(raw_seen) if isinstance(raw_seen, str) else {}
                    except (TypeError, ValueError):
                        loaded_seen = {}
                    if not isinstance(loaded_seen, dict):
                        loaded_seen = {}
                    ts_now = now()
                    cutoff = ts_now - 7 * 86400
                    seen: dict[str, int] = {}
                    for event_key, seen_at in loaded_seen.items():
                        try:
                            stamp = int(seen_at)
                        except (TypeError, ValueError):
                            continue
                        if stamp >= cutoff:
                            seen[str(event_key)] = stamp

                    base = ''
                    get_base = getattr(ctrl_cur, 'terminal_base_url', None)
                    if callable(get_base):
                        with suppress(Exception):
                            base = str(get_base() or '').rstrip('/')
                    for item in scan.get('items') or []:
                        for signal in _setup_radar_matching_signals(item):
                            symbol = str(item.get('symbol') or '').strip()
                            if not symbol or not get_market_session_status(symbol, ts_now).get('open'):
                                continue
                            event_times = item.get('signal_event_ts') or {}
                            try:
                                event_ts = int(event_times.get(signal) or 0)
                            except (AttributeError, TypeError, ValueError):
                                event_ts = 0
                            if event_ts <= 0:
                                event_ts = ts_now - (ts_now % 900)
                            if event_ts < ts_now - 45 * 60 or event_ts > ts_now + 300:
                                continue
                            event_key = f'{symbol}|{signal}|{event_ts}'
                            if event_key in seen:
                                continue

                            ticker = str(item.get('ticker') or symbol)
                            name = re.sub(r'\s+', ' ', str(item.get('name') or '')).strip()
                            title = '🚀 Импульс' if signal == 'impulse' else '🩸 Выкуп пролива'
                            name_line = f' · {name[:54]}' if name and name.casefold() != ticker.casefold() else ''
                            direction = str(item.get('direction') or '').strip().upper()
                            rvol = float(item.get('rvol') or 0)
                            readiness = int(float(item.get('readiness_pct') or 0))
                            try:
                                decimals = max(0, min(6, int(item.get('decimals') or 2)))
                                price_text = f'{float(item.get("price") or 0):.{decimals}f} {str(item.get("currency") or "₽")}'
                            except (TypeError, ValueError):
                                price_text = 'цена н/д'
                            msg = (
                                f'{title} · {ticker}{name_line}\n'
                                f'{direction} · сила {readiness}% · объём {rvol:.1f}×\n'
                                f'Цена: {price_text} · ТФ 15м'
                            )
                            callback = f'u:terminal_sym:{symbol},15m'
                            if base.startswith('https://'):
                                chart_url = f'{base}/terminal?symbol={quote(symbol, safe=":")}&tf=15m'
                                button = InlineKeyboardButton(
                                    text='📈 Открыть график в терминале',
                                    web_app=WebAppInfo(url=chart_url),
                                )
                            else:
                                button = InlineKeyboardButton(
                                    text='📈 Открыть график в терминале',
                                    callback_data=callback[:64],
                                )
                            markup = InlineKeyboardMarkup(inline_keyboard=[[button]])
                            # The scan may finish after a session boundary; re-check immediately before delivery.
                            if not get_market_session_status(symbol).get('open'):
                                continue
                            try:
                                await ctrl_cur.bot.send_message(
                                    owner_id,
                                    msg,
                                    reply_markup=markup,
                                    disable_web_page_preview=True,
                                    parse_mode=None,
                                )
                            except asyncio.CancelledError:
                                raise
                            except Exception as exc:
                                LOG.debug('Setup radar Telegram delivery skipped: %s', exc)
                                continue
                            seen[event_key] = now()
                            if len(seen) > 2000:
                                seen = dict(sorted(seen.items(), key=lambda row: row[1], reverse=True)[:1200])
                            await asyncio.to_thread(
                                st_cur.set,
                                seen_setting,
                                json.dumps(seen, ensure_ascii=False, separators=(',', ':')),
                            )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    LOG.debug('Setup radar background tick skipped: %s', exc)
                await asyncio.sleep(45.0)

        async def _bg_monitor():
            # [has_pending, last_check_monotonic]. Idle checks run every 15 min so Neon can suspend.
            pending_state = [False, -1]
            while True:
                await asyncio.sleep(25.0)
                st_cur = a.get(STORE_KEY) or store
                ctrl_cur = a.get(CTRL_KEY) or controller
                hub_cur = a.get(HUB_KEY) or hub
                if st_cur is None or hub_cur is None:
                    continue
                try:
                    # Flush outbound Render bandwidth bytes accumulated in RAM
                    pend_bw = _OUTBOUND_BYTES_PENDING[0]
                    if pend_bw >= 8192 and hasattr(st_cur, 'add_outbound_bandwidth_bytes'):
                        _OUTBOUND_BYTES_PENDING[0] = 0
                        with suppress(Exception):
                            await asyncio.to_thread(st_cur.add_outbound_bandwidth_bytes, pend_bw)

                    # Periodic Neon storage low-space check for Author (every 30 min)
                    tick_q = _db_tick()
                    if tick_q % 2 == 0 and last_quota_chk[0] != tick_q and ctrl_cur is not None and hasattr(ctrl_cur, 'maybe_notify_storage_low'):
                        last_quota_chk[0] = tick_q
                        with suppress(Exception):
                            await ctrl_cur.maybe_notify_storage_low()

                    # Zero-egress guard: only query market quotes if at least 1 active alert or open trade exists
                    def _has_pending_work(_st=st_cur):
                        a_row = _st.one('SELECT 1 FROM terminal_alerts WHERE active=1 LIMIT 1')
                        if a_row:
                            return True
                        t_row = _st.one("SELECT 1 FROM terminal_trades WHERE status IN ('pending','active') LIMIT 1")
                        return bool(t_row)

                    tick = _db_tick()
                    hinted = WORK_HINT.is_set()
                    if hinted:
                        WORK_HINT.clear()
                    if not (hinted or pending_state[0] or pending_state[1] != tick):
                        continue
                    pending_state[1] = tick
                    pending_state[0] = await asyncio.to_thread(_has_pending_work)
                    if not pending_state[0]:
                        continue
                    qmap_bg = await _live_quotes_map(hub_cur)
                    last_eval_ts[0] = time.monotonic()
                    await _evaluate_alerts_and_trades(st_cur, ctrl_cur, qmap_bg)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    LOG.debug('Background terminal monitor tick error: %s', exc)

        async def _startup_warm():
            hub_cur = a.get(HUB_KEY) or hub
            if hub_cur is None or not hasattr(hub_cur, 'hydrate_from_db'):
                return
            with suppress(Exception):
                await hub_cur.hydrate_from_db()
                tok_str = str(a.get(BOT_TOKEN_KEY) or bot_token or '')
                if type(hub_cur) is MarketHub and (len(tok_str) >= 30 or tok_str == 'preview_token'):
                    await hub_cur.all_instruments()
                    for warm_sym in ('MOEX:SBER', 'MOEX:LKOH', 'INDEX:IMOEX', 'FORTS:USDRUBF', 'CRYPTO:BTCUSDT'):
                        await hub_cur.get_candles(warm_sym, '1H')

        async def _bg_prewarm_top():
            """Keep the 1H history of the top-60 MOEX shares warm in RAM so charts open without waiting."""
            await asyncio.sleep(90)
            last_tick = None
            while True:
                hub_cur = a.get(HUB_KEY) or hub
                tick = _db_tick()
                if isinstance(hub_cur, MarketHub) and tick != last_tick:
                    market_open = bool(get_market_session_status('MOEX:SBER')['open'])
                    # In session: every 30 min (every 2nd tick). Outside: every 6 h (every 24th tick).
                    due = (tick % 2 == 0) if market_open else (tick % 24 == 0)
                    if due or last_tick is None:
                        last_tick = tick
                        if _peak_rss_mb() <= PREWARM_MAX_RSS_MB:
                            with suppress(Exception):
                                await hub_cur.prewarm_top_moex(tf='1H')
                        else:
                            LOG.info('Prewarm skipped: peak RSS above %d MB', PREWARM_MAX_RSS_MB)
                await asyncio.sleep(60)

        async def _bg_tape_recorder():
            """Forward-only CVD recorder: top-60 MOEX shares by turnover, polled every 60s in session."""
            await asyncio.sleep(25)
            while True:
                hub_cur = a.get(HUB_KEY) or hub
                if isinstance(hub_cur, MarketHub):
                    with suppress(Exception):
                        await hub_cur.run_tape_recorder_once()
                await asyncio.sleep(60)

        warm_task = asyncio.create_task(_startup_warm())
        tape_task = asyncio.create_task(_bg_tape_recorder())
        prewarm_task = asyncio.create_task(_bg_prewarm_top())
        # Trading loops (monitor of trades/alerts, CBR sniper, setup radar) are off unless TERMINAL_TRADING=1.
        # Off means no periodic DB work, so Neon compute can suspend.
        tr_on = trading_enabled()
        mon_task = asyncio.create_task(_bg_monitor()) if tr_on else None
        cbr_task = asyncio.create_task(_bg_cbr_sniper()) if tr_on else None
        radar_task = asyncio.create_task(_bg_setup_radar()) if tr_on else None
        try:
            yield
        finally:
            warm_task.cancel()
            tape_task.cancel()
            prewarm_task.cancel()
            for t_opt in (mon_task, cbr_task, radar_task):
                if t_opt is not None:
                    t_opt.cancel()
            for t_bg in (warm_task, tape_task, prewarm_task, mon_task, cbr_task, radar_task):
                if t_bg is None:
                    continue
                try:
                    await t_bg
                except asyncio.CancelledError:
                    pass
            cur_hub = a.get(HUB_KEY)
            if cur_hub is not None:
                await cur_hub.close()

    app.cleanup_ctx.append(_cleanup_hub)

    def _ctx(request: web.Request):
        st = request.app.get(STORE_KEY) or store
        adm = int(request.app.get(ADMIN_KEY) or admin_id or 0)
        tok = request.app.get(BOT_TOKEN_KEY) or bot_token or ''
        ctrl = request.app.get(CTRL_KEY) or controller
        cur_hub = request.app.get(HUB_KEY) or hub
        return st, adm, tok, ctrl, cur_hub

    def _private_json_resp(request: web.Request, payload: dict, status: int = 200) -> web.Response:
        resp = _json_resp(request, payload, status=status)
        resp.headers['Cache-Control'] = 'no-store, private'
        resp.headers['Pragma'] = 'no-cache'
        return resp

    auth_cache: dict[tuple[int, str], tuple[float, int | None, str]] = {}
    setups_cache: dict[tuple[int, str], tuple[float, list[dict]]] = {}
    unlock_tickets: dict[str, tuple[float, int, str, str]] = {}

    def _clean_dev_id(raw_dev: str) -> str:
        return re.sub(r'[^A-Za-z0-9._-]', '', str(raw_dev or ''))[:64]

    async def _verify_token_cached(st, adm: int, raw_token: str) -> tuple[int | None, str]:
        epoch = getattr(st, '_auth_epoch', 0)
        key = (epoch, f'tok:{raw_token}')
        now_m = time.monotonic()
        hit = auth_cache.get(key)
        if hit and (now_m - hit[0]) < 15.0:
            return hit[1], hit[2]

        def _check():
            uid_val = st.verify_terminal_token(raw_token)
            if not uid_val:
                return None, 'unauthorized'
            ok, rl = st.can_access_terminal(uid_val, adm, now())
            return (uid_val, rl) if ok else (None, rl)

        uid_res, role_res = await asyncio.to_thread(_check)
        if len(auth_cache) > 512:
            auth_cache.clear()
        auth_cache[key] = (time.monotonic(), uid_res, role_res)
        return uid_res, role_res

    async def _cached_setups(st, symbol: str | None, limit: int = 40) -> list[dict]:
        epoch = getattr(st, '_setups_epoch', 0)
        key = (epoch, f'{symbol or "*"}:{limit}')
        now_m = time.monotonic()
        hit = setups_cache.get(key)
        if hit and (now_m - hit[0]) < 30.0:
            return hit[1]
        rows = await asyncio.to_thread(st.list_terminal_setups, symbol, limit)
        if len(setups_cache) > 256:
            setups_cache.clear()
        setups_cache[key] = (time.monotonic(), rows)
        return rows

    async def _authenticate(request: web.Request) -> tuple[int | None, str, str | None]:
        st, adm, tok, _, _ = _ctx(request)
        if st is None:
            return None, 'starting', None

        # 1. Explicit X-Terminal-Token header (sent by unlocked tab JS & automated API clients; ?t= query links disabled!)
        header_tok = request.headers.get('X-Terminal-Token', '').strip()
        if header_tok:
            uid, role = await _verify_token_cached(st, adm, header_tok)
            if not uid:
                return None, role, None
            dev_id = _clean_dev_id(request.headers.get('X-Device-Id', '') or request.cookies.get(DEV_COOKIE_NAME, ''))
            if len(dev_id) >= 8 and hasattr(st, 'bind_terminal_device'):
                ua_lbl = (request.headers.get('User-Agent') or '')[:80]
                ok_dev, _ = await asyncio.to_thread(st.bind_terminal_device, uid, dev_id, ua_lbl, MAX_TERMINAL_DEVICES)
                if not ok_dev:
                    return None, 'device_limit', None
            return uid, role, None

        # 2. Telegram Mini App HMAC-verified header (for API endpoints)
        init_data = request.headers.get('X-Telegram-Init-Data', '').strip()
        if init_data and tok:
            uid = verify_telegram_webapp_init_data(init_data, tok)
            if not uid:
                return None, 'unauthorized', None
            t_now = now()
            allowed, role = await asyncio.to_thread(st.can_access_terminal, uid, adm, t_now)
            if not allowed:
                return None, role, None
            return uid, role, None

        # 3. Persistent HttpOnly device-bound auth cookie (remembers login across F5 / browser restarts)
        cookie_tok = (request.cookies.get(AUTH_COOKIE_NAME) or '').strip()
        if cookie_tok:
            uid, role = await _verify_token_cached(st, adm, cookie_tok)
            if not uid:
                return None, role, None
            dev_id = _clean_dev_id(request.headers.get('X-Device-Id', '') or request.cookies.get(DEV_COOKIE_NAME, ''))
            if len(dev_id) < 8:
                return None, 'unauthorized', None
            if hasattr(st, 'bind_terminal_device'):
                ua_lbl = (request.headers.get('User-Agent') or '')[:80]
                ok_dev, _ = await asyncio.to_thread(st.bind_terminal_device, uid, dev_id, ua_lbl, MAX_TERMINAL_DEVICES)
                if not ok_dev:
                    return None, 'device_limit', None
            return uid, role, None

        return None, 'unauthorized', None

    async def terminal_page(request: web.Request) -> web.Response:
        st, adm, _, ctrl, _ = _ctx(request)
        uid: int | None = None
        role = 'unauthorized'
        clear_stale_cookie = False

        # Anti-sharing invariant: ?t= query links are strictly forbidden (always 403).
        if 't' in request.query:
            uid, role = None, 'unauthorized'
        elif 'unlock' in request.query:
            unlock_code = request.query.get('unlock', '').strip()
            now_m = time.monotonic()
            for k_old in [k for k, v in unlock_tickets.items() if (now_m - v[0]) > 30.0]:
                unlock_tickets.pop(k_old, None)
            ticket = unlock_tickets.pop(unlock_code, None)
            if ticket and (now_m - ticket[0]) <= 30.0 and st is not None:
                t_uid, t_tok, t_dev = ticket[1], ticket[2], ticket[3]
                v_uid, v_role = await _verify_token_cached(st, adm, t_tok)
                if v_uid and v_uid == t_uid:
                    cookie_dev = _clean_dev_id(request.cookies.get(DEV_COOKIE_NAME, ''))
                    if not cookie_dev or cookie_dev == t_dev:
                        uid, role = v_uid, v_role
        elif request.headers.get('X-Terminal-Token', '').strip() or request.cookies.get(AUTH_COOKIE_NAME, '').strip():
            uid, role, _ = await _authenticate(request)
            if not uid and request.cookies.get(AUTH_COOKIE_NAME):
                clear_stale_cookie = True

        if not uid:
            uname = ''
            if ctrl is not None:
                try:
                    uname = await ctrl.bot_username()
                except Exception:
                    uname = ''
            denied_resp = web.Response(text=_denied_html(role, uname), content_type='text/html', status=403)
            if clear_stale_cookie:
                denied_resp.del_cookie(AUTH_COOKIE_NAME, path='/')
            return denied_resp

        unlock_code = request.query.get('unlock', '').strip()

        etag, raw_html, gz_html = await asyncio.to_thread(_load_ui_blobs)
        headers = {'ETag': etag, 'Cache-Control': 'no-store', 'Vary': 'Accept-Encoding'}
        if not unlock_code and request.headers.get('If-None-Match') == etag:
            return web.Response(status=304, headers=headers)
        if 'gzip' in request.headers.get('Accept-Encoding', ''):
            headers['Content-Encoding'] = 'gzip'
            resp = web.Response(body=gz_html, content_type='text/html', charset='utf-8', headers=headers)
        else:
            resp = web.Response(body=raw_html, content_type='text/html', charset='utf-8', headers=headers)
        return resp

    def _require_json_auth(handler):
        async def _wrapped(request: web.Request) -> web.Response:
            uid, role, _ = await _authenticate(request)
            if not uid:
                return _json_resp(request, {'ok': False, 'error': role}, status=403)
            return await handler(request, uid, role)
        return _wrapped

    async def api_terminal_login(request: web.Request) -> web.Response:
        st, adm, _, _, _ = _ctx(request)
        if st is None:
            return _json_resp(request, {'ok': False, 'error': 'starting'}, status=503)
        try:
            body = await request.json()
        except Exception:
            return _json_resp(request, {'ok': False, 'error': 'bad_json'}, status=400)
        raw_tok = str(body.get('token') or '').strip()
        if not raw_tok:
            return _json_resp(request, {'ok': False, 'error': 'unauthorized'}, status=403)
        uid, role = await _verify_token_cached(st, adm, raw_tok)
        if not uid:
            return _json_resp(request, {'ok': False, 'error': role}, status=403)

        dev_id = _clean_dev_id(request.cookies.get(DEV_COOKIE_NAME, '') or body.get('device_id', ''))
        if len(dev_id) < 10:
            dev_id = 'dev_' + secrets.token_hex(16)
        ua_lbl = (request.headers.get('User-Agent') or '')[:80]
        ok_dev, dev_cnt = await asyncio.to_thread(
            st.bind_terminal_device, uid, dev_id, ua_lbl, MAX_TERMINAL_DEVICES, login=True,
        )
        if not ok_dev:
            return _json_resp(
                request,
                {'ok': False, 'error': 'device_limit', 'devices_used': dev_cnt, 'max_devices': MAX_TERMINAL_DEVICES},
                status=403,
            )

        now_m = time.monotonic()
        if len(unlock_tickets) > 512:
            for k_old in [k for k, v in unlock_tickets.items() if (now_m - v[0]) > 30.0]:
                unlock_tickets.pop(k_old, None)
        ticket = secrets.token_urlsafe(24)
        unlock_tickets[ticket] = (now_m, uid, raw_tok, dev_id)

        resp = _json_resp(request, {
            'ok': True,
            'uid': uid,
            'role': role,
            'unlock': ticket,
            'device_id': dev_id,
            'devices_used': dev_cnt,
            'max_devices': MAX_TERMINAL_DEVICES,
        })
        remember = bool(body.get('remember', True))
        resp.set_cookie(
            DEV_COOKIE_NAME,
            dev_id,
            max_age=365 * 86400,
            httponly=True,
            samesite='Lax',
            secure=request.scheme == 'https',
            path='/',
        )
        auth_cookie_kw = {
            'httponly': True,
            'samesite': 'Lax',
            'secure': request.scheme == 'https',
            'path': '/',
        }
        if remember:
            auth_cookie_kw['max_age'] = 90 * 86400
        resp.set_cookie(AUTH_COOKIE_NAME, raw_tok, **auth_cookie_kw)
        return resp

    async def api_terminal_logout(_request: web.Request) -> web.Response:
        resp = web.json_response({'ok': True})
        resp.del_cookie(COOKIE_NAME, path='/')
        resp.del_cookie(AUTH_COOKIE_NAME, path='/')
        return resp

    async def _build_trade_bundle(st, uid: int, role: str, qmap: dict[str, dict]) -> dict:
        is_trial_role = role == 'trial'
        owner_hidden = bool(st.is_owner_account_hidden()) or is_trial_role

        def _trim_trade_cards(summary: dict, all_rows: list[dict]) -> None:
            # Keep the response/UI light, but never hide a live or pending position just
            # because more than 60 newer closed trades exist. Metrics use the full ledger.
            keep_ids = {int(t['id']) for t in all_rows[:60]}
            keep_ids.update(
                int(t['id']) for t in all_rows if t.get('status') in {'active', 'pending'}
            )
            summary['trades'] = [
                t for t in summary.get('trades', []) if int(t.get('id') or 0) in keep_ids
            ]

        if role == 'admin':
            raw_trades = await asyncio.to_thread(st.list_terminal_trades, None)
            owner_sum = st.summarize_terminal_trades(
                raw_trades, qmap,
                starting_balance_rub=OWNER_ACCOUNT_RUB,
                deposit_per_trade=DEFAULT_TRADE_DEPOSIT_RUB,
                is_demo=False,
            )
            _trim_trade_cards(owner_sum, raw_trades)
            return {
                'account_mode': 'owner',
                'owner_account_hidden': bool(st.is_owner_account_hidden()),
                'owner_account_visible': not bool(st.is_owner_account_hidden()),
                'account_config': {
                    'mode': 'owner',
                    'starting_balance_rub': OWNER_ACCOUNT_RUB,
                    'default_order_rub': DEFAULT_TRADE_DEPOSIT_RUB,
                    'fixed_order_rub': 0.0,
                    'min_account_rub': OWNER_ACCOUNT_RUB,
                    'max_account_rub': OWNER_ACCOUNT_RUB,
                    'min_order_rub': DEMO_MIN_ORDER_RUB,
                },
                'trade_summary': owner_sum,
                'demo_trade_summary': None,
            }
        if owner_hidden:
            demo_acc, raw_demo = await asyncio.gather(
                asyncio.to_thread(st.get_demo_account, uid),
                asyncio.to_thread(lambda: st.list_terminal_trades(None, demo_uid=uid)),
            )
            owner_sum = None
        else:
            raw_owner, demo_acc, raw_demo = await asyncio.gather(
                asyncio.to_thread(st.list_terminal_trades, None),
                asyncio.to_thread(st.get_demo_account, uid),
                asyncio.to_thread(lambda: st.list_terminal_trades(None, demo_uid=uid)),
            )
            owner_sum = st.summarize_terminal_trades(
                raw_owner, qmap,
                starting_balance_rub=OWNER_ACCOUNT_RUB,
                deposit_per_trade=DEFAULT_TRADE_DEPOSIT_RUB,
                is_demo=False,
            )
            _trim_trade_cards(owner_sum, raw_owner)
        demo_sum = st.summarize_terminal_trades(
            raw_demo, qmap,
            starting_balance_rub=float(demo_acc['starting_balance_rub']),
            deposit_per_trade=float(demo_acc['default_order_rub']),
            is_demo=True,
        )
        _trim_trade_cards(demo_sum, raw_demo)
        return {
            'account_mode': 'demo',
            'owner_account_hidden': owner_hidden,
            'owner_account_visible': not owner_hidden,
            'account_config': {
                'mode': 'demo',
                'starting_balance_rub': float(demo_acc['starting_balance_rub']),
                'default_order_rub': float(demo_acc['default_order_rub']),
                'fixed_order_rub': 0.0,
                'min_account_rub': DEMO_MIN_ACCOUNT_RUB,
                'max_account_rub': DEMO_MAX_ACCOUNT_RUB,
                'min_order_rub': DEMO_MIN_ORDER_RUB,
            },
            'trade_summary': owner_sum,
            'demo_trade_summary': demo_sum,
        }

    @_require_json_auth
    async def api_bootstrap(request: web.Request, uid: int, role: str) -> web.Response:
        st, _, _, ctrl, cur_hub = _ctx(request)
        is_trial = role == 'trial'
        prefs, setups_raw, qmap, alerts = await asyncio.gather(
            asyncio.to_thread(st.get_terminal_prefs, uid),
            _cached_setups(st, None, 40),
            cur_hub.quotes_map(),
            asyncio.to_thread(st.list_user_terminal_alerts, uid, False),
        )
        bundle = await _build_trade_bundle(st, uid, role, qmap)
        wl_quotes = [qmap[s] for s in prefs['watchlist'] if s in qmap]
        # 24h Trial mode: full terminal + Demo account unlocked, Author Setups locked with teaser count
        locked_setups_count = len(setups_raw) if is_trial else 0
        setups = [] if is_trial else setups_raw
        setup_symbols = [] if is_trial else sorted({s['symbol'] for s in setups})
        cur_tok = cur_hub.current_tinvest_token() if hasattr(cur_hub, 'current_tinvest_token') else ''
        breadth = await cur_hub.get_market_breadth(qmap) if hasattr(cur_hub, 'get_market_breadth') else {}
        ref_code = (
            (await asyncio.to_thread(st.ensure_referral_code, uid))
            if hasattr(st, 'ensure_referral_code')
            else (str(int(uid)) if int(uid or 0) > 0 else '')
        )
        bot_uname = ''
        if ctrl is not None and hasattr(ctrl, 'bot_username'):
            with suppress(Exception):
                bot_uname = await ctrl.bot_username()
        ref_link = f'https://t.me/{bot_uname}?start=ref_{ref_code}' if (bot_uname and ref_code) else ''
        trial_info = (await asyncio.to_thread(st.get_terminal_trial, uid, now())) if (is_trial and hasattr(st, 'get_terminal_trial')) else None
        tour_enabled = await asyncio.to_thread(st.is_demo_tournament_enabled) if hasattr(st, 'is_demo_tournament_enabled') else False
        bound_ref = (await asyncio.to_thread(st.get_bound_referrer, uid)) if hasattr(st, 'get_bound_referrer') else None
        payload = {
            'ok': True,
            'uid': uid,
            'role': role,
            'is_admin': role == 'admin',
            'is_trial': is_trial,
            'trial': trial_info,
            'locked_setups_count': locked_setups_count,
            'tinvest_active': bool(cur_tok),
            'market_breadth': breadth,
            'tournament_enabled': bool(tour_enabled),
            'referral_code': ref_code,
            'referral_link': ref_link,
            'bound_referrer_id': int(bound_ref['inviter_id']) if bound_ref else 0,
            'bot_username': bot_uname,
            'club_handle': '@TradingGuru',
            'prefs': prefs,
            'watchlist_quotes': wl_quotes,
            'setups': setups,
            'setup_symbols': setup_symbols,
            'alerts': alerts,
            **bundle,
        }
        def_ch = int(getattr(ctrl, 'channel', 0) or 0) if ctrl is not None else 0
        if role == 'admin':
            payload['tinvest_masked'] = (cur_tok[:4] + '…' + cur_tok[-4:]) if len(cur_tok) >= 10 else ('***' if cur_tok else '')
            chs = await asyncio.to_thread(
                lambda: st.list_club_channels(only_enabled=True, default_channel=def_ch, default_title='Закрытый канал / чат клуба')
            )
            payload['club_channels'] = [
                {'chat_id': str(c['chat_id']), 'title': str(c.get('title') or c['chat_id'])}
                for c in chs if int(c.get('chat_id') or 0) != 0
            ]
            payload['public_case_channel'] = str(await asyncio.to_thread(st.get, 'public_case_channel') or '')
            if hasattr(st, 'get_storage_quota_report'):
                payload['storage_quota'] = await asyncio.to_thread(st.get_storage_quota_report)
        else:
            payload['club_channels'] = []
        payload['trading_enabled'] = trading_enabled()
        return _json_resp(request, payload)

    @_require_json_auth
    async def api_instruments(request: web.Request, _uid: int, _role: str) -> web.Response:
        _, _, _, _, cur_hub = _ctx(request)
        q = (request.query.get('q') or '').strip().lower()
        cat = (request.query.get('cat') or 'all').strip().lower()
        items = await cur_hub.all_instruments()
        if cat == 'commodity':
            items = [it for it in items if it.get('is_commodity')]
        elif cat and cat != 'all':
            items = [it for it in items if it['cat'] == cat]
        if q:
            matched = [
                it for it in items
                if q in it['ticker'].lower()
                or q in it['name'].lower()
                or q in str(it.get('short') or '').lower()
                or q in it['symbol'].lower()
            ]
            matched.sort(
                key=lambda it: (
                    it['ticker'].lower() == q,
                    str(it.get('short') or '').lower().startswith(q),
                    it['ticker'].lower().startswith(q),
                    q in it['ticker'].lower(),
                    float(it.get('turnover') or 0.0),
                ),
                reverse=True,
            )
            items = matched
        return _json_resp(request, {'ok': True, 'total': len(items), 'items': items[:1500]})

    def _validate_trade_leverage(sym: str, direction: str, raw_lev: float, qmap: dict[str, dict]) -> tuple[float, str | None]:
        prefix, _, code = (sym or '').partition(':')
        q = qmap.get(sym) or {}
        lev_meta = resolve_tinvest_leverage(sym, q.get('cat') or prefix.lower(), code or sym)
        max_long = float(q.get('max_long_lev') or lev_meta['max_long_lev'] or 1.0)
        max_short = float(q.get('max_short_lev') or lev_meta['max_short_lev'] or 0.0)
        short_ok = bool(q.get('short_enabled', lev_meta['short_enabled']))
        dir_up = str(direction or 'LONG').strip().upper()
        req = max(1.0, float(raw_lev or 1.0))
        if dir_up == 'SHORT' and not short_ok:
            return 1.0, f'Шорт по {sym} запрещён риск-параметрами брокера Т-Инвестиции (немаржинальная бумага)'
        cap = max_short if dir_up == 'SHORT' else max_long
        if req > cap + 0.01:
            return cap, f'Максимальное плечо Т-Инвестиций для {sym} ({dir_up}) — {cap:g}x'
        return round(req, 2), None

    @_require_json_auth
    async def api_quotes(request: web.Request, _uid: int, _role: str) -> web.Response:
        st, _, _, ctrl, cur_hub = _ctx(request)
        raw = (request.query.get('symbols') or '').strip()
        wanted = [s.strip() for s in raw.split(',') if s.strip()][:120]
        qmap = await _live_quotes_map(cur_hub)
        await _maybe_eval_on_traffic(st, ctrl, qmap, target_hub=cur_hub, quotes_are_fresh=True)
        breadth = await cur_hub.get_market_breadth(qmap) if hasattr(cur_hub, 'get_market_breadth') else None
        out = [qmap[s] for s in wanted if s in qmap]
        return _json_resp(request, {'ok': True, 'quotes': out, 'market_breadth': breadth})

    @_require_json_auth
    async def api_candles(request: web.Request, uid: int, _role: str) -> web.Response:
        st, _, _, ctrl, cur_hub = _ctx(request)
        symbol = (request.query.get('symbol') or 'MOEX:SBER').strip()
        tf = (request.query.get('tf') or '1H').strip()
        is_poll = request.query.get('poll') == '1'
        is_lite = request.query.get('lite') == '1'
        before_raw = (request.query.get('before') or '').strip()
        before_ts = int(before_raw) if before_raw.isdigit() and int(before_raw) > 0 else None
        if tf not in TF_SECONDS:
            tf = '1H'

        async def _hub_candles(sym: str, timeframe: str, b_ts: int | None = None, *, lite_mode: bool = False):
            if b_ts is not None:
                try:
                    return await cur_hub.get_candles(sym, timeframe, before_ts=b_ts)
                except TypeError:
                    all_c = await cur_hub.get_candles(sym, timeframe)
                    return [c for c in all_c if c['t'] < b_ts]
            if lite_mode:
                try:
                    return await cur_hub.get_candles(sym, timeframe, lite=True)
                except TypeError:
                    return await cur_hub.get_candles(sym, timeframe)
            if is_poll:
                try:
                    return await cur_hub.get_candles(sym, timeframe, allow_stale=False, tail=True)
                except TypeError:
                    return await cur_hub.get_candles(sym, timeframe)
            return await cur_hub.get_candles(sym, timeframe)

        if is_lite:
            lite_c = await _hub_candles(symbol, tf, None, lite_mode=True)
            return _json_resp(request, {
                'ok': True,
                'tf': tf,
                'lite': True,
                'candles': [{'t': c['t'], 'o': c['o'], 'h': c['h'], 'l': c['l'], 'c': c['c'], 'v': c.get('v', 0)} for c in lite_c],
            })

        if before_ts is not None:
            older_candles = await _hub_candles(symbol, tf, before_ts)
            return _json_resp(request, {
                'ok': True,
                'tf': tf,
                'before': before_ts,
                'candles': older_candles,
                'has_more': len(older_candles) >= 20,
            })

        async def _fast_qmap():
            if hasattr(cur_hub, 'peek_quotes_map'):
                peeked = cur_hub.peek_quotes_map()
                if peeked:
                    return peeked
            try:
                return await asyncio.wait_for(asyncio.shield(cur_hub.quotes_map()), timeout=1.2)
            except Exception:
                return {}

        if is_poll:
            candles, qmap, sym_setups = await asyncio.gather(
                _hub_candles(symbol, tf),
                _fast_qmap(),
                _cached_setups(st, symbol, 10),
            )
            user_drawings = None
            out_candles = candles[-3:]
        else:
            candles, qmap, user_drawings, sym_setups = await asyncio.gather(
                _hub_candles(symbol, tf),
                _fast_qmap(),
                asyncio.to_thread(st.get_terminal_drawings, uid, symbol, tf),
                _cached_setups(st, symbol, 10),
            )
            out_candles = candles
        # _fast_qmap is intentionally display-only: it may be a cached/peeked snapshot.
        # Trade and alert evaluation runs from /quotes, /trades, or the strict background monitor.
        fb_lev = resolve_tinvest_leverage(symbol, symbol.partition(':')[0].lower(), symbol.partition(':')[2] or symbol)
        raw_meta = qmap.get(symbol)
        meta = ({**fb_lev, **dict(raw_meta)} if raw_meta else {
            'symbol': symbol,
            'ticker': symbol.partition(':')[2] or symbol,
            'name': symbol,
            'cat': symbol.partition(':')[0].lower(),
            'currency': '₽' if symbol.startswith(('MOEX:', 'INDEX:')) else ('пт' if symbol.startswith('FORTS:') else '$'),
            'decimals': 2,
            'price': candles[-1]['c'] if candles else 0,
            'change_pct': 0.0,
            'data_source': (
                ('tinvest' if (hasattr(cur_hub, 'current_tinvest_token') and cur_hub.current_tinvest_token()) else 'moex_iss')
                if symbol.startswith(('MOEX:', 'FORTS:', 'INDEX:'))
                else ('yahoo_live' if symbol.startswith('NASDAQ:') else ('okx' if symbol.startswith('CRYPTO_FUT:') else 'binance'))
            ),
            **fb_lev,
        })
        mkt_st_meta = get_market_session_status(symbol)
        meta['market_open'] = bool(mkt_st_meta['open'])
        meta['market_status'] = mkt_st_meta
        is_trial_role = _role == 'trial'
        if is_trial_role:
            sym_setups_out = []
            active_setup = None
            locked_sym_setups = len(sym_setups)
        else:
            sym_setups_out = sym_setups
            exact_setup = next((s for s in sym_setups if s['timeframe'] == tf), None)
            active_setup = exact_setup or (sym_setups[0] if sym_setups else None)
            locked_sym_setups = 0
        payload = {
            'ok': True,
            'meta': meta,
            'tf': tf,
            'poll': is_poll,
            'candles': out_candles,
            'author_setup': active_setup,
            'symbol_setups': sym_setups_out,
            'locked_symbol_setups': locked_sym_setups,
        }
        if user_drawings is not None:
            payload['user_drawings'] = user_drawings
        if not is_poll:
            last_p_val = float(meta.get('price') or (candles[-1]['c'] if candles else 0) or 0)
            coros = []
            keys_c = []
            if hasattr(cur_hub, 'get_derivative_sentiment'):
                keys_c.append('deriv_sentiment')
                coros.append(cur_hub.get_derivative_sentiment(symbol, last_p_val, qmap))
            if hasattr(cur_hub, 'get_corporate_events'):
                keys_c.append('corp_events')
                async def _call_corp():
                    try:
                        return await cur_hub.get_corporate_events(symbol, last_p_val, True)
                    except TypeError:
                        return await cur_hub.get_corporate_events(symbol, last_p_val)
                coros.append(_call_corp())
            if hasattr(cur_hub, 'get_relative_strength'):
                keys_c.append('rs_info')
                coros.append(cur_hub.get_relative_strength(symbol, tf, candles, qmap))
            if coros:
                async def _timed_extra(co):
                    try:
                        return await asyncio.wait_for(asyncio.shield(co), timeout=0.85)
                    except Exception:
                        return None
                extra_res = await asyncio.gather(*(_timed_extra(co) for co in coros))
                for k_name, val in zip(keys_c, extra_res):
                    if val:
                        payload[k_name] = val
        return _json_resp(request, payload)

    @_require_json_auth
    async def api_save_drawings(request: web.Request, uid: int, _role: str) -> web.Response:
        st, _, _, _, _ = _ctx(request)
        body = await request.json()
        symbol = str(body.get('symbol') or '')
        tf = str(body.get('tf') or '1H')
        drawings = body.get('drawings')
        if not isinstance(drawings, list):
            return _json_resp(request, {'ok': False, 'error': 'invalid_drawings'}, status=400)
        await asyncio.to_thread(st.save_terminal_drawings, uid, symbol, tf, drawings, now())
        return _json_resp(request, {'ok': True})

    @_require_json_auth
    async def api_save_prefs(request: web.Request, uid: int, _role: str) -> web.Response:
        st, _, _, _, _ = _ctx(request)
        body = await request.json()
        saved = await asyncio.to_thread(
            st.save_terminal_prefs,
            uid,
            body.get('watchlist'),
            body.get('indicators'),
            body.get('last_symbol'),
            body.get('last_tf'),
            now(),
        )
        return _json_resp(request, {'ok': True, 'prefs': saved})

    @_require_json_auth
    async def api_publish_setup(request: web.Request, uid: int, role: str) -> web.Response:
        if role != 'admin':
            return _json_resp(request, {'ok': False, 'error': 'admin_only'}, status=403)
        st, _, _, ctrl, cur_hub = _ctx(request)
        body = await request.json()
        symbol = str(body.get('symbol') or '').strip()
        tf = str(body.get('tf') or '1H').strip()
        title = str(body.get('title') or '').strip()
        note = str(body.get('note') or '').strip()
        drawings = body.get('drawings') if isinstance(body.get('drawings'), list) else []
        indicators = body.get('indicators') if isinstance(body.get('indicators'), dict) else {}
        notify_club = bool(body.get('notify_club', True))
        qmap = await cur_hub.quotes_map()
        cur_p = float((qmap.get(symbol) or {}).get('price') or 0)
        pub_mode = 'scheduled' if str(body.get('publish_mode') or '').strip().lower() == 'scheduled' else 'now'
        trig_price = float(body.get('trigger_price') or 0.0)
        ref_price = float(body.get('ref_price') or cur_p or 0.0)
        trade_cfg = body.get('trade')
        trade_enabled = isinstance(trade_cfg, dict) and bool(trade_cfg.get('enabled'))
        dir_s = 'LONG'
        eff_lev = 1.0
        market_now_flag = False
        dep_val = DEFAULT_TRADE_DEPOSIT_RUB
        if trade_enabled:
            mkt_st = get_market_session_status(symbol)
            if not mkt_st['open']:
                return _json_resp(request, {
                    'ok': False,
                    'market_closed': True,
                    'market_status': mkt_st,
                    'error': mkt_st['reason'],
                }, status=400)
            dir_s = str(trade_cfg.get('direction') or 'LONG')
            eff_lev, lev_err = _validate_trade_leverage(symbol, dir_s, float(trade_cfg.get('leverage') or 1.0), qmap)
            if lev_err:
                return _json_resp(request, {'ok': False, 'error': lev_err}, status=400)
            market_now_flag = False if pub_mode == 'scheduled' and 'market_now' not in trade_cfg else bool(trade_cfg.get('market_now'))
            req_dep = _parse_rub_amount(trade_cfg.get('deposit_rub'), DEFAULT_TRADE_DEPOSIT_RUB)
            if req_dep <= 0:
                req_dep = DEFAULT_TRADE_DEPOSIT_RUB
            raw_owner_trades = await asyncio.to_thread(st.list_terminal_trades, None)
            owner_cur_sum = st.summarize_terminal_trades(
                raw_owner_trades, qmap,
                starting_balance_rub=OWNER_ACCOUNT_RUB,
                deposit_per_trade=DEFAULT_TRADE_DEPOSIT_RUB,
                is_demo=False,
            )
            max_owner_allowed = min(
                DEMO_MAX_ACCOUNT_RUB,
                max(0.0, float(owner_cur_sum.get('free_after_pending_rub', owner_cur_sum.get('free_cash_rub', 0.0)) or 0.0)),
            )
            if req_dep < DEMO_MIN_ORDER_RUB:
                return _json_resp(request, {'ok': False, 'error': 'Минимальная сумма входа в сделку — 1 000 ₽'}, status=400)
            if req_dep > max_owner_allowed:
                return _json_resp(request, {
                    'ok': False,
                    'error': f'Запрошенная маржа ({round(req_dep):,} ₽) превышает свободные средства счёта Автора ({round(max_owner_allowed):,} ₽). Уменьшите сумму или освободите маржу.'.replace(',', ' '),
                }, status=400)
            dep_val = round(req_dep, 2)
        if trig_price <= 0 and trade_enabled:
            trig_price = float(trade_cfg.get('entry_price') or 0.0)
        trig_side = str(body.get('trigger_side') or '').strip().lower()
        if trig_side not in {'above', 'below'} and trig_price > 0 and ref_price > 0:
            if trig_price > ref_price * 1.0002:
                trig_side = 'above'
            elif trig_price < ref_price * 0.9998:
                trig_side = 'below'
            else:
                trig_side = ''
        if trade_enabled:
            # Validate levels BEFORE saving the setup: a rejected trade must not leave a published orphan idea.
            try:
                st.check_trade_levels(
                    symbol, dir_s, float(trade_cfg.get('entry_price') or trig_price or cur_p),
                    float(trade_cfg.get('tp_price') or 0), float(trade_cfg.get('sl_price') or 0),
                    tp1=float(trade_cfg.get('tp1_price') or 0), tp2=float(trade_cfg.get('tp2_price') or 0),
                )
            except ValueError as exc:
                return _json_resp(request, {'ok': False, 'error': str(exc)}, status=400)
        sid = await asyncio.to_thread(
            lambda: st.save_terminal_setup(
                uid, symbol, tf, title, note, drawings, indicators, now(),
                publish_mode=pub_mode, trigger_price=trig_price, trigger_side=trig_side, ref_price=ref_price,
            )
        )
        created_trade = None
        if trade_enabled:
            try:
                created_trade = await asyncio.to_thread(
                    lambda: st.create_terminal_trade(
                        uid,
                        symbol,
                        tf,
                        dir_s,
                        float(trade_cfg.get('entry_price') or trig_price or cur_p),
                        float(trade_cfg.get('tp_price') or 0),
                        float(trade_cfg.get('sl_price') or 0),
                        dep_val,
                        sid,
                        title,
                        note,
                        cur_p,
                        market_now_flag,
                        notify_club,
                        now(),
                        float(trade_cfg.get('tp1_price') or 0),
                        setup_tag=str(trade_cfg.get('setup_tag') or ''),
                        tp2_price=float(trade_cfg.get('tp2_price') or 0),
                        trail_pct=float(trade_cfg.get('trail_pct') or 0),
                        leverage=eff_lev,
                    )
                )
            except ValueError as exc:
                return _json_resp(request, {'ok': False, 'error': str(exc)}, status=400)
        post_to_channels = bool(body.get('post_to_channels'))
        raw_ch_ids = body.get('channel_ids') if isinstance(body.get('channel_ids'), list) else []
        ch_ids = [int(x) for x in raw_ch_ids if str(x).lstrip('-').isdigit()]
        card_png_b64 = str(body.get('card_png_b64') or '')
        if ctrl is not None:
            if post_to_channels and hasattr(ctrl, 'publish_setup_card_to_channels'):
                asyncio.create_task(
                    ctrl.publish_setup_card_to_channels(
                        sid, symbol, tf, title, note,
                        trade=created_trade, card_png_b64=card_png_b64, channel_ids=ch_ids,
                        publish_mode=pub_mode, trigger_price=trig_price, trigger_side=trig_side, ref_price=ref_price,
                    )
                )
            if notify_club:
                if hasattr(ctrl, 'notify_club_about_setup'):
                    asyncio.create_task(
                        ctrl.notify_club_about_setup(
                            sid, symbol, tf, title, note,
                            publish_mode=pub_mode, trigger_price=trig_price, trigger_side=trig_side, ref_price=ref_price,
                        )
                    )
                if created_trade and hasattr(ctrl, 'notify_trade_event'):
                    ev_payload = dict(created_trade, event=('entered' if created_trade['status'] == 'active' else 'created'))
                    asyncio.create_task(ctrl.notify_trade_event(ev_payload))
        setups = await asyncio.to_thread(st.list_terminal_setups, None, 40)
        bundle = await _build_trade_bundle(st, uid, role, qmap)
        return _json_resp(request, {
            'ok': True,
            'setup_id': sid,
            'setups': setups,
            'trade': created_trade,
            **bundle,
        })

    @_require_json_auth
    async def api_delete_setup(request: web.Request, uid: int, role: str) -> web.Response:
        st, _, _, _, _ = _ctx(request)
        raw_id = request.match_info.get('setup_id', '')
        if not raw_id.isdecimal():
            return _json_resp(request, {'ok': False, 'error': 'bad_id'}, status=400)
        sid_int = int(raw_id)
        if role != 'admin':
            row_s = await asyncio.to_thread(st.one, 'SELECT author_id FROM terminal_setups WHERE id=?', sid_int)
            if not row_s or int(row_s['author_id'] or 0) != int(uid):
                return _json_resp(request, {'ok': False, 'error': 'admin_only'}, status=403)
        await asyncio.to_thread(st.delete_terminal_setup, sid_int, uid, now())
        setups = await asyncio.to_thread(st.list_terminal_setups, None, 40)
        return _json_resp(request, {'ok': True, 'setups': setups})

    @_require_json_auth
    async def api_alerts_list(request: web.Request, uid: int, _role: str) -> web.Response:
        st, _, _, _, _ = _ctx(request)
        alerts = await asyncio.to_thread(st.list_user_terminal_alerts, uid, False)
        return _json_resp(request, {'ok': True, 'alerts': alerts})

    @_require_json_auth
    async def api_alerts_create(request: web.Request, uid: int, _role: str) -> web.Response:
        st, _, _, _, cur_hub = _ctx(request)
        body = await request.json()
        sym = str(body.get('symbol') or '').strip()
        tf = str(body.get('tf') or '1H').strip()
        cond = str(body.get('condition') or 'cross').strip()
        qmap = await cur_hub.quotes_map()
        ref_p = float(body.get('ref_price') or (qmap.get(sym) or {}).get('price') or 0)
        try:
            created = await asyncio.to_thread(
                st.create_terminal_alert,
                uid,
                sym,
                tf,
                cond,
                float(body.get('target_price') or 0),
                float(body.get('zone_bot') or 0),
                float(body.get('zone_top') or 0),
                ref_p,
                str(body.get('note') or ''),
                now(),
            )
        except ValueError as exc:
            return _json_resp(request, {'ok': False, 'error': str(exc)}, status=400)
        alerts = await asyncio.to_thread(st.list_user_terminal_alerts, uid, False)
        return _json_resp(request, {'ok': True, 'alert': created, 'alerts': alerts})

    @_require_json_auth
    async def api_alerts_delete(request: web.Request, uid: int, role: str) -> web.Response:
        st, _, _, _, _ = _ctx(request)
        raw_id = request.match_info.get('alert_id', '')
        if not raw_id.isdecimal():
            return _json_resp(request, {'ok': False, 'error': 'bad_id'}, status=400)
        await asyncio.to_thread(st.delete_terminal_alert, uid, int(raw_id), role == 'admin')
        alerts = await asyncio.to_thread(st.list_user_terminal_alerts, uid, False)
        return _json_resp(request, {'ok': True, 'alerts': alerts})

    @_require_json_auth
    async def api_screener(request: web.Request, _uid: int, _role: str) -> web.Response:
        _, _, _, _, cur_hub = _ctx(request)
        cat = (request.query.get('cat') or 'all').strip().lower()
        tf = (request.query.get('tf') or '1H').strip()
        sig = (request.query.get('signal') or 'all').strip().lower()
        if hasattr(cur_hub, 'scan_screener'):
            res = await cur_hub.scan_screener(cat=cat, tf=tf, signal_filter=sig)
            return _json_resp(request, res)
        return _json_resp(request, {'ok': True, 'cat': cat, 'tf': tf, 'signal': sig, 'scanned': 0, 'total_universe': 0, 'closed_skipped': 0, 'closed_reason': '', 'items': []})

    @_require_json_auth
    async def api_owner_visibility(request: web.Request, uid: int, role: str) -> web.Response:
        if role != 'admin':
            return _json_resp(request, {'ok': False, 'error': 'admin_only'}, status=403)
        st, _, _, _, cur_hub = _ctx(request)
        body = await request.json() if request.can_read_body else {}
        if 'hidden' in body:
            next_hidden = bool(body.get('hidden'))
        else:
            next_hidden = not st.is_owner_account_hidden()
        await asyncio.to_thread(st.set_owner_account_hidden, next_hidden)
        qmap = await _live_quotes_map(cur_hub)
        bundle = await _build_trade_bundle(st, uid, role, qmap)
        return _json_resp(request, {'ok': True, **bundle})

    def _parse_rub_amount(raw_val: Any, fallback: float = 0.0) -> float:
        if raw_val is None or raw_val == '':
            return float(fallback)
        if isinstance(raw_val, (int, float)):
            return float(raw_val)
        s = str(raw_val).strip().replace('₽', '').replace(' ', '').replace('\u00a0', '')
        if not s:
            return float(fallback)
        # Support thousand dot separators like "2.000.000" or "500.000"
        if '.' in s:
            parts = s.split('.')
            if len(parts) > 2 or (len(parts) == 2 and len(parts[1]) == 3 and parts[1].isdigit()):
                s = ''.join(parts)
        s = s.replace(',', '.')
        try:
            return float(s)
        except ValueError:
            return float(fallback)

    @_require_json_auth
    async def api_demo_account(request: web.Request, uid: int, role: str) -> web.Response:
        if role == 'admin':
            return _json_resp(request, {
                'ok': False,
                'error': 'На ключе Автора активен основной счёт 20 000 000 ₽ (вход 5 000 000 ₽ в сделку)',
            }, status=400)
        st, _, _, _, cur_hub = _ctx(request)
        body = await request.json() if request.can_read_body else {}
        start_bal = _parse_rub_amount(body.get('starting_balance_rub'), DEMO_DEFAULT_ACCOUNT_RUB)
        ord_in = body.get('default_order_rub')
        ord_parsed = _parse_rub_amount(ord_in, 0.0) if ord_in is not None else 0.0
        ord_val = ord_parsed if ord_parsed > 0 else None
        reset_tr = bool(body.get('reset_trades'))
        try:
            await asyncio.to_thread(
                lambda: st.set_demo_account(uid, start_bal, ord_val, reset_trades=reset_tr, at=now())
            )
        except ValueError as exc:
            return _json_resp(request, {'ok': False, 'error': str(exc)}, status=400)
        qmap = await _live_quotes_map(cur_hub)
        bundle = await _build_trade_bundle(st, uid, role, qmap)
        return _json_resp(request, {'ok': True, **bundle})

    @_require_json_auth
    async def api_trades_list(request: web.Request, uid: int, role: str) -> web.Response:
        st, _, _, ctrl, cur_hub = _ctx(request)
        qmap = await _live_quotes_map(cur_hub)
        await _evaluate_alerts_and_trades(st, ctrl, qmap, target_hub=cur_hub)
        bundle = await _build_trade_bundle(st, uid, role, qmap)
        setups = [] if role == 'trial' else await asyncio.to_thread(st.list_terminal_setups, None, 40)
        return _json_resp(request, {'ok': True, 'setups': setups, **bundle})

    @_require_json_auth
    async def api_trades_create(request: web.Request, uid: int, role: str) -> web.Response:
        st, _, _, ctrl, cur_hub = _ctx(request)
        body = await request.json()
        sym = str(body.get('symbol') or '').strip()
        tf = str(body.get('tf') or '1H').strip()
        dir_str = str(body.get('direction') or 'LONG').strip().upper()
        mkt_st = get_market_session_status(sym)
        if not mkt_st['open']:
            return _json_resp(request, {
                'ok': False,
                'market_closed': True,
                'market_status': mkt_st,
                'error': mkt_st['reason'],
            }, status=400)
        qmap = await _live_quotes_map(cur_hub)
        cur_p = float((qmap.get(sym) or {}).get('price') or 0)
        ep_raw = float(body.get('entry_price') or cur_p)
        eff_lev, lev_err = _validate_trade_leverage(sym, dir_str, float(body.get('leverage') or 1.0), qmap)
        if lev_err:
            return _json_resp(request, {'ok': False, 'error': lev_err}, status=400)
        is_owner = role == 'admin'
        if is_owner:
            # Owner's 20,000,000 RUB Author Account with customizable entry margin (defaults to 5,000,000 RUB if omitted)
            raw_owner_trades = await asyncio.to_thread(st.list_terminal_trades, None)
            owner_cur_sum = st.summarize_terminal_trades(
                raw_owner_trades, qmap,
                starting_balance_rub=OWNER_ACCOUNT_RUB,
                deposit_per_trade=DEFAULT_TRADE_DEPOSIT_RUB,
                is_demo=False,
            )
            max_owner_allowed = min(
                DEMO_MAX_ACCOUNT_RUB,
                max(0.0, float(owner_cur_sum.get('free_after_pending_rub', owner_cur_sum.get('free_cash_rub', 0.0)) or 0.0)),
            )
            raw_own_dep = _parse_rub_amount(body.get('deposit_rub'), DEFAULT_TRADE_DEPOSIT_RUB)
            if raw_own_dep <= 0:
                raw_own_dep = DEFAULT_TRADE_DEPOSIT_RUB
            if raw_own_dep < DEMO_MIN_ORDER_RUB:
                return _json_resp(request, {'ok': False, 'error': 'Минимальная сумма входа в сделку — 1 000 ₽'}, status=400)
            if raw_own_dep > max_owner_allowed:
                return _json_resp(request, {
                    'ok': False,
                    'error': f'Запрошенная маржа ({round(raw_own_dep):,} ₽) превышает свободные средства счёта Автора ({round(max_owner_allowed):,} ₽). Уменьшите сумму или освободите маржу.'.replace(',', ' '),
                }, status=400)
            dep_rub = round(raw_own_dep, 2)
            notify_club = bool(body.get('notify_club', True))
            is_demo = False
        else:
            # All other subscribers' keys: Personal Demo Account (10k - 500M RUB) with custom trade margin deposit
            demo_acc, raw_demo = await asyncio.gather(
                asyncio.to_thread(st.get_demo_account, uid),
                asyncio.to_thread(lambda: st.list_terminal_trades(None, demo_uid=uid)),
            )
            demo_cur_sum = st.summarize_terminal_trades(
                raw_demo, qmap,
                starting_balance_rub=float(demo_acc['starting_balance_rub']),
                deposit_per_trade=float(demo_acc['default_order_rub']),
                is_demo=True,
            )
            max_allowed = min(
                DEMO_MAX_ACCOUNT_RUB,
                max(0.0, float(demo_cur_sum.get('free_after_pending_rub', demo_cur_sum.get('free_cash_rub', 0.0)) or 0.0)),
            )
            raw_dep = _parse_rub_amount(body.get('deposit_rub'), float(demo_acc['default_order_rub'] or 100_000.0))
            if raw_dep < DEMO_MIN_ORDER_RUB:
                return _json_resp(request, {'ok': False, 'error': 'Минимальная сумма входа на демо-счёте — 1 000 ₽'}, status=400)
            if raw_dep > max_allowed:
                return _json_resp(request, {
                    'ok': False,
                    'error': f'Недостаточно свободной маржи: нужно {round(raw_dep):,} ₽, доступно {round(max_allowed):,} ₽. Уменьшите сумму или освободите маржу.'.replace(',', ' '),
                }, status=400)
            dep_rub = round(raw_dep, 2)
            notify_club = False
            is_demo = True
        try:
            tr = await asyncio.to_thread(
                lambda: st.create_terminal_trade(
                    uid,
                    sym,
                    tf,
                    dir_str,
                    ep_raw,
                    float(body.get('tp_price') or 0),
                    float(body.get('sl_price') or 0),
                    dep_rub,
                    int(body.get('setup_id') or 0) if is_owner else 0,
                    str(body.get('title') or ''),
                    str(body.get('note') or ''),
                    cur_p,
                    bool(body.get('market_now')),
                    notify_club,
                    now(),
                    float(body.get('tp1_price') or 0),
                    setup_tag=str(body.get('setup_tag') or ''),
                    is_demo=is_demo,
                    tp2_price=float(body.get('tp2_price') or 0),
                    trail_pct=float(body.get('trail_pct') or 0),
                    leverage=eff_lev,
                )
            )
            if is_demo:
                await asyncio.to_thread(
                    lambda: st.set_demo_account(uid, demo_acc['starting_balance_rub'], dep_rub, reset_trades=False, at=now())
                )
        except ValueError as exc:
            return _json_resp(request, {'ok': False, 'error': str(exc)}, status=400)
        if ctrl is not None:
            ev_kind = 'entered' if tr['status'] == 'active' else 'created'
            if is_owner and hasattr(ctrl, 'notify_trade_event'):
                asyncio.create_task(ctrl.notify_trade_event(dict(tr, event=ev_kind, notify_club=(1 if notify_club else 0))))
            elif is_demo and hasattr(ctrl, 'notify_demo_trade_event'):
                asyncio.create_task(ctrl.notify_demo_trade_event(dict(tr, event=ev_kind)))
        bundle = await _build_trade_bundle(st, uid, role, qmap)
        return _json_resp(request, {
            'ok': True,
            'trade': tr,
            **bundle,
        })

    def _can_manage_trade(existing: dict, uid: int, role: str) -> tuple[bool, str]:
        is_demo_tr = bool(int(existing.get('is_demo') or 0))
        if not is_demo_tr:
            if role == 'admin' or int(existing.get('author_id') or 0) == int(uid):
                return (True, '')
            return (False, 'admin_only')
        return (True, '') if int(existing.get('author_id') or 0) == int(uid) else (False, 'forbidden')

    @_require_json_auth
    async def api_trades_close(request: web.Request, uid: int, role: str) -> web.Response:
        st, _, _, ctrl, cur_hub = _ctx(request)
        raw_id = request.match_info.get('trade_id', '')
        if not raw_id.isdecimal():
            return _json_resp(request, {'ok': False, 'error': 'bad_id'}, status=400)
        tid = int(raw_id)
        existing = await asyncio.to_thread(st.get_terminal_trade, tid)
        if not existing:
            return _json_resp(request, {'ok': False, 'error': 'not_found'}, status=404)
        allowed, err_code = _can_manage_trade(existing, uid, role)
        if not allowed:
            return _json_resp(request, {'ok': False, 'error': err_code}, status=403)
        if existing.get('status') == 'pending':
            return _json_resp(
                request,
                {'ok': False, 'error': 'Лимитная заявка ещё не вошла в рынок — отмените её вместо закрытия по рынку'},
                status=400,
            )
        body = await request.json() if request.can_read_body else {}
        qmap = await _live_quotes_map(cur_hub)
        cur_p = float(body.get('close_price') or (qmap.get(existing['symbol']) or {}).get('price') or existing['entry_price'])
        closed = await asyncio.to_thread(st.close_terminal_trade, tid, cur_p, str(body.get('status') or 'closed'), now())
        if closed:
            closed = await _enrich_closed_loss_reason(st, cur_hub, closed, qmap)
        if closed and ctrl is not None:
            if not int(existing.get('is_demo') or 0) and hasattr(ctrl, 'notify_trade_event'):
                notify_flag = body.get('notify_club', bool(int(existing.get('notify_club') if existing.get('notify_club') is not None else 1)))
                asyncio.create_task(ctrl.notify_trade_event(dict(closed, event=closed['status'], notify_club=(1 if notify_flag else 0))))
            elif int(existing.get('is_demo') or 0) and hasattr(ctrl, 'notify_demo_trade_event'):
                asyncio.create_task(ctrl.notify_demo_trade_event(dict(closed, event=closed['status'])))
        bundle = await _build_trade_bundle(st, uid, role, qmap)
        setups = [] if role == 'trial' else await asyncio.to_thread(st.list_terminal_setups, None, 40)
        return _json_resp(request, {'ok': True, 'trade': closed, 'setups': setups, **bundle})

    @_require_json_auth
    async def api_orderbook(request: web.Request, _uid: int, _role: str) -> web.Response:
        _, _, _, _, cur_hub = _ctx(request)
        sym = (request.query.get('symbol') or 'MOEX:SBER').strip()
        depth_raw = (request.query.get('depth') or '20').strip()
        depth = int(depth_raw) if depth_raw.isdigit() else 20
        if hasattr(cur_hub, 'get_orderbook'):
            ob = await cur_hub.get_orderbook(sym, depth=depth)
            return _json_resp(request, ob)
        return _json_resp(request, {'ok': True, 'symbol': sym, 'source': 'unavailable', 'bids': [], 'asks': []})

    @_require_json_auth
    async def api_trades_partial(request: web.Request, uid: int, role: str) -> web.Response:
        st, _, _, ctrl, cur_hub = _ctx(request)
        raw_id = request.match_info.get('trade_id', '')
        if not raw_id.isdecimal():
            return _json_resp(request, {'ok': False, 'error': 'bad_id'}, status=400)
        tid = int(raw_id)
        existing = await asyncio.to_thread(st.get_terminal_trade, tid)
        if not existing:
            return _json_resp(request, {'ok': False, 'error': 'not_found'}, status=404)
        allowed, err_code = _can_manage_trade(existing, uid, role)
        if not allowed:
            return _json_resp(request, {'ok': False, 'error': err_code}, status=403)
        body = await request.json() if request.can_read_body else {}
        qmap = await _live_quotes_map(cur_hub)
        cur_p = float(body.get('mark_price') or (qmap.get(existing['symbol']) or {}).get('price') or existing['entry_price'])
        part_res = await asyncio.to_thread(st.partial_close_terminal_trade, tid, cur_p, True, now())
        if not part_res:
            return _json_resp(request, {'ok': False, 'error': 'already_partial_or_closed'}, status=400)
        if ctrl is not None:
            if not int(existing.get('is_demo') or 0) and hasattr(ctrl, 'notify_trade_event'):
                notify_p = body.get('notify_club', bool(int(existing.get('notify_club') if existing.get('notify_club') is not None else 1)))
                asyncio.create_task(ctrl.notify_trade_event(dict(part_res, event='partial', notify_club=(1 if notify_p else 0))))
            elif int(existing.get('is_demo') or 0) and hasattr(ctrl, 'notify_demo_trade_event'):
                asyncio.create_task(ctrl.notify_demo_trade_event(dict(part_res, event='partial')))
        bundle = await _build_trade_bundle(st, uid, role, qmap)
        return _json_resp(request, {'ok': True, 'trade': part_res, **bundle})

    @_require_json_auth
    async def api_trades_modify(request: web.Request, uid: int, role: str) -> web.Response:
        st, _, _, ctrl, cur_hub = _ctx(request)
        raw_id = request.match_info.get('trade_id', '')
        if not raw_id.isdecimal():
            return _json_resp(request, {'ok': False, 'error': 'bad_id'}, status=400)
        tid = int(raw_id)
        existing = await asyncio.to_thread(st.get_terminal_trade, tid)
        if not existing:
            return _json_resp(request, {'ok': False, 'error': 'not_found'}, status=404)
        allowed, err_code = _can_manage_trade(existing, uid, role)
        if not allowed:
            return _json_resp(request, {'ok': False, 'error': err_code}, status=403)
        body = await request.json() if request.can_read_body else {}
        ep_in = float(body['entry_price']) if body.get('entry_price') is not None else None
        tp1_in = float(body['tp1_price']) if body.get('tp1_price') is not None else None
        tp2_in = float(body['tp2_price']) if body.get('tp2_price') is not None else None
        tp_in = float(body['tp_price']) if body.get('tp_price') is not None else None
        sl_in = float(body['sl_price']) if body.get('sl_price') is not None else None
        tr_in = float(body['trail_pct']) if body.get('trail_pct') is not None else None
        qmap = await _live_quotes_map(cur_hub)
        cur_p_mod = float((qmap.get(existing['symbol']) or {}).get('price') or 0)
        try:
            updated = await asyncio.to_thread(
                lambda: st.update_terminal_trade_levels(
                    tid, entry_price=ep_in, tp1_price=tp1_in, tp_price=tp_in, sl_price=sl_in,
                    tp2_price=tp2_in, trail_pct=tr_in, current_price=cur_p_mod, at=now()
                )
            )
        except ValueError as exc:
            return _json_resp(request, {'ok': False, 'error': str(exc)}, status=400)
        if not updated:
            return _json_resp(request, {'ok': False, 'error': 'not_modifiable'}, status=400)
        level_changes: dict[str, tuple[float, float]] = {}
        for f_k in ('sl_price', 'tp_price', 'tp1_price', 'tp2_price', 'entry_price'):
            old_v = float(existing.get(f_k) or 0.0)
            new_v = float(updated.get(f_k) or 0.0)
            if abs(old_v - new_v) > 1e-9:
                level_changes[f_k] = (old_v, new_v)
        is_demo_tr = bool(int(existing.get('is_demo') or 0))
        # A no-op save (same levels) must not ping subscribers with an empty "levels updated" card.
        should_notify = (not is_demo_tr) and bool(body.get('notify_club', True)) and bool(level_changes)
        if should_notify and ctrl is not None and hasattr(ctrl, 'notify_trade_event'):
            ev_upd = dict(updated, event='modified', notify_club=1, level_changes=level_changes)
            asyncio.create_task(ctrl.notify_trade_event(ev_upd, 'modified', changes=level_changes))
        bundle = await _build_trade_bundle(st, uid, role, qmap)
        return _json_resp(request, {'ok': True, 'trade': updated, **bundle})

    @_require_json_auth
    async def api_trades_delete(request: web.Request, uid: int, role: str) -> web.Response:
        st, _, _, _, cur_hub = _ctx(request)
        raw_id = request.match_info.get('trade_id', '')
        if not raw_id.isdecimal():
            return _json_resp(request, {'ok': False, 'error': 'bad_id'}, status=400)
        tid = int(raw_id)
        existing = await asyncio.to_thread(st.get_terminal_trade, tid)
        if not existing:
            return _json_resp(request, {'ok': False, 'error': 'not_found'}, status=404)
        allowed, err_code = _can_manage_trade(existing, uid, role)
        if not allowed:
            return _json_resp(request, {'ok': False, 'error': err_code}, status=403)
        await asyncio.to_thread(st.delete_terminal_trade, tid)
        qmap = await cur_hub.quotes_map()
        bundle = await _build_trade_bundle(st, uid, role, qmap)
        return _json_resp(request, {'ok': True, **bundle})

    @_require_json_auth
    async def api_tournament(request: web.Request, _uid: int, role: str) -> web.Response:
        st, _, _, _, _ = _ctx(request)
        if role != 'admin' and not (await asyncio.to_thread(st.is_demo_tournament_enabled)):
            return _json_resp(request, {'ok': False, 'error': 'tournament_disabled'}, status=403)
        board = await asyncio.to_thread(st.get_demo_tournament_leaderboard, now(), 30)
        return _json_resp(request, {'ok': True, 'is_admin': role == 'admin', **board})

    @_require_json_auth
    async def api_tournament_toggle(request: web.Request, _uid: int, role: str) -> web.Response:
        if role != 'admin':
            return _json_resp(request, {'ok': False, 'error': 'admin_only'}, status=403)
        st, _, _, _, _ = _ctx(request)
        body = await request.json() if request.can_read_body else {}
        next_val = bool(body['enabled']) if 'enabled' in body else (not st.is_demo_tournament_enabled())
        await asyncio.to_thread(st.set_demo_tournament_enabled, next_val)
        board = await asyncio.to_thread(st.get_demo_tournament_leaderboard, now(), 30)
        return _json_resp(request, {'ok': True, 'is_admin': True, **board})

    @_require_json_auth
    async def api_trades_export_xlsx(request: web.Request, uid: int, role: str) -> web.Response:
        st, _, _, _, cur_hub = _ctx(request)
        scope = (request.query.get('scope') or ('owner' if role == 'admin' else 'demo')).strip().lower()
        if scope == 'owner' and role != 'admin':
            return _json_resp(request, {'ok': False, 'error': 'admin_only'}, status=403)
        qmap = await _live_quotes_map(cur_hub)
        bundle = await _build_trade_bundle(st, uid, role, qmap)
        if scope == 'owner' and bundle.get('trade_summary'):
            summary = bundle['trade_summary']
            title_lbl = 'Счёт Автора · TradingGuru'
        else:
            summary = bundle.get('demo_trade_summary') or bundle.get('trade_summary') or {}
            title_lbl = f'Демо-счёт #{uid} · TradingGuru'
        xlsx_bytes = await asyncio.to_thread(st.export_trades_xlsx_bytes, summary, title_lbl)
        d_tag = datetime.now(timezone(timedelta(hours=3))).strftime('%Y%m%d')
        fname = f'tradingguru_trades_{scope}_{d_tag}.xlsx'
        return web.Response(
            body=xlsx_bytes,
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            headers={'Content-Disposition': f'attachment; filename="{fname}"', 'Cache-Control': 'no-store'},
        )

    @_require_json_auth
    async def api_tinvest_config(request: web.Request, uid: int, role: str) -> web.Response:
        if role != 'admin':
            return _json_resp(request, {'ok': False, 'error': 'admin_only'}, status=403)
        st, _, _, _, cur_hub = _ctx(request)
        body = await request.json()
        raw_tok = str(body.get('token') or '').strip()
        if raw_tok:
            check = await cur_hub.verify_tinkoff_token(raw_tok)
            if not check.get('ok'):
                return _json_resp(request, {'ok': False, 'error': check.get('error') or 'invalid_token'}, status=400)
            await asyncio.to_thread(st.set_tinkoff_token, raw_tok, actor=uid, at=now())
            cur_hub.invalidate_market_cache()
            masked = (raw_tok[:4] + '…' + raw_tok[-4:]) if len(raw_tok) >= 10 else '***'
            return _json_resp(request, {
                'ok': True,
                'tinvest_active': True,
                'tinvest_masked': masked,
                'sber_price': check.get('sber_price', 0),
            })
        await asyncio.to_thread(st.set_tinkoff_token, '', actor=uid, at=now())
        cur_hub.invalidate_market_cache()
        return _json_resp(request, {'ok': True, 'tinvest_active': bool(cur_hub.current_tinvest_token()), 'tinvest_masked': ''})

    @_require_json_auth
    async def api_send_chart_to_chat(request: web.Request, uid: int, role: str) -> web.Response:
        st, _, _, ctrl, _ = _ctx(request)
        body = await request.json() if request.can_read_body else {}
        symbol = str(body.get('symbol') or 'MOEX:SBER').strip()
        tf = str(body.get('tf') or '1H').strip()
        caption_txt = str(body.get('caption') or '').strip()[:850]
        png_b64 = str(body.get('png_b64') or '').strip()
        card_kind = str(body.get('card_kind') or 'drawing').strip()
        if card_kind == 'case_card' and role != 'admin':
            return _json_resp(request, {'ok': False, 'error': 'admin_only'}, status=403)
        raw_ch_ids = body.get('channel_ids') if (role == 'admin' and isinstance(body.get('channel_ids'), list)) else []
        ch_ids = [int(x) for x in raw_ch_ids if str(x).lstrip('-').isdigit()]
        public_channel = str(body.get('public_channel') or '').strip()[:80] if role == 'admin' else ''
        to_self = bool(body.get('to_self'))
        to_author = bool(body.get('to_author')) and role != 'admin'
        to_members = bool(body.get('to_members')) and role == 'admin'

        if not png_b64:
            return _json_resp(request, {'ok': False, 'error': 'Не удалось сформировать изображение графика'}, status=400)
        if not ch_ids and not public_channel and not to_self and not to_author and not to_members:
            return _json_resp(request, {'ok': False, 'error': 'Выберите, куда отправить карточку графика'}, status=400)

        if public_channel and st is not None and role == 'admin':
            await asyncio.to_thread(st.set, 'public_case_channel', public_channel)

        if ctrl is not None and hasattr(ctrl, 'send_chart_drawing_to_chat'):
            res_send = await ctrl.send_chart_drawing_to_chat(
                uid=uid,
                role=role,
                symbol=symbol,
                tf=tf,
                caption_text=caption_txt,
                png_b64=png_b64,
                channel_ids=ch_ids,
                public_channel=public_channel,
                card_kind=card_kind,
                to_self=to_self,
                to_author=to_author,
                to_members=to_members,
            )
            if int(res_send.get('sent_count') or 0) <= 0:
                return _json_resp(
                    request,
                    {
                        'ok': False,
                        'error': 'Не удалось доставить карточку: проверьте, что у вас запущен диалог с ботом (/start) и бот добавлен администратором в выбранный канал',
                    },
                    status=400,
                )
            return _json_resp(request, {'ok': True, **res_send})
        return _json_resp(request, {'ok': True, 'sent_count': 1, 'preview_mode': True})

    @_require_json_auth
    async def api_terminal_presence(request: web.Request, _uid: int, _role: str) -> web.Response:
        # _authenticate refreshes only the coarse last_seen timestamp for the caller's bound device.
        payload = {'ok': True, 'server_time': now()}
        return _private_json_resp(request, payload)

    @_require_json_auth
    async def api_admin_subscribers(request: web.Request, uid: int, role: str) -> web.Response:
        if role != 'admin':
            return _private_json_resp(request, {'ok': False, 'error': 'admin_only'}, status=403)
        st, _, _, _, _ = _ctx(request)
        query = str(request.query.get('q') or '').strip()[:100]
        raw_limit = str(request.query.get('limit') or '200').strip()
        limit = int(raw_limit) if raw_limit.isdecimal() else 200
        limit = max(1, min(500, limit))
        ts = now()
        rows = await asyncio.to_thread(
            st.list_terminal_subscriber_overview, query, limit, ts, uid,
        )
        safe_rows = []
        for raw in rows:
            row = dict(raw)
            last_seen = int(row.get('last_seen') or 0)
            row['online'] = bool(last_seen and last_seen >= ts - 120)
            if row.get('whitelisted'):
                row['access_status'] = 'VIP'
            elif row.get('is_frozen'):
                row['access_status'] = 'Заморожена'
            elif row.get('subscription_active'):
                row['access_status'] = 'Подписка активна'
            elif row.get('trial_active'):
                row['access_status'] = 'Тест-драйв'
            elif row.get('membership_until') or row.get('trial_until'):
                row['access_status'] = 'Доступ завершён'
            else:
                row['access_status'] = 'Нет активного доступа'
            safe_rows.append(row)
        return _private_json_resp(request, {
            'ok': True,
            'items': safe_rows,
            'count': len(safe_rows),
            'online_window_sec': 120,
            'heartbeat_interval_sec': 30,
        })

    @_require_json_auth
    async def api_admin_storage(request: web.Request, _uid: int, role: str) -> web.Response:
        if role != 'admin':
            return _json_resp(request, {'ok': False, 'error': 'admin_only'}, status=403)
        st, _, _, _, _ = _ctx(request)
        pend_bw = _OUTBOUND_BYTES_PENDING[0]
        if pend_bw > 0 and hasattr(st, 'add_outbound_bandwidth_bytes'):
            _OUTBOUND_BYTES_PENDING[0] = 0
            with suppress(Exception):
                await asyncio.to_thread(st.add_outbound_bandwidth_bytes, pend_bw)
        rep = await asyncio.to_thread(st.get_storage_quota_report)
        return _json_resp(request, {'ok': True, 'storage_quota': rep})

    @_require_json_auth
    async def api_admin_storage_trim(request: web.Request, _uid: int, role: str) -> web.Response:
        if role != 'admin':
            return _json_resp(request, {'ok': False, 'error': 'admin_only'}, status=403)
        st, _, _, _, _ = _ctx(request)
        body = await request.json() if request.can_read_body else {}
        keep_days = max(1, min(90, int(body.get('keep_cvd_days') or 14)))
        keep_hours = max(1, min(168, int(body.get('keep_mcache_hours') or 24)))
        res = await asyncio.to_thread(st.trim_market_storage_cache, keep_days, keep_hours)
        return _json_resp(request, {
            'ok': True,
            'deleted_cvd_rows': res['deleted_cvd_rows'],
            'deleted_cache_rows': res['deleted_cache_rows'],
            'storage_quota': res['report'],
        })

    @_require_json_auth
    async def api_referral_redeem(request: web.Request, uid: int, _role: str) -> web.Response:
        st, _, _, _, _ = _ctx(request)
        body = await request.json() if request.can_read_body else {}
        raw_code = str(body.get('code') or '').strip()
        status, info = await asyncio.to_thread(st.bind_referral_code, uid, raw_code, now())
        err_map = {
            'invalid': 'Введите числовой реф-код друга с карточки (например: 1714890961 или ref_1714890961).',
            'self': 'Нельзя ввести собственный реферальный код.',
            'not_found': 'Пользователь с таким реферальным кодом не найден в боте.',
            'already_member': 'Реферальный код друга можно привязать только до первой оплаты подписки.',
            'already_same': 'Этот реф-код друга уже привязан к вашему профилю!',
            'already_bound': f'К вашему профилю уже привязан реф-код друга ({(info or {}).get("inviter_id", "")}).',
        }
        if status in {'ok', 'already_same'}:
            return _json_resp(request, {
                'ok': True,
                'status': status,
                'bound_referrer_id': int((info or {}).get('inviter_id') or 0),
                'bonus_days': int((info or {}).get('bonus_days') or 7),
                'message': (
                    '✅ Реф-код друга привязан! При вашей первой оплате друг автоматически получит бонусные дни подписки.'
                    if status == 'ok' else err_map['already_same']
                ),
            })
        return _json_resp(request, {'ok': False, 'status': status, 'error': err_map.get(status, 'Не удалось привязать код')}, status=400)

    @_require_json_auth
    async def api_trades_publish_club(request: web.Request, uid: int, role: str) -> web.Response:
        if role != 'admin':
            return _json_resp(request, {'ok': False, 'error': 'admin_only'}, status=403)
        st, _, _, ctrl, cur_hub = _ctx(request)
        raw_id = request.match_info.get('trade_id', '')
        if not raw_id.isdecimal():
            return _json_resp(request, {'ok': False, 'error': 'bad_id'}, status=400)
        tid = int(raw_id)
        existing = await asyncio.to_thread(st.get_terminal_trade, tid)
        if not existing or int(existing.get('is_demo') or 0):
            return _json_resp(request, {'ok': False, 'error': 'not_found'}, status=404)
        body = await request.json() if request.can_read_body else {}
        sym = str(existing['symbol'])
        tf = str(existing.get('timeframe') or '1H')
        title = str(body.get('title') or existing.get('title') or f'{sym.partition(":")[2] or sym}: Сделка Автора').strip()
        note = str(body.get('note') or existing.get('note') or '').strip()
        drawings = body.get('drawings') if isinstance(body.get('drawings'), list) else None
        indicators = body.get('indicators') if isinstance(body.get('indicators'), dict) else {}
        notify_bot = bool(body.get('notify_club', True))
        post_to_channels = bool(body.get('post_to_channels', False))
        raw_ch_ids = body.get('channel_ids') if isinstance(body.get('channel_ids'), list) else []
        ch_ids = [int(x) for x in raw_ch_ids if str(x).lstrip('-').isdigit()]
        card_png_b64 = str(body.get('card_png_b64') or '')
        save_setup_flag = bool(body.get('save_setup', bool(drawings) or post_to_channels))

        qmap = await _live_quotes_map(cur_hub)
        cur_p = float((qmap.get(sym) or {}).get('price') or existing.get('current_price') or existing['entry_price'])
        pub_mode = 'scheduled' if existing.get('status') == 'pending' else 'now'
        trig_p = float(existing['entry_price']) if pub_mode == 'scheduled' else 0.0
        sid = int(existing.get('setup_id') or 0)
        if save_setup_flag:
            sid = await asyncio.to_thread(
                lambda: st.save_terminal_setup(
                    uid, sym, tf, title, note, drawings if drawings is not None else [], indicators, now(),
                    publish_mode=pub_mode, trigger_price=trig_p, ref_price=cur_p,
                )
            )
            setups_cache.clear()
        updated = await asyncio.to_thread(
            lambda: st.set_terminal_trade_club_publish(
                tid, setup_id=(sid if sid > 0 else None), title=title, note=note, notify_club=True, at=now(),
            )
        )
        if not updated:
            return _json_resp(request, {'ok': False, 'error': 'not_found'}, status=404)
        updated['current_price'] = cur_p
        if ctrl is not None:
            if post_to_channels and hasattr(ctrl, 'publish_setup_card_to_channels'):
                asyncio.create_task(
                    ctrl.publish_setup_card_to_channels(
                        sid, sym, tf, title, note,
                        trade=updated, card_png_b64=card_png_b64, channel_ids=ch_ids,
                        publish_mode=pub_mode, trigger_price=trig_p, ref_price=cur_p,
                    )
                )
            if notify_bot and hasattr(ctrl, 'notify_trade_event'):
                ev_type = 'entered' if updated.get('status') == 'active' else 'created'
                asyncio.create_task(ctrl.notify_trade_event(dict(updated, event=ev_type, notify_club=1)))
        setups = await _cached_setups(st, None, 40)
        bundle = await _build_trade_bundle(st, uid, role, qmap)
        return _json_resp(request, {
            'ok': True,
            'trade': updated,
            'setup_id': sid,
            'setups': setups,
            **bundle,
        })

    async def _build_cbr_client_payload(st, cur_hub, uid: int, role: str, *, force_poll: bool = False) -> dict:
        if cur_hub is not None and hasattr(cur_hub, 'get_cbr_live_status'):
            cbr_live = await cur_hub.get_cbr_live_status(force=force_poll)
        else:
            sched = cbr_schedule_state()
            cbr_live = {
                'ok': True,
                'current_rate': 14.0,
                'prev_rate': 14.0,
                'delta_pct': 0.0,
                'bp_delta': 0,
                'release': {
                    'release_id': f'{sched["today_msk"]}:14.00',
                    'release_date': sched['today_msk'],
                    'new_rate': 14.0,
                    'prev_rate_inferred': 14.0,
                    'bp_delta': 0,
                    'action': 'hold',
                    'headline': 'Ключевая ставка Банка России: 14,00% годовых',
                    'lead': 'Текущая ключевая ставка Банка России составляет 14,00% годовых.',
                    'guidance': '',
                    'source_url': 'https://www.cbr.ru/press/keypr/',
                },
                'fetched_at': now(),
                **sched,
            }
        rules = await asyncio.to_thread(st.list_cbr_auto_rules, uid) if (st is not None and hasattr(st, 'list_cbr_auto_rules')) else []
        breaking_ev = None
        if st is not None:
            raw_ev = await asyncio.to_thread(st.get, 'cbr_breaking_event_json')
            if raw_ev:
                with suppress(Exception):
                    parsed_ev = json.loads(raw_ev)
                    # Keep live breaking news banner hot for 45 minutes after publication
                    if isinstance(parsed_ev, dict) and (now() - int(parsed_ev.get('detected_at') or 0)) <= 2700:
                        breaking_ev = parsed_ev
        has_ti_tok = bool(cur_hub is not None and hasattr(cur_hub, 'current_tinvest_token') and cur_hub.current_tinvest_token())
        return {
            'ok': True,
            'cbr': cbr_live,
            'rules': rules,
            'breaking_event': breaking_ev,
            'is_admin': role == 'admin',
            'broker_mode': 'tinvest_readonly_quotes' if has_ti_tok else 'moex_iss_quotes',
        }

    @_require_json_auth
    async def api_cbr_status(request: web.Request, uid: int, role: str) -> web.Response:
        if role != 'admin':
            return _json_resp(request, {'ok': False, 'error': 'admin_only'}, status=403)
        st, _, _, _, cur_hub = _ctx(request)
        force_q = request.query.get('force') == '1'
        payload = await _build_cbr_client_payload(st, cur_hub, uid, role, force_poll=force_q)
        return _json_resp(request, payload)

    @_require_json_auth
    async def api_cbr_rule_create(request: web.Request, uid: int, role: str) -> web.Response:
        if role != 'admin':
            return _json_resp(request, {'ok': False, 'error': 'admin_only'}, status=403)
        st, _, _, _, cur_hub = _ctx(request)
        body = await request.json() if request.can_read_body else {}
        is_demo = False
        notify_club = bool(body.get('notify_club', True))
        raw_syms = body.get('symbols')
        if isinstance(raw_syms, str):
            syms = [s.strip() for s in raw_syms.replace(';', ',').split(',') if s.strip()]
        elif isinstance(raw_syms, list):
            syms = [str(s).strip() for s in raw_syms if str(s).strip()]
        else:
            syms = []
        cbr_live = await cur_hub.get_cbr_live_status(force=False) if (cur_hub is not None and hasattr(cur_hub, 'get_cbr_live_status')) else {}
        cur_rate_now = float(body.get('ref_rate') or cbr_live.get('current_rate') or 14.0)
        base_rel_id = str(((cbr_live.get('release') or {}).get('release_id')) or '')
        try:
            rule = await asyncio.to_thread(
                lambda: st.create_cbr_auto_rule(
                    uid,
                    str(body.get('condition_type') or 'cut_by_gte'),
                    float(body.get('target_value') or 0.5),
                    syms,
                    ref_rate=cur_rate_now,
                    direction=str(body.get('direction') or 'LONG'),
                    timeframe=str(body.get('timeframe') or '15m'),
                    deposit_rub=_parse_rub_amount(body.get('deposit_rub'), 5_000_000.0 if not is_demo else 100_000.0),
                    leverage=float(body.get('leverage') or 1.0),
                    tp1_pct=float(body.get('tp1_pct') if body.get('tp1_pct') is not None else 1.5),
                    tp_pct=float(body.get('tp_pct') if body.get('tp_pct') is not None else 3.5),
                    sl_pct=float(body.get('sl_pct') if body.get('sl_pct') is not None else 1.2),
                    notify_club=notify_club,
                    is_demo=is_demo,
                    base_release_id=base_rel_id,
                    at=now(),
                )
            )
        except ValueError as exc:
            return _json_resp(request, {'ok': False, 'error': str(exc)}, status=400)
        payload = await _build_cbr_client_payload(st, cur_hub, uid, role, force_poll=False)
        payload['rule'] = rule
        return _json_resp(request, payload)

    @_require_json_auth
    async def api_cbr_rule_delete(request: web.Request, uid: int, role: str) -> web.Response:
        if role != 'admin':
            return _json_resp(request, {'ok': False, 'error': 'admin_only'}, status=403)
        st, _, _, _, cur_hub = _ctx(request)
        raw_id = request.match_info.get('rule_id', '')
        if not raw_id.isdecimal():
            return _json_resp(request, {'ok': False, 'error': 'bad_id'}, status=400)
        await asyncio.to_thread(st.delete_cbr_auto_rule, uid, int(raw_id), True)
        payload = await _build_cbr_client_payload(st, cur_hub, uid, role, force_poll=False)
        return _json_resp(request, payload)

    @_require_json_auth
    async def api_cbr_simulate(request: web.Request, uid: int, role: str) -> web.Response:
        """Wave-24 — Test/Simulate a Bank of Russia Key Rate release on the live chart & verify/trigger auto-rules (Author-only)."""
        if role != 'admin':
            return _json_resp(request, {'ok': False, 'error': 'admin_only'}, status=403)
        st, _, _, ctrl, cur_hub = _ctx(request)
        body = await request.json() if request.can_read_body else {}
        cbr_live = await cur_hub.get_cbr_live_status(force=False) if (cur_hub is not None and hasattr(cur_hub, 'get_cbr_live_status')) else {}
        prev_r = round(float(body.get('prev_rate') or cbr_live.get('current_rate') or 14.0), 2)
        new_r = round(float(body.get('new_rate') if body.get('new_rate') is not None else (prev_r - 0.5)), 2)
        execute_trades = bool(body.get('execute_trades', False))
        delta_pct = round(new_r - prev_r, 2)
        bp = int(round(delta_pct * 100))
        if delta_pct < -0.01:
            verb_txt = f'снизить ключевую ставку на {abs(bp)} б.п., до {new_r:.2f}% годовых'
            action_s = 'cut'
        elif delta_pct > 0.01:
            verb_txt = f'повысить ключевую ставку на {abs(bp)} б.п., до {new_r:.2f}% годовых'
            action_s = 'hike'
        else:
            verb_txt = f'сохранить ключевую ставку на уровне {new_r:.2f}% годовых'
            action_s = 'hold'
        sched = cbr_schedule_state()
        sim_event = {
            'event_id': f'sim:{uid}:{now()}:{new_r:.2f}',
            'release_id': f'sim:{sched["today_msk"]}:{new_r:.2f}',
            'release_date': sched['today_msk'],
            'prev_rate': prev_r,
            'new_rate': new_r,
            'delta_pct': delta_pct,
            'bp_delta': bp,
            'action': action_s,
            'headline': f'Банк России принял решение {verb_txt}',
            'lead': f'Совет директоров Банка России принял решение {verb_txt}.',
            'guidance': str(body.get('guidance') or 'Банк России будет оценивать целесообразность дальнейшего движения ключевой ставки на ближайших заседаниях с учетом динамики инфляции.').strip(),
            'detected_at': now(),
            'is_simulation': True,
        }
        exec_res = await _execute_cbr_release_sniper(
            st,
            ctrl,
            cur_hub,
            sim_event,
            uid_filter=uid,
            ignore_base_release=True,
            mark_triggered=execute_trades,
            execute_trades=execute_trades,
        )
        sim_event['opened_trades_summary'] = [
            {
                'id': int(t['id']),
                'symbol': t['symbol'],
                'direction': t['direction'],
                'entry_price': t['entry_price'],
                'tp_price': t['tp_price'],
                'sl_price': t['sl_price'],
                'leverage': t.get('leverage', 1.0),
                'is_demo': int(t.get('is_demo') or 0),
            }
            for t in exec_res['opened_trades']
        ]
        sim_event['preview_orders'] = exec_res['preview_orders']
        if execute_trades and role == 'admin' and ctrl is not None and hasattr(ctrl, 'notify_cbr_decision') and bool(body.get('notify_tg_test', False)):
            asyncio.create_task(ctrl.notify_cbr_decision(sim_event, exec_res['opened_trades'], broadcast_club=False))
        qmap = await _live_quotes_map(cur_hub) if (execute_trades and cur_hub is not None) else {}
        trade_bundle = await _build_trade_bundle(st, uid, role, qmap) if execute_trades else {}
        payload = await _build_cbr_client_payload(st, cur_hub, uid, role, force_poll=False)
        payload['simulated_event'] = sim_event
        payload['sniper_result'] = {
            'matched_count': len(exec_res['matched_rules']),
            'opened_count': len(exec_res['opened_trades']),
            'preview_orders': exec_res['preview_orders'],
            'opened_trades': exec_res['opened_trades'],
            'errors': exec_res['errors'],
        }
        if trade_bundle:
            payload['trade_bundle'] = trade_bundle
        return _json_resp(request, payload)

    app.router.add_get('/terminal', terminal_page)
    app.router.add_post('/api/terminal/login', api_terminal_login)
    app.router.add_post('/api/terminal/logout', api_terminal_logout)
    app.router.add_get('/api/terminal/bootstrap', api_bootstrap)
    if trading_enabled():  # CBR sniper opens trades, so its routes follow the trading switch
        app.router.add_get('/api/terminal/cbr/status', api_cbr_status)
        app.router.add_post('/api/terminal/cbr/rules', api_cbr_rule_create)
        app.router.add_delete('/api/terminal/cbr/rules/{rule_id}', api_cbr_rule_delete)
        app.router.add_post('/api/terminal/cbr/simulate', api_cbr_simulate)
    app.router.add_get('/api/terminal/admin/storage', api_admin_storage)
    app.router.add_post('/api/terminal/admin/storage/trim', api_admin_storage_trim)
    app.router.add_post('/api/terminal/presence', api_terminal_presence)
    app.router.add_get('/api/terminal/admin/subscribers', api_admin_subscribers)
    app.router.add_post('/api/terminal/referral/redeem', api_referral_redeem)
    app.router.add_get('/api/terminal/instruments', api_instruments)
    app.router.add_get('/api/terminal/quotes', api_quotes)
    app.router.add_get('/api/terminal/candles', api_candles)
    app.router.add_get('/api/terminal/orderbook', api_orderbook)
    app.router.add_post('/api/terminal/drawings', api_save_drawings)
    app.router.add_post('/api/terminal/prefs', api_save_prefs)
    if trading_enabled():
        app.router.add_post('/api/terminal/setups', api_publish_setup)
        app.router.add_delete('/api/terminal/setups/{setup_id}', api_delete_setup)
    app.router.add_get('/api/terminal/alerts', api_alerts_list)
    app.router.add_post('/api/terminal/alerts', api_alerts_create)
    app.router.add_delete('/api/terminal/alerts/{alert_id}', api_alerts_delete)
    app.router.add_get('/api/terminal/screener', api_screener)
    app.router.add_get('/api/terminal/tournament', api_tournament)
    app.router.add_post('/api/terminal/tournament/toggle', api_tournament_toggle)
    app.router.add_post('/api/terminal/owner-visibility', api_owner_visibility)
    if trading_enabled():
        app.router.add_post('/api/terminal/demo-account', api_demo_account)
        app.router.add_get('/api/terminal/trades', api_trades_list)
        app.router.add_get('/api/terminal/trades/export.xlsx', api_trades_export_xlsx)
        app.router.add_post('/api/terminal/trades', api_trades_create)
        app.router.add_post('/api/terminal/trades/{trade_id}/publish_club', api_trades_publish_club)
        app.router.add_post('/api/terminal/trades/{trade_id}/close', api_trades_close)
        app.router.add_post('/api/terminal/trades/{trade_id}/partial', api_trades_partial)
        app.router.add_post('/api/terminal/trades/{trade_id}/modify', api_trades_modify)
        app.router.add_delete('/api/terminal/trades/{trade_id}', api_trades_delete)
    app.router.add_post('/api/terminal/tinvest', api_tinvest_config)
    app.router.add_post('/api/terminal/send-chart', api_send_chart_to_chat)
