"""Read-only local monitoring dashboard; never sends orders."""
import json,sqlite3
from pathlib import Path
import streamlit as st
import pandas as pd
from fundbot.config import Config
from fundbot.engine import margin_ratio
from fundbot.reporting import per_asset_results,unattributed_cost
st.set_page_config(page_title='Funding Bot',layout='wide')
st.title('Funding Bot / Monitor'); st.caption('Paper trading · Hyperliquid · simulated values only')
path=Path('data/paper.sqlite'); cfg=Config()
if st.button('Refresh'): st.rerun()
if path.exists():
    from fundbot.reader import snapshot
    try:
        row,h,e=snapshot(path)
        hist=pd.DataFrame(h,columns=['t','value','funding','cost']); events=pd.DataFrame(e,columns=['t','kind','asset','detail'])
    except (sqlite3.Error,OSError) as exc:
        st.warning(f'Portfolio snapshot temporarily unavailable: {exc}. Refresh to retry.'); st.stop()
    if row:
        s=json.loads(row[0]); val=hist.iloc[-1]['value'] if len(hist) else cfg.capital
        c=st.columns(4); c[0].metric('Equity',f'${val:,.2f}',f'{(val/cfg.capital-1)*100:.2f}%'); c[1].metric('Free cash',f"${s['cash']:,.2f}"); c[2].metric('Funding',f"${s['funding']:,.2f}"); c[3].metric('Estimated costs',f"${s['cost']:,.2f}")
        if s['halt']: st.error('Risk halt active: entries disabled. Review alerts and exposure.')
        if s.get('entry_blocked'): st.warning('Entry blocked: '+', '.join(sorted(s['entry_blocked'])))
        if s.get('operator_halt'): st.warning('Operator halt active: new entries disabled.')
        st.caption(f"Last processed UTC settlement: {pd.to_datetime(s['last'],unit='ms',utc=True)}")
        if (pd.Timestamp.now(tz='UTC')-pd.to_datetime(s['last'],unit='ms',utc=True)).total_seconds()>7200: st.warning('Portfolio snapshot is stale (over two hours). Check the paper runner.')
        if s.get('risk_checked_at'):
            age=(pd.Timestamp.now(tz='UTC')-pd.to_datetime(s['risk_checked_at'],unit='ms',utc=True)).total_seconds()
            st.caption(f'Last risk poll: {age:.0f} seconds ago')
            if age>30 and s['positions']: st.warning('Risk monitor stale; check runner logs.')
        elif s['positions']: st.warning('No risk monitor heartbeat yet.')
        if s.get('maker_orders'):
            st.subheader('Pending simulated maker pairs')
            st.dataframe([dict(asset=a,action='Entry' if o['opening'] else 'Exit',units=o['units'],spot_limit=o['limits'][0],perp_limit=o['limits'][1],posted=pd.to_datetime(o['posted'],unit='ms',utc=True)) for a,o in s['maker_orders'].items()],use_container_width=True)
        if s.get('execution_costs'):
            st.subheader('Execution costs by fill path')
            st.dataframe([dict(path=k,**v) for k,v in s['execution_costs'].items()],use_container_width=True)
            if 'legacy_taker_cost' in s: st.caption(f"Earlier V3 taker costs (unallocated fee/shortfall split): ${s['legacy_taker_cost']:,.2f}")
        st.subheader('Funding and execution costs by asset (all-time)')
        st.dataframe([dict(asset=a,**v) for a,v in per_asset_results(s).items()],use_container_width=True)
        if 'unattributed_legacy_cost' in s or ('asset_costs' not in s and (s.get('cost') or s.get('execution_costs'))):
            st.caption(f"Pre-upgrade costs not attributed to assets: ${unattributed_cost(s):,.2f}. Asset costs are tracked from upgrade.")
        st.caption('Margin mode: '+s.get('margin_mode','isolated')+' (effective ratio)')
        st.subheader('Positions'); st.dataframe([dict(asset=a,units=p['units'],spot_value=p['units']*p['last_spot'],short_notional=p['units']*p['last_mark'],margin=p['margin'],margin_ratio_pct=margin_ratio(p,s.get('margin_mode','isolated'),p['last_spot'],p['last_mark'])*100,funding=p['funding']) for a,p in s['positions'].items()],use_container_width=True)
        st.subheader('Funding signals'); st.dataframe([dict(asset=a,apr_7d=v[0],apr_30d=v[1]) for a,v in s['signals'].items()],use_container_width=True)
        if len(hist): hist['t']=pd.to_datetime(hist['t'],unit='ms',utc=True); st.line_chart(hist.set_index('t')[['value']]); st.line_chart(hist.set_index('t')[['funding','cost']])
    st.subheader('Events and alerts'); events['t']=pd.to_datetime(events['t'],unit='ms',utc=True); st.dataframe(events,use_container_width=True)
else: st.info('Run python paper.py to create a paper portfolio.')
if Path('data/backtest.json').exists():
    b=json.loads(Path('data/backtest.json').read_text()); st.subheader('Historical comparison'); st.caption(b['results']['assumptions']); st.json(b['results']); frame=pd.DataFrame(b['curve']); frame['t']=pd.to_datetime(frame['t'],unit='ms',utc=True); st.line_chart(frame.set_index('t'))
