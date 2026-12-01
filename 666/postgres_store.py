"""Persistent Store for Render, with the same SQL contract as the local SQLite Store."""
from contextlib import contextmanager
import time
import weakref

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from storage import SCHEMA, Store, note_sql_write, parse_schema_plan

PG_SCHEMA = SCHEMA.replace('INTEGER PRIMARY KEY AUTOINCREMENT', 'BIGSERIAL PRIMARY KEY').replace('INTEGER', 'BIGINT')
PG_MARKET_ONLY_SCHEMA = '''
CREATE TABLE IF NOT EXISTS terminal_cvd_bars (
    symbol TEXT NOT NULL,
    bucket_sec BIGINT NOT NULL,
    ts BIGINT NOT NULL,
    bv DOUBLE PRECISION NOT NULL,
    sv DOUBLE PRECISION NOT NULL,
    dh DOUBLE PRECISION NOT NULL,
    dl DOUBLE PRECISION NOT NULL,
    updated_at BIGINT NOT NULL,
    PRIMARY KEY (symbol, bucket_sec, ts)
);
CREATE INDEX IF NOT EXISTS terminal_cvd_lookup ON terminal_cvd_bars(symbol, bucket_sec, ts);
CREATE TABLE IF NOT EXISTS terminal_market_cache (
    cache_key TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    updated_at BIGINT NOT NULL
);
CREATE INDEX IF NOT EXISTS terminal_mcache_updated ON terminal_market_cache(updated_at);
'''
IDLE_CHECK_SEC = 15.0


class PostgresConnection:
    def __init__(self, db):
        self.db = db

    def execute(self, sql, args=()):
        # Store queries use portable '?' placeholders. Psycopg also parses '%' in any
        # parameterized statement, so escape SQL literal percent signs before inserting
        # the driver's '%s' placeholders (e.g. LIKE 'req-%').
        note_sql_write(sql)
        pg_sql = sql.replace('%', '%%').replace('?', '%s')
        return self.db.execute(pg_sql, args)


class PostgresStore(Store):
    def __init__(self, url, *, market_only: bool = False):
        self._init_caches()
        self._dsn_hint = self._mask_dsn_hint(url)
        self.market_only = bool(market_only)
        self._conn_last_ok: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
        self.pool = ConnectionPool(
            conninfo=url,
            min_size=1 if market_only else 2,
            max_size=6 if market_only else 10,
            timeout=12,
            max_idle=180,
            max_lifetime=1800,
            check=self._check_conn,
            open=False,
            kwargs={
                'row_factory': dict_row,
                'connect_timeout': 10,
                'prepare_threshold': None,
                'keepalives': 1,
                'keepalives_idle': 30,
                'keepalives_interval': 10,
                'keepalives_count': 3,
            },
        )
        self.pool.open(wait=True, timeout=20)
        try:
            schema_sql = PG_MARKET_ONLY_SCHEMA if market_only else PG_SCHEMA
            table_stmts, table_cols, index_stmts = parse_schema_plan(schema_sql)
            with self.connection() as db:
                # Pass 1: create any missing tables first (before indexes!)
                for statement in table_stmts:
                    db.execute(statement)
                # Retired feature: delete consent and demo-view audit data on existing databases.
                db.execute('DROP TABLE IF EXISTS terminal_demo_share_audit')
                db.execute('DROP TABLE IF EXISTS terminal_demo_share')
                # Pass 2: inspect existing schema in 1 query and add ANY missing columns BEFORE indexes!
                if table_cols:
                    existing_pairs = {
                        (str(r['table_name']).lower(), str(r['column_name']).lower())
                        for r in db.execute(
                            'SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = current_schema()'
                        ).fetchall()
                    }
                    for tname, cols in table_cols:
                        t_low = tname.lower()
                        for cname, cdef in cols:
                            if (t_low, cname.lower()) not in existing_pairs:
                                db.execute(f'ALTER TABLE {tname} ADD COLUMN IF NOT EXISTS {cdef}')
                # Pass 3: create all indexes now that every referenced column is guaranteed to exist
                for idx_statement in index_stmts:
                    db.execute(idx_statement)
                # Pass 4: seed initial settings
                if not market_only:
                    self._seed(db)
        except BaseException:
            self.close()
            raise

    def _check_conn(self, conn):
        if conn.closed or conn.broken:
            self._conn_last_ok.pop(conn, None)
            ConnectionPool.check_connection(conn)
            return
        now_m = time.monotonic()
        last_ok = self._conn_last_ok.get(conn, 0.0)
        if now_m - last_ok >= IDLE_CHECK_SEC:
            ConnectionPool.check_connection(conn)
            self._conn_last_ok[conn] = time.monotonic()

    @contextmanager
    def connection(self):
        with self.pool.connection() as db:
            try:
                yield PostgresConnection(db)
            except (psycopg.OperationalError, psycopg.InterfaceError):
                self._conn_last_ok.pop(db, None)
                raise
            else:
                self._conn_last_ok[db] = time.monotonic()

    def set(self, key, value):
        for attempt in range(2):
            try:
                return super().set(key, value)
            except (psycopg.OperationalError, psycopg.InterfaceError):
                if attempt:
                    raise

    def run(self, sql, *args):
        for attempt in range(2):
            try:
                return super().run(sql, *args)
            except (psycopg.OperationalError, psycopg.InterfaceError):
                if attempt:
                    raise

    def one(self, sql, *args):
        for attempt in range(2):
            try:
                return super().one(sql, *args)
            except (psycopg.OperationalError, psycopg.InterfaceError):
                if attempt:
                    raise

    def all(self, sql, *args):
        for attempt in range(2):
            try:
                return super().all(sql, *args)
            except (psycopg.OperationalError, psycopg.InterfaceError):
                if attempt:
                    raise

    @staticmethod
    def _sync_sequences(db):
        for tbl in (
            'plans', 'access_requests', 'owner_audit', 'reviews',
            'showcase_slides', 'terminal_setups', 'terminal_alerts', 'terminal_trades',
            'terminal_cbr_rules',
        ):
            db.execute(
                f"SELECT setval(pg_get_serial_sequence('{tbl}', 'id'), "
                f"COALESCE((SELECT MAX(id) FROM {tbl}), 1), (SELECT COUNT(*)>0 FROM {tbl}))"
            )

    @staticmethod
    def _begin_payment(db):
        # Implicit PostgreSQL transaction. Unique payment charge and atomic UPSERT
        # handle duplicate events and concurrent renewals safely.
        pass

    def close(self):
        super().close()
        self.pool.close()
