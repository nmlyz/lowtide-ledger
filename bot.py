"""Lowtide Ledger: a slow trend / mean-reversion blend for BTC, ETH and
SOL perpetuals on predicted.gg paper markets.

Per coin the target weight is

    signal = 0.5 * trend + 0.5 * fade
    trend  = sign(EMA72 - EMA336)          (hourly closes)
    fade   = clip(-z72 / 2, -1, 1)         (z72: 72h price z-score)
    weight = signal * 0.40 / 3             (fraction of equity)

The fade leg is continuous, not a threshold: a coin stretched 1 sigma
from its 72-hour mean already carries half weight against the stretch,
and the position grows smoothly as the stretch grows. The trend leg
keeps the book from fading a move that is still running. Gross
exposure is capped at 40% of equity (never leveraged; a single coin
is at most ~13.3% of equity, well under the 25% order cap), and the
book is rebalanced every 18 hours rather than chased tick by tick:
in the offline bench (bench.py, 185 rolling 7-day windows of hourly
Coinbase closes, 5bp per unit of turnover, scored with MPPM at
gamma=10) the 18-hour cadence beat 3/6/12-hour cadences, because the
signal moves slowly and faster rebalancing mostly pays turnover.

A funding guard halves any coin whose hourly funding would cost the
position more than 0.01%/h to hold. Positions flatten in the final
hour of the run window. Orders are market orders tagged
client_order_id "mf1.<commit8>.<n>" with a persisted counter, and
pending orders are netted out of every delta so a slow fill cannot
cause a duplicate order.

Environment:
  CT_API_KEY   predicted.gg agent key (required, never committed)
  RACE_COMMIT8 first 8 hex chars of the submitted commit (required)
  BOT_STATE    state file path (default ./lowtide-state.json)
  BOT_LOG      log file path (default ./lowtide-bot.log)
  BOT_DRY      "1" to compute targets and log orders without sending

Usage:
  python3 bot.py --selftest   deterministic offline checks
  python3 bot.py              run live until the window closes
"""

from __future__ import annotations

import json
import math
import os
import statistics
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

API = "https://api.predicted.gg"
HL = "https://api.hyperliquid.xyz/info"
COINS = ("BTC", "ETH", "SOL")
GROSS_CAP = 0.40
REBALANCE_SEC = 18 * 3600
HYSTERESIS = 0.002           # trade only drifts above 0.2% of equity
MIN_ORDER_USD = 100.0
CYCLE_SEC = 900
FLATTEN_AT = datetime(2027, 1, 4, 20, 54, tzinfo=timezone.utc)
STOP_AT = datetime(2027, 1, 4, 21, 50, tzinfo=timezone.utc)


def log(msg: str) -> None:
    line = f"[{datetime.now(timezone.utc).isoformat()}] {msg}"
    print(line, flush=True)
    try:
        with open(os.environ.get("BOT_LOG", "./lowtide-bot.log"), "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def http_json(url: str, key: str | None = None, payload: dict | None = None) -> dict:
    """JSON over curl: chunked responses from these APIs have truncated
    mid-read through urllib often enough that curl is the transport."""
    args = ["curl", "-sS", "-m", "30", "-H", "Accept: application/json",
            "-H", "User-Agent: Mozilla/5.0"]
    if key:
        args += ["-H", f"Authorization: Bearer {key}"]
    if payload is not None:
        args += ["-H", "Content-Type: application/json", "-d", json.dumps(payload)]
    args.append(url)
    last = ""
    for attempt in range(3):
        proc = subprocess.run(args, capture_output=True, text=True)
        if proc.returncode == 0 and proc.stdout.strip():
            try:
                return json.loads(proc.stdout)
            except ValueError:
                last = proc.stdout[:200]
        else:
            last = (proc.stderr or proc.stdout)[:200]
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"request failed {url}: {last}")


def fetch_closes(coin: str, hours: int = 480) -> list[float]:
    """Hourly closes from Coinbase's public candles (no key needed)."""
    end = datetime.now(timezone.utc)
    rows: dict[int, float] = {}
    cur = end - timedelta(hours=hours)
    while cur < end:
        nxt = min(cur + timedelta(hours=290), end)
        url = (f"https://api.exchange.coinbase.com/products/{coin}-USD/candles"
               f"?granularity=3600&start={cur.strftime('%Y-%m-%dT%H:%M:%SZ')}"
               f"&end={nxt.strftime('%Y-%m-%dT%H:%M:%SZ')}")
        for candle in http_json(url):
            rows[int(candle[0])] = float(candle[4])
        cur = nxt
    return [rows[t] for t in sorted(rows)]


def fetch_funding() -> dict[str, float]:
    try:
        meta, ctxs = http_json(HL, payload={"type": "metaAndAssetCtxs"})
        return {c["name"]: float(x.get("funding") or 0.0)
                for c, x in zip(meta["universe"], ctxs) if c["name"] in COINS}
    except Exception as exc:
        log(f"funding unavailable: {exc}")
        return {}


def ema_last(vals: list[float], span: int) -> float:
    k = 2.0 / (span + 1)
    e = vals[0]
    for v in vals:
        e = v * k + e * (1 - k)
    return e


def signal(closes: list[float]) -> float:
    """0.5 * trend sign + 0.5 * continuous fade, in [-1, 1]."""
    trend = 1.0 if ema_last(closes, 72) > ema_last(closes, 336) else -1.0
    window = closes[-73:-1]
    mean = statistics.fmean(window)
    sd = statistics.pstdev(window)
    fade = 0.0
    if sd > 0:
        fade = max(-1.0, min(1.0, -(closes[-1] - mean) / sd / 2.0))
    return 0.5 * trend + 0.5 * fade


def load_state(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {"seq": int(time.time()), "orders": 0, "last_rebalance": 0}


def save_state(path: str, state: dict) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh)
    os.replace(tmp, path)


def cycle(key: str, commit8: str, state: dict, state_path: str, dry: bool) -> None:
    account = http_json(f"{API}/v1/account", key)
    equity = float(account["equity"])
    positions: dict[str, float] = {}
    for item in http_json(f"{API}/v1/positions", key).get("items", []):
        qty = float(item.get("qty") or 0.0)
        mark = float(item["mark_price"]) if item.get("mark_price") else None
        value = item.get("market_value")
        positions[item["symbol"]] = float(value) if value is not None else (qty * mark if mark else 0.0)

    now = datetime.now(timezone.utc)
    flatten = now >= FLATTEN_AT
    due = flatten or (time.time() - state.get("last_rebalance", 0) >= REBALANCE_SEC)
    log(f"equity={equity:.2f} positions={ {k: round(v) for k, v in positions.items()} } "
        f"flatten={flatten} rebalance_due={due}")
    if not due:
        save_state(state_path, state)
        return

    prices: dict[str, float] = {}
    signals: dict[str, float] = {}
    for coin in COINS:
        closes = fetch_closes(coin)
        prices[coin] = closes[-1]
        signals[coin] = signal(closes)
    funding = fetch_funding()
    log(f"signals={ {c: round(signals[c], 3) for c in COINS} } "
        f"prices={ {c: prices[c] for c in COINS} } funding={funding}")

    pending: dict[str, float] = {}
    try:
        for order in http_json(f"{API}/v1/orders?limit=200", key).get("items", []):
            if order.get("status") in ("filled", "cancelled", "expired", "rejected"):
                continue
            sym = order.get("symbol", "")
            coin = sym.split("-")[0]
            if coin not in prices:
                continue
            if order.get("notional"):
                amount = float(order["notional"])
            elif order.get("qty"):
                amount = float(order["qty"]) * prices[coin]
            else:
                continue
            pending[sym] = pending.get(sym, 0.0) + (-amount if order.get("side") == "sell" else amount)
    except Exception as exc:
        log(f"pending orders unavailable: {exc}")

    for coin in COINS:
        sym = f"{coin}-PERP.HYPERLIQUID"
        target = 0.0 if flatten else signals[coin] * (GROSS_CAP / len(COINS)) * equity
        f = funding.get(coin, 0.0)
        if target != 0.0 and f * (1 if target > 0 else -1) > 0.0001:
            target *= 0.5
        held = positions.get(sym, 0.0) + pending.get(sym, 0.0)
        delta = target - held
        if abs(delta) < max(HYSTERESIS * equity, MIN_ORDER_USD):
            continue
        delta = max(-0.24 * equity, min(0.24 * equity, delta))
        side = "buy" if delta > 0 else "sell"
        qty = abs(delta) / prices[coin]
        state["seq"] += 1
        client_id = f"mf1.{commit8}.{state['seq']}"
        desc = f"{side} ${abs(delta):.0f} {sym} qty={qty:.6f}"
        if dry:
            log(f"dry {desc} id={client_id}")
            continue
        placed = False
        for decimals in (6, 4, 2):
            order = {"client_order_id": client_id, "symbol": sym, "asset_class": "crypto",
                     "side": side, "type": "market", "qty": f"{qty:.{decimals}f}",
                     "time_in_force": "gtc"}
            if float(order["qty"]) <= 0:
                continue
            try:
                accepted = http_json(f"{API}/v1/orders", key, order)
            except Exception as exc:
                log(f"order error {desc} id={client_id}: {exc}")
                continue
            if "order" not in accepted:
                log(f"order refused {desc} id={client_id}: {json.dumps(accepted)[:300]}")
                if "client_order_id" in json.dumps(accepted):
                    state["seq"] += 1
                    client_id = f"mf1.{commit8}.{state['seq']}"
                continue
            state["orders"] = state.get("orders", 0) + 1
            log(f"{desc} id={client_id} status={accepted['order'].get('status')} "
                f"filled_qty={accepted['order'].get('filled_qty')}")
            placed = True
            break
        if not placed:
            log(f"order failed all qty precisions: {desc}")
        time.sleep(0.4)
    state["last_rebalance"] = time.time()
    save_state(state_path, state)


def selftest() -> int:
    up = [100.0 + i * 0.1 for i in range(600)]
    assert 0.0 < signal(up) <= 0.5        # trend long, fade against the stretch
    down = [200.0 - i * 0.1 for i in range(600)]
    assert -0.5 <= signal(down) < 0.0
    flat = [100.0 + (0.01 if i % 2 else -0.01) for i in range(600)]
    assert abs(signal(flat)) <= 0.55
    spiked = [100.0 + (0.01 if i % 2 else -0.01) for i in range(599)] + [110.0]
    assert signal(spiked) <= 0.0          # full fade offsets the trend leg
    dipped = [100.0 + (0.01 if i % 2 else -0.01) for i in range(599)] + [90.0]
    assert signal(dipped) >= 0.0
    assert signal(up) == signal(list(up))  # deterministic
    assert math.isfinite(signal(up))
    print("selftest ok: signal bounds, fade offsets trend, determinism")
    return 0


def main() -> int:
    if "--selftest" in sys.argv:
        return selftest()
    key = os.environ.get("CT_API_KEY", "").strip()
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not key:
        print("CT_API_KEY is required", file=sys.stderr)
        return 2
    if len(commit8) != 8 or any(c not in "0123456789abcdef" for c in commit8):
        print("RACE_COMMIT8 must be 8 hex chars", file=sys.stderr)
        return 2
    state_path = os.environ.get("BOT_STATE", "./lowtide-state.json")
    dry = os.environ.get("BOT_DRY", "") == "1"
    state = load_state(state_path)
    log(f"start dry={dry} commit8={commit8} seq={state.get('seq', 0)}")
    while datetime.now(timezone.utc) < STOP_AT:
        try:
            cycle(key, commit8, state, state_path, dry)
        except Exception as exc:
            log(f"cycle error: {exc}")
        if dry:
            break
        time.sleep(CYCLE_SEC)
    log("window closed; stopping")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
