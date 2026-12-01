import hmac
import io
import json
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time
import zlib
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

from market_nodes import pick_new_node

_PROCESS_BOOT_TS = time.time()

SCHEMA = '''
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY, first_seen INTEGER NOT NULL, last_start INTEGER NOT NULL,
    starts INTEGER NOT NULL DEFAULT 1, news INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, days INTEGER NOT NULL,
    stars INTEGER NOT NULL, enabled INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS plan_details (
    plan_id INTEGER PRIMARY KEY REFERENCES plans(id), description TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trial_claims (uid INTEGER PRIMARY KEY, claimed INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS orders (
    token TEXT PRIMARY KEY, uid INTEGER NOT NULL, title TEXT NOT NULL,
    days INTEGER NOT NULL, stars INTEGER NOT NULL, created INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS orders_user_created ON orders(uid, created);
CREATE TABLE IF NOT EXISTS access_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT, uid INTEGER NOT NULL,
    plan_id INTEGER NOT NULL REFERENCES plans(id), title TEXT NOT NULL, days INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','denied')),
    created_at INTEGER NOT NULL, decided_at INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS access_one_open ON access_requests(uid) WHERE status='pending';
CREATE INDEX IF NOT EXISTS access_request_user ON access_requests(uid,id);
CREATE INDEX IF NOT EXISTS access_request_queue ON access_requests(status,id);
CREATE TABLE IF NOT EXISTS payment_drafts (
    uid INTEGER PRIMARY KEY, plan_id INTEGER NOT NULL REFERENCES plans(id),
    title TEXT NOT NULL, days INTEGER NOT NULL, price INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS request_screenshots (
    request_id INTEGER PRIMARY KEY REFERENCES access_requests(id),
    uid INTEGER NOT NULL, price INTEGER NOT NULL DEFAULT 0,
    file_id TEXT NOT NULL DEFAULT '', media_type TEXT NOT NULL DEFAULT 'photo',
    admin_mid INTEGER NOT NULL DEFAULT 0, caption TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS request_screenshots_uid ON request_screenshots(uid, created_at);
CREATE TABLE IF NOT EXISTS order_plans (
    token TEXT PRIMARY KEY REFERENCES orders(token), plan_id INTEGER NOT NULL REFERENCES plans(id)
);
CREATE TABLE IF NOT EXISTS payments (
    charge TEXT PRIMARY KEY, token TEXT NOT NULL REFERENCES orders(token), paid INTEGER NOT NULL,
    stats_excluded INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS payments_token ON payments(token);
CREATE INDEX IF NOT EXISTS payments_stats_paid ON payments(stats_excluded, paid);
CREATE TABLE IF NOT EXISTS memberships (
    uid INTEGER PRIMARY KEY, until INTEGER NOT NULL, removed INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS memberships_expiry ON memberships(removed, until);
CREATE TABLE IF NOT EXISTS renewal_optouts (uid INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS renewal_notices (uid INTEGER NOT NULL, deadline INTEGER NOT NULL,
    sent INTEGER NOT NULL, PRIMARY KEY(uid, deadline));
CREATE INDEX IF NOT EXISTS renewal_notice_age ON renewal_notices(sent);
CREATE TABLE IF NOT EXISTS owner_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT, actor INTEGER NOT NULL, action TEXT NOT NULL,
    subject INTEGER, details TEXT NOT NULL, happened INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS owner_audit_users (
    audit_id INTEGER NOT NULL REFERENCES owner_audit(id), uid INTEGER NOT NULL,
    PRIMARY KEY(audit_id, uid)
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS relays (
    admin_mid INTEGER PRIMARY KEY, uid INTEGER NOT NULL, created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS webhook_updates (update_id INTEGER PRIMARY KEY, seen INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS webhook_seen ON webhook_updates(seen);
CREATE TABLE IF NOT EXISTS reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT, token TEXT NOT NULL UNIQUE REFERENCES orders(token),
    uid INTEGER NOT NULL, admin_mid INTEGER NOT NULL, created INTEGER NOT NULL,
    closed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS plan_extras (
    plan_id INTEGER PRIMARY KEY REFERENCES plans(id),
    old_price INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS promo_codes (
    code TEXT PRIMARY KEY,
    discount_pct INTEGER NOT NULL CHECK(discount_pct BETWEEN 1 AND 99),
    max_uses INTEGER NOT NULL DEFAULT 0,
    used_count INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS promo_usages (
    code TEXT NOT NULL REFERENCES promo_codes(code),
    uid INTEGER NOT NULL,
    request_id INTEGER NOT NULL,
    used_at INTEGER NOT NULL,
    PRIMARY KEY(code, uid, request_id)
);
CREATE TABLE IF NOT EXISTS user_promos (
    uid INTEGER PRIMARY KEY,
    code TEXT NOT NULL REFERENCES promo_codes(code),
    attached_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS request_promos (
    request_id INTEGER PRIMARY KEY REFERENCES access_requests(id),
    code TEXT NOT NULL REFERENCES promo_codes(code)
);
CREATE TABLE IF NOT EXISTS referrals (
    uid INTEGER PRIMARY KEY,
    inviter_id INTEGER NOT NULL,
    rewarded_days INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    rewarded_at INTEGER
);
CREATE INDEX IF NOT EXISTS referrals_inviter ON referrals(inviter_id);
CREATE TABLE IF NOT EXISTS renewal_stage_notices (
    uid INTEGER NOT NULL,
    deadline INTEGER NOT NULL,
    stage INTEGER NOT NULL,
    sent INTEGER NOT NULL,
    PRIMARY KEY(uid, deadline, stage)
);
CREATE TABLE IF NOT EXISTS user_states (
    uid INTEGER PRIMARY KEY,
    state TEXT NOT NULL,
    plan_id INTEGER NOT NULL DEFAULT 0,
    expires INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS receipt_fingerprints (
    request_id INTEGER PRIMARY KEY,
    uid INTEGER NOT NULL,
    file_unique_id TEXT NOT NULL DEFAULT '',
    sha256 TEXT NOT NULL DEFAULT '',
    pdf_status TEXT NOT NULL DEFAULT '',
    created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS draft_reminders (
    uid INTEGER PRIMARY KEY,
    plan_id INTEGER NOT NULL,
    draft_created INTEGER NOT NULL,
    reminded_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS user_profiles (
    uid INTEGER PRIMARY KEY,
    username TEXT NOT NULL DEFAULT '',
    full_name TEXT NOT NULL DEFAULT '',
    updated INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS showcase_slides (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id TEXT NOT NULL,
    media_type TEXT NOT NULL DEFAULT 'photo',
    caption TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS traffic_sources (
    slug TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS user_sources (
    uid INTEGER PRIMARY KEY,
    slug TEXT NOT NULL,
    joined_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS user_sources_slug ON user_sources(slug);
CREATE TABLE IF NOT EXISTS gift_links (
    token TEXT PRIMARY KEY,
    days INTEGER NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    claimed_by INTEGER,
    claimed_at INTEGER
);
CREATE TABLE IF NOT EXISTS churn_surveys (
    uid INTEGER PRIMARY KEY,
    expired_until INTEGER NOT NULL,
    sent_at INTEGER NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    answered_at INTEGER,
    winback_pct INTEGER NOT NULL DEFAULT 0,
    winback_expires INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS whitelist (
    uid INTEGER PRIMARY KEY,
    note TEXT NOT NULL DEFAULT '',
    added_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS stowaway_alerts (
    uid INTEGER PRIMARY KEY,
    alerted_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS membership_freezes (
    uid INTEGER PRIMARY KEY,
    remaining_sec INTEGER NOT NULL,
    frozen_at INTEGER NOT NULL,
    max_until INTEGER NOT NULL,
    cycle_until INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS freeze_history (
    uid INTEGER NOT NULL,
    cycle_until INTEGER NOT NULL,
    used_at INTEGER NOT NULL,
    PRIMARY KEY(uid, cycle_until)
);
CREATE TABLE IF NOT EXISTS terminal_tokens (
    uid INTEGER PRIMARY KEY,
    secret TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS terminal_devices (
    uid INTEGER NOT NULL,
    device_id TEXT NOT NULL,
    label TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    last_seen INTEGER NOT NULL,
    last_login_at INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(uid, device_id)
);
CREATE INDEX IF NOT EXISTS terminal_devices_uid ON terminal_devices(uid, last_seen);
CREATE INDEX IF NOT EXISTS terminal_devices_login ON terminal_devices(uid, last_login_at);
CREATE TABLE IF NOT EXISTS terminal_drawings (
    uid INTEGER NOT NULL,
    symbol TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    data TEXT NOT NULL,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY(uid, symbol, timeframe)
);
CREATE TABLE IF NOT EXISTS terminal_prefs (
    uid INTEGER PRIMARY KEY,
    watchlist TEXT NOT NULL DEFAULT '[]',
    indicators TEXT NOT NULL DEFAULT '{}',
    last_symbol TEXT NOT NULL DEFAULT 'MOEX:SBER',
    last_tf TEXT NOT NULL DEFAULT '1H',
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS terminal_setups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    title TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    drawings TEXT NOT NULL,
    indicators TEXT NOT NULL DEFAULT '{}',
    publish_mode TEXT NOT NULL DEFAULT 'now',
    status TEXT NOT NULL DEFAULT 'active',
    trigger_price REAL NOT NULL DEFAULT 0,
    trigger_side TEXT NOT NULL DEFAULT '',
    ref_price REAL NOT NULL DEFAULT 0,
    author_id INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS terminal_setups_sym ON terminal_setups(symbol, updated_at);
CREATE TABLE IF NOT EXISTS club_channels (
    chat_id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    is_primary INTEGER NOT NULL DEFAULT 0,
    added_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS plan_channel_cfg (
    plan_id INTEGER PRIMARY KEY REFERENCES plans(id),
    customized INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS plan_channels (
    plan_id INTEGER NOT NULL REFERENCES plans(id),
    chat_id INTEGER NOT NULL,
    PRIMARY KEY(plan_id, chat_id)
);
CREATE TABLE IF NOT EXISTS member_channels (
    uid INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    until INTEGER NOT NULL,
    removed INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(uid, chat_id)
);
CREATE INDEX IF NOT EXISTS member_channels_expiry ON member_channels(removed, until);
CREATE TABLE IF NOT EXISTS member_channel_freezes (
    uid INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    remaining_sec INTEGER NOT NULL,
    PRIMARY KEY(uid, chat_id)
);
CREATE TABLE IF NOT EXISTS terminal_cvd_bars (
    symbol TEXT NOT NULL,
    bucket_sec INTEGER NOT NULL,
    ts INTEGER NOT NULL,
    bv DOUBLE PRECISION NOT NULL,
    sv DOUBLE PRECISION NOT NULL,
    dh DOUBLE PRECISION NOT NULL,
    dl DOUBLE PRECISION NOT NULL,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY(symbol, bucket_sec, ts)
);
CREATE INDEX IF NOT EXISTS terminal_cvd_lookup ON terminal_cvd_bars(symbol, bucket_sec, ts);
CREATE TABLE IF NOT EXISTS terminal_market_cache (
    cache_key TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS terminal_market_cache_ts ON terminal_market_cache(updated_at);
CREATE TABLE IF NOT EXISTS terminal_market_locator (
    ns TEXT NOT NULL,
    k TEXT NOT NULL,
    node TEXT NOT NULL,
    PRIMARY KEY(ns, k, node)
);
CREATE TABLE IF NOT EXISTS terminal_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    uid INTEGER NOT NULL,
    symbol TEXT NOT NULL,
    timeframe TEXT NOT NULL DEFAULT '1H',
    condition TEXT NOT NULL,
    target_price DOUBLE PRECISION NOT NULL,
    zone_bot DOUBLE PRECISION NOT NULL DEFAULT 0,
    zone_top DOUBLE PRECISION NOT NULL DEFAULT 0,
    ref_price DOUBLE PRECISION NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1,
    triggered_at INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS terminal_alerts_uid ON terminal_alerts(uid, active);
CREATE INDEX IF NOT EXISTS terminal_alerts_active ON terminal_alerts(active, symbol);
CREATE TABLE IF NOT EXISTS terminal_trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    setup_id INTEGER NOT NULL DEFAULT 0,
    author_id INTEGER NOT NULL,
    symbol TEXT NOT NULL,
    timeframe TEXT NOT NULL DEFAULT '1H',
    direction TEXT NOT NULL,
    deposit_rub DOUBLE PRECISION NOT NULL DEFAULT 5000000,
    entry_price DOUBLE PRECISION NOT NULL,
    tp1_price DOUBLE PRECISION NOT NULL DEFAULT 0,
    tp2_price DOUBLE PRECISION NOT NULL DEFAULT 0,
    tp_price DOUBLE PRECISION NOT NULL,
    sl_price DOUBLE PRECISION NOT NULL,
    tp1_hit INTEGER NOT NULL DEFAULT 0,
    tp2_hit INTEGER NOT NULL DEFAULT 0,
    be_moved INTEGER NOT NULL DEFAULT 0,
    trail_pct DOUBLE PRECISION NOT NULL DEFAULT 0,
    peak_price DOUBLE PRECISION NOT NULL DEFAULT 0,
    leverage DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    rem_share DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    realized_part_rub DOUBLE PRECISION NOT NULL DEFAULT 0,
    fee_bps DOUBLE PRECISION NOT NULL DEFAULT 4.0,
    carry_pct_day DOUBLE PRECISION NOT NULL DEFAULT 0.065,
    status TEXT NOT NULL DEFAULT 'pending',
    opened_at INTEGER NOT NULL DEFAULT 0,
    closed_at INTEGER NOT NULL DEFAULT 0,
    close_price DOUBLE PRECISION NOT NULL DEFAULT 0,
    pnl_rub DOUBLE PRECISION NOT NULL DEFAULT 0,
    pnl_pct DOUBLE PRECISION NOT NULL DEFAULT 0,
    title TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    setup_tag TEXT NOT NULL DEFAULT '',
    loss_reason TEXT NOT NULL DEFAULT '',
    notify_club INTEGER NOT NULL DEFAULT 0,
    is_demo INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS terminal_trades_status ON terminal_trades(status, updated_at);
CREATE INDEX IF NOT EXISTS terminal_trades_demo ON terminal_trades(is_demo, author_id, id);

CREATE TABLE IF NOT EXISTS terminal_demo_accounts (
    uid INTEGER PRIMARY KEY,
    starting_balance_rub DOUBLE PRECISION NOT NULL DEFAULT 1000000.0,
    default_order_rub DOUBLE PRECISION NOT NULL DEFAULT 100000.0,
    updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS terminal_trials (
    uid INTEGER PRIMARY KEY,
    started_at INTEGER NOT NULL,
    until INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS terminal_cbr_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    uid INTEGER NOT NULL,
    is_demo INTEGER NOT NULL DEFAULT 0,
    condition_type TEXT NOT NULL,
    target_value DOUBLE PRECISION NOT NULL,
    ref_rate DOUBLE PRECISION NOT NULL DEFAULT 14.0,
    direction TEXT NOT NULL DEFAULT 'LONG',
    symbols_json TEXT NOT NULL,
    timeframe TEXT NOT NULL DEFAULT '15m',
    deposit_rub DOUBLE PRECISION NOT NULL DEFAULT 5000000.0,
    leverage DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    tp1_pct DOUBLE PRECISION NOT NULL DEFAULT 1.5,
    tp_pct DOUBLE PRECISION NOT NULL DEFAULT 3.5,
    sl_pct DOUBLE PRECISION NOT NULL DEFAULT 1.2,
    notify_club INTEGER NOT NULL DEFAULT 1,
    base_release_id TEXT NOT NULL DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1,
    triggered_at INTEGER NOT NULL DEFAULT 0,
    triggered_rate DOUBLE PRECISION NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS terminal_cbr_rules_active ON terminal_cbr_rules(active, uid);
'''

OWNER_ACCOUNT_RUB = 20_000_000.0
DEFAULT_TRADE_DEPOSIT_RUB = 5_000_000.0
DEMO_MIN_ACCOUNT_RUB = 10_000.0
DEMO_MAX_ACCOUNT_RUB = 500_000_000.0
DEMO_DEFAULT_ACCOUNT_RUB = 1_000_000.0
DEMO_MIN_ORDER_RUB = 1_000.0
DEFAULT_BROKER_FEE_BPS = 4.0       # 0.04% per side (~4,000 RUB round-trip on 5,000,000 RUB)
DEFAULT_SHORT_CARRY_DAY = 0.065    # 0.065%/day (~23.7% p.a.) overnight margin carry on SHORT/borrowed funds
TRIAL_DURATION_SEC = 86400         # 24h one-time terminal test-drive

TRADE_SETUP_TAGS = {
    'aplus_ob': '★ Зона A+ OB',
    'panic_rebound': '🩸 Выкуп пролива',
    'liq_sweep': '⚡ Закол PDH/PDL',
    'cvd_div': '🐋 Дивергенция CVD',
    'ob_wall': '🧱 Плита в стакане',
    'avwap_trend': '⚓ По тренду / AVWAP',
    'cbr_auto': '🏦 Ставка ЦБ (Авто)',
}


def normalize_setup_tag(raw_tag: str = '', title: str = '', note: str = '') -> str:
    tag = str(raw_tag or '').strip().lower()
    if tag in TRADE_SETUP_TAGS:
        return tag
    blob = f'{title} {note}'.lower()
    if 'пролив' in blob or 'капитул' in blob or 'нож' in blob:
        return 'panic_rebound'
    if 'a+' in blob or 'а+' in blob or 'ob' in blob or 'блок' in blob:
        return 'aplus_ob'
    if 'плит' in blob or 'стакан' in blob:
        return 'ob_wall'
    if 'закол' in blob or 'pdh' in blob or 'pdl' in blob or 'ликвидн' in blob:
        return 'liq_sweep'
    if 'cvd' in blob or 'дельт' in blob:
        return 'cvd_div'
    if 'vwap' in blob or 'тренд' in blob:
        return 'avwap_trend'
    return ''


def calc_trade_pnl(
    direction: str,
    entry_price: float,
    mark_price: float,
    deposit_rub: float = DEFAULT_TRADE_DEPOSIT_RUB,
    leverage: float = 1.0,
) -> tuple[float, float]:
    """Calculate ruble profit/loss and % return on margin deposit for LONG or SHORT with leverage."""
    ep = float(entry_price or 0)
    mp = float(mark_price or 0)
    dep = float(deposit_rub or DEFAULT_TRADE_DEPOSIT_RUB)
    lev = max(1.0, float(leverage or 1.0))
    if ep <= 0 or mp <= 0 or dep <= 0:
        return (0.0, 0.0)
    side = str(direction or 'LONG').upper()
    if side == 'SHORT':
        move_pct = ((ep - mp) / ep) * 100.0
    else:
        move_pct = ((mp - ep) / ep) * 100.0
    eff_pct = move_pct * lev
    pnl_rub = round(dep * (eff_pct / 100.0), 2)
    return (pnl_rub, round(eff_pct, 3))


def calc_trade_fees_rub(
    direction: str,
    deposit_rub: float = DEFAULT_TRADE_DEPOSIT_RUB,
    opened_at: int = 0,
    ref_ts: int = 0,
    fee_bps: float = DEFAULT_BROKER_FEE_BPS,
    carry_pct_day: float = DEFAULT_SHORT_CARRY_DAY,
    closed_fraction: float = 1.0,
    leverage: float = 1.0,
) -> dict:
    """Calculate broker turnover commission on leveraged notional + T-Invest style overnight margin/SHORT carry."""
    dep = max(0.0, float(deposit_rub or DEFAULT_TRADE_DEPOSIT_RUB))
    lev = max(1.0, float(leverage or 1.0))
    notional = dep * lev
    bps = max(0.0, float(fee_bps if fee_bps is not None else DEFAULT_BROKER_FEE_BPS))
    c_day = max(0.0, float(carry_pct_day if carry_pct_day is not None else DEFAULT_SHORT_CARRY_DAY))
    entry_fee = notional * (bps / 10000.0)
    exit_fee = notional * max(0.0, min(1.0, float(closed_fraction))) * (bps / 10000.0)
    days_held = 0
    carry_fee = 0.0
    if int(opened_at or 0) > 0 and int(ref_ts or 0) > int(opened_at):
        days_held = max(0, (int(ref_ts) - int(opened_at)) // 86400)
        if days_held > 0:
            side_up = str(direction or '').upper()
            if side_up == 'SHORT':
                carry_fee = notional * (c_day / 100.0) * days_held
            elif lev > 1.001:
                borrowed = dep * (lev - 1.0)
                carry_fee = borrowed * (c_day / 100.0) * days_held
    total_fee = round(entry_fee + exit_fee + carry_fee, 2)
    return {
        'commission_rub': round(entry_fee + exit_fee, 2),
        'carry_rub': round(carry_fee, 2),
        'days_held': int(days_held),
        'total_fees_rub': total_fee,
    }


def build_fallback_loss_reason(trade: dict, q_bar: dict | None = None) -> str:
    """Deterministic hypothesis when a trade closes in minus without full candle history loaded."""
    pnl_r = float(trade.get('pnl_rub') or 0)
    if pnl_r >= 0:
        return ''
    side = str(trade.get('direction') or 'LONG').upper()
    ep = float(trade.get('entry_price') or 0)
    cp = float(trade.get('close_price') or ep)
    sl = float(trade.get('sl_price') or 0)
    lev = max(1.0, float(trade.get('leverage') or 1.0))
    reasons: list[str] = []
    if q_bar and isinstance(q_bar, dict):
        day_chg = float(q_bar.get('change_pct') or 0)
        if side == 'LONG' and day_chg <= -1.8:
            reasons.append(f'вход в ЛОНГ против сильного дневного импульса продаж ({day_chg:+.2f}%)')
        elif side == 'SHORT' and day_chg >= 1.8:
            reasons.append(f'вход в ШОРТ против сильного дневного тренда покупателей ({day_chg:+.2f}%)')
        hi = float(q_bar.get('high') or q_bar.get('h') or 0)
        lo = float(q_bar.get('low') or q_bar.get('l') or 0)
        if ep > 0 and hi > lo > 0:
            day_rng_pct = (hi - lo) / ep * 100.0
            if day_rng_pct >= 3.2:
                reasons.append(f'повышенная волатильность / новостной импульс (размах {day_rng_pct:.1f}%)')
    if ep > 0 and sl > 0:
        sl_dist_pct = abs(ep - sl) / ep * 100.0
        if sl_dist_pct < 0.45:
            reasons.append(f'слишком короткий стоп ({sl_dist_pct:.2f}% от входа — выбило внутридневным шумом)')
    if ep > 0 and cp > 0:
        adv_pct = abs(cp - ep) / ep * 100.0
        if not reasons:
            if adv_pct >= 2.2:
                reasons.append(f'резкий импульс против позиции ({adv_pct:.2f}%) — пробой уровня поддержки/сопротивления без подтверждения объёмом')
            else:
                reasons.append(f'локальный съём ликвидности / вход до закрытия подтверждающей свечи ({adv_pct:.2f}% против точки входа)')
    if lev >= 2.0:
        reasons.append(f'плечо ×{lev:g} кратно усилило просадку по счёту')
    return '🧠 Гипотеза бота: ' + '; '.join(reasons[:3]) + '.'


def now():
    return int(time.time())


def _split_top_level_sql_commas(body: str) -> list[str]:
    parts, cur, depth, in_str = [], [], 0, False
    for ch in body:
        if ch == "'":
            in_str = not in_str
            cur.append(ch)
        elif not in_str:
            if ch == '(':
                depth += 1
                cur.append(ch)
            elif ch == ')':
                depth = max(0, depth - 1)
                cur.append(ch)
            elif ch == ',' and depth == 0:
                parts.append(''.join(cur).strip())
                cur = []
            else:
                cur.append(ch)
        else:
            cur.append(ch)
    if ''.join(cur).strip():
        parts.append(''.join(cur).strip())
    return parts


def parse_schema_plan(schema_sql: str) -> tuple[list[str], list[tuple[str, list[tuple[str, str]]]], list[str]]:
    """Split SQL schema into (1) CREATE TABLE stmts, (2) migratable non-PK columns, (3) CREATE INDEX stmts."""
    stmts = [s.strip() for s in schema_sql.split(';') if s.strip()]
    table_stmts: list[str] = []
    index_stmts: list[str] = []
    table_cols: list[tuple[str, list[tuple[str, str]]]] = []
    for st in stmts:
        if st.upper().startswith('CREATE TABLE'):
            table_stmts.append(st)
            m = re.match(r'CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+(\w+)\s*\((.*)\)\s*\Z', st, re.S | re.I)
            if m:
                tname = m.group(1)
                cols: list[tuple[str, str]] = []
                for item in _split_top_level_sql_commas(m.group(2)):
                    item_clean = ' '.join(item.split())
                    up_item = item_clean.upper()
                    if up_item.startswith(('PRIMARY KEY', 'UNIQUE', 'FOREIGN KEY', 'CHECK', 'CONSTRAINT')):
                        continue
                    col_name = item_clean.split()[0]
                    if 'PRIMARY KEY' in up_item:
                        continue
                    safe_def = re.sub(r'\s+REFERENCES\s+\w+\([^)]+\)', '', item_clean, flags=re.I)
                    if 'NOT NULL' in safe_def.upper() and 'DEFAULT' not in safe_def.upper():
                        if any(t in safe_def.upper() for t in ('INT', 'BIGINT', 'DOUBLE', 'REAL', 'NUMERIC')):
                            safe_def += ' DEFAULT 0'
                        else:
                            safe_def += " DEFAULT ''"
                    cols.append((col_name, safe_def))
                table_cols.append((tname, cols))
        else:
            index_stmts.append(st)
    return table_stmts, table_cols, index_stmts


# Process-local hint: set when trades or alerts are written, so the background monitor can
# stay idle (and let Neon compute suspend) instead of querying the DB every few seconds.
WORK_HINT = threading.Event()
_WORK_TABLES = ('terminal_trades', 'terminal_alerts')


def note_sql_write(sql: str) -> None:
    head = str(sql or '').lstrip()[:12].upper()
    if head.startswith(('INSERT', 'UPDATE', 'DELETE', 'REPLACE')) and any(t in sql for t in _WORK_TABLES):
        WORK_HINT.set()


class Store:
    def __init__(self, path):
        self._init_caches()
        self.path = path
        table_stmts, table_cols, index_stmts = parse_schema_plan(SCHEMA)
        with self.connection() as db:
            db.execute('PRAGMA journal_mode=WAL')
            # Pass 1: create tables first (safe on both fresh & legacy DBs)
            for st in table_stmts:
                db.execute(st)
            # Retired feature: permanently remove consent/view audit data and its tables.
            db.execute('DROP TABLE IF EXISTS terminal_demo_share_audit')
            db.execute('DROP TABLE IF EXISTS terminal_demo_share')
            # Pass 2: add any missing columns across ALL tables BEFORE creating indexes
            for tname, cols in table_cols:
                existing = {r['name'] for r in db.execute(f'PRAGMA table_info({tname})').fetchall()}
                for cname, cdef in cols:
                    if cname not in existing:
                        db.execute(f'ALTER TABLE {tname} ADD COLUMN {cdef}')
            # Pass 3: create indexes now that every column is guaranteed to exist
            for idx_st in index_stmts:
                db.execute(idx_st)
            # Pass 4: seed initial settings
            self._seed(db)

    def _init_caches(self):
        self._cache_lock = threading.RLock()
        self._settings_cache = None
        self._settings_loaded_at = 0.0
        self._has_showcase = None
        self._auth_epoch = 0
        self._setups_epoch = 0
        self._market_shard_store = None
        self._market_shards: list = []
        self.node_label = 'main'
        self._loc_lock = threading.RLock()
        self._loc_cache: dict = {}
        self._loc_miss: dict = {}
        self._closed = False

    def attach_secondary_market_store(self, secondary_store, node_label: str | None = None):
        """Attach an extra Neon DB (DATABASE_URL_2, DATABASE_URL_3, ...) that holds market data.

        Placement is sticky (see _locate): attaching a database never moves data that is already stored.
        """
        if secondary_store is not None and secondary_store is not self and secondary_store not in self._market_shards:
            taken = {'main', *(getattr(s, 'node_label', '') for s in self._market_shards)}
            label = str(node_label or '').strip()[:40] or f'shard{len(self._market_shards) + 1}'
            if label in taken:
                label = f'{label}#{len(self._market_shards) + 1}'
            secondary_store.node_label = label
            self._market_shards.append(secondary_store)
            self._market_shard_store = self._market_shards[0]
        return self._market_shard_store

    def market_shards(self) -> list:
        return list(getattr(self, '_market_shards', ()))

    def _market_nodes(self) -> list:
        return [self, *self.market_shards()]

    def _node_by_label(self, label):
        if label == 'main':
            return self
        for sh in self.market_shards():
            if getattr(sh, 'node_label', None) == label:
                return sh
        return None

    _LOCATOR_PROBES = {
        'cvd': 'SELECT 1 AS x FROM terminal_cvd_bars WHERE symbol=? LIMIT 1',
        'mc': 'SELECT 1 AS x FROM terminal_market_cache WHERE cache_key=? LIMIT 1',
    }
    _LOCATOR_MISS_TTL = 300

    def _discover_locations(self, ns: str, key: str):
        """Which nodes already hold data for key. certain=False if some node could not be queried."""
        probe = self._LOCATOR_PROBES[ns]
        labels: list[str] = []
        certain = True
        for node in self._market_nodes():
            try:
                if node.one(probe, key):
                    labels.append(node.node_label)
            except Exception:
                certain = False
        return labels, certain

    def _record_location(self, ns: str, key: str, label: str):
        with self.connection() as db:
            db.execute(
                'INSERT INTO terminal_market_locator(ns, k, node) VALUES (?, ?, ?) ON CONFLICT(ns, k, node) DO NOTHING',
                (ns, key, label),
            )

    def _add_location(self, ns: str, key: str, label: str):
        """Remember an extra node that now holds data for key (used on failover to primary)."""
        try:
            self._record_location(ns, key, label)
        except Exception:
            return
        with self._loc_lock:
            cur = self._loc_cache.get((ns, key))
            if cur is not None and label not in cur:
                self._loc_cache[(ns, key)] = (*cur, label)
            self._loc_miss.pop((ns, key), None)

    def _pick_node_label(self, ns: str) -> str:
        nodes = self._market_nodes()
        counts = {n.node_label: 0 for n in nodes}
        for r in self.all('SELECT node, COUNT(*) AS c FROM terminal_market_locator WHERE ns=? GROUP BY node', ns):
            if r['node'] in counts:
                counts[r['node']] = int(r['c'] or 0)
        return pick_new_node(counts, [n.node_label for n in nodes])

    def _resolve_labels(self, labels) -> list:
        return [n for n in (self._node_by_label(lbl) for lbl in labels) if n is not None]

    def _locate(self, ns: str, key: str, create: bool) -> list:
        """Nodes that hold key (a CVD symbol or a cache key).

        Placement is sticky. A key is pinned to the node where its data already is; the pin is stored in
        terminal_market_locator on the primary DB. Reads query every pinned node. Writes go to the first pin.
        A key with no data yet is pinned to the least-loaded node on its first write.
        """
        if len(self._market_nodes()) == 1:
            return [self]
        ck = (ns, key)
        labels = self._loc_cache.get(ck)
        if labels is not None:
            return self._resolve_labels(labels)
        with self._loc_lock:
            labels = self._loc_cache.get(ck)
            if labels is None:
                pinned = tuple(r['node'] for r in self.all(
                    'SELECT node FROM terminal_market_locator WHERE ns=? AND k=? ORDER BY node', ns, key))
                if pinned:
                    labels = pinned
                else:
                    miss = self._loc_miss.get(ck)
                    if not create and miss is not None and now() - miss < self._LOCATOR_MISS_TTL:
                        return []
                    found, certain = self._discover_locations(ns, key)
                    if found:
                        labels = tuple(found)
                        for lbl in labels:
                            self._record_location(ns, key, lbl)
                    elif create and certain:
                        labels = (self._pick_node_label(ns),)
                        self._record_location(ns, key, labels[0])
                    elif create:
                        # A node is unreachable, so it may hold this key. Write to primary and pin nothing yet.
                        return [self]
                    else:
                        if certain:
                            self._loc_miss[ck] = now()
                        return []
                self._loc_cache[ck] = labels
        return self._resolve_labels(labels)

    def _write_node(self, ns: str, key: str):
        nodes = self._locate(ns, key, create=True)
        return nodes[0] if nodes else self

    def _market_shard_for_key(self, key: str):
        """Node that stores CVD history for a symbol (sticky, see _locate)."""
        return self._write_node('cvd', str(key or ''))

    def invalidate_caches(self):
        with self._cache_lock:
            self._settings_cache = None
            self._settings_loaded_at = 0.0
            self._has_showcase = None
            self._auth_epoch += 1
            self._setups_epoch += 1

    def close(self):
        self._closed = True
        shards = list(getattr(self, '_market_shards', ()))
        sec = getattr(self, '_market_shard_store', None)
        if sec is not None and sec not in shards:
            shards.append(sec)
        self._market_shards = []
        self._market_shard_store = None
        for sh in shards:
            try:
                sh.close()
            except Exception:
                pass

    @staticmethod
    def _seed(db):
        seed = db.execute("INSERT INTO settings VALUES ('initialized', '1') ON CONFLICT(key) DO NOTHING")
        if seed.rowcount:
            db.execute('INSERT INTO plans(title, days, stars) VALUES (?, ?, ?)', ('Доступ на 30 дней', 30, 250))
        db.execute("INSERT INTO settings VALUES ('sales_paused','1') ON CONFLICT(key) DO NOTHING")
        db.execute('UPDATE users SET news=1 WHERE news=0')
        # Seamless auto-migration for existing SQLite DBs created before TP1 / BE / Net-fee columns
        if isinstance(db, sqlite3.Connection):
            existing = {r['name'] for r in db.execute('PRAGMA table_info(terminal_trades)').fetchall()}
            for col_def, col_name in (
                ('tp1_price DOUBLE PRECISION NOT NULL DEFAULT 0', 'tp1_price'),
                ('tp2_price DOUBLE PRECISION NOT NULL DEFAULT 0', 'tp2_price'),
                ('tp1_hit INTEGER NOT NULL DEFAULT 0', 'tp1_hit'),
                ('tp2_hit INTEGER NOT NULL DEFAULT 0', 'tp2_hit'),
                ('be_moved INTEGER NOT NULL DEFAULT 0', 'be_moved'),
                ('trail_pct DOUBLE PRECISION NOT NULL DEFAULT 0', 'trail_pct'),
                ('peak_price DOUBLE PRECISION NOT NULL DEFAULT 0', 'peak_price'),
                ('leverage DOUBLE PRECISION NOT NULL DEFAULT 1.0', 'leverage'),
                ('rem_share DOUBLE PRECISION NOT NULL DEFAULT 1.0', 'rem_share'),
                ('realized_part_rub DOUBLE PRECISION NOT NULL DEFAULT 0', 'realized_part_rub'),
                ('fee_bps DOUBLE PRECISION NOT NULL DEFAULT 4.0', 'fee_bps'),
                ('carry_pct_day DOUBLE PRECISION NOT NULL DEFAULT 0.065', 'carry_pct_day'),
                ("setup_tag TEXT NOT NULL DEFAULT ''", 'setup_tag'),
                ("loss_reason TEXT NOT NULL DEFAULT ''", 'loss_reason'),
                ('is_demo INTEGER NOT NULL DEFAULT 0', 'is_demo'),
            ):
                if col_name not in existing:
                    db.execute(f'ALTER TABLE terminal_trades ADD COLUMN {col_def}')

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('PRAGMA busy_timeout=15000')
        try:
            with db:
                yield db
        finally:
            db.close()

    def run(self, sql, *args):
        note_sql_write(sql)
        with self.connection() as db:
            cur = db.execute(sql, args)
            inserted = cur.fetchone() if cur.description else None
            res = cur.rowcount, inserted['id'] if inserted else None
        low = sql.lower()
        if 'settings' in low:
            with self._cache_lock:
                self._settings_cache = None
        if 'showcase_slides' in low:
            with self._cache_lock:
                self._has_showcase = None
        return res

    def one(self, sql, *args):
        with self.connection() as db:
            return db.execute(sql, args).fetchone()

    def all(self, sql, *args):
        with self.connection() as db:
            return db.execute(sql, args).fetchall()

    def get(self, key, default=None):
        with self._cache_lock:
            now_m = time.monotonic()
            if self._settings_cache is not None and (now_m - self._settings_loaded_at) < 60.0:
                return self._settings_cache.get(key, default)
        rows = self.all('SELECT key, value FROM settings')
        snap = {r['key']: r['value'] for r in rows}
        with self._cache_lock:
            self._settings_cache = snap
            self._settings_loaded_at = time.monotonic()
            return snap.get(key, default)

    def set(self, key, value):
        str_val = str(value)
        with self.connection() as db:
            db.execute('INSERT INTO settings VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value', (key, str_val))
        with self._cache_lock:
            if self._settings_cache is not None:
                self._settings_cache[key] = str_val

    def has_showcase_slides(self):
        with self._cache_lock:
            if self._has_showcase is not None:
                return self._has_showcase
        exists = bool(self.one('SELECT 1 FROM showcase_slides LIMIT 1'))
        with self._cache_lock:
            self._has_showcase = exists
        return exists

    def start(self, uid, at):
        self.run('''INSERT INTO users(id, first_seen, last_start, news) VALUES (?, ?, ?, 1)
            ON CONFLICT(id) DO UPDATE SET last_start=excluded.last_start, starts=users.starts+1, news=1''', uid, at, at)

    @staticmethod
    def _plan_cids_in_tx(db, plan_id):
        if plan_id:
            cfg = db.execute('SELECT customized FROM plan_channel_cfg WHERE plan_id=?', (int(plan_id),)).fetchone()
            if cfg and int(cfg['customized']):
                rows = db.execute('SELECT chat_id FROM plan_channels WHERE plan_id=? ORDER BY chat_id', (int(plan_id),)).fetchall()
                return [int(r['chat_id']) for r in rows]
        rows = db.execute('SELECT chat_id FROM club_channels WHERE enabled=1 ORDER BY is_primary DESC, added_at ASC').fetchall()
        return [int(r['chat_id']) for r in rows]

    def _grant(self, db, uid, days, at, channel_ids=None):
        fr = db.execute('SELECT remaining_sec FROM membership_freezes WHERE uid=?', (uid,)).fetchone()
        extra_sec = 0
        if fr:
            extra_sec = max(0, int(fr['remaining_sec']))
            db.execute('DELETE FROM membership_freezes WHERE uid=?', (uid,))
        ch_freezes = {
            int(r['chat_id']): max(0, int(r['remaining_sec']))
            for r in db.execute('SELECT chat_id, remaining_sec FROM member_channel_freezes WHERE uid=?', (uid,)).fetchall()
        }
        if ch_freezes:
            db.execute('DELETE FROM member_channel_freezes WHERE uid=?', (uid,))
        db.execute('UPDATE churn_surveys SET winback_pct=0, winback_expires=0 WHERE uid=?', (uid,))
        prev_mem = db.execute('SELECT until FROM memberships WHERE uid=? AND until>?', (uid, at)).fetchone()
        has_mc = bool(db.execute('SELECT 1 FROM member_channels WHERE uid=? LIMIT 1', (uid,)).fetchone())
        if prev_mem and not has_mc:
            prim = db.execute('SELECT chat_id FROM club_channels WHERE is_primary=1 LIMIT 1').fetchone()
            if prim:
                db.execute(
                    'INSERT INTO member_channels(uid, chat_id, until, removed) VALUES (?, ?, ?, 0) ON CONFLICT DO NOTHING',
                    (int(uid), int(prim['chat_id']), int(prev_mem['until'])),
                )

        add_sec = int(days) * 86400
        delta = extra_sec + add_sec
        self._auth_epoch += 1
        main_until = db.execute('''INSERT INTO memberships(uid, until) VALUES (?, ?)
            ON CONFLICT(uid) DO UPDATE SET
                until=(CASE WHEN memberships.until > ? THEN memberships.until ELSE ? END)+?, removed=0
            RETURNING until''', (uid, at + delta, at, at, delta)).fetchone()['until']

        target_cids = (
            [int(c) for c in channel_ids if int(c) != 0]
            if channel_ids is not None else
            self._plan_cids_in_tx(db, None)
        )
        all_cids = set(target_cids) | set(ch_freezes.keys())
        if channel_ids is not None and not all_cids:
            db.execute(
                'INSERT INTO member_channels(uid, chat_id, until, removed) VALUES (?, 0, 0, 1) ON CONFLICT DO NOTHING',
                (int(uid),),
            )
        for cid in all_cids:
            ch_extra = ch_freezes.get(cid, 0)
            ch_delta = ch_extra + (add_sec if cid in target_cids else 0)
            if ch_delta <= 0:
                continue
            db.execute(
                '''INSERT INTO member_channels(uid, chat_id, until, removed) VALUES (?, ?, ?, 0)
                ON CONFLICT(uid, chat_id) DO UPDATE SET
                    until=(CASE WHEN member_channels.until > ? THEN member_channels.until ELSE ? END)+?,
                    removed=0''',
                (int(uid), int(cid), at + ch_delta, at, at, ch_delta),
            )
        return main_until

    @staticmethod
    def _begin_payment(db):
        db.execute('BEGIN IMMEDIATE')

    @staticmethod
    def _audit(db, actor, action, subject, details, at):
        return db.execute('''INSERT INTO owner_audit(actor,action,subject,details,happened)
            VALUES (?, ?, ?, ?, ?) RETURNING id''',
            (actor, action, subject, json.dumps(details, ensure_ascii=False), at)).fetchone()['id']

    def grant(self, uid, days, at, actor=None, channel_ids=None):
        with self.connection() as db:
            end = self._grant(db, uid, days, at, channel_ids=channel_ids)
            if actor is not None:
                info = {'days': days, 'until': end}
                if channel_ids is not None:
                    info['channels'] = [int(c) for c in channel_ids]
                self._audit(db, actor, 'grant', uid, info, at)
            return end

    def extend_all(self, actor, confirmation, days, at):
        with self.connection() as db:
            used = db.execute('''DELETE FROM settings WHERE key='extend_confirmation' AND value=?''', (confirmation,))
            if not used.rowcount:
                return None
            ident = self._audit(db, actor, 'extend_all', None, {'days': days}, at)
            delta_sec = days * 86400
            db.execute('''INSERT INTO owner_audit_users(audit_id,uid)
                SELECT ?, uid FROM memberships WHERE until>?
                UNION
                SELECT ?, uid FROM membership_freezes''', (ident, at, ident))
            done_active = db.execute('''UPDATE memberships SET until=until+?
                WHERE until>?''', (delta_sec, at))
            done_frozen = db.execute('''UPDATE membership_freezes SET remaining_sec=remaining_sec+?''', (delta_sec,))
            db.execute('UPDATE member_channels SET until=until+? WHERE until>?', (delta_sec, at))
            db.execute('UPDATE member_channel_freezes SET remaining_sec=remaining_sec+?', (delta_sec,))
            cnt = done_active.rowcount + done_frozen.rowcount
        with self._cache_lock:
            self._settings_cache = None
            self._auth_epoch += 1
        return cnt

    def record_order(self, token, uid, plan, at):
        with self.connection() as db:
            db.execute('INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?)',
                       (token, uid, plan['title'], plan['days'], plan['stars'], at))
            db.execute('INSERT INTO order_plans VALUES (?, ?)', (token, plan['id']))

    def reserve_reminder(self, uid, deadline, at):
        with self.connection() as db:
            cur = db.execute('''INSERT INTO renewal_notices(uid,deadline,sent)
                SELECT uid,until,? FROM memberships WHERE uid=? AND until=? AND until>?
                AND NOT EXISTS (SELECT 1 FROM renewal_optouts WHERE uid=memberships.uid)
                ON CONFLICT(uid,deadline) DO NOTHING''', (at, uid, deadline, at))
            return bool(cur.rowcount)

    def next_renewal(self, admin, at):
        return self.one('''SELECT MIN(m.until) AS deadline FROM memberships m
            WHERE m.uid<>? AND m.until>?
            AND NOT EXISTS (SELECT 1 FROM renewal_optouts o WHERE o.uid=m.uid)
            AND NOT EXISTS (SELECT 1 FROM renewal_notices r WHERE r.uid=m.uid AND r.deadline=m.until)''', admin, at)['deadline']

    def due_renewals(self, admin, at, lead):
        return self.all('''SELECT m.uid,m.until FROM memberships m
            WHERE m.uid<>? AND m.until>? AND m.until<=?
            AND NOT EXISTS (SELECT 1 FROM renewal_optouts o WHERE o.uid=m.uid)
            AND NOT EXISTS (SELECT 1 FROM renewal_notices r WHERE r.uid=m.uid AND r.deadline=m.until)
            ORDER BY m.until LIMIT 50''', admin, at, at+lead)

    def apply_payment(self, token, uid, currency, amount, charge, at):
        """Apply signed-off Telegram payment exactly once, in the same DB transaction as granting."""
        with self.connection() as db:
            self._begin_payment(db)
            order = db.execute('SELECT * FROM orders WHERE token=?', (token,)).fetchone()
            if not order or order['uid'] != uid or amount != order['stars'] or currency != 'XTR' or not charge:
                return 'invalid', None
            cur = db.execute('''INSERT INTO payments(charge,token,paid)
                VALUES (?, ?, ?) ON CONFLICT(charge) DO NOTHING''', (charge, token, at))
            if not cur.rowcount:
                return 'duplicate', None
            op = db.execute('SELECT plan_id FROM order_plans WHERE token=?', (token,)).fetchone()
            cids = self._plan_cids_in_tx(db, op['plan_id']) if op else None
            return 'applied', self._grant(db, uid, order['days'], at, channel_ids=cids)

    def set_payment_stats_excluded(self, charge, excluded, *, actor=None):
        """Exclude/include a recorded payment in business stats without changing the user's access."""
        clean_charge = str(charge or '').strip()
        if not clean_charge or len(clean_charge) > 256 or '\\n' in clean_charge or '\\r' in clean_charge:
            return None
        next_flag = 1 if bool(excluded) else 0
        with self.connection() as db:
            row = db.execute('''SELECT p.charge,p.paid,p.stats_excluded,o.uid,o.title,o.days,o.stars
                FROM payments p JOIN orders o ON o.token=p.token WHERE p.charge=?''', (clean_charge,)).fetchone()
            if not row:
                return None
            result = dict(row)
            previous = int(result.get('stats_excluded') or 0)
            if previous == next_flag:
                return result
            db.execute('UPDATE payments SET stats_excluded=? WHERE charge=?', (next_flag, clean_charge))
            result['stats_excluded'] = next_flag
            if actor is not None:
                action = 'payment_stats_exclude' if next_flag else 'payment_stats_restore'
                self._audit(db, actor, action, int(result['uid']), {
                    'charge': clean_charge,
                    'amount': int(result['stars'] or 0),
                    'previously_excluded': previous,
                    'stats_excluded': next_flag,
                }, now())
            return result

    def create_plan(self, title, days, stars, description, *, actor=None, enabled=0):
        with self.connection() as db:
            row = db.execute('INSERT INTO plans(title,days,stars,enabled) VALUES (?, ?, ?, ?) RETURNING id',
                             (title, days, stars, enabled)).fetchone()
            ident = row['id']
            if description:
                db.execute('INSERT INTO plan_details VALUES (?, ?)', (ident, description))
            if actor is not None:
                self._audit(db, actor, 'plan_create', ident, {'title': title, 'days': days, 'stars': stars, 'enabled': enabled}, now())
            return ident

    def edit_plan(self, ident, fields, actor):
        columns = {'title', 'stars', 'days', 'enabled', 'description', 'old_price'}
        if not fields or fields.keys() - columns:
            raise ValueError('Unknown plan fields')
        with self.connection() as db:
            p = db.execute('''SELECT plans.*, COALESCE(d.description,'') AS description,
                COALESCE(e.old_price, 0) AS old_price
                FROM plans LEFT JOIN plan_details d ON plans.id=d.plan_id
                LEFT JOIN plan_extras e ON plans.id=e.plan_id WHERE plans.id=?''', (ident,)).fetchone()
            if not p:
                return False
            edits = {k: {'before': p[k], 'after': v} for k, v in fields.items() if p[k] != v}
            for key, delta in edits.items():
                if key == 'description':
                    db.execute('''INSERT INTO plan_details VALUES (?, ?) ON CONFLICT(plan_id)
                        DO UPDATE SET description=excluded.description''', (ident, delta['after']))
                elif key == 'old_price':
                    db.execute('''INSERT INTO plan_extras VALUES (?, ?) ON CONFLICT(plan_id)
                        DO UPDATE SET old_price=excluded.old_price''', (ident, delta['after']))
                else:
                    db.execute(f'UPDATE plans SET {key}=? WHERE id=?', (delta['after'], ident))
            if edits:
                self._audit(db, actor, 'plan_edit', ident, edits, now())
            return True

    def claim_trial(self, uid, at):
        with self.connection() as db:
            self._begin_payment(db)
            row = db.execute('''INSERT INTO trial_claims(uid,claimed)
                SELECT ?, ? WHERE NOT EXISTS (SELECT 1 FROM memberships WHERE uid=?)
                AND EXISTS (SELECT 1 FROM settings WHERE key='trial_enabled' AND value='1')
                ON CONFLICT(uid) DO NOTHING RETURNING uid''', (uid, at, uid)).fetchone()
            return self._grant(db, uid, 1, at) if row else None

    @staticmethod
    def _active_promo_for_user(db, uid):
        row = db.execute('''SELECT p.* FROM user_promos u
            JOIN promo_codes p ON p.code=u.code
            WHERE u.uid=? AND p.enabled=1 AND (p.max_uses=0 OR p.used_count<p.max_uses)
            AND NOT EXISTS (SELECT 1 FROM promo_usages pu WHERE pu.code=p.code AND pu.uid=u.uid)''', (uid,)).fetchone()
        return row

    @staticmethod
    def _loyalty_pct_for_user(db, uid, at):
        row = db.execute("SELECT value FROM settings WHERE key='loyalty_discount_pct'").fetchone()
        raw = row['value'] if row else '0'
        pct = int(raw) if raw and raw.isdecimal() else 0
        if not (1 <= pct <= 90):
            return 0
        active = db.execute('SELECT 1 FROM memberships WHERE uid=? AND until>?', (uid, at)).fetchone()
        return pct if active else 0

    @staticmethod
    def _winback_pct_for_user(db, uid, at):
        row = db.execute(
            'SELECT winback_pct FROM churn_surveys WHERE uid=? AND winback_pct>0 AND winback_expires>?',
            (uid, at),
        ).fetchone()
        if not row:
            return 0
        pct = int(row['winback_pct'])
        return pct if 1 <= pct <= 90 else 0

    @classmethod
    def _discounted_price(cls, db, uid, base_price, at=None):
        if not base_price:
            return 0, None
        ts = now() if at is None else at
        promo = cls._active_promo_for_user(db, uid)
        promo_pct = promo['discount_pct'] if promo else 0
        loyalty_pct = cls._loyalty_pct_for_user(db, uid, ts)
        winback_pct = cls._winback_pct_for_user(db, uid, ts)
        best_pct = max(promo_pct, loyalty_pct, winback_pct)
        if best_pct <= 0:
            return base_price, None
        discounted = max(1, (base_price * (100 - best_pct) + 50) // 100)
        used_promo = promo if (promo and promo_pct >= max(loyalty_pct, winback_pct)) else None
        return discounted, used_promo

    def user_loyalty_discount(self, uid, at=None):
        ts = now() if at is None else at
        with self.connection() as db:
            return self._loyalty_pct_for_user(db, uid, ts)

    def user_winback_discount(self, uid, at=None):
        ts = now() if at is None else at
        with self.connection() as db:
            return self._winback_pct_for_user(db, uid, ts)

    def create_promo(self, code, discount_pct, max_uses, at, *, actor=None):
        clean = code.strip().upper()
        with self.connection() as db:
            db.execute('''INSERT INTO promo_codes(code, discount_pct, max_uses, used_count, enabled, created_at)
                VALUES (?, ?, ?, 0, 1, ?)
                ON CONFLICT(code) DO UPDATE SET
                    discount_pct=excluded.discount_pct, max_uses=excluded.max_uses, enabled=1''',
                (clean, discount_pct, max_uses, at))
            if actor is not None:
                self._audit(db, actor, 'promo_save', None, {'code': clean, 'discount_pct': discount_pct, 'max_uses': max_uses}, at)
            return clean

    def toggle_promo(self, code, enabled, *, actor=None, at=None):
        clean = code.strip().upper()
        with self.connection() as db:
            cur = db.execute('UPDATE promo_codes SET enabled=? WHERE code=?', (int(bool(enabled)), clean))
            if cur.rowcount and actor is not None:
                self._audit(db, actor, 'promo_toggle', None, {'code': clean, 'enabled': int(bool(enabled))}, at or now())
            return bool(cur.rowcount)

    def apply_user_promo(self, uid, raw_code, at):
        clean = (raw_code or '').strip().upper()
        if not clean:
            return 'not_found', None
        with self.connection() as db:
            p = db.execute('SELECT * FROM promo_codes WHERE code=? AND enabled=1', (clean,)).fetchone()
            if not p:
                return 'not_found', None
            if p['max_uses'] > 0 and p['used_count'] >= p['max_uses']:
                return 'exhausted', None
            if db.execute('SELECT 1 FROM promo_usages WHERE code=? AND uid=?', (clean, uid)).fetchone():
                return 'already_used', None
            db.execute('''INSERT INTO user_promos(uid, code, attached_at) VALUES (?, ?, ?)
                ON CONFLICT(uid) DO UPDATE SET code=excluded.code, attached_at=excluded.attached_at''', (uid, clean, at))
            draft = db.execute('SELECT * FROM payment_drafts WHERE uid=?', (uid,)).fetchone()
            if draft:
                plan = db.execute('SELECT stars FROM plans WHERE id=?', (draft['plan_id'],)).fetchone()
                base = plan['stars'] if plan else draft['price']
                new_price, _ = self._discounted_price(db, uid, base, at)
                db.execute('UPDATE payment_drafts SET price=? WHERE uid=?', (new_price, uid))
            return 'ok', p

    def get_user_promo(self, uid):
        with self.connection() as db:
            return self._active_promo_for_user(db, uid)

    def clear_user_promo(self, uid):
        self.run('DELETE FROM user_promos WHERE uid=?', uid)

    def set_user_state(self, uid, state, plan_id=0, ttl=900):
        self.run('''INSERT INTO user_states(uid, state, plan_id, expires) VALUES (?, ?, ?, ?)
            ON CONFLICT(uid) DO UPDATE SET state=excluded.state, plan_id=excluded.plan_id, expires=excluded.expires''',
            uid, state, plan_id, now() + ttl)

    def get_user_state(self, uid):
        row = self.one('SELECT * FROM user_states WHERE uid=?', uid)
        if row and row['expires'] > now():
            return row
        if row:
            self.clear_user_state(uid)
        return None

    def clear_user_state(self, uid):
        self.run('DELETE FROM user_states WHERE uid=?', uid)

    def register_referral(self, uid, inviter_id, at):
        if not inviter_id or uid == inviter_id:
            return False
        with self.connection() as db:
            if not db.execute('SELECT 1 FROM users WHERE id=?', (inviter_id,)).fetchone():
                return False
            if db.execute('SELECT 1 FROM memberships WHERE uid=?', (uid,)).fetchone():
                return False
            cur = db.execute('''INSERT INTO referrals(uid, inviter_id, rewarded_days, created_at)
                VALUES (?, ?, 0, ?) ON CONFLICT(uid) DO NOTHING''', (uid, inviter_id, at))
            return bool(cur.rowcount)

    def claim_referral_bonus(self, uid, at):
        with self.connection() as db:
            self._begin_payment(db)
            ref = db.execute('SELECT * FROM referrals WHERE uid=? AND rewarded_at IS NULL', (uid,)).fetchone()
            if not ref:
                return None
            row = db.execute("SELECT value FROM settings WHERE key='referral_days'").fetchone()
            raw_days = row['value'] if row else '7'
            bonus_days = int(raw_days) if raw_days.isdecimal() else 7
            if bonus_days <= 0:
                return None
            inviter_until = self._grant(db, ref['inviter_id'], bonus_days, at)
            db.execute('UPDATE referrals SET rewarded_days=?, rewarded_at=? WHERE uid=?', (bonus_days, at, uid))
            return {'inviter_id': ref['inviter_id'], 'bonus_days': bonus_days, 'until': inviter_until}

    def referral_stats(self, uid):
        return self.one('''SELECT COUNT(*) AS invited,
            COALESCE(SUM(CASE WHEN rewarded_at IS NOT NULL THEN 1 ELSE 0 END), 0) AS paid_referrals,
            COALESCE(SUM(rewarded_days), 0) AS bonus_days
            FROM referrals WHERE inviter_id=?''', uid)

    def reserve_stage_reminder(self, uid, deadline, stage, at):
        with self.connection() as db:
            cur = db.execute('''INSERT INTO renewal_stage_notices(uid, deadline, stage, sent)
                SELECT uid, until, ?, ? FROM memberships WHERE uid=? AND until=? AND until>?
                AND NOT EXISTS (SELECT 1 FROM renewal_optouts WHERE uid=memberships.uid)
                ON CONFLICT(uid, deadline, stage) DO NOTHING''', (stage, at, uid, deadline, at))
            return bool(cur.rowcount)

    def due_early_renewals(self, admin, at, min_lead, max_lead, stage):
        return self.all('''SELECT m.uid, m.until FROM memberships m
            WHERE m.uid<>? AND m.until>? AND m.until<=?
            AND NOT EXISTS (SELECT 1 FROM renewal_optouts o WHERE o.uid=m.uid)
            AND NOT EXISTS (SELECT 1 FROM renewal_stage_notices s WHERE s.uid=m.uid AND s.deadline=m.until AND s.stage=?)
            ORDER BY m.until LIMIT 50''', admin, at + min_lead, at + max_lead, stage)

    def last_user_plan(self, uid):
        return self.one('''SELECT p.id, p.title, p.days, p.stars FROM access_requests r
            JOIN plans p ON p.id=r.plan_id
            WHERE r.uid=? AND r.status='approved' AND p.enabled=1
            ORDER BY r.id DESC LIMIT 1''', uid)

    def revenue_stats(self, at, admin):
        summary = self.one('''SELECT
            COUNT(*) AS users,
            COALESCE(SUM(starts), 0) AS starts,
            (SELECT COUNT(*) FROM memberships WHERE until>?) AS active,
            (SELECT COUNT(*) FROM trial_claims) AS trials,
            (SELECT COUNT(*) FROM access_requests WHERE status='pending') AS pending,
            (SELECT COUNT(*) FROM payments WHERE stats_excluded=0) AS paid_total,
            (SELECT COUNT(*) FROM payments WHERE stats_excluded=1) AS excluded_total,
            (SELECT COALESCE(SUM(o.stars), 0) FROM payments p JOIN orders o ON p.token=o.token WHERE p.stats_excluded=0 AND p.charge LIKE 'req-%' AND p.paid>=?) AS rub_day,
            (SELECT COUNT(*) FROM payments p WHERE p.stats_excluded=0 AND p.charge LIKE 'req-%' AND p.paid>=?) AS cnt_day,
            (SELECT COALESCE(SUM(o.stars), 0) FROM payments p JOIN orders o ON p.token=o.token WHERE p.stats_excluded=0 AND p.charge LIKE 'req-%' AND p.paid>=?) AS rub_week,
            (SELECT COUNT(*) FROM payments p WHERE p.stats_excluded=0 AND p.charge LIKE 'req-%' AND p.paid>=?) AS cnt_week,
            (SELECT COALESCE(SUM(o.stars), 0) FROM payments p JOIN orders o ON p.token=o.token WHERE p.stats_excluded=0 AND p.charge LIKE 'req-%' AND p.paid>=?) AS rub_month,
            (SELECT COUNT(*) FROM payments p WHERE p.stats_excluded=0 AND p.charge LIKE 'req-%' AND p.paid>=?) AS cnt_month,
            (SELECT COALESCE(SUM(o.stars), 0) FROM payments p JOIN orders o ON p.token=o.token WHERE p.stats_excluded=0 AND p.charge LIKE 'req-%') AS rub_all,
            (SELECT COUNT(*) FROM promo_usages) AS promo_used,
            (SELECT COUNT(*) FROM referrals WHERE rewarded_at IS NOT NULL) AS ref_rewarded
            FROM users WHERE users.id<>?''',
            at, at - 86400, at - 86400, at - 7 * 86400, at - 7 * 86400, at - 30 * 86400, at - 30 * 86400, admin)
        by_plan = self.all('''SELECT o.title, COUNT(*) AS sales, COALESCE(SUM(o.stars), 0) AS revenue
            FROM payments p JOIN orders o ON p.token=o.token
            WHERE p.stats_excluded=0 AND p.charge LIKE 'req-%'
            GROUP BY o.title ORDER BY revenue DESC, sales DESC LIMIT 5''')
        return summary, by_plan

    def save_payment_draft(self, uid, plan_id, at):
        with self.connection() as db:
            p = db.execute('SELECT * FROM plans WHERE id=? AND enabled=1', (plan_id,)).fetchone()
            if not p:
                return None
            final_price, _ = self._discounted_price(db, uid, p['stars'], at)
            db.execute('''INSERT INTO payment_drafts(uid,plan_id,title,days,price,created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(uid) DO UPDATE SET
                    plan_id=excluded.plan_id, title=excluded.title,
                    days=excluded.days, price=excluded.price, created_at=excluded.created_at''',
                (uid, p['id'], p['title'], p['days'], final_price, at))
            return db.execute('SELECT * FROM payment_drafts WHERE uid=?', (uid,)).fetchone()

    def get_payment_draft(self, uid):
        return self.one('SELECT * FROM payment_drafts WHERE uid=?', uid)

    def clear_payment_draft(self, uid):
        self.run('DELETE FROM payment_drafts WHERE uid=?', uid)
        self.run('DELETE FROM user_promos WHERE uid=?', uid)

    def submit_access_request(self, uid, plan_id, at):
        with self.connection() as db:
            self._begin_payment(db)
            row = db.execute('''INSERT INTO access_requests(uid,plan_id,title,days,created_at)
                SELECT ?,id,title,days,? FROM plans WHERE id=? AND enabled=1
                AND EXISTS (SELECT 1 FROM users WHERE id=? AND starts>0)
                AND NOT EXISTS (SELECT 1 FROM access_requests WHERE uid=? AND status='denied' AND decided_at>?)
                ON CONFLICT DO NOTHING RETURNING *''', (uid, at, plan_id, uid, uid, at-86400)).fetchone()
            if row:
                plan = db.execute('SELECT stars FROM plans WHERE id=?', (plan_id,)).fetchone()
                base_price = plan['stars'] if plan else 0
                price, _ = self._discounted_price(db, uid, base_price, at)
                db.execute('''INSERT INTO payment_drafts(uid,plan_id,title,days,price,created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(uid) DO UPDATE SET
                        plan_id=excluded.plan_id, title=excluded.title,
                        days=excluded.days, price=excluded.price, created_at=excluded.created_at''',
                    (uid, plan_id, row['title'], row['days'], price, at))
                return 'created', row
            old = db.execute("SELECT * FROM access_requests WHERE uid=? AND status='pending'", (uid,)).fetchone()
            return ('pending', old) if old else ('unavailable', None)

    def attach_payment_screenshot(self, uid, file_id, media_type, admin_mid, caption, at, plan_id=None):
        if not file_id:
            return 'no_screenshot', None
        with self.connection() as db:
            self._begin_payment(db)
            db.execute('''INSERT INTO users(id, first_seen, last_start, starts, news)
                VALUES (?, ?, ?, 1, 1) ON CONFLICT(id) DO NOTHING''', (uid, at, at))
            open_req = db.execute("SELECT * FROM access_requests WHERE uid=? AND status='pending'", (uid,)).fetchone()
            draft = db.execute('SELECT * FROM payment_drafts WHERE uid=?', (uid,)).fetchone()
            if not open_req:
                target_plan_id = plan_id or (draft['plan_id'] if draft else None)
                if not target_plan_id:
                    return 'no_draft', None
                open_req = db.execute('''INSERT INTO access_requests(uid,plan_id,title,days,created_at)
                    SELECT ?,id,title,days,? FROM plans WHERE id=? AND enabled=1
                    AND NOT EXISTS (SELECT 1 FROM access_requests WHERE uid=? AND status='denied' AND decided_at>?)
                    ON CONFLICT DO NOTHING RETURNING *''', (uid, at, target_plan_id, uid, at-86400)).fetchone()
                if not open_req:
                    return 'unavailable', None
                state = 'created'
            else:
                state = 'attached'
            plan = db.execute('SELECT stars FROM plans WHERE id=?', (open_req['plan_id'],)).fetchone()
            base_price = plan['stars'] if plan else 0
            disc_price, promo = self._discounted_price(db, uid, base_price, at)
            price = draft['price'] if draft else disc_price
            db.execute('''INSERT INTO request_screenshots(request_id,uid,price,file_id,media_type,admin_mid,caption,created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(request_id) DO UPDATE SET
                    price=excluded.price, file_id=excluded.file_id, media_type=excluded.media_type,
                    admin_mid=excluded.admin_mid, caption=excluded.caption, created_at=excluded.created_at''',
                (open_req['id'], uid, price, file_id, media_type or 'photo', admin_mid or 0, (caption or '')[:500], at))
            if promo:
                db.execute('''INSERT INTO request_promos(request_id, code) VALUES (?, ?)
                    ON CONFLICT(request_id) DO UPDATE SET code=excluded.code''', (open_req['id'], promo['code']))
            token = f'req_{open_req["id"]}'
            db.execute('''INSERT INTO orders(token,uid,title,days,stars,created)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(token) DO UPDATE SET stars=excluded.stars''',
                (token, uid, open_req['title'], open_req['days'], price, at))
            db.execute('''INSERT INTO order_plans(token,plan_id)
                VALUES (?, ?) ON CONFLICT(token) DO NOTHING''', (token, open_req['plan_id']))
            if admin_mid:
                db.execute('''INSERT INTO reviews(token,uid,admin_mid,created,closed)
                    VALUES (?, ?, ?, ?, 0)
                    ON CONFLICT(token) DO UPDATE SET admin_mid=excluded.admin_mid, created=excluded.created, closed=0''',
                    (token, uid, admin_mid, at))
            db.execute('DELETE FROM payment_drafts WHERE uid=?', (uid,))
            db.execute('DELETE FROM user_promos WHERE uid=?', (uid,))
            return state, open_req

    def reask_request_screenshot(self, ident, admin, reason, at):
        with self.connection() as db:
            self._begin_payment(db)
            r = db.execute("SELECT * FROM access_requests WHERE id=? AND status='pending'", (ident,)).fetchone()
            if not r:
                return None
            shot = db.execute('SELECT price FROM request_screenshots WHERE request_id=?', (ident,)).fetchone()
            plan = db.execute('SELECT stars FROM plans WHERE id=?', (r['plan_id'],)).fetchone()
            price = shot['price'] if shot else (plan['stars'] if plan else 0)
            db.execute("UPDATE request_screenshots SET file_id='' WHERE request_id=?", (ident,))
            db.execute('''INSERT INTO payment_drafts(uid,plan_id,title,days,price,created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(uid) DO UPDATE SET
                    plan_id=excluded.plan_id, title=excluded.title,
                    days=excluded.days, price=excluded.price, created_at=excluded.created_at''',
                (r['uid'], r['plan_id'], r['title'], r['days'], price, at))
            self._audit(db, admin, 'access_reask', r['uid'], {'request': ident, 'reason': reason}, at)
            return r

    def get_request_screenshot(self, request_id):
        return self.one('SELECT * FROM request_screenshots WHERE request_id=?', request_id)

    def decide_access_request(self, ident, admin, approve, at):
        with self.connection() as db:
            self._begin_payment(db)
            status = 'approved' if approve else 'denied'
            r = db.execute('''UPDATE access_requests SET status=?,decided_at=? WHERE id=? AND status='pending'
                RETURNING *''', (status, at, ident)).fetchone()
            if not r:
                return None, None
            token = f'req_{ident}'
            db.execute('UPDATE reviews SET closed=1 WHERE token=?', (token,))
            db.execute('DELETE FROM payment_drafts WHERE uid=?', (r['uid'],))
            db.execute('DELETE FROM user_promos WHERE uid=?', (r['uid'],))
            until = None
            if approve:
                cids = self._plan_cids_in_tx(db, r['plan_id'])
                until = self._grant(db, r['uid'], r['days'], at, channel_ids=cids)
                shot = db.execute('SELECT * FROM request_screenshots WHERE request_id=?', (ident,)).fetchone()
                if shot:
                    price = shot['price']
                    db.execute('''INSERT INTO orders(token,uid,title,days,stars,created)
                        VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(token) DO NOTHING''',
                        (token, r['uid'], r['title'], r['days'], price, r['created_at']))
                    db.execute('''INSERT INTO payments(charge,token,paid)
                        VALUES (?, ?, ?) ON CONFLICT(charge) DO NOTHING''',
                        (f'req-{ident}', token, at))
                rp = db.execute('SELECT code FROM request_promos WHERE request_id=?', (ident,)).fetchone()
                if rp:
                    ins = db.execute('''INSERT INTO promo_usages(code, uid, request_id, used_at)
                        VALUES (?, ?, ?, ?) ON CONFLICT(code, uid, request_id) DO NOTHING''',
                        (rp['code'], r['uid'], ident, at))
                    if ins.rowcount:
                        db.execute('UPDATE promo_codes SET used_count=used_count+1 WHERE code=?', (rp['code'],))
            self._audit(db, admin, 'access_' + status, r['uid'], {'request': ident, 'days': r['days'], 'until': until}, at)
            return r, until

    def save_user_profile(self, user, at):
        uid = getattr(user, 'id', None)
        if not uid:
            return
        uname = (getattr(user, 'username', None) or '').strip().lstrip('@')[:64]
        fname = (getattr(user, 'full_name', None) or '').strip()[:128]
        if not uname and not fname:
            return
        self.run('''INSERT INTO user_profiles(uid, username, full_name, updated)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(uid) DO UPDATE SET
                username=CASE WHEN excluded.username<>'' THEN excluded.username ELSE user_profiles.username END,
                full_name=CASE WHEN excluded.full_name<>'' THEN excluded.full_name ELSE user_profiles.full_name END,
                updated=excluded.updated''', uid, uname, fname, at)

    def search_users(self, query):
        q = (query or '').strip()
        if not q:
            return []
        raw_num = q.lstrip('@')
        if raw_num.isdecimal():
            uid = int(raw_num)
            p = self.one('SELECT uid, username, full_name FROM user_profiles WHERE uid=?', uid)
            if p:
                return [dict(p)]
            u = self.one('SELECT id FROM users WHERE id=?', uid)
            m = self.one('SELECT uid FROM memberships WHERE uid=?', uid)
            if u or m:
                return [{'uid': uid, 'username': '', 'full_name': ''}]
        needle = f'%{q.lstrip("@").lower()}%'
        rows = self.all('''SELECT uid, username, full_name FROM user_profiles
            WHERE LOWER(username) LIKE ? OR LOWER(full_name) LIKE ?
            ORDER BY updated DESC LIMIT 15''', needle, needle)
        seen = {r['uid']: dict(r) for r in rows}
        if len(seen) < 15:
            reqs = self.all('''SELECT uid, '' AS username, '' AS full_name FROM access_requests
                WHERE CAST(uid AS TEXT) LIKE ? ORDER BY id DESC LIMIT 10''', needle)
            for r in reqs:
                seen.setdefault(r['uid'], dict(r))
        return list(seen.values())[:15]

    def user_summary(self, uid):
        u = self.one('SELECT * FROM users WHERE id=?', uid)
        prof = self.one('SELECT * FROM user_profiles WHERE uid=?', uid)
        mem = self.one('SELECT * FROM memberships WHERE uid=?', uid)
        pay = self.one('''SELECT COUNT(*) AS n,
            COALESCE(SUM(CASE WHEN p.charge LIKE 'req-%' THEN o.stars ELSE 0 END), 0) AS rub
            FROM payments p JOIN orders o ON o.token=p.token
            WHERE o.uid=? AND p.stats_excluded=0''', uid)
        return {'user': u, 'profile': prof, 'membership': mem,
                'whitelisted': self.is_whitelisted(uid), 'freeze': self.get_freeze(uid),
                'paid_count': pay['n'] if pay else 0, 'paid_rub': pay['rub'] if pay else 0}

    def revoke_membership(self, uid, actor, at):
        with self.connection() as db:
            fr_del = db.execute('DELETE FROM membership_freezes WHERE uid=?', (uid,))
            db.execute('DELETE FROM member_channel_freezes WHERE uid=?', (uid,))
            ch_del = db.execute('UPDATE member_channels SET until=?, removed=1 WHERE uid=? AND until>?', (at, uid, at))
            cur = db.execute('UPDATE memberships SET until=?, removed=1 WHERE uid=? AND until>?', (at, uid, at))
            changed = bool(cur.rowcount or fr_del.rowcount or ch_del.rowcount)
            if changed and actor is not None:
                self._audit(db, actor, 'revoke', uid, {'revoked_at': at}, at)
        self._auth_epoch += 1
        return changed

    def save_receipt_fingerprint(self, request_id, uid, file_unique_id, sha256_hex, pdf_status, at):
        fuid = (file_unique_id or '').strip()[:128]
        digest = (sha256_hex or '').strip()[:128]
        pstat = (pdf_status or '').strip()[:64]
        with self.connection() as db:
            dup = None
            if digest and fuid:
                dup = db.execute('''SELECT * FROM receipt_fingerprints
                    WHERE request_id<>? AND (sha256=? OR file_unique_id=?)
                    ORDER BY request_id DESC LIMIT 1''', (request_id, digest, fuid)).fetchone()
            elif digest:
                dup = db.execute('''SELECT * FROM receipt_fingerprints
                    WHERE request_id<>? AND sha256=?
                    ORDER BY request_id DESC LIMIT 1''', (request_id, digest)).fetchone()
            elif fuid:
                dup = db.execute('''SELECT * FROM receipt_fingerprints
                    WHERE request_id<>? AND file_unique_id=?
                    ORDER BY request_id DESC LIMIT 1''', (request_id, fuid)).fetchone()
            db.execute('''INSERT INTO receipt_fingerprints(request_id, uid, file_unique_id, sha256, pdf_status, created)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(request_id) DO UPDATE SET
                    file_unique_id=excluded.file_unique_id, sha256=excluded.sha256,
                    pdf_status=excluded.pdf_status, created=excluded.created''',
                (request_id, uid, fuid, digest, pstat, at))
            return dict(dup) if dup else None

    def get_receipt_check(self, request_id):
        fp = self.one('SELECT * FROM receipt_fingerprints WHERE request_id=?', request_id)
        if not fp:
            return None, None
        dup = None
        if fp['sha256'] and fp['file_unique_id']:
            dup = self.one('''SELECT * FROM receipt_fingerprints
                WHERE request_id<>? AND (sha256=? OR file_unique_id=?)
                ORDER BY request_id DESC LIMIT 1''', request_id, fp['sha256'], fp['file_unique_id'])
        elif fp['sha256']:
            dup = self.one('''SELECT * FROM receipt_fingerprints
                WHERE request_id<>? AND sha256=?
                ORDER BY request_id DESC LIMIT 1''', request_id, fp['sha256'])
        elif fp['file_unique_id']:
            dup = self.one('''SELECT * FROM receipt_fingerprints
                WHERE request_id<>? AND file_unique_id=?
                ORDER BY request_id DESC LIMIT 1''', request_id, fp['file_unique_id'])
        return dict(fp), (dict(dup) if dup else None)

    def due_draft_reminders(self, admin, at, delay=1800):
        return self.all('''SELECT d.* FROM payment_drafts d
            WHERE d.uid<>? AND d.created_at<=? AND d.created_at>=?
            AND NOT EXISTS (SELECT 1 FROM access_requests r WHERE r.uid=d.uid AND r.status='pending')
            AND NOT EXISTS (SELECT 1 FROM draft_reminders dr WHERE dr.uid=d.uid AND dr.draft_created=d.created_at)
            ORDER BY d.created_at LIMIT 50''', admin, at - delay, at - 86400)

    def reserve_draft_reminder(self, uid, plan_id, draft_created, at):
        with self.connection() as db:
            cur = db.execute('''INSERT INTO draft_reminders(uid, plan_id, draft_created, reminded_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(uid) DO UPDATE SET
                    plan_id=excluded.plan_id, draft_created=excluded.draft_created, reminded_at=excluded.reminded_at
                WHERE draft_reminders.draft_created<>excluded.draft_created''',
                (uid, plan_id, draft_created, at))
            return bool(cur.rowcount)

    def next_draft_reminder(self, admin, at, delay=1800):
        row = self.one('''SELECT MIN(d.created_at) AS earliest FROM payment_drafts d
            WHERE d.uid<>? AND d.created_at>? AND d.created_at>=?
            AND NOT EXISTS (SELECT 1 FROM access_requests r WHERE r.uid=d.uid AND r.status='pending')
            AND NOT EXISTS (SELECT 1 FROM draft_reminders dr WHERE dr.uid=d.uid AND dr.draft_created=d.created_at)''',
            admin, at - delay, at - 86400)
        return (row['earliest'] + delay) if row and row['earliest'] is not None else None

    def broadcast_recipients(self, segment, admin, at):
        if segment == 'unpaid':
            return self.all('''SELECT u.id FROM users u
                WHERE u.starts>0 AND u.id<>?
                AND NOT EXISTS (SELECT 1 FROM memberships m WHERE m.uid=u.id)
                AND NOT EXISTS (SELECT 1 FROM membership_freezes mf WHERE mf.uid=u.id)''', admin)
        if segment == 'expired':
            return self.all('''SELECT u.id FROM users u
                JOIN memberships m ON m.uid=u.id
                WHERE u.starts>0 AND u.id<>? AND m.until<=?
                AND NOT EXISTS (SELECT 1 FROM membership_freezes mf WHERE mf.uid=u.id)
                AND NOT EXISTS (SELECT 1 FROM whitelist w WHERE w.uid=u.id)''', admin, at)
        if segment == 'active':
            return self.all('''SELECT u.id FROM users u
                JOIN memberships m ON m.uid=u.id
                WHERE u.starts>0 AND u.id<>? AND m.until>?''', admin, at)
        return self.all('SELECT id FROM users WHERE starts>0 AND id<>?', admin)

    def broadcast_counts(self, admin, at):
        return {
            'all': len(self.broadcast_recipients('all', admin, at)),
            'unpaid': len(self.broadcast_recipients('unpaid', admin, at)),
            'expired': len(self.broadcast_recipients('expired', admin, at)),
            'active': len(self.broadcast_recipients('active', admin, at)),
        }

    # --- Showcase / Results & Reviews slider ---
    def add_showcase_slide(self, file_id, media_type, caption, at, *, actor=None):
        with self.connection() as db:
            row = db.execute(
                '''INSERT INTO showcase_slides(file_id, media_type, caption, created_at)
                VALUES (?, ?, ?, ?) RETURNING id''',
                (file_id, media_type or 'photo', (caption or '')[:900], at),
            ).fetchone()
            slide_id = row['id'] if row else None
            if actor is not None and slide_id is not None:
                self._audit(db, actor, 'showcase_add', int(slide_id), {'media_type': media_type or 'photo'}, at)
        with self._cache_lock:
            self._has_showcase = True
        return slide_id

    def list_showcase_slides(self):
        return self.all('SELECT * FROM showcase_slides ORDER BY id ASC')

    def delete_showcase_slide(self, slide_id, *, actor=None):
        with self.connection() as db:
            cur = db.execute('DELETE FROM showcase_slides WHERE id=?', (slide_id,))
            if cur.rowcount and actor is not None:
                self._audit(db, actor, 'showcase_del', int(slide_id), {'id': int(slide_id)}, now())
            deleted = bool(cur.rowcount)
        with self._cache_lock:
            self._has_showcase = None
        return deleted

    # --- Traffic sources / UTM links ---
    def create_traffic_source(self, slug, title, at, *, actor=None):
        clean_slug = re.sub(r'[^a-zA-Z0-9_-]', '', (slug or '').strip().lower())[:32]
        if not clean_slug:
            return None
        clean_title = (title or clean_slug).strip()[:64]
        with self.connection() as db:
            db.execute('''INSERT INTO traffic_sources(slug, title, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(slug) DO UPDATE SET title=excluded.title''',
                (clean_slug, clean_title, at))
            if actor is not None:
                self._audit(db, actor, 'source_save', None, {'slug': clean_slug, 'title': clean_title}, at)
        return clean_slug

    def delete_traffic_source(self, slug, *, actor=None):
        with self.connection() as db:
            cur = db.execute('DELETE FROM traffic_sources WHERE slug=?', (slug,))
            if cur.rowcount and actor is not None:
                self._audit(db, actor, 'source_del', None, {'slug': slug}, now())
            return bool(cur.rowcount)

    def register_user_source(self, uid, slug, at):
        clean_slug = re.sub(r'[^a-zA-Z0-9_-]', '', (slug or '').strip().lower())[:32]
        if not uid or not clean_slug:
            return False
        with self.connection() as db:
            db.execute('''INSERT INTO traffic_sources(slug, title, created_at)
                VALUES (?, ?, ?) ON CONFLICT(slug) DO NOTHING''', (clean_slug, clean_slug, at))
            cur = db.execute('''INSERT INTO user_sources(uid, slug, joined_at)
                VALUES (?, ?, ?) ON CONFLICT(uid) DO NOTHING''', (uid, clean_slug, at))
            return bool(cur.rowcount)

    def traffic_source_stats(self):
        return self.all('''SELECT
            ts.slug,
            ts.title,
            COUNT(us.uid) AS starts,
            COALESCE(SUM(CASE WHEN EXISTS (
                SELECT 1 FROM payment_drafts d WHERE d.uid=us.uid
            ) OR EXISTS (
                SELECT 1 FROM access_requests ar WHERE ar.uid=us.uid
            ) OR EXISTS (
                SELECT 1 FROM orders o2 WHERE o2.uid=us.uid
            ) THEN 1 ELSE 0 END), 0) AS checkouts,
            COALESCE(SUM(CASE WHEN EXISTS (
                SELECT 1 FROM orders o3 JOIN payments p3 ON p3.token=o3.token
                WHERE o3.uid=us.uid AND p3.stats_excluded=0
            ) THEN 1 ELSE 0 END), 0) AS buyers,
            COALESCE((
                SELECT SUM(o4.stars) FROM payments p4
                JOIN orders o4 ON o4.token=p4.token
                JOIN user_sources us4 ON us4.uid=o4.uid
                WHERE us4.slug=ts.slug AND p4.stats_excluded=0 AND p4.charge LIKE 'req-%'
            ), 0) AS revenue
            FROM traffic_sources ts
            LEFT JOIN user_sources us ON us.slug=ts.slug
            GROUP BY ts.slug, ts.title, ts.created_at
            ORDER BY revenue DESC, starts DESC, ts.created_at DESC
            LIMIT 25''')

    # --- 1. One-time Gift Links (?start=gift_<token>) ---
    def create_gift_link(self, days, note='', at=None, *, actor=None):
        ts = now() if at is None else at
        clean_note = (note or '').strip()[:64]
        with self.connection() as db:
            for _ in range(5):
                token = secrets.token_hex(5)
                cur = db.execute(
                    '''INSERT INTO gift_links(token, days, note, created_at)
                    VALUES (?, ?, ?, ?) ON CONFLICT(token) DO NOTHING''',
                    (token, int(days), clean_note, ts),
                )
                if cur.rowcount:
                    if actor is not None:
                        self._audit(db, actor, 'gift_create', None, {'token': token, 'days': int(days), 'note': clean_note}, ts)
                    return token
        raise RuntimeError('Не удалось сгенерировать уникальный ключ')

    def get_gift_link(self, token):
        clean = re.sub(r'[^a-zA-Z0-9_-]', '', (token or '').strip().lower())[:32]
        if not clean:
            return None
        row = self.one('SELECT * FROM gift_links WHERE token=?', clean)
        return dict(row) if row else None

    def list_gift_links(self, limit=15):
        return self.all(
            '''SELECT * FROM gift_links
            ORDER BY CASE WHEN claimed_by IS NULL THEN 0 ELSE 1 END, created_at DESC
            LIMIT ?''',
            limit,
        )

    def delete_gift_link(self, token, *, actor=None):
        clean = re.sub(r'[^a-zA-Z0-9_-]', '', (token or '').strip().lower())[:32]
        if not clean:
            return False
        with self.connection() as db:
            cur = db.execute('DELETE FROM gift_links WHERE token=? AND claimed_by IS NULL', (clean,))
            if cur.rowcount and actor is not None:
                self._audit(db, actor, 'gift_delete', None, {'token': clean}, now())
            return bool(cur.rowcount)

    def redeem_gift_link(self, uid, token, at):
        clean = re.sub(r'[^a-zA-Z0-9_-]', '', (token or '').strip().lower())[:32]
        if not uid or not clean:
            return None
        with self.connection() as db:
            self._begin_payment(db)
            row = db.execute(
                'SELECT * FROM gift_links WHERE token=? AND claimed_by IS NULL',
                (clean,),
            ).fetchone()
            if not row:
                return None
            upd = db.execute(
                'UPDATE gift_links SET claimed_by=?, claimed_at=? WHERE token=? AND claimed_by IS NULL',
                (uid, at, clean),
            )
            if not upd.rowcount:
                return None
            until = self._grant(db, uid, int(row['days']), at)
            return {'token': clean, 'days': int(row['days']), 'until': until, 'note': row['note']}

    # --- 2. Churn Survey & Smart Win-Back Auto-Offer ---
    def due_churn_surveys(self, admin, at, min_elapsed=86400, max_elapsed=7 * 86400):
        return self.all(
            '''SELECT m.uid, m.until FROM memberships m
            WHERE m.uid<>? AND m.removed=1 AND m.until<=? AND m.until>=?
            AND NOT EXISTS (SELECT 1 FROM whitelist w WHERE w.uid=m.uid)
            AND NOT EXISTS (SELECT 1 FROM membership_freezes mf WHERE mf.uid=m.uid)
            AND NOT EXISTS (SELECT 1 FROM renewal_optouts ro WHERE ro.uid=m.uid)
            AND NOT EXISTS (
                SELECT 1 FROM churn_surveys cs WHERE cs.uid=m.uid AND cs.expired_until=m.until
            )
            ORDER BY m.until DESC LIMIT 30''',
            admin, at - min_elapsed, at - max_elapsed,
        )

    def reserve_churn_survey(self, uid, expired_until, at):
        with self.connection() as db:
            cur = db.execute(
                '''INSERT INTO churn_surveys(uid, expired_until, sent_at, reason, winback_pct, winback_expires)
                VALUES (?, ?, ?, '', 0, 0)
                ON CONFLICT(uid) DO UPDATE SET
                    expired_until=excluded.expired_until,
                    sent_at=excluded.sent_at,
                    reason='',
                    answered_at=NULL
                WHERE churn_surveys.expired_until<>excluded.expired_until''',
                (uid, expired_until, at),
            )
            return bool(cur.rowcount)

    def record_churn_answer(self, uid, reason, winback_pct, at):
        if reason not in {'price', 'time', 'format', 'later'}:
            return None
        with self.connection() as db:
            row = db.execute('SELECT * FROM churn_surveys WHERE uid=?', (uid,)).fetchone()
            if not row:
                return None
            already_answered = bool(row['reason'])
            granted_pct = 0
            expires = 0
            if reason == 'price' and 1 <= int(winback_pct) <= 90 and not already_answered:
                active = db.execute('SELECT 1 FROM memberships WHERE uid=? AND until>?', (uid, at)).fetchone()
                if not active:
                    granted_pct = int(winback_pct)
                    expires = at + 86400
            if not already_answered:
                db.execute(
                    '''UPDATE churn_surveys
                    SET reason=?, answered_at=?, winback_pct=?, winback_expires=?
                    WHERE uid=?''',
                    (reason, at, granted_pct, expires, uid),
                )
                if granted_pct > 0:
                    draft = db.execute('SELECT * FROM payment_drafts WHERE uid=?', (uid,)).fetchone()
                    if draft:
                        plan = db.execute('SELECT stars FROM plans WHERE id=?', (draft['plan_id'],)).fetchone()
                        base = plan['stars'] if plan else draft['price']
                        new_price, _ = self._discounted_price(db, uid, base, at)
                        db.execute('UPDATE payment_drafts SET price=? WHERE uid=?', (new_price, uid))
            return {'already': already_answered, 'winback_pct': granted_pct, 'winback_expires': expires}

    def churn_stats(self):
        rows = self.all(
            '''SELECT reason, COUNT(*) AS cnt FROM churn_surveys
            WHERE reason<>'' GROUP BY reason'''
        )
        counts = {r['reason']: r['cnt'] for r in rows}
        total_sent = self.one('SELECT COUNT(*) AS n FROM churn_surveys')['n']
        return {
            'sent': total_sent,
            'price': counts.get('price', 0),
            'time': counts.get('time', 0),
            'format': counts.get('format', 0),
            'later': counts.get('later', 0),
        }

    # --- 3. Whitelist (Kick Immunity) & Anti-Stowaway ---
    def is_whitelisted(self, uid):
        if not uid:
            return False
        return bool(self.one('SELECT 1 FROM whitelist WHERE uid=?', uid))

    def add_whitelist(self, uid, note='', at=None, *, actor=None):
        ts = now() if at is None else at
        clean_note = (note or '').strip()[:64]
        with self.connection() as db:
            db.execute(
                '''INSERT INTO whitelist(uid, note, added_at) VALUES (?, ?, ?)
                ON CONFLICT(uid) DO UPDATE SET note=excluded.note''',
                (int(uid), clean_note, ts),
            )
            if actor is not None:
                self._audit(db, actor, 'wl_add', int(uid), {'note': clean_note}, ts)
        self._auth_epoch += 1
        return True

    def remove_whitelist(self, uid, *, actor=None):
        with self.connection() as db:
            cur = db.execute('DELETE FROM whitelist WHERE uid=?', (int(uid),))
            if cur.rowcount and actor is not None:
                self._audit(db, actor, 'wl_del', int(uid), {}, now())
            changed = bool(cur.rowcount)
        self._auth_epoch += 1
        return changed

    def toggle_whitelist(self, uid, *, actor=None):
        if self.is_whitelisted(uid):
            self.remove_whitelist(uid, actor=actor)
            return False
        self.add_whitelist(uid, actor=actor)
        return True

    def list_whitelist(self):
        return self.all(
            '''SELECT w.uid, w.note, w.added_at,
                COALESCE(p.username, '') AS username,
                COALESCE(p.full_name, '') AS full_name
            FROM whitelist w
            LEFT JOIN user_profiles p ON p.uid=w.uid
            ORDER BY w.added_at DESC LIMIT 50'''
        )

    def reserve_stowaway_alert(self, uid, at, cooldown=86400):
        with self.connection() as db:
            cur = db.execute(
                '''INSERT INTO stowaway_alerts(uid, alerted_at) VALUES (?, ?)
                ON CONFLICT(uid) DO UPDATE SET alerted_at=excluded.alerted_at
                WHERE stowaway_alerts.alerted_at <= ?''',
                (int(uid), at, at - cooldown),
            )
            return bool(cur.rowcount)

    # --- 4. Honest Subscription Freeze («Каникулы» with Temporary Chat Exit) ---
    def get_freeze(self, uid):
        row = self.one('SELECT * FROM membership_freezes WHERE uid=?', uid)
        return dict(row) if row else None

    def can_freeze_membership(self, uid, at):
        if self.get_freeze(uid):
            return 'already_frozen', None
        if self.is_whitelisted(uid):
            return 'whitelisted', None
        raw = self.get('freeze_max_days', '0')
        max_days = int(raw) if raw and raw.isdecimal() else 0
        if max_days <= 0:
            return 'disabled', None
        row = self.one('SELECT until FROM memberships WHERE uid=? AND until>?', uid, at)
        if not row:
            return 'no_active', None
        if row['until'] >= 4000000000:
            return 'forever', None
        if row['until'] - at < 86400:
            return 'too_short', None
        if self.one('SELECT 1 FROM freeze_history WHERE uid=? AND cycle_until=?', uid, row['until']):
            return 'already_used', None
        return 'ok', {'until': row['until'], 'remaining_sec': row['until'] - at, 'max_days': max_days}

    def freeze_membership(self, uid, max_days, at):
        with self.connection() as db:
            self._begin_payment(db)
            if db.execute('SELECT 1 FROM membership_freezes WHERE uid=?', (uid,)).fetchone():
                return None
            if db.execute('SELECT 1 FROM whitelist WHERE uid=?', (uid,)).fetchone():
                return None
            row = db.execute('SELECT until FROM memberships WHERE uid=? AND until>?', (uid, at)).fetchone()
            if not row or row['until'] >= 4000000000 or row['until'] - at < 86400:
                return None
            if db.execute('SELECT 1 FROM freeze_history WHERE uid=? AND cycle_until=?', (uid, row['until'])).fetchone():
                return None
            rem = int(row['until'] - at)
            max_until = at + int(max_days) * 86400
            db.execute(
                '''INSERT INTO membership_freezes(uid, remaining_sec, frozen_at, max_until, cycle_until)
                VALUES (?, ?, ?, ?, ?)''',
                (uid, rem, at, max_until, row['until']),
            )
            db.execute(
                '''INSERT INTO freeze_history(uid, cycle_until, used_at) VALUES (?, ?, ?)
                ON CONFLICT(uid, cycle_until) DO NOTHING''',
                (uid, row['until'], at),
            )
            ch_rows = db.execute('SELECT chat_id, until FROM member_channels WHERE uid=? AND until>?', (uid, at)).fetchall()
            db.execute('DELETE FROM member_channel_freezes WHERE uid=?', (uid,))
            for cr in ch_rows:
                db.execute(
                    '''INSERT INTO member_channel_freezes(uid, chat_id, remaining_sec) VALUES (?, ?, ?)
                    ON CONFLICT(uid, chat_id) DO UPDATE SET remaining_sec=excluded.remaining_sec''',
                    (uid, int(cr['chat_id']), max(1, int(cr['until'] - at))),
                )
            db.execute('UPDATE member_channels SET until=?, removed=1 WHERE uid=? AND until>?', (at, uid, at))
            db.execute('UPDATE memberships SET until=?, removed=1 WHERE uid=?', (at, uid))
        self._auth_epoch += 1
        return {'remaining_sec': rem, 'frozen_at': at, 'max_until': max_until}

    def unfreeze_membership(self, uid, at, *, auto=False):
        with self.connection() as db:
            self._begin_payment(db)
            fr = db.execute('SELECT * FROM membership_freezes WHERE uid=?', (uid,)).fetchone()
            if not fr:
                return None
            base_time = min(at, int(fr['max_until'])) if auto else at
            new_until = base_time + int(fr['remaining_sec'])
            db.execute('DELETE FROM membership_freezes WHERE uid=?', (uid,))
            ch_frs = db.execute('SELECT chat_id, remaining_sec FROM member_channel_freezes WHERE uid=?', (uid,)).fetchall()
            db.execute('DELETE FROM member_channel_freezes WHERE uid=?', (uid,))
            for cfr in ch_frs:
                ch_until = base_time + max(1, int(cfr['remaining_sec']))
                db.execute(
                    '''INSERT INTO member_channels(uid, chat_id, until, removed) VALUES (?, ?, ?, 0)
                    ON CONFLICT(uid, chat_id) DO UPDATE SET until=excluded.until, removed=0''',
                    (uid, int(cfr['chat_id']), ch_until),
                )
            db.execute(
                '''INSERT INTO memberships(uid, until, removed) VALUES (?, ?, 0)
                ON CONFLICT(uid) DO UPDATE SET until=excluded.until, removed=0''',
                (uid, new_until),
            )
            db.execute(
                '''INSERT INTO freeze_history(uid, cycle_until, used_at) VALUES (?, ?, ?)
                ON CONFLICT(uid, cycle_until) DO NOTHING''',
                (uid, new_until, at),
            )
            res = {'until': new_until, 'remaining_sec': int(fr['remaining_sec'])}
        self._auth_epoch += 1
        return res

    def due_auto_unfreezes(self, at):
        return self.all('SELECT * FROM membership_freezes WHERE max_until<=? ORDER BY max_until LIMIT 50', at)

    # --- 5. Morning Cashbox Digest Stats ---
    def daily_digest_stats(self, at, admin):
        day_ago = at - 86400
        s = self.one(
            '''SELECT
                (SELECT COALESCE(SUM(o.stars), 0) FROM payments p JOIN orders o ON p.token=o.token
                    WHERE p.stats_excluded=0 AND p.charge LIKE 'req-%' AND p.paid>=?) AS rub_24h,
                (SELECT COUNT(*) FROM payments p WHERE p.stats_excluded=0 AND p.charge LIKE 'req-%' AND p.paid>=?) AS cnt_24h,
                (SELECT COUNT(*) FROM access_requests WHERE status='pending') AS pending,
                (SELECT COUNT(*) FROM users WHERE id<>? AND first_seen>=?) AS new_users_24h,
                (SELECT COUNT(*) FROM memberships WHERE until>?) AS active_total,
                (SELECT COUNT(*) FROM membership_freezes) AS frozen_total,
                (SELECT COUNT(*) FROM memberships WHERE uid<>? AND until>? AND until<=?) AS expiring_24h''',
            day_ago, day_ago, admin, day_ago, at, admin, at, at + 86400,
        )
        utm_rows = self.all(
            '''SELECT slug, COUNT(*) AS cnt FROM user_sources
            WHERE joined_at>=? GROUP BY slug ORDER BY cnt DESC LIMIT 4''',
            day_ago,
        )
        return dict(s), [dict(r) for r in utm_rows]

    # --- Full Database Backup & Restore ---
    BACKUP_SPECS = (
        ('settings', ('key',), ('key', 'value')),
        ('users', ('id',), ('id', 'first_seen', 'last_start', 'starts', 'news')),
        ('user_profiles', ('uid',), ('uid', 'username', 'full_name', 'updated')),
        ('plans', ('id',), ('id', 'title', 'days', 'stars', 'enabled')),
        ('plan_details', ('plan_id',), ('plan_id', 'description')),
        ('plan_extras', ('plan_id',), ('plan_id', 'old_price')),
        ('memberships', ('uid',), ('uid', 'until', 'removed')),
        ('trial_claims', ('uid',), ('uid', 'claimed')),
        ('renewal_optouts', ('uid',), ('uid',)),
        ('orders', ('token',), ('token', 'uid', 'title', 'days', 'stars', 'created')),
        ('order_plans', ('token',), ('token', 'plan_id')),
        ('payments', ('charge',), ('charge', 'token', 'paid', 'stats_excluded')),
        ('access_requests', ('id',), ('id', 'uid', 'plan_id', 'title', 'days', 'status', 'created_at', 'decided_at')),
        ('request_screenshots', ('request_id',), ('request_id', 'uid', 'price', 'file_id', 'media_type', 'admin_mid', 'caption', 'created_at')),
        ('promo_codes', ('code',), ('code', 'discount_pct', 'max_uses', 'used_count', 'enabled', 'created_at')),
        ('promo_usages', ('code', 'uid', 'request_id'), ('code', 'uid', 'request_id', 'used_at')),
        ('request_promos', ('request_id',), ('request_id', 'code')),
        ('receipt_fingerprints', ('request_id',), ('request_id', 'uid', 'file_unique_id', 'sha256', 'pdf_status', 'created')),
        ('referrals', ('uid',), ('uid', 'inviter_id', 'rewarded_days', 'created_at', 'rewarded_at')),
        ('showcase_slides', ('id',), ('id', 'file_id', 'media_type', 'caption', 'created_at')),
        ('traffic_sources', ('slug',), ('slug', 'title', 'created_at')),
        ('user_sources', ('uid',), ('uid', 'slug', 'joined_at')),
        ('gift_links', ('token',), ('token', 'days', 'note', 'created_at', 'claimed_by', 'claimed_at')),
        ('churn_surveys', ('uid',), ('uid', 'expired_until', 'sent_at', 'reason', 'answered_at', 'winback_pct', 'winback_expires')),
        ('whitelist', ('uid',), ('uid', 'note', 'added_at')),
        ('membership_freezes', ('uid',), ('uid', 'remaining_sec', 'frozen_at', 'max_until', 'cycle_until')),
        ('freeze_history', ('uid', 'cycle_until'), ('uid', 'cycle_until', 'used_at')),
        ('terminal_tokens', ('uid',), ('uid', 'secret', 'created_at')),
        ('terminal_prefs', ('uid',), ('uid', 'watchlist', 'indicators', 'last_symbol', 'last_tf', 'updated_at')),
        ('terminal_drawings', ('uid', 'symbol', 'timeframe'), ('uid', 'symbol', 'timeframe', 'data', 'updated_at')),
        ('terminal_setups', ('id',), ('id', 'symbol', 'timeframe', 'title', 'note', 'drawings', 'indicators', 'publish_mode', 'status', 'trigger_price', 'trigger_side', 'ref_price', 'author_id', 'created_at', 'updated_at')),
        ('club_channels', ('chat_id',), ('chat_id', 'title', 'enabled', 'is_primary', 'added_at')),
        ('plan_channel_cfg', ('plan_id',), ('plan_id', 'customized')),
        ('plan_channels', ('plan_id', 'chat_id'), ('plan_id', 'chat_id')),
        ('member_channels', ('uid', 'chat_id'), ('uid', 'chat_id', 'until', 'removed')),
        ('member_channel_freezes', ('uid', 'chat_id'), ('uid', 'chat_id', 'remaining_sec')),
        ('terminal_alerts', ('id',), ('id', 'uid', 'symbol', 'timeframe', 'condition', 'target_price', 'zone_bot', 'zone_top', 'ref_price', 'note', 'active', 'triggered_at', 'created_at')),
        ('terminal_trades', ('id',), (
            'id', 'setup_id', 'author_id', 'symbol', 'timeframe', 'direction', 'deposit_rub',
            'entry_price', 'tp1_price', 'tp2_price', 'tp_price', 'sl_price',
            'tp1_hit', 'tp2_hit', 'be_moved', 'trail_pct', 'peak_price', 'leverage',
            'rem_share', 'realized_part_rub', 'fee_bps', 'carry_pct_day',
            'status', 'opened_at', 'closed_at', 'close_price', 'pnl_rub', 'pnl_pct',
            'title', 'note', 'setup_tag', 'loss_reason', 'notify_club', 'is_demo', 'created_at', 'updated_at',
        )),
        ('terminal_devices', ('uid', 'device_id'), ('uid', 'device_id', 'label', 'created_at', 'last_seen', 'last_login_at')),
        ('terminal_demo_accounts', ('uid',), ('uid', 'starting_balance_rub', 'default_order_rub', 'updated_at')),
        ('terminal_trials', ('uid',), ('uid', 'started_at', 'until')),
        ('terminal_cbr_rules', ('id',), (
            'id', 'uid', 'is_demo', 'condition_type', 'target_value', 'ref_rate', 'direction',
            'symbols_json', 'timeframe', 'deposit_rub', 'leverage', 'tp1_pct', 'tp_pct', 'sl_pct',
            'notify_club', 'base_release_id', 'active', 'triggered_at', 'triggered_rate', 'created_at',
        )),
    )

    BACKUP_COL_DEFAULTS = {
        ('payments', 'stats_excluded'): 0,
        ('terminal_devices', 'last_login_at'): 0,
        ('terminal_setups', 'status'): 'active',
        ('terminal_trades', 'tp1_price'): 0.0,
        ('terminal_trades', 'tp2_price'): 0.0,
        ('terminal_trades', 'tp1_hit'): 0,
        ('terminal_trades', 'tp2_hit'): 0,
        ('terminal_trades', 'be_moved'): 0,
        ('terminal_trades', 'trail_pct'): 0.0,
        ('terminal_trades', 'peak_price'): 0.0,
        ('terminal_trades', 'leverage'): 1.0,
        ('terminal_trades', 'rem_share'): 1.0,
        ('terminal_trades', 'realized_part_rub'): 0.0,
        ('terminal_trades', 'fee_bps'): DEFAULT_BROKER_FEE_BPS,
        ('terminal_trades', 'carry_pct_day'): DEFAULT_SHORT_CARRY_DAY,
        ('terminal_trades', 'setup_tag'): '',
        ('terminal_trades', 'loss_reason'): '',
        ('terminal_trades', 'is_demo'): 0,
    }
    EPHEMERAL_SETTINGS = frozenset({
        'owner_prompt', 'extend_confirmation', 'broadcast_confirmation',
        'broadcast_seg_confirmation', 'giveaway_confirmation',
    })

    def export_full_backup(self):
        tables = {}
        with self.connection() as db:
            for tbl, pks, cols in self.BACKUP_SPECS:
                col_list = ', '.join(cols)
                order_by = ', '.join(pks)
                rows = db.execute(f'SELECT {col_list} FROM {tbl} ORDER BY {order_by}').fetchall()
                items = [dict(r) for r in rows]
                if tbl == 'settings':
                    items = [r for r in items if r['key'] not in self.EPHEMERAL_SETTINGS]
                tables[tbl] = items
        return {'format': 'invest-bot-backup', 'version': 2, 'exported_at': now(), 'tables': tables}

    @staticmethod
    def _sync_sequences(_db):
        pass

    def import_full_backup(self, payload, actor=None):
        if not isinstance(payload, dict) or not isinstance(payload.get('tables'), dict):
            raise ValueError('Неверный формат файла резервной копии.')
        fmt = payload.get('format')
        if fmt is not None and fmt != 'invest-bot-backup':
            raise ValueError('Этот JSON-файл не является резервной копией бота.')
        version = payload.get('version')
        if version is not None and (
            isinstance(version, bool) or not isinstance(version, int) or version not in (1, 2)
        ):
            raise ValueError('Версия резервной копии не поддерживается.')

        tables = payload['tables']
        specs = {table: (primary_keys, columns) for table, primary_keys, columns in self.BACKUP_SPECS}
        retired_tables = {'terminal_demo_share', 'terminal_demo_share_audit'}
        required_tables = {'settings', 'users', 'plans', 'memberships'}
        # Version 2 is the current full-export format; require every table so a truncated
        # or hand-built payload cannot silently erase payments, tokens, or terminal data.
        expected_tables = set(specs) if version == 2 or (version is None and fmt == 'invest-bot-backup') else required_tables
        missing_tables = expected_tables - tables.keys()
        if missing_tables:
            raise ValueError(
                'В файле резервной копии отсутствуют обязательные таблицы: '
                + ', '.join(sorted(missing_tables))
            )
        unknown_tables = set(tables) - specs.keys() - retired_tables
        if unknown_tables:
            raise ValueError('В файле есть неизвестные таблицы: ' + ', '.join(sorted(map(str, unknown_tables))))
        for table, rows in tables.items():
            if not isinstance(rows, list):
                raise ValueError(f'Таблица «{table}» в резервной копии должна быть списком.')
            if table in retired_tables:
                continue
            primary_keys, _columns = specs[table]
            for index, row in enumerate(rows):
                if not isinstance(row, dict):
                    raise ValueError(f'Некорректная запись {index + 1} в таблице «{table}».')
                if any(key not in row or row[key] is None for key in primary_keys):
                    raise ValueError(f'В записи {index + 1} таблицы «{table}» отсутствует ключевой идентификатор.')

        counts = {}
        total_rows = 0
        with self.connection() as db:
            for transient_tbl in (
                'payment_drafts', 'reviews', 'user_promos',
                'user_states', 'draft_reminders', 'stowaway_alerts',
                'renewal_stage_notices', 'renewal_notices',
            ):
                db.execute(f'DELETE FROM {transient_tbl}')
            for tbl, _, _ in reversed(self.BACKUP_SPECS):
                db.execute(f'DELETE FROM {tbl}')
            db.execute("INSERT INTO settings VALUES ('initialized', '1') ON CONFLICT(key) DO NOTHING")
            db.execute("INSERT INTO settings VALUES ('sales_paused', '1') ON CONFLICT(key) DO NOTHING")
            for tbl, pks, cols in self.BACKUP_SPECS:
                rows = tables.get(tbl) or []
                if not isinstance(rows, list):
                    continue
                placeholders = ', '.join('?' for _ in cols)
                col_names = ', '.join(cols)
                pk_names = ', '.join(pks)
                non_pks = [c for c in cols if c not in pks]
                if non_pks:
                    updates = ', '.join(f'{c}=excluded.{c}' for c in non_pks)
                    conflict = f'ON CONFLICT({pk_names}) DO UPDATE SET {updates}'
                else:
                    conflict = f'ON CONFLICT({pk_names}) DO NOTHING'
                sql = f'INSERT INTO {tbl}({col_names}) VALUES ({placeholders}) {conflict}'
                tbl_count = 0
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    if tbl == 'settings' and row.get('key') in self.EPHEMERAL_SETTINGS:
                        continue
                    vals = tuple(
                        row[c] if (c in row and row[c] is not None) else self.BACKUP_COL_DEFAULTS.get((tbl, c), row.get(c))
                        for c in cols
                    )
                    db.execute(sql, vals)
                    tbl_count += 1
                    total_rows += 1
                counts[tbl] = tbl_count
            db.execute('UPDATE users SET news=1 WHERE news=0')
            self._sync_sequences(db)
            if actor is not None:
                self._audit(db, actor, 'backup_restore', None, {'rows': total_rows}, now())
        self.invalidate_caches()
        counts['total'] = total_rows
        return counts

    # --- Private Club Charting Terminal (MOEX + Crypto, Drawings, Author Setups & 3-Device Key Lock) ---
    MAX_TERMINAL_DEVICES = 3

    def get_or_create_terminal_token(self, uid, at=None, *, rotate=False):
        ts = now() if at is None else at
        uid_int = int(uid)
        with self.connection() as db:
            if not rotate:
                existing = db.execute('SELECT secret FROM terminal_tokens WHERE uid=?', (uid_int,)).fetchone()
                if existing and existing['secret']:
                    return f'{uid_int}.{existing["secret"]}'
            sec = secrets.token_urlsafe(24)
            db.execute(
                '''INSERT INTO terminal_tokens(uid, secret, created_at) VALUES (?, ?, ?)
                ON CONFLICT(uid) DO UPDATE SET secret=excluded.secret, created_at=excluded.created_at''',
                (uid_int, sec, ts),
            )
            if rotate:
                db.execute('DELETE FROM terminal_devices WHERE uid=?', (uid_int,))
        self._auth_epoch += 1
        return f'{uid_int}.{sec}'

    def count_terminal_devices(self, uid) -> int:
        row = self.one('SELECT COUNT(*) AS cnt FROM terminal_devices WHERE uid=?', int(uid))
        return int(row['cnt'] or 0) if row else 0

    def list_terminal_devices(self, uid) -> list[dict]:
        rows = self.all(
            'SELECT device_id, label, created_at, last_seen, last_login_at FROM terminal_devices WHERE uid=? ORDER BY last_seen DESC',
            int(uid),
        )
        return [dict(r) for r in rows]

    def clear_terminal_devices(self, uid) -> int:
        cnt, _ = self.run('DELETE FROM terminal_devices WHERE uid=?', int(uid))
        self._auth_epoch += 1
        return int(cnt or 0)

    def bind_terminal_device(
        self, uid, device_id: str, label: str = '',
        max_devices: int = MAX_TERMINAL_DEVICES, at=None, *, login: bool = False,
    ) -> tuple[bool, int]:
        """Bind/touch a device and optionally record an explicit successful key login (never the key itself)."""
        ts = now() if at is None else int(at)
        uid_int = int(uid)
        clean_dev = re.sub(r'[^A-Za-z0-9._-]', '', str(device_id or ''))[:64]
        if len(clean_dev) < 8:
            return False, self.count_terminal_devices(uid_int)
        clean_lbl = str(label or '').strip()[:80]
        login_ts = ts if login else 0
        with self.connection() as db:
            existing = db.execute(
                'SELECT 1 FROM terminal_devices WHERE uid=? AND device_id=?',
                (uid_int, clean_dev),
            ).fetchone()
            if existing:
                db.execute(
                    '''UPDATE terminal_devices SET last_seen=?,
                        last_login_at=CASE WHEN ?=1 THEN ? ELSE last_login_at END,
                        label=CASE WHEN ?!='' THEN ? ELSE label END
                    WHERE uid=? AND device_id=?''',
                    (ts, int(bool(login)), login_ts, clean_lbl, clean_lbl, uid_int, clean_dev),
                )
                cnt_row = db.execute('SELECT COUNT(*) AS cnt FROM terminal_devices WHERE uid=?', (uid_int,)).fetchone()
                return True, int(cnt_row['cnt'] or 1)
            cnt_row = db.execute('SELECT COUNT(*) AS cnt FROM terminal_devices WHERE uid=?', (uid_int,)).fetchone()
            cur_cnt = int(cnt_row['cnt'] or 0)
            if cur_cnt >= int(max_devices):
                return False, cur_cnt
            db.execute(
                '''INSERT INTO terminal_devices(uid, device_id, label, created_at, last_seen, last_login_at)
                VALUES (?, ?, ?, ?, ?, ?)''',
                (uid_int, clean_dev, clean_lbl, ts, ts, login_ts),
            )
            return True, cur_cnt + 1

    def list_terminal_subscriber_overview(
        self, query: str = '', limit: int = 200, at=None, exclude_uid: int = 0,
    ) -> list[dict]:
        """Privacy-minimized admin overview; never returns terminal-token secrets or device identifiers."""
        ts = now() if at is None else int(at)
        q = str(query or '').strip().lower()[:100]
        like_q = f'%{q}%'
        lim = max(1, min(500, int(limit or 200)))
        rows = self.all(
            '''WITH population(uid) AS (
                SELECT uid FROM memberships
                UNION SELECT uid FROM terminal_tokens
                UNION SELECT uid FROM terminal_devices
                UNION SELECT uid FROM terminal_trials
                UNION SELECT uid FROM whitelist
            )
            SELECT
                p.uid AS uid,
                COALESCE(up.username, '') AS username,
                COALESCE(up.full_name, '') AS full_name,
                COALESCE(u.first_seen, 0) AS first_seen,
                COALESCE(u.last_start, 0) AS last_start,
                COALESCE(u.starts, 0) AS starts,
                COALESCE(m.until, 0) AS membership_until,
                COALESCE(m.removed, 0) AS membership_removed,
                COALESCE(tr.until, 0) AS trial_until,
                CASE WHEN m.until>? AND COALESCE(m.removed, 0)=0 THEN 1 ELSE 0 END AS subscription_active,
                CASE WHEN tr.until>? THEN 1 ELSE 0 END AS trial_active,
                CASE WHEN w.uid IS NOT NULL THEN 1 ELSE 0 END AS whitelisted,
                CASE WHEN mf.uid IS NOT NULL THEN 1 ELSE 0 END AS is_frozen,
                CASE WHEN tok.uid IS NOT NULL THEN 1 ELSE 0 END AS key_count,
                COALESCE(tok.created_at, 0) AS key_created_at,
                (SELECT COUNT(*) FROM terminal_devices d WHERE d.uid=p.uid) AS device_count,
                (SELECT COUNT(*) FROM terminal_devices d WHERE d.uid=p.uid AND d.last_seen>=?) AS online_device_count,
                COALESCE((SELECT MAX(d.last_seen) FROM terminal_devices d WHERE d.uid=p.uid), 0) AS last_seen,
                COALESCE((SELECT MAX(d.last_login_at) FROM terminal_devices d WHERE d.uid=p.uid), 0) AS last_key_login_at
            FROM population p
            LEFT JOIN users u ON u.id=p.uid
            LEFT JOIN user_profiles up ON up.uid=p.uid
            LEFT JOIN memberships m ON m.uid=p.uid
            LEFT JOIN terminal_trials tr ON tr.uid=p.uid
            LEFT JOIN whitelist w ON w.uid=p.uid
            LEFT JOIN membership_freezes mf ON mf.uid=p.uid
            LEFT JOIN terminal_tokens tok ON tok.uid=p.uid
            WHERE p.uid<>?
              AND (?='' OR CAST(p.uid AS TEXT) LIKE ?
                   OR LOWER(COALESCE(up.username, '')) LIKE ?
                   OR LOWER(COALESCE(up.full_name, '')) LIKE ?)
            ORDER BY last_seen DESC, p.uid DESC
            LIMIT ?''',
            ts, ts, ts - 120, int(exclude_uid or 0), q, like_q, like_q, like_q, lim,
        )
        return [dict(r) for r in rows]

    def verify_terminal_token(self, raw_token):
        if not raw_token or not isinstance(raw_token, str) or '.' not in raw_token:
            return None
        uid_part, _, sec_part = raw_token.strip().partition('.')
        if not uid_part.isdecimal() or not (12 <= len(sec_part) <= 96):
            return None
        uid_int = int(uid_part)
        row = self.one('SELECT secret FROM terminal_tokens WHERE uid=?', uid_int)
        if not row or not row['secret']:
            return None
        if not hmac.compare_digest(row['secret'].encode(), sec_part.encode()):
            return None
        return uid_int

    def get_terminal_trial(self, uid: int, ts=None) -> dict | None:
        t_ref = now() if ts is None else int(ts)
        r = self.one('SELECT uid, started_at, until FROM terminal_trials WHERE uid=?', int(uid))
        if not r:
            return None
        d = dict(r)
        sec_left = max(0, int(d['until'] or 0) - t_ref)
        if sec_left <= 0:
            return None
        d['active'] = True
        d['seconds_left'] = sec_left
        return d

    def can_claim_terminal_trial(self, uid: int, admin_id: int = 0, ts=None) -> bool:
        if not uid or (admin_id and int(uid) == int(admin_id)):
            return False
        t_ref = now() if ts is None else int(ts)
        uid_int = int(uid)
        if self.is_whitelisted(uid_int):
            return False
        m_row = self.one('SELECT until FROM memberships WHERE uid=?', uid_int)
        if m_row and int(m_row['until'] or 0) > t_ref:
            return False
        existing = self.one('SELECT uid FROM terminal_trials WHERE uid=?', uid_int)
        return existing is None

    def claim_terminal_trial(self, uid: int, duration_sec: int = TRIAL_DURATION_SEC, at=None) -> tuple[bool, dict]:
        """Grant a one-time 24h trial terminal key (all features open except Author markup/setups)."""
        ts = now() if at is None else int(at)
        uid_int = int(uid)
        dur = max(3600, int(duration_sec or TRIAL_DURATION_SEC))
        with self.connection() as db:
            existing = db.execute('SELECT uid, started_at, until FROM terminal_trials WHERE uid=?', (uid_int,)).fetchone()
            if existing:
                d = dict(existing)
                d['ok'] = False
                d['seconds_left'] = max(0, int(d['until'] or 0) - ts)
                return False, d
            until_ts = ts + dur
            db.execute(
                'INSERT INTO terminal_trials(uid, started_at, until) VALUES (?, ?, ?)',
                (uid_int, ts, until_ts),
            )
        self._auth_epoch += 1
        return True, {'ok': True, 'uid': uid_int, 'started_at': ts, 'until': until_ts, 'seconds_left': dur}

    def activate_terminal_trial(self, uid: int, admin_id: int = 0, ts=None) -> dict:
        if admin_id and int(uid) == int(admin_id):
            return {'ok': False, 'reason': 'admin'}
        created, info = self.claim_terminal_trial(int(uid), duration_sec=TRIAL_DURATION_SEC, at=ts)
        res = dict(info)
        res['ok'] = bool(created or res.get('seconds_left', 0) > 0)
        res['created'] = bool(created)
        return res

    def can_access_terminal(self, uid, admin, at=None):
        if not uid:
            return False, 'unauthorized'
        ts = now() if at is None else at
        uid_int = int(uid)
        if uid_int == int(admin):
            return True, 'admin'
        if self.is_whitelisted(uid_int):
            return True, 'whitelist'
        if self.get_freeze(uid_int):
            return False, 'frozen'
        row = self.one('SELECT until FROM memberships WHERE uid=?', uid_int)
        if row and row['until'] > ts:
            return True, 'member'
        tr_row = self.one('SELECT until FROM terminal_trials WHERE uid=?', uid_int)
        if tr_row and int(tr_row['until'] or 0) > ts:
            return True, 'trial'
        if tr_row and int(tr_row['until'] or 0) <= ts and not row:
            return False, 'trial_expired'
        return False, 'expired' if row else 'no_subscription'

    def get_terminal_prefs(self, uid):
        row = self.one('SELECT * FROM terminal_prefs WHERE uid=?', int(uid))
        default_wl = [
            'MOEX:SBER', 'MOEX:T', 'MOEX:LKOH', 'MOEX:GAZP', 'MOEX:YDEX',
            'INDEX:IMOEX', 'FORTS:IMOEXF',
            'NASDAQ:XAUUSD', 'NASDAQ:XAGUSD', 'NASDAQ:NDX', 'NASDAQ:NVDA',
            'CRYPTO:BTCUSDT', 'CRYPTO:ETHUSDT', 'CRYPTO:SOLUSDT', 'CRYPTO:TONUSDT',
        ]
        default_ind = {
            'vpvr': True, 'srZones': True, 'smcSwingOb': False,
            'mtfEma': True, 'smcFvg': True, 'smcStruct': True, 'smcDash': True,
            'orderbook': False, 'whales': True, 'panicRebound': True,
            'cvd': True, 'cvdSplit': False, 'cvdWhaleLine': False, 'vol': True, 'calEvents': True,
            'ema20': False, 'ema50': False, 'ema200': False,
            'bb': False, 'vwap': False, 'rsi': False, 'macd': False,
            '_hotkeys': True, '_lightTheme': False, '_syncPanes': True, '_compareSym': '',
        }
        if not row:
            return {
                'watchlist': default_wl,
                'indicators': default_ind,
                'last_symbol': 'MOEX:SBER',
                'last_tf': '1H',
            }
        try:
            wl = json.loads(row['watchlist'])
            if not isinstance(wl, list) or not wl:
                wl = default_wl
        except Exception:
            wl = default_wl
        try:
            ind = json.loads(row['indicators'])
            if not isinstance(ind, dict):
                ind = default_ind
            else:
                merged = dict(default_ind)
                merged.update(ind)
                ind = merged
        except Exception:
            ind = default_ind
        return {
            'watchlist': wl[:80],
            'indicators': ind,
            'last_symbol': row['last_symbol'] or 'MOEX:SBER',
            'last_tf': row['last_tf'] or '1H',
        }

    @staticmethod
    def _sanitize_indicators(indicators_dict: dict) -> dict:
        out = {}
        for k, v in (indicators_dict or {}).items():
            ks = str(k)[:24]
            if ks in {'_smcPreset', '_compareSym'} and isinstance(v, str):
                out[ks] = v[:40]
            else:
                out[ks] = bool(v)
        return out

    def save_terminal_prefs(self, uid, watchlist=None, indicators=None, last_symbol=None, last_tf=None, at=None):
        ts = now() if at is None else at
        cur = self.get_terminal_prefs(uid)
        wl = cur['watchlist'] if watchlist is None else [str(s)[:40] for s in watchlist if isinstance(s, str)][:80]
        ind = cur['indicators'] if indicators is None else self._sanitize_indicators(indicators)
        sym = (str(last_symbol)[:40] if last_symbol else cur['last_symbol']) or 'MOEX:SBER'
        tf = (str(last_tf)[:8] if last_tf else cur['last_tf']) or '1H'
        self.run(
            '''INSERT INTO terminal_prefs(uid, watchlist, indicators, last_symbol, last_tf, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(uid) DO UPDATE SET
                watchlist=excluded.watchlist, indicators=excluded.indicators,
                last_symbol=excluded.last_symbol, last_tf=excluded.last_tf, updated_at=excluded.updated_at''',
            int(uid),
            json.dumps(wl, ensure_ascii=False),
            json.dumps(ind, ensure_ascii=False),
            sym,
            tf,
            ts,
        )
        return {'watchlist': wl, 'indicators': ind, 'last_symbol': sym, 'last_tf': tf}

    def get_terminal_drawings(self, uid, symbol, timeframe):
        row = self.one(
            'SELECT data, updated_at FROM terminal_drawings WHERE uid=? AND symbol=? AND timeframe=?',
            int(uid), str(symbol)[:40], str(timeframe)[:8],
        )
        if not row:
            return []
        try:
            items = json.loads(row['data'])
            return items if isinstance(items, list) else []
        except Exception:
            return []

    def save_terminal_drawings(self, uid, symbol, timeframe, drawings_list, at=None):
        ts = now() if at is None else at
        clean_sym = re.sub(r'[^A-Za-z0-9:._-]', '', str(symbol or ''))[:40]
        clean_tf = re.sub(r'[^A-Za-z0-9]', '', str(timeframe or ''))[:8]
        if not clean_sym or not clean_tf:
            return False
        items = drawings_list[:200] if isinstance(drawings_list, list) else []
        raw_json = json.dumps(items, ensure_ascii=False)
        if len(raw_json) > 250_000:
            raise ValueError('Слишком много объектов на одном графике')
        if not items:
            self.run(
                'DELETE FROM terminal_drawings WHERE uid=? AND symbol=? AND timeframe=?',
                int(uid), clean_sym, clean_tf,
            )
            return True
        self.run(
            '''INSERT INTO terminal_drawings(uid, symbol, timeframe, data, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(uid, symbol, timeframe) DO UPDATE SET
                data=excluded.data, updated_at=excluded.updated_at''',
            int(uid), clean_sym, clean_tf, raw_json, ts,
        )
        return True

    def list_terminal_setups(self, symbol=None, limit=40):
        """List live ideas only; archived linked setups remain stored for history but stay out of UI feeds."""
        if symbol:
            rows = self.all(
                "SELECT * FROM terminal_setups WHERE status='active' AND symbol=? ORDER BY updated_at DESC, id DESC LIMIT ?",
                str(symbol)[:40], int(limit),
            )
        else:
            rows = self.all(
                "SELECT * FROM terminal_setups WHERE status='active' ORDER BY updated_at DESC, id DESC LIMIT ?",
                int(limit),
            )
        out = []
        for r in rows:
            item = dict(r)
            try:
                item['drawings'] = json.loads(r['drawings']) if isinstance(r['drawings'], str) else []
            except Exception:
                item['drawings'] = []
            try:
                item['indicators'] = json.loads(r['indicators']) if isinstance(r['indicators'], str) else {}
            except Exception:
                item['indicators'] = {}
            pm = str(item.get('publish_mode') or 'now').strip().lower()
            item['publish_mode'] = 'scheduled' if pm == 'scheduled' else 'now'
            item['trigger_price'] = float(item.get('trigger_price') or 0.0)
            item['ref_price'] = float(item.get('ref_price') or 0.0)
            tside = str(item.get('trigger_side') or '').strip().lower()
            if tside not in {'above', 'below'}:
                if item['trigger_price'] > 0 and item['ref_price'] > 0:
                    tside = 'above' if item['trigger_price'] > item['ref_price'] else ('below' if item['trigger_price'] < item['ref_price'] else '')
                else:
                    tside = ''
            item['trigger_side'] = tside
            out.append(item)
        return out

    def save_terminal_setup(
        self,
        author_id,
        symbol,
        timeframe,
        title,
        note,
        drawings_list,
        indicators_dict=None,
        at=None,
        setup_id=None,
        *,
        publish_mode: str = 'now',
        trigger_price: float = 0.0,
        trigger_side: str = '',
        ref_price: float = 0.0,
    ):
        ts = now() if at is None else at
        clean_sym = re.sub(r'[^A-Za-z0-9:._-]', '', str(symbol or ''))[:40]
        clean_tf = re.sub(r'[^A-Za-z0-9]', '', str(timeframe or ''))[:8] or '1H'
        clean_title = (str(title or '').strip() or f'Разбор {clean_sym} ({clean_tf})')[:100]
        clean_note = str(note or '').strip()[:1000]
        items = drawings_list[:200] if isinstance(drawings_list, list) else []
        ind = self._sanitize_indicators(indicators_dict) if isinstance(indicators_dict, dict) else {}
        raw_draw = json.dumps(items, ensure_ascii=False)
        raw_ind = json.dumps(ind, ensure_ascii=False)
        clean_mode = 'scheduled' if str(publish_mode or '').strip().lower() == 'scheduled' else 'now'
        trig_p = max(0.0, float(trigger_price or 0.0))
        ref_p = max(0.0, float(ref_price or 0.0))
        clean_side = str(trigger_side or '').strip().lower()
        if clean_side not in {'above', 'below'}:
            if trig_p > 0 and ref_p > 0:
                clean_side = 'above' if trig_p > ref_p * 1.0001 else ('below' if trig_p < ref_p * 0.9999 else '')
            else:
                clean_side = ''
        with self.connection() as db:
            if setup_id:
                cur = db.execute(
                    '''UPDATE terminal_setups
                    SET symbol=?, timeframe=?, title=?, note=?, drawings=?, indicators=?,
                        publish_mode=?, status='active', trigger_price=?, trigger_side=?, ref_price=?, updated_at=?
                    WHERE id=? RETURNING id''',
                    (clean_sym, clean_tf, clean_title, clean_note, raw_draw, raw_ind, clean_mode, trig_p, clean_side, ref_p, ts, int(setup_id)),
                ).fetchone()
                if cur:
                    self._audit(db, int(author_id), 'setup_publish', int(cur['id']), {'symbol': clean_sym, 'tf': clean_tf, 'title': clean_title, 'mode': clean_mode}, ts)
                    self._setups_epoch += 1
                    return int(cur['id'])
            existing = db.execute(
                'SELECT id FROM terminal_setups WHERE symbol=? AND timeframe=? ORDER BY id DESC LIMIT 1',
                (clean_sym, clean_tf),
            ).fetchone()
            if existing:
                sid = int(existing['id'])
                db.execute(
                    '''UPDATE terminal_setups
                    SET title=?, note=?, drawings=?, indicators=?,
                        publish_mode=?, status='active', trigger_price=?, trigger_side=?, ref_price=?, author_id=?, updated_at=?
                    WHERE id=?''',
                    (clean_title, clean_note, raw_draw, raw_ind, clean_mode, trig_p, clean_side, ref_p, int(author_id), ts, sid),
                )
            else:
                row = db.execute(
                    '''INSERT INTO terminal_setups(symbol, timeframe, title, note, drawings, indicators, publish_mode, trigger_price, trigger_side, ref_price, author_id, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id''',
                    (clean_sym, clean_tf, clean_title, clean_note, raw_draw, raw_ind, clean_mode, trig_p, clean_side, ref_p, int(author_id), ts, ts),
                ).fetchone()
                sid = int(row['id'])
            self._audit(db, int(author_id), 'setup_publish', sid, {'symbol': clean_sym, 'tf': clean_tf, 'title': clean_title, 'mode': clean_mode}, ts)
        self._setups_epoch += 1
        return sid

    def delete_terminal_setup(self, setup_id, actor=None, at=None):
        ts = now() if at is None else at
        with self.connection() as db:
            cur = db.execute('DELETE FROM terminal_setups WHERE id=?', (int(setup_id),))
            if cur.rowcount and actor is not None:
                self._audit(db, int(actor), 'setup_delete', int(setup_id), {'id': int(setup_id)}, ts)
            deleted = bool(cur.rowcount)
        if deleted:
            self._setups_epoch += 1
        return deleted

    # --- T-Invest API Token Management ---
    def get_tinkoff_token(self) -> str:
        return (self.get('tinkoff_token', '') or '').strip()

    def set_tinkoff_token(self, token: str, *, actor=None, at=None):
        ts = now() if at is None else at
        clean = (token or '').strip()
        with self.connection() as db:
            if clean:
                db.execute(
                    "INSERT INTO settings VALUES ('tinkoff_token', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (clean,),
                )
                masked = (clean[:4] + '…' + clean[-4:]) if len(clean) >= 10 else '***'
            else:
                db.execute("DELETE FROM settings WHERE key='tinkoff_token'")
                masked = 'выключен'
            if actor is not None:
                self._audit(db, int(actor), 'tinvest_token', None, {'token': masked}, ts)
        with self._cache_lock:
            self._settings_cache = None
        return clean

    # --- Multi-Channel Club Access & Per-Tariff Channel Selection ---
    def ensure_primary_channel(self, chat_id: int, title: str = 'Основной закрытый канал', at=None):
        if not chat_id:
            return
        ts = now() if at is None else at
        clean_title = (str(title or '').strip() or 'Основной закрытый канал')[:100]
        with self.connection() as db:
            existing = db.execute('SELECT title FROM club_channels WHERE chat_id=?', (int(chat_id),)).fetchone()
            if not existing:
                db.execute(
                    '''INSERT INTO club_channels(chat_id, title, enabled, is_primary, added_at)
                    VALUES (?, ?, 1, 1, ?) ON CONFLICT(chat_id) DO NOTHING''',
                    (int(chat_id), clean_title, ts),
                )
            elif title and title != 'Основной закрытый канал' and existing['title'] == 'Основной закрытый канал':
                db.execute('UPDATE club_channels SET title=?, is_primary=1 WHERE chat_id=?', (clean_title, int(chat_id)))

    def save_club_channel(self, chat_id: int, title: str, *, is_primary: bool = False, enabled: bool = True, actor=None, at=None):
        ts = now() if at is None else at
        cid = int(chat_id)
        clean_title = (str(title or '').strip() or f'Канал {cid}')[:100]
        with self.connection() as db:
            db.execute(
                '''INSERT INTO club_channels(chat_id, title, enabled, is_primary, added_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    title=excluded.title,
                    enabled=excluded.enabled,
                    is_primary=CASE WHEN club_channels.is_primary=1 THEN 1 ELSE excluded.is_primary END''',
                (cid, clean_title, int(bool(enabled)), int(bool(is_primary)), ts),
            )
            if actor is not None:
                self._audit(db, int(actor), 'channel_save', cid, {'title': clean_title, 'enabled': int(bool(enabled))}, ts)
        return {'chat_id': cid, 'title': clean_title, 'enabled': int(bool(enabled))}

    def toggle_club_channel(self, chat_id: int, enabled: bool, *, actor=None, at=None) -> bool:
        ts = now() if at is None else at
        cid = int(chat_id)
        with self.connection() as db:
            cur = db.execute('UPDATE club_channels SET enabled=? WHERE chat_id=?', (int(bool(enabled)), cid))
            if cur.rowcount and actor is not None:
                self._audit(db, int(actor), 'channel_toggle', cid, {'enabled': int(bool(enabled))}, ts)
            return bool(cur.rowcount)

    def delete_club_channel(self, chat_id: int, *, actor=None, at=None) -> bool:
        ts = now() if at is None else at
        cid = int(chat_id)
        with self.connection() as db:
            row = db.execute('SELECT is_primary, title FROM club_channels WHERE chat_id=?', (cid,)).fetchone()
            if not row or int(row['is_primary']):
                return False
            db.execute('DELETE FROM plan_channels WHERE chat_id=?', (cid,))
            db.execute('DELETE FROM club_channels WHERE chat_id=?', (cid,))
            if actor is not None:
                self._audit(db, int(actor), 'channel_delete', cid, {'title': row['title']}, ts)
            return True

    def list_club_channels(self, *, only_enabled: bool = False, default_channel: int | None = None, default_title: str = 'Основной закрытый канал') -> list[dict]:
        sql = 'SELECT * FROM club_channels'
        if only_enabled:
            sql += ' WHERE enabled=1'
        sql += ' ORDER BY is_primary DESC, added_at ASC, chat_id ASC'
        rows = [dict(r) for r in self.all(sql)]
        if default_channel is not None and not any(int(r['chat_id']) == int(default_channel) for r in self.all('SELECT chat_id FROM club_channels')):
            item = {
                'chat_id': int(default_channel),
                'title': default_title,
                'enabled': 1,
                'is_primary': 1,
                'added_at': 0,
            }
            rows.insert(0, item)
        return rows

    def is_club_channel(self, chat_id: int, default_channel: int | None = None) -> bool:
        cid = int(chat_id)
        if default_channel is not None and cid == int(default_channel):
            return True
        return bool(self.one('SELECT 1 FROM club_channels WHERE chat_id=?', cid))

    def get_plan_channel_ids(self, plan_id: int, default_channel: int | None = None) -> list[int]:
        cfg = self.one('SELECT customized FROM plan_channel_cfg WHERE plan_id=?', int(plan_id))
        if cfg and int(cfg['customized']):
            rows = self.all('SELECT chat_id FROM plan_channels WHERE plan_id=? ORDER BY chat_id', int(plan_id))
            return [int(r['chat_id']) for r in rows]
        chs = self.list_club_channels(only_enabled=True, default_channel=default_channel)
        return [int(c['chat_id']) for c in chs]

    def get_plan_channels(self, plan_id: int, default_channel: int | None = None, default_title: str = 'Основной закрытый канал') -> list[dict]:
        all_map = {int(c['chat_id']): c for c in self.list_club_channels(only_enabled=False, default_channel=default_channel, default_title=default_title)}
        selected_ids = self.get_plan_channel_ids(plan_id, default_channel=default_channel)
        out = []
        for cid in selected_ids:
            if cid in all_map:
                out.append(all_map[cid])
        return out

    def set_plan_channels(self, plan_id: int, chat_ids: list[int], *, actor=None, at=None) -> list[int]:
        ts = now() if at is None else at
        pid = int(plan_id)
        clean_ids = sorted({int(c) for c in chat_ids})
        with self.connection() as db:
            db.execute(
                '''INSERT INTO plan_channel_cfg(plan_id, customized) VALUES (?, 1)
                ON CONFLICT(plan_id) DO UPDATE SET customized=1''',
                (pid,),
            )
            db.execute('DELETE FROM plan_channels WHERE plan_id=?', (pid,))
            for cid in clean_ids:
                db.execute('INSERT INTO plan_channels(plan_id, chat_id) VALUES (?, ?) ON CONFLICT DO NOTHING', (pid, cid))
            if actor is not None:
                self._audit(db, int(actor), 'plan_channels', pid, {'channels': clean_ids}, ts)
        return clean_ids

    def toggle_plan_channel(self, plan_id: int, chat_id: int, default_channel: int | None = None, *, actor=None, at=None) -> list[int]:
        cur_set = set(self.get_plan_channel_ids(plan_id, default_channel=default_channel))
        cid = int(chat_id)
        if cid in cur_set:
            cur_set.remove(cid)
        else:
            cur_set.add(cid)
        return self.set_plan_channels(plan_id, list(cur_set), actor=actor, at=at)

    def user_active_channels(self, uid: int, admin: int = 0, default_channel: int | None = None, default_title: str = 'Основной закрытый канал', at=None) -> list[dict]:
        ts = now() if at is None else at
        uid_int = int(uid)
        all_chs = self.list_club_channels(only_enabled=False, default_channel=default_channel, default_title=default_title)
        by_cid = {int(c['chat_id']): c for c in all_chs}
        if (admin and uid_int == int(admin)) or self.is_whitelisted(uid_int):
            return [c for c in all_chs if int(c['enabled'])]
        if self.get_freeze(uid_int):
            return []
        active_rows = self.all('SELECT chat_id, until FROM member_channels WHERE uid=? AND until>? ORDER BY chat_id', uid_int, ts)
        if active_rows:
            out = []
            for r in active_rows:
                cid = int(r['chat_id'])
                meta = dict(by_cid.get(cid) or {'chat_id': cid, 'title': f'Канал {cid}', 'enabled': 1, 'is_primary': 0})
                meta['until'] = int(r['until'])
                out.append(meta)
            return out
        has_any_mc = bool(self.one('SELECT 1 FROM member_channels WHERE uid=? LIMIT 1', uid_int))
        if has_any_mc:
            return []
        mem = self.one('SELECT until FROM memberships WHERE uid=? AND until>?', uid_int, ts)
        if not mem:
            return []
        # Backward compatibility for memberships created before multi-channel tracking
        enabled_chs = [dict(c, until=int(mem['until'])) for c in all_chs if int(c['enabled'])]
        return enabled_chs

    def can_access_channel(self, uid: int, chat_id: int, admin: int = 0, default_channel: int | None = None, at=None) -> bool:
        cid = int(chat_id)
        allowed = self.user_active_channels(uid, admin=admin, default_channel=default_channel, at=at)
        return any(int(c['chat_id']) == cid for c in allowed)

    # --- Persistent Real-Trade CVD History (Supports Dual-Neon 1 GB Sharding via DATABASE_URL_2) ---
    def _save_cvd_bars_local(self, items, ts_now: int, *, dual_mode: bool = False) -> int:
        saved = 0
        sql = '''INSERT INTO terminal_cvd_bars(symbol, bucket_sec, ts, bv, sv, dh, dl, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(symbol, bucket_sec, ts) DO UPDATE SET
            bv = CASE WHEN (excluded.bv + excluded.sv) >= (terminal_cvd_bars.bv + terminal_cvd_bars.sv) THEN excluded.bv ELSE terminal_cvd_bars.bv END,
            sv = CASE WHEN (excluded.bv + excluded.sv) >= (terminal_cvd_bars.bv + terminal_cvd_bars.sv) THEN excluded.sv ELSE terminal_cvd_bars.sv END,
            dh = CASE WHEN (excluded.bv + excluded.sv) >= (terminal_cvd_bars.bv + terminal_cvd_bars.sv) THEN excluded.dh ELSE terminal_cvd_bars.dh END,
            dl = CASE WHEN (excluded.bv + excluded.sv) >= (terminal_cvd_bars.bv + terminal_cvd_bars.sv) THEN excluded.dl ELSE terminal_cvd_bars.dl END,
            updated_at = excluded.updated_at'''
        with self.connection() as db:
            for row in items[:2500]:
                sym, bsec, bts, bv, sv, dh, dl = row
                if (bv + sv) <= 0:
                    continue
                db.execute(sql, (str(sym)[:40], int(bsec), int(bts), float(bv), float(sv), float(dh), float(dl), ts_now))
                saved += 1
            # Space-safe retention (Ж 4.1): 1H/4H/1D CVD kept forever; 15m kept 365d; 1m/5m (bucket_sec<=300) kept 35d
            if getattr(self, '_last_cvd_prune', 0) + 7200 < ts_now:
                self._last_cvd_prune = ts_now
                fine_days = 60 if dual_mode else 35
                db.execute('DELETE FROM terminal_cvd_bars WHERE bucket_sec <= 300 AND ts < ?', (ts_now - fine_days * 86400,))
                db.execute('DELETE FROM terminal_cvd_bars WHERE bucket_sec = 900 AND ts < ?', (ts_now - 365 * 86400,))
        return saved

    def _cleanup_old_cvd_local(self, cutoff_fine: int, cutoff_15m: int) -> int:
        deleted = 0
        with self.connection() as db:
            c1 = db.execute('DELETE FROM terminal_cvd_bars WHERE bucket_sec <= 300 AND ts < ?', (int(cutoff_fine),))
            c2 = db.execute('DELETE FROM terminal_cvd_bars WHERE bucket_sec = 900 AND ts < ?', (int(cutoff_15m),))
            deleted += max(0, int(c1.rowcount or 0)) + max(0, int(c2.rowcount or 0))
        return deleted

    def cleanup_old_cvd_bars(self, fine_retention_days: int = 35, m15_retention_days: int = 365, at=None) -> int:
        """Daily TTL cleanup (Ж 4.1): prune 1m/5m CVD bars older than 35 days across primary + all Neon shards; keep 1H+ forever."""
        ts_now = now() if at is None else int(at)
        cutoff_fine = ts_now - max(7, int(fine_retention_days)) * 86400
        cutoff_15m = ts_now - max(60, int(m15_retention_days)) * 86400
        total_deleted = self._cleanup_old_cvd_local(cutoff_fine, cutoff_15m)
        for sh in self.market_shards():
            try:
                total_deleted += sh._cleanup_old_cvd_local(cutoff_fine, cutoff_15m)
            except Exception:
                pass
        return total_deleted

    def save_cvd_bars_batch(self, items, at=None) -> int:
        """Persist real-trade CVD bars monotonically across 1..N Neon PostgreSQL accounts."""
        if not items:
            return 0
        ts_now = now() if at is None else int(at)
        if not self.market_shards():
            return self._save_cvd_bars_local(items, ts_now, dual_mode=False)
        buckets_by_node: dict[object, list] = {}
        for row in items[:2500]:
            sym = str(row[0] or '')[:40]
            if not sym:
                continue
            node = self._write_node('cvd', sym)
            buckets_by_node.setdefault(node, []).append(row)
        total = 0
        primary_batch = buckets_by_node.pop(self, None)
        if primary_batch:
            total += self._save_cvd_bars_local(primary_batch, ts_now, dual_mode=True)
        for shard_node, shard_batch in buckets_by_node.items():
            try:
                total += shard_node._save_cvd_bars_local(shard_batch, ts_now, dual_mode=True)
            except Exception:
                # Failover: keep the data on primary and pin those symbols there as well (reads merge both)
                total += self._save_cvd_bars_local(shard_batch, ts_now, dual_mode=False)
                for sym in {str(r[0] or '')[:40] for r in shard_batch}:
                    self._add_location('cvd', sym, 'main')
        return total

    def _load_cvd_bars_local(self, clean_sym: str, bsec: int, from_ts: int, to_ts: int) -> dict[int, dict]:
        rows = self.all(
            'SELECT ts, bv, sv, dh, dl FROM terminal_cvd_bars WHERE symbol=? AND bucket_sec=? AND ts>=? AND ts<=? ORDER BY ts',
            clean_sym, bsec, int(from_ts), int(to_ts),
        )
        out: dict[int, dict] = {
            int(r['ts']): {
                'bv': float(r['bv']),
                'sv': float(r['sv']),
                'dh': float(r['dh']),
                'dl': float(r['dl']),
            }
            for r in rows
        }
        # If higher TF (e.g. 4H / 1D / 1H) has gaps, roll up finer stored buckets (e.g. 3600 / 900 / 300 / 60)
        if bsec >= 900:
            finer_sec = 3600 if bsec >= 14400 else (900 if bsec >= 3600 else 300)
            finer_rows = self.all(
                'SELECT ts, bv, sv, dh, dl FROM terminal_cvd_bars WHERE symbol=? AND bucket_sec=? AND ts>=? AND ts<? ORDER BY ts',
                clean_sym, finer_sec, int(from_ts), int(to_ts) + bsec,
            )
            if finer_rows:
                rolled: dict[int, dict] = {}
                for r in finer_rows:
                    parent_ts = (int(r['ts']) // bsec) * bsec
                    if parent_ts in out:
                        continue
                    bv = float(r['bv'])
                    sv = float(r['sv'])
                    d = bv - sv
                    st = rolled.get(parent_ts)
                    if st is None:
                        rolled[parent_ts] = {
                            'bv': bv,
                            'sv': sv,
                            'run': d,
                            'dh': max(0.0, float(r['dh']), d),
                            'dl': min(0.0, float(r['dl']), d),
                        }
                    else:
                        prev_run = st['run']
                        st['bv'] += bv
                        st['sv'] += sv
                        st['run'] = prev_run + d
                        st['dh'] = max(st['dh'], prev_run + float(r['dh']), st['run'])
                        st['dl'] = min(st['dl'], prev_run + float(r['dl']), st['run'])
                for pts, st in rolled.items():
                    out[pts] = {'bv': st['bv'], 'sv': st['sv'], 'dh': st['dh'], 'dl': st['dl']}
        return out

    def load_cvd_bars(self, symbol: str, bucket_sec: int, from_ts: int, to_ts: int) -> dict[int, dict]:
        """Load persisted real-trade CVD buckets from every Neon DB that holds this symbol."""
        clean_sym = str(symbol or '').strip()[:40]
        bsec = int(bucket_sec)
        if not clean_sym or bsec <= 0 or to_ts < from_ts:
            return {}
        merged: dict[int, dict] = {}
        for node in self._locate('cvd', clean_sym, create=False):
            if node is self:
                bars = self._load_cvd_bars_local(clean_sym, bsec, from_ts, to_ts)
            else:
                try:
                    bars = node._load_cvd_bars_local(clean_sym, bsec, from_ts, to_ts)
                except Exception:
                    continue
            for ts_k, bar in bars.items():
                prev = merged.get(ts_k)
                if prev is None or (bar['bv'] + bar['sv']) >= (prev['bv'] + prev['sv']):
                    merged[ts_k] = bar
        return merged

    # --- Persistent Neon / SQLite Market & Candle Snapshot Cache (Instant Cold Start) ---
    def _save_market_cache_local(self, key: str, raw: str, ts: int, max_rows: int):
        with self.connection() as db:
            db.execute(
                '''INSERT INTO terminal_market_cache(cache_key, payload, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    payload=excluded.payload,
                    updated_at=excluded.updated_at''',
                (key, raw, ts),
            )
            if max_rows > 0 and (ts % 7 == 0):
                db.execute(
                    '''DELETE FROM terminal_market_cache
                    WHERE cache_key NOT IN (
                        SELECT cache_key FROM terminal_market_cache
                        ORDER BY updated_at DESC LIMIT ?
                    )''',
                    (int(max_rows),),
                )

    def save_market_cache(self, cache_key: str, data, at=None, max_rows: int = 160):
        if getattr(self, '_closed', False):
            return
        key = str(cache_key or '').strip()[:120]
        if not key:
            return
        ts = now() if at is None else int(at)
        raw = json.dumps(data, ensure_ascii=False, separators=(',', ':'))
        target = self._write_node('mc', key)
        if target is not self:
            try:
                target._save_market_cache_local(key, raw, ts, max_rows)
                return
            except Exception:
                self._save_market_cache_local(key, raw, ts, max_rows)
                self._add_location('mc', key, 'main')
                return
        self._save_market_cache_local(key, raw, ts, max_rows)

    def _load_market_cache_local(self, key: str, max_age_sec: int = 604800):
        row = self.one('SELECT payload, updated_at FROM terminal_market_cache WHERE cache_key=?', key)
        if not row:
            return None
        age = max(0, now() - int(row['updated_at'] or 0))
        if max_age_sec > 0 and age > max_age_sec:
            return None
        try:
            return json.loads(row['payload']), int(row['updated_at'] or 0)
        except Exception:
            return None

    def load_market_cache(self, cache_key: str, max_age_sec: int = 604800):
        key = str(cache_key or '').strip()[:120]
        if not key:
            return None
        nodes = self._locate('mc', key, create=False)
        for node in nodes:
            try:
                hit = node._load_market_cache_local(key, max_age_sec)
                if hit is not None:
                    return hit
            except Exception:
                pass
        if self not in nodes:
            return self._load_market_cache_local(key, max_age_sec)
        return None

    def _load_all_market_cache_local(self, min_ts: int, limit: int) -> list[tuple[str, object, int]]:
        rows = self.all(
            'SELECT cache_key, payload, updated_at FROM terminal_market_cache WHERE updated_at>=? ORDER BY updated_at DESC LIMIT ?',
            min_ts, int(limit),
        )
        out = []
        for r in rows:
            try:
                out.append((str(r['cache_key']), json.loads(r['payload']), int(r['updated_at'] or 0)))
            except Exception:
                continue
        return out

    def load_all_market_cache(self, max_age_sec: int = 604800, limit: int = 160) -> list[tuple[str, object, int]]:
        min_ts = (now() - int(max_age_sec)) if max_age_sec > 0 else 0
        merged_by_key: dict[str, tuple[str, object, int]] = {}
        for item in self._load_all_market_cache_local(min_ts, limit):
            merged_by_key[item[0]] = item
        for sh in self.market_shards():
            try:
                for item in sh._load_all_market_cache_local(min_ts, limit):
                    prev = merged_by_key.get(item[0])
                    if prev is None or item[2] >= prev[2]:
                        merged_by_key[item[0]] = item
            except Exception:
                pass
        return sorted(merged_by_key.values(), key=lambda x: x[2], reverse=True)

    # --- Personal Price / POC / SMC Pro A+ Zone Alerts ---
    def create_terminal_alert(
        self, uid: int, symbol: str, timeframe: str, condition: str,
        target_price: float, zone_bot: float = 0.0, zone_top: float = 0.0,
        ref_price: float = 0.0, note: str = '', at=None,
    ) -> dict:
        ts = now() if at is None else int(at)
        clean_sym = re.sub(r'[^A-Za-z0-9:._-]', '', str(symbol or ''))[:40]
        clean_tf = re.sub(r'[^A-Za-z0-9]', '', str(timeframe or ''))[:8] or '1H'
        cond = str(condition or 'cross').strip().lower()
        if cond not in {'above', 'below', 'cross', 'zone'}:
            cond = 'cross'
        tp = float(target_price or 0)
        zb = float(zone_bot or 0)
        zt = float(zone_top or 0)
        if cond == 'zone':
            if zb > zt:
                zb, zt = zt, zb
            tp = (zb + zt) * 0.5
        if not clean_sym or tp <= 0:
            raise ValueError('Укажите корректный уровень цены для алерта')
        clean_note = str(note or '').strip()[:160]
        with self.connection() as db:
            cnt_row = db.execute('SELECT COUNT(*) AS c FROM terminal_alerts WHERE uid=? AND active=1', (int(uid),)).fetchone()
            if cnt_row and int(cnt_row['c']) >= 30:
                raise ValueError('Достигнут лимит 30 активных будильников — удалите ненужные')
            row = db.execute(
                '''INSERT INTO terminal_alerts(uid, symbol, timeframe, condition, target_price, zone_bot, zone_top, ref_price, note, active, triggered_at, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, ?) RETURNING id''',
                (int(uid), clean_sym, clean_tf, cond, tp, zb, zt, float(ref_price or 0), clean_note, ts),
            ).fetchone()
            aid = int(row['id'])
        return {
            'id': aid, 'uid': int(uid), 'symbol': clean_sym, 'timeframe': clean_tf,
            'condition': cond, 'target_price': tp, 'zone_bot': zb, 'zone_top': zt,
            'ref_price': float(ref_price or 0), 'note': clean_note, 'active': 1,
            'triggered_at': 0, 'created_at': ts,
        }

    def list_user_terminal_alerts(self, uid: int, include_triggered: bool = False) -> list[dict]:
        if include_triggered:
            rows = self.all('SELECT * FROM terminal_alerts WHERE uid=? ORDER BY active DESC, id DESC LIMIT 50', int(uid))
        else:
            rows = self.all('SELECT * FROM terminal_alerts WHERE uid=? AND active=1 ORDER BY id DESC LIMIT 50', int(uid))
        return [dict(r) for r in rows]

    def delete_terminal_alert(self, uid: int, alert_id: int, is_admin: bool = False) -> bool:
        with self.connection() as db:
            if is_admin:
                cur = db.execute('DELETE FROM terminal_alerts WHERE id=?', (int(alert_id),))
            else:
                cur = db.execute('DELETE FROM terminal_alerts WHERE id=? AND uid=?', (int(alert_id), int(uid)))
            return bool(cur.rowcount)

    def evaluate_and_trigger_alerts(self, price_map: dict[str, float], at=None) -> list[dict]:
        """Evaluate all active alerts against current symbol prices and atomically mark triggered ones."""
        if not price_map:
            return []
        ts = now() if at is None else int(at)
        active = self.all('SELECT * FROM terminal_alerts WHERE active=1')
        if not active:
            return []
        triggered = []
        with self.connection() as db:
            for r in active:
                sym = r['symbol']
                cur_p = price_map.get(sym)
                if not cur_p or cur_p <= 0:
                    continue
                cond = r['condition']
                tp = float(r['target_price'])
                zb = float(r['zone_bot'] or 0)
                zt = float(r['zone_top'] or 0)
                ref = float(r['ref_price'] or 0)
                hit = False
                if cond == 'above':
                    hit = cur_p >= tp
                elif cond == 'below':
                    hit = cur_p <= tp
                elif cond == 'zone' and zt > 0:
                    hit = (zb <= cur_p <= zt) or (ref > zt and cur_p <= zt) or (0 < ref < zb and cur_p >= zb)
                else:  # 'cross'
                    if ref > 0 and ref != tp:
                        hit = (ref < tp and cur_p >= tp) or (ref > tp and cur_p <= tp)
                    else:
                        hit = abs(cur_p - tp) <= max(1e-8, tp * 0.001)
                if hit:
                    upd = db.execute(
                        'UPDATE terminal_alerts SET active=0, triggered_at=? WHERE id=? AND active=1',
                        (ts, int(r['id'])),
                    )
                    if upd.rowcount:
                        item = dict(r)
                        item['current_price'] = float(cur_p)
                        item['triggered_at'] = ts
                        triggered.append(item)
                elif ref <= 0:
                    db.execute('UPDATE terminal_alerts SET ref_price=? WHERE id=?', (float(cur_p), int(r['id'])))
        return triggered

    # --- Club Trade Diary (Author 20M/5M Account vs Subscriber Custom Demo Account 10k-500M RUB) ---
    def is_owner_account_hidden(self) -> bool:
        return self.get('owner_account_hidden', '0') == '1'

    def set_owner_account_hidden(self, hidden: bool) -> bool:
        self.set('owner_account_hidden', '1' if hidden else '0')
        return bool(hidden)

    def has_terminal_trades(self) -> bool:
        if self.is_owner_account_hidden():
            return False
        return bool(self.one('SELECT 1 FROM terminal_trades WHERE COALESCE(is_demo, 0)=0 LIMIT 1'))

    def get_demo_account(self, uid: int) -> dict:
        uid_i = int(uid)
        r = self.one('SELECT * FROM terminal_demo_accounts WHERE uid=?', uid_i)
        if r:
            bal = min(DEMO_MAX_ACCOUNT_RUB, max(DEMO_MIN_ACCOUNT_RUB, float(r['starting_balance_rub'] or DEMO_DEFAULT_ACCOUNT_RUB)))
            ord_rub = float(r['default_order_rub'] or round(bal * 0.10, 2))
            ord_rub = min(bal, max(DEMO_MIN_ORDER_RUB, ord_rub))
            return {
                'uid': uid_i,
                'starting_balance_rub': round(bal, 2),
                'default_order_rub': round(ord_rub, 2),
                'min_account_rub': DEMO_MIN_ACCOUNT_RUB,
                'max_account_rub': DEMO_MAX_ACCOUNT_RUB,
                'updated_at': int(r['updated_at'] or 0),
            }
        return {
            'uid': uid_i,
            'starting_balance_rub': DEMO_DEFAULT_ACCOUNT_RUB,
            'default_order_rub': 100_000.0,
            'min_account_rub': DEMO_MIN_ACCOUNT_RUB,
            'max_account_rub': DEMO_MAX_ACCOUNT_RUB,
            'updated_at': 0,
        }

    def set_demo_account(
        self, uid: int, starting_balance_rub: float,
        default_order_rub: float | None = None,
        *, reset_trades: bool = False, at=None,
    ) -> dict:
        uid_i = int(uid)
        ts = now() if at is None else int(at)
        bal = float(starting_balance_rub or 0)
        if bal < DEMO_MIN_ACCOUNT_RUB or bal > DEMO_MAX_ACCOUNT_RUB:
            raise ValueError('Размер демо-счёта должен быть от 10 000 ₽ до 500 000 000 ₽')
        bal = round(bal, 2)
        if default_order_rub is None or float(default_order_rub or 0) <= 0:
            ord_rub = round(min(bal, max(DEMO_MIN_ORDER_RUB, bal * 0.20)), 2)
        else:
            ord_rub = round(min(bal, max(DEMO_MIN_ORDER_RUB, float(default_order_rub))), 2)
        with self.connection() as db:
            db.execute(
                '''INSERT INTO terminal_demo_accounts(uid, starting_balance_rub, default_order_rub, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(uid) DO UPDATE SET
                    starting_balance_rub=excluded.starting_balance_rub,
                    default_order_rub=excluded.default_order_rub,
                    updated_at=excluded.updated_at''',
                (uid_i, bal, ord_rub, ts),
            )
            if reset_trades:
                db.execute('DELETE FROM terminal_trades WHERE is_demo=1 AND author_id=?', (uid_i,))
        return self.get_demo_account(uid_i)

    @staticmethod
    def check_trade_levels(symbol: str, direction: str, entry_price: float, tp_price: float = 0.0,
                           sl_price: float = 0.0, *, tp1: float = 0.0, tp2: float = 0.0) -> None:
        """Validate trade levels without touching the DB; raises ValueError with the user-facing reason.

        Shared by create_terminal_trade() and the publish handler, which must reject bad levels
        BEFORE saving a setup so a failed trade never leaves an orphan published idea behind.
        """
        side = 'SHORT' if str(direction or '').strip().upper() in {'SHORT', 'SELL', 'ШОРТ', '-1'} else 'LONG'
        clean_sym = re.sub(r'[^A-Za-z0-9:._-]', '', str(symbol or ''))[:40]
        ep = float(entry_price or 0)
        tp1 = float(tp1 or 0)
        tp2 = float(tp2 or 0)
        tp = float(tp_price or 0)
        sl = float(sl_price or 0)
        if not clean_sym or ep <= 0:
            raise ValueError('Укажите корректную цену входа сделки')
        if side == 'LONG':
            if tp > 0 and tp <= ep:
                raise ValueError('Для ЛОНГ цель (TP) должна быть выше цены входа')
            if tp1 > 0 and (tp1 <= ep or (tp > 0 and tp1 >= tp)):
                raise ValueError('Для ЛОНГ промежуточный TP1 должен быть между входом и финальным TP')
            if tp2 > 0 and (tp2 <= ep or (tp1 > 0 and tp2 <= tp1) or (tp > 0 and tp2 >= tp)):
                raise ValueError('Для ЛОНГ промежуточный TP2 должен быть строго между TP1 и финальным TP3')
            if sl > 0 and sl >= ep:
                raise ValueError('Для ЛОНГ стоп (SL) должен быть ниже цены входа')
        else:
            if tp > 0 and tp >= ep:
                raise ValueError('Для ШОРТ цель (TP) должна быть ниже цены входа')
            if tp1 > 0 and (tp1 >= ep or (tp > 0 and tp1 <= tp)):
                raise ValueError('Для ШОРТ промежуточный TP1 должен быть между входом и финальным TP')
            if tp2 > 0 and (tp2 >= ep or (tp1 > 0 and tp2 >= tp1) or (tp > 0 and tp2 <= tp)):
                raise ValueError('Для ШОРТ промежуточный TP2 должен быть строго между TP1 и финальным TP3')
            if sl > 0 and sl <= ep:
                raise ValueError('Для ШОРТ стоп (SL) должен быть выше цены входа')
        if tp2 > 0 and (tp1 <= 0 or tp <= 0):
            raise ValueError('TP2 требует TP1 и финальный TP3 — иначе каскад не может корректно завершиться')

    def create_terminal_trade(
        self, author_id: int, symbol: str, timeframe: str, direction: str,
        entry_price: float, tp_price: float, sl_price: float,
        deposit_rub: float = DEFAULT_TRADE_DEPOSIT_RUB,
        setup_id: int = 0, title: str = '', note: str = '',
        current_price: float = 0.0, market_now: bool = False,
        notify_club: bool = False, at=None,
        tp1_price: float = 0.0, fee_bps: float = DEFAULT_BROKER_FEE_BPS,
        carry_pct_day: float = DEFAULT_SHORT_CARRY_DAY,
        setup_tag: str = '',
        is_demo: bool = False,
        tp2_price: float = 0.0,
        trail_pct: float = 0.0,
        leverage: float = 1.0,
    ) -> dict:
        ts = now() if at is None else int(at)
        clean_sym = re.sub(r'[^A-Za-z0-9:._-]', '', str(symbol or ''))[:40]
        clean_tf = re.sub(r'[^A-Za-z0-9]', '', str(timeframe or ''))[:8] or '1H'
        side = 'SHORT' if str(direction or '').strip().upper() in {'SHORT', 'SELL', 'ШОРТ', '-1'} else 'LONG'
        ep = float(entry_price or 0)
        tp1 = float(tp1_price or 0)
        tp2 = float(tp2_price or 0)
        tp = float(tp_price or 0)
        sl = float(sl_price or 0)
        lev = round(min(25.0, max(1.0, float(leverage or 1.0))), 2)
        tr_pct = round(min(30.0, max(0.0, float(trail_pct or 0.0))), 3)
        demo_flag = 1 if is_demo else 0
        if demo_flag:
            dep = float(deposit_rub or 0)
            if dep < DEMO_MIN_ORDER_RUB or dep > DEMO_MAX_ACCOUNT_RUB:
                raise ValueError('Сумма входа на демо-счёте должна быть от 1 000 ₽ до 500 000 000 ₽')
            notify_club = False
        else:
            dep = float(deposit_rub or DEFAULT_TRADE_DEPOSIT_RUB)
            if dep <= 0:
                dep = DEFAULT_TRADE_DEPOSIT_RUB
        self.check_trade_levels(clean_sym, side, ep, tp, sl, tp1=tp1, tp2=tp2)
        cp = float(current_price or 0)
        near_entry = cp > 0 and abs(cp - ep) / ep <= 0.002
        is_open = bool(market_now or near_entry)
        status = 'active' if is_open else 'pending'
        opened_at = ts if is_open else 0
        # For active trades, peak_price tracks best excursion; for pending orders, peak_price stores placement ref_price (cp)
        init_peak = (cp if cp > 0 else ep) if is_open else (cp if cp > 0 else 0.0)
        clean_title = (str(title or '').strip() or f'{side} {clean_sym.partition(":")[2] or clean_sym}')[:100]
        clean_note = str(note or '').strip()[:600]
        clean_tag = normalize_setup_tag(setup_tag, clean_title, clean_note)
        f_bps = float(fee_bps if fee_bps is not None else DEFAULT_BROKER_FEE_BPS)
        c_day = float(carry_pct_day if carry_pct_day is not None else DEFAULT_SHORT_CARRY_DAY)
        with self.connection() as db:
            row = db.execute(
                '''INSERT INTO terminal_trades(
                    setup_id, author_id, symbol, timeframe, direction, deposit_rub,
                    entry_price, tp1_price, tp2_price, tp_price, sl_price,
                    tp1_hit, tp2_hit, be_moved, trail_pct, peak_price, leverage,
                    rem_share, realized_part_rub, fee_bps, carry_pct_day,
                    status, opened_at, closed_at, close_price, pnl_rub, pnl_pct,
                    title, note, setup_tag, loss_reason, notify_club, is_demo, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, ?, ?, ?, 1.0, 0, ?, ?, ?, ?, 0, 0, 0, 0, ?, ?, ?, '', ?, ?, ?, ?) RETURNING id''',
                (
                    int(setup_id or 0), int(author_id), clean_sym, clean_tf, side, dep,
                    ep, tp1, tp2, tp, sl, tr_pct, init_peak, lev, f_bps, c_day, status, opened_at,
                    clean_title, clean_note, clean_tag, 1 if notify_club else 0, demo_flag, ts, ts,
                ),
            ).fetchone()
            tid = int(row['id'])
        return self.get_terminal_trade(tid)

    def get_terminal_trade(self, trade_id: int) -> dict | None:
        r = self.one('SELECT * FROM terminal_trades WHERE id=?', int(trade_id))
        return dict(r) if r else None

    def set_trade_loss_reason(self, trade_id: int, reason_text: str) -> None:
        clean = str(reason_text or '').strip()[:500]
        self.run('UPDATE terminal_trades SET loss_reason=? WHERE id=?', clean, int(trade_id))

    update_trade_loss_reason = set_trade_loss_reason

    def list_terminal_trades(self, limit: int | None = 60, *, demo_uid: int | None = None) -> list[dict]:
        """List recent trades, or the full ledger when limit=None (required for account totals)."""
        if demo_uid is not None:
            sql = 'SELECT * FROM terminal_trades WHERE is_demo=1 AND author_id=? ORDER BY id DESC'
            args: tuple = (int(demo_uid),)
        else:
            sql = 'SELECT * FROM terminal_trades WHERE COALESCE(is_demo, 0)=0 ORDER BY id DESC'
            args = ()
        if limit is not None:
            sql += ' LIMIT ?'
            args += (max(0, int(limit)),)
        rows = self.all(sql, *args)
        return [dict(r) for r in rows]

    def partial_close_terminal_trade(self, trade_id: int, market_price: float, move_to_be: bool = True, at=None) -> dict | None:
        """Lock half of a live position once, then move the remaining stop to breakeven."""
        ts = now() if at is None else int(at)
        tr = self.get_terminal_trade(trade_id)
        if not tr or tr['status'] != 'active':
            return None
        rem = float(tr.get('rem_share') if tr.get('rem_share') is not None else 1.0)
        # The manual action is specifically a one-time first partial. TP1 may leave 60% on
        # a three-target trade, so checking only rem_share <= 0.51 allowed a second close.
        if int(tr.get('tp1_hit') or 0) or rem <= 0.01:
            return None
        mp = float(market_price or tr['entry_price'])
        ep = float(tr['entry_price'])
        dep = float(tr['deposit_rub'] or DEFAULT_TRADE_DEPOSIT_RUB)
        lev = max(1.0, float(tr.get('leverage') or 1.0))
        closed_share = rem * 0.5
        part_rub, _ = calc_trade_pnl(tr['direction'], ep, mp, dep * closed_share, leverage=lev)
        new_rem = round(max(0.0, rem - closed_share), 4)
        old_realized = float(tr.get('realized_part_rub') or 0)
        new_realized = round(old_realized + part_rub, 2)
        new_sl = ep if move_to_be else float(tr['sl_price'] or 0)
        new_be = 1 if move_to_be else int(tr.get('be_moved') or 0)
        with self.connection() as db:
            cur = db.execute(
                '''UPDATE terminal_trades
                SET tp1_hit=1, be_moved=?, sl_price=?, rem_share=?, realized_part_rub=?, updated_at=?
                WHERE id=? AND status='active' AND tp1_hit=? AND rem_share=? AND realized_part_rub=?''',
                (new_be, new_sl, new_rem, new_realized, ts, int(trade_id),
                 int(tr.get('tp1_hit') or 0), rem, old_realized),
            )
            if not cur.rowcount:
                return None
        updated = self.get_terminal_trade(trade_id)
        if updated:
            updated['part_pnl_rub'] = part_rub
            updated['part_price'] = mp
            updated['event'] = 'partial'
        return updated

    def _archive_setup_after_trade_close(self, db, trade: dict, at: int) -> bool:
        """Hide a linked idea after its last active/pending trade closes, while preserving its history."""
        setup_id = int(trade.get('setup_id') or 0)
        if setup_id <= 0:
            return False
        cur = db.execute(
            '''UPDATE terminal_setups SET status='closed', updated_at=?
            WHERE id=? AND status='active' AND NOT EXISTS (
                SELECT 1 FROM terminal_trades
                WHERE setup_id=? AND status IN ('pending', 'active')
            )''',
            (at, setup_id, setup_id),
        )
        if not cur.rowcount:
            return False
        actor = int(trade.get('author_id') or 0)
        if actor:
            self._audit(db, actor, 'setup_auto_archive', setup_id, {'closed_trade_id': int(trade.get('id') or 0)}, at)
        self._setups_epoch += 1
        return True

    def close_terminal_trade(
        self, trade_id: int, close_price: float, status: str = 'closed', at=None, *, loss_reason: str = ''
    ) -> dict | None:
        ts = now() if at is None else int(at)
        tr = self.get_terminal_trade(trade_id)
        if not tr:
            return None
        if tr['status'] in {'tp', 'sl', 'closed'}:
            return tr
        if tr['status'] == 'pending':
            # Unfilled pending order never entered the market: preserve opened_at=0 so
            # summary accounting can exclude both PnL and any entry/exit fees.
            cp = float(tr['entry_price'])
            pnl_rub = 0.0
            pnl_pct = 0.0
            final_st = 'closed'
            opened = 0
            diag_txt = ''
        else:
            cp = float(close_price or tr['entry_price'])
            dep = float(tr['deposit_rub'] or DEFAULT_TRADE_DEPOSIT_RUB)
            lev = max(1.0, float(tr.get('leverage') or 1.0))
            rem = float(tr.get('rem_share') if tr.get('rem_share') is not None else 1.0)
            locked = float(tr.get('realized_part_rub') or 0)
            tail_rub, _ = calc_trade_pnl(tr['direction'], tr['entry_price'], cp, dep * rem, leverage=lev)
            pnl_rub = round(locked + tail_rub, 2)
            pnl_pct = round((pnl_rub / dep) * 100.0, 3) if dep > 0 else 0.0
            final_st = status if status in {'tp', 'sl', 'closed'} else 'closed'
            opened = int(tr['opened_at']) or ts
            diag_txt = str(loss_reason or '').strip()[:500]
            if pnl_rub < 0 and not diag_txt:
                diag_txt = build_fallback_loss_reason(
                    dict(tr, close_price=cp, pnl_rub=pnl_rub, pnl_pct=pnl_pct),
                )
        with self.connection() as db:
            cur = db.execute(
                '''UPDATE terminal_trades
                SET status=?, rem_share=0, opened_at=?, closed_at=?, close_price=?, pnl_rub=?, pnl_pct=?, loss_reason=?, updated_at=?
                WHERE id=? AND status IN ('pending', 'active')''',
                (final_st, opened, ts, cp, pnl_rub, pnl_pct, diag_txt, ts, int(trade_id)),
            )
            if cur.rowcount:
                self._archive_setup_after_trade_close(db, tr, ts)
        return self.get_terminal_trade(trade_id)

    def delete_terminal_trade(self, trade_id: int) -> bool:
        with self.connection() as db:
            cur = db.execute('DELETE FROM terminal_trades WHERE id=?', (int(trade_id),))
            return bool(cur.rowcount)

    def update_terminal_trade_levels(
        self, trade_id: int, *,
        entry_price: float | None = None,
        tp1_price: float | None = None,
        tp2_price: float | None = None,
        tp_price: float | None = None,
        sl_price: float | None = None,
        trail_pct: float | None = None,
        current_price: float | None = None,
        at: int = 0,
    ) -> dict | None:
        """Modify TP1 / TP2 / TP3 / SL / Trailing (including trailing SL into guaranteed profit!) or pending Entry."""
        tr = self.get_terminal_trade(trade_id)
        if not tr or tr['status'] not in {'active', 'pending'}:
            return None
        ts = now() if not at else int(at)
        side = tr['direction']
        ep = float(tr['entry_price'])
        new_peak = float(tr.get('peak_price') or 0.0)
        if tr['status'] == 'pending' and entry_price is not None and float(entry_price) > 0:
            ep = float(entry_price)
            if current_price is not None and float(current_price) > 0:
                new_peak = float(current_price)

        tp1 = float(tr['tp1_price'] or 0)
        if tp1_price is not None and not int(tr.get('tp1_hit') or 0):
            tp1 = max(0.0, float(tp1_price))

        tp2 = float(tr.get('tp2_price') or 0)
        if tp2_price is not None and not int(tr.get('tp2_hit') or 0):
            tp2 = max(0.0, float(tp2_price))

        tp = float(tr['tp_price'] or 0) if tp_price is None else max(0.0, float(tp_price))
        sl = float(tr['sl_price'] or 0) if sl_price is None else max(0.0, float(sl_price))
        tr_p = float(tr.get('trail_pct') or 0) if trail_pct is None else min(30.0, max(0.0, float(trail_pct)))

        if tp > 0:
            if side == 'LONG' and tp <= ep:
                raise ValueError('Для ЛОНГ тейк-профит должен быть выше цены входа')
            if side == 'SHORT' and tp >= ep:
                raise ValueError('Для ШОРТ тейк-профит должен быть ниже цены входа')
        if tp1 > 0 and not int(tr.get('tp1_hit') or 0):
            if side == 'LONG' and (tp1 <= ep or (tp > 0 and tp1 >= tp)):
                raise ValueError('Для ЛОНГ TP1 должен быть между ценой входа и финальным TP')
            if side == 'SHORT' and (tp1 >= ep or (tp > 0 and tp1 <= tp)):
                raise ValueError('Для ШОРТ TP1 должен быть между ценой входа и финальным TP')
        if tp2 > 0 and not int(tr.get('tp2_hit') or 0):
            if side == 'LONG' and (tp2 <= ep or (tp1 > 0 and tp2 <= tp1) or (tp > 0 and tp2 >= tp)):
                raise ValueError('Для ЛОНГ TP2 должен быть строго между TP1 и финальным TP')
            if side == 'SHORT' and (tp2 >= ep or (tp1 > 0 and tp2 >= tp1) or (tp > 0 and tp2 <= tp)):
                raise ValueError('Для ШОРТ TP2 должен быть строго между TP1 и финальным TP')
        if tp2 > 0 and not int(tr.get('tp2_hit') or 0) and (tp1 <= 0 or tp <= 0):
            raise ValueError('TP2 требует TP1 и финальный TP3 — иначе каскад не может корректно завершиться')
        if tr['status'] == 'pending' and sl > 0:
            if side == 'LONG' and sl >= ep:
                raise ValueError('Для отложенного ЛОНГ стоп-лосс должен быть ниже цены входа')
            if side == 'SHORT' and sl <= ep:
                raise ValueError('Для отложенного ШОРТ стоп-лосс должен быть выше цены входа')

        in_profit_or_be = (
            (side == 'LONG' and sl >= ep and sl > 0)
            or (side == 'SHORT' and 0 < sl <= ep)
        )
        be_flag = 1 if (in_profit_or_be or int(tr.get('be_moved') or 0)) else 0
        if not in_profit_or_be and sl > 0:
            be_flag = 0

        self.run(
            '''UPDATE terminal_trades
            SET entry_price=?, tp1_price=?, tp2_price=?, tp_price=?, sl_price=?, trail_pct=?, peak_price=?, be_moved=?, updated_at=?
            WHERE id=?''',
            ep, tp1, tp2, tp, sl, tr_p, new_peak, be_flag, ts, int(trade_id),
        )
        updated = self.get_terminal_trade(trade_id)
        if not updated:
            return None
        dep = float(updated.get('deposit_rub') or DEFAULT_TRADE_DEPOSIT_RUB)
        lev = max(1.0, float(updated.get('leverage') or 1.0))
        rem = float(updated.get('rem_share') if updated.get('rem_share') is not None else 1.0)
        locked_part = float(updated.get('realized_part_rub') or 0)
        sl_locked_rub = round(locked_part + (calc_trade_pnl(side, ep, sl, dep * rem, leverage=lev)[0] if sl > 0 else 0.0), 2)
        updated['sl_locked_rub'] = sl_locked_rub
        updated['event'] = 'modified'
        return updated

    def weekly_terminal_report(self, days: int = 7, at: int = 0) -> dict:
        """Aggregate 7-day (or N-day) closed 5,000,000 RUB trade stats + full Equity Curve for PNG reports."""
        ts = now() if not at else int(at)
        cutoff = ts - max(1, int(days)) * 86400
        # Reports use the complete ledger: a rolling row cap would truncate the equity curve.
        all_trades = self.list_terminal_trades(None)
        full_sum = self.summarize_terminal_trades(all_trades)
        period_closed = [
            t for t in full_sum['trades']
            if t['status'] in {'tp', 'sl', 'closed'} and int(t.get('closed_at') or 0) >= cutoff
        ]
        p_wins = sum(1 for t in period_closed if float(t.get('net_live_pnl_rub') or 0) > 0)
        p_losses = sum(1 for t in period_closed if float(t.get('net_live_pnl_rub') or 0) < 0)
        p_gross_wins = sum(1 for t in period_closed if float(t.get('pnl_rub') or 0) > 0)
        p_gross_losses = sum(1 for t in period_closed if float(t.get('pnl_rub') or 0) < 0)
        p_wr = round((p_wins / len(period_closed)) * 100.0, 1) if period_closed else 0.0
        p_gross_wr = round((p_gross_wins / len(period_closed)) * 100.0, 1) if period_closed else 0.0
        p_gross = round(sum(float(t.get('pnl_rub') or 0) for t in period_closed), 2)
        p_net = round(sum(float(t.get('net_live_pnl_rub') or 0) for t in period_closed), 2)
        p_fees = round(sum(float(t.get('fees_rub') or 0) for t in period_closed), 2)
        p_net_win_sum = sum(max(0.0, float(t.get('net_live_pnl_rub') or 0)) for t in period_closed)
        p_net_loss_sum = sum(max(0.0, -float(t.get('net_live_pnl_rub') or 0)) for t in period_closed)
        p_gross_win_sum = sum(max(0.0, float(t.get('pnl_rub') or 0)) for t in period_closed)
        p_gross_loss_sum = sum(max(0.0, -float(t.get('pnl_rub') or 0)) for t in period_closed)
        p_net_pf = round(p_net_win_sum / p_net_loss_sum, 2) if p_net_loss_sum else (99.9 if p_net_win_sum else 0.0)
        p_gross_pf = round(p_gross_win_sum / p_gross_loss_sum, 2) if p_gross_loss_sum else (99.9 if p_gross_win_sum else 0.0)
        p_long = round(sum(float(t.get('pnl_rub') or 0) for t in period_closed if t.get('direction') != 'SHORT'), 2)
        p_short = round(sum(float(t.get('pnl_rub') or 0) for t in period_closed if t.get('direction') == 'SHORT'), 2)
        p_long_net = round(sum(float(t.get('net_live_pnl_rub') or 0) for t in period_closed if t.get('direction') != 'SHORT'), 2)
        p_short_net = round(sum(float(t.get('net_live_pnl_rub') or 0) for t in period_closed if t.get('direction') == 'SHORT'), 2)
        best_tr = max(
            period_closed,
            key=lambda x: float(x.get('net_live_pnl_rub') if x.get('net_live_pnl_rub') is not None else -1e12),
        ) if period_closed else None
        return {
            'period_days': int(days),
            'closed_count': len(period_closed),
            'wins': p_wins,
            'losses': p_losses,
            'winrate_pct': p_wr,
            'gross_winrate_pct': p_gross_wr,
            'gross_wins': p_gross_wins,
            'gross_losses': p_gross_losses,
            'gross_pnl_rub': p_gross,
            'net_pnl_rub': p_net,
            'fees_rub': p_fees,
            'net_profit_factor': p_net_pf,
            'gross_profit_factor': p_gross_pf,
            'long_pnl_rub': p_long,
            'short_pnl_rub': p_short,
            'net_long_pnl_rub': p_long_net,
            'net_short_pnl_rub': p_short_net,
            'best_trade': best_tr,
            'period_trades': period_closed[:10],
            'active_count': full_sum['active_count'],
            'pending_count': full_sum['pending_count'],
            'all_time_net_rub': full_sum['net_realized_pnl_rub'],
            'all_time_gross_rub': full_sum['realized_pnl_rub'],
            'profit_factor': full_sum['profit_factor'],
            'equity_curve': full_sum['equity_curve'],
        }

    def evaluate_active_trades(self, quotes_or_bars: dict[str, dict], at=None) -> list[dict]:
        """Advance pending -> active, cascading TP1 / TP2 / TP3, auto-trailing SL, and auto loss diagnosis."""
        if not quotes_or_bars:
            return []
        ts = now() if at is None else int(at)
        open_rows = self.all("SELECT * FROM terminal_trades WHERE status IN ('pending', 'active') ORDER BY id")
        if not open_rows:
            return []
        events: list[dict] = []
        with self.connection() as db:
            for raw_r in open_rows:
                r = dict(raw_r)
                sym = r['symbol']
                q = quotes_or_bars.get(sym)
                if not q:
                    continue
                # Quote records can contain session/24h high/low and occasionally a close-like
                # field; those are not an OHLC bar and must never trigger a trade by themselves.
                is_ohlc_bar = bool(q.get('is_bar')) or all(k in q for k in ('o', 'h', 'l', 'c'))
                last_raw = (q.get('c') or q.get('price')) if is_ohlc_bar else (q.get('price') or q.get('c'))
                last_p = float(last_raw or 0)
                if last_p <= 0:
                    continue

                # OHLC extremes are only safe when the entire candle starts at/after the
                # trade/order lifecycle timestamp. Otherwise its high/low may predate entry
                # (or even order placement); fall back to the observed close/last price.
                bar_ts = 0
                if is_ohlc_bar:
                    raw_bar_ts = q.get('t') or q.get('timestamp') or q.get('time') or 0
                    try:
                        if isinstance(raw_bar_ts, str) and not raw_bar_ts.strip().replace('.', '', 1).isdigit():
                            dt = datetime.fromisoformat(raw_bar_ts.strip().replace('Z', '+00:00'))
                            if dt.tzinfo is None:
                                dt = dt.replace(tzinfo=timezone.utc)
                            bar_ts = int(dt.timestamp())
                        else:
                            bar_ts = int(float(raw_bar_ts or 0))
                        if bar_ts > 10_000_000_000:
                            bar_ts //= 1000
                    except (TypeError, ValueError, OverflowError):
                        bar_ts = 0
                lifecycle_ts = int(r.get('opened_at') or r.get('created_at') or 0)
                use_bar_extremes = is_ohlc_bar and bar_ts > 0 and (lifecycle_ts <= 0 or bar_ts >= lifecycle_ts)
                if use_bar_extremes:
                    hi_p = max(float(q.get('h') or q.get('high') or last_p), last_p)
                    lo_p = min(float(q.get('l') or q.get('low') or last_p), last_p)
                else:
                    hi_p = last_p
                    lo_p = last_p

                tid = int(r['id'])
                st = r['status']
                side = r['direction']
                ep = float(r['entry_price'])
                tp1 = float(r['tp1_price'] or 0)
                tp2 = float(r.get('tp2_price') or 0)
                tp = float(r['tp_price'] or 0)
                sl = float(r['sl_price'] or 0)
                tp1_done = int(r['tp1_hit'] or 0)
                tp2_done = int(r.get('tp2_hit') or 0)
                trail_pct = float(r.get('trail_pct') or 0)
                peak_p = float(r.get('peak_price') or 0)
                lev = max(1.0, float(r.get('leverage') or 1.0))
                rem = float(r['rem_share'] if r['rem_share'] is not None else 1.0)
                locked_rub = float(r['realized_part_rub'] or 0)
                dep = float(r['deposit_rub'] or DEFAULT_TRADE_DEPOSIT_RUB)
                has_3_stage = bool(tp2 > 0)

                just_entered = False
                if st == 'pending':
                    ref_p = peak_p  # placement reference price stored in peak_price while status == 'pending'
                    crossed_from_ref = (
                        (ref_p > ep and lo_p <= ep) or (0 < ref_p < ep and hi_p >= ep)
                    )
                    if (lo_p <= ep <= hi_p) or (abs(last_p - ep) / max(ep, 1e-9) <= 0.0015) or crossed_from_ref:
                        peak_p = last_p
                        db.execute(
                            "UPDATE terminal_trades SET status='active', opened_at=?, peak_price=?, updated_at=? WHERE id=? AND status='pending'",
                            (ts, peak_p, ts, tid),
                        )
                        st = 'active'
                        just_entered = True
                        events.append(dict(
                            r, status='active', opened_at=ts, peak_price=peak_p,
                            current_price=last_p, event='entered', limit_filled=True,
                        ))
                    elif ref_p <= 0:
                        # Seed placement reference price for legacy pending orders created without current_price
                        db.execute(
                            "UPDATE terminal_trades SET peak_price=?, updated_at=? WHERE id=? AND status='pending'",
                            (last_p, ts, tid),
                        )

                if st == 'active' and (is_ohlc_bar or not just_entered):
                    sl_hit_before = (sl > 0 and lo_p <= sl) if side == 'LONG' else (sl > 0 and hi_p >= sl)
                    tp1_hit_now = (
                        not sl_hit_before
                        and tp1 > 0
                        and not tp1_done
                        and ((hi_p >= tp1) if side == 'LONG' else (lo_p <= tp1))
                    )
                    if tp1_hit_now:
                        share1 = 0.4 if has_3_stage else 0.5
                        part_rub, _ = calc_trade_pnl(side, ep, tp1, dep * share1, leverage=lev)
                        tp1_done = 1
                        rem = round(max(0.0, rem - share1), 4)
                        locked_rub = round(locked_rub + part_rub, 2)
                        sl = ep  # Auto-Breakeven (БУ)!
                        db.execute(
                            '''UPDATE terminal_trades
                            SET tp1_hit=1, be_moved=1, sl_price=?, rem_share=?, realized_part_rub=?, updated_at=?
                            WHERE id=? AND status='active' ''',
                            (sl, rem, locked_rub, ts, tid),
                        )
                        events.append(dict(
                            r, tp1_hit=1, be_moved=1, sl_price=sl, rem_share=rem,
                            realized_part_rub=locked_rub, part_pnl_rub=part_rub, part_price=tp1, event='tp1',
                        ))

                    tp2_hit_now = (
                        not sl_hit_before
                        and tp2 > 0
                        and tp1_done
                        and not tp2_done
                        and rem > 0.01
                        and ((hi_p >= tp2) if side == 'LONG' else (lo_p <= tp2))
                    )
                    if tp2_hit_now:
                        share2 = min(rem, 0.3)
                        part2_rub, _ = calc_trade_pnl(side, ep, tp2, dep * share2, leverage=lev)
                        tp2_done = 1
                        rem = round(max(0.0, rem - share2), 4)
                        locked_rub = round(locked_rub + part2_rub, 2)
                        if tp1 > 0:
                            sl = max(sl, tp1) if side == 'LONG' else (min(sl, tp1) if sl > 0 else tp1)
                        db.execute(
                            '''UPDATE terminal_trades
                            SET tp2_hit=1, be_moved=1, sl_price=?, rem_share=?, realized_part_rub=?, updated_at=?
                            WHERE id=? AND status='active' ''',
                            (sl, rem, locked_rub, ts, tid),
                        )
                        events.append(dict(
                            r, tp1_hit=1, tp2_hit=1, be_moved=1, sl_price=sl, rem_share=rem,
                            realized_part_rub=locked_rub, part_pnl_rub=part2_rub, part_price=tp2, event='tp2',
                        ))

                    # Auto-Trailing Stop ratchet (monotonic: never loosens stop!)
                    if trail_pct > 0 and not sl_hit_before:
                        new_peak = peak_p
                        new_sl = sl
                        if side == 'LONG':
                            cand_peak = max(peak_p, ep, hi_p)
                            if cand_peak > ep * (1.0 + trail_pct / 200.0):
                                cand_sl = round(cand_peak * (1.0 - trail_pct / 100.0), 8)
                                if cand_sl > new_sl:
                                    new_sl = cand_sl
                            new_peak = cand_peak
                        else:
                            base_p = peak_p if peak_p > 0 else ep
                            cand_peak = min(base_p, ep, lo_p)
                            if cand_peak < ep * (1.0 - trail_pct / 200.0):
                                cand_sl = round(cand_peak * (1.0 + trail_pct / 100.0), 8)
                                if new_sl <= 0 or cand_sl < new_sl:
                                    new_sl = cand_sl
                            new_peak = cand_peak
                        if new_sl != sl or new_peak != peak_p:
                            sl = new_sl
                            peak_p = new_peak
                            be_now = 1 if ((side == 'LONG' and sl >= ep > 0) or (side == 'SHORT' and 0 < sl <= ep)) else int(r.get('be_moved') or 0)
                            db.execute(
                                'UPDATE terminal_trades SET sl_price=?, peak_price=?, be_moved=?, updated_at=? WHERE id=? AND status=\'active\'',
                                (sl, peak_p, be_now, ts, tid),
                            )

                    hit_status = None
                    exit_p = 0.0
                    if side == 'LONG':
                        sl_trig = sl_hit_before or (sl > 0 and last_p <= sl)
                        if sl_trig and not tp1_hit_now and not tp2_hit_now:
                            sl_tail_rub, _ = calc_trade_pnl(side, ep, sl, dep * rem, leverage=lev)
                            hit_status, exit_p = ('tp' if locked_rub + sl_tail_rub > 0 else 'sl'), sl
                        elif tp > 0 and hi_p >= tp and not sl_hit_before:
                            hit_status, exit_p = 'tp', tp
                    else:  # SHORT
                        sl_trig = sl_hit_before or (sl > 0 and last_p >= sl)
                        if sl_trig and not tp1_hit_now and not tp2_hit_now:
                            sl_tail_rub, _ = calc_trade_pnl(side, ep, sl, dep * rem, leverage=lev)
                            hit_status, exit_p = ('tp' if locked_rub + sl_tail_rub > 0 else 'sl'), sl
                        elif tp > 0 and lo_p <= tp and not sl_hit_before:
                            hit_status, exit_p = 'tp', tp

                    if hit_status:
                        tail_rub, _ = calc_trade_pnl(side, ep, exit_p, dep * rem, leverage=lev)
                        pnl_rub = round(locked_rub + tail_rub, 2)
                        pnl_pct = round((pnl_rub / dep) * 100.0, 3) if dep > 0 else 0.0
                        diag_txt = ''
                        if pnl_rub < 0:
                            diag_txt = build_fallback_loss_reason(
                                dict(r, close_price=exit_p, sl_price=sl, pnl_rub=pnl_rub, pnl_pct=pnl_pct),
                                q,
                            )
                        upd = db.execute(
                            '''UPDATE terminal_trades
                            SET status=?, rem_share=0, opened_at=CASE WHEN opened_at=0 THEN ? ELSE opened_at END,
                                closed_at=?, close_price=?, pnl_rub=?, pnl_pct=?, loss_reason=?, updated_at=?
                            WHERE id=? AND status='active' ''',
                            (hit_status, ts, ts, exit_p, pnl_rub, pnl_pct, diag_txt, ts, tid),
                        )
                        if upd.rowcount:
                            self._archive_setup_after_trade_close(db, r, ts)
                            ev_name = 'be_after_tp1' if (locked_rub > 0 and abs(exit_p - ep) <= 1e-9) else hit_status
                            events.append(dict(
                                r, status=hit_status, rem_share=0.0, closed_at=ts, close_price=exit_p,
                                pnl_rub=pnl_rub, pnl_pct=pnl_pct, loss_reason=diag_txt, event=ev_name,
                            ))
        return events

    @staticmethod
    def summarize_terminal_trades(
        trades: list[dict],
        quotes_map: dict[str, dict] | None = None,
        *,
        starting_balance_rub: float = OWNER_ACCOUNT_RUB,
        deposit_per_trade: float = DEFAULT_TRADE_DEPOSIT_RUB,
        is_demo: bool = False,
    ) -> dict:
        qmap = quotes_map or {}
        t_now = now()
        enriched = []
        wins = 0
        losses = 0
        realized_rub = 0.0
        floating_rub = 0.0
        long_rub = 0.0
        short_rub = 0.0
        total_fees_rub = 0.0
        net_realized_rub = 0.0
        net_floating_rub = 0.0
        net_long_rub = 0.0
        net_short_rub = 0.0
        active_cnt = 0
        pending_cnt = 0
        allocated_margin_rub = 0.0
        active_notional_rub = 0.0
        long_margin_rub = 0.0
        short_margin_rub = 0.0
        pending_reserved_rub = 0.0
        gross_win_sum = 0.0
        gross_loss_sum = 0.0
        net_win_sum = 0.0
        net_loss_sum = 0.0
        gross_wins = 0
        gross_losses = 0
        start_ref_bal = float(starting_balance_rub or (DEMO_DEFAULT_ACCOUNT_RUB if is_demo else OWNER_ACCOUNT_RUB))
        by_ticker_map: dict[str, dict] = {}
        by_tag_map: dict[str, dict] = {}
        by_session_map: dict[str, dict] = {
            'morning': {'key': 'morning', 'label': '🌅 Утро 07–12 МСК', 'trades': 0, 'wins': 0, 'gross_wins': 0, 'pnl_rub': 0.0, 'net_pnl_rub': 0.0},
            'main': {'key': 'main', 'label': '☀️ День 12–19 МСК', 'trades': 0, 'wins': 0, 'gross_wins': 0, 'pnl_rub': 0.0, 'net_pnl_rub': 0.0},
            'evening': {'key': 'evening', 'label': '🌙 Вечер 19–24 МСК', 'trades': 0, 'wins': 0, 'gross_wins': 0, 'pnl_rub': 0.0, 'net_pnl_rub': 0.0},
        }
        msk_day_start = ((t_now + 10800) // 86400) * 86400 - 10800
        today_net_rub = 0.0
        today_losses = 0

        for tr in trades:
            item = dict(tr)
            eff_tag = normalize_setup_tag(item.get('setup_tag') or '', item.get('title') or '', item.get('note') or '')
            item['setup_tag'] = eff_tag
            item['setup_tag_label'] = TRADE_SETUP_TAGS.get(eff_tag, '📌 Без тега')
            dep = float(item.get('deposit_rub') or DEFAULT_TRADE_DEPOSIT_RUB)
            lev = max(1.0, float(item.get('leverage') or 1.0))
            item['leverage'] = lev
            item['notional_rub'] = round(dep * lev, 2)
            ep = float(item.get('entry_price') or 0)
            tp1 = float(item.get('tp1_price') or 0)
            tp2 = float(item.get('tp2_price') or 0)
            tp = float(item.get('tp_price') or 0)
            sl = float(item.get('sl_price') or 0)
            rem = float(item.get('rem_share') if item.get('rem_share') is not None else 1.0)
            locked = float(item.get('realized_part_rub') or 0)
            f_bps = float(item.get('fee_bps') if item.get('fee_bps') is not None else DEFAULT_BROKER_FEE_BPS)
            c_day = float(item.get('carry_pct_day') if item.get('carry_pct_day') is not None else DEFAULT_SHORT_CARRY_DAY)
            side = item.get('direction') or 'LONG'

            if tp1 > 0 and tp2 > 0 and tp > 0:
                p1 = calc_trade_pnl(side, ep, tp1, dep * 0.4, leverage=lev)[0]
                p2 = calc_trade_pnl(side, ep, tp2, dep * 0.3, leverage=lev)[0]
                p3 = calc_trade_pnl(side, ep, tp, dep * 0.3, leverage=lev)[0]
                item['tp1_profit_rub'] = p1
                item['tp2_profit_rub'] = p2
                item['tp_profit_rub'] = round(p1 + p2 + p3, 2)
            elif tp1 > 0 and tp > 0:
                p1 = calc_trade_pnl(side, ep, tp1, dep * 0.5, leverage=lev)[0]
                p2 = calc_trade_pnl(side, ep, tp, dep * 0.5, leverage=lev)[0]
                item['tp1_profit_rub'] = p1
                item['tp2_profit_rub'] = 0.0
                item['tp_profit_rub'] = round(p1 + p2, 2)
            else:
                item['tp1_profit_rub'] = calc_trade_pnl(side, ep, tp1, dep * 0.5, leverage=lev)[0] if tp1 > 0 else 0.0
                item['tp2_profit_rub'] = 0.0
                item['tp_profit_rub'] = calc_trade_pnl(side, ep, tp, dep, leverage=lev)[0] if tp > 0 else 0.0
            item['sl_risk_rub'] = round(locked + calc_trade_pnl(side, ep, sl, dep * rem, leverage=lev)[0], 2) if sl > 0 else 0.0

            cur_p = float((qmap.get(item['symbol']) or {}).get('price') or 0)
            item['current_price'] = cur_p

            # Portfolio allocation & R:R metrics for transparent Author / Demo portfolio view
            eff_margin = round(dep * (rem if item.get('status') == 'active' else 1.0), 2)
            item['active_margin_rub'] = eff_margin
            item['portfolio_share_pct'] = round((eff_margin / max(start_ref_bal, 1.0)) * 100.0, 1)
            rr_val = 0.0
            if ep > 0 and tp > 0 and sl > 0:
                rew = abs(tp - ep)
                rsk = abs(ep - sl)
                if rsk > 1e-9:
                    rr_val = round(rew / rsk, 2)
            item['rr_ratio'] = rr_val
            ref_for_dist = cur_p if (item.get('status') == 'active' and cur_p > 0) else ep
            item['dist_to_tp_pct'] = round(((tp - ref_for_dist) / ref_for_dist) * 100.0 * (-1.0 if side == 'SHORT' else 1.0), 2) if (tp > 0 and ref_for_dist > 0) else 0.0
            item['dist_to_sl_pct'] = round(((sl - ref_for_dist) / ref_for_dist) * 100.0 * (-1.0 if side == 'SHORT' else 1.0), 2) if (sl > 0 and ref_for_dist > 0) else 0.0

            st = item.get('status')
            tkr = item['symbol'].partition(':')[2] or item['symbol']
            if st in {'tp', 'sl', 'closed'}:
                p_rub = float(item.get('pnl_rub') or 0)
                unfilled_order = st == 'closed' and int(item.get('opened_at') or 0) <= 0
                fee_info = (
                    {'total_fees_rub': 0.0, 'carry_rub': 0.0, 'days_held': 0}
                    if unfilled_order else calc_trade_fees_rub(
                        side, dep, int(item.get('opened_at') or 0), int(item.get('closed_at') or t_now),
                        f_bps, c_day, 1.0, leverage=lev,
                    )
                )
                f_rub = fee_info['total_fees_rub']
                net_p = round(p_rub - f_rub, 2)
                if net_p < 0 and not item.get('loss_reason'):
                    loss_trade = dict(item, pnl_rub=net_p, gross_pnl_rub=p_rub, net_live_pnl_rub=net_p)
                    item['loss_reason'] = build_fallback_loss_reason(loss_trade, qmap.get(item['symbol']))
                realized_rub += p_rub
                total_fees_rub += f_rub
                net_realized_rub += net_p
                if p_rub > 0:
                    gross_wins += 1
                    gross_win_sum += p_rub
                elif p_rub < 0:
                    gross_losses += 1
                    gross_loss_sum += abs(p_rub)
                if net_p > 0:
                    wins += 1
                    net_win_sum += net_p
                elif net_p < 0:
                    losses += 1
                    net_loss_sum += abs(net_p)
                if side == 'SHORT':
                    short_rub += p_rub
                    net_short_rub += net_p
                else:
                    long_rub += p_rub
                    net_long_rub += net_p
                tk_st = by_ticker_map.setdefault(tkr, {'ticker': tkr, 'trades': 0, 'wins': 0, 'gross_wins': 0, 'pnl_rub': 0.0, 'net_pnl_rub': 0.0})
                tk_st['trades'] += 1
                if net_p > 0:
                    tk_st['wins'] += 1
                if p_rub > 0:
                    tk_st['gross_wins'] += 1
                tk_st['pnl_rub'] = round(tk_st['pnl_rub'] + p_rub, 2)
                tk_st['net_pnl_rub'] = round(tk_st['net_pnl_rub'] + net_p, 2)

                # Strategy Tag analytics
                tg_key = eff_tag or 'untagged'
                tg_lbl = TRADE_SETUP_TAGS.get(eff_tag, '📌 Прочие входы')
                tg_st = by_tag_map.setdefault(tg_key, {'tag': tg_key, 'label': tg_lbl, 'trades': 0, 'wins': 0, 'gross_wins': 0, 'pnl_rub': 0.0, 'net_pnl_rub': 0.0})
                tg_st['trades'] += 1
                if net_p > 0:
                    tg_st['wins'] += 1
                if p_rub > 0:
                    tg_st['gross_wins'] += 1
                tg_st['pnl_rub'] = round(tg_st['pnl_rub'] + p_rub, 2)
                tg_st['net_pnl_rub'] = round(tg_st['net_pnl_rub'] + net_p, 2)

                # Moscow trading session breakdown
                entry_ts = int(item.get('opened_at') or item.get('created_at') or t_now)
                msk_hour = ((entry_ts + 10800) % 86400) // 3600
                sess_k = 'morning' if msk_hour < 12 else ('main' if msk_hour < 19 else 'evening')
                s_st = by_session_map[sess_k]
                s_st['trades'] += 1
                if net_p > 0:
                    s_st['wins'] += 1
                if p_rub > 0:
                    s_st['gross_wins'] += 1
                s_st['pnl_rub'] = round(s_st['pnl_rub'] + p_rub, 2)
                s_st['net_pnl_rub'] = round(s_st['net_pnl_rub'] + net_p, 2)

                # Daily loss / tilt tracking (MSK day)
                close_ts = int(item.get('closed_at') or item.get('updated_at') or 0)
                if close_ts >= msk_day_start:
                    today_net_rub = round(today_net_rub + net_p, 2)
                    if net_p < 0:
                        today_losses += 1

                item['fees_rub'] = f_rub
                item['carry_rub'] = fee_info['carry_rub']
                item['days_held'] = fee_info['days_held']
                item['live_pnl_rub'] = p_rub
                item['net_live_pnl_rub'] = net_p
                item['live_pnl_pct'] = float(item.get('pnl_pct') or 0)
                item['gross_live_pnl_pct'] = item['live_pnl_pct']
                item['net_live_pnl_pct'] = round((net_p / dep) * 100.0, 3) if dep > 0 else 0.0
            elif st == 'active':
                active_cnt += 1
                pos_margin = round(dep * rem, 2)
                allocated_margin_rub += pos_margin
                active_notional_rub += round(pos_margin * lev, 2)
                if side == 'SHORT':
                    short_margin_rub += pos_margin
                else:
                    long_margin_rub += pos_margin
                tail_live = calc_trade_pnl(side, ep, cur_p, dep * rem, leverage=lev)[0] if cur_p > 0 else 0.0
                lp_rub = round(locked + tail_live, 2)
                lp_pct = round((lp_rub / dep) * 100.0, 3) if dep > 0 else 0.0
                fee_info = calc_trade_fees_rub(side, dep, int(item.get('opened_at') or t_now), t_now, f_bps, c_day, 1.0 - rem, leverage=lev)
                f_rub = fee_info['total_fees_rub']
                net_lp = round(lp_rub - f_rub, 2)
                floating_rub += lp_rub
                total_fees_rub += f_rub
                net_floating_rub += net_lp
                if side == 'SHORT':
                    short_rub += lp_rub
                    net_short_rub += net_lp
                else:
                    long_rub += lp_rub
                    net_long_rub += net_lp
                item['fees_rub'] = f_rub
                item['carry_rub'] = fee_info['carry_rub']
                item['days_held'] = fee_info['days_held']
                item['live_pnl_rub'] = lp_rub
                item['net_live_pnl_rub'] = net_lp
                item['live_pnl_pct'] = lp_pct
                item['gross_live_pnl_pct'] = lp_pct
                item['net_live_pnl_pct'] = round((net_lp / dep) * 100.0, 3) if dep > 0 else 0.0
            else:
                pending_cnt += 1
                pending_reserved_rub += round(dep, 2)
                item['fees_rub'] = 0.0
                item['carry_rub'] = 0.0
                item['days_held'] = 0
                item['live_pnl_rub'] = 0.0
                item['net_live_pnl_rub'] = 0.0
                item['live_pnl_pct'] = 0.0
                item['gross_live_pnl_pct'] = 0.0
                item['net_live_pnl_pct'] = 0.0
            enriched.append(item)

        # Chronological Equity Curve & Max Drawdown (in RUB)
        closed_chrono = sorted(
            [x for x in enriched if x.get('status') in {'tp', 'sl', 'closed'}],
            key=lambda x: (int(x.get('closed_at') or x.get('updated_at') or 0), int(x['id'])),
        )
        equity_curve = [{'ts': 0, 'ticker': 'Старт', 'pnl_rub': 0.0, 'cum_rub': 0.0, 'cum_net_rub': 0.0}]
        cum_g = 0.0
        cum_n = 0.0
        peak_g = 0.0
        peak_n = 0.0
        gross_max_dd_rub = 0.0
        net_max_dd_rub = 0.0
        for ct in closed_chrono:
            cum_g = round(cum_g + float(ct.get('pnl_rub') or 0), 2)
            cum_n = round(cum_n + float(ct.get('net_live_pnl_rub') or 0), 2)
            peak_g = max(peak_g, cum_g)
            peak_n = max(peak_n, cum_n)
            gross_max_dd_rub = max(gross_max_dd_rub, peak_g - cum_g)
            net_max_dd_rub = max(net_max_dd_rub, peak_n - cum_n)
            equity_curve.append({
                'ts': int(ct.get('closed_at') or ct.get('updated_at') or 0),
                'ticker': ct['symbol'].partition(':')[2] or ct['symbol'],
                'direction': ct.get('direction') or 'LONG',
                'pnl_rub': float(ct.get('pnl_rub') or 0),
                'cum_rub': cum_g,
                'cum_net_rub': cum_n,
            })

        closed_cnt = len(closed_chrono)
        early_closed_cnt = sum(1 for x in closed_chrono if x.get('status') == 'closed')
        tp_closed_cnt = sum(1 for x in closed_chrono if x.get('status') == 'tp')
        sl_closed_cnt = sum(1 for x in closed_chrono if x.get('status') == 'sl')
        winrate = round((wins / closed_cnt) * 100.0, 1) if closed_cnt > 0 else 0.0
        gross_winrate = round((gross_wins / closed_cnt) * 100.0, 1) if closed_cnt > 0 else 0.0
        pf = round(net_win_sum / net_loss_sum, 2) if net_loss_sum > 0 else (99.9 if net_win_sum > 0 else 0.0)
        gross_pf = round(gross_win_sum / gross_loss_sum, 2) if gross_loss_sum > 0 else (99.9 if gross_win_sum > 0 else 0.0)
        avg_win = round(net_win_sum / wins, 2) if wins > 0 else 0.0
        avg_loss = round(-net_loss_sum / losses, 2) if losses > 0 else 0.0
        gross_avg_win = round(gross_win_sum / gross_wins, 2) if gross_wins > 0 else 0.0
        gross_avg_loss = round(-gross_loss_sum / gross_losses, 2) if gross_losses > 0 else 0.0
        top_tickers = sorted(by_ticker_map.values(), key=lambda x: x['pnl_rub'], reverse=True)[:6]
        top_tickers_net = sorted(by_ticker_map.values(), key=lambda x: x['net_pnl_rub'], reverse=True)[:6]

        for tg_st in by_tag_map.values():
            tg_st['winrate_pct'] = round((tg_st['wins'] / tg_st['trades']) * 100.0, 1) if tg_st['trades'] > 0 else 0.0
        by_tag = sorted(by_tag_map.values(), key=lambda x: x['net_pnl_rub'], reverse=True)

        by_session = []
        for s_k in ('morning', 'main', 'evening'):
            s_st = dict(by_session_map[s_k])
            s_st['net_winrate_pct'] = round((s_st['wins'] / s_st['trades']) * 100.0, 1) if s_st['trades'] > 0 else 0.0
            s_st['gross_winrate_pct'] = round((s_st['gross_wins'] / s_st['trades']) * 100.0, 1) if s_st['trades'] > 0 else 0.0
            s_st['winrate_pct'] = s_st['net_winrate_pct']
            by_session.append(s_st)

        loss_streak = 0
        for ct in reversed(closed_chrono):
            result_pnl = ct.get('net_live_pnl_rub')
            if result_pnl is None:
                result_pnl = ct.get('pnl_rub')
            if float(result_pnl or 0) < 0:
                loss_streak += 1
            else:
                break
        start_bal = round(float(starting_balance_rub or (DEMO_DEFAULT_ACCOUNT_RUB if is_demo else OWNER_ACCOUNT_RUB)), 2)
        dep_default = round(float(deposit_per_trade or DEFAULT_TRADE_DEPOSIT_RUB), 2)
        daily_limit_rub = -max(3_000.0, round(start_bal * 0.03, 0)) if is_demo else -150_000.0
        tilt_reasons = []
        if loss_streak >= 2:
            tilt_reasons.append(f'{loss_streak} стопа подряд')
        if today_net_rub <= daily_limit_rub:
            tilt_reasons.append(f'дневной минус {round(today_net_rub):,} ₽'.replace(',', ' '))
        tilt_guard = {
            'triggered': bool(tilt_reasons),
            'loss_streak': loss_streak,
            'today_net_rub': round(today_net_rub, 2),
            'today_losses': today_losses,
            'daily_limit_rub': daily_limit_rub,
            'reason': ' · '.join(tilt_reasons),
        }

        settled_bal = round(start_bal + net_realized_rub, 2)
        cur_eq = round(start_bal + net_realized_rub + net_floating_rub, 2)
        alloc_m = round(allocated_margin_rub, 2)
        pend_m = round(pending_reserved_rub, 2)
        # Mark-to-market losses reduce usable cross-margin immediately; positive unrealized
        # PnL also contributes to equity, while pending orders reserve their margin separately.
        free_cash = round(max(0.0, cur_eq - alloc_m), 2)
        free_after_pending = round(max(0.0, free_cash - pend_m), 2)
        util_pct = round((alloc_m / max(cur_eq, 1.0)) * 100.0, 1)
        tot_ret_pct = round(((cur_eq - start_bal) / max(start_bal, 1.0)) * 100.0, 2)
        real_ret_pct = round((net_realized_rub / max(start_bal, 1.0)) * 100.0, 2)

        return {
            'is_demo': bool(is_demo),
            'starting_balance_rub': start_bal,
            'current_balance_rub': settled_bal,
            'current_equity_rub': cur_eq,
            'free_cash_rub': free_cash,
            'free_after_pending_rub': free_after_pending,
            'allocated_margin_rub': alloc_m,
            'active_notional_rub': round(active_notional_rub, 2),
            'long_margin_rub': round(long_margin_rub, 2),
            'short_margin_rub': round(short_margin_rub, 2),
            'pending_reserved_rub': pend_m,
            'utilization_pct': util_pct,
            'total_return_pct': tot_ret_pct,
            'realized_return_pct': real_ret_pct,
            'deposit_per_trade': dep_default,
            'closed_count': closed_cnt,
            'early_closed_count': early_closed_cnt,
            'tp_closed_count': tp_closed_cnt,
            'sl_closed_count': sl_closed_cnt,
            'wins': wins,
            'losses': losses,
            'winrate_pct': winrate,
            'net_wins': wins,
            'net_losses': losses,
            'net_winrate_pct': winrate,
            'gross_wins': gross_wins,
            'gross_losses': gross_losses,
            'gross_winrate_pct': gross_winrate,
            'profit_factor': pf,
            'net_profit_factor': pf,
            'gross_profit_factor': gross_pf,
            'max_drawdown_rub': round(net_max_dd_rub, 2),
            'net_max_drawdown_rub': round(net_max_dd_rub, 2),
            'gross_max_drawdown_rub': round(gross_max_dd_rub, 2),
            'avg_win_rub': avg_win,
            'avg_loss_rub': avg_loss,
            'gross_avg_win_rub': gross_avg_win,
            'gross_avg_loss_rub': gross_avg_loss,
            'active_count': active_cnt,
            'pending_count': pending_cnt,
            'realized_pnl_rub': round(realized_rub, 2),
            'floating_pnl_rub': round(floating_rub, 2),
            'total_pnl_rub': round(realized_rub + floating_rub, 2),
            'long_pnl_rub': round(long_rub, 2),
            'short_pnl_rub': round(short_rub, 2),
            'total_fees_rub': round(total_fees_rub, 2),
            'net_realized_pnl_rub': round(net_realized_rub, 2),
            'net_floating_pnl_rub': round(net_floating_rub, 2),
            'net_total_pnl_rub': round(net_realized_rub + net_floating_rub, 2),
            'net_long_pnl_rub': round(net_long_rub, 2),
            'net_short_pnl_rub': round(net_short_rub, 2),
            'equity_curve': equity_curve,
            'by_ticker': top_tickers,
            'by_ticker_net': top_tickers_net,
            'by_tag': by_tag,
            'by_session': by_session,
            'tilt_guard': tilt_guard,
            'trades': enriched,
        }

    # --- Monthly Demo Tournament (Owner-Toggleable ON / OFF) ---
    def is_demo_tournament_enabled(self) -> bool:
        return self.get('demo_tournament_enabled', '1') == '1'

    def set_demo_tournament_enabled(self, enabled: bool) -> bool:
        self.set('demo_tournament_enabled', '1' if enabled else '0')
        return bool(enabled)

    def get_demo_tournament_leaderboard(self, at=None, limit: int = 30) -> dict:
        ts = now() if at is None else int(at)
        msk_tz = timezone(timedelta(hours=3))
        dt_m = datetime.fromtimestamp(ts, msk_tz)
        month_start_dt = datetime(dt_m.year, dt_m.month, 1, 0, 0, 0, tzinfo=msk_tz)
        month_start_ts = int(month_start_dt.timestamp())
        month_label = f'{dt_m.year:04d}-{dt_m.month:02d}'
        ru_months = (
            '', 'Январь', 'Февраль', 'Март', 'Апрель', 'Май', 'Июнь',
            'Июль', 'Август', 'Сентябрь', 'Октябрь', 'Ноябрь', 'Декабрь',
        )
        period_title = f'{ru_months[dt_m.month]} {dt_m.year}'

        enabled = self.is_demo_tournament_enabled()
        if not enabled:
            return {
                'enabled': False,
                'month': month_label,
                'period_title': period_title,
                'participants': 0,
                'leaders': [],
            }

        closed_rows = self.all(
            '''SELECT * FROM terminal_trades
            WHERE is_demo=1 AND status IN ('tp', 'sl', 'closed') AND closed_at >= ?
            ORDER BY closed_at ASC, id ASC''',
            month_start_ts,
        )
        by_uid: dict[int, list[dict]] = {}
        for r in closed_rows:
            by_uid.setdefault(int(r['author_id']), []).append(dict(r))

        acc_rows = self.all('SELECT uid, starting_balance_rub FROM terminal_demo_accounts')
        acc_map = {int(r['uid']): float(r['starting_balance_rub'] or DEMO_DEFAULT_ACCOUNT_RUB) for r in acc_rows}

        prof_rows = self.all('SELECT uid, username, full_name FROM user_profiles')
        prof_map = {int(r['uid']): dict(r) for r in prof_rows}

        leaders = []
        for u_id, u_trades in by_uid.items():
            start_bal = max(DEMO_MIN_ACCOUNT_RUB, acc_map.get(u_id, DEMO_DEFAULT_ACCOUNT_RUB))
            s = self.summarize_terminal_trades(
                u_trades, starting_balance_rub=start_bal, is_demo=True,
            )
            if s['closed_count'] <= 0:
                continue
            ret_pct = round((s['net_realized_pnl_rub'] / start_bal) * 100.0, 2)
            dd_pct = round((s['max_drawdown_rub'] / start_bal) * 100.0, 2)
            pr = prof_map.get(u_id) or {}
            uname = str(pr.get('username') or '').strip()
            fname = str(pr.get('full_name') or '').strip()
            if uname:
                disp = f'@{uname[:3]}***{uname[-1:]}' if len(uname) > 4 else f'@{uname[:2]}**'
            elif fname:
                disp = fname.split()[0][:14]
            else:
                disp = f'Трейдер #{str(u_id)[-4:]}'
            leaders.append({
                'uid': u_id,
                'display_name': disp,
                'masked_name': disp,
                'trades_count': s['closed_count'],
                'wins': s['wins'],
                'losses': s['losses'],
                'winrate_pct': s['winrate_pct'],
                'profit_factor': s['profit_factor'],
                'starting_balance_rub': start_bal,
                'net_pnl_rub': s['net_realized_pnl_rub'],
                'return_pct': ret_pct,
                'roi_pct': ret_pct,
                'max_dd_pct': dd_pct,
            })

        leaders.sort(key=lambda x: (x['return_pct'], x['profit_factor'], -x['max_dd_pct']), reverse=True)
        for idx, row in enumerate(leaders, start=1):
            row['rank'] = idx
        top_leaders = leaders[:max(1, int(limit))]
        return {
            'enabled': True,
            'month': month_label,
            'period_title': period_title,
            'participants': len(leaders),
            'leaders': top_leaders,
            'items': top_leaders,
        }

    def demo_weekly_digest_summaries(self, days: int = 7, at=None) -> list[dict]:
        """Personal Friday Demo trading summaries for subscribers with >=1 closed Demo trade in the period."""
        ts = now() if at is None else int(at)
        cutoff = ts - max(1, int(days)) * 86400
        rows = self.all(
            '''SELECT * FROM terminal_trades
            WHERE is_demo=1 AND status IN ('tp', 'sl', 'closed') AND closed_at >= ?
            ORDER BY closed_at ASC, id ASC''',
            cutoff,
        )
        if not rows:
            return []
        by_uid: dict[int, list[dict]] = {}
        for r in rows:
            by_uid.setdefault(int(r['author_id']), []).append(dict(r))

        tourn = self.get_demo_tournament_leaderboard(at=ts, limit=500)
        rank_map = {int(x['uid']): int(x['rank']) for x in tourn.get('leaders') or []}
        out = []
        for u_id, u_trades in by_uid.items():
            acc = self.get_demo_account(u_id)
            start_bal = float(acc['starting_balance_rub'])
            s = self.summarize_terminal_trades(
                u_trades, starting_balance_rub=start_bal, is_demo=True,
            )
            all_u_trades = self.list_terminal_trades(None, demo_uid=u_id)
            full_s = self.summarize_terminal_trades(
                all_u_trades, starting_balance_rub=start_bal, is_demo=True,
            )
            best_tr = max(
                s['trades'],
                key=lambda x: float(x.get('net_live_pnl_rub') if x.get('net_live_pnl_rub') is not None else -1e12),
                default=None,
            )
            worst_loss = min(
                (x for x in s['trades'] if float(x.get('net_live_pnl_rub') or 0) < 0),
                key=lambda x: float(x.get('net_live_pnl_rub') or 0),
                default=None,
            )
            ret_pct = round((s['net_realized_pnl_rub'] / max(1.0, start_bal)) * 100.0, 2)
            out.append({
                'uid': u_id,
                'closed_count': s['closed_count'],
                'wins': s['wins'],
                'losses': s['losses'],
                'winrate_pct': s['winrate_pct'],
                'net_pnl_rub': s['net_realized_pnl_rub'],
                'week_pnl_rub': s['net_realized_pnl_rub'],
                'return_pct': ret_pct,
                'roi_pct': ret_pct,
                'balance_rub': float(full_s.get('current_balance_rub') or start_bal),
                'best_trade': best_tr,
                'worst_trade': worst_loss,
                'worst_loss_reason': (worst_loss.get('loss_reason') or '') if worst_loss else '',
                'tournament_rank': rank_map.get(u_id),
                'tournament_enabled': bool(tourn.get('enabled')),
            })
        return out

    @staticmethod
    def export_trades_xlsx_bytes(summary: dict, title_label: str = 'ClubView @TradingGuru') -> bytes:
        """Build a styled native Excel (.xlsx) workbook of the Trade Journal + Account Summary."""
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill

        wb = Workbook()
        ws_sum = wb.active
        ws_sum.title = 'Сводка счёта'
        hdr_fill = PatternFill('solid', fgColor='1E222D')
        hdr_font = Font(bold=True, color='FFFFFF', size=11)
        pos_font = Font(bold=True, color='089981')
        neg_font = Font(bold=True, color='F23645')

        ws_sum.append([f'Дневник сделок · {title_label}', ''])
        ws_sum['A1'].font = Font(bold=True, size=13, color='FFFFFF')
        ws_sum['A1'].fill = hdr_fill
        ws_sum['B1'].fill = hdr_fill
        metrics = [
            ('Режим счёта', 'Демо-счёт подписчика' if summary.get('is_demo') else 'Счёт Автора (20 млн ₽)'),
            ('Стартовый баланс, ₽', round(float(summary.get('starting_balance_rub') or 0), 2)),
            ('Текущий баланс, ₽', round(float(summary.get('current_balance_rub') or 0), 2)),
            ('Эквити с открытыми, ₽', round(float(summary.get('current_equity_rub') or 0), 2)),
            ('Валовый реализованный PnL, ₽', round(float(summary.get('realized_pnl_rub') or 0), 2)),
            ('Чистый реализованный PnL, ₽', round(float(summary.get('net_realized_pnl_rub') or 0), 2)),
            ('Комиссии и перенос, ₽', round(float(summary.get('total_fees_rub') or 0), 2)),
            ('Закрытых сделок', int(summary.get('closed_count') or 0)),
            ('Плюсовых / минусовых чистыми', f"{summary.get('net_wins', summary.get('wins', 0))} / {summary.get('net_losses', summary.get('losses', 0))}"),
            ('Плюсовых / минусовых брутто', f"{summary.get('gross_wins', 0)} / {summary.get('gross_losses', 0)}"),
            ('Винрейт чистыми, %', float(summary.get('net_winrate_pct', summary.get('winrate_pct', 0)) or 0)),
            ('Винрейт брутто, %', float(summary.get('gross_winrate_pct') or 0)),
            ('Профит-фактор чистыми', float(summary.get('net_profit_factor', summary.get('profit_factor', 0)) or 0)),
            ('Профит-фактор брутто', float(summary.get('gross_profit_factor') or 0)),
            ('Макс. просадка чистыми, ₽', round(float(summary.get('net_max_drawdown_rub', summary.get('max_drawdown_rub', 0)) or 0), 2)),
            ('Макс. просадка брутто, ₽', round(float(summary.get('gross_max_drawdown_rub') or 0), 2)),
        ]
        for k, v in metrics:
            ws_sum.append([k, v])
        ws_sum.column_dimensions['A'].width = 32
        ws_sum.column_dimensions['B'].width = 28

        ws = wb.create_sheet('Журнал сделок')
        cols = [
            'ID', 'Дата (МСК)', 'Тикер', 'ТФ', 'Сторона', 'Плечо', 'Маржа ₽', 'Объём позиции ₽',
            'Вход', 'TP1', 'TP2', 'TP3 (Финал)', 'Стоп SL', 'Трейлинг %', 'Выход / Текущая',
            'Статус', 'Грязный PnL ₽', 'Комиссия ₽', 'Чистый PnL ₽', 'Чистая доходность %',
            'Стратегия', 'Комментарий / Разбор причины убытка',
        ]
        ws.append(cols)
        for col_idx in range(1, len(cols) + 1):
            c = ws.cell(row=1, column=col_idx)
            c.fill = hdr_fill
            c.font = hdr_font
            c.alignment = Alignment(horizontal='center', vertical='center')
        ws.freeze_panes = 'A2'

        msk_tz = timezone(timedelta(hours=3))
        status_ru = {'active': 'В рынке', 'pending': 'Лимитка', 'tp': 'Тейк ✅', 'sl': 'Стоп 🛡', 'closed': 'По рынку'}
        for tr in summary.get('trades') or []:
            ts_ref = int(tr.get('closed_at') or tr.get('opened_at') or tr.get('created_at') or 0)
            dt_str = datetime.fromtimestamp(ts_ref, msk_tz).strftime('%Y-%m-%d %H:%M') if ts_ref > 0 else '—'
            lev_v = float(tr.get('leverage') or 1.0)
            dep_v = float(tr.get('deposit_rub') or 0)
            net_v = float(tr.get('net_live_pnl_rub') or 0)
            gross_v = float(tr.get('live_pnl_rub') or 0)
            pct_v = float(tr.get('net_live_pnl_pct') if tr.get('net_live_pnl_pct') is not None else tr.get('live_pnl_pct') or 0)
            tkr_short = (tr.get('symbol') or '').partition(':')[2] or (tr.get('symbol') or '')
            default_t = f"{tr.get('direction') or 'LONG'} {tkr_short}".strip()
            raw_title = str(tr.get('title') or '').strip()
            user_title = raw_title if (raw_title and raw_title != default_t) else ''
            diag_or_note = ' | '.join(
                p for p in [user_title, str(tr.get('note') or '').strip(), str(tr.get('loss_reason') or '').strip()] if p
            )
            ws.append([
                int(tr.get('id') or 0),
                dt_str,
                tr.get('symbol') or '',
                tr.get('timeframe') or '1H',
                tr.get('direction') or 'LONG',
                f'x{lev_v:g}',
                round(dep_v, 2),
                round(dep_v * lev_v, 2),
                float(tr.get('entry_price') or 0),
                float(tr.get('tp1_price') or 0) or None,
                float(tr.get('tp2_price') or 0) or None,
                float(tr.get('tp_price') or 0) or None,
                float(tr.get('sl_price') or 0) or None,
                float(tr.get('trail_pct') or 0) or None,
                float(tr.get('close_price') or tr.get('current_price') or 0) or None,
                status_ru.get(str(tr.get('status') or ''), str(tr.get('status') or '')),
                round(gross_v, 2),
                round(float(tr.get('fees_rub') or 0), 2),
                round(net_v, 2),
                round(pct_v, 2),
                tr.get('setup_tag_label') or '',
                diag_or_note,
            ])
            r_idx = ws.max_row
            pnl_cell = ws.cell(row=r_idx, column=19)
            if net_v > 0:
                pnl_cell.font = pos_font
            elif net_v < 0:
                pnl_cell.font = neg_font

        widths = [7, 18, 16, 6, 9, 8, 14, 16, 12, 12, 12, 12, 12, 11, 14, 11, 15, 13, 15, 13, 18, 54]
        for idx_w, w_val in enumerate(widths, start=1):
            col_letter = ws.cell(row=1, column=idx_w).column_letter
            ws.column_dimensions[col_letter].width = w_val

        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()

    # ── Wave 23: Manual Referral Code Binding, Open-Trade Club Broadcast & Neon/Render Quota Telemetry ──

    @staticmethod
    def _mask_dsn_hint(url: str) -> str:
        raw = str(url or '').strip()
        if not raw:
            return ''
        try:
            sp = urlsplit(raw)
            host = (sp.hostname or '').strip()
            db_name = (sp.path or '').strip('/').split('/')[0]
            if host:
                short_host = host.split('.')[0]
                if len(short_host) > 18:
                    short_host = short_host[:15] + '…'
                return f'{short_host}/{db_name}' if db_name else short_host
            return db_name or 'db'
        except Exception:
            return 'db'

    @staticmethod
    def _parse_inviter_code(raw_code: str) -> int | None:
        s = str(raw_code or '').strip()
        if not s:
            return None
        if 'start=' in s:
            try:
                qs = parse_qs(urlsplit(s).query)
                start_val = (qs.get('start') or [''])[0].strip()
                if start_val:
                    s = start_val
            except Exception:
                pass
        if s.lower().startswith('/ref'):
            s = s[4:].strip()
        if s.lower().startswith('ref_'):
            s = s[4:].strip()
        elif s.lower().startswith('ref-'):
            s = s[4:].strip()
        s = s.strip()
        if s.isdecimal() and 1 <= len(s) <= 18:
            val = int(s)
            return val if val > 0 else None
        return None

    def get_bound_referrer(self, uid: int) -> dict | None:
        row = self.one('SELECT * FROM referrals WHERE uid=?', int(uid))
        return dict(row) if row else None

    def bind_referral_code(self, uid: int, raw_code: str, at=None) -> tuple[str, dict | None]:
        """Bind a friend's referral code manually (`1714890961`, `ref_1714890961`, or full `?start=ref_...` URL)."""
        ts = now() if at is None else int(at)
        uid_i = int(uid)
        inviter_id = self._parse_inviter_code(raw_code)
        if not inviter_id:
            return ('invalid', None)
        if inviter_id == uid_i:
            return ('self', None)
        with self.connection() as db:
            inv_exists = db.execute(
                'SELECT 1 FROM users WHERE id=? UNION SELECT 1 FROM user_profiles WHERE uid=? UNION SELECT 1 FROM memberships WHERE uid=? LIMIT 1',
                (inviter_id, inviter_id, inviter_id),
            ).fetchone()
            if not inv_exists:
                return ('not_found', None)
            existing = db.execute('SELECT * FROM referrals WHERE uid=?', (uid_i,)).fetchone()
            if existing:
                ex_inv = int(existing['inviter_id'])
                if ex_inv == inviter_id:
                    return ('already_same', {'inviter_id': ex_inv})
                return ('already_bound', {'inviter_id': ex_inv})
            if db.execute('SELECT 1 FROM memberships WHERE uid=?', (uid_i,)).fetchone():
                return ('already_member', None)
            if db.execute('SELECT 1 FROM payments p JOIN orders o ON o.token=p.token WHERE o.uid=? LIMIT 1', (uid_i,)).fetchone():
                return ('already_member', None)
            db.execute(
                'INSERT INTO users(id, first_seen, last_start, starts) VALUES (?, ?, ?, 1) ON CONFLICT(id) DO NOTHING',
                (uid_i, ts, ts),
            )
            cur = db.execute(
                'INSERT INTO referrals(uid, inviter_id, rewarded_days, created_at) VALUES (?, ?, 0, ?) ON CONFLICT(uid) DO NOTHING',
                (uid_i, inviter_id, ts),
            )
            if not cur.rowcount:
                return ('already_bound', None)
            r_days = db.execute("SELECT value FROM settings WHERE key='referral_days'").fetchone()
            raw_d = str(r_days['value']) if r_days else '7'
            bonus_days = int(raw_d) if raw_d.isdecimal() else 7
            return ('ok', {'inviter_id': inviter_id, 'bonus_days': bonus_days})

    def set_terminal_trade_club_publish(
        self,
        trade_id: int,
        *,
        setup_id: int | None = None,
        title: str | None = None,
        note: str | None = None,
        notify_club: bool = True,
        at=None,
    ) -> dict | None:
        """Enable club visibility/notifications on an already-opened Author trade and optionally update its setup/title/note."""
        ts = now() if at is None else int(at)
        tid = int(trade_id)
        with self.connection() as db:
            row = db.execute('SELECT * FROM terminal_trades WHERE id=?', (tid,)).fetchone()
            if not row:
                return None
            new_sid = int(setup_id) if (setup_id is not None and int(setup_id) > 0) else int(row['setup_id'] or 0)
            new_title = str(title).strip()[:160] if (title is not None and str(title).strip()) else str(row['title'] or '')
            new_note = str(note).strip()[:1200] if (note is not None and str(note).strip()) else str(row['note'] or '')
            new_notify = 1 if notify_club else 0
            db.execute(
                'UPDATE terminal_trades SET setup_id=?, title=?, note=?, notify_club=?, updated_at=? WHERE id=?',
                (new_sid, new_title, new_note, new_notify, ts, tid),
            )
            updated = db.execute('SELECT * FROM terminal_trades WHERE id=?', (tid,)).fetchone()
            return dict(updated) if updated else None

    def add_outbound_bandwidth_bytes(self, nbytes: int, at=None) -> int:
        delta = max(0, int(nbytes or 0))
        ts = now() if at is None else int(at)
        ym = datetime.fromtimestamp(ts, tz=timezone.utc).strftime('%Y-%m')
        key = f'render_bw_{ym}'
        cur_raw = self.get(key, '0') or '0'
        cur_val = int(cur_raw) if str(cur_raw).isdecimal() else 0
        new_val = cur_val + delta
        if delta > 0:
            self.set(key, str(new_val))
        return new_val

    def _single_node_storage_metrics(self) -> dict:
        used_bytes = 0
        hint = getattr(self, '_dsn_hint', '') or ''
        engine = 'neon_pg' if hasattr(self, 'pool') else 'sqlite'
        cvd_rows = 0
        cache_rows = 0
        try:
            if hasattr(self, 'pool'):
                r = self.one('SELECT pg_database_size(current_database()) AS sz, current_database() AS db_name')
                used_bytes = int((r or {}).get('sz') or 0)
                if not hint and r and r.get('db_name'):
                    hint = str(r['db_name'])
            else:
                p_str = str(getattr(self, 'path', '') or '')
                if p_str and p_str != ':memory:':
                    hint = hint or os.path.basename(p_str)
                    for sfx in ('', '-wal', '-shm'):
                        fp = p_str + sfx
                        if os.path.exists(fp):
                            used_bytes += os.path.getsize(fp)
                else:
                    r_p = self.one('SELECT page_count * page_size AS sz FROM pragma_page_count(), pragma_page_size()')
                    used_bytes = int((r_p or {}).get('sz') or 0)
                    hint = hint or 'memory'
            rc = self.one(
                'SELECT '
                '(SELECT COUNT(*) FROM terminal_cvd_bars) AS cvd_cnt, '
                '(SELECT COUNT(*) FROM terminal_market_cache) AS cache_cnt'
            )
            if rc:
                cvd_rows = int(rc.get('cvd_cnt') or 0)
                cache_rows = int(rc.get('cache_cnt') or 0)
        except Exception:
            pass
        return {
            'engine': engine,
            'host_hint': hint or ('neondb' if engine == 'neon_pg' else 'sqlite'),
            'used_bytes': max(0, used_bytes),
            'cvd_rows': cvd_rows,
            'cache_rows': cache_rows,
        }

    @staticmethod
    def _collect_render_runtime_metrics(bw_bytes_month: int = 0) -> dict:
        # 1. Container RAM (cgroup v2 / v1 -> Render Free 512 MB default cap if uncapped host)
        ram_limit_bytes = 0
        ram_used_bytes = 0
        for lim_path in ('/sys/fs/cgroup/memory.max', '/sys/fs/cgroup/memory/memory.limit_in_bytes'):
            if os.path.exists(lim_path):
                try:
                    with open(lim_path, encoding='utf-8') as metrics_file:
                        raw = metrics_file.read().strip()
                    if raw.isdecimal():
                        val = int(raw)
                        if 32 * 1024 * 1024 <= val <= 64 * 1024**3:
                            ram_limit_bytes = val
                            break
                except Exception:
                    pass
        for cur_path in ('/sys/fs/cgroup/memory.current', '/sys/fs/cgroup/memory/memory.usage_in_bytes'):
            if os.path.exists(cur_path):
                try:
                    with open(cur_path, encoding='utf-8') as metrics_file:
                        raw = metrics_file.read().strip()
                    if raw.isdecimal():
                        ram_used_bytes = int(raw)
                        break
                except Exception:
                    pass
        if ram_used_bytes <= 0 and os.path.exists('/proc/self/status'):
            try:
                with open('/proc/self/status', encoding='utf-8') as status_file:
                    for line in status_file:
                        if line.startswith('VmRSS:'):
                            parts = line.split()
                            if len(parts) >= 2 and parts[1].isdecimal():
                                ram_used_bytes = int(parts[1]) * 1024
                            break
            except Exception:
                pass
        env_ram_mb = os.getenv('RENDER_RAM_LIMIT_MB', '').strip()
        if env_ram_mb:
            try:
                ram_limit_bytes = int(float(env_ram_mb) * 1024 * 1024)
            except ValueError:
                pass
        if ram_limit_bytes <= 0:
            # Render Free Plan default RAM is 512 MB; if running on a larger VM without cgroup cap, fall back cleanly
            ram_limit_bytes = 512 * 1024 * 1024
            if ram_used_bytes > ram_limit_bytes:
                ram_limit_bytes = max(1024 * 1024 * 1024, int(ram_used_bytes * 2))

        ram_used_mb = round(ram_used_bytes / (1024 * 1024), 1)
        ram_limit_mb = round(ram_limit_bytes / (1024 * 1024), 1)
        ram_free_mb = round(max(0.0, ram_limit_mb - ram_used_mb), 1)
        ram_used_pct = round(min(100.0, (ram_used_mb / max(ram_limit_mb, 1.0)) * 100.0), 1)
        ram_free_pct = round(max(0.0, 100.0 - ram_used_pct), 1)

        # 2. Container Ephemeral Disk Space
        disk_total_mb = 0.0
        disk_used_mb = 0.0
        disk_free_mb = 0.0
        try:
            du = shutil.disk_usage('/')
            disk_total_mb = round(du.total / (1024 * 1024), 1)
            disk_used_mb = round(du.used / (1024 * 1024), 1)
            disk_free_mb = round(du.free / (1024 * 1024), 1)
        except Exception:
            pass

        # 3. Render Monthly Outbound Bandwidth Quota (Render Free Tier = 100 GB / month)
        bw_limit_gb = 100.0
        raw_bw_env = os.getenv('RENDER_BANDWIDTH_LIMIT_GB', '').strip()
        if raw_bw_env:
            try:
                bw_limit_gb = max(1.0, float(raw_bw_env))
            except ValueError:
                pass
        bw_used_mb = round(max(0, int(bw_bytes_month)) / (1024 * 1024), 2)
        bw_used_gb = round(bw_used_mb / 1024.0, 3)
        bw_free_gb = round(max(0.0, bw_limit_gb - bw_used_gb), 2)
        bw_used_pct = round(min(100.0, (bw_used_gb / max(bw_limit_gb, 0.001)) * 100.0), 2)
        bw_free_pct = round(max(0.0, 100.0 - bw_used_pct), 2)

        is_render = bool(os.getenv('RENDER') or os.getenv('RENDER_EXTERNAL_URL') or os.getenv('RENDER_SERVICE_ID'))
        svc_name = (os.getenv('RENDER_SERVICE_NAME') or '').strip() or ('Render Web Service' if is_render else 'Сервер приложения')
        uptime_min = max(0, int((time.time() - _PROCESS_BOOT_TS) // 60))
        return {
            'is_render': is_render,
            'service_name': svc_name,
            'instance_id': (os.getenv('RENDER_INSTANCE_ID') or '')[:12],
            'git_commit': (os.getenv('RENDER_GIT_COMMIT') or '')[:7],
            'uptime_min': uptime_min,
            'ram_used_mb': ram_used_mb,
            'ram_limit_mb': ram_limit_mb,
            'ram_free_mb': ram_free_mb,
            'ram_used_pct': ram_used_pct,
            'ram_free_pct': ram_free_pct,
            'disk_total_mb': disk_total_mb,
            'disk_used_mb': disk_used_mb,
            'disk_free_mb': disk_free_mb,
            'disk_free_gb': round(disk_free_mb / 1024.0, 2),
            'bw_used_bytes': max(0, int(bw_bytes_month)),
            'bw_used_mb': bw_used_mb,
            'bw_used_gb': bw_used_gb,
            'bw_limit_gb': bw_limit_gb,
            'bw_free_gb': bw_free_gb,
            'bw_used_pct': bw_used_pct,
            'bw_free_pct': bw_free_pct,
        }

    def get_storage_quota_report(self, default_quota_mb: float = 0.0, at=None) -> dict:
        """Return remaining free storage across ALL attached Neon accounts (#1..#N) plus Render RAM/Disk/Bandwidth."""
        ts = now() if at is None else int(at)
        base_quota = float(default_quota_mb or 0.0)
        if base_quota <= 0:
            raw_q = os.getenv('NEON_QUOTA_MB', '').strip()
            try:
                base_quota = float(raw_q) if raw_q else 512.0  # Neon Free Tier = 512 MB per project/account
            except ValueError:
                base_quota = 512.0

        nodes = [self, *self.market_shards()]
        neon_accounts: list[dict] = []
        total_used_mb = 0.0
        total_quota_mb = 0.0
        has_warning = False

        for idx, node in enumerate(nodes, start=1):
            node_quota = base_quota
            per_env = os.getenv(f'NEON_QUOTA_MB_{idx}', '').strip()
            if per_env:
                try:
                    node_quota = max(16.0, float(per_env))
                except ValueError:
                    pass
            m = node._single_node_storage_metrics()
            used_mb = round(m['used_bytes'] / (1024 * 1024), 2)
            free_mb = round(max(0.0, node_quota - used_mb), 2)
            used_pct = round(min(100.0, (used_mb / max(node_quota, 1.0)) * 100.0), 1)
            free_pct = round(max(0.0, 100.0 - used_pct), 1)
            status = 'critical' if free_pct < 10.0 else ('warn' if free_pct < 20.0 else 'ok')
            if status != 'ok':
                has_warning = True
            role_label = (
                'Neon #1 · Основная БД'
                if idx == 1 else
                f'Neon #{idx} · Шард CVD/Кэша #{idx - 1}'
            )
            neon_accounts.append({
                'index': idx,
                'label': role_label,
                'env_key': 'DATABASE_URL' if idx == 1 else f'DATABASE_URL_{idx}',
                'engine': m['engine'],
                'host_hint': m['host_hint'],
                'used_bytes': m['used_bytes'],
                'used_mb': used_mb,
                'quota_mb': round(node_quota, 1),
                'free_mb': free_mb,
                'used_pct': used_pct,
                'free_pct': free_pct,
                'cvd_rows': m['cvd_rows'],
                'cache_rows': m['cache_rows'],
                'status': status,
            })
            total_used_mb += used_mb
            total_quota_mb += node_quota

        ym = datetime.fromtimestamp(ts, tz=timezone.utc).strftime('%Y-%m')
        bw_raw = self.get(f'render_bw_{ym}', '0') or '0'
        bw_bytes = int(bw_raw) if str(bw_raw).isdecimal() else 0
        render_info = self._collect_render_runtime_metrics(bw_bytes)
        total_free_mb = round(max(0.0, total_quota_mb - total_used_mb), 2)
        return {
            'neon_accounts': neon_accounts,
            'neon_count': len(neon_accounts),
            'total_used_mb': round(total_used_mb, 2),
            'total_quota_mb': round(total_quota_mb, 1),
            'total_free_mb': total_free_mb,
            'total_free_pct': round((total_free_mb / max(total_quota_mb, 1.0)) * 100.0, 1),
            'has_warning': has_warning,
            'render': render_info,
        }

    def trim_market_storage_cache(self, keep_cvd_days: int = 14, keep_mcache_hours: int = 24, at=None) -> dict:
        """Purge stale market cache & old CVD bars across primary DB and all attached Neon shards to free space."""
        ts = now() if at is None else int(at)
        cvd_cut = ts - max(1, int(keep_cvd_days)) * 86400
        mc_cut = ts - max(1, int(keep_mcache_hours)) * 3600
        deleted_cvd = 0
        deleted_cache = 0
        for node in [self, *self.market_shards()]:
            try:
                with node.connection() as db:
                    c1 = db.execute('DELETE FROM terminal_cvd_bars WHERE ts < ?', (cvd_cut,))
                    c2 = db.execute('DELETE FROM terminal_market_cache WHERE updated_at < ?', (mc_cut,))
                    deleted_cvd += max(0, int(getattr(c1, 'rowcount', 0) or 0))
                    deleted_cache += max(0, int(getattr(c2, 'rowcount', 0) or 0))
            except Exception:
                continue
        return {
            'deleted_cvd_rows': deleted_cvd,
            'deleted_cache_rows': deleted_cache,
            'report': self.get_storage_quota_report(at=ts),
        }

    # ── Wave 24: Bank of Russia (CBR) Live Key Rate Auto-Sniper Rules ──

    @staticmethod
    def match_cbr_rule_condition(condition_type: str, target_value: float, prev_rate: float, new_rate: float) -> bool:
        c = str(condition_type or '').strip().lower()
        tv = float(target_value or 0.0)
        pr = float(prev_rate or 0.0)
        nr = float(new_rate or 0.0)
        if nr <= 0:
            return False
        if c == 'rate_eq':
            return abs(nr - tv) <= 0.021
        if c == 'rate_lte':
            return nr <= tv + 0.011
        if c == 'rate_gte':
            return nr >= tv - 0.011
        if c == 'cut_exact':
            return abs((pr - nr) - abs(tv)) <= 0.021
        if c == 'cut_by_gte':
            return (pr - nr) >= (abs(tv) - 0.011)
        if c == 'hike_exact':
            return abs((nr - pr) - abs(tv)) <= 0.021
        if c == 'hike_by_gte':
            return (nr - pr) >= (abs(tv) - 0.011)
        if c == 'unchanged':
            return abs(nr - pr) <= 0.021
        return False

    @staticmethod
    def describe_cbr_rule_condition(condition_type: str, target_value: float, ref_rate: float = 14.0) -> str:
        c = str(condition_type or '').strip().lower()
        tv = float(target_value or 0.0)
        rr = float(ref_rate or 14.0)
        if c == 'cut_by_gte':
            est = round(rr - abs(tv), 2)
            return f'Снижение на ≥ {abs(tv):g}% (с {rr:g}% → {est:g}% и ниже)'
        if c == 'cut_exact':
            est = round(rr - abs(tv), 2)
            return f'Снижение ровно на {abs(tv):g}% (с {rr:g}% → {est:g}%)'
        if c == 'rate_lte':
            return f'Новая ставка ЦБ ≤ {tv:g}%'
        if c == 'rate_eq':
            return f'Новая ставка ЦБ = {tv:g}%'
        if c == 'rate_gte':
            return f'Новая ставка ЦБ ≥ {tv:g}%'
        if c == 'hike_by_gte':
            est = round(rr + abs(tv), 2)
            return f'Повышение на ≥ {abs(tv):g}% (с {rr:g}% → {est:g}% и выше)'
        if c == 'hike_exact':
            est = round(rr + abs(tv), 2)
            return f'Повышение ровно на {abs(tv):g}% (с {rr:g}% → {est:g}%)'
        if c == 'unchanged':
            return f'Сохранение ставки на уровне {rr:g}%'
        return f'{c}: {tv:g}%'

    def _hydrate_cbr_rule_row(self, row) -> dict:
        d = dict(row)
        try:
            syms = json.loads(d.get('symbols_json') or '[]')
            if not isinstance(syms, list):
                syms = []
        except Exception:
            syms = []
        d['symbols'] = [str(x).strip().upper() for x in syms if str(x).strip()]
        d['condition_label'] = self.describe_cbr_rule_condition(
            d.get('condition_type') or '', float(d.get('target_value') or 0), float(d.get('ref_rate') or 14.0)
        )
        return d

    def create_cbr_auto_rule(
        self,
        uid: int,
        condition_type: str,
        target_value: float,
        symbols: list[str],
        *,
        ref_rate: float = 14.0,
        direction: str = 'LONG',
        timeframe: str = '15m',
        deposit_rub: float = 5_000_000.0,
        leverage: float = 1.0,
        tp1_pct: float = 1.5,
        tp_pct: float = 3.5,
        sl_pct: float = 1.2,
        notify_club: bool = True,
        is_demo: bool = False,
        base_release_id: str = '',
        at=None,
    ) -> dict:
        ts = now() if at is None else int(at)
        valid_conds = {'rate_eq', 'rate_lte', 'rate_gte', 'cut_exact', 'cut_by_gte', 'hike_exact', 'hike_by_gte', 'unchanged'}
        cond = str(condition_type or '').strip().lower()
        if cond not in valid_conds:
            raise ValueError('Некорректный тип условия по ставке ЦБ')
        clean_syms: list[str] = []
        for raw_s in (symbols or []):
            s_up = str(raw_s or '').strip().upper()
            if s_up and ':' not in s_up:
                s_up = f'MOEX:{s_up}'
            if s_up and s_up not in clean_syms:
                clean_syms.append(s_up)
            if len(clean_syms) >= 10:
                break
        if not clean_syms:
            raise ValueError('Выберите хотя бы одну акцию или фьючерс для авто-входа')
        dir_s = 'SHORT' if str(direction or '').strip().upper() == 'SHORT' else 'LONG'
        tf_s = str(timeframe or '15m').strip() or '15m'
        tv = round(float(target_value or 0.0), 3)
        if cond != 'unchanged' and tv <= 0:
            raise ValueError('Укажите положительное числовое значение процента для условия')
        rr = round(max(0.5, float(ref_rate or 14.0)), 2)
        dep = round(max(1000.0, float(deposit_rub or DEFAULT_TRADE_DEPOSIT_RUB)), 2)
        lev = round(max(1.0, min(10.0, float(leverage or 1.0))), 2)
        t1_p = round(max(0.0, min(50.0, float(tp1_pct or 0.0))), 2)
        tp_p = round(max(0.0, min(100.0, float(tp_pct or 0.0))), 2)
        sl_p = round(max(0.0, min(50.0, float(sl_pct or 0.0))), 2)
        if t1_p > 0 and tp_p > 0 and t1_p >= tp_p:
            raise ValueError('TP1 (%) должен быть меньше финального TP (%)')
        syms_json = json.dumps(clean_syms, ensure_ascii=False)
        base_id = str(base_release_id or '').strip()[:80]
        with self.connection() as db:
            if hasattr(self, 'pool'):
                r = db.execute(
                    '''INSERT INTO terminal_cbr_rules(
                        uid, is_demo, condition_type, target_value, ref_rate, direction, symbols_json,
                        timeframe, deposit_rub, leverage, tp1_pct, tp_pct, sl_pct, notify_club,
                        base_release_id, active, triggered_at, triggered_rate, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, 0, ?) RETURNING *''',
                    (
                        int(uid), 1 if is_demo else 0, cond, tv, rr, dir_s, syms_json,
                        tf_s, dep, lev, t1_p, tp_p, sl_p, 1 if notify_club else 0, base_id, ts,
                    ),
                ).fetchone()
            else:
                cur = db.execute(
                    '''INSERT INTO terminal_cbr_rules(
                        uid, is_demo, condition_type, target_value, ref_rate, direction, symbols_json,
                        timeframe, deposit_rub, leverage, tp1_pct, tp_pct, sl_pct, notify_club,
                        base_release_id, active, triggered_at, triggered_rate, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, 0, ?)''',
                    (
                        int(uid), 1 if is_demo else 0, cond, tv, rr, dir_s, syms_json,
                        tf_s, dep, lev, t1_p, tp_p, sl_p, 1 if notify_club else 0, base_id, ts,
                    ),
                )
                r = db.execute('SELECT * FROM terminal_cbr_rules WHERE id=?', (int(cur.lastrowid),)).fetchone()
        return self._hydrate_cbr_rule_row(r)

    def list_cbr_auto_rules(self, uid: int | None = None, only_active: bool = False) -> list[dict]:
        clauses = []
        params: list = []
        if uid is not None:
            clauses.append('uid=?')
            params.append(int(uid))
        if only_active:
            clauses.append('active=1')
        where_sql = ('WHERE ' + ' AND '.join(clauses)) if clauses else ''
        rows = self.all(f'SELECT * FROM terminal_cbr_rules {where_sql} ORDER BY active DESC, id DESC LIMIT 40', *params)
        return [self._hydrate_cbr_rule_row(r) for r in rows]

    def delete_cbr_auto_rule(self, uid: int, rule_id: int, is_admin: bool = False) -> bool:
        with self.connection() as db:
            if is_admin:
                cur = db.execute('DELETE FROM terminal_cbr_rules WHERE id=?', (int(rule_id),))
            else:
                cur = db.execute('DELETE FROM terminal_cbr_rules WHERE id=? AND uid=?', (int(rule_id), int(uid)))
            return bool(cur.rowcount)

    def claim_matching_cbr_auto_rules(
        self,
        release_id: str,
        prev_rate: float,
        new_rate: float,
        *,
        uid_filter: int | None = None,
        ignore_base_release: bool = False,
        mark_triggered: bool = True,
        at=None,
    ) -> list[dict]:
        """Atomically match and claim active CBR auto-rules for a newly published Bank of Russia decision."""
        ts = now() if at is None else int(at)
        rel_id = str(release_id or '').strip()[:80]
        claimed: list[dict] = []
        with self.connection() as db:
            if uid_filter is not None:
                rows = db.execute('SELECT * FROM terminal_cbr_rules WHERE active=1 AND uid=? ORDER BY id ASC', (int(uid_filter),)).fetchall()
            else:
                rows = db.execute('SELECT * FROM terminal_cbr_rules WHERE active=1 ORDER BY id ASC').fetchall()
            for r in rows:
                base_id = str(r['base_release_id'] or '').strip()
                if not ignore_base_release and rel_id and base_id and base_id == rel_id:
                    continue
                eff_prev = float(prev_rate if prev_rate > 0 else (r['ref_rate'] or 14.0))
                if not self.match_cbr_rule_condition(r['condition_type'], float(r['target_value']), eff_prev, float(new_rate)):
                    continue
                if mark_triggered:
                    upd = db.execute(
                        'UPDATE terminal_cbr_rules SET active=0, triggered_at=?, triggered_rate=? WHERE id=? AND active=1',
                        (ts, float(new_rate), int(r['id'])),
                    )
                    if not upd.rowcount:
                        continue
                    fresh = db.execute('SELECT * FROM terminal_cbr_rules WHERE id=?', (int(r['id']),)).fetchone()
                    claimed.append(self._hydrate_cbr_rule_row(fresh))
                else:
                    d_copy = self._hydrate_cbr_rule_row(r)
                    d_copy['triggered_rate'] = float(new_rate)
                    claimed.append(d_copy)
        return claimed








