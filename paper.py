import json
import os
import sys
import time
from datetime import datetime, timezone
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
STATE = "paper_state.json"
LOG = "paper_log.csv"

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

def trailing_avg(coin, days, now_ms):
    hist = funding_history(coin, now_ms - days * 24 * 3600 * 1000)
    rates = [float(h["fundingRate"]) for h in hist]
    if len(rates) < 24 * (days - 1):
        return None
    return sum(rates) / len(rates) * 24 * 365 * 100

def load_state():
    if os.path.exists(STATE):
        with open(STATE) as f:
            return json.load(f)
    return {"cash": CAPITAL, "positions": {}, "total_funding": 0.0,
            "total_fees": 0.0, "cycles": 0,
            "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}

def save_state(s):
    with open(STATE, "w") as f:
        json.dump(s, f, indent=2)

def log(msg):
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    line = f"{stamp}  {msg}"
    print(line)
    with open(LOG, "a") as f:
        f.write(line + "\n")

def neg_day_streak(pos):
    days = sorted(pos["daily_rates"].keys())
    streak = 0
    for d in reversed(days[:-1]):
        if pos["daily_rates"][d] < 0:
            streak += 1
        else:
            break
    return streak

def cycle():
    s = load_state()
    now_ms = int(time.time() * 1000)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    meta, ctxs = post({"type": "metaAndAssetCtxs"})
    live = {}
    for asset, ctx in zip(meta["universe"], ctxs):
        live[asset["name"]] = {"funding": float(ctx["funding"]), "mid": float(ctx["midPx"] or 0)}

    for asset, pos in s["positions"].items():
        rate = live.get(asset, {}).get("funding", 0.0)
        gain = rate * pos["notional"]
        s["cash"] += gain
        s["total_funding"] += gain
        pos["funding_earned"] += gain
        pos["daily_rates"][today] = pos["daily_rates"].get(today, 0.0) + rate

    avg7, avg30 = {}, {}
    for asset in ASSETS:
        a7 = trailing_avg(asset, 7, now_ms)
        a30 = trailing_avg(asset, 30, now_ms)
        if a7 is not None and a30 is not None:
            avg7[asset] = a7
            avg30[asset] = a30
        time.sleep(0.1)

    for asset in list(s["positions"].keys()):
        pos = s["positions"][asset]
        held_days = (now_ms - pos["entered_ms"]) / 86400000
        a = avg7.get(asset)
        if a is not None and (neg_day_streak(pos) >= 3 or (held_days >= MIN_HOLD_DAYS and a < EXIT)):
            fee = FEE_HALF * pos["notional"]
            s["cash"] -= fee
            s["total_fees"] += fee
            log(f"EXIT  {asset}: 7d avg {a:.1f}%/yr, held {held_days:.0f}d, funding earned ${pos['funding_earned']:.2f}, exit fee ${fee:.2f}")
            del s["positions"][asset]

    ranked = sorted(avg7.items(), key=lambda kv: kv[1], reverse=True)
    for asset, a in ranked:
        if asset in s["positions"] or a < ENTRY or avg30.get(asset, 0) < ENTRY:
            continue
        mid = live.get(asset, {}).get("mid", 0)
        if mid <= 0:
            continue
        if len(s["positions"]) >= MAX_POS:
            weakest = min(s["positions"].items(), key=lambda kv: avg7.get(kv[0], -999))
            held_days = (now_ms - weakest[1]["entered_ms"]) / 86400000
            if not (a - avg7.get(weakest[0], -999) >= ROTATE_GAP and held_days >= MIN_HOLD_DAYS):
                continue
            fee = FEE_HALF * weakest[1]["notional"]
            s["cash"] -= fee
            s["total_fees"] += fee
            log(f"EXIT  {weakest[0]} (rotation): funding earned ${weakest[1]['funding_earned']:.2f}, exit fee ${fee:.2f}")
            del s["positions"][weakest[0]]
        notional = CAPITAL / MAX_POS
        fee = FEE_HALF * notional
        s["cash"] -= fee
        s["total_fees"] += fee
        s["positions"][asset] = {"notional": notional, "units": notional / mid,
                                 "entry_mid": mid, "entered_ms": now_ms,
                                 "funding_earned": 0.0, "daily_rates": {}}
        log(f"ENTER {asset}: 7d avg {a:.1f}%/yr, 30d avg {avg30[asset]:.1f}%/yr, notional ${notional:,.0f} at ${mid:.4f}, entry fee ${fee:.2f}")

    s["cycles"] += 1
    save_state(s)
    held = ", ".join(f"{a} (${p['funding_earned']:.2f})" for a, p in s["positions"].items()) or "none"
    log(f"CYCLE {s['cycles']}: cash ${s['cash']:,.2f} | total funding ${s['total_funding']:.2f} | total fees ${s['total_fees']:.2f} | holding: {held}")

if __name__ == "__main__":
    if "--loop" in sys.argv:
        while True:
            try:
                cycle()
            except Exception as e:
                log(f"ERROR: {e}")
            time.sleep(3600)
    else:
        cycle()
