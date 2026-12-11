"""The accounting ledger's local store: one SQLite file of raw ESI facts. Standard library only.

ESI forgets. Wallet transactions and journal entries are served for 30 days, completed industry jobs
for about 90, and a blueprint copy vanishes from `/blueprints` the moment its last run is used. The
ledger's whole job is to keep those rows after ESI has let go of them, so this file is the one place
in the package holding data that cannot be downloaded again - which is why it lives in the *data*
directory and not the cache.

What is stored is facts, never conclusions: jobs, transactions, journal entries, orders, blueprint
sightings and reference prices, each keyed by ESI's own id and written with "insert, or refresh the
mutable columns". A sync can therefore run any number of times, from `watch` and by hand at once,
and never double-count. Costs, margins and valuations are computed from these rows on every report
(`ledger.py`), so a better costing rule later re-prices all of history instead of only what comes
after it.

Concurrency: WAL journal mode lets a report read while a sync writes, and a busy timeout makes two
writers queue instead of failing. Each sync commits once per document, so a crash loses at most the
document in flight - and the next sync fetches it again.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterable, Mapping

from . import paths, store
from .plugin import Schema

FILE_NAME = "ledger.sqlite3"

# The last single schema version (PRAGMA user_version) eve-skills used. Versions are per plugin now
# (`store`, table plugin_schema); the file keeps user_version 6 so that an older eve-skills still
# opens it, and a file stamped higher was written by something newer and is refused.
SCHEMA_VERSION = 6

# ESI serves this many days of wallet journal and transactions; a row older than that which no sync
# stored is gone for good. Reports and `doctor` warn once the last sync is STALE_SYNC_DAYS old, which
# still leaves a missed week to catch up in.
WALLET_HISTORY_DAYS = 30
STALE_SYNC_DAYS = 20

# Seconds a writer waits for another writer before giving up. A sync commits documents of a few
# thousand rows, so anything past a few seconds means a stuck process, not contention.
BUSY_TIMEOUT_MS = 30_000

# The tables, grouped by the plugin that owns them. Each
# group is that owner's schema version 1: exactly the tables eve-skills schema 6 had, created with
# IF NOT EXISTS so the same script also completes a file from schema 1 to 5 (no table was ever altered,
# only added, so a table that exists already is identical). SQLite stores CREATE statements without the
# IF NOT EXISTS clause, so the schema text in the file is byte-for-byte what eve-skills wrote.
# Later changes are new versions appended to an owner's Schema in its plugin, never edits to these.
#
# core: `meta`, the file's own key/value settings (cutover date and the like).
# ledger: wallet facts, prices, sync bookkeeping, and the operation's own log - notes are what a person
#   or an agent wrote down, snapshots the figures every sync records, so progress reads as a series -
#   plus stock_snapshots: assets are only ever "now" on ESI, so the dashboard stores what is held and
#   listed per type each time it refreshes.
# industry: jobs and blueprint sightings, and the production workflow's saved rounds, pool handoffs
#   and immutable facility history.
# planetary: colony output never passes through a wallet or a job, so the only record of it is our
#   holdings of planetary commodities rising: one poll per sync that found a colony, taken only when
#   every member's and the corporation's assets plus our open sell orders answered. `as_of` is the
#   oldest Last-Modified among them. A type absent from a poll was held at zero.
# trade: price tracking. ESI's daily regional history is served for about 13 months and a station's
#   order book is only ever "now", so `market_history` keeps one row per region, type and day and
#   `book_snapshots` one reduced station book per poll, stamped with the book's own Last-Modified. The
#   watchlist holds only what a person changed; the automatic part is derived on every read.

CORE_V1 = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


# The core's own table; the core store declares it (store.CORE_SCHEMA).
CORE_SCHEMA = Schema("core", (CORE_V1,), ("meta",))

# Every other owner's schema is declared by its plugin (planetary, industry, ledger and trade, each
# in its __init__.py).


# What a note can be. A to-do is the only kind with a status: open until `done` closes it.
NOTE_KINDS = ("update", "decision", "todo", "incident", "analysis")

# Business scopes a courier contract can be attributed to (`ledger courier tag`).
CONTRACT_SCOPES = ("planetary", "invention", "other", "overhead")


def db_path(create: bool = True) -> str:
    """The ledger file; create=False resolves the path without touching disk."""
    return os.path.join(paths.data_dir(create=create), FILE_NAME)


def exists() -> bool:
    return os.path.isfile(db_path(create=False))


def connect(path: str | None = None, *, readonly: bool = False) -> sqlite3.Connection:
    """An open ledger with every loaded plugin's tables migrated (`store.migrate`); `readonly` never
    creates or migrates anything.

    Read-only is what `doctor` uses: it must not create a ledger for somebody who never asked for
    one, and must not upgrade a file another version of the tool may still be writing."""
    target = path or db_path(create=not readonly)
    if readonly:
        if not os.path.isfile(target):
            raise FileNotFoundError(target)
        conn = sqlite3.connect(f"file:{target}?mode=ro", uri=True, timeout=BUSY_TIMEOUT_MS / 1000)
    else:
        conn = sqlite3.connect(target, timeout=BUSY_TIMEOUT_MS / 1000)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        if not readonly:
            conn.execute("PRAGMA journal_mode = WAL")
            store.migrate(conn, store.schemas(), target)
    except BaseException:
        # A refused ledger must not stay open: on Windows the handle would pin the file.
        conn.close()
        raise
    return conn


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) "
                 "ON CONFLICT (key) DO UPDATE SET value = excluded.value", (key, value))


def _int(value) -> int | None:
    try:
        return None if value is None or isinstance(value, bool) else int(value)
    except (TypeError, ValueError):
        return None


def _float(value) -> float | None:
    try:
        return None if value is None or isinstance(value, bool) else float(value)
    except (TypeError, ValueError):
        return None


def _raw(row: Mapping) -> str:
    return json.dumps(row, sort_keys=True, separators=(",", ":"))


def _count_new(conn: sqlite3.Connection, table: str, where: str, keys: list[tuple]) -> int:
    """How many of `keys` the table does not hold yet - counted before the write, so a report can say
    "12 new" without a second query per row."""
    if not keys:
        return 0
    known = 0
    for key in keys:
        if conn.execute(f"SELECT 1 FROM {table} WHERE {where}", key).fetchone():
            known += 1
    return len(keys) - known


def upsert_jobs(conn: sqlite3.Connection, owner: str, rows: Iterable[Mapping], seen_at: str) -> int:
    """Store job rows; returns how many were new. Rows without an id or start are skipped."""
    usable = [r for r in rows if _int(r.get("job_id")) is not None and r.get("start_date")
              and _int(r.get("activity_id")) is not None and _int(r.get("runs")) is not None]
    new = _count_new(conn, "jobs", "job_id = ?", [(int(r["job_id"]),) for r in usable])
    conn.executemany(
        """INSERT INTO jobs (job_id, owner, activity_id, status, installer_id, facility_id, blueprint_id,
               blueprint_type_id, product_type_id, runs, licensed_runs, successful_runs, probability, cost,
               start_date, end_date, completed_date, raw, first_seen, last_seen)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT (job_id) DO UPDATE SET
               status = excluded.status, successful_runs = COALESCE(excluded.successful_runs, successful_runs),
               end_date = excluded.end_date, completed_date = COALESCE(excluded.completed_date, completed_date),
               cost = excluded.cost, raw = excluded.raw, last_seen = excluded.last_seen""",
        [(int(r["job_id"]), owner, int(r["activity_id"]), r.get("status"), _int(r.get("installer_id")),
          _int(r.get("facility_id")), _int(r.get("blueprint_id")), _int(r.get("blueprint_type_id")),
          _int(r.get("product_type_id")), int(r["runs"]), _int(r.get("licensed_runs")),
          _int(r.get("successful_runs")), _float(r.get("probability")), _float(r.get("cost")),
          r["start_date"], r.get("end_date"), r.get("completed_date"), _raw(r), seen_at, seen_at)
         for r in usable])
    return new


def insert_transactions(conn: sqlite3.Connection, wallet: str, rows: Iterable[Mapping]) -> int:
    """Store transactions (they never change once written); returns how many were new."""
    usable = [r for r in rows if _int(r.get("transaction_id")) is not None and r.get("date")
              and _int(r.get("type_id")) is not None and _int(r.get("quantity")) is not None
              and _float(r.get("unit_price")) is not None]
    new = _count_new(conn, "transactions", "wallet = ? AND transaction_id = ?",
                     [(wallet, int(r["transaction_id"])) for r in usable])
    conn.executemany(
        """INSERT OR IGNORE INTO transactions (wallet, transaction_id, date, type_id, quantity, unit_price,
               is_buy, client_id, location_id, journal_ref_id, raw)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        [(wallet, int(r["transaction_id"]), r["date"], int(r["type_id"]), int(r["quantity"]),
          float(r["unit_price"]), 1 if r.get("is_buy") else 0, _int(r.get("client_id")),
          _int(r.get("location_id")), _int(r.get("journal_ref_id")), _raw(r)) for r in usable])
    return new


def insert_journal(conn: sqlite3.Connection, wallet: str, rows: Iterable[Mapping]) -> int:
    """Store journal entries (immutable once written); returns how many were new."""
    usable = [r for r in rows if _int(r.get("id")) is not None and r.get("date") and r.get("ref_type")]
    new = _count_new(conn, "journal", "wallet = ? AND id = ?", [(wallet, int(r["id"])) for r in usable])
    conn.executemany(
        """INSERT OR IGNORE INTO journal (wallet, id, date, ref_type, amount, context_id, context_id_type,
               first_party_id, second_party_id, raw)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        [(wallet, int(r["id"]), r["date"], str(r["ref_type"]), _float(r.get("amount")),
          _int(r.get("context_id")), r.get("context_id_type"), _int(r.get("first_party_id")),
          _int(r.get("second_party_id")), _raw(r)) for r in usable])
    return new


def upsert_orders(conn: sqlite3.Connection, owner: str, rows: Iterable[Mapping], seen_at: str) -> int:
    """Store order rows, open or historical; the newest sighting's volumes and state win."""
    usable = [r for r in rows if _int(r.get("order_id")) is not None and r.get("issued")
              and _int(r.get("type_id")) is not None]
    new = _count_new(conn, "orders", "order_id = ?", [(int(r["order_id"]),) for r in usable])
    conn.executemany(
        """INSERT INTO orders (order_id, owner, type_id, is_buy, issued, issued_by, price, volume_total,
               volume_remain, state, location_id, raw, last_seen)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT (order_id) DO UPDATE SET
               issued = excluded.issued, price = excluded.price, volume_remain = excluded.volume_remain,
               state = excluded.state, raw = excluded.raw, last_seen = excluded.last_seen""",
        [(int(r["order_id"]), owner, int(r["type_id"]), 1 if r.get("is_buy_order") else 0, r["issued"],
          _int(r.get("issued_by")), _float(r.get("price")), _int(r.get("volume_total")),
          _int(r.get("volume_remain")), r.get("state") or "open", _int(r.get("location_id")), _raw(r), seen_at)
         for r in usable])
    return new


def upsert_blueprints(conn: sqlite3.Connection, owner: str, rows: Iterable[Mapping], seen_at: str) -> int:
    """Record blueprint sightings; ME/TE/runs are refreshed, `first_seen` never moves."""
    usable = [r for r in rows if _int(r.get("item_id")) is not None and _int(r.get("type_id")) is not None]
    new = _count_new(conn, "blueprints", "item_id = ?", [(int(r["item_id"]),) for r in usable])
    conn.executemany(
        """INSERT INTO blueprints (item_id, owner, type_id, quantity, me, te, runs, first_seen, last_seen)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT (item_id) DO UPDATE SET
               owner = excluded.owner, quantity = excluded.quantity, me = excluded.me, te = excluded.te,
               runs = excluded.runs, last_seen = excluded.last_seen""",
        [(int(r["item_id"]), owner, int(r["type_id"]), _int(r.get("quantity")),
          _int(r.get("material_efficiency")), _int(r.get("time_efficiency")), _int(r.get("runs")),
          seen_at, seen_at) for r in usable])
    return new


def insert_prices(conn: sqlite3.Connection, day: str, rows: Iterable[tuple[int, float | None, float | None]]) -> int:
    """(type id, average, adjusted) for one UTC day; the first sync of a day is the one kept."""
    usable = list(rows)
    new = _count_new(conn, "prices", "type_id = ? AND day = ?", [(t, day) for t, _a, _j in usable])
    conn.executemany("INSERT OR IGNORE INTO prices (type_id, day, average_price, adjusted_price) "
                     "VALUES (?, ?, ?, ?)", [(t, day, a, j) for t, a, j in usable])
    return new


def opening_price_types(conn: sqlite3.Connection) -> set[int]:
    return {r[0] for r in conn.execute("SELECT type_id FROM opening_prices")}


def insert_opening_prices(conn: sqlite3.Connection, rows: Iterable[tuple[int, float, str, str]],
                          fetched: str) -> int:
    """(type id, price, source, basis day); an opening price, once written, never changes."""
    usable = list(rows)
    new = _count_new(conn, "opening_prices", "type_id = ?", [(t,) for t, *_rest in usable])
    conn.executemany("INSERT OR IGNORE INTO opening_prices (type_id, price, source, basis, fetched) "
                     "VALUES (?, ?, ?, ?, ?)", [(t, p, src, basis, fetched) for t, p, src, basis in usable])
    return new


def cutover(conn: sqlite3.Connection) -> str | None:
    """The day the ledger's history starts, fixed by the first sync that found any: stock older than
    this was not seen arriving and is valued at market as of this day."""
    return get_meta(conn, "cutover")


def add_note(conn: sqlite3.Connection, ts: str, kind: str, title: str, body: str = "",
             source: str | None = None) -> int:
    """Store one note; returns its id. A to-do starts open."""
    if kind not in NOTE_KINDS:
        raise RuntimeError(f"unknown note kind '{kind}' - choices: {', '.join(NOTE_KINDS)}")
    if not title.strip():
        raise RuntimeError("a note needs a title")
    cur = conn.execute("INSERT INTO notes (ts, kind, title, body, status, source) VALUES (?, ?, ?, ?, ?, ?)",
                       (ts, kind, title.strip(), body, "open" if kind == "todo" else None, source))
    return int(cur.lastrowid)


def notes(conn: sqlite3.Connection, *, kind: str | None = None, since: str | None = None,
          open_only: bool = False, text: str | None = None, limit: int | None = None) -> list[dict]:
    """Notes newest first, filtered; `text` matches title or body, case-insensitively."""
    where, args = [], []
    if kind:
        where.append("kind = ?")
        args.append(kind)
    if since:
        where.append("ts >= ?")
        args.append(since)
    if open_only:
        where.append("status = 'open'")
    if text:
        where.append("(title LIKE ? OR body LIKE ?)")
        args += [f"%{text}%"] * 2
    sql = "SELECT * FROM notes" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY ts DESC, id DESC"
    if limit:
        sql += f" LIMIT {int(limit)}"
    return [dict(r) for r in conn.execute(sql, args)]


def note(conn: sqlite3.Connection, note_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM notes WHERE id = ?", (note_id,)).fetchone()
    return dict(row) if row else None


def close_note(conn: sqlite3.Connection, note_id: int, closed_at: str) -> dict:
    """Mark a to-do done; any other kind, or an unknown id, is an error rather than a silent no-op."""
    row = note(conn, note_id)
    if row is None:
        raise RuntimeError(f"no note {note_id}")
    if row["kind"] != "todo":
        raise RuntimeError(f"note {note_id} is a {row['kind']}, not a to-do")
    conn.execute("UPDATE notes SET status = 'done', closed_at = ? WHERE id = ?", (closed_at, note_id))
    return note(conn, note_id)


def store_snapshot(conn: sqlite3.Connection, synced_at: str, data: Mapping) -> None:
    conn.execute("INSERT OR REPLACE INTO snapshots (synced_at, data) VALUES (?, ?)",
                 (synced_at, json.dumps(data, sort_keys=True)))


def snapshots(conn: sqlite3.Connection, since: str | None = None) -> list[dict]:
    """Stored snapshots oldest first, each as {"synced_at": ..., **figures}."""
    rows = conn.execute("SELECT synced_at, data FROM snapshots WHERE synced_at >= ? ORDER BY synced_at",
                        (since or "",))
    return [{"synced_at": r[0], **json.loads(r[1])} for r in rows]


def log_sync(conn: sqlite3.Connection, source: str, synced_at: str, seen: int, new: int,
             oldest: str | None, newest: str | None) -> None:
    conn.execute("INSERT OR REPLACE INTO sync_log (source, synced_at, rows_seen, rows_new, oldest, newest) "
                 "VALUES (?, ?, ?, ?, ?, ?)", (source, synced_at, seen, new, oldest, newest))


def last_sync(conn: sqlite3.Connection) -> str | None:
    """When the most recent document was synced, as ESI's ISO stamp; None before the first sync."""
    return get_meta(conn, "last_sync")


def sources(conn: sqlite3.Connection) -> list[dict]:
    """Per source: its latest sync, how far back everything stored from it reaches, and rows held."""
    out = []
    for row in conn.execute("SELECT source, MAX(synced_at) AS synced_at, MIN(oldest) AS oldest, "
                            "MAX(newest) AS newest FROM sync_log GROUP BY source ORDER BY source"):
        out.append(dict(row))
    return out


# ---------------------------------------------------------------------------
# price tracking
# ---------------------------------------------------------------------------

def upsert_market_history(conn: sqlite3.Connection, region_id: int, type_id: int,
                          rows: Iterable[Mapping]) -> int:
    """Store one type's daily regional history; returns how many days were new. A day ESI serves
    again replaces the stored one - its newest day is filled in after the first read."""
    usable = [r for r in rows if r.get("date")]
    days = [str(r["date"])[:10] for r in usable]
    new = _count_new(conn, "market_history", "region_id = ? AND type_id = ? AND day = ?",
                     [(region_id, type_id, day) for day in days])
    conn.executemany(
        """INSERT OR REPLACE INTO market_history (region_id, type_id, day, average, highest, lowest, volume,
               order_count) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        [(region_id, type_id, day, _float(r.get("average")), _float(r.get("highest")), _float(r.get("lowest")),
          _int(r.get("volume")), _int(r.get("order_count"))) for day, r in zip(days, usable)])
    return new


def market_history(conn: sqlite3.Connection, region_id: int, type_id: int) -> list[dict]:
    """One type's stored days, oldest first."""
    return [dict(r) for r in conn.execute(
        "SELECT day, average, highest, lowest, volume, order_count FROM market_history "
        "WHERE region_id = ? AND type_id = ? ORDER BY day", (region_id, type_id))]


def newest_history_day(conn: sqlite3.Connection, region_id: int, type_id: int) -> str | None:
    row = conn.execute("SELECT MAX(day) FROM market_history WHERE region_id = ? AND type_id = ?",
                       (region_id, type_id)).fetchone()
    return row[0] if row else None


_SNAPSHOT_COLUMNS = ("location_id", "type_id", "ts", "polled_at", "best_sell", "best_buy", "sell_units",
                     "sell_orders", "buy_units", "buy_orders", "sell_units_1pct", "sell_units_5pct",
                     "our_sell_units", "our_best_sell")


def insert_book_snapshot(conn: sqlite3.Connection, snap: Mapping) -> int:
    """Store one reduced station book; 0 when a poll already stored the same ESI book."""
    cur = conn.execute(f"INSERT OR IGNORE INTO book_snapshots ({', '.join(_SNAPSHOT_COLUMNS)}) "
                       f"VALUES ({', '.join('?' * len(_SNAPSHOT_COLUMNS))})",
                       tuple(snap[c] for c in _SNAPSHOT_COLUMNS))
    return cur.rowcount


def book_snapshots(conn: sqlite3.Connection, location_id: int, type_id: int,
                   since: str | None = None) -> list[dict]:
    """One type's snapshots at one station, oldest first."""
    return [dict(r) for r in conn.execute(
        "SELECT * FROM book_snapshots WHERE location_id = ? AND type_id = ? AND ts >= ? ORDER BY ts",
        (location_id, type_id, since or ""))]


_STOCK_COLUMNS = ("ts", "type_id", "class", "held", "listed", "unit_cost", "unit_market")


def insert_stock_snapshot(conn: sqlite3.Connection, ts: str, rows: Iterable[Mapping]) -> int:
    """Store one poll of stock per type; a poll with the same stamp replaces its earlier rows."""
    values = [(ts, int(r["type_id"]), r["class"], int(r["held"]), int(r["listed"]),
               _float(r.get("unit_cost")), _float(r.get("unit_market"))) for r in rows]
    conn.executemany(f"INSERT OR REPLACE INTO stock_snapshots ({', '.join(_STOCK_COLUMNS)}) "
                     f"VALUES ({', '.join('?' * len(_STOCK_COLUMNS))})", values)
    return len(values)


def stock_snapshots(conn: sqlite3.Connection, since: str | None = None) -> list[dict]:
    """Every stored stock row from `since` on, oldest poll first."""
    return [dict(r) for r in conn.execute(
        "SELECT * FROM stock_snapshots WHERE ts >= ? ORDER BY ts, type_id", (since or "",))]


def watchlist_changes(conn: sqlite3.Connection) -> dict[int, str]:
    """type id -> 'add' | 'exclude', for the types a person changed."""
    return {int(r[0]): r[1] for r in conn.execute("SELECT type_id, mode FROM watchlist")}


def set_watchlist(conn: sqlite3.Connection, type_id: int, mode: str | None, changed: str) -> None:
    """Add or exclude one type by hand; `mode=None` forgets the change, back to the automatic rule."""
    if mode is None:
        conn.execute("DELETE FROM watchlist WHERE type_id = ?", (type_id,))
        return
    conn.execute("INSERT INTO watchlist (type_id, mode, changed) VALUES (?, ?, ?) "
                 "ON CONFLICT (type_id) DO UPDATE SET mode = excluded.mode, changed = excluded.changed",
                 (type_id, mode, changed))


def insert_pi_poll(conn: sqlite3.Connection, ts: str, as_of: str, sources: Iterable[str],
                   rows: Mapping[int, tuple[int, int]]) -> int:
    """Store one complete holdings poll: type -> (held, listed). A repeated stamp replaces its rows."""
    conn.execute("DELETE FROM pi_holdings WHERE ts = ?", (ts,))
    conn.execute("INSERT OR REPLACE INTO pi_polls (ts, as_of, sources) VALUES (?, ?, ?)",
                 (ts, as_of, json.dumps(sorted(sources))))
    values = [(ts, int(t), int(h), int(l)) for t, (h, l) in sorted(rows.items()) if h or l]
    conn.executemany("INSERT INTO pi_holdings (ts, type_id, held, listed) VALUES (?, ?, ?, ?)", values)
    return len(values)


def pi_polls(conn: sqlite3.Connection) -> list[dict]:
    """Every stored holdings poll, oldest `as_of` first: {ts, as_of, sources, holdings: {type: held +
    listed}, held: {type: held}, listed: {type: listed}}."""
    polls = {r["ts"]: {"ts": r["ts"], "as_of": r["as_of"], "sources": json.loads(r["sources"]),
                       "holdings": {}, "held": {}, "listed": {}}
             for r in conn.execute("SELECT ts, as_of, sources FROM pi_polls")}
    for r in conn.execute("SELECT ts, type_id, held, listed FROM pi_holdings"):
        poll = polls.get(r["ts"])
        if poll is None:
            continue
        poll["held"][r["type_id"]] = r["held"]
        poll["listed"][r["type_id"]] = r["listed"]
        poll["holdings"][r["type_id"]] = r["held"] + r["listed"]
    return sorted(polls.values(), key=lambda p: (p["as_of"], p["ts"]))


def set_contract_scope(conn: sqlite3.Connection, contract_id: int, scope: str,
                       note: str = "", recorded_at: str = "") -> dict:
    """Attribute a contract id to a business scope (`planetary`, `invention`, `other`, `overhead`)."""
    if scope not in CONTRACT_SCOPES:
        raise ValueError(f"unknown contract scope {scope!r} (expected {', '.join(CONTRACT_SCOPES)})")
    cid = int(contract_id)
    conn.execute("INSERT INTO contract_scopes (contract_id, scope, note, recorded_at) VALUES (?, ?, ?, ?) "
                 "ON CONFLICT (contract_id) DO UPDATE SET scope = excluded.scope, note = excluded.note, "
                 "recorded_at = excluded.recorded_at", (cid, scope, note or "", recorded_at))
    return {"contract_id": cid, "scope": scope, "note": note or "", "recorded_at": recorded_at}


def delete_contract_scope(conn: sqlite3.Connection, contract_id: int) -> bool:
    """Remove a contract id's scope tag; returns True when a row was deleted."""
    cur = conn.execute("DELETE FROM contract_scopes WHERE contract_id = ?", (int(contract_id),))
    return cur.rowcount > 0


def contract_scopes(conn: sqlite3.Connection) -> dict[int, dict]:
    """Every tagged contract id: {contract_id: {contract_id, scope, note, recorded_at}}."""
    return {int(r["contract_id"]): dict(r)
            for r in conn.execute("SELECT contract_id, scope, note, recorded_at FROM contract_scopes")}


_COURIER_REWARD_REFS = ("contract_reward", "contract_reward_deposited", "contract_reward_refund")
_COURIER_FEE_REFS = ("contract_brokers_fee", "contract_brokers_fee_corp", "contract_sales_tax")


def courier_contracts(conn: sqlite3.Connection, since: str | None = None,
                      untagged_only: bool = False, limit: int | None = None) -> list[dict]:
    """Courier contracts seen in the journal, newest first, joined with any `contract_scopes` tag."""
    try:
        tags = contract_scopes(conn)
    except sqlite3.OperationalError:
        tags = {}
    all_refs = _COURIER_REWARD_REFS + _COURIER_FEE_REFS
    placeholders = ",".join("?" for _ in all_refs)
    rows = conn.execute(
        f"SELECT wallet, date, ref_type, amount, context_id FROM journal "
        f"WHERE context_id_type = 'contract_id' AND context_id IS NOT NULL "
        f"AND ref_type IN ({placeholders}) ORDER BY date DESC, id DESC",
        all_refs,
    ).fetchall()
    by_id: dict[int, dict] = {}
    for r in rows:
        cid = int(r["context_id"])
        rec = by_id.setdefault(cid, {
            "contract_id": cid, "wallet": r["wallet"], "date": r["date"],
            "reward": 0.0, "fees": 0.0, "has_reward": False,
        })
        if r["date"] > rec["date"]:
            rec["date"] = r["date"]
        amt = float(r["amount"] or 0.0)
        if r["ref_type"] in _COURIER_REWARD_REFS:
            rec["reward"] += amt
            rec["has_reward"] = True
        else:
            rec["fees"] += amt
    out = []
    for cid, rec in by_id.items():
        tag = tags.get(cid)
        if not rec["has_reward"] and tag is None:
            continue
        if since and rec["date"] < since:
            continue
        if untagged_only and tag is not None:
            continue
        out.append({
            "contract_id": cid,
            "date": rec["date"],
            "wallet": rec["wallet"],
            "reward": rec["reward"],
            "fees": rec["fees"],
            "total": rec["reward"] + rec["fees"],
            "scope": tag["scope"] if tag else None,
            "note": tag["note"] if tag else "",
        })
    out.sort(key=lambda r: (r["date"], r["contract_id"]), reverse=True)
    return out[:limit] if limit is not None else out
