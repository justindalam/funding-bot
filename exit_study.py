"""Compare forward-carry maker exit choices on the same frozen archive."""
import argparse
import json
from dataclasses import replace
from pathlib import Path

from lab import DATA, ROOT, digest, load
from study import DYNAMIC, frames, run
from upgrades import annotate

OPTIONS = {
    'Dynamic entry control': DYNAMIC,
    'Original dynamic exit': replace(DYNAMIC, variant='exit'),
    'Near-touch repricing': replace(DYNAMIC, variant='exit_reprice'),
    '5bp repricing': replace(DYNAMIC, variant='exit_reprice', exit_maker_offset_bps=5),
    '2bp repricing': replace(DYNAMIC, variant='exit_reprice', exit_maker_offset_bps=2),
}


def build():
    d = load()
    results = {}
    for scenario in ('90-day history', 'Negative week'):
        shock = '' if scenario == '90-day history' else scenario
        fs = frames(d, shock)
        group = {}
        for name, cfg in OPTIONS.items():
            group[name] = run(fs, d[3], cfg, shock)
            m = group[name]['metrics']
            print(f'{scenario} | {name} | {m["return_pct"]:+.5f}% | '
                  f'funding {m["funding"]:.4f} | cost {m["cost"]:.4f}', flush=True)
        annotate(group, group['Dynamic entry control'])
        results[scenario] = group
    return dict(version='5.9', dataset=digest(DATA/'window.json.gz'), results=results)


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, default=ROOT/'runs'/'v59'/'exit-comparison.json')
    args=parser.parse_args()
    report=build()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, allow_nan=False))
