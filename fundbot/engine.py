import math
from .profitability import estimate, units_for
from .config import HOUR, DAY
from . import variants, portfolio
from .market import quote, liquid, maker_quote, maker_fill, historical_impact
from .reporting import record_funding, track_hour, initialize_asset_costs, record_asset_cost

def new_state(cfg):
    return dict(cash=cfg.capital,positions={},funding=0.,cost=0.,last=0,confirm={},cycles=0,halt=False,operator_halt=False,signals={},entry_blocked=set(),block_recovery={},margin_mode=cfg.margin_mode,halted_seconds=0.,blocked_seconds={},asset_funding={},funding_hours={},risk_hours={},asset_costs={},cost_buckets={})

def validate_margin_mode(s,cfg):
    mode=s.get('margin_mode','isolated')  # pre-migration ledgers were isolated
    if mode!=cfg.margin_mode:
        raise ValueError(f'Stored margin mode {mode} differs from {cfg.margin_mode}; start a fresh database')
    # Old shared ledgers did not store exact entry fees by position. Do
    # not silently substitute zero and overstate risk equity for open legs.
    if mode=='shared' and any('fees_paid' not in p for p in s.get('positions',{}).values()):
        raise ValueError('Stored shared positions lack entry fee accounting; start a fresh database')
    s['margin_mode']=mode

def effective_margin(p,mode,spot,mark):
    if mode=='shared':
        # Margin already includes credited funding and reserve transfers.
        # Spot cost + spot P&L = current spot value. Fees are paid from
        # cash at entry, so deduct them here for the specified position
        # risk ratio, but do not deduct them again in total account equity.
        return p['units']*spot+p['margin']+p['units']*(p['entry_perp']-mark)-p['fees_paid']
    return p['margin']+p['units']*(p['entry_perp']-mark)

def margin_ratio(p,mode,spot,mark):
    return effective_margin(p,mode,spot,mark)/(p['units']*mark)

def risk_topup_target(cfg):
    return cfg.margin_target if cfg.margin_mode=='shared' else cfg.margin_topup_target

def portfolio_guard(s,cfg,markets,emit):
    if cfg.margin_mode!='shared': return
    short=sum(p['units']*(markets.get(a,{}).get('mark') or p['last_mark']) for a,p in s['positions'].items())
    if short and equity(s,markets)<short*cfg.maintenance:
        if not s.get('portfolio_breach'):
            emit('alert','','Modeled portfolio liquidation: shared equity below maintenance; halt')
        s['portfolio_breach']=True; s['halt']=True

def averages(rows,t):
    # Require every expected settlement, so missing history never looks profitable.
    r={x:y for x,y in rows}; end=t//HOUR*HOUR
    def avg(n):
        vals=[r.get(end-i*HOUR) for i in range(n)]
        return None if any(v is None for v in vals) else sum(vals)/n*876000
    return avg(168),avg(720)

def equity(s,markets):
    total=s['cash']
    for a,p in s['positions'].items():
        m=markets.get(a,{})
        sp=m.get('spot') or p['last_spot']; pp=m.get('mark') or p['last_mark']
        total+=p['units']*sp+p['margin']+p['units']*(p['entry_perp']-pp)
    return total

def negative_days(p,t):
    day=t//DAY*DAY; streak=0
    for i in range(1,4):
        # UTC day uses settlement timestamps (midnight belongs to new day).
        d=str(day-i*DAY); x=p['daily'].get(d,{})
        if len(x)==24 and sum(x.values())<0: streak+=1
        else: break
    return streak


def realized_funding_7d(p,t):
    day=t//DAY*DAY
    return sum(sum(p['daily'].get(str(day-i*DAY),{}).values()) for i in range(1,8))

def record_cost(s,asset,path,fee,shortfall,impact=0.,*,t=None,fills=2):
    initialize_asset_costs(s)
    if 'execution_costs' not in s and s['cost']!=0:
        s['legacy_taker_cost']=s['cost']  # prior v3 cost has no fee/shortfall split
    cost=fee+shortfall; s['cost']+=cost
    bucket=s.setdefault('execution_costs',{}).setdefault(path,dict(fees=0.,shortfall=0.,total=0.,fills=0))
    s['impact_cost']=s.get('impact_cost',0.)+impact
    bucket['impact']=bucket.get('impact',0.)+impact
    bucket['fees']+=fee; bucket['shortfall']+=shortfall; bucket['total']+=cost; bucket['fills']+=fills
    # The old path shortfall already INCLUDES impact. Attribute the base
    # shortfall and impact separately without charging or counting it twice.
    record_asset_cost(s,asset,s['last'] if t is None else t,fee,shortfall-impact,impact,fills=fills)

def observe_cost(s,cfg,a,shortfall,notional):
    """V5.11: record measured slippage per side (excludes fixed fees)."""
    if not cfg.cost_feedback or notional<=0: return
    obs=s.setdefault('realized_slip',{}).setdefault(a,[])
    obs.append(shortfall/notional); del obs[:-cfg.cost_feedback_window]

def dust_units(m):
    px=max(m.get('spot') or 0.,m.get('perp') or 0.)
    return 1e-9 if px<=0 else 1./px  # under $1 of residual is dust

def fee_for(cfg,q,sp,pp,path):
    return q*(sp*(cfg.spot_maker_fee if path=='maker' else cfg.spot_fee)+pp*(cfg.perp_maker_fee if path=='maker' else cfg.perp_fee))

def close_position(s,cfg,markets,emit,a,reason,emergency=False,execution=None,*,t=None,units=None):
    p=s['positions'][a]; m=markets.get(a,{})
    if not m.get('spot') or not m.get('perp'):
        emit('alert',a,'Exit blocked: missing market data'); s['halt']=True; return False
    q=p['units'] if units is None or emergency else min(units,p['units'])
    try: sp,pp,path=execution or (*quote(m,q,False,cfg),'taker')
    except ValueError as e:
        emit('alert',a,f'Exit blocked: {e}'); s['halt']=True; return False
    partial=q<p['units']-1e-9
    fraction=q/p['units'] if partial else 1.
    mixed=path in ('maker_spot','maker_perp')
    if mixed:
        rows=portfolio.leg_costs(m,q,sp,pp,path,False,cfg)
        fee=sum(x[1] for x in rows); surcharge=sum(x[4] for x in rows)
    else:
        fee=fee_for(cfg,q,sp,pp,path)
        impact=historical_impact(m,q,sp,pp,path,cfg); surcharge=impact if path=='maker' else 0.
        cost=fee+q*(m['spot']-sp+pp-m['perp'])+surcharge
    short_equity=(p['margin']*fraction if partial else p['margin'])+q*(p['entry_perp']-pp)
    s['cash']+=q*sp+short_equity-fee-surcharge
    if mixed:
        for route,f,short,imp,_ in rows: record_cost(s,a,route,f,short,imp,t=t,fills=1)
        observe_cost(s,cfg,a,sum(x[2] for x in rows),q*m['spot'])
    else:
        record_cost(s,a,path,fee,cost-fee,impact,t=t)
        if not emergency: observe_cost(s,cfg,a,cost-fee,q*m['spot'])
    if partial:
        p['units']-=q
        for key in ('margin','funding','fees_paid'):
            if key in p:p[key]*=1-fraction
        p['daily']={d:{h:v*(1-fraction) for h,v in x.items()} for d,x in p['daily'].items()}
        p['margin_ratio']=margin_ratio(p,cfg.margin_mode,m['spot'],m['mark'])
    else:
        del s['positions'][a]
    s['confirm']={}; s.get('maker_orders',{}).pop(a,None)
    emit('exit',a,f'{reason}; {path} fill; fees {fee:.4f}; short equity {short_equity:.2f}'+(f'; partial {q:.8g} units' if partial else ''))
    if emergency: s['halt']=True
    return True

def check_risk(s,cfg,markets,emit,close,closed,assets=None):
    validate_margin_mode(s,cfg)
    portfolio_guard(s,cfg,markets,emit)
    blocked=s.setdefault("entry_blocked",set())
    for a,p in list(s['positions'].items()):
        if assets is not None and a not in assets: continue
        m=markets.get(a,{})
        if not all(m.get(k,0)>0 for k in ('spot','perp','mark')):
            emit('alert',a,'Missing mark/spot; risk unknown, entries halted'); s['halt']=True; continue
        p['last_spot']=m['spot']; p['last_mark']=m['mark']
        q=p['units']; mark=m['mark']; worst=max(mark,m.get('high',mark))
        # Historical high is a stress proxy; cannot reconstruct actual liquidation.
        worst_eq=effective_margin(p,cfg.margin_mode,m['spot'],worst)
        ratio=margin_ratio(p,cfg.margin_mode,m['spot'],mark)
        p['margin_ratio']=ratio
        # Compare with the perp mark, not its trade mid. Test before the
        # existing margin ladder so a broken basis gets its own exit reason.
        if cfg.margin_mode=='shared' and (m['spot']<.90*mark or m['spot']>1.10*mark):
            close(a,'basis blowout',True); continue
        if worst_eq<=q*worst*cfg.maintenance:
            # Conservative modeled failure: no claim of venue-exact liquidation.
            s['cash']+=q*m['spot']; del s['positions'][a]; s.get('maker_orders',{}).pop(a,None); s['halt']=True; closed.add(a)
            emit('alert',a,'Modeled maintenance breach: short collateral written off; spot valued at current mid; halt'); continue
        if ratio<cfg.margin_warning:
            need=max(0.,risk_topup_target(cfg)*q*mark-effective_margin(p,cfg.margin_mode,m['spot'],mark))
            top=min(max(0.,s['cash']),need); s['cash']-=top; p['margin']+=top
            ratio+=top/(q*mark); p['margin_ratio']=ratio
            emit('margin',a,f'Transferred {top:.2f} simulated reserve; ratio {ratio:.3f}')
        if ratio<cfg.margin_emergency: close(a,'emergency margin exit',True); continue
        if ratio<cfg.margin_warning:
            if a not in blocked:
                blocked.add(a); s.setdefault('block_recovery',{}).pop(a,None)
                emit('alert',a,'Margin warning: insufficient reserve; asset entry blocked')

def recover_blocks(s,cfg,t,markets,emit):
    recovery=s.setdefault('block_recovery',{})
    for a in list(s.setdefault('entry_blocked',set())):
        p=s['positions'].get(a); m=markets.get(a,{})
        if not p or not all(m.get(k,0)>0 for k in ('spot','perp','mark')) or p['margin_ratio']+1e-12<risk_topup_target(cfg):
            recovery.pop(a,None); continue
        prev=recovery.get(a,{})
        count=prev.get('count',0)+1 if prev.get('last')==t-HOUR else 1
        if count>=3:
            s['entry_blocked'].remove(a); recovery.pop(a,None)
            emit('margin',a,'Asset entry block cleared after three healthy hourly checks')
        else: recovery[a]={'count':count,'last':t}

def defer_funding(s,a,p,t):
    through=t//HOUR*HOUR
    if through>p['last_funding']:
        s.setdefault('pending_funding',[]).append(dict(asset=a,units=p['units'],last_funding=p['last_funding'],through=through))

def entries_halted(s):
    return s['halt'] or s.get('operator_halt',False) or s.get('unmatched_block',False)

def in_flight(o):
    """V6 paper: a spot fill was recorded for this order. It is no longer a
    resting order, so no cancel path may remove it before it is booked."""
    return bool(o.get('exec_id'))

def book_compensation(s,cfg,a,ev,emit,t):
    """Entry compensation: spot bought then sold back at taker. Costs only."""
    comp=ev.get('comp') or {}
    c=comp.get('filled') or 0.
    if not ev['opening'] or c<=0: return
    sp=ev['spot_px']; cp=comp['vwap']
    fee=c*sp*cfg.spot_maker_fee+c*cp*cfg.spot_fee; shortfall=c*(sp-cp)
    s['cash']-=fee+shortfall
    record_cost(s,a,'taker',fee,shortfall,0.,t=t,fills=1)
    emit('alert',a,f'Hedge residual compensated: sold {c:.8g} spot at {cp:.6g} (bought {sp:.6g}); cost {fee+shortfall:.4f}')

def step(s,cfg,t,markets,hist,prices,emit,benchmark=False,finish=False,benchmark_asset="HYPE",*,prepared_signals=None):
    """One completed UTC hourly tick. prices[asset][timestamp] is a perp mark proxy.
    Mutates state; caller commits state and events atomically. No private API calls.
    """
    validate_margin_mode(s,cfg)
    if t<=s['last']: return
    if s.get('maker_orders') and cfg.execution_mode!='maker': raise ValueError('Pending maker orders: resume maker mode or use a fresh database')
    signals=prepared_signals if prepared_signals is not None else {a:averages(rows,t) for a,rows in hist.items()}
    s['signals']={a:list(v) for a,v in signals.items()}
    # An explicitly requested idle overlay may also be compared on the
    # passive benchmark. All ordinary benchmark calls remain unchanged.
    variant=cfg.variant if not benchmark else ('idle' if cfg.variant=='idle' else 'control')
    portfolio_enabled=variant=='portfolio'
    basis_enabled=variant in ('basis','combined','portfolio')
    idle_enabled=variant in ('idle','combined','portfolio')
    # Research variants are intentionally unavailable on live/paper entry
    # scripts. Profiles contain only data known at this completed hour.
    if variant!='control' and not cfg.paper_live_execution and any(not m.get('historical') for m in markets.values()):
        raise ValueError('Research variants require historical snapshots')
    profiles={}
    if variant in ('persistence','exit','exit_reprice','portfolio'):
        profiles={a:m['funding_profile'] if 'funding_profile' in m else variants.funding_profile(hist.get(a,[]),t)
                  for a,m in markets.items()}
    if idle_enabled and s['last'] and not s['halt'] and not s.get('operator_halt'):
        # Accrue on the prior completed snapshot's uncommitted cash,
        # never on new exits or cash becoming free at the current tick.
        elapsed=t-s['last']
        if elapsed==HOUR:
            gain=s.get('idle_eligible_cash',0.)*cfg.idle_yield_apr/100/(365*24)
            s['cash']+=gain
            s['idle_yield']=s.get('idle_yield',0.)+gain
    def save_idle_snapshot():
        if idle_enabled:
            s['idle_eligible_cash']=0. if entries_halted(s) else (portfolio.free_cash(s,markets,cfg,equity(s,markets)) if portfolio_enabled else variants.free_excess_cash(s,markets,cfg))
    def entry_gate(a):
        if variant in ('persistence','portfolio') and not variants.persistent(profiles.get(a),cfg): return False
        if basis_enabled and t<s.get('basis_cooldown',{}).get(a,0): return False
        return True
    def size(a):
        if variant in ('sizing','liquidity'):
            return variants.entry_quantity(s,markets[a],markets,cfg,signals[a])
        return units_for(markets[a],cfg.notional)

    # All missing settlement/price data blocks trading rather than silently losing income.
    for a,p in s['positions'].items():
        rates=dict(hist.get(a,[])); end=t//HOUR*HOUR
        due=range(p['last_funding']//HOUR*HOUR+HOUR,end+1,HOUR)
        for h in due:
            if h not in rates or h not in prices.get(a,{}) or prices[a][h]<=0:
                raise ValueError(f'Missing settlement or historical price: {a} {h}')
            r=rates[h]; gain=r*p['units']*prices[a][h]
            p['margin']+=gain; s['funding']+=gain; p['funding']+=gain; p['last_funding']=h
            d=str(h//DAY*DAY); p['daily'].setdefault(d,{})[str(h)]=gain
            record_funding(s,a,h,gain)
            p['daily']={k:v for k,v in p['daily'].items() if int(k)>=t//DAY*DAY-10*DAY}
            emit('funding',a,f'{gain:+.6f} at {h} (price proxy)')
            if gain<0: emit('alert',a,f'Negative settled funding: {gain:.6f} at {h}')
    for p in s.get('pending_funding',[]):
        a=p['asset']
        for h in range(p['last_funding']+HOUR,min(t,p['through'])+1,HOUR):
            if h not in dict(hist.get(a,[])) or prices.get(a,{}).get(h,0)<=0: raise ValueError(f'Missing closed-position settlement: {a} {h}')
            gain=dict(hist[a])[h]*p['units']*prices[a][h]
            s['cash']+=gain; s['funding']+=gain; p['last_funding']=h
            record_funding(s,a,h,gain)
            emit('funding',a,f'{gain:+.6f} recovered after risk exit at {h}')
    s['pending_funding']=[p for p in s.get('pending_funding',[]) if p['last_funding']<p['through']]
    portfolio.FEEDBACK={id(markets[a]):(len(v),sum(v)/len(v)) for a,v in s.get('realized_slip',{}).items()
                        if v and a in markets} if cfg.cost_feedback else {}
    closed=set(); orders=s.setdefault('maker_orders',{}) if cfg.execution_mode=='maker' else s.get('maker_orders',{})
    def post(a,q,opening,reason,*,add=False,rotate_to=None):
        if a in orders: return False
        m=markets.get(a,{})
        try:
            limits=(portfolio.mixed_quote(m,q,opening,cfg) if portfolio_enabled else variants.forward_maker_quote(m,q,cfg)
                    if variant=='exit_reprice' and not opening and reason=='negative forward carry forecast'
                    else maker_quote(m,q,opening,cfg))
        except (ValueError,KeyError,IndexError) as e: emit('skip',a,f'Maker post blocked: {e}'); return False
        orders[a]=dict(units=q,opening=opening,limits=limits,posted=t,observed_at=m.get('observed_at',t),reason=reason)
        if portfolio_enabled: orders[a].update(add=add,rotate_to=rotate_to)
        if cfg.paper_live_execution:
            orders[a].update(spot_coin=m.get('spot_coin'),
                             uid=f"{a}|{t}|{'entry' if opening else 'exit'}|{m.get('observed_at',t)}")
        emit('order',a,f'Maker pair posted: {q} units at {limits}'); return True
    def close(a,reason,emergency=False,execution=None,units=None,rotate_to=None):
        if cfg.execution_mode=='maker' and not (emergency or finish or execution):
            if portfolio_enabled and a in orders and not in_flight(orders[a]) and (orders[a]['opening'] or
                    (units is None and orders[a]['units']<s['positions'][a]['units']-1e-9)):
                orders.pop(a); emit('cancel',a,'Full exit overrides pending add/trim')
            q=s['positions'][a]['units'] if units is None else units
            if a not in orders and not post(a,q,False,reason,rotate_to=rotate_to):
                s['halt']=True; emit('alert',a,'Exit blocked: maker order could not be posted')
            return False
        ok=close_position(s,cfg,markets,emit,a,reason,emergency,execution,t=t,units=units)
        if ok and a not in s['positions']: closed.add(a)
        return ok
    def open_pos(a,execution=None,units=None,add=False,force=False):
        # force: a V6 paper pair that already exists. Book it; never discard it.
        if not force and (a in s.setdefault('entry_blocked',set()) or not entry_gate(a)): return False
        if portfolio_enabled and ((a in s['positions'])!=add):
            if not force: return False
            add=a in s['positions']
        m=markets[a]; target=cfg.notional if not benchmark else cfg.notional*cfg.slots
        q=units if units is not None else (units_for(m,target) if benchmark else size(a))
        if not force and variant in ('liquidity','portfolio') and not variants.size_still_liquid(m,q+(s['positions'][a]['units'] if portfolio_enabled and add else 0.),cfg,execution):
            if execution: emit('cancel',a,'Fill exceeds liquidity participation cap')
            return False
        if cfg.dynamic_entry and not benchmark:
            projection=(portfolio.projection(m,cfg,signals[a],q,profiles.get(a),execution[2] if execution else None) if portfolio_enabled else estimate(m,cfg,signals[a],q,execution[2] if execution else None))
            if force and not projection:
                projection=dict(funding=0.,basis=0.,basis_fraction=0.,cost=0.,net=0.,basis_only=False,eligible=True)
            if not projection or (not projection['eligible'] and not force): return False
            emit('forecast',a,str(projection))
        if cfg.execution_mode=='maker' and execution is None:
            return post(a,q,True,'entry',add=add)
        try: sp,pp,path=execution or (*quote(m,q,True,cfg),'taker')
        except ValueError as e: emit('skip',a,str(e)); return False
        margin=q*pp*cfg.initial_margin_fraction
        mixed=path in ('maker_spot','maker_perp')
        if mixed:
            rows=portfolio.leg_costs(m,q,sp,pp,path,True,cfg)
            fee=sum(x[1] for x in rows); surcharge=sum(x[4] for x in rows)
        else:
            fee=fee_for(cfg,q,sp,pp,path)
            impact=historical_impact(m,q,sp,pp,path,cfg); surcharge=impact if path=='maker' else 0.
        required=q*sp+margin+fee+surcharge
        if portfolio_enabled:
            projection=portfolio.fill_projection(projection,m,q,sp,pp,cfg)
            eq=equity(s,markets)
            held=portfolio.held_budget(s['positions'][a],m,cfg) if add else 0.
            problem=('Pair no longer profitable at simulated fill' if not projection['eligible'] else
                     'Portfolio concentration or reserved-cash cap exceeded at fill' if required+held>eq*cfg.max_asset_share+1e-8 or required>portfolio.free_cash(s,markets,cfg,eq)+1e-8 else
                     'Basis-only matched entry no longer positive at simulated fill' if projection['basis_only'] and pp<=sp else None)
            if problem and not force:
                emit('cancel' if 'cap' not in problem else 'skip',a,problem); return False
            if problem: emit('alert',a,f'Booked existing paper pair despite: {problem}')
        elif (cfg.execution_mode=='maker' or variant=='sizing') and not benchmark and required>cfg.capital*cfg.max_asset_share+1e-8: emit('skip',a,'Per-asset capital cap exceeded at fill'); return False
        if required>s['cash']-cfg.capital*cfg.reserve+1e-8:
            if not force: emit('skip',a,'Insufficient unreserved capital'); return False
            emit('alert',a,'Booked existing paper pair into reserved capital')
        s['cash']-=required
        if mixed:
            for route,f,short,imp,_ in rows: record_cost(s,a,route,f,short,imp,t=t,fills=1)
            observe_cost(s,cfg,a,sum(x[2] for x in rows),q*m['spot'])
        else:
            record_cost(s,a,path,fee,q*(sp-m['spot']+m['perp']-pp)+surcharge,impact,t=t)
            observe_cost(s,cfg,a,q*(sp-m['spot']+m['perp']-pp)+surcharge,q*m['spot'])
        if portfolio_enabled and add:
            p=s['positions'][a]; old=p['units']; total=old+q
            p['entry_spot']=(old*p['entry_spot']+q*sp)/total
            p['entry_perp']=(old*p['entry_perp']+q*pp)/total
            p['units']=total;p['margin']+=margin;p['entered']=t
            if cfg.margin_mode=='shared':p['fees_paid']+=fee
            p['basis_only']=p.get('basis_only',False) and projection['basis_only']
        else:
            s['positions'][a]=dict(units=q,entry_spot=sp,entry_perp=pp,margin=margin,entered=t,last_funding=t,funding=0.,daily={},last_spot=m['spot'],last_mark=m['mark'],margin_ratio=0.)
            if cfg.margin_mode=='shared': s['positions'][a]['fees_paid']=fee
            if portfolio_enabled:
                s['positions'][a]['basis_only']=projection['basis_only']
        if portfolio_enabled:
            p=s['positions'][a]
            if p['basis_only']:
                p['basis_target']=max(0.,p['entry_perp']/p['entry_spot']-1-projection['basis_fraction'])
            if projection['basis']>0:emit('basis_entry',a,f"Expected convergence {projection['basis']:.6f}; basis-only {projection['basis_only']}; add {add}")
        s['positions'][a]['margin_ratio']=margin_ratio(s['positions'][a],cfg.margin_mode,m['spot'],m['mark'])
        portfolio_guard(s,cfg,markets,emit)
        emit('entry',a,f'{path} fill; {q} matched units; spot {sp:.6g}; short {pp:.6g}; margin {margin:.2f}; fee {fee:.4f}')
        return True
    check_risk(s,cfg,markets,emit,close,closed)
    recover_blocks(s,cfg,t,markets,emit)
    if basis_enabled:
        # Existing maintenance, emergency and 10% basis exits run first.
        # An earlier basis exit is asset-local and closes at taker.
        for a,p in list(s['positions'].items()):
            if variants.early_basis_trigger(s,a,markets.get(a,{}),t,cfg):
                if close_position(s,cfg,markets,emit,a,'early basis protection',t=t):
                    closed.add(a)
                    s['basis_watch'].pop(a,None)
                    s.setdefault('basis_cooldown',{})[a]=t+cfg.basis_cooldown_hours*HOUR
        for a in list(s.get('basis_watch',{})):
            if a not in s['positions']: s['basis_watch'].pop(a,None)
    # Pending orders are processed after funding/risk, at candle end. Exits first.
    attempted=set()
    for a,o in sorted(list(orders.items()),key=lambda item:item[1]['opening']):
        if a not in orders: continue
        opening=o['opening']; m=markets.get(a,{})
        flying=in_flight(o)
        if not flying and (finish or (opening and (entries_halted(s) or ((a in s['positions'])!=bool(o.get('add'))) or a in s['entry_blocked'])) or (not opening and a not in s['positions'])):
            orders.pop(a,None); emit('cancel',a,'Pending maker pair canceled'); continue
        if opening and not benchmark and not flying:
            a7,a30=signals.get(a,(None,None))
            allowed=liquid(m,cfg) and a7 is not None and a30 is not None and entry_gate(a)
            if allowed and variant in ('liquidity','portfolio'): allowed=variants.size_still_liquid(m,o['units']+(s['positions'][a]['units'] if portfolio_enabled and o.get('add') else 0.),cfg)
            if allowed and cfg.dynamic_entry:
                projection=(portfolio.projection(m,cfg,(a7,a30),o['units'],profiles.get(a)) if portfolio_enabled else estimate(m,cfg,(a7,a30),o['units']))
                allowed=projection and projection['eligible']
            elif allowed:
                allowed=min(a7,a30)>=cfg.entry
            if not allowed:
                orders.pop(a,None); attempted.add(a); emit('cancel',a,'Entry eligibility lost'); continue
        if portfolio_enabled and not opening and o.get('rotate_to') and not flying:
            dest=o['rotate_to']; n=markets.get(dest,{})
            sig=signals.get(dest,(None,None)); held=signals.get(a,(None,None))
            allowed=liquid(n,cfg) and dest not in s['entry_blocked'] and entry_gate(dest) and not entries_halted(s)
            if allowed:
                eq=equity(s,markets)
                budget=min(portfolio.capacity(n,cfg,eq,s['positions'].get(dest)),
                           portfolio.held_budget(s['positions'][a],m,cfg)*o['units']/s['positions'][a]['units'])
                q=portfolio.quantity(n,budget,cfg)
                projection=portfolio.projection(n,cfg,sig,q,profiles.get(dest))
                allowed=(q>0 and projection and projection['eligible']
                         and variants.rotation_edge(n,m,q,o['units'],sig,held,cfg) is not None)
            if not allowed:
                orders.pop(a,None); attempted.add(a); emit('cancel',a,'Rotation profitability lost'); continue
        try:
            execution=(portfolio.fill(o,m,t,cfg) if portfolio_enabled else maker_fill(o,m,t,cfg)) if m.get('spot') and m.get('perp') else None
            if execution is None:
                if flying: continue  # hedge in flight; booked once the event is terminal
                if t-o['posted']<cfg.maker_timeout_hours*HOUR:
                    # Experimental ordinary forward-carry exit only. Cancel/repost at
                    # the current near touch after a completed unsuccessful hour.
                    # Keep the original deadline; the replacement is eligible only
                    # on a later candle. No change to emergency exits or entries.
                    if ((portfolio_enabled or variant=='exit_reprice' and o['reason']=='negative forward carry forecast') and not opening
                            and m.get('spot') and m.get('perp')):
                        try:
                            limits=portfolio.mixed_quote(m,o['units'],False,cfg) if portfolio_enabled else variants.forward_maker_quote(m,o['units'],cfg)
                        except (ValueError,KeyError,IndexError):
                            pass  # retain original order and deadline
                        else:
                            o['limits']=limits
                            o['observed_at']=max(t,m.get('observed_at',t))
                            emit('reprice',a,f'Maker exit pair repriced: {limits}')
                    continue
                raise ValueError('No executable market at timeout')
        except (ValueError,KeyError,IndexError) as e:
            orders.pop(a,None); attempted.add(a); emit('cancel',a,f'Maker timeout; fallback unavailable: {e}')
            if not opening: s['halt']=True
            continue
        orders.pop(a,None); attempted.add(a)
        paper=None
        if len(execution)>3: paper=execution[3]; execution=execution[:3]
        if paper is not None:
            ev=paper['event']; q=paper['units']
            dust=dust_units(m)
            if opening:
                book_compensation(s,cfg,a,ev,emit,t)
                if q>dust and open_pos(a,execution,q,add=bool(o.get('add')) or a in s['positions'],force=True):
                    check_risk(s,cfg,{a:{**m,'high':m['mark']}},emit,close,closed,assets={a})
            elif q>dust and a in s['positions']:
                close_position(s,cfg,markets,emit,a,o['reason'],execution=execution,t=t,
                               units=min(q,s['positions'][a]['units']))
                if a not in s['positions']: closed.add(a)
                if o.get('rotate_to') and ev['status']=='matched': s['rotation_target']=o['rotate_to']
            if ev['status']!='matched':
                s['halt']=True
                emit('alert',a,f"HALT: {ev['side']} hedge {ev['status']} ({ev.get('halt_reason')}); manual reconciliation required")
            continue
        if opening:
            if cfg.dynamic_entry and not benchmark and execution[2]=='taker' and not portfolio_enabled:
                projection=estimate(m,cfg,signals[a],o['units'],'taker')
                if not projection or not projection['eligible']:
                    emit('cancel',a,'Taker fallback failed profitability check')
                    continue
            if open_pos(a,execution,o['units'],add=bool(o.get('add'))):
                # A delayed fill is booked at candle end. Check current mark immediately,
                # not the earlier candle high, which may precede the simulated entry.
                check_risk(s,cfg,{a:{**m,'high':m['mark']}},emit,close,closed,assets={a})
        else:
            if close(a,o['reason'],execution=execution,units=o['units'] if portfolio_enabled else None) and portfolio_enabled and o.get('rotate_to'):
                s['rotation_target']=o['rotate_to']
    for a,p in list(s['positions'].items()):
        if finish: close(a,'end of test'); continue
        if a in closed or a in attempted: continue
        if benchmark: continue
        a7,_=signals.get(a,(None,None)); age=(t-p['entered'])/HOUR
        if negative_days(p,t)>=3: close(a,'three complete negative UTC days')
        elif variant in ('exit','exit_reprice','portfolio') and variants.forecast_exit(markets.get(a,{}),p,profiles.get(a),cfg):
            close(a,'negative forward carry forecast')
        elif portfolio_enabled and p.get('basis_only') and (
            markets.get(a,{}).get('spot',0)>0 and markets[a]['perp']/markets[a]['spot']-1<=p.get('basis_target',0)
            or age>=7*24): close(a,'basis convergence or seven-day review')
        elif age>=cfg.min_hold_hours and realized_funding_7d(p,t)<0: close(a,'negative realized funding 7d')
        elif a7 is not None and a7<cfg.exit and age>=cfg.min_hold_hours: close(a,'funding below exit threshold')
    if finish or entries_halted(s):
        for a,o in list(orders.items()):
            if (o['opening'] or finish) and not in_flight(o): orders.pop(a,None)
        save_idle_snapshot(); track_hour(s,t); s['last']=t; s['cycles']+=1; return
    if benchmark:
        if not s['positions'] and s['cycles']==0 and benchmark_asset in markets and liquid(markets[benchmark_asset],cfg): open_pos(benchmark_asset)
    elif portfolio_enabled:
        eq=equity(s,markets)
        candidates=[a for a,pair in signals.items() if a not in closed and a not in attempted
                    and a not in s['entry_blocked'] and a not in orders and liquid(markets.get(a,{}),cfg)
                    and entry_gate(a) and (a not in s['positions'] or t-s['positions'][a]['entered']>=24*HOUR)]
        remaining=cfg.slots-len(s['positions'])-sum(o['opening'] and not o.get('add') for o in orders.values())
        # Prefer new opportunities for diversification; then use cash for an existing
        # profitable position if there are no affordable new orders.
        new=[a for a in candidates if a not in s['positions']]
        _,rank=portfolio.plan(s,markets,cfg,signals,profiles,new,eq)
        selected=sorted(rank,key=lambda a:(-rank[a],a))[:max(0,remaining)]
        dest=s.pop('rotation_target',None)
        plans={}
        if dest in candidates and (dest in s['positions'] or remaining>0):
            plans,_=portfolio.plan(s,markets,cfg,signals,profiles,[dest],eq)
        if not plans: plans,_=portfolio.plan(s,markets,cfg,signals,profiles,selected,eq)
        if not plans:
            plans,_=portfolio.plan(s,markets,cfg,signals,profiles,[a for a in candidates if a in s['positions']],eq)
            plans={a:v for a,v in plans.items() if portfolio.capital_needed(markets[a],v[0],cfg)>=max(cfg.allocation_min_trade,.05*eq)}
        for a,(q,r) in plans.items():
            if entries_halted(s):break
            open_pos(a,units=q,add=a in s['positions'])
        old_confirm=s['confirm']; new_confirm={}
        # Reallocate only after available cash has been deployed, no pending orders,
        # and a material incremental gain outweighs conservative two-leg switch costs.
        if not orders and not plans and portfolio.free_cash(s,markets,cfg,eq)<max(cfg.allocation_min_trade,.05*eq):
            choices=candidates
            for a in choices:
                m=markets[a]
                cap=min(portfolio.capacity(m,cfg,eq,s['positions'].get(a)),cfg.allocation)
                q=portfolio.quantity(m,cap,cfg)
                r=portfolio.projection(m,cfg,signals[a],q,profiles.get(a))
                if not r or not r['eligible'] or cap<cfg.allocation_min_trade:continue
                held=[b for b,p in s['positions'].items() if b!=a and t-p['entered']>=cfg.min_hold_hours*HOUR and b not in orders and None not in signals.get(b,(None,None)) and liquid(markets.get(b,{}),cfg)]
                for b in sorted(held,key=lambda b:min(signals[b])):
                    p=s['positions'][b]; n=markets[b]
                    # If all slots are occupied, freeing a slot takes a full exit.
                    full=a not in s['positions'] and remaining<=0
                    available=portfolio.held_budget(p,n,cfg)
                    shift=min(cap,available)
                    trim=p['units'] if full or shift>=available-cfg.allocation_min_trade else portfolio.quantity(n,shift,cfg)
                    if trim<=0:continue
                    q=portfolio.quantity(m,min(cap,portfolio.held_budget(p,n,cfg)*trim/p['units']),cfg)
                    if q<=0:continue
                    edge=variants.rotation_edge(m,n,q,trim,signals[a],signals[b],cfg)
                    if edge is None:continue
                    # Require the candidate to pass the actual size profitability gate.
                    rp=portfolio.projection(m,cfg,signals[a],q,profiles.get(a))
                    if not rp or not rp['eligible']:continue
                    expected,cost=edge
                    key=a+'|'+b; prev=old_confirm.get(key)
                    first=prev['first'] if prev and prev['last']==t-HOUR else t
                    new_confirm[key]={'first':first,'last':t}
                    if t-first>=cfg.confirm_hours*HOUR:
                        close(b,f'rotate to {a}; incremental benefit {expected:.2f} > cost {cfg.rotation_cost_multiple*cost:.2f}',units=trim,rotate_to=a)
                        break
                if orders:break
        s['confirm']=new_confirm
    else:
        if cfg.dynamic_entry:
            scores={}
            for a,pair in signals.items():
                if a in closed or a in s['entry_blocked'] or a in s['positions'] or a in orders or a in attempted or not liquid(markets.get(a,{}),cfg) or not entry_gate(a):
                    continue
                q=size(a) if variant in ('sizing','liquidity') else None
                # For sizing with a full portfolio, rank at base size; the
                # sizing model reevaluates affordability after a close.
                if variant=='sizing' and len(s['positions'])>=cfg.slots: q=None
                projection=estimate(markets[a],cfg,pair,q)
                if projection and projection['eligible']:
                    scores[a]=projection['score']*(profiles[a]['positive7'] if variant=='persistence' else 1.)
            eligible=sorted(scores,key=scores.get,reverse=True)
        else:
            eligible=[a for a,(a7,a30) in signals.items() if a7 is not None and a30 is not None and min(a7,a30)>=cfg.entry and a in markets and liquid(markets[a],cfg) and a not in closed and a not in s['entry_blocked']]
            eligible.sort(key=lambda a:(signals[a][0],signals[a][1]),reverse=True)
        old_confirm=s['confirm']; new_confirm={}
        for a in eligible:
            if entries_halted(s): break
            if a in s['positions'] or a in orders or a in attempted: continue
            if len(s['positions'])+sum(o['opening'] for o in orders.values())<cfg.slots: open_pos(a); continue
            held=[b for b in s['positions'] if b not in orders and signals.get(b,(None,None))[0] is not None]
            if not held or orders: continue
            if variant=='rotation':
                held=[b for b in held if None not in signals[b] and markets.get(b,{}).get('mark',0)>0
                      and t-s['positions'][b]['entered']>=cfg.min_hold_hours*HOUR]
                if not held: continue
                b=min(held,key=lambda x:s['positions'][x]['units']*markets[x]['mark']*min(signals[x]))
                gap=min(signals[a])-min(signals[b])
            else:
                b=min(held,key=lambda x:signals[x][0]); gap=signals[a][0]-signals[b][0]
            p=s['positions'][b]
            if gap<cfg.gap or t-p['entered']<cfg.min_hold_hours*HOUR: continue
            m=markets[a]; n=markets.get(b,{})
            if not n.get('spot') or not n.get('perp'): continue
            if variant=='rotation':
                edge=variants.rotation_edge(m,n,units_for(m,cfg.notional),p['units'],signals[a],signals[b],cfg)
                if edge is None: continue
                expected,cost=edge
                hurdle=cfg.rotation_cost_multiple*cost
            else:
                try:
                    q=cfg.notional/max(m['spot'],m['perp']); sp,pp=quote(m,q,True,cfg); bsp,bpp=quote(n,p['units'],False,cfg)
                except ValueError: continue
                cost=q*(sp*cfg.spot_fee+pp*cfg.perp_fee+abs(sp-m['spot'])+abs(pp-m['perp']))+p['units']*(bsp*cfg.spot_fee+bpp*cfg.perp_fee+abs(bsp-n['spot'])+abs(bpp-n['perp']))
                expected=min(cfg.notional,p['units']*n['perp'])*gap/100*cfg.rotation_horizon_days/365
                if expected<=cost: continue
                hurdle=cost
            key=a+'|'+b; prev=old_confirm.get(key); first=prev['first'] if prev and prev['last']==t-HOUR else t
            new_confirm[key]={'first':first,'last':t}
            if t-first>=cfg.confirm_hours*HOUR and close(b,f'rotate to {a}; estimated benefit {expected:.2f} > cost {hurdle:.2f}'):
                open_pos(a); new_confirm={}; break
        s['confirm']=new_confirm
    save_idle_snapshot(); track_hour(s,t); s['last']=t; s['cycles']+=1
