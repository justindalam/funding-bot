# funding-bot

A funding rate arbitrage bot for Hyperliquid.

## What it does

Perpetual futures pay a funding rate every hour. When funding is positive,
longs pay shorts. This bot holds both sides of the same asset at once:

- Long the spot token
- Short the perpetual for the same number of units

The two price exposures cancel, so the position is delta neutral. What is
left is the funding stream, minus trading fees and any hours where funding
flips negative.

## Strategy rules

- Universe: Hyperliquid perps that also have a liquid spot market
- Rank by trailing 7-day average funding, 30-day average as tiebreak
- Entry: 7-day average funding at or above 10% annualized
- Exit: below 6% annualized, or 3 consecutive net-negative days
- Rotation: a challenger must beat the held asset by 3+ annualized points
  for 24 hours before switching, to avoid churning on fees
- Max 3 positions at once, no asset above 50% of deployed capital
- Perp legs at most 2x effective leverage, with a USDC buffer held back
  for margin

## Why

Backtest over 90 days (Sep 14 to Dec 13, 2026) of hourly funding:

- HYPE: 10.3% annualized gross, positive in 91.5% of hours
- ZEC: 10.9% annualized gross, zero negative days
- PURR: 18.9% annualized gross, but capacity limited by thin spot volume

Net of one round trip of fees, HYPE carried about 2.31% per 90 days.

## Roadmap

1. Scanner: live funding league table (done, v0)
2. Scanner v2: trailing averages, spot volume and open interest filters
3. Decision backtest: replay the rules over stored funding history
4. Paper executor: simulated spot + short placement with leg checks
5. Live small: dedicated subaccount, agent wallet, $500 to $1,000

## Setup

    python3 -m venv .venv
    source .venv/bin/activate
    pip install -r requirements.txt
    python3 scanner.py

## Risks

Funding can flip negative. The short leg can be liquidated in a price
spike if margin is not managed. Venue risk is real: this runs on one
exchange. Position sizes stay small until the bot has survived a squeeze
and a negative funding week live.
