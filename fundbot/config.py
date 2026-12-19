from dataclasses import dataclass

HOUR = 3_600_000
DAY = 24 * HOUR
ASSETS = ('HYPE','ZEC','NEAR','PURR','BTC','ETH','SOL','ENA','PUMP','XPL','FARTCOIN')

@dataclass(frozen=True)
class Config:
    capital: float = 10_000
    slots: int = 3
    leverage: float = 2
    reserve: float = .15
    entry: float = 10
    exit: float = 6
    gap: float = 5
    min_hold_hours: int = 14*24
    confirm_hours: int = 24
    rotation_horizon_days: int = 30
    spot_fee: float = .0007
    perp_fee: float = .00045
    execution_mode: str = 'maker'
    maker_timeout_hours: int = 4
    spot_maker_fee: float = .0004  # illustrative configurable rates
    perp_maker_fee: float = .00015
    historical_slippage: float = .001
    min_spot_volume: float = 100_000
    min_perp_volume: float = 1_000_000
    min_open_interest_usd: float = 500_000
    max_spread: float = .005
    max_slippage: float = .003
    maintenance: float = .05  # conservative illustrative assumption, NOT venue tiers
    margin_mode: str = 'shared'
    margin_buffer: float = .20
    margin_target: float = .40
    margin_topup_target: float = .30
    margin_warning: float = .25
    margin_emergency: float = .15
    max_basis: float = .03
    max_asset_share: float = .50  # share of total starting capital committed
    dynamic_entry: bool = False
    forecast_days: float = 30
    cost_multiple: float = 2
    financing_apr: float = 0
    # Single-feature and selected combined research variants. Production entry scripts keep control.
    variant: str = 'control'
    persistence_positive_share: float = .75
    exit_forecast_days: float = 7
    exit_maker_offset_bps: float | None = None  # historical sensitivity; None = near touch
    rotation_cost_multiple: float = 2
    sizing_reference_apr: float = 10
    liquidity_participation: float = .0025
    basis_watch_threshold: float = .04
    basis_exit_threshold: float = .05
    basis_confirm_hours: int = 2
    basis_cooldown_hours: int = 24
    idle_yield_apr: float = 5
    # V5.10 opt-in historical portfolio model only.
    portfolio_basis: bool = True
    portfolio_hybrid: bool = True
    basis_entry_min: float = .003
    basis_capture_fraction: float = .5
    hybrid_hedge_bps: float = 5.
    hybrid_worst_candle: bool = False
    allocation_min_trade: float = 100.
    # V5.11 adaptive execution (spec rev 4 + review edits), historical model only.
    # Spot rests post-only; each spot fill is hedged at once with a perp IOC
    # (taker). Entry gate is priced on that path only, never worst-of-two.
    spot_first: bool = False
    perp_taker_slippage: float | None = None  # None = historical_slippage
    spot_first_hedge_bps: float = 2.  # latency drift between spot fill and IOC hedge
    # 'fill': hedge priced at the spot fill moment (spot fill x perp/spot ratio).
    # 'close': hedge priced at the hourly close (late-hedge stress, as V5.10 hybrid).
    spot_first_hedge_anchor: str = 'fill'
    cost_feedback: bool = False  # blend measured slippage into the entry gate
    cost_feedback_prior_events: float = 3.
    cost_feedback_window: int = 10
    # V6 forward paper execution (paper only; never used by the backtest).
    # Spot maker fills come from the live trade tape; the perp IOC hedge and
    # any compensation are simulated against the live l2 book. See fundbot/hedge.py.
    paper_live_execution: bool = False
    paper_fill_rule: str = 'trade_through'  # or 'touch' (optimistic; research only)
    hedge_ioc_offsets_bps: tuple = (2., 5., 10., 20., 30.)  # past the touch, per attempt
    hedge_retry_seconds: float = 2.
    hedge_deadline_seconds: float = 60.
    compensation_cap_bps: float | None = None  # None = max_slippage (30 bp)
    max_unmatched_pct: float = .10  # of equity, residual after the first IOC attempt
    tape_poll_seconds: float = 5.
    def __post_init__(self):
        from math import isfinite
        if not all(map(isfinite,(self.forecast_days,self.cost_multiple,self.financing_apr))) or self.forecast_days<=0 or self.cost_multiple<1 or self.financing_apr<0:
            raise ValueError('Require positive forecast days, cost multiple >= 1 and nonnegative financing APR')

        if self.variant not in ('control','persistence','exit','exit_reprice','rotation','sizing','liquidity','basis','idle','combined','portfolio'):
            raise ValueError('Unknown research variant')
        if self.exit_maker_offset_bps is not None and (
                self.variant not in ('exit_reprice','portfolio') or not isfinite(self.exit_maker_offset_bps)
                or self.exit_maker_offset_bps <= 0):
            raise ValueError('Positive maker offset is only supported for repriced research exits')
        if self.variant == 'portfolio' and (
                not all(map(isfinite,(self.basis_entry_min,self.basis_capture_fraction,
                                      self.hybrid_hedge_bps,self.allocation_min_trade)))
                or not 0 < self.basis_entry_min < self.max_basis
                or not 0 < self.basis_capture_fraction <= 1 or self.hybrid_hedge_bps < 0
                or self.allocation_min_trade <= 0 or not 0 < self.max_asset_share <= 1-self.reserve+1e-12):
            raise ValueError('Invalid research portfolio parameters')
        if self.paper_live_execution and not self.spot_first:
            raise ValueError('paper_live_execution requires spot_first')
        offs=tuple(self.hedge_ioc_offsets_bps); cap=self.max_slippage*10000
        comp=cap if self.compensation_cap_bps is None else self.compensation_cap_bps
        if self.paper_fill_rule not in ('trade_through','touch') or not offs \
                or any(not (isfinite(x) and 0<=x<=cap+1e-9) for x in offs) or list(offs)!=sorted(offs) \
                or not (isfinite(comp) and 0<=comp<=1000) \
                or not (0<self.hedge_retry_seconds<=self.hedge_deadline_seconds<=600) \
                or not (0<self.max_unmatched_pct<=1 and 1<=self.tape_poll_seconds<=60):
            raise ValueError('Invalid V6 paper execution parameters')
        if self.spot_first_hedge_anchor not in ('fill','close'):
            raise ValueError('spot_first_hedge_anchor must be fill or close')
        if self.spot_first and self.variant != 'portfolio':
            raise ValueError('spot_first execution requires the portfolio variant')
        if (self.perp_taker_slippage is not None and not (isfinite(self.perp_taker_slippage) and 0 <= self.perp_taker_slippage < .006)) \
                or not (isfinite(self.spot_first_hedge_bps) and self.spot_first_hedge_bps >= 0) \
                or not (self.cost_feedback_prior_events > 0 and self.cost_feedback_window >= 1):
            raise ValueError('Invalid V5.11 execution parameters')
        if self.variant in ('exit_reprice','portfolio') and self.execution_mode != 'maker':
            raise ValueError('Repriced exits require maker execution')
        if self.variant != 'control' and not self.dynamic_entry:
            raise ValueError('Research variants require dynamic entry')
        numbers = (self.persistence_positive_share,self.exit_forecast_days,self.rotation_cost_multiple,
                   self.sizing_reference_apr,self.liquidity_participation,self.basis_watch_threshold,
                   self.basis_exit_threshold,self.idle_yield_apr)
        if not all(map(isfinite,numbers)) or not (0 < self.persistence_positive_share <= 1 and
            self.exit_forecast_days > 0 and self.rotation_cost_multiple >= 1 and self.sizing_reference_apr > 0
            and 0 < self.liquidity_participation <= 1 and 0 < self.basis_watch_threshold < self.basis_exit_threshold < .1
            and self.idle_yield_apr >= 0):
            raise ValueError('Invalid research parameters')
        if any(not isinstance(v,int) or v<1 for v in (self.basis_confirm_hours,self.basis_cooldown_hours)):
            raise ValueError('Basis timing must be positive integer hours')

        if self.margin_mode not in ('isolated','shared'):
            raise ValueError('margin_mode must be isolated or shared')
        if self.execution_mode not in ('taker','maker'):
            raise ValueError('execution_mode must be taker or maker')
        if not isinstance(self.maker_timeout_hours,int) or self.maker_timeout_hours<1:
            raise ValueError('maker_timeout_hours must be a positive integer')
    @property
    def compensation_cap(self):
        return (self.max_slippage*10000 if self.compensation_cap_bps is None else self.compensation_cap_bps)/10000
    @property
    def allocation(self):
        return min(self.capital*(1-self.reserve)/self.slots, self.capital*self.max_asset_share)
    @property
    def initial_margin_fraction(self):
        return self.margin_buffer if self.margin_mode=='shared' else 1/self.leverage
    @property
    def notional(self):
        return self.allocation/(1+self.initial_margin_fraction+self.spot_fee+self.perp_fee+2*self.max_slippage)
