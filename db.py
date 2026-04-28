"""SQLite schema + connection helpers for the Pricoin explorer."""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS blocks (
    height       INTEGER PRIMARY KEY,
    hash         TEXT UNIQUE NOT NULL,
    prev_hash    TEXT,
    merkle_root  TEXT,
    time         INTEGER,
    n_bits       TEXT,        -- 8-char hex (e.g. "207fffff") to dodge int32 overflow
    nonce        INTEGER,
    version      INTEGER,
    size         INTEGER,
    weight       INTEGER,
    tx_count     INTEGER,
    difficulty   REAL,
    chainwork    TEXT
);
CREATE INDEX IF NOT EXISTS idx_blocks_hash ON blocks(hash);
CREATE INDEX IF NOT EXISTS idx_blocks_time ON blocks(time);

CREATE TABLE IF NOT EXISTS txs (
    txid             TEXT PRIMARY KEY,
    block_height     INTEGER NOT NULL,
    block_position   INTEGER NOT NULL,   -- index in block.vtx
    version          INTEGER NOT NULL,
    is_coinbase      INTEGER NOT NULL,
    size             INTEGER,
    vsize            INTEGER,
    n_inputs         INTEGER,            -- vin.size() (placeholders for v4)
    n_outputs        INTEGER,            -- vout.size() for transparent, ct outputs for v4
    n_ring_inputs    INTEGER,            -- v4 ring_inputs count
    ring_size        INTEGER,            -- v4 ring size (max across rings; uniform in practice)
    transparent_fee  INTEGER,            -- v4: cleartext fee in sats; NULL for coinbase/non-v4
    coinbase_amount  INTEGER,            -- coinbase only
    coinbase_message TEXT,               -- decoded ASCII portion of coinbase scriptSig
    FOREIGN KEY(block_height) REFERENCES blocks(height) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_txs_block ON txs(block_height);

CREATE TABLE IF NOT EXISTS key_images (
    key_image     TEXT NOT NULL,
    txid          TEXT NOT NULL,
    block_height  INTEGER NOT NULL,
    input_index   INTEGER NOT NULL,
    PRIMARY KEY (key_image),
    FOREIGN KEY(block_height) REFERENCES blocks(height) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_ki_block ON key_images(block_height);
CREATE INDEX IF NOT EXISTS idx_ki_tx ON key_images(txid);

CREATE TABLE IF NOT EXISTS outputs (
    txid           TEXT NOT NULL,
    out_index      INTEGER NOT NULL,
    block_height   INTEGER NOT NULL,
    is_v4          INTEGER NOT NULL,
    one_time_pub   TEXT,        -- v4 only
    commitment     TEXT,        -- v4 only
    value          INTEGER,     -- transparent only
    script_addr    TEXT,        -- transparent only
    PRIMARY KEY (txid, out_index),
    FOREIGN KEY(block_height) REFERENCES blocks(height) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_outputs_block ON outputs(block_height);
CREATE INDEX IF NOT EXISTS idx_outputs_otp ON outputs(one_time_pub);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


def connect(path: str, *, write: bool = False) -> sqlite3.Connection:
    """Open a connection. The indexer uses write=True; the web app uses read-only."""
    if write:
        conn = sqlite3.connect(path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA foreign_keys = ON")
        # Apply schema (idempotent).
        conn.executescript(SCHEMA)
    else:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10.0)
        conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Wrap a block insert in BEGIN/COMMIT for atomicity (and speed)."""
    conn.execute("BEGIN")
    try:
        yield conn
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value))


def tip_height(conn: sqlite3.Connection) -> int | None:
    row = conn.execute("SELECT MAX(height) AS h FROM blocks").fetchone()
    return row["h"]


def block_at(conn: sqlite3.Connection, height: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM blocks WHERE height = ?", (height,)).fetchone()


def delete_from_height(conn: sqlite3.Connection, height: int) -> None:
    """Reorg helper — wipes blocks/txs/key_images/outputs from `height` onward."""
    conn.execute("DELETE FROM blocks WHERE height >= ?", (height,))
    # Cascades clean txs / key_images / outputs via FK.
