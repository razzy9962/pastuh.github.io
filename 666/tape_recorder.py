"""Forward-only CVD recorder for MOEX shares.

Polls the anonymised MOEX trade tape (ISS ``trades.json``) for the top-N shares by turnover and
accumulates buy/sell volume per bucket. Running totals are cumulative, so re-saving a bucket is
safe: the persistence layer (``terminal_cvd_bars``) keeps the larger total per bucket.

History before the recorder started cannot be rebuilt from the tape: ISS only returns the most
recent trades of the current session, so CVD accumulates forward from the first poll.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

MSK = timezone(timedelta(hours=3))

# 1m, 5m, 15m, 1H. Chart TFs read these keys directly (TF_SECONDS values).
RECORD_BUCKETS = (60, 300, 900, 3600)
TOP_N_DEFAULT = 60
PAGE_LIMIT = 5000
# Column names the parser requires. Requested implicitly: ISS returns the full trades table.
TRADE_COLUMNS = 'TRADENO,TRADEDATE,TRADETIME,PRICE,QUANTITY,VALUE,BUYSELL'
_REQUIRED = ('TRADENO', 'TRADEDATE', 'TRADETIME', 'QUANTITY', 'BUYSELL')


def select_top_moex_shares(instruments, n: int = TOP_N_DEFAULT) -> list[str]:
    """Top-N MOEX shares ('MOEX:*', cat 'moex') by current turnover. Ties broken by symbol."""
    ranked: list[tuple[float, str]] = []
    for it in instruments or []:
        sym = str(it.get('symbol') or '')
        if not sym.startswith('MOEX:') or str(it.get('cat') or '') != 'moex':
            continue
        try:
            turnover = float(it.get('turnover') or 0)
        except (TypeError, ValueError):
            turnover = 0.0
        if turnover <= 0:
            continue
        ranked.append((turnover, sym))
    ranked.sort(key=lambda x: (-x[0], x[1]))
    return [sym for _, sym in ranked[:max(0, int(n))]]


def parse_trade_rows(columns, rows) -> list[dict]:
    """ISS trade rows -> dicts, keeping ISS order (newest first when ``reversed=1``).

    Rows without a B/S side, non-positive quantity or unparsable time are dropped.
    """
    if not columns or not rows:
        return []
    idx = {str(c).upper(): i for i, c in enumerate(columns)}
    if any(k not in idx for k in _REQUIRED):
        return []
    out: list[dict] = []
    for r in rows:
        try:
            side = r[idx['BUYSELL']]
            if side not in ('B', 'S'):
                continue
            qty = float(r[idx['QUANTITY']] or 0)
            if qty <= 0:
                continue
            date = str(r[idx['TRADEDATE']] or '')
            clock = str(r[idx['TRADETIME']] or '')[:8]
            ts = int(datetime.strptime(f'{date} {clock}', '%Y-%m-%d %H:%M:%S').replace(tzinfo=MSK).timestamp())
            tradeno = int(r[idx['TRADENO']])
            price = float(r[idx['PRICE']] or 0) if 'PRICE' in idx else 0.0
        except (TypeError, ValueError, IndexError):
            continue
        out.append({'date': date, 'no': tradeno, 'ts': ts, 'side': side, 'qty': qty, 'price': price})
    return out


class TapeRecorder:
    """Accumulates trades into cumulative CVD buckets and tracks what is already ingested."""

    def __init__(self, buckets: tuple[int, ...] = RECORD_BUCKETS):
        self.buckets = tuple(buckets)
        # sym -> highest (TRADEDATE, TRADENO) ingested so far
        self.last_key: dict[str, tuple[str, int]] = {}
        # (sym, bucket_sec, bucket_ts) -> [buy_qty, sell_qty, cum_delta, max_cum, min_cum]
        self.running: dict[tuple[str, int, int], list[float]] = {}
        self.dirty: set[tuple[str, int, int]] = set()
        # Newest trade time seen. Pruning is relative to tape time, never wall clock.
        self.latest_ts = 0

    def covers(self, sym: str, row: dict) -> bool:
        """True when ``row`` is at or before the newest trade already ingested (stop paging)."""
        last = self.last_key.get(sym)
        return last is not None and (row['date'], row['no']) <= last

    def ingest(self, sym: str, trades_newest_first: list[dict]) -> int:
        """Add unseen trades for ``sym``. Returns how many trades were new."""
        if not trades_newest_first:
            return 0
        unique: dict[tuple[str, int], dict] = {}
        for t in trades_newest_first:
            unique[(t['date'], t['no'])] = t
        last = self.last_key.get(sym)
        added = 0
        for key in sorted(unique):
            if last is not None and key <= last:
                continue
            last = key
            added += 1
            self._apply(sym, unique[key])
        if last is not None:
            self.last_key[sym] = last
        return added

    def _apply(self, sym: str, t: dict) -> None:
        qty = float(t['qty'])
        is_buy = t['side'] == 'B'
        self.latest_ts = max(self.latest_ts, int(t['ts']))
        for bsec in self.buckets:
            bts = (int(t['ts']) // bsec) * bsec
            key = (sym, bsec, bts)
            st = self.running.get(key)
            if st is None:
                st = [0.0, 0.0, 0.0, 0.0, 0.0]
                self.running[key] = st
            if is_buy:
                st[0] += qty
                st[2] += qty
            else:
                st[1] += qty
                st[2] -= qty
            st[3] = max(st[3], st[2])
            st[4] = min(st[4], st[2])
            self.dirty.add(key)

    def take_dirty(self) -> list[tuple]:
        """Return changed buckets as persistence rows and clear the dirty set."""
        items: list[tuple] = []
        for key in list(self.dirty):
            st = self.running.get(key)
            if st is None:
                continue
            sym, bsec, bts = key
            items.append((sym, bsec, bts, st[0], st[1], st[3], st[4]))
        self.dirty.clear()
        return items

    def requeue(self, items: list[tuple]) -> None:
        """Mark buckets dirty again after a failed save so they are retried next cycle."""
        for it in items:
            self.dirty.add((it[0], int(it[1]), int(it[2])))

    def prune(self, keep_sec: int = 2 * 86400, now_ts: int | None = None) -> int:
        """Drop in-memory buckets older than ``keep_sec`` before the newest trade, not waiting to be saved.

        Dropping a bucket that still receives trades would restart its total from scratch and
        make the upsert reject it, so the reference point is the tape's own clock.
        """
        ref = int(now_ts) if now_ts is not None else self.latest_ts
        if ref <= 0:
            return 0
        cutoff = ref - int(keep_sec)
        stale = [k for k in self.running if k[2] < cutoff and k not in self.dirty]
        for k in stale:
            self.running.pop(k, None)
        return len(stale)
