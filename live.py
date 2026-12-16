"""Explicit, manually initiated TESTNET paired order utility. Not autonomous mainnet trading."""
import argparse,os,json,math,sys,time,fcntl
from decimal import Decimal, ROUND_DOWN
from pathlib import Path
from fundbot.market import API,TEST,liquid,quote,near_touch
from fundbot.config import Config

def filled(response):
    if not isinstance(response,dict) or response.get('status')!='ok': raise RuntimeError('Order outcome uncertain: inspect account; do not retry automatically')
    statuses=response['response']['data']['statuses']; status=statuses[0]
    if 'filled' in status: return float(status['filled']['totalSz'])
    if 'error' in status: return 0.
    raise RuntimeError('Unexpected order status: inspect account')

def round_down(q, decimals):
    return float(Decimal(str(max(0,q))).quantize(Decimal(1).scaleb(-decimals), rounding=ROUND_DOWN))

def dust_limit(decimals, price):
    # At most one common lot or $0.05, whichever is smaller (plus float noise).
    return min(10**(-decimals), .05/price)+1e-10

def spot_inventory(balances,token,index=None):
    # Prefer the exchange token index, never match another token with the same name.
    if index is not None:
        if not balances: return 0.
        matches=[x for x in balances if x.get('token')==index]
        if matches: return float(matches[0]['total'])
        if any('token' in x for x in balances): return 0.
        raise RuntimeError('Spot balance token indices unavailable; reconcile manually')
    return next((float(x['total']) for x in balances if x['coin']==token),0.)

def balances_for(info,address,asset,spot_token=None,spot_index=None):
    state=info.user_state(address); spot=info.spot_user_state(address)
    perp=next((float(x['position']['szi']) for x in state['assetPositions'] if x['position']['coin']==asset),0.)
    inventory=spot_inventory(spot['balances'],spot_token or asset,spot_index)
    return inventory,perp

def poll_balances(read, accept, timeout=30, interval=1):
    deadline=time.monotonic()+timeout; consecutive=0
    while True:
        current=read()
        consecutive=consecutive+1 if accept(*current) else 0
        if consecutive>=2: return current
        if time.monotonic()>=deadline: raise RuntimeError(f'Balance reconciliation timed out: {current}')
        time.sleep(interval)

def maker_order(ex,info,address,coin,buy,q,book,reduce_only=False,timeout=60,interval=1):
    """Post-only, never retry uncertain submissions. Confirm terminal cancellation."""
    price=near_touch(book,buy)
    response=ex.order(coin,buy,q,price,{'limit':{'tif':'Alo'}},reduce_only=reduce_only)
    if not isinstance(response,dict) or response.get('status')!='ok': raise RuntimeError('Maker submission uncertain')
    status=response['response']['data']['statuses'][0]
    if 'filled' in status:
        amount=float(status['filled']['totalSz'])
        if not math.isfinite(amount) or not 0<=amount<=q+1e-10: raise RuntimeError('Invalid fill amount')
        if abs(amount-q)<=1e-10: return amount
        if 'oid' not in status['filled']: raise RuntimeError('Partial maker response lacks order ID; reconcile')
        oid=status['filled']['oid']
    elif 'error' in status: return 0.
    elif 'resting' in status: oid=status['resting']['oid']
    else: raise RuntimeError('Unexpected maker response')
    deadline=time.monotonic()+timeout
    def query():
        r=info.query_order_by_oid(address,oid)
        if r.get('status')!='order': raise RuntimeError('Unknown maker order status')
        data=r['order']; o=data['order']; original=float(o['origSz']); left=float(o['sz'])
        if o['oid']!=oid or not math.isfinite(original) or not math.isfinite(left) or abs(original-q)>1e-10 or not 0<=left<=original: raise RuntimeError('Ambiguous order quantity')
        state=data['status']
        if state=='filled' and left!=0: raise RuntimeError('Inconsistent filled status')
        if state not in ('open','filled','canceled','rejected','marginCanceled'): raise RuntimeError('Unexpected maker order state: '+state)
        return state,original-left
    try:
        while True:
            state,amount=query()
            if state!='open': return amount
            if time.monotonic()>=deadline: break
            time.sleep(min(interval,max(0,deadline-time.monotonic())))
    except BaseException:
        # Best effort cancellation; outer workflow retains HALT regardless.
        try: ex.cancel(coin,oid)
        except Exception: pass
        raise
    ex.cancel(coin,oid)  # fill may race with cancel; verify terminal status, not just acknowledgment
    deadline=time.monotonic()+10
    while True:
        state,amount=query()
        if state!='open': return amount
        if time.monotonic()>=deadline: raise RuntimeError('Maker cancellation unconfirmed')
        time.sleep(min(interval,max(0,deadline-time.monotonic())))

def open_pair(ex,info,address,api,asset,m,q,inventory,decimals,tol,read,cfg,execution):
    """Caller owns the exclusive lock and durable HALT across both legs."""
    bought=maker_order(ex,info,address,m['spot_coin'],True,q,api.book(m['spot_coin'])) if execution=='maker' else filled(ex.market_open(m['spot_coin'],True,q,slippage=cfg.max_slippage))
    if bought<=0: raise RuntimeError('Spot not filled; reconcile')
    # Read net delivered base balance rather than assuming fee currency.
    net,_=poll_balances(read,lambda spot,perp: abs(perp)<1e-10 and bought*.99<=spot-inventory<=bought+1e-10)
    hedge=round_down(net,decimals)
    if hedge<=0: raise RuntimeError('Net spot fill too small to hedge')
    short=maker_order(ex,info,address,asset,False,hedge,api.book(asset)) if execution=='maker' else filled(ex.market_open(asset,False,hedge,slippage=cfg.max_slippage))
    actual,_=poll_balances(read,lambda spot,perp: abs(perp+short)<1e-10 and abs(spot-net)<=tol)
    excess=round_down(actual-short,m['spot_decimals'])
    if excess>tol:
        sold=filled(ex.market_open(m['spot_coin'],False,excess,slippage=cfg.max_slippage))
        if abs(sold-excess)>1e-10: raise RuntimeError('Partial compensation; reconcile')
    expected=short
    return expected

def main():
    p=argparse.ArgumentParser(); p.add_argument('action',choices=['open','close','status']);p.add_argument('asset');p.add_argument('--usd',type=float,default=25);p.add_argument('--execute-testnet',action='store_true');p.add_argument('--execution',choices=['taker','maker'],default='taker'); a=p.parse_args()
    api=API(TEST); cfg=Config(); m=api.markets().get(a.asset,{}); address=os.getenv('HL_ACCOUNT_ADDRESS'); key=os.getenv('HL_TESTNET_PRIVATE_KEY'); halt=Path('data/testnet.HALT'); halt.parent.mkdir(exist_ok=True)
    if not address: raise SystemExit('Set HL_ACCOUNT_ADDRESS to a dedicated testnet account')
    from hyperliquid.info import Info
    info=Info(TEST,skip_ws=True); state=info.user_state(address); spot=info.spot_user_state(address)
    if a.action=='status': print(json.dumps({'perp':state,'spot':spot,'halt':halt.exists()},indent=2));return
    if not a.execute_testnet or os.getenv('HL_ALLOW_TESTNET')!='YES': raise SystemExit('No order sent. Requires --execute-testnet and HL_ALLOW_TESTNET=YES.')
    if halt.exists(): raise SystemExit('HALT present. Reconcile account manually before removing file.')
    if not key: raise SystemExit('Set HL_TESTNET_PRIVATE_KEY (testnet-only agent wallet).')
    if not m.get('spot_coin'): raise SystemExit('No approved matching USDC spot pair')
    if info.open_orders(address): raise SystemExit('Open orders exist; reconcile first')
    from eth_account import Account
    from hyperliquid.exchange import Exchange
    ex=Exchange(Account.from_key(key),TEST,account_address=address)
    positions={x['position']['coin']:float(x['position']['szi']) for x in state['assetPositions']}; balances={x['coin']:float(x['total']) for x in spot['balances']}; existing=positions.get(a.asset,0); inventory=spot_inventory(spot['balances'],m['spot_token'],m['spot_token_index'])
    decimals=min(m['spot_decimals'],m['perp_decimals']); tol=dust_limit(decimals,max(m['spot'],m['perp'])); read=lambda:balances_for(info,address,a.asset,m['spot_token'],m['spot_token_index'])
    m['books']=(api.book(m['spot_coin']),api.book(a.asset))
    # Exclusive filesystem lock + durable halt before first mutation; ambiguity never retried.
    if a.action=='open':
        if existing or inventory>tol: raise SystemExit('Use a clean asset balance and no existing position')
        if not liquid(m,cfg) or not 10<=a.usd<=100: raise SystemExit('Liquidity filter or $10–$100 testnet cap failed')
        q=round_down(a.usd/max(m['spot'],m['perp']),decimals); sp,pp=quote(m,q,True,cfg)
        if balances.get('USDC',0)<q*sp*1.02 or float(state.get('withdrawable',0))<q*pp*.65: raise SystemExit('Pre-fund spot USDC and perp collateral separately')
    else:
        if existing>=0 or abs(inventory+existing)>tol: raise SystemExit('Not an exact matched short/spot pair; manual reconciliation required')
        q=-existing; quote(m,q,False,cfg)
    # Serialize the whole workflow, including leverage configuration. The process lock
    # is released on exit; the durable HALT survives uncertain order outcomes.
    with (halt.parent/'testnet.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if halt.exists() or info.open_orders(address): raise RuntimeError('Account requires reconciliation')
        if any(abs(x-y)>1e-10 for x,y in zip(read(),(inventory,existing))): raise RuntimeError('Balances changed; rerun preflight')
        if a.action=='open':
            lev=ex.update_leverage(2,a.asset,is_cross=False)
            if lev.get('status')!='ok': raise RuntimeError('Leverage update failed; no trade sent')
        with halt.open('x') as f:
            f.write('Order workflow in progress or unresolved; reconcile before deletion.\n'); f.flush(); os.fsync(f.fileno())
        try:
            if a.action=='open':
                expected=open_pair(ex,info,address,api,a.asset,m,q,inventory,decimals,tol,read,cfg,a.execution)
            else:
                reduced=maker_order(ex,info,address,a.asset,True,q,api.book(a.asset),reduce_only=True) if a.execution=='maker' else filled(ex.market_close(a.asset,sz=q,slippage=cfg.max_slippage))
                if reduced<=0: raise RuntimeError('Short close did not fill')
                expected=q-reduced
                actual,_=poll_balances(read,lambda spot,perp: abs(perp+expected)<1e-10 and abs(spot-inventory)<=tol)
                sell=round_down(actual-expected,m['spot_decimals'])
                if sell>tol:
                    sold=filled(ex.market_open(m['spot_coin'],False,sell,slippage=cfg.max_slippage))
                    if abs(sold-sell)>1e-10: raise RuntimeError('Spot close partial; reconcile')
            poll_balances(read,lambda spot,perp: abs(perp+expected)<1e-10 and abs(spot-expected)<=tol)
            if a.execution=='maker' and info.open_orders(address): raise RuntimeError('Resting orders remain; reconcile before clearing HALT')
            halt.unlink(); print('Testnet pair reconciled:',expected)
        except BaseException:
            print('HALTED: inspect actual balances and orders. Do not blindly retry.',file=sys.stderr);raise
if __name__=='__main__': main()
