import math
from .config import HOUR, DAY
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

def record_cost(s,asset,path,fee,shortfall,impact=0.,*,t=None):
    initialize_asset_costs(s)
    if 'execution_costs' not in s and s['cost']!=0:
        s['legacy_taker_cost']=s['cost']  # prior v3 cost has no fee/shortfall split
    cost=fee+shortfall; s['cost']+=cost
    bucket=s.setdefault('execution_costs',{}).setdefault(path,dict(fees=0.,shortfall=0.,total=0.,fills=0))
    s['impact_cost']=s.get('impact_cost',0.)+impact
    bucket['impact']=bucket.get('impact',0.)+impact
    bucket['fees']+=fee; bucket['shortfall']+=shortfall; bucket['total']+=cost; bucket['fills']+=2
    # The old path shortfall already INCLUDES impact. Attribute the base
    # shortfall and impact separately without charging or counting it twice.
    record_asset_cost(s,asset,s['last'] if t is None else t,fee,shortfall-impact,impact)

def fee_for(cfg,q,sp,pp,path):
    return q*(sp*(cfg.spot_maker_fee if path=='maker' else cfg.spot_fee)+pp*(cfg.perp_maker_fee if path=='maker' else cfg.perp_fee))

def close_position(s,cfg,markets,emit,a,reason,emergency=False,execution=None,*,t=None):
    p=s['positions'][a]; m=markets.get(a,{})
    if not m.get('spot') or not m.get('perp'):
        emit('alert',a,'Exit blocked: missing market data'); s['halt']=True; return False
    try: sp,pp,path=execution or (*quote(m,p['units'],False,cfg),'taker')
    except ValueError as e:
        emit('alert',a,f'Exit blocked: {e}'); s['halt']=True; return False
    q=p['units']; fee=fee_for(cfg,q,sp,pp,path)
    impact=historical_impact(m,q,sp,pp,path,cfg); surcharge=impact if path=='maker' else 0.
    # Cost includes execution shortfall relative to contemporaneous mids.
    cost=fee+q*(m['spot']-sp+pp-m['perp'])+surcharge
    short_equity=p['margin']+q*(p['entry_perp']-pp)
    s['cash']+=q*sp+short_equity-fee-surcharge; record_cost(s,a,path,fee,cost-fee,impact,t=t)
    del s['positions'][a]; s['confirm']={}; s.get('maker_orders',{}).pop(a,None)
    emit('exit',a,f'{reason}; {path} fill; fees {fee:.4f}; short equity {short_equity:.2f}')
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
    return s['halt'] or s.get('operator_halt',False)

def step(s,cfg,t,markets,hist,prices,emit,benchmark=False,finish=False,benchmark_asset="HYPE"):
    """One completed UTC hourly tick. prices[asset][timestamp] is a perp mark proxy.
    Mutates state; caller commits state and events atomically. No private API calls.
    """
    validate_margin_mode(s,cfg)
    if t<=s['last']: return
    if s.get('maker_orders') and cfg.execution_mode!='maker': raise ValueError('Pending maker orders: resume maker mode or use a fresh database')
    signals={a:averages(rows,t) for a,rows in hist.items()}
    s['signals']={a:list(v) for a,v in signals.items()}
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
    closed=set(); orders=s.setdefault('maker_orders',{}) if cfg.execution_mode=='maker' else s.get('maker_orders',{})
    def post(a,q,opening,reason):
        if a in orders: return False
        m=markets.get(a,{})
        try: limits=maker_quote(m,q,opening,cfg)
        except (ValueError,KeyError,IndexError) as e: emit('skip',a,f'Maker post blocked: {e}'); return False
        orders[a]=dict(units=q,opening=opening,limits=limits,posted=t,observed_at=m.get('observed_at',t),reason=reason)
        emit('order',a,f'Maker pair posted: {q} units at {limits}'); return True
    def close(a,reason,emergency=False,execution=None):
        if cfg.execution_mode=='maker' and not (emergency or finish or execution):
            if a not in orders and not post(a,s['positions'][a]['units'],False,reason):
                s['halt']=True; emit('alert',a,'Exit blocked: maker order could not be posted')
            return False
        ok=close_position(s,cfg,markets,emit,a,reason,emergency,execution,t=t)
        if ok: closed.add(a)
        return ok
    def open_pos(a,execution=None,units=None):
        if a in s.setdefault('entry_blocked',set()): return False
        m=markets[a]; target=cfg.notional if not benchmark else cfg.notional*cfg.slots
        decimals=min(m.get('spot_decimals',6),m.get('perp_decimals',6)); scale=10**decimals
        q=units if units is not None else math.floor(target/max(m['spot'],m['perp'])*scale)/scale
        if cfg.execution_mode=='maker' and execution is None:
            return post(a,q,True,'entry')
        try: sp,pp,path=execution or (*quote(m,q,True,cfg),'taker')
        except ValueError as e: emit('skip',a,str(e)); return False
        margin=q*pp*cfg.initial_margin_fraction; fee=fee_for(cfg,q,sp,pp,path)
        impact=historical_impact(m,q,sp,pp,path,cfg); surcharge=impact if path=='maker' else 0.
        required=q*sp+margin+fee+surcharge
        if cfg.execution_mode=='maker' and not benchmark and required>cfg.capital*cfg.max_asset_share+1e-8: emit('skip',a,'Per-asset capital cap exceeded at fill'); return False
        if required>s['cash']-cfg.capital*cfg.reserve+1e-8: emit('skip',a,'Insufficient unreserved capital'); return False
        s['cash']-=required; record_cost(s,a,path,fee,q*(sp-m['spot']+m['perp']-pp)+surcharge,impact,t=t)
        s['positions'][a]=dict(units=q,entry_spot=sp,entry_perp=pp,margin=margin,entered=t,last_funding=t,funding=0.,daily={},last_spot=m['spot'],last_mark=m['mark'],margin_ratio=0.)
        if cfg.margin_mode=='shared': s['positions'][a]['fees_paid']=fee
        s['positions'][a]['margin_ratio']=margin_ratio(s['positions'][a],cfg.margin_mode,m['spot'],m['mark'])
        portfolio_guard(s,cfg,markets,emit)
        emit('entry',a,f'{path} fill; {q} matched units; spot {sp:.6g}; short {pp:.6g}; margin {margin:.2f}; fee {fee:.4f}')
        return True
    check_risk(s,cfg,markets,emit,close,closed)
    recover_blocks(s,cfg,t,markets,emit)
    # Pending orders are processed after funding/risk, at candle end. Exits first.
    attempted=set()
    for a,o in sorted(list(orders.items()),key=lambda item:item[1]['opening']):
        if a not in orders: continue
        opening=o['opening']; m=markets.get(a,{})
        if finish or (opening and (entries_halted(s) or a in s['positions'] or a in s['entry_blocked'])) or (not opening and a not in s['positions']):
            orders.pop(a,None); emit('cancel',a,'Pending maker pair canceled'); continue
        if opening and not benchmark:
            a7,a30=signals.get(a,(None,None))
            if a7 is None or a30 is None or min(a7,a30)<cfg.entry or not liquid(m,cfg):
                orders.pop(a,None); attempted.add(a); emit('cancel',a,'Entry eligibility lost'); continue
        try:
            execution=maker_fill(o,m,t,cfg) if m.get('spot') and m.get('perp') else None
            if execution is None:
                if t-o['posted']<cfg.maker_timeout_hours*HOUR: continue
                raise ValueError('No executable market at timeout')
        except (ValueError,KeyError,IndexError) as e:
            orders.pop(a,None); attempted.add(a); emit('cancel',a,f'Maker timeout; fallback unavailable: {e}')
            if not opening: s['halt']=True
            continue
        orders.pop(a,None); attempted.add(a)
        if opening:
            if open_pos(a,execution,o['units']):
                # A delayed fill is booked at candle end. Check current mark immediately,
                # not the earlier candle high, which may precede the simulated entry.
                check_risk(s,cfg,{a:{**m,'high':m['mark']}},emit,close,closed,assets={a})
        else: close(a,o['reason'],execution=execution)
    for a,p in list(s['positions'].items()):
        if finish: close(a,'end of test'); continue
        if a in closed or a in attempted: continue
        if benchmark: continue
        a7,_=signals.get(a,(None,None)); age=(t-p['entered'])/HOUR
        if negative_days(p,t)>=3: close(a,'three complete negative UTC days')
        elif age>=cfg.min_hold_hours and realized_funding_7d(p,t)<0: close(a,'negative realized funding 7d')
        elif a7 is not None and a7<cfg.exit and age>=cfg.min_hold_hours: close(a,'funding below exit threshold')
    if finish or entries_halted(s):
        for a,o in list(orders.items()):
            if o['opening'] or finish: orders.pop(a,None)
        track_hour(s,t); s['last']=t; s['cycles']+=1; return
    if benchmark:
        if not s['positions'] and s['cycles']==0 and benchmark_asset in markets and liquid(markets[benchmark_asset],cfg): open_pos(benchmark_asset)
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
            b=min(held,key=lambda x:signals[x][0]); p=s['positions'][b]; gap=signals[a][0]-signals[b][0]
            if gap<cfg.gap or t-p['entered']<cfg.min_hold_hours*HOUR: continue
            m=markets[a]; n=markets.get(b,{})
            if not n.get('spot') or not n.get('perp'): continue
            try:
                q=cfg.notional/max(m['spot'],m['perp']); sp,pp=quote(m,q,True,cfg); bsp,bpp=quote(n,p['units'],False,cfg)
            except ValueError: continue
            cost=q*(sp*cfg.spot_fee+pp*cfg.perp_fee+abs(sp-m['spot'])+abs(pp-m['perp']))+p['units']*(bsp*cfg.spot_fee+bpp*cfg.perp_fee+abs(bsp-n['spot'])+abs(bpp-n['perp']))
            expected=min(cfg.notional,p['units']*n['perp'])*gap/100*cfg.rotation_horizon_days/365
            if expected<=cost: continue
            key=a+'|'+b; prev=old_confirm.get(key); first=prev['first'] if prev and prev['last']==t-HOUR else t
            new_confirm[key]={'first':first,'last':t}
            if t-first>=cfg.confirm_hours*HOUR and close(b,f'rotate to {a}; estimated benefit {expected:.2f} > cost {cost:.2f}'):
                open_pos(a); new_confirm={}; break
        s['confirm']=new_confirm
    track_hour(s,t); s['last']=t; s['cycles']+=1
