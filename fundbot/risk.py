"""Independent public-data paper risk monitor; never sends exchange orders."""
import time
from .config import Config,HOUR
from .engine import check_risk,close_position,equity,new_state,defer_funding,validate_margin_mode
from .market import API
from .store import Store
from .runner import notify
from .reporting import initialize_reporting,weekly_summary
from .control import execute_command,summary_since_last,send_major_events

def risk_cycle(path, cfg=Config(), api=None, clock=None, control=None):
    api=api or API(); store=Store(path)
    try:
        initial=store.get()
        if initial is not None:
            # Validate a copy so stale-state comparison is not changed.
            validate_margin_mode(initial.copy(),cfg)
        commands=control.pending() if control is not None else []
        if not (initial and initial['positions']) and not commands: return
        markets={}; quote_error=False
        if initial and initial['positions']:
            try:
                markets=api.markets()
            except Exception:
                if not commands: raise
                quote_error=True  # HALT/STATUS still work during public API failure.
            for a in initial['positions']:
                m=markets.get(a,{})
                if m.get('spot_coin'):
                    try: m['books']=(api.book(m['spot_coin']),api.book(a))
                    except Exception: pass
        t=int(time.time()*1000) if clock is None else clock
        events=[]; emit=lambda *e:events.append(e); replies=[]
        with store.transaction():
            s=store.get()
            if s!=initial: return # discard stale quotes, retry next poll; queue retained
            s=s or new_state(cfg)
            validate_margin_mode(s,cfg)
            initialize_reporting(s,store)
            original={a:p.copy() for a,p in s['positions'].items()}; closed=set()
            def close(a,reason,emergency=False):
                ok=close_position(s,cfg,markets,emit,a,reason,emergency,t=t)
                if ok: closed.add(a)
                return ok
            if not quote_error:
                check_risk(s,cfg,markets,emit,close,closed)
                s['risk_checked_at']=t
            for a in closed:
                defer_funding(s,a,original[a],t)
            for a,o in list(s.get('maker_orders',{}).items()):
                if o['opening'] and not o.get('exec_id') and (s['halt'] or a in s.get('entry_blocked',set())):
                    del s['maker_orders'][a]; emit('cancel',a,'Pending maker entry canceled by risk halt or asset block')
            for command in commands:
                result=execute_command(command,s,cfg,markets,t,emit)
                summary=summary_since_last(store,s,markets,events)
                if quote_error: summary+='\nMarket data unavailable; equity/margin use last known marks.'
                replies.append(weekly_summary(s,t//HOUR*HOUR,cost_t=t) + "\n" + summary if command[0]=='WEEKLY' else summary if command[0]=='STATUS' else result+'\n'+summary)
            store.save(s); store.record(t,s,equity(s,markets))
            for e in events: store.event(t,*e)
        # Nothing is acknowledged or confirmed before successful database commit.
        if control is not None:
            control.acknowledge(len(commands))
            send_major_events(control,events)
            for reply in replies: control.send(reply)
        for e in events: notify(*e)
        if quote_error: raise RuntimeError('Risk market data unavailable')
    finally: store.close()
