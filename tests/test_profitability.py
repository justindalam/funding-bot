import unittest
from dataclasses import replace
from fundbot.config import Config,HOUR
from fundbot.engine import step,new_state
from fundbot.profitability import estimate
from test_engine import market,history,T

def snapshot(volume=1e8):
    m=market()
    m['spot_candle']=dict(volume=volume,high=10,low=10)
    m['perp_candle']=dict(high=10,low=10)
    return m

class ProfitTests(unittest.TestCase):
    def setUp(self):
        self.cfg=Config(dynamic_entry=True)
    def test_liquid_eight_percent_passes(self):
        row=estimate(snapshot(),self.cfg,(8,20))
        self.assertTrue(row['eligible'])
        self.assertEqual(row['forecast_apr'],8)
        self.assertAlmostEqual(row['net'],row['funding']-row['cost'])
    def test_thin_twenty_five_rejected(self):
        self.assertFalse(estimate(snapshot(10000),self.cfg,(25,25))['eligible'])
    def test_insufficient_inputs(self):
        self.assertIsNone(estimate(snapshot(0),self.cfg,(20,20)))
        self.assertIsNone(estimate(snapshot(),self.cfg,(None,20)))
        self.assertFalse(estimate(snapshot(),self.cfg,(6,20))['eligible'])
    def test_cost_and_horizon(self):
        for cfg in (replace(self.cfg,forecast_days=1),replace(self.cfg,cost_multiple=10),replace(self.cfg,financing_apr=5)):
            self.assertFalse(estimate(snapshot(),cfg,(8,8))['eligible'])
    def test_ranking_and_pending_revalidation(self):
        cfg=replace(self.cfg,slots=1)
        s=new_state(cfg)
        def tick(t,volume):
            m={'BTC':snapshot(volume),'ETH':snapshot(6e6)}
            step(s,cfg,t,m,{'BTC':history(t,8/876000),'ETH':history(t,9/876000)},{},lambda *args:None)
        tick(T,1e9)
        self.assertEqual(set(s['maker_orders']),{'BTC'})
        tick(T+HOUR,100)
        self.assertNotIn('BTC',s['maker_orders'])
        self.assertFalse(s['positions'])
    def test_fallback_rechecked(self):
        cfg=replace(self.cfg,maker_timeout_hours=1)
        s=new_state(cfg);events=[]
        for t in (T,T+HOUR):
            step(s,cfg,t,{'BTC':snapshot()},{'BTC':history(t,8/876000)},{},lambda *e:events.append(e))
        self.assertFalse(s['positions'])
        self.assertTrue(any('Taker fallback failed' in e[2] for e in events))
    def test_invalid_parameters(self):
        for args in [dict(cost_multiple=.9),dict(forecast_days=0),dict(financing_apr=-1)]:
            with self.assertRaises(ValueError):Config(**args)
