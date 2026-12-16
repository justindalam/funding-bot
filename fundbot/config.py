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
    def __post_init__(self):
        if self.margin_mode not in ('isolated','shared'):
            raise ValueError('margin_mode must be isolated or shared')
        if self.execution_mode not in ('taker','maker'):
            raise ValueError('execution_mode must be taker or maker')
        if not isinstance(self.maker_timeout_hours,int) or self.maker_timeout_hours<1:
            raise ValueError('maker_timeout_hours must be a positive integer')
    @property
    def allocation(self):
        return min(self.capital*(1-self.reserve)/self.slots, self.capital*self.max_asset_share)
    @property
    def initial_margin_fraction(self):
        return self.margin_buffer if self.margin_mode=='shared' else 1/self.leverage
    @property
    def notional(self):
        return self.allocation/(1+self.initial_margin_fraction+self.spot_fee+self.perp_fee+2*self.max_slippage)
