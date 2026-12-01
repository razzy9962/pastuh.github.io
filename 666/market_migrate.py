"""Move one market shard (CVD bars + market cache) to a fresh Neon project.

Use it BEFORE the old project runs out of compute quota (a suspended project cannot be read).

  python market_migrate.py --src "$OLD_DSN" --dst "$NEW_DSN" [--dry-run]

Then put the new connection string into the SAME variable (e.g. DATABASE_URL_2) and restart.
The locator on the primary DB stores the node label (DATABASE_URL_2), not the connection string,
so nothing else has to change. Re-running the copy is safe: rows that already exist are skipped.

The primary DB (users, settings, trades) is NOT handled here; move it with pg_dump / pg_restore.
"""
from __future__ import annotations

import argparse
import sys

# table -> (key columns, all columns). Only market tables; the primary DB holds everything else.
TABLES = {
    'terminal_cvd_bars': ('symbol, bucket_sec, ts', ['symbol', 'bucket_sec', 'ts', 'bv', 'sv', 'dh', 'dl', 'updated_at']),
    'terminal_market_cache': ('cache_key', ['cache_key', 'payload', 'updated_at']),
}
BATCH = 1000


def _connect(dsn: str):
    """Return (connection, placeholder). Postgres DSNs use psycopg, anything else is a SQLite file path."""
    if dsn.startswith(('postgresql://', 'postgres://')):
        import psycopg
        return psycopg.connect(dsn), '%s'
    import sqlite3
    return sqlite3.connect(dsn), '?'


def _count(conn, table: str) -> int:
    cur = conn.cursor()
    cur.execute(f'SELECT COUNT(*) FROM {table}')
    return int(cur.fetchone()[0])


def copy_table(src, dst, dst_ph: str, table: str, dry_run: bool = False) -> dict:
    _, columns = TABLES[table]
    cols = ', '.join(columns)
    marks = ', '.join([dst_ph] * len(columns))
    src_count = _count(src, table)
    report = {'table': table, 'src_rows': src_count, 'copied': 0, 'dst_rows_before': _count(dst, table)}
    if dry_run:
        return report
    read = src.cursor()
    read.execute(f'SELECT {cols} FROM {table}')
    write = dst.cursor()
    while True:
        rows = read.fetchmany(BATCH)
        if not rows:
            break
        write.executemany(f'INSERT INTO {table} ({cols}) VALUES ({marks}) ON CONFLICT DO NOTHING', rows)
        report['copied'] += len(rows)
    dst.commit()
    report['dst_rows_after'] = _count(dst, table)
    if report['dst_rows_after'] < src_count:
        raise RuntimeError(f'{table}: destination has {report["dst_rows_after"]} rows, source has {src_count}')
    return report


def migrate(src_dsn: str, dst_dsn: str, dry_run: bool = False) -> list[dict]:
    src, _ = _connect(src_dsn)
    dst, dst_ph = _connect(dst_dsn)
    try:
        return [copy_table(src, dst, dst_ph, t, dry_run=dry_run) for t in TABLES]
    finally:
        src.close()
        dst.close()


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--src', required=True, help='current (old) Neon connection string')
    ap.add_argument('--dst', required=True, help='new Neon connection string')
    ap.add_argument('--dry-run', action='store_true', help='only count rows, copy nothing')
    args = ap.parse_args(argv)
    try:
        reports = migrate(args.src, args.dst, dry_run=args.dry_run)
    except Exception as exc:  # noqa: BLE001 - print a short reason, never the connection string
        print(f'FAILED: {type(exc).__name__}: {str(exc)[:300]}', file=sys.stderr)
        return 1
    for r in reports:
        print(r)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
