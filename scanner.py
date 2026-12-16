import argparse
from fundbot.config import Config,DAY
from fundbot.market import API,refresh,liquid,quote
from fundbot.engine import averages
from fundbot.runner import now_hour
from fundbot.store import Store

def main():
    p=argparse.ArgumentParser();p.add_argument('--top',type=int,default=40); a=p.parse_args()
    api=API(); cfg=Config(margin_mode='isolated',execution_mode='taker'); store=Store('data/cache.sqlite'); t=now_hour(); markets=api.markets(); out=[]
    try:
        for name,m in sorted(markets.items(),key=lambda x:x[1]['perp_volume'],reverse=True)[:a.top]:
            try:
                hist=refresh(store,api,name,t-30*DAY,t); a7,a30=averages(hist,t)
                if a7 is None or a30 is None: continue
                status='eligible' if liquid(m,cfg) else 'spot/volume/OI/basis filter'
                if status=='eligible':
                    try:
                        m['books']=(api.book(m['spot_coin']),api.book(name)); quote(m,cfg.notional/max(m['spot'],m['perp']),True,cfg)
                    except Exception as e: status=f'book check: {e}'
                out.append((a7,a30,name,m.get('spot_volume',0),m['oi'],sum(r>0 for _,r in hist)/len(hist)*100,status))
            except Exception as e: print(f'{name}: {e}')
        print('ASSET          7D APR    30D APR      SPOT VOL          OI   POSITIVE  STATUS')
        for a7,a30,name,vol,oi,pos,status in sorted(out,reverse=True): print(f'{name:12} {a7:8.2f}% {a30:8.2f}% {vol:13,.0f} {oi:11,.0f} {pos:8.1f}%  {status}')
    finally: store.close()
if __name__=='__main__': main()
