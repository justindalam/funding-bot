"""Opt-in V5.10 historical allocation and execution hypotheses.

No exchange I/O. Prices/forecasts come exclusively from completed snapshots;
hybrid prices are explicitly hourly proxies, not measured fill latency.
"""
from dataclasses import replace
from functools import lru_cache
from math import isfinite
from .config import HOUR
from .market import quote, maker_quote, maker_fill, historical_volume, historical_rate
from .profitability import units_for, estimate
from . import variants

# V5.11 cost feedback: asset -> (events, mean measured slippage per side),
# keyed by id() of the market dict for the current step. Set by engine.step.
FEEDBACK={}


@lru_cache(maxsize=64)
def perp_cfg(cfg):
    """Config whose taker-slippage floor is the perp-specific one (V5.11)."""
    s=cfg.perp_taker_slippage
    return cfg if s is None or s==cfg.historical_slippage else replace(cfg,historical_slippage=s)


def perp_hedge_price(m,q,buy,cfg,anchor=None):
    """Perp IOC hedge: taker book walk on the perp only, plus fill-to-hedge latency drift."""
    mid=m['perp'] if anchor is None else anchor
    rate=historical_rate(m,q,mid,buy,perp_cfg(cfg))+cfg.spot_first_hedge_bps/10000
    return mid*(1+rate if buy else 1-rate)


def spot_first_cost(m,q,cfg):
    """Round-trip fees and friction for the path V5.11 actually trades:
    spot post-only maker + immediate perp taker hedge, on entry and exit.
    Spread capture on the spot maker fill is not credited in the model."""
    fees=friction=0.
    for opening in (True,False):
        msp,_=maker_quote(m,q,opening,cfg)
        pp=perp_hedge_price(m,q,not opening,cfg)
        rows=leg_costs(m,q,msp,pp,'maker_spot',opening,cfg)
        fees+=sum(x[1] for x in rows)
        friction+=rows[0][3]+q*abs(pp-m['perp'])
    if cfg.cost_feedback:
        n,measured=FEEDBACK.get(id(m),(0,0.))
        if n:
            k=cfg.cost_feedback_prior_events
            model=friction/(2*q*m['spot'])
            friction=2*q*m['spot']*(n*max(0.,measured)+k*model)/(n+k)
    return fees,friction


def basis_fraction(m,cfg):
    """Half of excess premium above a prior 7d median, confirmed for two hours."""
    if not cfg.portfolio_basis or not m.get('spot') or not m.get('perp'):
        return 0.
    current=m['perp']/m['spot']-1
    prior=m.get('previous_basis')
    median=m.get('prior_basis_median')
    if prior is None or median is None or not all(map(isfinite,(current,prior,median))):
        return 0.
    if min(current,prior)<cfg.basis_entry_min or max(current,prior)>cfg.max_basis:
        return 0.
    return cfg.basis_capture_fraction*max(0.,min(current,prior)-max(0.,median))


def projection(m,cfg,signals,q,profile,entry_path=None):
    """Retain funding gate; allow positive basis to supplement positive carry."""
    if not variants.persistent(profile,cfg):
        return None
    r=estimate(m,cfg,signals,q,'taker' if entry_path=='taker' else None)
    if not r or r['forecast_apr']<=0:
        return None
    if cfg.spot_first:
        try:
            fees,friction=spot_first_cost(m,q,cfg)
        except (ValueError,KeyError,IndexError):
            return None
        cost=fees+friction+r['financing']; required=100*cfg.cost_multiple*cost/(q*m['mark']*(cfg.forecast_days/365))
        r.update(fees=fees,friction=friction,cost=cost,required_apr=max(cfg.exit,required),
                 eligible=r['forecast_apr']>cfg.exit and r['forecast_apr']>=required and r['funding']>cost)
    elif cfg.portfolio_hybrid:
        # Cost each path at today's prices without assuming spread capture.
        # For either first maker leg use the worse estimated pair cost. A
        # timeout at entry is charged as taker, not as a hybrid fill.
        fees=friction=0.
        for opening in (True,False):
            try:
                tsp,tpp=quote(m,q,opening,cfg)
                msp,mpp=maker_quote(m,q,opening,cfg)
            except (ValueError,KeyError,IndexError):
                return None
            if opening and entry_path=='taker':
                fees+=q*(tsp*cfg.spot_fee+tpp*cfg.perp_fee)
                friction+=q*(abs(tsp-m['spot'])+abs(tpp-m['perp']))
                continue
            choices=[]
            for i,(sp,pp,path) in enumerate(((msp,tpp,'maker_spot'),(tsp,mpp,'maker_perp'))):
                rows=leg_costs(m,q,sp,pp,path,opening,cfg)
                f=sum(x[1] for x in rows)
                # Ignore favorable near-touch spread capture in forecast;
                # maker impact and taker book slippage are both real costs.
                slip=sum(x[3] if x[0]=='maker' else
                         q*abs((sp,pp)[j]-m[('spot','perp')[j]]) for j,x in enumerate(rows))
                slip+=q*m[('perp','spot')[i]]*cfg.hybrid_hedge_bps/10000
                choices.append((f,slip))
            f,slip=max(choices,key=sum);fees+=f;friction+=slip
        cost=fees+friction+r['financing']; required=100*cfg.cost_multiple*cost/(q*m['mark']*(cfg.forecast_days/365))
        r.update(fees=fees,friction=friction,cost=cost,required_apr=max(cfg.exit,required),
                 eligible=r['forecast_apr']>cfg.exit and r['forecast_apr']>=required and r['funding']>cost)
    fraction=basis_fraction(m,cfg)
    basis=q*m['spot']*fraction
    carry=r['funding']
    # A basis-only trade has a shorter expected convergence window. Use
    # the same full round-trip cost, but credit only 7 days of funding.
    basis_only=not r['eligible']
    if basis_only:
        carry*=min(7.,cfg.forecast_days)/cfg.forecast_days
    capital=q*(m['spot']+cfg.initial_margin_fraction*m['perp'])
    total=carry+basis
    eligible=(r['eligible'] or basis>0) and total>=cfg.cost_multiple*r['cost'] and total>r['cost']
    return dict(r,basis=basis,basis_fraction=fraction,basis_only=basis_only,
                funding=carry,net=total-r['cost'],eligible=eligible,
                score=(total-r['cost'])/capital)


def fill_projection(r,m,q,sp,pp,cfg):
    """Recheck basis forecast against paired simulated execution prices."""
    out=dict(r)
    realized_premium=pp/sp-1
    fair=max(0.,m.get('prior_basis_median') or 0.)
    possible=q*sp*cfg.basis_capture_fraction*max(0.,realized_premium-fair)
    out['basis']=min(r['basis'],possible)
    out['basis_fraction']=out['basis']/(q*sp)
    out['net']=out['funding']+out['basis']-out['cost']
    out['eligible']=(not out['basis_only'] or out['basis']>0) and out['funding']+out['basis']>=cfg.cost_multiple*out['cost'] and out['net']>0
    return out


def capital_needed(m,q,cfg):
    # Historical taker rate is capped at 60bp. Reserve a price buffer
    # plus fee headroom, including explicit adverse hybrid hedge buffer.
    price_buffer=1+max(.006,cfg.max_slippage,cfg.historical_slippage)+cfg.hybrid_hedge_bps/10000
    return variants.required_budget(m,q,cfg)*price_buffer


def reserved(s,markets,cfg):
    return sum(capital_needed({'spot': max(*o['limits'],markets.get(a,{}).get('spot',0),
                                           markets.get(a,{}).get('perp',0)),
                                'perp': max(*o['limits'],markets.get(a,{}).get('spot',0),
                                           markets.get(a,{}).get('perp',0))},o['units'],cfg)
               for a,o in s.get('maker_orders',{}).items() if o['opening'])


def reserve_floor(s,cfg,eq):
    return max(cfg.capital,eq)*cfg.reserve


def free_cash(s,markets,cfg,eq):
    return max(0.,s['cash']-reserve_floor(s,cfg,eq)-reserved(s,markets,cfg))


def held_budget(p,m,cfg):
    # Size cap measures the larger of historical deployed capital and current
    # matched spot-plus-required-margin value, not just perp collateral.
    return max(p['units']*p['entry_spot']+p['margin']-p['funding'],
               p['units']*(m['spot']+cfg.initial_margin_fraction*m['perp']))


def capacity(m,cfg,eq,p=None):
    cap=max(0.,eq*cfg.max_asset_share-(held_budget(p,m,cfg) if p else 0.))
    liquid_q=units_for(m,variants.liquidity_notional(m,cfg)/(1+.006+cfg.hybrid_hedge_bps/10000))
    liquid_q=max(0.,liquid_q-(p['units'] if p else 0.))
    return min(cap,capital_needed(m,liquid_q,cfg))


def quantity(m,budget,cfg):
    if budget<=0:return 0.
    return units_for(m,budget/(capital_needed(m,1.,cfg)*(1+cfg.historical_slippage)/max(m['spot'],m['perp'])))


def waterfill(cash,weights,caps):
    """Weighted distribution; redistribute leftover from capped candidates."""
    allocations={a:0. for a in weights}
    active={a for a,w in weights.items() if w>0 and caps[a]>0}
    while active and cash>1e-8:
        denom=sum(weights[a] for a in active)
        capped={a for a in active if caps[a]-allocations[a]<=cash*weights[a]/denom}
        if not capped:
            for a in active:allocations[a]+=cash*weights[a]/denom
            break
        for a in sorted(capped):
            amount=caps[a]-allocations[a]; allocations[a]+=amount; cash-=amount
        active-=capped
    return allocations


def plan(s,markets,cfg,signals,profiles,candidates,eq):
    """Size against available account capital; iteratively shrink uneconomic fills."""
    caps={a:capacity(markets[a],cfg,eq,s['positions'].get(a)) for a in candidates}
    scores={}
    for a in candidates:
        m=markets[a]; probe=min(caps[a],cfg.allocation)
        while probe>=cfg.allocation_min_trade:
            q=quantity(m,probe,cfg)
            r=projection(m,cfg,signals[a],q,profiles.get(a))
            if r and r['eligible']:
                scores[a]=r['score']*profiles[a]['positive7'];break
            probe*=.5
    allocations=waterfill(free_cash(s,markets,cfg,eq),scores,caps)
    result={}
    for a in sorted(scores,key=lambda a:(-scores[a],a)):
        m=markets[a]; budget=allocations[a]
        while budget>=cfg.allocation_min_trade:
            q=quantity(m,budget,cfg)
            r=projection(m,cfg,signals[a],q,profiles.get(a))
            if r and r['eligible']:
                result[a]=(q,r);break
            budget*=.5
    return result,scores


def mixed_quote(m,q,opening,cfg):
    """Near touch for both limits; narrow only ordinary exits in backtests."""
    if not opening:return variants.forward_maker_quote(m,q,cfg)
    return maker_quote(m,q,opening,cfg)


def spot_first_fill(order,m,t,cfg):
    """V5.11: spot rests alone; a spot trade-through is hedged at once by a
    perp IOC. Entries that never fill are canceled (no taker entry). Ordinary
    exits that time out take the remainder on both legs."""
    elapsed=t-order['posted']
    if elapsed<=0:return None
    opening=order['opening']; sp,_=order['limits']; q=order['units']
    timeout=cfg.maker_timeout_hours*HOUR
    if elapsed<=timeout and t-HOUR>=order.get('observed_at',order['posted']):
        c=m.get('spot_candle',{}); v=c.get('low' if opening else 'high')
        if v is not None and v>0 and (v<sp if opening else v>sp):
            buy=not opening  # entry sells perp, exit buys it back
            # Immediate IOC: perp at the spot fill moment, assuming the
            # perp/spot ratio of the completed hour held intrahour.
            anchor=sp*m['perp']/m['spot'] if cfg.spot_first_hedge_anchor=='fill' else None
            if cfg.hybrid_worst_candle:
                pc=m.get('perp_candle',{}); mid=m['perp']
                anchor=max(mid,pc.get('high') or mid) if buy else min(mid,pc.get('low') or mid)
            return (sp,perp_hedge_price(m,q,buy,cfg,anchor),'maker_spot')
    if elapsed>=timeout:
        if opening:
            raise ValueError('entry patience expired; spot order canceled, no exposure taken')
        return (*quote(m,q,opening,cfg),'taker')
    return None


def paper_fill(order,m,t,cfg):
    """V6 forward paper: fills come only from the execution worker's events.
    Returns (spot_px, perp_vwap, 'maker_spot', info) for a finished event,
    None while the order rests or its hedge is in flight."""
    from . import hedge
    eid=order.get('exec_id')
    if eid:
        ev=(m.get('paper_exec') or {}).get(eid)
        if ev is None or ev['status'] not in hedge.TERMINAL: return None
        q=hedge.matched(ev); comp=ev.get('comp') or {}
        notional=ev['hedge_notional']+(0. if ev['opening'] else (comp.get('filled') or 0.)*(comp.get('vwap') or 0.))
        pp=notional/q if q>hedge.EPS else (m.get('perp') or ev['perp_mid_at_fill'])
        return (ev['spot_px'],pp,'maker_spot',dict(units=q,event=ev))
    if t-order['posted']>=cfg.maker_timeout_hours*HOUR:
        if order['opening']:
            raise ValueError('entry patience expired; spot order canceled, no exposure taken')
        return (*quote(m,order['units'],False,cfg),'taker')
    return None


def fill(order,m,t,cfg):
    if cfg.paper_live_execution:
        return paper_fill(order,m,t,cfg)
    if cfg.spot_first:
        return spot_first_fill(order,m,t,cfg)
    if not cfg.portfolio_hybrid:
        return maker_fill(order,m,t,cfg)
    elapsed=t-order['posted']
    if elapsed<=0:return None
    opening=order['opening']; sp,pp=order['limits']; q=order['units']
    if elapsed<=cfg.maker_timeout_hours*HOUR and t-HOUR>=order.get('observed_at',order['posted']):
        def crossed(c,px,buy):
            v=c.get('low' if buy else 'high')
            return v is not None and v>0 and (v<px if buy else v>px)
        sc,pc=m.get('spot_candle',{}),m.get('perp_candle',{})
        def hedge_px(leg,buy,c):
            mid=m[leg]
            # Candle-close proxy plus adverse latency sensitivity. Optional
            # stress at adverse high/low; exact first crossing is unknown.
            anchor=(max(mid,c.get('high') or mid) if buy else min(mid,c.get('low') or mid)) if cfg.hybrid_worst_candle else mid
            rate=historical_rate(m,q,anchor,buy,cfg)+cfg.hybrid_hedge_bps/10000
            return anchor*(1+rate if buy else 1-rate)
        choices=[]
        if crossed(sc,sp,opening): choices.append((sp,hedge_px('perp',not opening,pc),'maker_spot'))
        if crossed(pc,pp,not opening): choices.append((hedge_px('spot',opening,sc),pp,'maker_perp'))
        if choices:
            # If both traded through, choose the worse combined price+fee outcome.
            # Do not claim either leg actually filled first.
            def cost(x):
                a,b,path=x
                return sum(x[1]+x[2] for x in leg_costs(m,q,a,b,path,opening,cfg))
            return max(choices,key=cost)
    if elapsed>=cfg.maker_timeout_hours*HOUR:
        return (*quote(m,q,opening,cfg),'taker')
    return None


def leg_costs(m,q,sp,pp,path,opening,cfg):
    """(path, fee, full shortfall, impact, extra cash debit) per leg."""
    rows=[]
    for leg,px,buy,maker in (('spot',sp,opening,path=='maker_spot'),
                            ('perp',pp,not opening,path=='maker_perp')):
        mid=m[leg]; fee=q*px*getattr(cfg,leg+('_maker_fee' if maker else '_fee'))
        volume=historical_volume(m)
        if maker:
            impact=q*px*max(0.,min(.006,cfg.historical_slippage+.5*q*px/volume)-cfg.historical_slippage) if volume>0 else 0.
        else:
            # Isolate modeled participation from hedge latency/price drift.
            anchor=mid
            if cfg.hybrid_worst_candle:
                candle=m.get(leg+'_candle',{})
                anchor=max(mid,candle.get('high') or mid) if buy else min(mid,candle.get('low') or mid)
            lcfg=perp_cfg(cfg) if cfg.spot_first and leg=='perp' else cfg
            rate=historical_rate(m,q,anchor,buy,lcfg)
            impact=q*anchor*max(0.,rate-lcfg.historical_slippage) if volume>0 else 0.
        surcharge=impact if maker else 0.
        shortfall=q*((px-mid) if buy else (mid-px))+surcharge
        rows.append(('maker' if maker else 'taker',fee,shortfall,impact,surcharge))
    return rows
