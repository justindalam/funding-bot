import argparse,json
from collections import deque
from fundbot.config import Config,ASSETS,HOUR,DAY
from fundbot.market import API,refresh
from fundbot.store import Store
from fundbot.engine import step,new_state,equity
from fundbot.runner import now_hour
from fundbot.reporting import per_asset_results

def validate_candles(asset, leg, candles, warm, end):
    """Accept a shorter listing prefix, never a gap or an incomplete tail."""
    # The replay uses completed candles with close keys in (warm, end].
    candles = {h: row for h, row in candles.items() if warm < h <= end}
    if not candles:
        raise ValueError(f'{asset}: no {leg} candles in requested window')
    first = min(candles)
    if any(h % HOUR for h in candles):
        raise ValueError(f'{asset}: off-grid {leg} candle timestamps')
    expected = (end - first) // HOUR + 1
    if len(candles) != expected:
        missing = next(h for h in range(first, end + 1, HOUR) if h not in candles)
        raise ValueError(
            f'{asset}: incomplete {leg} candles: loaded {len(candles)}/{expected} '
            f'from first close {first} through {end}; first missing close {missing}')
    return candles, expected


def load_candles(api, asset, leg, coin, warm, end):
    candles, expected = validate_candles(asset, leg, api.candles(coin, warm, end), warm, end)
    first = min(candles)
    if first > warm + HOUR:
        # A truncated API response can masquerade as a new listing. Probe
        # the missing prefix separately; only accept it if no earlier candle
        # exists in the requested window according to the second response.
        earlier = api.candles(coin, warm, first - HOUR)
        if any(warm < h < first for h in earlier):
            raise ValueError(f'{asset}: incomplete {leg} candles: earlier candles exist before first returned close {first}')
    return candles, expected


def load_history(api, store, metadata, warm, end, benchmark=None):
    """Validate every strategy asset before the engine is allowed to replay."""
    series, funding, prices, candle_counts = {}, {}, {}, {}
    requested = dict.fromkeys((*ASSETS, *([benchmark] if benchmark else [])))
    for name in requested:
        try:
            m = metadata.get(name, {})
            if not m.get('spot_coin'):
                raise ValueError('no approved spot pair')
            rates = dict(refresh(store, api, name, warm, end))
            if not rates:
                raise ValueError('no funding settlements in requested window')
            sp, sp_expected = load_candles(api, name, 'spot', m['spot_coin'], warm, end)
            pp, pp_expected = load_candles(api, name, 'perp', name, warm, end)
            # Each leg has its own first available candle (wrapped spot may list later).
            marks = {h: v['close'] for h, v in pp.items()}
        except Exception as e:
            if name in ASSETS:
                raise RuntimeError(f'Backtest aborted: required asset {name} failed to load: {e}') from e
            # A separately requested benchmark is not part of the strategy universe.
            print(f'Optional benchmark {name} unavailable: {e}')
            continue
        series[name] = (sp, pp)
        funding[name] = rates
        prices[name] = marks
        candle_counts[name] = dict(
            spot=len(sp), perp=len(pp), funding=len(rates),
            spot_expected=sp_expected, perp_expected=pp_expected,
            spot_first_close_ms=min(sp), perp_first_close_ms=min(pp),
            last_close_ms=end)
        print(name, len(sp), len(pp), len(rates))
    return series, funding, prices, candle_counts


def main():
    p=argparse.ArgumentParser();p.add_argument('--days',type=int,default=90);p.add_argument('--benchmark',default='HYPE',help='Asset name or none');p.add_argument('--strict-oi',action='store_true',help='Reject assets lacking historical OI (currently all)');p.add_argument('--execution',choices=['taker','maker'],default=Config().execution_mode);p.add_argument('--margin-mode',choices=['isolated','shared'],default=Config().margin_mode);a=p.parse_args()
    if not 1<=a.days<=170: p.error('days must be 1–170 (hourly candle limit)')
    cfg=Config(execution_mode=a.execution,margin_mode=a.margin_mode); api=API(); store=Store('data/cache.sqlite'); end=now_hour()-HOUR; start=end-a.days*DAY; warm=start-30*DAY
    benchmark=a.benchmark.upper(); benchmark=None if benchmark=='NONE' else benchmark
    try:
        metadata=api.markets()
        series,funding,prices,candle_counts=load_history(api,store,metadata,warm,end,benchmark)
    finally:
        store.close()
    if not series: raise RuntimeError('No usable asset history')
    if benchmark and benchmark not in series: print(f'Benchmark {benchmark} unavailable; continuing without it'); benchmark=None
    report=replay(cfg,metadata,series,funding,prices,candle_counts,warm,start,end,benchmark,a.strict_oi)
    with open('data/backtest.json','w') as f: json.dump(report,f,indent=2)
    print(json.dumps(report['results'],indent=2))

def replay(cfg,metadata,series,funding,prices,candle_counts,warm,start,end,benchmark='HYPE',strict_oi=False):
    # Both the standard CLI and offline research call the same replay loop.
    states=[new_state(cfg) for _ in range(2 if benchmark else 1)]; curves=[]; events=[]; windows={a:deque() for a in series}
    for t in range(warm+HOUR,end+1,HOUR):
        markets={}; hist={}
        for name,(sp,pp) in series.items():
            if t in funding[name]: windows[name].append((t,funding[name][t]))
            while windows[name] and windows[name][0][0]<=t-30*DAY: windows[name].popleft()
            hist[name]=list(windows[name]);
            if t not in sp or t not in pp: continue
            # Historical OI and order books are unavailable. Use only trailing candle volumes,
            # a stated OI proxy, current listing map, and participation slippage; never current volume.
            sv=[sp[h]['volume'] for h in range(t-23*HOUR,t+1,HOUR) if h in sp]; pv=[pp[h]['volume'] for h in range(t-23*HOUR,t+1,HOUR) if h in pp]
            if len(sv)<24 or len(pv)<24: continue
            markets[name]={**metadata[name],'spot':sp[t]['close'],'perp':pp[t]['close'],'mark':pp[t]['close'],'high':pp[t]['high'],'spot_volume':sum(sv),'perp_volume':sum(pv),'oi':None,'allow_unknown_oi':not strict_oi,'historical':True,'spot_candle':sp[t],'perp_candle':pp[t]}
        if t<start: continue
        for i,s in enumerate(states):
            step(s,cfg,t,markets if i else {k:v for k,v in markets.items() if k in ASSETS},hist if i else {k:v for k,v in hist.items() if k in ASSETS},prices,lambda k,a,d:events.append(dict(t=t,portfolio=i,kind=k,asset=a,detail=d)),benchmark=i==1,finish=t==end,benchmark_asset=benchmark)
        curves.append(dict(t=t,strategy=equity(states[0],markets),**({'benchmark':equity(states[1],markets)} if benchmark else {})))
    if benchmark and not any(e['portfolio']==1 and e['kind']=='entry' for e in events):
        print('Benchmark could not enter; reporting strategy only'); benchmark=None; states=states[:1]
        for row in curves: row.pop('benchmark',None)
    results={}
    for i,label in enumerate(('strategy','benchmark') if benchmark else ('strategy',)):
        s=states[i]; values=[x[label] for x in curves]; peak=cfg.capital; dd=0
        for v in values: peak=max(peak,v); dd=max(dd,1-v/peak)
        results[label]=dict(equity=values[-1],return_pct=(values[-1]/cfg.capital-1)*100,funding=s['funding'],estimated_cost=s['cost'],impact_cost=s.get('impact_cost',0.),cost_breakdown=dict(fees=sum(v['fees'] for v in s.get('execution_costs',{}).values()),base_execution_shortfall=sum(v['shortfall'] for v in s.get('execution_costs',{}).values())-s.get('impact_cost',0.),impact=s.get('impact_cost',0.)),execution_costs=s.get('execution_costs',{}),max_drawdown_pct=dd*100,halted=s['halt'],open_positions=list(s['positions']),per_asset=per_asset_results(s))
    results['configured_assets']=list(ASSETS)
    results['loaded_assets']=list(series)
    results['candle_counts']=candle_counts
    results['history_window']=dict(warm_start_ms=warm,replay_start_ms=start,end_ms=end,full_window_candles=(end-warm)//HOUR)
    results['margin_mode']=cfg.margin_mode
    results['execution_mode']=cfg.execution_mode
    results['benchmark_asset']=benchmark
    results['historical_oi_policy']='reject unknown' if strict_oi else 'unknown; filter bypassed (optimistic)'
    if benchmark: results['difference_pct_points']=results['strategy']['return_pct']-results['benchmark']['return_pct']
    results['assumptions']='Hourly close/volume proxies, current asset mapping, no historical OI or order books; base + participation slippage capped at 60bps per leg; modeled maintenance; benchmark uses same reserve and leverage.'
    if cfg.execution_mode=='maker': results['assumptions']+=' Synthetic near touch (close +/- historical slippage); paired all-or-nothing strict crossing in later candle, no independent-leg/queue modeling; timeout taker proxy; maker impact charged separately at limit fill.'
    return dict(results=results,curve=curves,events=events)

if __name__=='__main__': main()
