"""Reproducible V5.10 combined strategy experiment, historical only."""
import argparse,csv,json
from dataclasses import replace
from pathlib import Path
from lab import DATA,ROOT,digest,load
from study import DYNAMIC,frames,run,verify
from fundbot.config import Config
from upgrades import shock_config
from fundbot import portfolio, variants
from fundbot.market import liquid

MAIN=replace(DYNAMIC,variant='portfolio',max_asset_share=.75,exit_maker_offset_bps=5,idle_yield_apr=0.)
OPTIONS={
 'Fixed HYPE': (Config(),True),
 'Fixed HYPE + 5% idle APR': (replace(DYNAMIC,variant='idle',idle_yield_apr=5),True),
 'V5.1 dynamic entry': (DYNAMIC,False),
 'V5.7 original sizing': (replace(DYNAMIC,variant='sizing'),False),
 'V5.8 basis guard, no yield': (replace(DYNAMIC,variant='combined',idle_yield_apr=0),False),
 'Combined 50% cap': (replace(MAIN,max_asset_share=.50),False),
 'Combined 65% cap': (replace(MAIN,max_asset_share=.65),False),
 'Combined 75% cap': (MAIN,False),
 'Combined 85% cap': (replace(MAIN,max_asset_share=.85),False),
 '75%, no basis alpha': (replace(MAIN,portfolio_basis=False),False),
 '75%, paired maker only': (replace(MAIN,portfolio_hybrid=False),False),
 '75%, paired maker, no basis alpha': (replace(MAIN,portfolio_hybrid=False,portfolio_basis=False),False),
 '75%, 1% liquidity cap': (replace(MAIN,liquidity_participation=.01),False),
 '75%, 1% cap, no basis alpha': (replace(MAIN,liquidity_participation=.01,portfolio_basis=False),False),
 '75%, 1% cap, paired maker only': (replace(MAIN,liquidity_participation=.01,portfolio_hybrid=False),False),
 '75%, 1% cap, 5% idle APR': (replace(MAIN,liquidity_participation=.01,idle_yield_apr=5),False),
 '75%, 1% cap, 5% idle + financing hurdle': (replace(MAIN,liquidity_participation=.01,idle_yield_apr=5,financing_apr=5),False),
 '75%, adverse intrahour hedge': (replace(MAIN,liquidity_participation=.01,hybrid_worst_candle=True),False),
}
STRESS_NAMES=['Fixed HYPE','V5.1 dynamic entry','Combined 75% cap','75%, 1% liquidity cap','75%, 1% cap, no basis alpha','75%, paired maker only','75%, paired maker, no basis alpha']
SHOCKS=('Negative week','Gradual spot dislocation','Spot −15%','10% depth','Double fees')
def diagnose(fs):
    # Descriptive $1k-size screen, not a trade count.
    counts=dict(liquid_positive_basis=0,with_persistence=0,eligible_basis_only=0,eligible_with_basis=0)
    cfg=OPTIONS['75%, paired maker only'][0]
    for _,markets,_,signals in fs:
        for a,m in markets.items():
            if not liquid(m,cfg) or not portfolio.basis_fraction(m,cfg):continue
            counts['liquid_positive_basis']+=1
            prof=m['funding_profile']
            if not variants.persistent(prof,cfg):continue
            counts['with_persistence']+=1
            budget=min(1000,portfolio.capacity(m,cfg,cfg.capital))
            q=portfolio.quantity(m,budget,cfg)
            r=portfolio.projection(m,cfg,signals[a],q,prof)
            if r and r['eligible']:
                counts['eligible_with_basis']+=1
                counts['eligible_basis_only']+=int(r['basis_only'])
    return counts

def build():
    d=load();prices=d[3]; fs=frames(d,basis=True)
    results={}
    def group(name,fs,names,shock=''):
        res={}
        for n in names:
            cfg,b=OPTIONS[n]
            cfg=shock_config(cfg,shock)
            r=run(fs,prices,cfg,shock,benchmark=b)
            res[n]=r;m=r['metrics']
            print(f"{name} | {n} | {m['return_pct']:+.4f}% | deployed {m['utilization_pct']:.2f}% | funding {m['funding']:.2f} | cost {m['cost']:.2f} | basis entries {m.get('basis_entries','-')}",flush=True)
        return res
    results['90-day']=group('90-day',fs,OPTIONS)
    verify(results['90-day']['Fixed HYPE'],DATA/'control.json','benchmark')
    verify(results['90-day']['V5.1 dynamic entry'],DATA/'dynamic-example/run-dynamic.json')
    for shock in SHOCKS:
        alt=frames(d,shock,basis=True) if shock=='Negative week' else fs
        results[shock]=group(shock,alt,STRESS_NAMES,shock)
    for i in range(3):
        part=fs[i*720:(i+1)*720+1]
        label=f'30-day segment {i+1}'
        results[label]=group(label,part,STRESS_NAMES)
    return dict(version='5.10',dataset=digest(DATA/'window.json.gz'),counts=d[4],results=results,
                primary='Combined 75% cap',sensitivity='75%, 1% liquidity cap',diagnostics=diagnose(fs))
def export(report,out):
    out.mkdir(parents=True,exist_ok=True)
    raw=json.dumps(report,allow_nan=False)
    (out/'portfolio-comparison.json').write_text(raw)
    (out/'dashboard.html').write_text((ROOT/'portfolio.html').read_text().replace('/*DATA*/',raw.replace('<',r'\u003c')))
    fields=['return_pct','annual_pct','drawdown_pct','sharpe','funding','cost','net_carry','basis_pnl','idle_yield','utilization_pct','entries','hybrid_pairs','basis_entries','basis_only_entries','partial_exits','rotations','halted']
    with (out/'portfolio-comparison.csv').open('w',newline='') as f:
        w=csv.writer(f);w.writerow(['scenario','strategy',*fields])
        for scenario,group in report['results'].items():
            for name,r in group.items(): w.writerow([scenario,name,*[r['metrics'].get(k) for k in fields]])
if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--out',type=Path,default=ROOT/'runs'/'v510')
    export(build(),p.parse_args().out)
