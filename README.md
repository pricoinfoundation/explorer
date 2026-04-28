# Pricoin Explorer

Block explorer for the privacy-mandatory [Pricoin](https://pricoin.org) chain.
Two-process design: a small indexer (`priexplorerd.py`) walks new blocks from
`pricoind` over JSON-RPC and writes them to SQLite; a Flask app (`app.py`)
serves the website from that DB, falling through to live RPC for per-tx CT
bundle details.

---

## What's explorable

v4 transactions hide amounts (Pedersen commitments), recipients (one-time
stealth pubkeys — there are no on-chain addresses), and which prior outputs
were spent (only key images are visible). So this explorer surfaces:

- **Blocks** — height, hash, time, difficulty, RandomX nonce/nBits, tx list
- **Transactions** — version, size, ring inputs (with key images, ring
  members), CT outputs (one-time pubkeys + commitments), transparent fee
- **Key-image lookup** — has this KI been spent on-chain, and where?
- **Network stats** — tip, indexed KI count, ring-size distribution

There are no "address" pages, no "rich list", no "balance for X" — those
would be empty or misleading on a privacy-mandatory chain.

---

## Requirements

- A running `pricoind` (or `pricoin-qt` with `-server=1`) — the indexer reads
  blocks via its JSON-RPC interface
- Python 3.10+ (only stdlib + Flask)
- ~50 MB free disk space for the SQLite DB on a small chain (grows roughly
  linear with block count)

---

## Run it

### 1. Start pricoind

```bash
pricoind -daemon
```

The default datadir is `~/.pricoin` and the default RPC port is 8332. If
yours differ, you'll override them in `explorer.ini` below.

### 2. Install Python deps

```bash
cd ~/pricoinexplorer
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
```

### 3. Configure

`explorer.ini` ships with sensible defaults that match a stock `pricoind`
mainnet install. Edit if your setup differs:

```ini
[explorer]
datadir      = ~/.pricoin              # for cookie auth
rpc_host     = 127.0.0.1
rpc_port     = 8332
rpc_user     =                         # optional, overrides cookie auth
rpc_password =
db_path      = ./pricoin_explorer.sqlite
poll_seconds = 5                       # poll interval once caught up
batch_blocks = 200                     # max blocks per index round
```

For testnet/regtest, swap `rpc_port` (18332 testnet, 18443 regtest) and
point `datadir` at the right subdir (`~/.pricoin/testnet3`,
`~/.pricoin/regtest`, etc. — wherever `.cookie` is written).

### 4. Run the indexer

```bash
python3 priexplorerd.py -v
```

It walks from the stored tip (or genesis on first run) up to the chain tip,
then polls every `poll_seconds`. Pass `--once` to catch up and exit
(useful for cron). Reorgs are detected automatically by walking back until
the stored hash at height H matches `getblockhash(H)`, then rolling forward
again — no manual intervention needed.

### 5. Run the web app

In a second shell:

```bash
cd ~/pricoinexplorer
. .venv/bin/activate
python3 app.py
```

Open http://127.0.0.1:5000.

For production, swap the dev server for gunicorn or uwsgi. The DB is
read-only from the app's side, so multiple workers are fine:

```bash
pip install gunicorn
gunicorn --workers 4 --bind 127.0.0.1:5000 'app:app'
```

---

## Configuration overrides

Both processes read `./explorer.ini` from the working directory by default.
You can override:

- `priexplorerd.py --config /path/to/file.ini`
- `EXPLORER_CONFIG=/path/to/file.ini python3 app.py`
- `PORT=5099 python3 app.py` — bind to a different port

---

## Running as systemd services

```ini
# /etc/systemd/system/priexplorerd.service
[Unit]
Description=Pricoin explorer indexer
After=network.target pricoind.service
Requires=pricoind.service

[Service]
Type=simple
User=pricoin
WorkingDirectory=/home/pricoin/pricoinexplorer
ExecStart=/home/pricoin/pricoinexplorer/.venv/bin/python3 priexplorerd.py
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
```

```ini
# /etc/systemd/system/pricoinexplorer.service
[Unit]
Description=Pricoin explorer web app
After=network.target priexplorerd.service

[Service]
Type=simple
User=pricoin
WorkingDirectory=/home/pricoin/pricoinexplorer
ExecStart=/home/pricoin/pricoinexplorer/.venv/bin/gunicorn \
  --workers 4 --bind 127.0.0.1:5000 app:app
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
```

Then:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now priexplorerd pricoinexplorer
sudo journalctl -u priexplorerd -f
```

---

## Troubleshooting

**`No cookie at ~/.pricoin/.cookie and no rpcuser/rpcpassword`** — pricoind
isn't running, or its datadir is somewhere else. Either start it, or set
`datadir` in `explorer.ini` to the right path. Or set `rpc_user` /
`rpc_password` to bypass cookie auth.

**Indexer says `RPC error: getblock: ...`** — the daemon is up but RPC
returned an error. Common cause: pricoind is still in `-reindex` and
hasn't accepted RPC calls yet. Indexer retries every `poll_seconds`.

**Web app shows "No blocks indexed yet"** — the indexer hasn't run, or
it's pointing at a different `db_path` than the web app. Run
`priexplorerd.py --once -v` and check the log line for the actual path.

**Tx page renders nothing under "Ring inputs"** — only v4 confidential
transactions have ring inputs. Coinbase and any pre-v4 txs simply don't
have them.

**Reorg suspected but not caught** — the indexer rewinds when the stored
hash at height H differs from `getblockhash(H)`. If you want to force a
re-index, just delete `pricoin_explorer.sqlite` and re-run; the indexer
walks from genesis again (~1s/block on a small chain).

---

## Layout

```
pricoinexplorer/
├── README.md
├── requirements.txt        # Flask
├── explorer.ini            # config (commit-safe; no secrets)
├── priexplorerd.py         # indexer (long-running)
├── app.py                  # Flask web app
├── rpc.py                  # JSON-RPC client (cookie auth)
├── db.py                   # SQLite schema + helpers
├── format.py               # Jinja filters (pric, age, short hex, …)
├── templates/              # base, home, blocks, block, tx, keyimage, stats, …
└── static/                 # style.css, logos, favicons
```

The DB schema lives in `db.py`. Four content tables (`blocks`, `txs`,
`key_images`, `outputs`) plus a `meta` key-value table. Foreign keys
cascade on delete, so reorg rollback is one `DELETE FROM blocks WHERE
height >= ?`.

Per-tx CT bundle details (full ring listings, commitments, one-time
pubkeys) are pulled live from `getrawtransaction` rather than stored —
they're per-tx, bulky, and the explorer would have to chase ring members
anyway.
