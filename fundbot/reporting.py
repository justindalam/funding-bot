"""Persistent paper/replay metrics; no network operations."""
from .config import HOUR, DAY

WEEK = 7*DAY

def week_start(t):
    # Unix epoch was Thursday; Monday is three days before that epoch.
    return (t+3*DAY)//WEEK*WEEK-3*DAY

def record_funding(s,asset,h,gain):
    totals=s.setdefault('asset_funding',{})
    totals[asset]=totals.get(asset,0.)+gain
    bucket=s.setdefault('funding_hours',{}).setdefault(str(h),{})
    bucket[asset]=bucket.get(asset,0.)+gain

def initialize_asset_costs(s):
    """Keep pre-feature costs explicit, without inventing asset attribution."""
    if 'asset_costs' not in s:
        if s.get('cost') or s.get('execution_costs'):
            s['unattributed_legacy_cost']=s['cost']
        s['asset_costs']={}
    s.setdefault('cost_buckets',{})

def empty_cost():
    return dict(fees=0.,shortfall=0.,impact=0.,fills=0)

def record_asset_cost(s,asset,t,fee,shortfall,impact,*,fills=2):
    # Both a paired opening and a paired closing fill book two legs.
    # Exact modeled booking times also cover between-hour risk/operator exits.
    totals=s['asset_costs'].setdefault(asset,empty_cost())
    bucket=s['cost_buckets'].setdefault(str(t),{}).setdefault(asset,empty_cost())
    for row in (totals,bucket):
        row['fees']+=fee; row['shortfall']+=shortfall; row['impact']+=impact; row['fills']+=fills

def per_asset_results(s):
    """All-time breakdown, including closed or zero-funding positions."""
    funding=s.get('asset_funding',{})
    costs=s.get('asset_costs',{})
    rows={}
    for a in sorted(set(funding)|set(costs)|set(s.get('positions',{}))):
        c=costs.get(a,empty_cost())
        total=c['fees']+c['shortfall']+c['impact']
        gain=funding.get(a,0.)
        rows[a]=dict(funding=gain,fees=c['fees'],shortfall=c['shortfall'],impact=c['impact'],total_cost=total,net=gain-total)
    return rows

def unattributed_cost(s):
    return s.get('unattributed_legacy_cost',s['cost'] if 'asset_costs' not in s else 0.)

def track_hour(s,t):
    """Sample flags at cycle completion; assume them for elapsed hours."""
    previous=s['last'] or t-HOUR
    seconds=(t-previous)/1000
    halted=bool(s['halt'])
    blocked=sorted(s.get('entry_blocked',set()))
    s['halted_seconds']=s.get('halted_seconds',0)+seconds*halted
    totals=s.setdefault('blocked_seconds',{})
    for a in blocked: totals[a]=totals.get(a,0)+seconds
    hours=s.setdefault('risk_hours',{})
    for h in range(max(previous+HOUR,t-WEEK+HOUR),t+1,HOUR):
        hours[str(h)]={'halt':halted,'blocked':blocked}
    for key in ('risk_hours','funding_hours','cost_buckets'):
        s[key]={h:v for h,v in s.get(key,{}).items() if int(h)>t-WEEK}

def cost_totals(s):
    costs=s.get('execution_costs',{})
    return {path:costs.get(path,{}).get('total',0.)+
            (s.get('legacy_taker_cost',s['cost'] if not costs else 0.) if path=='taker' else 0.)
            for path in ('maker','taker')}

def weekly_summary(s,t,*,cost_t=None):
    start=t-WEEK; gains={}; blocked={}; halted=0
    for h,values in s.get('funding_hours',{}).items():
        if start<int(h)<=t:
            for a,v in values.items(): gains[a]=gains.get(a,0.)+v
    for h,values in s.get('risk_hours',{}).items():
        if start<int(h)<=t:
            halted+=int(values['halt'])
            for a in values['blocked']: blocked[a]=blocked.get(a,0)+1
    cost_t=t if cost_t is None else cost_t
    weekly_costs={}
    for h,values in s.get('cost_buckets',{}).items():
        if cost_t-WEEK<int(h)<=cost_t:
            for a,c in values.items():
                row=weekly_costs.setdefault(a,empty_cost())
                for key in row: row[key]+=c[key]
    totals=s.get('asset_funding',{})
    costs=cost_totals(s)
    lines=['PAPER weekly | trailing 7 days (UTC)',
           f'Global engine halt: {halted/168:.1%} of week',
           f"All-time execution costs: maker ${costs['maker']:,.2f} | taker ${costs['taker']:,.2f}",
           'Asset | 7d funding | all-time funding | blocked % of week']
    for a in sorted(set(gains)|set(totals)|set(blocked)|set(s.get('blocked_seconds',{}))|set(s['positions'])|set(weekly_costs)):
        line=f'{a}: ${gains.get(a,0.):+.2f} | ${totals.get(a,0.):+.2f} | {blocked.get(a,0)/168:.1%}'
        if weekly_costs and (a in weekly_costs or a in gains or a in s['positions']):
            c=weekly_costs.get(a,empty_cost())
            line+=f" | 7d fees ${c['fees']:.2f} | 7d shortfall ${c['shortfall']:.2f} | 7d net ${gains.get(a,0.)-c['fees']-c['shortfall']-c['impact']:+.2f}"
        lines.append(line)
    if len(lines)==4: lines.append('None')
    if 'unattributed_legacy_cost' in s or ('asset_costs' not in s and (s.get('cost') or s.get('execution_costs'))):
        lines.append(f'Pre-upgrade costs not attributed to assets: ${unattributed_cost(s):,.2f}; weekly asset costs tracked from upgrade.')
    if s.get('reporting_legacy'):
        lines.append('Earlier funding reconstructed from rounded local events; risk tracking begins at upgrade.')
    return '\n'.join(lines)

def initialize_reporting(s,store):
    """Upgrade legacy paper ledgers from authoritative local funding events."""
    initialize_asset_costs(s)
    if 'asset_funding' in s: return
    s['asset_funding']={}; s['funding_hours']={}
    if s['last']:
        s['reporting_legacy']=True
        for asset,detail in store.db.execute("SELECT asset,detail FROM events WHERE kind='funding' ORDER BY id"):
            # Both existing event formats end with the settlement timestamp,
            # optionally followed by the '(price proxy)' annotation.
            try:
                gain=float(detail.split()[0]); h=int(detail.split(' at ')[-1].split()[0])
            except (ValueError,IndexError): continue
            if h>s['last']-WEEK: record_funding(s,asset,h,gain)
            else:
                totals=s['asset_funding']; totals[asset]=totals.get(asset,0.)+gain
