"""V5.11 spot-first execution study: hybrid vs paired maker vs V5.11, same frozen 90-day window."""
import sys,json
from pathlib import Path
ROOT=str(Path(__file__).resolve().parent); OUT=sys.argv[1] if len(sys.argv)>1 else 'runs/v511/results.json'; sys.path.insert(0,ROOT)
import os; os.chdir(ROOT); os.makedirs('runs/v511',exist_ok=True)
from dataclasses import replace
from lab import load
from study import frames,run
from upgrades import shock_config
import portfolio_study as ps
MAIN=ps.MAIN; V=replace(MAIN,spot_first=True)
d=load(); prices=d[3]; fs=frames(d,basis=True)
F=['return_pct','funding','cost','net_carry','utilization_pct','entries','drawdown_pct','sharpe','halted']
def row(r): m=r['metrics']; return {k:m[k] for k in F}
C={
 'Hybrid (V5.10 primary)':MAIN,
 'Paired maker (V5.10 selected)':replace(MAIN,portfolio_hybrid=False),
 'V5.11, perp slip 10bp':V,
 'V5.11, perp slip 10bp + cost feedback':replace(V,cost_feedback=True),
 'V5.11, perp slip 5bp':replace(V,perp_taker_slippage=.0005),
 'V5.11, perp slip 5bp + cost feedback':replace(V,perp_taker_slippage=.0005,cost_feedback=True),
 'V5.11, perp slip 2bp':replace(V,perp_taker_slippage=.0002),
 'V5.11, perp slip 2bp + cost feedback':replace(V,perp_taker_slippage=.0002,cost_feedback=True),
 'Stress: 10bp, 5bp hedge latency':replace(V,spot_first_hedge_bps=5),
 'Stress: 10bp, late hedge at hour close':replace(V,spot_first_hedge_anchor='close'),
 'Stress: 10bp, worst-candle hedge':replace(V,hybrid_worst_candle=True),
 'Stress: 10bp + feedback, late hedge at close':replace(V,cost_feedback=True,spot_first_hedge_anchor='close'),
}
res={'90-day':{}}
for n,c in C.items():
    res['90-day'][n]=row(run(fs,prices,c)); m=res['90-day'][n]
    print(f"{n:48s} {m['return_pct']:+.3f}%  fund {m['funding']:7.2f}  cost {m['cost']:7.2f}  util {m['utilization_pct']:5.1f}%  n {m['entries']:2d}  dd {m['drawdown_pct']:.3f}%",flush=True)
SEL=['Hybrid (V5.10 primary)','Paired maker (V5.10 selected)','V5.11, perp slip 10bp','V5.11, perp slip 10bp + cost feedback']
for shock in ps.SHOCKS:
    alt=frames(d,shock,basis=True) if shock=='Negative week' else fs
    res[shock]={n:row(run(alt,prices,shock_config(C[n],shock),shock)) for n in SEL}
for i in range(3):
    part=fs[i*720:(i+1)*720+1]; res[f'30-day segment {i+1}']={n:row(run(part,prices,C[n])) for n in SEL}
for k,g in res.items():
    if k=='90-day':continue
    print(k,' | '.join(f"{n.split(' (')[0][:24]}: {v['return_pct']:+.3f}%{' H' if v['halted'] else ''}" for n,v in g.items()),flush=True)
json.dump(res,open(OUT,'w'),indent=1)
