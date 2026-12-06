"""Feature switches read from environment at call time (so tests can toggle them).

TERMINAL_TRADING: trading inside the terminal and the bot (trades, setups, demo accounts, author account,
trade notifications, trade monitor, CBR sniper, setup radar). ON by default.
Set TERMINAL_TRADING=0 only as an emergency switch: it turns the trading routes, loops and notifications off.
"""
import os

_ON = {'1', 'true', 'yes', 'on'}


def trading_enabled() -> bool:
    return str(os.getenv('TERMINAL_TRADING', '1') or '1').strip().lower() in _ON


def author_desk_enabled() -> bool:
    """Author desk = the owner's 20M account, author setups ('Идеи'), author trade notifications
    to the channel/club and CBR-sniper / setup-radar auto trades. OFF by default: the site is for
    chart analysis, the history player and the demo account. Set TERMINAL_AUTHOR_DESK=1 to re-enable."""
    return str(os.getenv('TERMINAL_AUTHOR_DESK', '0') or '0').strip().lower() in _ON
