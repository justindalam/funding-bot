import requests

API = "https://api.hyperliquid.xyz/info"

def main():
    meta, ctxs = requests.post(API, json={"type": "metaAndAssetCtxs"}, timeout=30).json()
    rows = []
    for asset, ctx in zip(meta["universe"], ctxs):
        if asset.get("isDelisted"):
            continue
        funding_hourly = float(ctx["funding"])
        rows.append((asset["name"], funding_hourly * 24 * 365 * 100, float(ctx["dayNtlVlm"])))
    rows.sort(key=lambda r: r[1], reverse=True)
    print(f"{'ASSET':<12}{'FUNDING %/YR':>14}{'24H VOLUME $':>16}")
    for name, ann, vol in rows[:20]:
        print(f"{name:<12}{ann:>14.1f}{vol:>16,.0f}")

if __name__ == "__main__":
    main()
