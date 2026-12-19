"""V5.7 independent-hypothesis study, entirely offline.

The primary comparison changes just one mechanism at a time relative to
V5.1 dynamic entry. Parameters are fixed before replay; results are
exploratory because the 90-day archive has already been examined.
"""
import argparse
import csv
import json
from dataclasses import asdict, replace
from pathlib import Path

from lab import DATA, ROOT, digest, load
from study import DYNAMIC, frames, run, verify

VARIANTS = {
    'Dynamic control': 'control',
    'Funding persistence': 'persistence',
    'Dynamic exit': 'exit',
    'Cost-aware rotation': 'rotation',
    'Dynamic position sizing': 'sizing',
    'Liquidity-adjusted sizing': 'liquidity',
    'Early basis protection': 'basis',
    'Idle cash yield': 'idle',
}

RULES = {
    'Dynamic control': 'Existing min(7d, 30d) APR, 30-day forecast, 2× modeled round-trip cost.',
    'Funding persistence': 'Require positive 6h and 24h APR and at least 75% positive settlements over the last 168 hours. Discount ranking score by the positive share and recheck pending entries.',
    'Dynamic exit': 'Additional exit before minimum hold when both 24h and 72h APR are negative and a conservative seven-day projected loss exceeds estimated pair close cost. Existing exits remain.',
    'Cost-aware rotation': 'Use conservative min(7d, 30d) forecasts on actual notional. Require at least the existing 5-point gap, 2× estimated taker switching cost, 24h confirmation and 14-day minimum hold.',
    'Dynamic position sizing': 'Scale base notional between 0.5× and 1.5× using forecast net APR on deployed capital divided by 10%; cap by remaining unreserved, uncommitted cash and asset allocation limit.',
    'Liquidity-adjusted sizing': 'Cap base notional at 0.25% of the smaller of spot/perp hourly USD candle volume and their trailing 24h hourly averages. Recheck at fill; do not cap risk exits.',
    'Early basis protection': 'Close at taker if spot/mark divergence reaches 5% or remains ≥4% for two hourly checks; pause that asset for 24h. Existing 10% emergency halt and margin guards take priority.',
    'Idle cash yield': 'Hypothetical 5% simple annualized interest credited hourly on prior uncommitted free cash above the 15% reserve. Instant availability, no extra financing hurdle or transfers in primary comparison.',
}
SHOCKS = ('Double fees', 'Half funding', 'Negative day', '10% depth',
          'Gradual spot dislocation', 'Spot −15%', 'Opening funding reversal', 'Negative week', 'Temporary ETH spike')
PRIMARY = 'Dynamic control'


def configs():
    return {name: replace(DYNAMIC, variant=variant) for name, variant in VARIANTS.items()}


def shock_config(cfg, shock):
    if shock == 'Double fees':
        return replace(cfg, **{k: v * 2 for k, v in asdict(cfg).items() if k.endswith('_fee')})
    return cfg


def annotate(group, control):
    for r in group.values():
        m = r['metrics']
        m['delta_pp'] = m['return_pct'] - control['metrics']['return_pct']
        m['same_trades_as_control'] = r['trades'] == control['trades']
        m['equity_change'] = r['curve'][-1] - m['capital']
        m['rotations'] = sum(k == 'exit' and d.startswith('rotate to ') for _, k, _, d in r['trades'])
        m['early_exits'] = sum(k == 'exit' and (d.startswith('negative forward carry forecast') or
                              d.startswith('early basis protection')) for _, k, _, d in r['trades'])


def build():
    data = load()
    fs = frames(data)
    prices = data[3]
    cfgs = configs()
    primary = {}
    for name, cfg in cfgs.items():
        primary[name] = run(fs, prices, cfg)
        print(name, round(primary[name]['metrics']['return_pct'], 5), flush=True)
    verify(primary[PRIMARY], DATA/'dynamic-example/run-dynamic.json')
    annotate(primary, primary[PRIMARY])
    # Fixed parameters in three adjacent windows with a flat start and
    # forced close. No selection or fitted parameters, no unseen data claim.
    windows = []
    for day in (0, 30, 60):
        part = fs[day*24:(day+30)*24+1]
        results = {name: run(part, prices, cfg) for name, cfg in cfgs.items()}
        annotate(results, results[PRIMARY])
        windows.append(dict(start=part[0][0], end=part[-1][0], results=results))
    print('Three chronological windows complete', flush=True)
    stress = {}
    for shock in SHOCKS:
        alt = frames(data, shock) if shock in ('Half funding', 'Negative day','Opening funding reversal','Negative week','Temporary ETH spike') else fs
        results = {name: run(alt, prices, shock_config(cfg, shock), shock) for name, cfg in cfgs.items()}
        annotate(results, results[PRIMARY])
        stress[shock] = results
        print(shock, 'complete', flush=True)
    capacity = {}
    for capital in (50000, 100000):
        results = {name: run(fs, prices, replace(cfgs[name], capital=capital))
                   for name in (PRIMARY, 'Dynamic position sizing', 'Liquidity-adjusted sizing')}
        annotate(results, results[PRIMARY])
        capacity[str(capital)] = results
    idle = {}
    for apr in (0, 3, 5, 8):
        idle[f'{apr}% APR'] = run(fs, prices, replace(cfgs['Idle cash yield'], idle_yield_apr=apr))
    # Optional follow-up: price the forgone interest into the existing
    # financing-cost gate. Excluded from the primary isolated comparison.
    idle['5% APR + opportunity cost'] = run(
        fs, prices, replace(cfgs['Idle cash yield'], idle_yield_apr=5, financing_apr=5))
    verify(idle['0% APR'], DATA/'dynamic-example/run-dynamic.json')
    annotate(idle, primary[PRIMARY])
    passive = run(fs, prices, replace(DYNAMIC, dynamic_entry=False), benchmark=True)
    verify(passive, DATA/'control.json', 'benchmark')
    annotate({'Passive HYPE':passive},primary[PRIMARY])
    return dict(version='5.7', dataset=digest(DATA/'window.json.gz'), counts=data[4],
                baseline=PRIMARY, rules=RULES, primary=primary, windows=windows,
                stress=stress, capacity=capacity, idle=idle, passive=passive)


def export(report, out):
    out.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(report, ensure_ascii=False, allow_nan=False)
    (out/'upgrades.json').write_text(raw)
    with (out/'upgrades.csv').open('w', newline='') as f:
        writer = csv.writer(f)
        fields = list(report['primary'][PRIMARY]['metrics'])
        writer.writerow(['experiment_group','scenario','strategy','start_ms','end_ms',*fields])
        groups = [('primary','90 days',report['primary'])]
        groups.extend(('window',str(i+1),v['results']) for i,v in enumerate(report['windows']))
        groups.extend((kind,key,v) for kind in ('stress','capacity') for key,v in report[kind].items())
        groups.append(('idle','APR sensitivity',report['idle']))
        groups.append(('benchmark','90 days',{'Passive HYPE':report['passive']}))
        for group, scenario, rows in groups:
            for name,r in rows.items():
                writer.writerow([group,scenario,name,r['start'],r['end'],*[r['metrics'].get(k) for k in fields]])
    template = (ROOT/'upgrades.html').read_text()
    (out/'dashboard.html').write_text(template.replace('/*DATA*/',raw.replace('<',r'\u003c')))


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out',type=Path,default=ROOT/'runs'/'v57')
    export(build(),parser.parse_args().out)
