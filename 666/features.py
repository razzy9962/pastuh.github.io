"""Feature switches read from environment at call time (so tests can toggle them).

TERMINAL_TRADING: trading inside the terminal and the bot (trades, setups, demo accounts, author account,
trade notifications, trade monitor, CBR sniper, setup radar). ON by default.
Set TERMINAL_TRADING=0 only as an emergency switch: it turns the trading routes, loops and notifications off.
"""
import os

_ON = {'1', 'true', 'yes', 'on'}


def trading_enabled() -> bool:
    return str(os.getenv('TERMINAL_TRADING', '1') or '1').strip().lower() in _ON
