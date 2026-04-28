"""JSON-RPC client for pricoind. Cookie-auth or user/pass."""
from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request
from typing import Any


class RPCError(Exception):
    pass


class PricoinRPC:
    def __init__(self, url: str, auth: str, timeout: float = 60.0):
        self.url = url
        self.auth = auth
        self.timeout = timeout
        self._id = 0

    @classmethod
    def from_config(cls, datadir: str, host: str = "127.0.0.1", port: int = 8332,
                    rpcuser: str | None = None, rpcpassword: str | None = None,
                    timeout: float = 60.0) -> "PricoinRPC":
        if rpcuser and rpcpassword:
            auth = f"{rpcuser}:{rpcpassword}"
        else:
            cookie_path = os.path.join(os.path.expanduser(datadir), ".cookie")
            try:
                with open(cookie_path, "r") as f:
                    auth = f.read().strip()
            except FileNotFoundError as e:
                raise RPCError(
                    f"No cookie at {cookie_path} and no rpcuser/rpcpassword. "
                    f"Is pricoind running? Did you set datadir?") from e
        url = f"http://{host}:{port}/"
        return cls(url, auth, timeout=timeout)

    def call(self, method: str, *params: Any) -> Any:
        self._id += 1
        body = json.dumps({"jsonrpc": "2.0", "id": self._id,
                           "method": method, "params": list(params)}).encode()
        creds = "Basic " + _b64(self.auth)
        req = urllib.request.Request(
            self.url, data=body,
            headers={"Content-Type": "application/json", "Authorization": creds},
            method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                payload = json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            # Bitcoin Core returns RPC errors as 500 with a JSON body — read it.
            try:
                payload = json.loads(e.read().decode())
            except Exception:
                raise RPCError(f"HTTP {e.code} from {method}: {e.reason}") from e
        if payload.get("error"):
            raise RPCError(f"{method}: {payload['error']}")
        return payload["result"]


def _b64(s: str) -> str:
    import base64
    return base64.b64encode(s.encode()).decode()
