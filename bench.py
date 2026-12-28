"""Offline bench for Lowtide Ledger.

Fetches ~208 days of hourly Coinbase closes for BTC/ETH/SOL, then scores
rolling 7-day windows (stepped daily, 7 daily splits each) with the
manipulation-proof performance measure at gamma=10, charging 5bp per
unit of turnover. Compares cash, an equal long book, a threshold-fade
variant, and the shipped continuous-fade strategy at several
rebalance cadences. Stdlib only; no keys.
"""

from __future__ import annotations

import json
import math
import statistics
import subprocess
import time
from datetime import datetime, timedelta, timezone

COINS = ("BTC", "ETH", "SOL")


def fetch_closes(coin: str, hours: int = 5000) -> dict[int, float]:
    end = datetime.now(timezone.utc)
    rows: dict[int, float] = {}
    cur = end - timedelta(hours=hours)
    while cur < end:
        nxt = min(cur + timedelta(hours=290), end)
        url = (f"https://api.exchange.coinbase.com/products/{coin}-USD/candles"
               f"?granularity=3600&start={cur.strftime('%Y-%m-%dT%H:%M:%SZ')}"
               f"&end={nxt.strftime('%Y-%m-%dT%H:%M:%SZ')}")
        out = subprocess.run(["curl", "-sS", "-m", "30", "-H", "User-Agent: Mozilla/5.0", url],
                             capture_output=True, text=True)
        for candle in json.loads(out.stdout):
            rows[int(candle[0])] = float(candle[4])
        cur = nxt
        time.sleep(0.25)
    return rows


def ema_series(vals: list[float], span: int) -> list[float]:
    k = 2.0 / (span + 1)
    e = vals[0]
    out = []
    for v in vals:
        e = v * k + e * (1 - k)
        out.append(e)
    return out


def z_series(vals: list[float], w: int) -> list[float]:
    out = [0.0] * len(vals)
    s = ss = 0.0
    for i, v in enumerate(vals):
        s += v
        ss += v * v
        if i >= w:
            s -= vals[i - w]
            ss -= vals[i - w] ** 2
        if i >= w:
            mean = s / w
            sd = math.sqrt(max(ss / w - mean * mean, 0.0))
            out[i] = (v - mean) / sd if sd else 0.0
    return out


def mppm(daily: list[float], gamma: int = 10) -> float:
    return (365 / (1 - gamma)) * math.log(
        sum(max(1 + r, 1e-9) ** (1 - gamma) for r in daily) / len(daily))


def main() -> None:
    data = {c: fetch_closes(c) for c in COINS}
    stamps = sorted(set.intersection(*(set(data[c]) for c in COINS)))
    closes = {c: [data[c][t] for t in stamps] for c in COINS}
    n = len(stamps)
    rets = {c: [0.0] + [closes[c][i] / closes[c][i - 1] - 1 for i in range(1, n)] for c in COINS}
    feat = {c: {"e72": ema_series(closes[c], 72), "e336": ema_series(closes[c], 336),
                "z72": z_series(closes[c], 72)} for c in COINS}
    print(f"{n} aligned hourly closes")

    def trend(c: str, i: int) -> float:
        return 1.0 if feat[c]["e72"][i] > feat[c]["e336"][i] else -1.0

    strategies = {
        "equal long (gross 0.40)": (lambda c, i: 1.0, 0.40, 18),
        "threshold fade (gross 0.30, 6h)": (
            lambda c, i: 0.5 * trend(c, i) + 0.5 * (-1.0 if feat[c]["z72"][i] > 2
                                                    else 1.0 if feat[c]["z72"][i] < -2 else 0.0),
            0.30, 6),
        "continuous fade (gross 0.40, 6h)": (
            lambda c, i: 0.5 * trend(c, i) + 0.5 * max(-1.0, min(1.0, -feat[c]["z72"][i] / 2)),
            0.40, 6),
        "continuous fade (gross 0.40, 18h) [shipped]": (
            lambda c, i: 0.5 * trend(c, i) + 0.5 * max(-1.0, min(1.0, -feat[c]["z72"][i] / 2)),
            0.40, 18),
    }
    for label, (sigfn, gross, reb) in strategies.items():
        cur = {c: 0.0 for c in COINS}
        hourly = []
        for i in range(400, n):
            cost = 0.0
            if (i - 400) % reb == 0:
                new = {c: sigfn(c, i - 1) * gross / len(COINS) for c in COINS}
                cost = sum(abs(new[c] - cur[c]) for c in COINS) * 5 / 10000
                cur = new
            hourly.append(sum(cur[c] * rets[c][i] for c in COINS) - cost)
        scores, totals = [], []
        for s in range(0, len(hourly) - 168, 24):
            daily = []
            for d in range(7):
                e = 1.0
                for r in hourly[s + d * 24:s + (d + 1) * 24]:
                    e *= 1 + r
                daily.append(e - 1)
            scores.append(mppm(daily))
            totals.append(math.prod(1 + r for r in daily) - 1)
        print(f"{label:46s} windows={len(scores)} median MPPM={statistics.median(scores):+.3f} "
              f"mean={statistics.fmean(scores):+.3f} "
              f"P(MPPM>0)={sum(s > 0 for s in scores) / len(scores):.3f} "
              f"median 7d={statistics.median(totals) * 100:+.2f}%")
    print("cash: MPPM 0 by construction")


if __name__ == "__main__":
    main()
