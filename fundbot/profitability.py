"""Pre-trade estimates using only the current completed snapshot."""
import math
from .market import quote, maker_quote, historical_impact


def units_for(m, target):
    scale = 10 ** min(m.get('spot_decimals', 6), m.get('perp_decimals', 6))
    return math.floor(target / max(m['spot'], m['perp']) * scale) / scale


def estimate(m, cfg, signals, units=None, entry_path=None):
    """Return None for missing inputs. Use current liquidity for the future close."""
    if None in signals or not all(map(math.isfinite, signals)):
        return None
    q = units_for(m, cfg.notional) if units is None else units
    if q <= 0 or (m.get('historical') and not (m.get('spot_candle') or {}).get('volume', 0)>0):
        return None
    fees = friction = 0.
    path = entry_path or cfg.execution_mode
    for opening, mode in ((True, path), (False, cfg.execution_mode)):
        maker = mode == 'maker'
        try:
            sp, pp = (maker_quote if maker else quote)(m, q, opening, cfg)
        except (ValueError, KeyError, IndexError):
            return None
        if maker:
            fees += q*(sp*cfg.spot_maker_fee + pp*cfg.perp_maker_fee)
            # Do not count spread capture before the order has filled.
            friction += historical_impact(m, q, sp, pp, mode, cfg)
        else:
            fees += q*(sp*cfg.spot_fee + pp*cfg.perp_fee)
            # Historical taker quotes already contain impact.
            friction += q*(abs(sp-m['spot']) + abs(pp-m['perp']))
    notional = q*m['mark']
    capital = q*(m['spot'] + cfg.initial_margin_fraction*m['perp'])
    horizon = cfg.forecast_days/365
    financing = capital*cfg.financing_apr/100*horizon
    cost = fees + friction + financing
    apr = min(signals)
    funding = notional*apr/100*horizon
    required = 100*cfg.cost_multiple*cost/(notional*horizon)
    return dict(forecast_apr=apr, required_apr=max(cfg.exit,required),
                fees=fees, friction=friction, financing=financing, cost=cost,
                funding=funding, net=funding-cost, score=(funding-cost)/capital,
                eligible=apr>cfg.exit and apr>=required and funding>cost, path=path)
