"""Dedicated V5.10 paired-maker portfolio replay. Historical data only.

No exchange credentials, private API calls, or order submission.
Run: python paired_maker.py
"""
import argparse
import csv
import json
from dataclasses import replace, asdict
from pathlib import Path

from fundbot.config import Config
from lab import DATA, ROOT, digest, load
from study import frames, run, verify

# Exact V5.10 75% concentration candidate that returned +1.62677%.
# Preserve the historical model and research-only default.
PAIRED_MAKER = replace(
    Config(),
    dynamic_entry=True,
    variant='portfolio',
    execution_mode='maker',
    portfolio_hybrid=False,
    portfolio_basis=True,
    max_asset_share=.75,
    exit_maker_offset_bps=5.,
    idle_yield_apr=0.,
    liquidity_participation=.0025,
)


def replay():
    data = load()  # verifies frozen dataset checksums and coverage
    snapshots = frames(data, basis=True)
    strategy = run(snapshots, data[3], PAIRED_MAKER)
    benchmark = run(snapshots, data[3], Config(), benchmark=True)
    verify(benchmark, DATA/'control.json', 'benchmark')
    return dict(dataset=digest(DATA/'window.json.gz'), config=asdict(PAIRED_MAKER),
                results={'Paired maker': strategy, 'Fixed HYPE': benchmark})


def verify_archived(report, archive=ROOT/'runs'/'v510'/'portfolio-comparison.json'):
    """Fail if an included reference differs; never require a network call."""
    old=json.loads(archive.read_text())['results']['90-day']
    for name, ref in (('Paired maker','75%, paired maker only'),('Fixed HYPE','Fixed HYPE')):
        current=report['results'][name]; expected=old[ref]
        if (current['config']!=expected['config'] or current['curve']!=expected['curve'] or
                current['trades']!=expected['trades'] or current['metrics']!=expected['metrics']):
            raise ValueError(f'{name} differs from archived V5.10 reference')


def export(report,out):
    out.mkdir(parents=True,exist_ok=True)
    (out/'comparison.json').write_text(json.dumps(report,allow_nan=False,indent=2))
    fields=['return_pct','annual_pct','drawdown_pct','sharpe','funding','cost',
            'utilization_pct','entries','halted']
    with (out/'comparison.csv').open('w',newline='') as f:
        w=csv.writer(f);w.writerow(['strategy',*fields])
        for name,r in report['results'].items():
            w.writerow([name,*[r['metrics'][k] for k in fields]])
    for name,r in report['results'].items():
        m=r['metrics']
        print(f"{name:14} {m['return_pct']:+.5f}% | funding ${m['funding']:.2f} | "
              f"costs ${m['cost']:.2f} | utilization {m['utilization_pct']:.2f}%")


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--out',type=Path,default=ROOT/'runs'/'paired-maker')
    args=p.parse_args()
    report=replay()
    ref=ROOT/'runs'/'v510'/'portfolio-comparison.json'
    if ref.exists():
        verify_archived(report,ref)
        print('PASS: exact V5.10 strategy and HYPE benchmark reproduction')
    else:
        print('Archived V5.10 report missing; frozen dataset and HYPE control still verified')
    export(report,args.out)
