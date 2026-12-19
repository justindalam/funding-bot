"""Independent, opt-in historical strategy hypotheses.

All rates are decimal hourly rates on input and APR percentage points on
output. Only completed settlements and candles may be used.
"""
from math import isfinite
from .config import HOUR
from .market import quote, historical_volume, maker_quote
from .profitability import estimate, units_for


def funding_profile(rows, t):
    rates = dict(rows)
    vals = [rates.get(t - i * HOUR) for i in range(168)]
    if any(v is None or not isfinite(v) for v in vals):
        return None
    return {
        'apr6': sum(vals[:6]) / 6 * 876000,
        'apr24': sum(vals[:24]) / 24 * 876000,
        'apr72': sum(vals[:72]) / 72 * 876000,
        'positive7': sum(v > 0 for v in vals) / 168,
    }


def persistent(profile, cfg):
    return bool(profile and profile['apr6'] > 0 and profile['apr24'] > 0
                and profile['positive7'] >= cfg.persistence_positive_share)


def taker_leg_cost(m, q, opening, cfg):
    """Conservative pair cost now, with participation already in quotes."""
    sp, pp = quote(m, q, opening, cfg)
    return q * (sp * cfg.spot_fee + pp * cfg.perp_fee
                + abs(sp - m['spot']) + abs(pp - m['perp']))


def forecast_exit(m, p, profile, cfg):
    # Both horizons must be negative. Keep the original exit rules;
    # a sufficiently costly negative forecast may exit before min hold.
    if not profile or max(profile['apr24'], profile['apr72']) >= 0:
        return False
    try:
        close_cost = taker_leg_cost(m, p['units'], False, cfg)
    except (ValueError, KeyError, IndexError):
        return False
    loss = -max(profile['apr24'], profile['apr72']) / 100 * (
        p['units'] * m['mark']) * cfg.exit_forecast_days / 365
    return loss > close_cost



def forward_maker_quote(m, units, cfg):
    """Research-only price improvement within the synthetic spread.

    None preserves near touch. When an actual book exists, retain its
    near touch; a historical offset cannot establish post-only safety.
    """
    limits = maker_quote(m, units, False, cfg)
    if cfg.exit_maker_offset_bps is None or 'books' in m:
        return limits
    offset = min(cfg.historical_slippage, cfg.exit_maker_offset_bps / 10000.)
    return m['spot'] * (1 + offset), m['perp'] * (1 - offset)

def allocated_notional(m, cfg, signals):
    """Use a base-sized forecast to scale only the size, not the signal."""
    prediction = estimate(m, cfg, signals)
    if not prediction or not prediction['eligible']:
        return 0.
    annual_net_pct = prediction['score'] * 365 / cfg.forecast_days * 100
    factor = min(1.5, max(.5, annual_net_pct / cfg.sizing_reference_apr))
    return cfg.notional * factor


def required_budget(m, units, cfg):
    return units * max(m['spot'], m['perp']) * (
        1 + cfg.initial_margin_fraction + cfg.spot_fee + cfg.perp_fee + 2 * cfg.max_slippage)


def pending_budget(s, markets, cfg):
    total = 0.
    for a, order in s.get('maker_orders', {}).items():
        if not order['opening']:
            continue
        # A pending entry is committed cash. Reserve at the larger of
        # posted limits and current mids, even if this hour has no quote.
        m = markets.get(a, {})
        price = max(*order['limits'], m.get('spot', 0), m.get('perp', 0))
        total += required_budget({'spot': price, 'perp': price}, order['units'], cfg)
    return total


def free_excess_cash(s, markets, cfg):
    return max(0., s['cash'] - cfg.capital * cfg.reserve - pending_budget(s, markets, cfg))


def liquidity_notional(m, cfg):
    # Hourly candle volume is already USD. Require both legs, and cap
    # against the current completed hour and the trailing hourly mean.
    volumes = (historical_volume(m), m.get('perp_candle', {}).get('volume', 0),
               m.get('spot_volume', 0) / 24, m.get('perp_volume', 0) / 24)
    if not all(isinstance(v, (int, float)) and isfinite(v) and v > 0 for v in volumes):
        return 0.
    return min(volumes) * cfg.liquidity_participation


def entry_quantity(s, m, markets, cfg, signals):
    # Leave room for maker limits above the mid and the conservative
    # reservation price. The live fill still runs the engine cash checks.
    price_buffer=1+max(cfg.max_slippage,cfg.historical_slippage)
    if cfg.variant == 'sizing':
        target = allocated_notional(m, cfg, signals)
        divisor = 1 + cfg.initial_margin_fraction + cfg.spot_fee + cfg.perp_fee + 2 * cfg.max_slippage
        target = min(target, cfg.capital * cfg.max_asset_share / (divisor*price_buffer),
                     free_excess_cash(s, markets, cfg) / (divisor*price_buffer))
    elif cfg.variant == 'liquidity':
        target = min(cfg.notional, liquidity_notional(m, cfg)/price_buffer)
    else:
        target = cfg.notional
    return units_for(m, target)


def size_still_liquid(m, units, cfg, execution=None):
    prices = (m['spot'], m['perp']) + (tuple(execution[:2]) if execution else ())
    return units * max(prices) <= liquidity_notional(m, cfg) + 1e-8


def rotation_edge(m, n, q, held_units, candidate, held, cfg):
    """Extra forecast funding on actual units less a buffered switch cost."""
    if any(v is None for v in (*candidate, *held)):
        return None
    gap = min(candidate) - min(held)
    if gap < cfg.gap:
        return None
    expected = (q * m['mark'] * min(candidate) - held_units * n['mark'] * min(held)) / 100 * (
        cfg.rotation_horizon_days / 365)
    try:
        cost = taker_leg_cost(m, q, True, cfg) + taker_leg_cost(n, held_units, False, cfg)
    except (ValueError, KeyError, IndexError):
        return None
    if expected <= cfg.rotation_cost_multiple * cost:
        return None
    return expected, cost


def early_basis_trigger(s, a, m, t, cfg):
    """Use an hourly mark to detect an early dislocation. No intrabar claims."""
    if m.get('spot', 0) <= 0 or m.get('mark', 0) <= 0:
        return False
    basis = abs(m['spot'] / m['mark'] - 1)
    watches = s.setdefault('basis_watch', {})
    if basis < cfg.basis_watch_threshold - 1e-12:
        watches.pop(a, None)
        return False
    old = watches.get(a, {})
    count = old.get('count', 0) + 1 if old.get('last') == t - HOUR else 1
    watches[a] = dict(count=count, last=t)
    return basis >= cfg.basis_exit_threshold - 1e-12 or count >= cfg.basis_confirm_hours
