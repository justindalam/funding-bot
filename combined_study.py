"""V5.8 combined candidate, entirely offline with the existing fixed HYPE control.

The promoted hypotheses are dynamic entry, early basis protection, and
hypothetical idle cash yield. No tuning or live lending is introduced.
"""
import argparse
import csv
import json
from dataclasses import replace
from pathlib import Path

from lab import ROOT, DATA, digest, load
from study import DYNAMIC, frames, run, verify
from upgrades import annotate, shock_config

FIXED = 'Fixed HYPE'
FIXED_IDLE = 'Fixed HYPE + idle yield'
CONTROL = 'Dynamic entry'
COMBINED = 'Combined candidate'
NO_YIELD = 'Combined without idle yield'


def cases(apr=5.):
    return {
        FIXED: (replace(DYNAMIC, dynamic_entry=False), True),
        FIXED_IDLE: (replace(DYNAMIC, variant='idle', idle_yield_apr=apr), True),
        CONTROL: (DYNAMIC, False),
        NO_YIELD: (replace(DYNAMIC, variant='combined', idle_yield_apr=0.), False),
        COMBINED: (replace(DYNAMIC, variant='combined', idle_yield_apr=apr), False),
    }


def compare(fs, prices, shock='', apr=5.):
    rows = {name: run(fs, prices, shock_config(cfg, shock), shock, benchmark=benchmark)
            for name, (cfg, benchmark) in cases(apr).items()}
    annotate(rows, rows[FIXED])
    return rows


def build():
    data = load()
    fs = frames(data)
    prices = data[3]
    primary = compare(fs, prices)
    verify(primary[CONTROL], DATA/'dynamic-example/run-dynamic.json')
    verify(primary[FIXED], DATA/'control.json', 'benchmark')
    # The no-interest combined run must reproduce previously isolated
    # basis protection on the original window. Exact all-hour parity.
    previous = json.loads((ROOT/'runs/v57/upgrades.json').read_text()) if (ROOT/'runs/v57/upgrades.json').exists() else None
    if previous and previous['dataset']==digest(DATA/'window.json.gz'):
        old=previous['primary']['Early basis protection']
        assert primary[NO_YIELD]['curve']==old['curve']
        assert primary[NO_YIELD]['metrics']['funding']==old['metrics']['funding']
        assert primary[NO_YIELD]['metrics']['cost']==old['metrics']['cost']
    else:
        old=run(fs, prices, replace(DYNAMIC, variant='basis'))
        assert primary[NO_YIELD]['curve']==old['curve']
    for name,r in primary.items():
        print(name, r['metrics']['return_pct'], flush=True)
    stresses={}
    for shock in ('Gradual spot dislocation','Spot −15%','Half funding','Double fees','Negative week'):
        altered=frames(data,shock) if shock in ('Half funding','Negative week') else fs
        stresses[shock]=compare(altered,prices,shock)
        print(shock,'complete',flush=True)
    sensitivity={}
    for rate in (0,3,5,8):
        if rate==5:
            pair={COMBINED:primary[COMBINED],FIXED_IDLE:primary[FIXED_IDLE]}
        elif rate==0:
            pair={COMBINED:primary[NO_YIELD],FIXED_IDLE:primary[FIXED]}
        else:
            pair={name:run(fs,prices,cfg,benchmark=benchmark)
                  for name,(cfg,benchmark) in cases(rate).items() if name in (COMBINED,FIXED_IDLE)}
        annotate(pair,primary[FIXED])
        sensitivity[str(rate)]=pair
        print('Idle APR',rate,'complete',flush=True)
    return dict(version='5.8',dataset=digest(DATA/'window.json.gz'),counts=data[4],
                primary=primary,stress=stresses,sensitivity=sensitivity,
                features=['Dynamic entry','Early basis protection','Hypothetical idle cash yield'])


def export(report,out):
    out.mkdir(parents=True,exist_ok=True)
    raw=json.dumps(report,ensure_ascii=False,allow_nan=False)
    (out/'comparison.json').write_text(raw)
    fields=list(report['primary'][FIXED]['metrics'])
    with (out/'comparison.csv').open('w',newline='') as f:
        writer=csv.writer(f)
        writer.writerow(['group','scenario','strategy','start_ms','end_ms',*fields,'delta_vs_fixed_with_same_yield_pp'])
        def write_group(group,scenario,rows):
            for name,r in rows.items():
                peer=rows.get(FIXED_IDLE)
                rate=r['config']['idle_yield_apr'] if r['config']['variant'] in ('idle','combined') else 0
                ref=peer if rate and peer else rows.get(FIXED,peer)
                writer.writerow([group,scenario,name,r['start'],r['end'],*[r['metrics'].get(k) for k in fields],
                                 r['metrics']['return_pct']-ref['metrics']['return_pct'] if ref else None])
        write_group('primary','90 days',report['primary'])
        for shock,rows in report['stress'].items():write_group('stress',shock,rows)
        for rate,rows in report['sensitivity'].items():write_group('idle sensitivity',rate,rows)
    (out/'dashboard.html').write_text((ROOT/'combined.html').read_text().replace('/*DATA*/',raw.replace('<',r'\u003c')))

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out',type=Path,default=ROOT/'runs'/'v58')
    export(build(),parser.parse_args().out)
