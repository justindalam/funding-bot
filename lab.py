"""V5.1 offline research. Run from any directory with Python 3.11+."""
import argparse, csv, gzip, hashlib, json, math
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path
from backtest import replay, validate_candles
from fundbot.config import ASSETS, Config, HOUR, DAY

ROOT=Path(__file__).resolve().parent
DATA=ROOT/'research'

def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()

def load():
    hashes=json.loads((DATA/'checksums.json').read_text())
    for name in ('window.json.gz','control.json'):
        if digest(DATA/name)!=hashes[name]:
            raise ValueError(f'Checksum mismatch for {name}')
    with gzip.open(DATA/'window.json.gz','rt') as f:
        raw=json.load(f)
    window=raw['window']
    warm,start,end=[window[k] for k in ('warm_start_ms','replay_start_ms','end_ms')]
    if start-warm!=30*DAY or end-start!=90*DAY:
        raise ValueError('Unexpected research window')
    series={}; funding={}; prices={}
    for a in ASSETS:
        if not raw['metadata'].get(a,{}).get('spot_coin'):
            raise ValueError(f'Missing spot pair for {a}')
        legs=[]
        for key,leg in zip(('spot','perp'),raw['series'][a],strict=True):
            rows,_=validate_candles(a,key,{int(t):r for t,r in leg.items()},warm,end)
            if len(rows)!=raw['counts'][a][key]:
                raise ValueError(f'Coverage mismatch for {a} {key}')
            legs.append(rows)
        series[a]=tuple(legs)
        prices[a]={t:r['close'] for t,r in legs[1].items()}
        funding[a]={int(t):v for t,v in raw['funding'][a].items()}
        if set(funding[a])!=set(range(warm+HOUR,end+1,HOUR)):
            raise ValueError(f'Incomplete funding for {a}')
    return raw['metadata'],series,funding,prices,raw['counts'],warm,start,end

def metrics(report,cfg):
    r=report['results']['strategy']
    events=[e for e in report['events'] if e['portfolio']==0]
    hours=len(report['curve'])-1
    held=sum(e['kind']=='funding' for e in events)
    net=r['funding']-r['estimated_cost']
    return dict(entry_apr=cfg.entry,return_pct=r['return_pct'],drawdown_pct=r['max_drawdown_pct'],
                funding=r['funding'],cost=r['estimated_cost'],net_funding=net,
                slot_use_pct=100*held/(hours*cfg.slots),entries=sum(e['kind']=='entry' for e in events),
                benchmark_pct=report['results']['benchmark']['return_pct'])

def run(entries, dynamic=False, days=30, multiple=2, financing=0):
    cfg=Config()
    if any(not math.isfinite(v) or v<=cfg.exit for v in entries):
        raise ValueError('Entry APR must be finite and above the fixed 6% exit')
    experiment=replace(cfg,dynamic_entry=True,forecast_days=days,cost_multiple=multiple,financing_apr=financing)
    inputs=load()
    control=json.loads((DATA/'control.json').read_text())
    out=ROOT/'runs'/datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    rows=[]
    cases={v:replace(cfg,entry=v) for v in dict.fromkeys([cfg.entry,*entries])}
    if dynamic: cases['dynamic']=experiment
    for value,params in cases.items():
        report=replay(params,*inputs)
        if value==cfg.entry:
            if report!=control:
                raise RuntimeError('V4 baseline mismatch. Sweep aborted.')
            print('PASS: full V4 report reproduced',flush=True)
            out.mkdir(parents=True)
            files=[ROOT/'lab.py',ROOT/'backtest.py',*sorted((ROOT/'fundbot').glob('*.py')),DATA/'window.json.gz',DATA/'control.json']
            (out/'manifest.json').write_text(json.dumps(dict(control_commit='3ef9c171b1228acd674f5f27de64408eafbedf0f',
                sha256={str(p.relative_to(ROOT)):digest(p) for p in files},base_config=asdict(cfg),dynamic_config=asdict(experiment) if dynamic else None,
                entry_aprs=list(dict.fromkeys([cfg.entry,*entries])),window=control['results']['history_window']),indent=2))
        row=metrics(report,params)
        if params.dynamic_entry:
            row['entry_apr']='dynamic'
            report['results']['dynamic_config']=asdict(params)
        rows.append(row)
        (out/f'run-{value}.json').write_text(json.dumps(report,allow_nan=False))
        print(rows[-1],flush=True)
    with (out/'comparison.csv').open('w',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=list(rows[0]))
        writer.writeheader();writer.writerows(rows)
    print(out)

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--entries',nargs='+',type=float,default=[],help='Additional entry APRs in percentage points')
    parser.add_argument('--dynamic',action='store_true')
    parser.add_argument('--forecast-days',type=float,default=30)
    parser.add_argument('--cost-multiple',type=float,default=2)
    parser.add_argument('--financing-apr',type=float,default=0)
    args=parser.parse_args()
    run(args.entries,args.dynamic,args.forecast_days,args.cost_multiple,args.financing_apr)
