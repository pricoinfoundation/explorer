"""Pricoin explorer indexer.

Walks new blocks from pricoind via JSON-RPC and writes (blocks, txs,
key_images, outputs) into the SQLite explorer DB. Detects reorgs by
comparing the stored hash at height H against `getblockhash(H)` and
rewinds the DB rows from the divergence point.

Usage:
    python3 priexplorerd.py [--config explorer.ini] [--once]

Defaults to looping every CONFIG poll_seconds; pass --once to walk to
the current tip and exit.
"""
from __future__ import annotations

import argparse
import configparser
import logging
import os
import signal
import sys
import time
from typing import Any

import db
from rpc import PricoinRPC, RPCError

log = logging.getLogger("priexplorerd")


def load_config(path: str) -> dict[str, Any]:
    cp = configparser.ConfigParser()
    cp.read(path)
    s = cp["explorer"] if "explorer" in cp else cp["DEFAULT"]
    return {
        "datadir":       os.path.expanduser(s.get("datadir", "~/.pricoin")),
        "rpc_host":      s.get("rpc_host", "127.0.0.1"),
        "rpc_port":      s.getint("rpc_port", 8332),
        "rpc_user":      s.get("rpc_user", "") or None,
        "rpc_password":  s.get("rpc_password", "") or None,
        "db_path":       os.path.expanduser(s.get("db_path", "./pricoin_explorer.sqlite")),
        "poll_seconds":  s.getint("poll_seconds", 5),
        "batch_blocks":  s.getint("batch_blocks", 200),
    }


def parse_coinbase_message(script_hex: str) -> str:
    """Extract printable ASCII runs of >= 4 chars from the coinbase scriptSig
    so the explorer can show miner-claimed text without dumping raw hex."""
    try:
        raw = bytes.fromhex(script_hex)
    except ValueError:
        return ""
    out, run = [], []
    for b in raw:
        if 0x20 <= b < 0x7f:
            run.append(chr(b))
        else:
            if len(run) >= 4:
                out.append("".join(run))
            run = []
    if len(run) >= 4:
        out.append("".join(run))
    return " · ".join(out)


def coin_to_sat(v: float | int | str | None) -> int | None:
    """Bitcoin Core RPC returns values as PRIC (8-decimal float). Round to sat."""
    if v is None:
        return None
    return int(round(float(v) * 100_000_000))


def index_block(conn, rpc: PricoinRPC, blk: dict[str, Any]) -> None:
    """Write one block (and its txs / key_images / outputs) to the DB.
    Caller wraps in db.transaction() for atomicity."""
    height = blk["height"]
    block_hash = blk["hash"]
    n_bits_int = int(blk["bits"], 16) if isinstance(blk["bits"], str) else int(blk["bits"])

    conn.execute("""
        INSERT OR REPLACE INTO blocks
        (height, hash, prev_hash, merkle_root, time, n_bits, nonce, version,
         size, weight, tx_count, difficulty, chainwork)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (
        height, block_hash, blk.get("previousblockhash"), blk["merkleroot"],
        blk["time"], f"{n_bits_int:08x}", blk["nonce"], blk["version"],
        blk["size"], blk.get("weight"), blk["nTx"], blk.get("difficulty"),
        blk.get("chainwork"),
    ))

    txs = blk["tx"]
    for pos, tx in enumerate(txs):
        index_tx(conn, height, pos, tx)


def index_tx(conn, height: int, position: int, tx: dict[str, Any]) -> None:
    txid = tx["txid"]
    version = tx["version"]
    is_coinbase = 1 if (tx["vin"] and "coinbase" in tx["vin"][0]) else 0
    size = tx.get("size")
    vsize = tx.get("vsize")

    coinbase_amount = None
    coinbase_message = None
    if is_coinbase:
        # Sum the transparent vout values for the subsidy line on block pages.
        coinbase_amount = sum((coin_to_sat(o["value"]) or 0) for o in tx["vout"])
        coinbase_message = parse_coinbase_message(
            tx["vin"][0].get("coinbase", "")) or None

    n_inputs = len(tx["vin"])
    n_outputs_transparent = len(tx["vout"])
    n_ring_inputs = 0
    ring_size = None
    n_outputs_ct = 0
    transparent_fee = None

    bundle = tx.get("ct_bundle")
    if version == 4 and bundle is not None:
        rings = bundle.get("ring_inputs", [])
        n_ring_inputs = len(rings)
        if rings:
            ring_size = max((r.get("ring_size", 0) for r in rings), default=None)
        n_outputs_ct = len(bundle.get("outputs", []))
        transparent_fee = coin_to_sat(bundle.get("transparent_fee"))

    n_outputs = n_outputs_ct if version == 4 else n_outputs_transparent
    # For v4 inputs, n_inputs from vin includes placeholders. Prefer the ring count.
    if version == 4:
        n_inputs = n_ring_inputs

    conn.execute("""
        INSERT OR REPLACE INTO txs
        (txid, block_height, block_position, version, is_coinbase, size, vsize,
         n_inputs, n_outputs, n_ring_inputs, ring_size, transparent_fee,
         coinbase_amount, coinbase_message)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (txid, height, position, version, is_coinbase, size, vsize,
          n_inputs, n_outputs, n_ring_inputs, ring_size, transparent_fee,
          coinbase_amount, coinbase_message))

    if version == 4 and bundle is not None:
        for input_idx, ri in enumerate(bundle.get("ring_inputs", [])):
            ki = ri.get("key_image")
            if ki:
                conn.execute("""
                    INSERT OR REPLACE INTO key_images
                    (key_image, txid, block_height, input_index)
                    VALUES (?, ?, ?, ?)
                """, (ki, txid, height, input_idx))

        for o in bundle.get("outputs", []):
            conn.execute("""
                INSERT OR REPLACE INTO outputs
                (txid, out_index, block_height, is_v4, one_time_pub, commitment,
                 value, script_addr)
                VALUES (?, ?, ?, 1, ?, ?, NULL, NULL)
            """, (txid, o["n"], height, o.get("one_time_pubkey"), o.get("commitment")))
    else:
        # Transparent (coinbase or legacy). Record vout values + addresses if any.
        for o in tx["vout"]:
            spk = o.get("scriptPubKey", {})
            addr = spk.get("address")
            conn.execute("""
                INSERT OR REPLACE INTO outputs
                (txid, out_index, block_height, is_v4, one_time_pub, commitment,
                 value, script_addr)
                VALUES (?, ?, ?, 0, NULL, NULL, ?, ?)
            """, (txid, o["n"], height, coin_to_sat(o["value"]), addr))


def find_common_ancestor(conn, rpc: PricoinRPC, stored_tip: int) -> int:
    """Walk back from `stored_tip` until our stored hash matches the RPC's.
    Returns the height of the highest matching block."""
    h = stored_tip
    while h >= 0:
        row = db.block_at(conn, h)
        if row is None:
            h -= 1
            continue
        try:
            rpc_hash = rpc.call("getblockhash", h)
        except RPCError:
            return h - 1  # height beyond chain — peel back
        if rpc_hash == row["hash"]:
            return h
        h -= 1
    return -1


def step(conn, rpc: PricoinRPC, *, batch: int) -> int:
    """Index up to `batch` new blocks past our current tip. Returns count
    indexed."""
    chain_tip = rpc.call("getblockcount")
    stored_tip = db.tip_height(conn)

    if stored_tip is None:
        next_height = 0
    else:
        anc = find_common_ancestor(conn, rpc, stored_tip)
        if anc < stored_tip:
            log.warning("Reorg detected: rewinding from height %d (stored tip was %d)",
                        anc + 1, stored_tip)
            with db.transaction(conn):
                db.delete_from_height(conn, anc + 1)
        next_height = anc + 1

    if next_height > chain_tip:
        return 0

    end = min(chain_tip, next_height + batch - 1)
    for h in range(next_height, end + 1):
        block_hash = rpc.call("getblockhash", h)
        blk = rpc.call("getblock", block_hash, 2)  # verbosity 2 → tx details
        with db.transaction(conn):
            index_block(conn, rpc, blk)
        if h % 100 == 0 or h == end:
            log.info("indexed height=%d hash=%s nTx=%d", h, block_hash[:16], blk["nTx"])
    return end - next_height + 1


def run(cfg: dict[str, Any], *, once: bool) -> None:
    rpc = PricoinRPC.from_config(
        datadir=cfg["datadir"], host=cfg["rpc_host"], port=cfg["rpc_port"],
        rpcuser=cfg["rpc_user"], rpcpassword=cfg["rpc_password"])
    conn = db.connect(cfg["db_path"], write=True)
    db.set_meta(conn, "schema_version", "1")

    stop = False
    def handle_signal(*_):
        nonlocal stop
        stop = True
        log.info("shutdown requested")
    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    while not stop:
        try:
            n = step(conn, rpc, batch=cfg["batch_blocks"])
            db.set_meta(conn, "last_run_unix", str(int(time.time())))
            if once:
                log.info("--once: indexed %d blocks; exiting", n)
                return
            if n == 0:
                time.sleep(cfg["poll_seconds"])
        except RPCError as e:
            log.error("RPC error: %s — retrying in %ds", e, cfg["poll_seconds"])
            time.sleep(cfg["poll_seconds"])
        except Exception:
            log.exception("indexer crashed; backing off 30s")
            time.sleep(30)


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--config", default=os.path.join(os.path.dirname(__file__), "explorer.ini"))
    p.add_argument("--once", action="store_true",
                   help="Walk to current tip and exit (otherwise loop forever)")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S")
    cfg = load_config(args.config)
    log.info("config: db=%s datadir=%s rpc=%s:%d",
             cfg["db_path"], cfg["datadir"], cfg["rpc_host"], cfg["rpc_port"])

    run(cfg, once=args.once)
    return 0


if __name__ == "__main__":
    sys.exit(main())
