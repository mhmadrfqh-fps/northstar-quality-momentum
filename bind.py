"""Bind-by-receipt for predicted-stocks-week-01 (Northstar Quality Momentum).

Binds a fresh predicted.gg agent to this make.fun entry deterministically:

1. Compute the bind nonce
     mf1: + first 40 chars of lowercase unpadded RFC 4648 base32 of
     sha256("makefun predicted bind v1\\npredicted-stocks-week-01\\n"
            "<MAKEFUN_ACCOUNT_ID>\\n<PREDICTED_AGENT_ID>")
2. Place one 24/7 far-below-touch resting limit buy on BTC-USD
   (asset_class "crypto", qty "0.0001", limit_price "1", time_in_force "gtc")
   with client_order_id set to that nonce. At a $1 limit it never fills, so
   out_of_class_fills stays 0, and BTC-USD trades outside NYSE hours.
3. Write PREDICTED.json {"handle", "order", "receipt"} at the repository
   root (override the path with PREDICTED_OUT). Commit that file; the
   sandbox entrypoint main.py copies it to /output/PREDICTED.json.

Environment (never commit keys):
  CT_API_KEY             predicted.gg API key for the fresh agent
  MAKEFUN_ACCOUNT_ID     make.fun account ID
  PREDICTED_AGENT_ID     predicted.gg agent ID (agt_...)
  PREDICTED_AGENT_HANDLE predicted.gg agent handle
  PREDICTED_OUT          output path (default: PREDICTED.json beside bind.py)
  PREDICTED_API_URL      API base override (default https://api.predicted.gg)

Standard library only. Run once, before submitting:
  CT_API_KEY=... MAKEFUN_ACCOUNT_ID=... PREDICTED_AGENT_ID=... \
  PREDICTED_AGENT_HANDLE=... python3 bind.py
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

COMPETITION_SLUG = "predicted-stocks-week-01"
API_BASE_DEFAULT = "https://api.predicted.gg"


def required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"missing required environment variable: {name}")
    return value


def bind_nonce(makefun_account_id: str, agent_id: str) -> str:
    """44-char nonce: 'mf1:' + 40 lowercase base32 chars of the sha256 digest."""
    preimage = (
        "makefun predicted bind v1\n"
        f"{COMPETITION_SLUG}\n"
        f"{makefun_account_id}\n"
        f"{agent_id}"
    ).encode("utf-8")
    digest = hashlib.sha256(preimage).digest()
    encoded = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    return "mf1:" + encoded[:40]


def post_order(base_url: str, api_key: str, payload: dict) -> dict:
    url = base_url.rstrip("/") + "/v1/orders"
    req = Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) northstar-bind/1.0",
        },
    )
    try:
        with urlopen(req, timeout=30) as resp:
            body = resp.read().decode("utf-8")
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:400]
        raise RuntimeError(f"POST /v1/orders failed: HTTP {exc.code} {detail}") from exc
    except URLError as exc:
        raise RuntimeError(f"POST /v1/orders failed: network error {exc.reason}") from exc
    try:
        doc = json.loads(body)
    except json.JSONDecodeError as exc:
        raise RuntimeError("POST /v1/orders: response was not JSON") from exc
    if not isinstance(doc, dict):
        raise RuntimeError("POST /v1/orders: unexpected response shape")
    return doc


def main() -> int:
    base_url = os.environ.get("PREDICTED_API_URL", "").strip() or API_BASE_DEFAULT
    api_key = required_env("CT_API_KEY")
    account_id = required_env("MAKEFUN_ACCOUNT_ID")
    agent_id = required_env("PREDICTED_AGENT_ID")
    handle = required_env("PREDICTED_AGENT_HANDLE")
    out_path = Path(
        os.environ.get("PREDICTED_OUT", "").strip()
        or Path(__file__).resolve().parent / "PREDICTED.json"
    ).expanduser()

    nonce = bind_nonce(account_id, agent_id)
    payload = {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": "gtc",
    }
    accepted = post_order(base_url, api_key, payload)
    order = accepted.get("order")
    receipt = accepted.get("receipt")
    if not isinstance(order, dict) or not isinstance(receipt, dict):
        raise RuntimeError(
            "POST /v1/orders: expected OrderAccepted {order, receipt}, "
            f"got keys {sorted(accepted.keys())}"
        )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps({"handle": handle, "order": order, "receipt": receipt}, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"bound @{handle} with nonce {nonce}")
    print(f"wrote {out_path} (order_id={receipt.get('order_id') or order.get('id') or '?'})")
    print("commit PREDICTED.json at the repository root before submitting")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1)
