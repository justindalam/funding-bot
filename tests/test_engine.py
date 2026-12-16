import unittest,tempfile
from pathlib import Path
from dataclasses import replace
from fundbot.config import Config,HOUR,DAY
from fundbot.engine import new_state,step,equity,averages
from fundbot.market import refresh,walk
from fundbot.store import Store
from live import filled

T=1000*HOUR
CFG=Config(margin_mode='isolated',execution_mode='taker')
def market(price=10): return dict(spot=price,perp=price,mark=price,spot_volume=1e7,perp_volume=1e8,oi=1e7,max_leverage=10,historical=True)
def history(t,rate=.00002): return [(t-i*HOUR,rate) for i in range(720)]
def run(s,t,price=10,rate=.00002,finish=False):
    return step(s,CFG,t,{'HYPE':market(price)},{'HYPE':history(t,rate)},{'HYPE':{h:price for h in range(T,t+HOUR,HOUR)}},lambda *args:None,finish=finish)
class EngineTests(unittest.TestCase):
    def test_capital_and_idempotency(self):
        s=new_state(CFG);run(s,T);p=s['positions']['HYPE']; self.assertGreaterEqual(s['cash'],CFG.capital*CFG.reserve);self.assertLess(p['units']*10,CFG.capital/3);self.assertLess(equity(s,{'HYPE':market()}),CFG.capital)
        run(s,T+HOUR); f=s['funding'];self.assertGreater(f,0);run(s,T+HOUR);self.assertEqual(s['funding'],f)
    def test_downtime_and_price(self):
        s=new_state(CFG);run(s,T);q=s['positions']['HYPE']['units'];run(s,T+3*HOUR,12);self.assertAlmostEqual(s['funding'],3*.00002*q*12)
    def test_missing_settlement(self):
        s=new_state(CFG);run(s,T)
        with self.assertRaises(ValueError): step(s,CFG,T+HOUR,{'HYPE':market()},{'HYPE':[]},{},lambda *args:None)
    def test_exit_releases_capital(self):
        s=new_state(CFG);run(s,T);run(s,T+HOUR,finish=True);self.assertFalse(s['positions']);self.assertLess(s['cash'],CFG.capital)
    def test_margin_topup(self):
        s=new_state(CFG);run(s,T);old=s['positions']['HYPE']['margin'];run(s,T+HOUR,13);self.assertGreater(s['positions']['HYPE']['margin'],old)
    def test_liquidation_halt(self):
        s=new_state(CFG);run(s,T);run(s,T+HOUR,20);self.assertTrue(s['halt']);self.assertFalse(s['positions'])
    def test_missing_history(self): self.assertEqual(averages([],T),(None,None))
    def test_depth(self):
        with self.assertRaises(ValueError):walk([[],[{'px':'10','sz':'1'}]],True,2)
    def test_fills(self): self.assertEqual(filled({'status':'ok','response':{'data':{'statuses':[{'filled':{'totalSz':'1.5'}}]}}}),1.5)
    def test_rotation_confirmation(self):
        cfg=replace(CFG,slots=1,min_hold_hours=0,confirm_hours=24,rotation_horizon_days=90);s=new_state(cfg)
        for i in range(26):
            t=T+i*HOUR;h={'HYPE':history(t,.00002),'NEAR':history(t,.00004 if i else .000001)};m={a:market() for a in h};prices={a:{t:10} for a in h};step(s,cfg,t,m,h,prices,lambda *args:None)
            if i<25:self.assertIn('HYPE',s['positions'])
        self.assertIn('NEAR',s['positions'])
    def test_cache(self):
        class Fake:
            def __init__(self):self.calls=[]
            def history(self,a,start,end):self.calls.append((start,end));return [(t,.00001) for t in range(start,end+1,HOUR)]
        with tempfile.TemporaryDirectory() as d:
            store=Store(Path(d)/'x.sqlite');api=Fake();refresh(store,api,'HYPE',T-30*DAY,T);refresh(store,api,'HYPE',T-30*DAY+HOUR,T+HOUR);self.assertLess(api.calls[1][1]-api.calls[1][0],4*HOUR);store.close()
    def test_transaction_rollback(self):
        with tempfile.TemporaryDirectory() as d:
            store=Store(Path(d)/'x.sqlite')
            with self.assertRaises(RuntimeError):
                with store.transaction():store.save({'x':1});raise RuntimeError()
            self.assertIsNone(store.get());store.close()
if __name__=='__main__':unittest.main()
