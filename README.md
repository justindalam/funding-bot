# Funding Bot V6 | Spot-first forward paper trading

V6 is the first build that can paper trade the current model. It is not a new
strategy. It runs the V5.1 cost-aware entry gate (30-day forecast, 2x cost
coverage) and the V5.11 spot-first execution against live Hyperliquid books in
paper mode, and logs every hedge so the assumed 2/5/10 bp perp slippage ladder
can be replaced with a measurement. No orders are sent anywhere.

## Run it

```bash
python paper.py --loop --db data/paper.sqlite
```

The first log line must read
`V6 paper config | execution=maker ... dynamic_entry=True forecast_days=30 cost_multiple=2 variant=portfolio spot_first=True paper_live_execution=True fill_rule=trade_through ...`.
If it does not show the gate and spot-first on, the run is not measuring V6.

`--loop` is required. Without it there is no execution worker, so spot-first
orders post but can never fill (a warning says so).

## Which modes run spot-first

| Command | Entry gate | Execution | Measures V6? |
|---|---|---|---|
| `paper.py --loop` (default) | 30d / 2x | Spot-first, live tape and books, simulated IOC hedge | **Yes** |
| `paper.py --loop --no-spot-first` | 30d / 2x | Paired maker limits filled from hourly candles (V5.1 control path) | No |
| `paper.py --loop --no-dynamic-entry --no-spot-first` | Fixed 10% bar | Exactly the pre-V6 paper config | No (v4 control) |
| `paper.py --no-dynamic-entry` alone | | Refused: spot-first needs the gate | |
| `paper.py` without `--loop` | as above | No execution worker; spot-first orders never fill | No |
| `v511_study.py`, `study.py` with `spot_first=True` | 30d / 2x | Historical candle model, every hedge assumed to fill in full | Backtest only |
| `live.py` (testnet) | none | Its own manual `open_pair`; not wired to the strategy | No |

## How a pair event runs in paper

1. The hourly loop decides entries and exits exactly as in V5.11 and posts the
   spot leg only, as a post-only limit at the touch.
2. The execution worker (`fundbot/executor.py`, every 1 s) polls the public
   spot tape (`recentTrades`, every 5 s per resting order). Under the default
   `trade_through` rule a fill counts only when a trade prints strictly
   through the posted level. A print at the level is logged as a touch and is
   not a fill. If the tape skipped trades between polls, 1-minute candles over
   the gap are checked, with the fill timed at the end of that minute.
3. On a fill the worker records the perp and spot books and starts a 60 s
   deadline. It hedges the residual with limit IOCs priced off the last
   observed perp touch, widening 2, 5, 10, 20, then 30 bp (the existing
   `max_slippage` cap), every 2 s. Each IOC is simulated against the book that
   exists when it arrives, so a moved market can produce a zero or partial fill.
4. At the deadline any residual is compensated:
   - Entry: the excess spot is sold at taker within the 30 bp cap.
   - Exit: the remaining perp short is bought back within the cap. The spot is
     never re-bought, so the thin spot book stays maker-only outside emergencies.
   If compensation does not fill in full, the event halts (engine halt, alert,
   no new entries).
5. Every transition is written to SQLite before the next one. An attempt is
   stored as pending before it is simulated, so a crash in between shows up on
   restart as an unknown outcome and halts. It is never retried.
6. The next hourly step books the event at the measured prices: the matched
   units, the perp VWAP and any compensation loss. A pair that already exists
   is booked even if eligibility has since changed (with an alert), because it
   exists. Orders whose spot leg filled (`exec_id`) can no longer be canceled
   by the operator HALT, a risk halt, an eligibility recheck or the 4-hour
   patience timeout.
7. Unmatched cap: if residual still unhedged after at least one IOC exceeds
   10% of equity across assets, new entries are blocked until it clears.
   Resting spot entries are canceled at the next hourly step, or at once if
   they fill while blocked. This blocks entries; it never liquidates.
8. Entry patience: an entry with no tape fill after 4 hours is canceled with no
   exposure. An ordinary exit with no tape fill after 4 hours closes both legs
   at taker on the current book, as in V5.11. Hourly candles never fill V6
   paper orders.

## What to read after the run

| Table | One row per | Key fields |
|---|---|---|
| `hedge_log` | spot fill (entry or exit) | `hedge_slip_bps` vs perp mid at the fill, `unmatched_ms`, `detection_latency_ms`, IOC limits, residual after each attempt, compensation qty/price, `basis_vs_spot_fill_bps` |
| `order_log` | posted spot order | posted level, posted time, touched/touched_at, traded_through/through_at, `through_volume`, `filled_at`, outcome, `tape_gaps`, reprices |
| `exec_events` | pair event | full state machine record (JSON) |

```sql
SELECT side, COUNT(*), AVG(hedge_slip_bps), AVG(unmatched_ms)/1000.0 FROM hedge_log GROUP BY side;
SELECT side, AVG(outcome='filled'), AVG(touched), AVG(traded_through) FROM order_log WHERE outcome IS NOT NULL GROUP BY side;
```

Maker fill rate is `filled / (filled + canceled_or_expired)` in `order_log`.

## Known measurement limits

- Fill detection polls REST every 5 s, so the book captured "at the fill" is
  the book at detection. `detection_latency_ms` records the gap. A live bot on
  the `userFills` WebSocket would react in milliseconds, so measured slippage is
  biased pessimistic by up to a few seconds of drift.
- Trade-through fills the whole order on the first print through the level,
  regardless of queue. `through_volume` is logged so a queue haircut (1x/2x/4x
  the order size) can be applied to the same log afterward.
- The engine's per-route cost buckets compare fills with the hourly mid.
  `hedge_log` compares them with the mid at the fill moment and is the figure
  to use.
- Feeding measured slippage back into the gate is deferred until the log has
  real data.
- Halts persist. Inspect `exec_events` and `hedge_log`, then start a fresh
  database. Do not clear a halt to hide a loss.

## V6 parameters (`fundbot/config.py`, paper only)

| Parameter | Default |
|---|---|
| `paper_fill_rule` | `trade_through` (`--fill-rule touch` is optimistic, research only) |
| `hedge_ioc_offsets_bps` | 2, 5, 10, 20, 30 |
| `hedge_retry_seconds` | 2 |
| `hedge_deadline_seconds` | 60 |
| `compensation_cap_bps` | none, meaning `max_slippage` (30 bp) |
| `max_unmatched_pct` | 10% of equity |
| `tape_poll_seconds` | 5 |

The backtest never reads these. V5.10 paired maker (+1.627%), hybrid (-0.180%),
the V5.11 slippage ladder, the frozen v4 control and the V5.1 gate control all
reproduce exactly.

# Funding Bot V5.8 | Combined research candidate

V5.8 combines dynamic entry, early basis protection and hypothetical idle
cash interest in the historical-only `Config(variant='combined', dynamic_entry=True)`
configuration. These were the established entry control and two promising
V5.7 research upgrades. The seven individual V5.7 alternatives and the V5.6
research suite remain available. Persistence, dynamic exit, rotation, dynamic
sizing and liquidity sizing are not included in this promoted combination.
Live, paper and regular backtest scripts and their default parameters are unchanged.

## Run the comparison

```sh
python -m pip install -r requirements.txt
python combined_study.py --out runs/my-comparison
python -m unittest discover -s tests -v
```

The included results are in runs/v58: comparison.json, comparison.csv,
and an interactive dashboard.html that opens directly in a browser.
The detailed report is V5.8_COMPARISON.md.

The five primary experiments use the identical frozen 90-day window.
They compare original passive fixed HYPE, fixed HYPE with the same hypothetical
idle interest, dynamic entry, the combined candidate with zero interest,
and the combined candidate with 5% assumed idle APR. Both passive cases
continue to bypass the active entry/exit selection process and preserve the
existing emergency risk management. The explicit benchmark idle overlay
changes only simulated cash interest. The ordinary benchmark is exactly
unchanged.

The combined candidate retains the established 4% two-hour or 5% immediate
early basis exit and 24-hour asset cooldown. The existing 10% emergency
halt and model maintenance rules take priority. Idle cash accrues
hourly using the preceding completed snapshot, excluding the 15% emergency
reserve and committed pending entry cash. This assumes instantly redeemable
interest with no lending fees, delays, counterparty or smart contract risk.
There is no real lending integration or execution on mainnet. A zero-rate
candidate tests the trading mechanism alone. The sensitivity group applies
0%, 3%, 5%, 8% nominal APR to both candidate and passive HYPE. Default
entry profitability and financing hurdle are not changed.

Five stress comparisons repeat the original gradual and abrupt basis shocks,
halved funding, doubled trading fees and negative funding week. Exact parity
against the archived dynamic entry and passive HYPE results is required.
The archive has already been studied; returns cannot establish generalization
to unseen periods. The previous backtest data and execution limitations
continue to apply.

---

# Funding Bot V5.7 | Independent strategy hypotheses

This release keeps the V5.6 research suite and adds seven independent,
opt-in historical experiments. No feature combination is selected or
enabled for production. The entry and execution scripts (paper.py,
backtest.py, live.py) are unchanged. The research baseline is the V5.1
dynamic-entry configuration with a 30-day forecast, 2× cost multiple,
maker execution, shared-margin simulation, $10,000 capital, three slots,
50% per-asset cap and 15% reserve. All other parameters remain the same
for the primary trials except the mechanism under study.

Run from the extracted project directory with Python 3.11+.

```sh
python -m pip install -r requirements.txt
python upgrades.py --out runs/my-upgrade-study
python -m unittest discover -s tests -v
```

Open **runs/v57/dashboard.html** in your browser to explore the included
study. The dashboard has six sections with clickable comparisons, hourly
curves, per-asset cost attribution, chronological windows, stresses,
capacity checks, hypothetical yield sensitivity and executed trades.
`upgrades.csv` contains the metrics and `upgrades.json` contains the full
configuration, candle counts, dataset hash, alerts, trade sequences and equity
curves. See V5.7_RESEARCH_REPORT.md for the result interpretation.
The V5.6 dashboard and study are still provided separately.

## Independent research switches

The Config.variant field allows exactly one of control, persistence,
exit, rotation, sizing, liquidity, basis or idle. Non-control variants
require dynamic_entry=True and historical snapshots. There is no new
mainnet execution, borrowing, lending, bridge or external venue code.
No real funds are transferred; cross-exchange arbitrage is excluded.
All funding profiles use completed settlements through the decision
hour and require a complete trailing 168-hour window.

- Persistence requires positive trailing 6h and 24h annualized funding
  and at least 75% strictly positive settlements over seven days.
  Eligible candidates are ranked by their existing economic score times
  that positive fraction. Pending entries recheck the gate.
- Dynamic exit forecasts the next seven days using the less negative of
  the 24h and 72h rates, provided both are negative. If projected losses
  exceed conservative taker close cost, submit an exit using the existing
  execution path, even before the 14-day hold. Existing exit reasons
  remain. This rule is an additional exit; entry rules remain unchanged.
- Rotation preserves the 5-point gap, 24h confirmation (consecutive
  decision hours) and 14-day hold. Compare the lower of 7d and 30d
  forecasts on each leg's current short notional, rather than a 7d-only
  comparison. Require incremental expected funding greater than 2×
  estimated immediate taker switching costs. Among eligible aged
  holdings, consider the lowest projected dollar funding. As in the
  original maker flow, after an exit fills, entry selection is reevaluated
  from current eligible assets. The intended replacement is not guaranteed.
- Dynamic sizing scales baseline notional by forecast net APR on deployed
  capital divided by 10%, clamped to 0.5×–1.5×, then caps the quantity
  by available unreserved cash net of pending maker commitments and the
  50% asset cap. A small price buffer protects maker limit reservations.
  Actual fill checks still protect reserves and allocation. Held positions
  are not resized.
- Liquidity-adjusted sizing caps base notional at 0.25% of the lower of
  current spot/perp hourly USD volumes and their trailing 24h average hourly
  volumes, with the same small price buffer. Pending openings are canceled
  when current volume or final execution prices invalidate the cap. Missing
  volume blocks entry. Existing exits remain unrestricted by this cap.
  These are volume proxies, not executable depth or queue-position data.
- Early basis protection closes at taker at 5% absolute spot/mark divergence
  or two consecutive hourly readings at or above 4%. It blocks that asset
  for 24 hours after a protective exit. Existing emergency and maintenance
  logic, including the 10% shared-margin emergency halt, takes precedence.
  A price jump can cross both thresholds in one candle.
- Idle yield credits a hypothetical 5% nominal APR hourly on prior
  completed snapshot's uncommitted cash above the 15% emergency reserve;
  openings awaiting fills exclude their committed cash. Accrual assumes
  instantaneous free access and no protocol risk, withdrawal cost or
  delay. Skipped ticks and halts do not accrue. The primary experiment
  leaves the entry hurdle unchanged; supplementary experiments vary
  assumed APR (0%, 3%, 5%, 8%) and separately price 5% into the existing
  financing-cost gate. Compounding only occurs while interest stays idle.
  Interest is separate from funding and asset trading costs.

## Validation design

The included window is 90 days with 30-day signal warmup. The dataset is
frozen and checksum verified and the universe completeness guard is
unchanged. Exact hourly equity, funding and cost parity are verified for
the dynamic control, the 0% idle yield trial and the passive HYPE benchmark.
No parameter optimization was used to select the illustrative rules. Three
retrospective adjacent 30-day windows restart flat and force closure.
They are not independent unseen validation. The original sample is already
known and contains few independent entries.

Nine synthetic stress scenarios are each replayed across all eight primary
configurations: double fees, funding halved, 24h negative funding, 90% lower
volume, gradual 2/4.5/7/15% spot-price reductions over four midpoint hours,
abrupt 15% spot-price reduction, 72 hours of -0.01% hourly funding starting
at the first replay hour, seven days of -0.01% hourly funding starting at
day 45, and a 48-hour ETH spike (+0.06% hourly rate) followed by 48 hours
of -0.01% from day 45. All funding shock signals and settlements are
recomputed from the same synthetic funding path, with known timestamps.
Price shock levels are applied to historical spot closes and candle
ranges in the designated hours; perpetual prices are unchanged.
Capacity tests use $50k and $100k for control, dynamic sizing and
liquidity sizing. Historical fills still use atomic paired hourly
maker fills, imputed spreads and capped 60-bps historical slippage.

There are 116 results including passive HYPE, duplicate controls in
different groups and sensitivity runs. They are not 116 independent
historical samples. Research findings are presented without merging
features or changing default production trading behavior.

---

# Funding Bot V5.6 | Offline research suite

Open **runs/v56/dashboard.html** directly in a browser after extracting the ZIP. It contains the complete results and needs no server, exchange connection or credentials. The root research.html is a template. The existing paper dashboard is separate.

Run the full study with Python 3.11+ from this directory.

```sh
python -m pip install -r requirements.txt
python study.py --out runs/my-study
python -m unittest discover -s tests -v
```

Use a different output directory to preserve earlier studies. Each contains dashboard.html, study.json with hourly equity, trades, settings, window hash, candle counts and fold scores, and experiments.csv with full-window metrics. Open another study.json from the dashboard to review a saved run. Click an experiment or heatmap cell to inspect it, hover for hourly values and open Trade log for fills. The viewer is offline. Rerun Python to recompute results.

## Research design

- V5.2 measures returns, drawdowns, costs, utilization and per-asset carry. Returns include basis P&L. Net carry equals signed funding less execution costs, including signed shortfall and impact. Basis P&L is the equity change left after carry. Concentration is the largest absolute asset carry divided by total absolute carry. Persistence is the percentage of positive held funding events at six-decimal event precision.
- Daily observations use 24-hour intervals from the start and weekly losses use overlapping seven-day returns. Sharpe and Sortino assume zero hurdle and scale by √365 with sample standard deviation and root mean squared downside respectively. Calmar divides compounded annual return by max drawdown. Underwater spells include unfinished spells. Undefined ratios are blank. Annualization is an extrapolation.
- Utilization averages spot entry cost plus posted margin excluding funding over elapsed hours. Deployed return uses that average denominator. Maker and fallback percentages use posted pairs as denominator, excluding forced closes from fallback. Cancellations can leave a gap. Break-even hours estimate cost per completed trade divided by mean funding per occupied slot-hour.
- V5.3 tests eight fixed APR thresholds and 42 forecast horizon / cost multiple combinations. Passive HYPE is a separate reference. The research loop uses the same engine with cached trailing signals, checks the frozen dataset and requires exact hourly equity, funding and cost parity against three saved controls. The trading defaults remain unchanged.
- V5.4 chooses the highest training return among dynamic runs ending flat without a halt. Smaller drawdown then grid order break ties. Zero trades can win. Each 30-day training window precedes a fresh 15-day test. The shared boundary close ends one period and seeds the next. Prior history supplies trailing signals. Three forward folds precede the final historical holdout. All dates have been inspected before. Fresh capital and forced closing costs make these short tests different from continuous trading, especially with the 14-day hold. Collect new data before making generalization claims.
- V5.5 repeats both controls with doubled fees, doubled base slippage, halved funding including warmup, negative absolute rates for 24 hours, 50% and 10% remaining candle volume, a one-hour 15% spot drop across assets, six missed decision ticks with settlement catch-up, alternating masked maker opportunities, exclusion of the highest net carry asset, and taker execution. Timed shocks begin around day 45. Outage equity remains marked hourly. Shocks can change eligibility and trade selection. Nine capital levels per control span $1k to $1m. Historical volume is a liquidity proxy. The 60 bps cap and atomic simulated fills can overstate capacity.
- V5.6 provides the interactive viewer. Stress and capacity chart references always use unshocked $10k controls. The dashboard does not place orders.

# Funding Bot V5.1 | Dynamic profitability experiment

After installing requirements.txt with Python 3.11+, run:

```sh
python lab.py --dynamic
python lab.py --dynamic --forecast-days 14 --cost-multiple 1.5 --financing-apr 0
```

Each invocation first reproduces the full frozen V4 report and aborts on
mismatch. The dynamic variant runs separately. See runs/<UTC timestamp>/
for the full reports, manifest and CSV. A completed default experiment
is in research/dynamic-example/. Static sweeps still use --entries.
Paper, live and ordinary CLI defaults remain unchanged.

## Decision rule

* Forecast the lower of trailing 7- and 30-day funding APRs over 30 days.
  Multiply by rounded units times current mark times days/365.
* Estimate both legs at entry and exit using current liquidity. Maker
  estimates include both fees and historical participation impact without
  assuming spread capture. Taker estimates include fees and adverse quote
  differences. The taker quote already embeds historical impact.
* Add optional simple annual financing expense on spot plus margin
  capital (APR in percentage points, default zero). This affects screening
  only. The replay ledger does not charge financing.
* Require forecast APR strictly above the 6% exit threshold, positive
  projected net and projected funding at least 2x estimated costs.
  Rank by projected net divided by deployed capital. The original
  rotation gap, confirmation and incumbent exit checks remain in force.
* Recheck pending eligibility and recalculate for taker fallback.
  Missing or zero hourly historical spot volume excludes new entries.
  Forecast events show estimates for posts and attempted fills. Only
  entry events indicate a booked trade. Forecasts use current indicative
  prices. Actual maker fills use original posted limits.
* The benchmark bypasses this screen. No sizing or risk settings changed.

These are exploratory defaults. Funding persistence, closing liquidity
and maker execution are uncertain. The 90-day period was already used
during development. Five dynamic entries cannot establish a durable
advantage. Test on a separate period before considering promotion.

# Funding Bot V5.0 research starter

The unchanged V4 trading engine at commit 3ef9c17 is the control.
The online backtest CLI and offline lab share the same replay loop.
The original V4 documentation follows below.

## Reproduce the experiment

Use Python 3.11+ from the unzipped funding-bot-v5 directory.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python lab.py
python lab.py --entries 7 8 12
python -m unittest discover -s tests -v
```

After dependency installation the lab runs offline. The first command with
lab.py reproduces the full saved V4 JSON, including all events and both
equity curves. The second runs that check first, then varies only entry APR
for both funding averages. Use percentage points, e.g. 8 for 8%. This first
experiment restricts entries to above the fixed 6% exit. No settings are
promoted to paper or testnet. Each successful experiment creates a new
runs/UTC-timestamp directory with the config, input and source hashes,
per-run JSON and comparison.csv. The example output is in research/example/.
The ordinary backtest.py CLI still fetches a rolling window.

## Frozen data and interpretation

research/control.json is the original V4 report. The original raw candles
were not archived, so the replay input was reconstructed from cached funding
and newly downloaded public candles and market metadata for that same period.
The V4 universe validation ran during capture. The compressed JSON includes
11 assets, hourly rates, spot and perp candles and metadata. NEAR has 2,054
spot hours because its spot series begins later. The other spot series and
all perp series have 2,880 hours. The lab verifies SHA-256 checksums and
coverage before replay. The 30-day warmup begins 2026-08-18 00:00 UTC.
The 90-day evaluation runs 2026-09-17 through 2026-12-16 00:00 UTC.

This window was already inspected during development. Treat the sweep as
in-sample exploration. It cannot establish an optimal entry threshold.
Slot use is position-hours with settled funding divided by available
slot-hours. Net funding excludes basis P&L. Portfolio return includes it.
The historical listing map, modeled fills and impact, shared margin and
OI assumptions remain those of V4. Future work includes collecting new
windows, walk-forward validation and sensitivity analysis.

---
# Funding Bot v4

Hyperliquid funding research, hourly historical replay, persistent paper trading, read-only dashboard and a separately gated testnet paired-order utility. **This is a research prototype, not a production trading system. Mainnet order execution is deliberately absent.** No API key is needed for research or paper trading.

## Quick start (macOS / Linux, Python 3.11+)

```sh
cd funding-bot-v4
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python scanner.py
python backtest.py --days 90
python paper.py
python paper.py --loop
```

The runner checks for settled hourly funding and sleeps until about 30 seconds after the next UTC hour. Stop it with Ctrl+C. Run only one paper loop; SQLite transactions also prevent concurrent cycles from double crediting. Use `python paper.py --db data/experiment.sqlite` for a separate experimental portfolio. Do not change strategy settings mid-run without starting a new database. The default dashboard reads `data/paper.sqlite`.

In another terminal (activate the same environment):

```sh
python -m pip install -r requirements-dashboard.txt
streamlit run dashboard.py --server.address 127.0.0.1
```

Open the local URL displayed by Streamlit, normally http://localhost:8501. Click Refresh to update. Run the bot separately; the dashboard never submits orders. Optional alerts: export `FUNDBOT_WEBHOOK` to your own trusted webhook endpoint accepting a JSON `text` field. Never include wallet credentials. Webhook delivery is best effort; SQLite events are the authoritative local record.

## Strategy (single source of truth: fundbot/config.py)

* Original 11-asset universe for backtest and paper; scanner searches top 40 perps by volume. Reviewed pinned wrapped spot pairs are supported; other assets retain exact-name USDC spot matching. See the alias table below.
* Both trailing 7D and 30D funding APR >= 10% to enter; rank 7D then 30D. Require all expected hourly settlements; no fabricated rates.
* 7D APR < 6% after 14 days, or 3 complete consecutive UTC days of negative funding, triggers exit. A missing day does not count as a negative day. After the minimum hold, negative aggregate settled funding over the preceding seven complete UTC calendar days also triggers an exit (current partial day excluded). Positions retain the current day and ten preceding complete days of funding records.
* At most 3 equal initial allocations, no more than 50% of starting capital per asset initially. Perp leverage at most 2x at entry, 15% starting cash reserve. Notional sized from spot + margin + costs, not total portfolio capital. No compounding allocation by default.
* Challenger needs 5 percentage points improvement for 24 continuous hours (missing cycles reset confirmation). Old position must be held 14 days. Estimated incremental 30-day funding must exceed estimated exit and entry fees plus execution shortfall. Persistence horizon is an assumption, not a forecast.
* Default minimum spot daily volume $100k, perp daily volume $1m, perp OI $500k; maximum spread 50 bps, entry slippage 30 bps per leg, basis 3%. These are new illustrative engineering defaults, not calibrated optimal levels. Historical replay uses explicit proxies.
* Entry fees 7 bps spot + 4.5 bps perp, configurable, per leg notional; exits charge the same rates. These preserve the original 11.5 bps combined side assumption but are not verified account-specific venue fees.
* Equal token units for long spot/short perp; simulated fill prices from order-book depth. Capital is debited for spot, margin and fees; equity includes both legs. Spot/perp price divergence can cause P&L.
* Funding credited once per settlement timestamp, only after entry, with historical perp candle close as a proxy for settlement notional. On restart, missing hours are recovered; incomplete history blocks the cycle and logs an error rather than inventing income. Funding paid/received is reflected in short margin. SQLite commits balances, events and equity atomically.
* Simulated margin warning at 25%, top-up toward 30% in isolated or 40% in shared mode from free cash, emergency exit below 15%, modeled maintenance 5%. A modeled maintenance breach writes off short collateral, releases the spot at current mid, and halts entries. These thresholds are deliberately simplified; actual liquidation tiers and price path are not modeled exactly. Continuous paper mode now checks risk independently every five seconds by default; polling and API delays can still miss fast moves. A halt persists and requires review; use a fresh database for a new experiment, not to hide losses.

## Reviewed spot alias map (V4)

`fundbot/market.py::SPOT_ALIASES` is the single reviewed table, keyed by the **spot universe pair index**, not the spot token index or a symbol pattern. The nine supplied mappings are:

| Perp asset | Wrapped spot token | Spot pair index |
|---|---|---:|
| ZEC | UZEC | 272 |
| BTC | UBTC | 142 |
| ETH | UETH | 151 |
| SOL | USOL | 156 |
| NEAR | ONEAR | 496 |
| ENA | UENA | 206 |
| PUMP | UPUMP | 188 |
| XPL | UXPL | 210 |
| FARTCOIN | UFART | 162 |

For a mapped perp, an exact-name spot token or wrapper at another pair index cannot substitute for the approved pair, regardless of volume. The pinned pair must also have the expected base token name and USDC quote. Unmapped assets (including HYPE and PURR) retain exact-name matching and the highest-volume tie-breaker. If a pin is absent or reused for a different token, no mapped-asset fallback is allowed. The selected spot market's identifier, price, volume, size decimals, pair index and base-token index flow through `API.markets()`; downstream book and candle requests use its actual `spot_coin`. Testnet balance checks use the resolved base-token index rather than the perp symbol or an ambiguous token name.

**How to review another pair before adding it:**

1. Query the public venue info endpoint with `{"type":"spotMeta"}` (mainnet for research, testnet separately for testnet execution). For example:

   ```sh
   curl -fsS https://api.hyperliquid.xyz/info \
     -H 'Content-Type: application/json' -d '{"type":"spotMeta"}'
   ```

2. Find the intended `universe` record and inspect its `index`, `name` and two `tokens` indices. Resolve those indices in the returned `tokens` array; check the base token's name, canonical identity/token ID, wrapping issuer and redemption relationship to the perp underlying, size decimals, and USDC quote. A matching name alone is not proof of identity. Check the actual market and its liquidity using `spotMetaAndAssetCtxs` and `l2Book`.
3. Add only the verified `pair_index: (perp_asset, expected_base_name)` to `SPOT_ALIASES`, record verification evidence in the commit and add a fixture/regression test. Never generate aliases by prefix or fuzzy matching. Re-review after listing migrations. Testnet indices can differ from mainnet; a missing/mismatched pin is intentionally not guessed or replaced. Do not add a testnet-specific mapping without separately verifying it.

The nine pair indices in this release are the verified list supplied in the change request; they were exercised with offline metadata fixtures, not independently fetched from the exchange during this build. The expanded eligible spot universe can change V3 backtest results even in explicit taker mode.

## Execution mode (V4)

`Config.execution_mode` is `"taker"` or `"maker"` (default for paper/backtest). Taker fills retain the V3 book-walk path, fee rates, sizing and risk rules. `maker_timeout_hours` defaults to 4. Configurable illustrative maker fees are `spot_maker_fee=0.0004` (4 bps) and `perp_maker_fee=0.00015` (1.5 bps), versus the unchanged taker assumptions of 7 and 4.5 bps. Verify your actual fee tier; these are modeling inputs, not a guarantee of exchange fees. Entry sizing and rotation economic screening retain the conservative original taker-cost allowance so the strategy thresholds and initial capital allocation are not relaxed.

```sh
python backtest.py --days 90 --execution taker
# Copy data/backtest.json if you want to retain both reports.
python backtest.py --days 90 --execution maker
python paper.py --loop --execution maker --db data/maker.sqlite
```

Normal simulated entries and exits post equal-size paired limits at the near touch: spot buy/perp sell on entry, spot sell/perp buy on exit. Each buy posts at best bid, each sell at best ask. The engine persists pending orders in the same SQLite state, reserves their entry slots, and does not debit cash, book positions or earn funding before an entry fill. A completed later hourly candle must strictly trade **through**, not just touch, the posted prices. The order's original limit prices remain fixed. A fill is booked at the later candle's end, using the limits; normal exits continue earning funding until the modeled close. At the fourth hourly tick, an unfilled pair attempts the existing taker book walk (or the historical taker proxy in replay). If fallback cannot execute within existing constraints, the order is canceled without a fabricated fill; an unresolved exit halts new entries. Entries are rechecked for eligibility, reserve and asset cap at execution. A rotation closes the incumbent first; a new candidate is considered using current eligibility once the slot is free. Pending entries count against slots. Pending orders are canceled on end-of-test or risk halt as appropriate. Emergency exits and end-of-test liquidation of remaining positions use immediate taker simulation, never wait for maker limits. The configured margin mode and risk ladder apply to both fill paths.

**Important simplifications:**

- The paper/backtest engine models the two legs as **one atomic matched pair, all-or-nothing per hour**. Both candles must trade through their respective limits in the same eligible completed hour. There are no fractional paper fills, independent-leg fill timestamps, mixed maker/taker legs within a single pair, queue position, or interim one-leg exposure. Actual exchange orders can fill independently, so this is not a faithful execution or fill-probability model. It avoids inventing unmatched exposure/accounting in the existing equal-unit engine; it can undercount fills while understating leg risk.
- The posting candle cannot fill its own order. In forward paper mode, a candle starting before the observed posting time is ignored; the first fully subsequent candle is eligible. Timeout is measured in hourly strategy ticks. After downtime the engine evaluates the latest completed candle only; it does not retroactively book missed maker fills or invent funding for them. Missing candles cannot prove a maker fill. The timeout path requires executable depth; otherwise no fill is recorded.
- Historical order books are unavailable. Historical maker bid/ask limits are approximated as close ± the existing `historical_slippage` (10 bps); the taker fallback also uses the participation-adjusted historical slippage proxy. This is not reconstructed historical best bid/ask. Hourly OHLC does not establish order queue priority or intra-hour chronology. Fill timing, fees, execution shortfall and liquidation estimates remain illustrative.
- The engine records the path for each simulated pair (two legs), aggregates `fees`, signed `shortfall`, `total` and `fills` per path in `execution_costs`, and includes them in the backtest report and dashboard. Shortfall is measured against contemporaneous mids, can be negative (price improvement), and is not another cash debit. Funding and actual modeled fees affect equity; shortfall is a diagnostic. Older V3 ledgers lack fee/shortfall attribution: the prior taker cost total is preserved as `legacy_taker_cost` once new fills are recorded. Use a separate fresh database for a clean comparison; never change modes while orders are pending.

The paper risk monitor still operates independently on open simulated positions; it can cancel pending entries on a halt. No mainnet execution or private-account risk watcher is added.

### Manual testnet maker execution

```sh
python live.py open HYPE --usd 25 --execution maker --execute-testnet
python live.py close HYPE --execution maker --execute-testnet
```

All prior testnet gates, filesystem lock, durable HALT, isolated leverage configuration, net delivered spot sizing, dust tolerance and repeated balance reconciliation remain in place. `--execution taker` remains the default. In maker mode each opening leg uses a fresh near-touch post-only (`Alo`) order; the spot order is resolved first, then the perp short is sized from the actual net spot balance and rounded to common precision. Resting orders are polled once per second for up to 60 seconds per leg (plus request latency). On timeout the unfilled remainder is canceled and terminal order status is confirmed with a bounded additional 10-second verification window. A cancellation/fill race is reconciled from the terminal filled quantity. Unknown outcomes, malformed/ambiguous responses, unconfirmed cancellations, or residual balances/orders leave HALT intact; no automatic retry. Partial short fills use the existing taker compensation sale to restore the hedge promptly. In maker close mode the short is reduced with a post-only reduce-only order, and corresponding spot is sold via the existing taker reconciliation path. No automatic taker fallback is used for unfilled opening maker orders on testnet; a confirmed zero/ambiguous opening fill retains the existing failure/HALT policy. Sequential execution can leave temporary directional exposure while the next leg rests. This is a manual testnet experiment, not an unattended execution engine.

SDK references: [post-only examples](https://github.com/hyperliquid-dex/hyperliquid-python-sdk/blob/master/examples/basic_adding.py), [order and cancellation example](https://github.com/hyperliquid-dex/hyperliquid-python-sdk/blob/master/examples/basic_order.py), [order status schema](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint#query-order-status-by-oid-or-cloid). New execution tests use mocked SDK responses; authenticated exchange orders were not sent.

## Backtest interpretation

`python backtest.py --days 90` downloads 30 days of warmup plus the requested tradable period and replays hourly completed candles and settlements. It compares the shared strategy engine with a passive HYPE position initiated at the start using the same execution mode, leverage, reserve, fees and risk rules (benchmark is deliberately concentrated and exempt from strategy diversification). Both are closed using taker execution at the last tick when execution data permits. It saves `data/backtest.json` with returns, drawdown, funding, estimated costs, equity curves and events. The report also records `results.configured_assets`, `results.loaded_assets`, `results.candle_counts` (spot/perp/funding counts, expected leg counts and first/last close timestamps), and `results.history_window` (warmup start, replay start, end and full window candle count). An aborted load does not write a new report; a previous successful report, if any, remains unchanged. It does not claim rotation outperforms HYPE until real historical results are available.

Limitations: historical spot/perp order books, maintenance tiers, actual settlement marks, historical open interest and historical listing maps are unavailable in this implementation. The backtest uses hourly trade candle closes, trailing candle dollar-volume approximations, a base 10 bps per-leg taker slippage plus hourly participation impact capped at 60 bps total (base also used as a historical near-touch proxy in maker mode), unknown historical OI explicitly reported (bypassed by default; use --strict-oi to reject unknown values), current listing mapping, and candle highs as a stress proxy for already-open shorts. It cannot recreate exact fills, liquidation, delisted assets, or historical margin rules. Before replay, every configured asset must have an approved spot pair, nonempty funding history, and contiguous hourly spot and perp candles through the final completed hour. Any failure aborts with the asset and reason rather than silently dropping it. For each leg, a later first available candle permits a shorter listing history only after a separate request for the missing prefix finds no earlier candles; missing interior hours and truncated tails always fail (zero missing-hour tolerance). This is an availability heuristic, not independent proof of listing date: persistent upstream omissions can still look like a short listing. Held-position funding/prices must still be recoverable. An optional benchmark outside the configured universe can be omitted if unavailable; any configured asset that is also a benchmark must still load. A successfully loaded benchmark may be omitted if unable to enter. Choose --benchmark ETH or --benchmark none. In paper mode, a live snapshot can be taken shortly after the settlement hour and is not an exact historical close. Results are indicative, not executable returns.

## Testnet execution (experimental; optional)

`live.py` is a **manual testnet-only** utility, separate from the strategy loop. It does not trade mainnet, automatically follow paper signals, or automatically transfer real collateral. The tool checks market mapping, liquidity, wallet balances, existing inventory and open orders. It sets isolated 2x leverage, defaults to a spot IOC order and hedges the actual filled quantity; an optional post-only maker path is described below; it attempts to sell excess spot on known partial short fills. On close it reduces the short and sells the filled equivalent spot. Unknown outcomes, balance mismatch, or partial compensation leave a persistent `data/testnet.HALT` file and require manual reconciliation. Never blindly retry a timed-out order. Net spot delivery is polled before hedging; excess sales are rounded, and final balances are repeatedly verified with a bounded dust allowance. There is no guarantee both legs fill; residual exposure exceeding the allowance still halts for manual reconciliation.

Install optional dependencies and use ONLY a dedicated funded testnet account and a testnet-only agent key. Never paste a key into chat or commit one to Git. Set secrets locally via your shell or secret manager; pre-fund the spot USDC and perp collateral separately. For example:

```sh
python -m pip install -r requirements-testnet.txt
export HL_ACCOUNT_ADDRESS='YOUR_TESTNET_ACCOUNT_ADDRESS'
# Set HL_TESTNET_PRIVATE_KEY securely outside shell history.
python live.py status HYPE
export HL_ALLOW_TESTNET=YES
python live.py open HYPE --usd 25 --execute-testnet
python live.py close HYPE --execute-testnet
```

Orders are capped at $10–$100 target notional for opens. Testnet markets may fail the default liquidity thresholds, which intentionally blocks orders. Status is read-only. Never remove a HALT file until all real testnet orders, spot balances, and short positions have been reconciled. Do not use this utility as an unattended bot. Testnet exchange integration has not been exercised against a live endpoint in the supplied build; SDK response formats, order handling and collateral behavior must be verified before use. Actual exchange margin transfer, a private-account live risk watcher, account funding reconciliation and mainnet automation remain unimplemented. The new independent risk watcher is paper-only.

API reference: https://github.com/hyperliquid-dex/hyperliquid-python-sdk and https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api

## File map

| File | Function |
|---|---|
| scanner.py | Market discovery and liquidity screening |
| backtest.py | Historical hourly replay and benchmark |
| paper.py | One-shot or continuously running simulator |
| dashboard.py | Local read-only monitoring UI |
| live.py | Explicit testnet-only paired order utility |
| fundbot/config.py | Shared strategy/risk parameters |
| fundbot/market.py | API retries, funding cache, market mapping, book fills |
| fundbot/engine.py | Shared funding, accounting, strategy and simulated margin engine |
| fundbot/store.py | SQLite cache, state, events and equity transactions |
| fundbot/runner.py | Live public data collection, settlement recovery, event notifications |
| tests/test_engine.py, tests/test_v3.py, tests/test_aliases.py, tests/test_maker.py | Offline unit tests and regression fixtures |
| legacy/ | Original code and records, preserved for comparison only |

The old paper ledger is intentionally not imported because it credits funding on repeated runs and omits margin/spot capital. The new ledger starts at $10,000. SQLite files are created on first run and excluded from version control. Cached history stores successful query coverage and refetches a two-hour overlap. If an older historical data gap is reported, investigate the venue data or rebuild the cache from a separate database; do not edit credited settlements. Use `python -m unittest discover -s tests -v` to run offline tests.

## V3 changes and operation

- `python paper.py --loop --risk-seconds 5` runs the independent simulated risk monitor alongside hourly strategy decisions. It polls public market data, tops up simulated collateral, attempts emergency exits, and records a heartbeat. The interval is a delay between requests, not a latency guarantee. SQLite serializes state changes; stale risk snapshots are discarded. Funding due before an asynchronous exit is queued for later settlement reconciliation.
- Errors are recorded in `data/paper-errors.log` (rotating file) and stderr. Three consecutive failures and every twelfth thereafter trigger the configured webhook; failed strategy cycles retry after 15 seconds.
- `python backtest.py --days 90 --benchmark none` omits the benchmark; `--benchmark ETH` selects another asset. `--strict-oi` rejects all assets without historical OI, which currently means no entries. Default historical OI bypass is explicitly optimistic. Candle volume is estimated in USD as token volume times close.
- Testnet workflow uses a Unix process lock (macOS/Linux), sets leverage before durable HALT creation, polls net spot balance before hedging, rounds sizes down and requires repeated post-trade balance agreement. Dust tolerance is at most one common lot or $0.05, whichever is smaller. Uncertain outcomes still require manual reconciliation; the tool does not automatically retry orders.
- Dashboard uses a consistent read transaction, explicit busy timeout and bounded retry, with stale risk warnings. WAL remains enabled by the writer.
- Offline regression tests cover helpers and simulated workflows, not authenticated SDK execution or actual exchange fee behavior. No live API calls or fresh historical backtest were performed for this release.


## V4 test summary

The 21 V3 tests are preserved. Added alias tests verify all supplied pinned pairs, rejection of exact-name/wrapped impostors, wrong-token pins, highest-volume matching for unmapped assets, HYPE/PURR continuity, reuse of a pin by an unmapped asset, and balance identification by token index. Maker tests cover posting vs filling, strict range crossing and both legs, no pre-post/late candle fills, expiry and taker fee attribution, insufficient-depth cancellation, normal exits and mixed path totals, slot reservation, halt cleanup, historical bid/ask approximation, configured default, immediate risk checking after a delayed fill, persistent runner state and aliased book/candle requests. Mocked testnet tests cover resting fills, partial and zero-fill timeout cancellation, unknown order states, partial immediate responses with or without an order ID, net spot sizing and partial-short compensation. See `TEST_RESULTS.txt` for the complete unittest output. No live network integration test, actual fee-tier verification, historical P&L calculation, or mainnet execution was performed.

## Optional Telegram paper controls and hourly updates

Telegram is **paper mode only**. It never submits an exchange order, signs a
transaction, or controls `live.py`. No new dependency is required; the client
uses the existing `requests` package and Telegram Bot API long polling.

1. Create a Telegram bot through BotFather, open a private chat with the bot and
   obtain the numeric chat ID locally from the Bot API's `getUpdates` result
   (before starting the runner). Use a private chat: every sender in an
   authorized group chat would be allowed to issue commands.
2. Set **only** the following environment variables in the terminal running
   the bot. For example, in Bash or Zsh, prompt for the values rather than typing
   the secret into shell history:

   ```sh
   printf 'Telegram bot token: '
   read -r -s TELEGRAM_BOT_TOKEN
   printf '\nTelegram chat ID: '
   read -r TELEGRAM_CHAT_ID
   export TELEGRAM_BOT_TOKEN TELEGRAM_CHAT_ID
   python paper.py --loop --execution maker
   ```

   Both variables must be nonempty to enable the feature. Never commit,
   paste into chat, or log the credentials. Transport errors are reported with
   generic messages, not HTTP URLs or response bodies.
3. Send the commands below as plain text in the configured chat. Case is
   ignored. Messages from all other chats are silently ignored.

| Command | Paper action |
|---|---|
| `STATUS` | Current portfolio summary, including events since the last hourly summary |
| `HALT` | Persist an operator halt, cancel pending maker entries, block new entries; existing positions continue settling funding and receiving risk checks |
| `RESUME` | Clear only the operator halt; an engine halt remains in force |
| `EXIT HYPE` | Cancel pending maker orders for the held asset and immediately attempt a paired taker exit on the next monitor tick |
| `EXIT ALL` | Attempt the same exit for every held position |
| `HELP` | List commands (unknown commands also return help) |

An EXIT on an unheld asset is a no-op. An EXIT attempts the existing taker
execution path using available market data and depth; if the exit cannot fill,
the reply says it was blocked rather than claiming success. Risk processing
takes precedence when a maintenance breach or emergency exit occurs first.
Funding owed through the last settlement before an operator exit is preserved
using the same pending-funding mechanism as a risk exit. Both EXIT forms work
while halted. EXIT does **not** automatically set HALT: if you want to stay
flat, send HALT before EXIT ALL. The operator halt is persisted in SQLite and
remains effective across restarts, even if Telegram is subsequently disabled.

### How queuing and updates work

- A background thread only polls Telegram and enqueues commands. The existing
  risk monitor processes commands on its normal five-second polling tick
  (configurable with `--risk-seconds`, plus market API and lock latency), even
  when there are no open positions. Portfolio changes and events commit under
  the same SQLite `BEGIN IMMEDIATE` transaction used by the hourly engine.
  A stale risk snapshot or failed transaction leaves the command queued.
  Command confirmations are sent only after the state transaction commits.
- A separate delivery thread sends replies and notifications without holding
  a state lock. Every newly committed hourly strategy cycle queues one compact
  paper summary with cash, equity, both halt flags, per-asset margin ratio and
  cumulative funding, total portfolio funding, and entries, exits, margin
  top-ups and alerts since the previous hourly summary. The event cursor is
  persisted with the paper state. STATUS uses the same format without
  advancing that cursor. Long event histories are capped to the most recent
  18 matching events with an omitted count; the complete history is in SQLite.
- A maintenance breach, emergency exit, margin warning/top-up or
  insufficient-reserve asset block generates a separate immediate alert after
  commit, without waiting for the next hourly cycle. Repeated risk conditions
  can produce repeated alerts. Negative funding alerts remain in the hourly
  summary. If market data is unavailable, a queued HALT/RESUME/STATUS can
  still run and its reply warns that marks are stale; EXIT cannot invent fills.
- Continuous `--loop` mode is required for interactive commands. A configured
  one-shot `python paper.py` sends a summary for a newly committed cycle but
  does not run a polling monitor. When either environment variable is absent,
  no Telegram polling or messaging occurs.
- Telegram delivery is best effort, not a durable message broker. The queues
  and polling offset are in memory; a process crash can lose pending commands
  or replies, and unacknowledged Telegram updates may be received again after
  restart. The hourly event cursor tracks generated summaries, not confirmed
  delivery, so consult the local ledger if a notification fails. Run only one
  polling process per bot token, and confirm the resulting state before
  assuming a command has succeeded. Never use this as real-money risk control.

Offline tests use synthetic chat identities and fake transports, not real
credentials or Telegram network calls. The latest baseline contained 53 tests
(including both V4 timestamp/cache fixes). All of them and the new control
and notification regressions are included in `TEST_RESULTS.txt`.

### Per-asset reserve warnings
Isolated top-ups restore 30% margin, rather than 40%; shared top-ups restore 40%. Insufficient cash leaving a
position under 25% blocks new entries and rotations into that asset only.
Three consecutive healthy hourly checks (at least 30% isolated or 40% shared) clear its block;
5-second monitor checks do not advance recovery. A missing hour or missing
position cannot qualify: a block for a closed asset persists in this ledger.
Emergency exits and modeled maintenance failures still halt globally.

### Simulated margin modes
Paper and replay now default to `--margin-mode shared`. Use
`--margin-mode isolated` for the original isolated ratios and entry sizing.
Pre-upgrade ledgers are treated as isolated; switching a stored mode is
rejected, even if flat. Use a fresh database for shared mode.
Shared sizing reserves 20% of short fill notional as posted collateral.
The effective position equity is deployed spot cost plus posted margin,
spot P&L, short P&L, settled funding, and reserve top-ups, less paid
entry trading fees. Settled funding and top-ups already reside in posted
margin in the ledger and must not be counted twice. Equivalently, position
equity = units × current spot + current ledger margin + units × (entry
perp − current perp mark) − entry fees. Divide by current short mark
notional for the effective ratio (about 120% at entry). Account equity
remains unchanged because fees have already been debited from free cash.
The historical maker impact surcharge remains a distinct cash cost, not
a trading fee.
Old shared ledgers with open positions missing exact fee accounting require
a fresh database; flat same-mode ledgers remain compatible. Isolated legacy
accounting is unchanged.
Shared positions below the 25% warning receive reserve transfers targeting
40%, not the isolated 30% target. Emergency exit remains 15%. A shared
position whose spot price is more than 10% above or below its perp mark
emergency-exits with reason "basis blowout" and triggers the existing immediate emergency alert; this check takes priority over
the margin ladder. A shared portfolio whose equity is less than total short
mark notional times maintenance halts globally without an extra forced exit.
The existing historical perp-high maintenance stress proxy is retained.
Dashboard and Telegram use the same effective ratio helper.
This is an illustrative accounting/risk model, not an exchange cross-margin
implementation. The manual testnet utility remains isolated and unchanged.

Paper and replay now default to maker execution. Pass `--execution taker`
for immediate simulated execution. The pending-maker-order compatibility
guard remains: resume maker mode until orders are resolved, or use a fresh
database. The manual testnet CLI still defaults to taker.


### Weekly reports and heartbeat
`WEEKLY` requests a trailing seven-day UTC summary without advancing the
scheduled report cursor. The first successful hourly paper cycle in each
Monday-based UTC week sends it automatically, including on a midweek
startup. Per-asset funding includes held and closed positions and recovered
settlements; older paper ledgers reconstruct all-time funding from rounded
local event records. Costs are cumulative maker/taker totals (including
legacy taker costs). Engine-halted and per-asset blocked seconds accumulate
at hourly cycle completion; elapsed time across missed hours is attributed
to the flag observed at the next successful cycle, not reconstructed from
5-second polls. The trailing-week percentages use a full 168-hour denominator;
pre-upgrade time is unknown and not counted. Operator HALT is separate from
the engine halt statistic.

Optionally set `FUNDBOT_HEARTBEAT_URL` to a private external ping URL.
A successful newly processed paper cycle sends a best-effort GET (5-second
timeout); duplicate cycles, failures, monitor polls and replays do not ping.
Failures and private URL values are not logged. Configure the external
service separately to alert on missing pings.

### Historical participation cost
For historical fills, per-leg slippage is base historical slippage plus
0.5 times fill notional divided by that hour's spot dollar volume, capped
at 0.006 total. Missing/zero dollar volume uses base alone. Scanner depth screening retains its original isolated notional; it does not execute trades. Candle volume
is already converted to dollars by the market API. For taker fills the
rate is solved using actual modeled fill notional and embedded in the
execution price. Historical maker fills preserve posted limit prices;
incremental participation impact is charged as a separate cash surcharge,
not a fictitious worse-than-limit fill. Base slippage remains the synthetic
near-touch spread proxy. Both paths record impact within signed execution
shortfall (not an extra addition to reported total cost). Replay JSON and
console output expose `impact_cost` and a cost breakdown of fees, base
execution shortfall and impact. Paper order-book fills and the manual
testnet utility are unchanged. The participation coefficient and cap are
assumptions, not calibrated exchange execution data.


### Per-asset execution cost attribution

New fills record fees, signed base execution shortfall, historical impact
and leg fill count in `asset_costs[asset]` across maker and taker paths.
The existing by-path shortfall already includes impact; the asset ledger
subtracts impact from that shortfall before putting it in its own field.
The sum of the three asset cost components reconciles to total booked
cost (up to floating-point precision), without changing cash, equity,
sizing, trading, risk, or the existing path breakdown. Paper fills use
the real public book and never book modeled historical impact.

In backtest.json, both strategy and benchmark results include
`per_asset`, a mapping keyed by held asset, with funding, fees, shortfall
(excluding impact), impact, total_cost and net (funding minus booked cost).
The paper dashboard displays the same all-time attribution. Weekly
Telegram asset lines retain their existing funding and block statistics
and add trailing-seven-day fees, shortfall and net when that week has
fills. STATUS and hourly summaries are unchanged. Costs are timestamped
at their modeled booking time, including between-hour risk and operator
exits; expired weekly buckets are pruned, but all-time asset totals remain.

For a paper database from before this feature, earlier aggregate costs
cannot reliably be split by asset: old event logs do not contain exact
execution shortfall for each fill. Its original cost total is preserved
as explicit unattributed_legacy_cost alongside the newly attributed
costs; the dashboard and weekly report disclose it. New ledgers and
backtests reconcile directly without an unattributed balance.

## V5.9 research: repriced maker exits

The opt-in `exit_reprice` historical variant retains the existing dynamic forward-funding trigger and maker timeout. A pending forward-carry exit may reprice after an unsuccessful completed hour; the original four-hour deadline and all emergency rules are preserved. Optional `exit_maker_offset_bps` studies synthetic inside-spread quotes (real books retain their near touch). Neither quote improvement nor paired hourly candle fills are guaranteed on a real exchange. See [V5.9_EXIT_RESEARCH.md](V5.9_EXIT_RESEARCH.md) for the isolated results and limitations; run `python exit_study.py` to reproduce. The control, production scripts, V5.8 combined candidate, margin model and universe guard are unchanged.

## V5.10 — Capital-efficient carry and positive basis trading

New opt-in `variant='portfolio'` is historical only. It allocates uncommitted capital by eligible relative opportunities, tests concentration caps, preserves reserve/position limits, caps total exposure by volume, and allows confirmed economically justified partial rotations. It includes persistence, conservative positive-basis forecasts (prior median and two completed snapshots), basis-only convergence exits, early protective basis exits, V5.9 repricing, and optional mixed maker/taker simulation with an explicitly adverse hedge proxy. The full candidate, original controls, paired-maker and no-basis ablations, liquidity sensitivities and hypothetical idle yield are compared on the same frozen data. No live/paper default or order submission change. See [V5.10_PORTFOLIO_RESEARCH.md](V5.10_PORTFOLIO_RESEARCH.md), and run `python portfolio_study.py` for reproducible JSON, CSV, and offline dashboard. Basis convergence and millisecond hedge execution are not established by hourly candles.

## Dedicated paired-maker edition runner

To run the exact V5.10 75%-cap paired-maker research candidate with the fixed HYPE benchmark, use `python paired_maker.py`. It reproduces the +1.62677% result and writes a focused comparison; see [PAIRED_MAKER_README.md](PAIRED_MAKER_README.md). The preset explicitly disables hybrid execution and remains historical-only. Neither the existing paper nor testnet-only live script has been switched to this unvalidated strategy.
