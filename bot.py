"""Northstar Quality Momentum — live bot for predicted-stocks-week-01.

Runs on the entrant's own infrastructure against https://api.predicted.gg
(paper markets). Standard library only; no third-party packages.

Strategy (built for MPPM at gamma=10, which punishes downside variance hard):
stay mostly in cash. Hold at most 3% of equity in each of SPY, AAPL and NVDA,
and only while that symbol trades above its own open for the day (positive
intraday momentum); otherwise the target for that symbol is zero. Total
exposure therefore never exceeds 9% of equity. Rebalance a symbol only when
its position is more than 0.4% of equity away from target, so the bot does
not churn on noise.

Prices come from Stooq's free CSV quote endpoint (close = last price, open =
today's open). If Stooq is unreachable, REFERENCE_PRICES supplies fallback
prices (momentum is then unknown and treated as neutral, i.e. no new longs).

Every race order is tagged client_order_id "mf1.<commit8>.<n>" where <n> is a
monotonic counter persisted in STATE_PATH (default ~/.northstar-state.json,
outside the repository). The counter is reserved and saved before each POST,
so a crash can skip a number but never reuse one. Orders are never retried:
if a POST fails or its outcome is uncertain, the bot reports it and moves on,
because a blind retry could double-fill.

Environment:
  CT_API_KEY        predicted.gg API key for the bound agent (live mode)
  RACE_COMMIT8      first 8 hex chars of the submitted commit SHA (live mode)
  HANDLE            agent handle, printed for operator sanity (optional)
  STATE_PATH        order-counter state file (default ~/.northstar-state.json)
  FORCE_FILL        "1" = if a cycle places no rebalance order, place one
                    small ~$400 SPY order (buy if below the 3% cap, else sell
                    ~$400 worth) so the session still produces a fill
  REFERENCE_PRICES  fallback prices: JSON map or "SPY=600,AAPL=250"
  PREDICTED_API_URL API base override (default https://api.predicted.gg)
  POLL_INTERVAL_SEC seconds between cycles in loop mode (default 300)
  DRY_RUN_EQUITY    assumed equity for --dry-run without a key (default 100000)

Usage:
  python3 bot.py --dry-run          # print the order plan, POST nothing
  python3 bot.py --once             # one live cycle, then exit
  python3 bot.py                    # loop until interrupted
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import math
import os
import re
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

API_BASE_DEFAULT = "https://api.predicted.gg"
SYMBOLS = ["SPY", "AAPL", "NVDA"]
MAX_FRAC_PER_SYMBOL = 0.03      # 3% of equity per symbol
MAX_TOTAL_FRAC = 0.09           # 9% of equity across all symbols
REBALANCE_BAND_FRAC = 0.004     # rebalance only past 0.4% of equity
FORCE_FILL_NOTIONAL = 400.0     # ~$400 session fill when FORCE_FILL=1
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def log(message: str) -> None:
    print(f"[northstar] {message}", flush=True)


def api_request(base_url: str, api_key: str, method: str, path: str,
                payload: dict | None = None) -> dict:
    """One HTTP call to predicted.gg. Never retries; errors raise RuntimeError."""
    url = base_url.rstrip("/") + path
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = Request(url, data=data, method=method, headers={
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) northstar-bot/1.0",
    })
    try:
        with urlopen(req, timeout=30) as resp:
            body = resp.read().decode("utf-8")
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:400]
        raise RuntimeError(f"{method} {path} failed: HTTP {exc.code} {detail}") from exc
    except URLError as exc:
        raise RuntimeError(f"{method} {path} failed: network error {exc.reason}") from exc
    try:
        doc = json.loads(body) if body.strip() else {}
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{method} {path}: response was not JSON") from exc
    return doc if isinstance(doc, dict) else {"items": doc}


def parse_reference_prices() -> dict[str, tuple[float, float]]:
    """REFERENCE_PRICES -> {symbol: (close, open)}; open defaults to close."""
    raw = os.environ.get("REFERENCE_PRICES", "").strip()
    out: dict[str, tuple[float, float]] = {}
    if not raw:
        return out
    pairs: list[tuple[str, object]] = []
    if raw.startswith("{"):
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            pairs = list(parsed.items())
    else:
        for chunk in raw.split(","):
            if "=" in chunk:
                sym, val = chunk.split("=", 1)
                pairs.append((sym.strip(), val.strip()))
    for sym, val in pairs:
        try:
            if isinstance(val, dict):
                close = float(val.get("close") or val.get("price"))
                open_ = float(val.get("open") or close)
            else:
                close = open_ = float(val)
        except (TypeError, ValueError):
            continue
        if sym and math.isfinite(close) and close > 0 and math.isfinite(open_) and open_ > 0:
            out[sym.upper()] = (close, open_)
    return out


def fetch_stooq_price(symbol: str) -> tuple[float, float] | None:
    """(close, open) from Stooq CSV, or None if unavailable/unparseable."""
    url = f"https://stooq.com/q/l/?s={symbol.lower()}.us&f=sd2t2ohlcv&h&e=csv"
    req = Request(url, method="GET", headers={"Accept": "text/csv"})
    try:
        with urlopen(req, timeout=8) as resp:
            text = resp.read().decode("utf-8", errors="replace")
    except (HTTPError, URLError, TimeoutError):
        return None
    rows = list(csv.DictReader(io.StringIO(text)))
    if not rows:
        return None
    row = rows[0]
    try:
        close = float(row["Close"])
        open_ = float(row["Open"])
    except (KeyError, TypeError, ValueError):
        return None
    if not (math.isfinite(close) and close > 0 and math.isfinite(open_) and open_ > 0):
        return None
    return close, open_


def resolve_prices(reference: dict[str, tuple[float, float]]) -> dict[str, tuple[float, float]]:
    prices: dict[str, tuple[float, float]] = {}
    for symbol in SYMBOLS:
        quote = fetch_stooq_price(symbol)
        if quote is not None:
            prices[symbol] = quote
        elif symbol in reference:
            prices[symbol] = reference[symbol]
            log(f"{symbol}: Stooq unavailable, using REFERENCE_PRICES fallback")
        else:
            log(f"{symbol}: no price available (Stooq down, no fallback); skipping symbol")
    return prices


# --------------------------------------------------------------------------
# Persistent order counter
# --------------------------------------------------------------------------

class OrderCounter:
    """Monotonic n for client_order_id, persisted outside the repo."""

    def __init__(self, state_path: Path):
        self.state_path = state_path
        self.next_n = 1
        if state_path.is_file():
            try:
                doc = json.loads(state_path.read_text(encoding="utf-8"))
                self.next_n = max(1, int(doc.get("next_n", 1)))
            except (ValueError, TypeError, OSError) as exc:
                raise RuntimeError(f"cannot read state file {state_path}: {exc}") from exc

    def peek(self) -> int:
        return self.next_n

    def reserve(self) -> int:
        """Take the next n and persist the following one before any POST."""
        n = self.next_n
        self.next_n += 1
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(self.state_path.suffix + ".tmp")
        tmp.write_text(json.dumps({"next_n": self.next_n}) + "\n", encoding="utf-8")
        os.replace(tmp, self.state_path)
        return n


# --------------------------------------------------------------------------
# Strategy
# --------------------------------------------------------------------------

def plan_orders(equity: float, positions: dict[str, float],
                prices: dict[str, tuple[float, float]],
                force_fill: bool) -> list[dict]:
    """Return planned orders: {symbol, side, notional|qty, reason}."""
    targets: dict[str, float] = {}
    for symbol in SYMBOLS:
        if symbol not in prices:
            continue
        close, open_ = prices[symbol]
        # Long only on positive intraday momentum; flat otherwise.
        targets[symbol] = equity * MAX_FRAC_PER_SYMBOL if close > open_ else 0.0
    total_target = sum(targets.values())
    cap = equity * MAX_TOTAL_FRAC
    if total_target > cap and total_target > 0:  # defensive; 3x3% already fits
        scale = cap / total_target
        targets = {sym: val * scale for sym, val in targets.items()}

    band = equity * REBALANCE_BAND_FRAC
    orders: list[dict] = []
    for symbol in SYMBOLS:
        if symbol not in prices:
            continue
        close, open_ = prices[symbol]
        current = positions.get(symbol, 0.0) * close
        target = targets[symbol]
        delta = target - current
        log(f"{symbol}: close={close:.2f} open={open_:.2f} "
            f"momentum={'up' if close > open_ else 'flat/down'} "
            f"position=${current:,.2f} target=${target:,.2f} delta=${delta:,.2f}")
        if abs(delta) <= band:
            continue
        if delta > 0:
            orders.append({"symbol": symbol, "side": "buy",
                           "notional": round(delta, 2),
                           "reason": "rebalance toward momentum target"})
        else:
            qty = min(positions.get(symbol, 0.0), abs(delta) / close)
            if qty > 0:
                orders.append({"symbol": symbol, "side": "sell",
                               "qty": round(qty, 6),
                               "reason": "rebalance toward momentum target"})

    if not orders and force_fill:
        orders.extend(force_fill_order(equity, positions, prices))
    return orders


def force_fill_order(equity: float, positions: dict[str, float],
                     prices: dict[str, tuple[float, float]]) -> list[dict]:
    """One small SPY order so the session produces a fill, inside the 3% cap."""
    if "SPY" not in prices:
        log("FORCE_FILL: no SPY price; skipping forced fill")
        return []
    close, _open = prices["SPY"]
    current = positions.get("SPY", 0.0) * close
    cap_value = equity * MAX_FRAC_PER_SYMBOL
    headroom = cap_value - current
    if headroom >= 1.0:
        notional = round(min(FORCE_FILL_NOTIONAL, headroom), 2)
        return [{"symbol": "SPY", "side": "buy", "notional": notional,
                 "reason": "forced session fill (below 3% cap)"}]
    if current >= FORCE_FILL_NOTIONAL:
        qty = round(min(positions.get("SPY", 0.0), FORCE_FILL_NOTIONAL / close), 6)
        if qty > 0:
            return [{"symbol": "SPY", "side": "sell", "qty": qty,
                     "reason": "forced session fill (trim ~$400)"}]
    log(f"FORCE_FILL: SPY position ${current:,.2f} leaves no room under the "
        f"3% cap (${cap_value:,.2f}) and is under $400 to trim; skipping")
    return []


# --------------------------------------------------------------------------
# Cycle execution
# --------------------------------------------------------------------------

def fetch_account_and_positions(base_url: str, api_key: str) -> tuple[float, dict[str, float]]:
    account = api_request(base_url, api_key, "GET", "/v1/account")
    equity_raw = account.get("equity")
    try:
        equity = float(equity_raw)
    except (TypeError, ValueError):
        raise RuntimeError(f"GET /v1/account: equity missing or invalid ({equity_raw!r})")
    if not math.isfinite(equity) or equity <= 0:
        raise RuntimeError(f"GET /v1/account: equity not positive ({equity})")
    doc = api_request(base_url, api_key, "GET", "/v1/positions")
    items = doc.get("items") or doc.get("positions") or []
    positions: dict[str, float] = {}
    for item in items:
        if not isinstance(item, dict) or "symbol" not in item:
            continue
        try:
            positions[str(item["symbol"]).upper()] = float(item.get("qty") or 0.0)
        except (TypeError, ValueError):
            continue
    return equity, positions


def describe(order: dict) -> str:
    size = (f"${order['notional']:,.2f}" if "notional" in order
            else f"{order['qty']} shares")
    return f"{order['side']} {size} {order['symbol']} ({order['reason']})"


def run_cycle(base_url: str, api_key: str, commit8: str, counter: OrderCounter,
              dry_run: bool, force_fill: bool) -> None:
    reference = parse_reference_prices()
    prices = resolve_prices(reference)

    if api_key:
        equity, positions = fetch_account_and_positions(base_url, api_key)
        log(f"equity=${equity:,.2f} positions={positions or '{}'}")
    elif dry_run:
        equity = float(os.environ.get("DRY_RUN_EQUITY", "100000"))
        positions = {}
        log(f"dry-run without CT_API_KEY: assuming equity=${equity:,.2f}, no positions")
    else:
        raise RuntimeError("CT_API_KEY is required for live trading")

    orders = plan_orders(equity, positions, prices, force_fill)
    if not orders:
        log("no orders this cycle (all symbols inside the 0.4% band)")
        return

    for offset, order in enumerate(orders):
        if dry_run:
            n = counter.peek() + offset
            log(f"DRY-RUN would place mf1.{commit8 or 'dryrun00'}.{n}: {describe(order)}")
            continue
        n = counter.reserve()  # persisted before POST; never reused
        client_order_id = f"mf1.{commit8}.{n}"
        payload: dict = {
            "client_order_id": client_order_id,
            "symbol": order["symbol"],
            "asset_class": "stock",
            "side": order["side"],
            "type": "market",
            "time_in_force": "day",
        }
        if "notional" in order:
            payload["notional"] = f"{order['notional']:.2f}"
        else:
            payload["qty"] = f"{order['qty']:.6f}"
        try:
            accepted = api_request(base_url, api_key, "POST", "/v1/orders", payload)
        except RuntimeError as exc:
            # Outcome may be uncertain; do NOT retry (duplicate-fill risk).
            log(f"order {client_order_id} ({describe(order)}) NOT retried: {exc}")
            continue
        accepted_order = accepted.get("order") if isinstance(accepted.get("order"), dict) else {}
        receipt = accepted.get("receipt") if isinstance(accepted.get("receipt"), dict) else {}
        log(f"placed {client_order_id}: {describe(order)} "
            f"status={accepted_order.get('status', 'accepted')} "
            f"order_id={receipt.get('order_id') or accepted_order.get('id') or '?'}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Northstar Quality Momentum bot")
    parser.add_argument("--once", action="store_true", help="run one cycle and exit")
    parser.add_argument("--dry-run", action="store_true",
                        help="print the order plan without POSTing anything")
    args = parser.parse_args(argv)

    base_url = os.environ.get("PREDICTED_API_URL", "").strip() or API_BASE_DEFAULT
    api_key = os.environ.get("CT_API_KEY", "").strip()
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    handle = os.environ.get("HANDLE", "").strip()
    force_fill = os.environ.get("FORCE_FILL", "").strip() == "1"
    state_path = Path(os.environ.get("STATE_PATH", "").strip()
                      or "~/.northstar-state.json").expanduser()
    poll_sec = max(30, int(os.environ.get("POLL_INTERVAL_SEC", "300")))

    if not args.dry_run:
        if not api_key:
            print("CT_API_KEY is required for live trading", file=sys.stderr)
            return 2
        if not COMMIT8_RE.match(commit8):
            print("RACE_COMMIT8 must be the first 8 hex chars of the submitted "
                  "commit SHA", file=sys.stderr)
            return 2
    elif commit8 and not COMMIT8_RE.match(commit8):
        print("RACE_COMMIT8, when set, must be 8 hex chars", file=sys.stderr)
        return 2

    counter = OrderCounter(state_path)
    log(f"Northstar Quality Momentum handle={handle or '(unset)'} "
        f"commit8={commit8 or '(dry-run)'} dry_run={args.dry_run} "
        f"force_fill={force_fill} state={state_path} next_n={counter.peek()}")

    while True:
        try:
            run_cycle(base_url, api_key, commit8, counter,
                      dry_run=args.dry_run, force_fill=force_fill)
        except RuntimeError as exc:
            log(f"cycle error: {exc}")
            if args.once or args.dry_run:
                return 1
        if args.once or args.dry_run:
            return 0
        time.sleep(poll_sec)


if __name__ == "__main__":
    raise SystemExit(main())
