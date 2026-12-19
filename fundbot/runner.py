import time, os, json
from .config import Config, ASSETS, HOUR, DAY
from .market import API, refresh, liquid
from .engine import new_state,step,equity,validate_margin_mode
from .store import Store
from .control import summary_since_last,send_major_events
from .reporting import initialize_reporting,weekly_summary,week_start
import requests

def now_hour(): return int(time.time()*1000)//HOUR*HOUR

def notify(kind,asset,detail):
    print(f'{kind.upper():8} {asset:10} {detail}',flush=True)
    # Local alert log remains authoritative; optional webhook is best effort.
    url=os.environ.get('FUNDBOT_WEBHOOK')
    if url and kind in ('alert','entry','exit','margin','error'):
        try:
            import requests
            requests.post(url,json={'text':f'{kind.upper()} {asset}: {detail}'},timeout=5).raise_for_status()
        except Exception: print('Webhook delivery failed',flush=True)

def heartbeat():
    url=os.environ.get('FUNDBOT_HEARTBEAT_URL')
    if url:
        try: requests.get(url,timeout=5).raise_for_status()
        except Exception: pass  # never log the private heartbeat URL or fail a cycle

def paper_cycle(path='data/paper.sqlite',cfg=Config(),api=None,clock=None,control=None):
    api=api or API(); t=clock or now_hour(); store=Store(path)
    try:
        initial=store.get() or new_state(cfg)
        validate_margin_mode(initial,cfg)
        if t<=initial['last']: return initial
        pending={a:min(x['last_funding'] for x in initial.get('pending_funding',[]) if x['asset']==a) for a in {x['asset'] for x in initial.get('pending_funding',[])}}
        assets=set(ASSETS)|set(initial['positions'])|set(pending); markets=api.markets(); hist={}; prices={}
        for a in sorted(assets):
            p=initial['positions'].get(a); cursor_start=min(p['last_funding'] if p else t,pending.get(a,t)); start=min(t-30*DAY,cursor_start)
            hist[a]=refresh(store,api,a,start,t)
            if p or a in pending:
                # Fetch in chunks for long outages; only actual completed candles.
                cursor=cursor_start
                prices[a]={}
                while cursor<t:
                    end=min(t,cursor+4998*HOUR)
                    prices[a].update({h:x['close'] for h,x in api.candles(a,cursor,end).items()}); cursor=end
            m=markets.get(a,{})
            # Maker fills (pre-V6) need the completed candle; the portfolio/liquidity
            # variants size every candidate from it, so fetch it for them too.
            sized=cfg.variant in ('portfolio','liquidity') and (p or liquid(m,cfg))
            if m.get('spot_coin') and ((cfg.execution_mode=='maker' and not cfg.paper_live_execution and a in initial.get('maker_orders',{})) or sized):
                m['spot_candle']=api.candles(m['spot_coin'],t-HOUR,t).get(t,{})
                m['perp_candle']=api.candles(a,t-HOUR,t).get(t,{})
            if p or a in initial.get('maker_orders',{}) or liquid(m,cfg):
                if m.get('spot_coin'):
                    try: m['books']=(api.book(m['spot_coin']),api.book(a))
                    except Exception: pass
        if cfg.execution_mode=='maker':
            observed_at=int(time.time()*1000) if clock is None else t
            for m in markets.values(): m['observed_at']=observed_at
        events=[]; weekly=None
        with store.transaction():
            s=store.get() or new_state(cfg)
            if s.get('maker_orders',{})!=initial.get('maker_orders',{}) or s['last']!=initial['last'] or set(s['positions'])!=set(initial['positions']) or s.get('pending_funding',[])!=initial.get('pending_funding',[]): raise RuntimeError('Concurrent position change; retry with new state')
            for asset,pos in s['positions'].items():
                if any(pos[k]!=initial['positions'][asset][k] for k in ('units','entered','last_funding')): raise RuntimeError('Concurrent position change; retry')
            initialize_reporting(s,store)
            attached=[]
            if cfg.paper_live_execution:
                from . import executor
                for asset,why in executor.reconcile(s,store):
                    s['halt']=True; events.append(('alert',asset,f'HALT: reconciliation mismatch: {why}'))
                attached=executor.attach(store,markets)
            step(s,cfg,t,markets,hist,prices,lambda k,a,d:events.append((k,a,d)))
            if attached: executor.settle(store,s,attached)
            for k,a,d in events: store.event(t,k,a,d)
            if control is not None:
                summary=summary_since_last(store,s,markets)
                week=week_start(t)
                if s.get('telegram_weekly_week')!=week:
                    weekly=weekly_summary(s,t); s['telegram_weekly_week']=week
                s['telegram_summary_event_id']=store.db.execute('SELECT COALESCE(MAX(id),0) FROM events').fetchone()[0]
            store.save(s); store.record(int(time.time()*1000),s,equity(s,markets))
        if control is not None:
            send_major_events(control,events)
            control.send(summary)
            if weekly is not None: control.send(weekly)
        heartbeat()
        for e in events: notify(*e)
        print(f"Equity ${equity(s,markets):,.2f} | free cash ${s['cash']:,.2f} | funding ${s['funding']:,.2f} | positions {list(s['positions'])}")
        return s
    except Exception as e:
        with store.transaction(): store.event(t,'error','',str(e))
        notify('error','',str(e)); raise
    finally: store.close()
