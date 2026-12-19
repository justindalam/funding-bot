"""Offline V5.6 research suite. No exchange connections."""
import argparse, csv, json, statistics as stats, math
from dataclasses import replace, asdict
from pathlib import Path
from datetime import datetime, timezone
from collections import deque
from lab import load, DATA, digest, ROOT
from fundbot.config import Config, HOUR, DAY, ASSETS
from fundbot.engine import averages, new_state, step, equity
from fundbot.reporting import per_asset_results
from fundbot.variants import funding_profile

DYNAMIC=Config(dynamic_entry=True)
GRID={f'{d}d × {k:g}':replace(DYNAMIC,forecast_days=d,cost_multiple=k)
      for d in (7,14,21,30,45,60) for k in (1,1.25,1.5,2,2.5,3,4)}
FIXED={f'Fixed {n}%':Config(entry=n) for n in (6,7,8,9,10,12,15,20)}
BASE='30d × 2'

def shocked_rate(a,h,rate,start,shock):
    if shock=='Half funding': return rate*.5
    if shock=='Negative day' and start+45*DAY<h<=start+46*DAY: return -abs(rate)
    if shock=='Opening funding reversal' and start<=h<start+3*DAY: return -.0001
    if shock=='Negative week' and start+45*DAY<=h<start+52*DAY: return -.0001
    if shock=='Temporary ETH spike' and a=='ETH':
        if start+45*DAY<=h<start+47*DAY: return .0006
        if start+47*DAY<=h<start+49*DAY: return -.0001
    return rate

def frames(data,shock='',*,basis=False):
    meta,series,rates,prices,counts,warm,start,end=data
    out=[]
    for t in range(start,end+1,HOUR):
        markets={}; hist={}; signals={}
        for i,a in enumerate(ASSETS):
            sp,pp=series[a]
            rows=[(h,rates[a][h]) for h in range(t-719*HOUR,t+1,HOUR) if h in rates[a]]
            if shock in ('Half funding','Negative day','Opening funding reversal','Negative week','Temporary ETH spike'):
                rows=[(h,shocked_rate(a,h,r,start,shock)) for h,r in rows]
            signals[a]=averages(rows,t)
            hist[a]=rows[-1:] if rows and rows[-1][0]==t else []
            hours=range(t-23*HOUR,t+1,HOUR)
            if not all(h in sp and h in pp for h in hours): continue
            markets[a]=dict(meta[a],spot=sp[t]['close'],perp=pp[t]['close'],mark=pp[t]['close'],
                high=pp[t]['high'],spot_volume=sum(sp[h]['volume'] for h in hours),
                perp_volume=sum(pp[h]['volume'] for h in hours),oi=None,allow_unknown_oi=True,
                historical=True,spot_candle=sp[t],perp_candle=pp[t],funding_profile=funding_profile(rows,t))
        if basis:
            for a,m in markets.items():
                sp,pp=series[a]
                prior=[pp[h]['close']/sp[h]['close']-1 for h in range(t-168*HOUR,t,HOUR) if h in sp and h in pp and sp[h]['close']>0]
                m['prior_basis_median']=stats.median(prior) if len(prior)==168 else None
                m['previous_basis']=pp[t-HOUR]['close']/sp[t-HOUR]['close']-1 if t-HOUR in sp and t-HOUR in pp else None
        out.append((t,markets,hist,signals))
    return out

def perturb(m,t,start,shock):
    if shock.startswith('Remove '):
        return {a:v for a,v in m.items() if a!=shock[7:]}
    if shock in ('50% depth','10% depth'):
        k=.5 if shock=='50% depth' else .1
        return {a:dict(v,spot_volume=v['spot_volume']*k,perp_volume=v['perp_volume']*k,
                       spot_candle=dict(v['spot_candle'],volume=v['spot_candle']['volume']*k),
                       perp_candle=dict(v.get('perp_candle',{}),volume=v.get('perp_candle',{}).get('volume',0)*k)) for a,v in m.items()}
    cut=0.
    if shock=='Spot −15%' and t==start+45*DAY: cut=.15
    if shock=='Gradual spot dislocation':
        cut={0:.02,1:.045,2:.07,3:.15}.get((t-start-45*DAY)//HOUR,0.)
    if cut:
        return {a:dict(v,spot=v['spot']*(1-cut),spot_candle={k:x*(1-cut) if k in ('low','high','close','open') else x
                for k,x in v['spot_candle'].items()}) for a,v in m.items()}
    if shock=='Half maker opportunities':
        return {a:dict(v,spot_candle=dict(v['spot_candle'],low=None,high=None))
                if (t//HOUR+i)%2 else v for i,(a,v) in enumerate(m.items())}
    return m

def ratio(x,y):
    return x/y if y else None

def risk(values,capital):
    days=(len(values)-1)/24
    peak=capital; dd=under=length=0; spells=[]
    for v in values:
        peak=max(peak,v); dd=max(dd,1-v/peak)
        if v<peak:
            under+=1; length+=1
        elif length:
            spells.append(length); length=0
    if length: spells.append(length)
    daily=[capital]+values[24::24]
    returns=[b/a-1 for a,b in zip(daily,daily[1:]) if a>0]
    weekly=[b/a-1 for a,b in zip(daily,daily[7:]) if a>0]
    ann=(values[-1]/capital)**(365/days)-1 if values[-1]>0 and days else None
    mu=stats.mean(returns)*math.sqrt(365) if returns else 0
    return dict(return_pct=100*(values[-1]/capital-1),annual_pct=100*ann if ann is not None else None,
        drawdown_pct=100*dd,underwater_pct=100*under/len(values),mean_drawdown_hours=stats.mean(spells or [0]),
        sharpe=ratio(mu,stats.stdev(returns)) if len(returns)>1 else None,
        sortino=ratio(mu,math.sqrt(stats.mean(min(0,r)**2 for r in returns))) if returns else None,
        calmar=ratio(ann,dd) if ann is not None else None,worst_day_pct=min(returns,default=0)*100,
        worst_week_pct=min(weekly)*100 if weekly else None)

def run(fs,prices,cfg,shock='',benchmark=False):
    s=new_state(cfg); curve=[]; trades=[]; deployed=slots=posts=maker=fallback=0
    counts={}; positive={}; holds=[]; delayed={}; alerts=[]; basis_events=[]; mixed=0
    start=fs[0][0]; end=fs[-1][0]
    basis_windows={}
    for t,m,hist,sig in fs:
        if shock: m=perturb(m,t,start,shock)
        if cfg.variant=='portfolio' and shock in ('Gradual spot dislocation','Spot −15%'):
            # Refresh basis history from the perturbed path for these stress replays.
            m={a:dict(v) for a,v in m.items()}
            for a,v in m.items():
                win=basis_windows.setdefault(a,deque(maxlen=168))
                if len(win)==168:
                    v['prior_basis_median']=stats.median(win)
                    v['previous_basis']=win[-1]
                elif win:
                    v['previous_basis']=win[-1]
                win.append(v['perp']/v['spot']-1)
        before=s['positions'].copy()
        pending=set(s.get('maker_orders',{}))
        def emit(kind,a,detail):
            nonlocal posts,maker,fallback,mixed
            if kind=='order': posts+=1
            if kind=='basis_entry': basis_events.append([t,kind,a,detail])
            if kind=='alert' and not detail.startswith('Negative settled funding'):
                alerts.append([t,kind,a,detail])
            if kind in ('entry','exit'):
                maker+=int('maker fill;' in detail)
                mixed+=int('maker_spot fill;' in detail or 'maker_perp fill;' in detail)
                fallback+=int(a in pending and 'taker fill;' in detail and t!=end and not any(
                    x in detail for x in ('emergency','basis blowout','early basis protection')))
                if kind=='exit' and a in before: holds.append((t-before[a]['entered'])/HOUR)
                trades.append([t,kind,a,detail])
            if kind=='funding':
                counts[a]=counts.get(a,0)+1
                positive[a]=positive.get(a,0)+int(float(detail.split()[0])>0)
        if shock=='6h outage' and start+45*DAY<=t<start+45*DAY+6*HOUR:
            for a,rows in hist.items(): delayed.setdefault(a,[]).extend(rows)
        else:
            if delayed:
                hist={a:delayed[a]+rows for a,rows in hist.items()}; delayed={}
            step(s,cfg,t,m,hist,prices,emit,benchmark=benchmark,finish=t==end,prepared_signals=sig)
        curve.append(equity(s,m))
        if t<end:
            slots+=len(s['positions'])
            deployed+=sum(p['units']*p['entry_spot']+p['margin']-p['funding'] for p in s['positions'].values())
    hours=len(fs)-1; avg=deployed/hours; assets=per_asset_results(s)
    gross=s['funding']; cost=s['cost']; net=gross-cost
    for a,v in assets.items():
        v['positive_hours_pct']=ratio(100*positive.get(a,0),counts.get(a))
        v['contribution_pct']=ratio(100*v['net'],net)
    metrics=dict(**risk(curve,cfg.capital),capital=cfg.capital,funding=gross,cost=cost,net_carry=net,idle_yield=s.get('idle_yield',0.),
        basis_pnl=curve[-1]-cfg.capital-net-s.get('idle_yield',0.),impact=s.get('impact_cost',0),capture_pct=ratio(100*net,gross),
        cost_pct=ratio(100*cost,gross),deployed_return_pct=ratio(100*(curve[-1]-cfg.capital),avg),
        utilization_pct=100*avg/cfg.capital,slots_pct=100*slots/(hours*cfg.slots),
        entries=sum(k=='entry' for _,k,_,_ in trades),maker_pct=ratio(100*maker,posts),
        fallback_pct=ratio(100*fallback,posts),hold_hours=stats.mean(holds) if holds else None,
        break_even_hours=cost*slots/(gross*len(holds)) if gross>0 and holds else None,
        concentration_pct=ratio(100*max((abs(x['net']) for x in assets.values()),default=0),sum(abs(x['net']) for x in assets.values())),
        halted=s['halt'],open_end=len(s['positions']))
    report=dict(metrics=metrics,assets=assets,curve=curve,trades=trades,alerts=alerts,start=start,end=end,config=asdict(cfg))
    if cfg.variant=='portfolio' and not benchmark:
        metrics.update(hybrid_pairs=mixed,basis_entries=len(basis_events),
                       basis_only_entries=sum('basis-only True' in d for _,_,_,d in basis_events),
                       partial_exits=sum(k=='exit' and '; partial ' in d for _,k,_,d in trades),
                       rotations=sum(k=='exit' and d.startswith('rotate to ') for _,k,_,d in trades))
        report.update(basis_events=basis_events,execution_costs=s.get('execution_costs',{}))
    return report

def winner(rows):
    valid=[k for k,r in rows.items() if not r['metrics']['halted'] and not r['metrics']['open_end']]
    if not valid: raise ValueError('No eligible training runs')
    return max(valid,key=lambda k:(rows[k]['metrics']['return_pct'],-rows[k]['metrics']['drawdown_pct']))

def walk(fs,prices,grid):
    folds=[]
    for day in (30,45,60,75):
        train=fs[(day-30)*24:day*24+1]
        test=fs[day*24:(day+15)*24+1]
        scores={k:run(train,prices,c)['metrics'] for k,c in grid.items()}
        pick=winner({k:dict(metrics=v) for k,v in scores.items()})
        folds.append(dict(phase='Holdout' if day==75 else 'Forward',train_start=train[0][0],
            test_start=test[0][0],end=test[-1][0],pick=pick,train=scores[pick]['return_pct'],
            selected=run(test,prices,grid[pick])['metrics']['return_pct'],
            fixed=run(test,prices,Config())['metrics']['return_pct'],
            dynamic=run(test,prices,DYNAMIC)['metrics']['return_pct'],
            scores={k:v['return_pct'] for k,v in scores.items()}))
    return folds

def verify(r,path,key='strategy'):
    ref=json.loads(path.read_text())
    if r['curve']!=[x[key] for x in ref['curve']]: raise ValueError(f'Equity mismatch {path} {key}')
    for k,j in [('funding','funding'),('cost','estimated_cost')]:
        if r['metrics'][k]!=ref['results'][key][j]: raise ValueError(f'{path} {j} mismatch')

def build():
    data=load(); prices=data[3]; fs=frames(data)
    runs={}
    for name,cfg in [('Fixed 10%',Config()),(BASE,DYNAMIC),('Passive HYPE',Config())]:
        runs[name]=run(fs,prices,cfg,benchmark=name=='Passive HYPE')
        verify(runs[name],DATA/('dynamic-example/run-dynamic.json' if name==BASE else 'control.json'),
               'benchmark' if name=='Passive HYPE' else 'strategy')
    print('Controls verified',flush=True)
    for name,cfg in {**FIXED,**GRID}.items():
        if name not in runs: runs[name]=run(fs,prices,cfg)
    for r in runs.values():
        r['metrics']['excess_pp']=r['metrics']['return_pct']-runs['Passive HYPE']['metrics']['return_pct']
    print('Grid complete',flush=True)
    folds=walk(fs,prices,GRID)
    print('Folds complete',flush=True)
    stresses={}; capacity={}
    for shock in ['Double fees','Double slippage','Half funding','Negative day','50% depth','10% depth',
                  'Spot −15%','6h outage','Half maker opportunities','Remove best','Taker only']:
        altered=frames(data,shock) if shock in ('Half funding','Negative day') else fs
        for name,c in [('Fixed 10%',Config()),(BASE,DYNAMIC)]:
            label=shock
            if shock=='Remove best':
                assets=runs[name]['assets']
                label='Remove '+max(assets,key=lambda a:assets[a]['net'])
            if shock=='Double fees': c=replace(c,**{k:v*2 for k,v in asdict(c).items() if k.endswith('_fee')})
            if shock=='Double slippage': c=replace(c,historical_slippage=c.historical_slippage*2)
            if shock=='Taker only': c=replace(c,execution_mode='taker')
            stresses[name+' / '+label]=run(altered,prices,c,label)
    for n in (1000,5000,10000,25000,50000,100000,250000,500000,1000000):
        for name,c in [('Fixed 10%',Config()),(BASE,DYNAMIC)]:
            capacity[f'{name} / ${n:,}']=run(fs,prices,replace(c,capital=n))
    return dict(version='5.6',dataset=digest(DATA/'window.json.gz'),counts=data[4],runs=runs,
                folds=folds,stress=stresses,capacity=capacity,grid=list(GRID))

def export(report,out):
    out.mkdir(parents=True,exist_ok=True)
    raw=json.dumps(report,allow_nan=False,ensure_ascii=False)
    (out/'study.json').write_text(raw)
    with (out/'experiments.csv').open('w',newline='') as f:
        writer=csv.writer(f); keys=list(report['runs'][BASE]['metrics'])
        writer.writerow(['group','experiment',*keys])
        for group in ('runs','stress','capacity'):
            for name,r in report[group].items(): writer.writerow([group,name,*[r['metrics'].get(k) for k in keys]])
    html=(ROOT/'research.html').read_text().replace('/*DATA*/',raw.replace('<',r'\u003c'))
    (out/'dashboard.html').write_text(html)

if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--out',type=Path,default=ROOT/'runs'/'v56')
    args=parser.parse_args()
    export(build(),args.out)
