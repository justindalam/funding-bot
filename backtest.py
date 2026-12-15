import time
from collections import defaultdict
import requests

API = "https://api.hyperliquid.xyz/info"
ASSETS = ["HYPE", "ZEC", "NEAR", "PURR", "BTC", "ETH", "SOL", "ENA", "PUMP", "XPL", "FARTCOIN"]
CAPITAL = 10000.0
MAX_POS = 3
ENTRY = 10.0
EXIT = 6.0
ROTATE_GAP = 5.0
MIN_HOLD_DAYS = 14
FEE_HALF = 0.00115
WARMUP = 30

def post(payload):
    r = requests.post(API, json=payload, timeout=30)
    r.raise_for_status()
    return r.json()

def funding_history(coin, start_ms):
    rows, start = [], start_ms
    while True:
        batch = post({"type": "fundingHistory", "coin": coin, "startTime": start})
        if not batch:
            break
        rows.extend(batch)
        if len(batch) < 500:
            break
        start = batch[-1]["time"] + 1
    return rows

def load(assets, days):
    now = int(time.time() * 1000)
    start = now - days * 24 * 3600 * 1000
    data = {}
    for coin in assets:
        by_date = defaultdict(list)
        for h in funding_history(coin, start):
            d = time.strftime("%Y-%m-%d", time.gmtime(h["time"] / 1000))
            by_date[d].append(float(h["fundingRate"]))
        data[coin] = by_date
        time.sleep(0.1)
    return data

def trailing(by_date, dates, idx, window):
    rates = []
    for d in dates[max(0, idx - window):idx]:
        rates.extend(by_date.get(d, []))
    if len(rates) < 24 * (window - 1):
        return None
    return sum(rates) / len(rates) * 24 * 365 * 100

def main():
    data = load(ASSETS, 120)
    dates = sorted(data["HYPE"].keys())
    trade_dates = dates[WARMUP:]
    print(f"Warmup: {dates[0]} to {dates[WARMUP - 1]}")
    print(f"Tradable window: {trade_dates[0]} to {trade_dates[-1]} ({len(trade_dates)} days), capital ${CAPITAL:,.0f}")

    positions = {}
    funding_total = 0.0
    fees_total = 0.0
    trades = 0
    per_asset = defaultdict(float)

    for idx, day in enumerate(dates):
        if idx < WARMUP:
            continue
        for asset, pos in positions.items():
            day_rates = data[asset].get(day, [])
            gain = sum(day_rates) * pos["notional"]
            funding_total += gain
            per_asset[asset] += gain
            pos["held_days"] += 1
            pos["neg_streak"] = pos["neg_streak"] + 1 if day_rates and sum(day_rates) < 0 else 0

        avg7, avg30 = {}, {}
        for asset in ASSETS:
            a7 = trailing(data[asset], dates, idx + 1, 7)
            a30 = trailing(data[asset], dates, idx + 1, 30)
            if a7 is not None and a30 is not None:
                avg7[asset] = a7
                avg30[asset] = a30

        for asset in list(positions.keys()):
            a = avg7.get(asset)
            pos = positions[asset]
            forced = pos["neg_streak"] >= 3
            if a is not None and (forced or (pos["held_days"] >= MIN_HOLD_DAYS and a < EXIT)):
                fees_total += FEE_HALF * pos["notional"]
                del positions[asset]
                trades += 1

        ranked = sorted(avg7.items(), key=lambda kv: kv[1], reverse=True)
        for asset, a in ranked:
            if asset in positions or a < ENTRY or avg30.get(asset, 0) < ENTRY:
                continue
            if len(positions) < MAX_POS:
                notional = CAPITAL / MAX_POS
                positions[asset] = {"notional": notional, "held_days": 0, "neg_streak": 0}
                fees_total += FEE_HALF * notional
                trades += 1
            else:
                weakest = min(positions.items(), key=lambda kv: avg7.get(kv[0], -999))
                if a - avg7.get(weakest[0], -999) >= ROTATE_GAP and weakest[1]["held_days"] >= MIN_HOLD_DAYS:
                    fees_total += FEE_HALF * weakest[1]["notional"]
                    del positions[weakest[0]]
                    trades += 1
                    notional = CAPITAL / MAX_POS
                    positions[asset] = {"notional": notional, "held_days": 0, "neg_streak": 0}
                    fees_total += FEE_HALF * notional
                    trades += 1

    for asset, pos in positions.items():
        fees_total += FEE_HALF * pos["notional"]

    net = funding_total - fees_total
    print(f"\nRULES PORTFOLIO (v3, fair window)")
    print(f"  Funding collected: ${funding_total:,.2f}")
    print(f"  Fees paid:         ${fees_total:,.2f} across {trades} entries/exits")
    print(f"  Net:               ${net:,.2f}  ({net / CAPITAL * 100:.2f}% over the tradable window)")

    hype_rates = []
    for d in trade_dates:
        hype_rates.extend(data["HYPE"].get(d, []))
    bench = sum(hype_rates) * CAPITAL - 0.0023 * CAPITAL
    print(f"\nBENCHMARK (carry HYPE only, same tradable window)")
    print(f"  Net:               ${bench:,.2f}  ({bench / CAPITAL * 100:.2f}% over the tradable window)")

    print(f"\nFunding by asset:")
    for asset, gain in sorted(per_asset.items(), key=lambda kv: kv[1], reverse=True):
        print(f"  {asset:<10} ${gain:,.2f}")

if __name__ == "__main__":
    main()
