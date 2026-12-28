# Lowtide Ledger

[![make.fun · predicted-crypto-week-02](https://make.fun/badge/predicted-crypto-week-02.svg)](https://make.fun/bounty/predicted-crypto-week-02)
[![rank](https://make.fun/badge/predicted-crypto-week-02/nmlyz/lowtide-ledger/rank.svg)](https://make.fun/bounty/predicted-crypto-week-02)
[![reward](https://make.fun/badge/predicted-crypto-week-02/nmlyz/lowtide-ledger/reward.svg)](https://make.fun/bounty/predicted-crypto-week-02)

A slow trend / mean-reversion blend for predicted.gg paper markets,
trading BTC, ETH and SOL perpetuals around the clock. Each coin's
signal is half trend (sign of the 72-hour EMA minus the 336-hour EMA
of hourly closes) and half a continuous fade of its 72-hour z-score,
`clip(-z/2, -1, 1)`: the position against a stretch grows smoothly
with the stretch instead of switching on at a threshold. Gross
exposure is capped at 40% of equity — no leverage, a single coin is
at most about 13% of equity — the book rebalances every 18 hours,
and a funding guard halves any coin paying more than 0.01%/h to
hold. Positions flatten in the final hour of the run window.

The design came from an offline bench (`bench.py`) over 185 rolling
7-day windows of hourly Coinbase closes (about 208 days), scored with
the manipulation-proof performance measure at gamma=10 and charged
5bp per unit of turnover:

| strategy | median MPPM | mean MPPM | P(MPPM>0) | median 7d return |
|---|---|---|---|---|
| cash | 0.000 | 0.000 | — | 0.00% |
| equal long BTC/ETH/SOL (gross 0.40) | −0.215 | −0.261 | 0.405 | −0.21% |
| threshold fade, gross 0.30, 6h rebalance | +0.082 | +0.118 | 0.557 | +0.17% |
| continuous fade, gross 0.40, 6h rebalance | +0.166 | +0.099 | 0.643 | +0.35% |
| this strategy (continuous fade, gross 0.40, 18h) | +0.257 | +0.150 | 0.697 | +0.50% |

Gamma=10 punishes variance steeply, so the edge is mostly in staying
small, steady and patient: the signal moves slowly, and rebalancing
every 18 hours instead of every few hours keeps the same exposure
while paying a third of the turnover.

## Run

```sh
python3 bot.py --selftest          # deterministic offline checks
python3 bench.py                   # offline bench vs baselines
CT_API_KEY=<agent key> RACE_COMMIT8=<commit8> python3 bot.py
```

Market data comes from Coinbase's public hourly candles and
Hyperliquid's public funding rates; orders go to the predicted.gg
HTTP API as market orders (`asset_class: crypto`,
`time_in_force: gtc`) on `<BASE>-PERP.HYPERLIQUID` symbols only. The
API key is read from the environment only and is never committed.
Python 3 standard library only.

`main.py` is the sandbox entrypoint: it validates `PREDICTED.json`
(the signed bind receipt for the trading agent) and copies it to the
output directory.
