import time
import requests

API = "https://api.hyperliquid.xyz/info"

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

def main():
    meta, ctxs = post({"type": "metaAndAssetCtxs"})
    cands = []
    for asset, ctx in zip(meta["universe"], ctxs):
        if asset.get("isDelisted"):
            continue
        cands.append((asset["name"], float(ctx["dayNtlVlm"])))
    cands.sort(key=lambda r: r[1], reverse=True)
    cands = cands[:40]

    now = int(time.time() * 1000)
    start30 = now - 30 * 24 * 3600 * 1000
    start7 = now - 7 * 24 * 3600 * 1000

    out = []
    for name, vol in cands:
        hist = funding_history(name, start30)
        r7 = [float(h["fundingRate"]) for h in hist if h["time"] >= start7]
        r30 = [float(h["fundingRate"]) for h in hist]
        if not r7 or not r30:
            continue
        avg7 = sum(r7) / len(r7) * 24 * 365 * 100
        avg30 = sum(r30) / len(r30) * 24 * 365 * 100
        pos = sum(1 for r in r30 if r > 0) / len(r30) * 100
        out.append((name, avg7, avg30, pos, vol))
        time.sleep(0.1)

    out.sort(key=lambda r: r[1], reverse=True)
    print(f"{'ASSET':<12}{'7D AVG %/YR':>13}{'30D AVG %/YR':>14}{'% HRS POS':>11}{'24H VOL $':>15}")
    for name, a7, a30, pos, vol in out:
        print(f"{name:<12}{a7:>13.1f}{a30:>14.1f}{pos:>10.0f}%{vol:>15,.0f}")

if __name__ == "__main__":
    main()
