import time, math
import requests
from .config import HOUR, DAY

MAIN='https://api.hyperliquid.xyz'
TEST='https://api.hyperliquid-testnet.xyz'

# Pairs must be verified against live spotMeta before being added.
# Reviewed indices supplied for this release; fail closed on metadata mismatch.
SPOT_ALIASES = {
    272: ('ZEC', 'UZEC'), 142: ('BTC', 'UBTC'), 151: ('ETH', 'UETH'),
    156: ('SOL', 'USOL'), 496: ('NEAR', 'ONEAR'), 206: ('ENA', 'UENA'),
    188: ('PUMP', 'UPUMP'), 210: ('XPL', 'UXPL'), 162: ('FARTCOIN', 'UFART'),
}


def number(x):
    try:
        y=float(x)
        return y if math.isfinite(y) else 0.
    except (ValueError,TypeError): return 0.

class API:
    def __init__(self,base=MAIN):
        self.base=base; self.session=requests.Session()
    def post(self,payload):
        for attempt in range(4):
            try:
                r=self.session.post(self.base+'/info',json=payload,timeout=20)
                r.raise_for_status(); return r.json()
            except requests.RequestException as e:
                if attempt==3 or (e.response is not None and e.response.status_code<500 and e.response.status_code!=429): raise
                time.sleep(2**attempt)
    def history(self,asset,start,end):
        if start>end: return []
        out={}; latest={}; cursor=start
        # Include offset records for the final requested settlement hour.
        # Pagination must still use the raw API timestamps, not normalized keys.
        raw_end=(end//HOUR)*HOUR+HOUR-1
        while cursor<=raw_end:
            batch=self.post(dict(type='fundingHistory',coin=asset,startTime=cursor,endTime=raw_end))
            if not isinstance(batch,list): raise ValueError('Invalid funding response')
            if not batch: break
            last=max(int(r['time']) for r in batch)
            for r in batch:
                raw=int(r['time']); rate=float(r['fundingRate'])
                if not math.isfinite(rate): raise ValueError('Nonfinite funding')
                # Funding timestamps represent the settlement itself, unlike
                # candle opens which must additionally advance one hour.
                key=(raw//HOUR)*HOUR
                if start<=key<=end and raw>=latest.get(key,raw):
                    latest[key]=raw; out[key]=rate
            if last<cursor: raise RuntimeError('Funding pagination stalled')
            if len(batch)<500 or last>=raw_end: break
            cursor=last+1
        return sorted(out.items())
    def candles(self,coin,start,end):
        if end-start>4998*HOUR: raise ValueError('Candle window exceeds venue limit')
        rows=self.post(dict(type='candleSnapshot',req=dict(coin=coin,interval='1h',startTime=start,endTime=end)))
        # Align candle close keys with the engine's UTC hourly settlement grid.
        candles={}; latest={}
        for x in rows:
            raw=int(x['t'])
            key=(raw//HOUR)*HOUR+HOUR
            if key>end or raw<latest.get(key,raw): continue
            latest[key]=raw
            candles[key]=dict(close=float(x['c']),high=float(x['h']),low=float(x['l']),volume=max(0.,number(x.get('v')))*float(x['c']))
        return candles
    def markets(self):
        meta,ctx=self.post({'type':'metaAndAssetCtxs'})
        sm,sc=self.post({'type':'spotMetaAndAssetCtxs'})
        tokens={t['index']:t for t in sm['tokens']}; contexts={c['coin']:c for c in sc}; spots={}
        mapped = {asset for asset, _ in SPOT_ALIASES.values()}
        for p in sm['universe']:
            base,quote=(tokens[i] for i in p['tokens'])
            if quote['name']!='USDC': continue
            alias=SPOT_ALIASES.get(p['index'])
            if alias and base['name']==alias[1]:
                name=alias[0]
            else:
                name=base['name']
                if name in mapped: continue
            c=contexts.get(p['name'],{})
            candidate=dict(spot_coin=p['name'],spot_token=base['name'],spot_token_index=base['index'],spot_pair_index=p['index'],spot=number(c.get('midPx') or c.get('markPx')),spot_volume=number(c.get('dayNtlVlm')),spot_decimals=int(base['szDecimals']))
            if name not in spots or candidate['spot_volume']>spots[name]['spot_volume']: spots[name]=candidate
        result={}
        for a,c in zip(meta['universe'],ctx):
            if a.get('isDelisted'): continue
            name=a['name']; mark=number(c.get('markPx')); mid=number(c.get('midPx'))
            result[name]=dict(asset=name,perp=mid,mark=mark,perp_volume=number(c.get('dayNtlVlm')),oi=number(c.get('openInterest'))*mark,perp_decimals=int(a['szDecimals']),max_leverage=number(a.get('maxLeverage')),**spots.get(name,{}))
        return result
    def recent_trades(self,coin):
        """Public tape: [{coin,side,px,sz,time,tid}], newest trades only (V6 paper fills)."""
        rows=self.post(dict(type='recentTrades',coin=coin))
        if not isinstance(rows,list): raise ValueError('Invalid trades response')
        out=[]
        for r in rows:
            px,sz=number(r.get('px')),number(r.get('sz'))
            if px>0 and sz>0: out.append(dict(px=px,sz=sz,time=int(r['time']),tid=int(r.get('tid',0)),side=r.get('side')))
        return sorted(out,key=lambda x:(x['time'],x['tid']))
    def minute_candles(self,coin,start,end):
        rows=self.post(dict(type='candleSnapshot',req=dict(coin=coin,interval='1m',startTime=start,endTime=end)))
        return [dict(t=int(r['t']),T=int(r['T']),low=number(r['l']),high=number(r['h']),volume=number(r['v'])) for r in rows or []]
    def book(self,coin):
        b=self.post(dict(type='l2Book',coin=coin)); return b['levels']

def refresh(store,api,asset,start,end):
    # Persist the successful request interval. Re-fetch a two-hour overlap to capture late records.
    old=store.db.execute('SELECT start,end FROM coverage WHERE asset=?',(asset,)).fetchone()
    # Older releases cached raw off-grid timestamps and marked their intervals
    # covered. Refetch affected assets rather than trusting that stale coverage.
    legacy=store.db.execute('SELECT 1 FROM funding WHERE asset=? AND t % ? != 0 LIMIT 1',(asset,HOUR)).fetchone() is not None
    if legacy: old=None
    intervals=[]
    if not old or start>old[1]+HOUR or end<old[0]: intervals=[(start,end)]; bounds=(start,end)
    else:
        if start<old[0]: intervals.append((start,old[0]))
        if end>=old[1]: intervals.append((max(start,old[1]-2*HOUR),end))
        bounds=(min(start,old[0]),max(end,old[1]))
    fetched=[]
    for a,b in intervals: fetched.extend(api.history(asset,a,b))
    with store.transaction():
        if legacy: store.db.execute('DELETE FROM funding WHERE asset=?',(asset,))
        store.db.executemany('INSERT OR REPLACE INTO funding VALUES(?,?,?)',[(asset,t,r) for t,r in fetched])
        store.db.execute('INSERT OR REPLACE INTO coverage VALUES(?,?,?)',(asset,*bounds))
    return store.rows(asset,start,end)

def walk(book,buy,units):
    levels=book[1 if buy else 0]; remaining=units; total=0.
    for l in levels:
        q=min(remaining,number(l['sz'])); total+=q*number(l['px']); remaining-=q
        if remaining<=1e-10: return total/units
    raise ValueError('Insufficient order-book depth')

def spread(book):
    bid=number(book[0][0]['px']); ask=number(book[1][0]['px'])
    if bid<=0 or ask<bid: raise ValueError('Invalid order book')
    return (ask-bid)/((ask+bid)/2)

def liquid(m,cfg):
    return (m.get('spot',0)>0 and m.get('perp',0)>0 and m.get('mark',0)>0
            and m.get('spot_volume',0)>=cfg.min_spot_volume and m.get('perp_volume',0)>=cfg.min_perp_volume
            and (m.get('oi') is not None and m.get('oi',0)>=cfg.min_open_interest_usd or m.get('historical') and m.get('oi') is None and m.get('allow_unknown_oi',False)) and m.get('max_leverage',0)>=cfg.leverage
            and abs(m['perp']/m['spot']-1)<=cfg.max_basis)

def historical_volume(m):
    # API.candles already stores USD volume (base volume * close).
    return number(m.get('spot_candle',{}).get('volume'))

def historical_rate(m,units,mid,buy,cfg):
    base=cfg.historical_slippage
    volume=historical_volume(m)
    if volume<=0: return base
    # Fill notional = units * mid * (1 +/- rate). Solve the linear
    # participation equation before applying the total 60bp cap.
    k=.5*units*mid/volume
    denominator=1-k if buy else 1+k
    return min(.006,(base+k)/denominator) if denominator>0 else .006

def historical_impact(m,units,sp,pp,path,cfg):
    """Incremental dollar cost beyond base slippage, never for book fills."""
    if not m.get('historical') or 'books' in m or historical_volume(m)<=0: return 0.
    if path=='maker':
        # Keep limit prices immutable; debit the incremental liquidity cost.
        volume=historical_volume(m)
        return sum(units*px*max(0.,min(.006,cfg.historical_slippage+.5*units*px/volume)-cfg.historical_slippage) for px in (sp,pp))
    # Taker impact is already embedded in the execution prices.
    return sum(units*mid*max(0.,abs(px/mid-1)-cfg.historical_slippage) for px,mid in ((sp,m['spot']),(pp,m['perp'])))

def quote(m,units,opening,cfg):
    """Returns executable paper prices for equal units, or raises. Historical quotes use explicit proxy."""
    if units<=0: raise ValueError('Zero units')
    if 'books' in m:
        sb,pb=m['books']; sp=walk(sb,opening,units); pp=walk(pb,not opening,units)
        if opening and (spread(sb)>cfg.max_spread or spread(pb)>cfg.max_spread or abs(sp/m['spot']-1)>cfg.max_slippage or abs(pp/m['perp']-1)>cfg.max_slippage): raise ValueError('Spread/slippage limit')
    elif m.get('historical'):
        ss=historical_rate(m,units,m['spot'],opening,cfg); ps=historical_rate(m,units,m['perp'],not opening,cfg)
        sp=m['spot']*(1+ss if opening else 1-ss); pp=m['perp']*(1-ps if opening else 1+ps)
    else: raise ValueError('Order books unavailable')
    return sp,pp


def near_touch(book,buy):
    if not book or len(book)!=2 or not all(book) or spread(book)<=0: raise ValueError('Invalid or locked order book')
    return number(book[0 if buy else 1][0]['px'])

def maker_quote(m,units,opening,cfg):
    """Post at the near touch; historical book uses a stated spread proxy."""
    quote(m,units,opening,cfg)  # retain existing executable depth/entry limits
    if 'books' in m:
        sb,pb=m['books']; return near_touch(sb,opening),near_touch(pb,not opening)
    sl=cfg.historical_slippage
    return m['spot']*(1-sl if opening else 1+sl),m['perp']*(1+sl if opening else 1-sl)

def maker_fill(order,m,t,cfg):
    """Atomic matched pair, full size only; no same-hour or retroactive fills."""
    elapsed=t-order['posted']
    if elapsed<=0: return None
    opening=order['opening']; sp,pp=order['limits']
    sc=m.get('spot_candle',{}); pc=m.get('perp_candle',{})
    if elapsed<=cfg.maker_timeout_hours*HOUR and t-HOUR>=order.get('observed_at',order['posted']):
        # Strict trade-through, not merely touching the limit. Both legs must cross
        # in the same completed candle; queue position and intra-hour ordering unknown.
        def crossed(c,price,buy):
            value=c.get('low' if buy else 'high')
            return value is not None and value>0 and (value<price if buy else value>price)
        if crossed(sc,sp,opening) and crossed(pc,pp,not opening):
            return sp,pp,'maker'
    if elapsed>=cfg.maker_timeout_hours*HOUR:
        sp,pp=quote(m,order['units'],opening,cfg)
        return sp,pp,'taker'
    return None
