# Funding Bot V5.10 — Paired Maker Edition

This edition selects the exact 75% concentration, paired-maker portfolio candidate from the V5.10 research results, with basis forecasting enabled and hypothetical idle interest disabled. The complete V5.10 code and original comparisons remain available.

## Run the selected strategy

Python 3.11+:

```bash
python -m pip install -r requirements.txt
python paired_maker.py
```

The runner uses the included checksum-verified 90-day historical archive, runs the selected strategy and the original fixed HYPE benchmark, and checks exact equity, trade, configuration and metric parity against the archived V5.10 comparison. Outputs are written to `runs/paired-maker/comparison.json` and `comparison.csv`. No credentials or exchange connectivity are needed.

| Result | Paired maker | Fixed HYPE |
|---|---:|---:|
| 90-day return | +1.62677% | +1.3167% |
| Funding | $155.31 | $180.20 |
| Execution costs | $32.94 | $50.32 |
| Capital utilization | 83.46% | 84.38% |

## Selected policy

- Dynamic entry, funding persistence, capital-efficient sizing, 75% maximum concentration, minimum 15% reserve, up to three positions.
- Cost-aware partial rotations, liquidity-adjusted total matched exposure (0.25% volume participation), positive-basis research and early basis-risk protection.
- Paired simulated maker fills; both limits must trade through during a later completed hourly candle. Ordinary exits can be repriced; unmatched orders use taker fallback after four hours. Existing emergency exits remain taker.
- Hybrid maker-taker simulation **disabled** in the dedicated preset; no idle yield credit. Shared-margin model unchanged.

## IMPORTANT: historical research, not a live or paper deployment

This is the exact backtested strategy, not a production execution implementation. The selected preset is available only for historical snapshots. The existing `paper.py` and testnet-only `live.py` were **not** switched to this strategy. Live/paper deployment would require separate real-time paired-order reconciliation, unmatched-leg and partial-fill handling, and forward paper validation. The historic candle simulator cannot establish real-world maker queue position, execution timing or simultaneous fills. The same historical window has been examined before, and positive-basis scoring made no incremental primary-sample trades. Past returns are not a guarantee.

Full V5.10 methodology and stress scenarios are in `V5.10_PORTFOLIO_RESEARCH.md`; previous experiments remain reproducible using `portfolio_study.py`.
