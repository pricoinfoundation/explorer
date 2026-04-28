"""Pricoin block explorer — Flask web app.

Reads from the SQLite DB written by `priexplorerd.py`. Falls through to
live RPC for the per-tx CT bundle (key images, commitments, one-time
pubs, ring members) since those are bulky and we don't store the full
ring lists in SQLite.

Run with:
    flask --app app run --host 0.0.0.0 --port 5000
"""
from __future__ import annotations

import configparser
import os
import re
from typing import Any

from flask import Flask, abort, redirect, render_template, request, url_for

import db
import format as fmt_helpers
from rpc import PricoinRPC, RPCError

HEX_RE = re.compile(r"^[0-9a-fA-F]+$")


def load_config(path: str) -> dict[str, Any]:
    cp = configparser.ConfigParser()
    cp.read(path)
    s = cp["explorer"] if "explorer" in cp else cp["DEFAULT"]
    return {
        "datadir":      os.path.expanduser(s.get("datadir", "~/.pricoin")),
        "rpc_host":     s.get("rpc_host", "127.0.0.1"),
        "rpc_port":     s.getint("rpc_port", 8332),
        "rpc_user":     s.get("rpc_user", "") or None,
        "rpc_password": s.get("rpc_password", "") or None,
        "db_path":      os.path.expanduser(s.get("db_path", "./pricoin_explorer.sqlite")),
    }


def create_app(config_path: str | None = None) -> Flask:
    app = Flask(__name__, static_folder="static", template_folder="templates")
    cfg_path = config_path or os.environ.get("EXPLORER_CONFIG") or \
        os.path.join(os.path.dirname(__file__), "explorer.ini")
    cfg = load_config(cfg_path)
    app.config["EXPLORER"] = cfg
    fmt_helpers.install(app)

    def get_db():
        return db.connect(cfg["db_path"], write=False)

    def get_rpc() -> PricoinRPC:
        return PricoinRPC.from_config(
            datadir=cfg["datadir"], host=cfg["rpc_host"], port=cfg["rpc_port"],
            rpcuser=cfg["rpc_user"], rpcpassword=cfg["rpc_password"], timeout=10.0)

    # ---------- pages ----------

    @app.route("/")
    def home():
        conn = get_db()
        latest = conn.execute(
            "SELECT * FROM blocks ORDER BY height DESC LIMIT 25").fetchall()
        stats = _stats(conn)
        return render_template("home.html", latest=latest, stats=stats)

    @app.route("/blocks")
    def blocks():
        conn = get_db()
        try:
            page = max(1, int(request.args.get("page", 1)))
        except ValueError:
            page = 1
        per_page = 50
        total = conn.execute("SELECT COUNT(*) AS n FROM blocks").fetchone()["n"]
        offset = (page - 1) * per_page
        rows = conn.execute(
            "SELECT * FROM blocks ORDER BY height DESC LIMIT ? OFFSET ?",
            (per_page, offset)).fetchall()
        return render_template("blocks.html", blocks=rows, page=page,
                               per_page=per_page, total=total)

    @app.route("/block/<ident>")
    def block(ident: str):
        conn = get_db()
        row = _resolve_block(conn, ident)
        if row is None:
            abort(404)
        txs = conn.execute(
            "SELECT * FROM txs WHERE block_height = ? ORDER BY block_position",
            (row["height"],)).fetchall()
        # Adjacency for next/prev nav.
        prev_row = conn.execute(
            "SELECT height, hash FROM blocks WHERE height = ?",
            (row["height"] - 1,)).fetchone()
        next_row = conn.execute(
            "SELECT height, hash FROM blocks WHERE height = ?",
            (row["height"] + 1,)).fetchone()
        return render_template("block.html", block=row, txs=txs,
                               prev=prev_row, next=next_row)

    @app.route("/tx/<txid>")
    def tx(txid: str):
        if not (HEX_RE.match(txid) and len(txid) == 64):
            abort(404)
        conn = get_db()
        row = conn.execute("SELECT * FROM txs WHERE txid = ?", (txid,)).fetchone()
        if row is None:
            # Mempool fallthrough — try live RPC.
            try:
                bundle = _live_tx(get_rpc(), txid)
            except RPCError:
                abort(404)
            return render_template("tx.html", row=None, tx=bundle, in_mempool=True)
        # Always pull live for the v4 bundle (rings, KIs, commitments).
        try:
            bundle = _live_tx(get_rpc(), txid)
        except RPCError:
            bundle = None
        outputs = conn.execute(
            "SELECT * FROM outputs WHERE txid = ? ORDER BY out_index",
            (txid,)).fetchall()
        kis = conn.execute(
            "SELECT * FROM key_images WHERE txid = ? ORDER BY input_index",
            (txid,)).fetchall()
        return render_template("tx.html", row=row, tx=bundle, outputs=outputs,
                               key_images=kis, in_mempool=False)

    @app.route("/keyimage/<ki>")
    def key_image(ki: str):
        if not (HEX_RE.match(ki) and len(ki) in (64, 66)):
            abort(404)
        conn = get_db()
        row = conn.execute(
            "SELECT * FROM key_images WHERE key_image = ?", (ki,)).fetchone()
        block_row = None
        tx_row = None
        if row is not None:
            block_row = conn.execute(
                "SELECT * FROM blocks WHERE height = ?",
                (row["block_height"],)).fetchone()
            tx_row = conn.execute(
                "SELECT * FROM txs WHERE txid = ?", (row["txid"],)).fetchone()
        return render_template("keyimage.html", ki=ki, row=row,
                               block=block_row, tx=tx_row)

    @app.route("/search")
    def search():
        q = (request.args.get("q") or "").strip()
        if not q:
            return redirect(url_for("home"))
        conn = get_db()
        # Numeric → height
        if q.isdigit():
            row = db.block_at(conn, int(q))
            if row is not None:
                return redirect(url_for("block", ident=str(row["height"])))
        # Hex of length 64 — could be block hash, txid, or KI without 0x prefix
        if HEX_RE.match(q) and len(q) == 64:
            if conn.execute(
                    "SELECT 1 FROM blocks WHERE hash = ?", (q,)).fetchone():
                return redirect(url_for("block", ident=q))
            if conn.execute(
                    "SELECT 1 FROM txs WHERE txid = ?", (q,)).fetchone():
                return redirect(url_for("tx", txid=q))
            if conn.execute(
                    "SELECT 1 FROM key_images WHERE key_image = ?", (q,)).fetchone():
                return redirect(url_for("key_image", ki=q))
            # Live RPC fall-through for txids in the mempool.
            try:
                _live_tx(get_rpc(), q)
                return redirect(url_for("tx", txid=q))
            except RPCError:
                pass
        # Compressed-pubkey-shaped (66 hex) → key image
        if HEX_RE.match(q) and len(q) == 66:
            if conn.execute(
                    "SELECT 1 FROM key_images WHERE key_image = ?", (q,)).fetchone():
                return redirect(url_for("key_image", ki=q))
        return render_template("search_results.html", q=q, found=False)

    @app.route("/stats")
    def stats():
        conn = get_db()
        s = _stats(conn)
        # Privacy stats: ring-size distribution, output count, KI count
        ki_total = conn.execute(
            "SELECT COUNT(*) AS n FROM key_images").fetchone()["n"]
        v4_outputs = conn.execute(
            "SELECT COUNT(*) AS n FROM outputs WHERE is_v4 = 1").fetchone()["n"]
        ring_dist = conn.execute(
            "SELECT ring_size, COUNT(*) AS n FROM txs "
            "WHERE ring_size IS NOT NULL GROUP BY ring_size "
            "ORDER BY ring_size").fetchall()
        v4_count = conn.execute(
            "SELECT COUNT(*) AS n FROM txs WHERE version = 4").fetchone()["n"]
        coinbase_count = conn.execute(
            "SELECT COUNT(*) AS n FROM txs WHERE is_coinbase = 1").fetchone()["n"]
        return render_template("stats.html", stats=s, ki_total=ki_total,
                               v4_outputs=v4_outputs, ring_dist=ring_dist,
                               v4_count=v4_count, coinbase_count=coinbase_count)

    @app.route("/api/circulation")
    def api_circulation():
        from flask import Response
        conn = get_db()
        sats = _circulation_sats(db.tip_height(conn))
        return Response(f"{sats / 100_000_000:.8f}", mimetype="text/plain")

    @app.route("/api/height")
    def api_height():
        from flask import Response
        conn = get_db()
        h = db.tip_height(conn)
        return Response(str(h if h is not None else 0), mimetype="text/plain")

    @app.route("/api/blocktime")
    def api_blocktime():
        from flask import Response
        conn = get_db()
        h = db.tip_height(conn)
        b = db.block_at(conn, h) if h is not None else None
        return Response(str(b["time"] if b else 0), mimetype="text/plain")

    @app.route("/api/supply.json")
    def api_supply_json():
        import time as _time
        from flask import jsonify
        conn = get_db()
        h = db.tip_height(conn)
        b = db.block_at(conn, h) if h is not None else None
        sats = _circulation_sats(h)
        bt = b["time"] if b else None
        return jsonify({
            "ticker": "PRIC",
            "height": h,
            "block_time": bt,
            "block_age_seconds": (int(_time.time()) - bt) if bt else None,
            "circulating_supply": sats / 100_000_000,
            "circulating_supply_sats": sats,
            "max_supply": PRICOIN_MAX_SUPPLY_SATS / 100_000_000,
            "max_supply_sats": PRICOIN_MAX_SUPPLY_SATS,
        })

    @app.errorhandler(404)
    def not_found(_e):
        return render_template("404.html"), 404

    return app


# ---------- helpers ----------

PRICOIN_HALVING_INTERVAL = 840000
PRICOIN_INITIAL_SUBSIDY_SATS = 50 * 100_000_000


PRICOIN_MAX_SUPPLY_SATS = sum(
    (PRICOIN_INITIAL_SUBSIDY_SATS >> i) * PRICOIN_HALVING_INTERVAL
    for i in range(64) if (PRICOIN_INITIAL_SUBSIDY_SATS >> i) > 0)


def _circulation_sats(tip_height):
    """Total emitted subsidy through tip_height (inclusive).
    Coinbase is transparent on Pricoin so this is the entire
    circulating supply. Deterministic from height; matches
    consensus GetBlockSubsidy exactly."""
    if tip_height is None or tip_height < 0:
        return 0
    total = 0
    h = 0
    subsidy = PRICOIN_INITIAL_SUBSIDY_SATS
    while subsidy > 0 and h <= tip_height:
        epoch_end = min(h + PRICOIN_HALVING_INTERVAL - 1, tip_height)
        total += subsidy * (epoch_end - h + 1)
        h = epoch_end + 1
        subsidy //= 2
    return total


def _stats(conn) -> dict[str, Any]:
    tip = db.tip_height(conn)
    tip_block = db.block_at(conn, tip) if tip is not None else None
    last_run = db.get_meta(conn, "last_run_unix")
    return {
        "tip_height": tip,
        "circulation_sats": _circulation_sats(tip),
        "tip_hash": tip_block["hash"] if tip_block else None,
        "tip_time": tip_block["time"] if tip_block else None,
        "tip_difficulty": tip_block["difficulty"] if tip_block else None,
        "indexer_last_run": int(last_run) if last_run else None,
    }


def _resolve_block(conn, ident: str):
    if ident.isdigit():
        return db.block_at(conn, int(ident))
    if HEX_RE.match(ident) and len(ident) == 64:
        return conn.execute(
            "SELECT * FROM blocks WHERE hash = ?", (ident,)).fetchone()
    return None


def _live_tx(rpc: PricoinRPC, txid: str) -> dict[str, Any] | None:
    """Pull the full v4 bundle from pricoind. We don't store rings in SQLite
    because they're per-tx, bulky, and we'd have to chase ring members anyway."""
    try:
        return rpc.call("getrawtransaction", txid, True)
    except RPCError:
        return None


# WSGI / `flask --app app` entry point
app = create_app()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)), debug=True)
