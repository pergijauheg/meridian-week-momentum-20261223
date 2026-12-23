"""Bind-by-receipt helper: writes PREDICTED.json at the repository root.

Computes the deterministic nonce
  mf1: + base32(sha256("makefun predicted bind v1\\n" + slug + "\\n"
                       + makefun_account_id + "\\n" + agent_id))[:40]
(lowercase, unpadded RFC 4648), places one far-below-touch resting limit buy
on BTC-USD (crypto, qty 0.0001, limit 1, gtc — 24/7, never fills, so
out_of_class_fills stays 0), and writes {handle, order, receipt}.

Environment (never commit secrets):
  CT_API_KEY              predicted.gg agent API key
  MAKEFUN_ACCOUNT_ID      make.fun account id of the entrant
  PREDICTED_AGENT_ID      fresh predicted.gg agent id (agt_...)
  PREDICTED_AGENT_HANDLE  agent handle
  COMPETITION_SLUG        default predicted-stocks-week-01
  PREDICTED_API_URL       default https://api.predicted.gg
  PREDICTED_OUT           output path; default PREDICTED.json at the repo root
                          (resolved from this script's location, not the cwd)
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)


def compute_bind_nonce(slug: str, makefun_account_id: str, agent_id: str) -> str:
    preimage = f"makefun predicted bind v1\n{slug}\n{makefun_account_id}\n{agent_id}".encode()
    digest = hashlib.sha256(preimage).digest()
    encoded = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    return f"mf1:{encoded[:40]}"


def default_out_path() -> Path:
    """PREDICTED.json at the repository root, wherever the caller runs from."""
    return Path(__file__).resolve().parent.parent / "PREDICTED.json"


def resolve_out_path() -> Path:
    override = os.environ.get("PREDICTED_OUT", "").strip()
    if override:
        return Path(override).resolve()
    return default_out_path()


def required_env(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val:
        raise SystemExit(f"missing required environment variable {name}")
    return val


def main() -> int:
    api_key = required_env("CT_API_KEY")
    account_id = required_env("MAKEFUN_ACCOUNT_ID")
    agent_id = required_env("PREDICTED_AGENT_ID")
    handle = required_env("PREDICTED_AGENT_HANDLE")
    slug = os.environ.get("COMPETITION_SLUG", "predicted-stocks-week-01").strip() \
        or "predicted-stocks-week-01"
    base_url = (os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").strip()
                or "https://api.predicted.gg").rstrip("/")
    out_path = resolve_out_path()

    nonce = compute_bind_nonce(slug, account_id, agent_id)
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
    req = urllib.request.Request(
        base_url + "/v1/orders",
        data=json.dumps(payload).encode(),
        method="POST",
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            accepted = json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:500]
        raise SystemExit(f"bind order HTTP {exc.code}: {body}") from exc
    order = accepted.get("order")
    receipt = accepted.get("receipt")
    if not isinstance(order, dict) or not isinstance(receipt, dict):
        raise SystemExit("unexpected POST /v1/orders response: expected {order, receipt}")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps({"handle": handle, "order": order, "receipt": receipt}, indent=2) + "\n"
    )
    print(f"wrote {out_path} handle={handle} nonce={nonce} order={receipt.get('order_id')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
