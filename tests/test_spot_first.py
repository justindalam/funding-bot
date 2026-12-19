"""V5.11 spot-first execution: maker spot, immediate perp IOC, cancel-on-patience entries."""
import unittest
from dataclasses import replace
from fundbot.config import Config, HOUR
from fundbot.engine import new_state, equity, close_position
from fundbot import portfolio
from fundbot.portfolio import projection, fill, spot_first_cost
from test_variants import snap, tick
from test_engine import T

PROFILE=dict(apr6=40,apr24=40,apr72=40,positive7=1.)
def config(**kw):
    return replace(Config(dynamic_entry=True,variant='portfolio',max_asset_share=.75,
                          exit_maker_offset_bps=5,idle_yield_apr=0,spot_first=True),**kw)
ORDER=dict(posted=T,observed_at=T,opening=True,units=100,limits=(9.99,10.01))

class SpotFirstTests(unittest.TestCase):
    def test_requires_portfolio_and_valid_anchor(self):
        with self.assertRaises(ValueError): Config(dynamic_entry=True,variant='combined',spot_first=True)
        with self.assertRaises(ValueError): config(spot_first_hedge_anchor='later')
        with self.assertRaises(ValueError): config(perp_taker_slippage=-1)
    def test_only_spot_trade_through_starts_pair(self):
        c=config()
        perp_only=snap(spot_candle=dict(low=10,high=10,volume=1e8),perp_candle=dict(low=9.9,high=10.1,volume=1e8))
        self.assertIsNone(fill(ORDER,perp_only,T+HOUR,c))
        spot=snap(spot_candle=dict(low=9.98,high=10.02,volume=1e8),perp_candle=dict(low=10,high=10,volume=1e8))
        self.assertIsNone(fill(ORDER,spot,T,c))  # no same-hour fill
        sp,pp,path=fill(ORDER,spot,T+HOUR,c)
        self.assertEqual(path,'maker_spot'); self.assertEqual(sp,9.99)
        self.assertLess(pp,9.99)  # opening short taker hedge below the fill-moment perp price
    def test_fill_anchor_versus_late_close_anchor(self):
        # Spot fell through the limit and closed lower: a late hedge sells perp lower.
        m=snap(9.9,9.9,spot_candle=dict(low=9.85,high=10.0,volume=1e8),perp_candle=dict(low=9.85,high=10,volume=1e8))
        early=fill(ORDER,m,T+HOUR,config())[1]
        late=fill(ORDER,m,T+HOUR,config(spot_first_hedge_anchor='close'))[1]
        self.assertGreater(early,late)
    def test_entry_patience_cancels_never_takes(self):
        c=config(); no=snap(spot_candle=dict(low=10,high=10,volume=1e8),perp_candle=dict(low=10,high=10,volume=1e8))
        with self.assertRaises(ValueError): fill(ORDER,no,T+4*HOUR,c)
        exit_order=dict(ORDER,opening=False,limits=(10.01,9.99))
        self.assertEqual(fill(exit_order,no,T+4*HOUR,c)[2],'taker')
        s=new_state(c); markets={'HYPE':snap(funding_profile=PROFILE,spot_candle=dict(low=10,high=10,volume=1e8),
                                              perp_candle=dict(low=10,high=10,volume=1e8))}
        for h in range(6): tick(s,c,h,markets)
        self.assertNotIn('HYPE',s['positions']); self.assertFalse(s['halt']); self.assertEqual(s['cost'],0)
    def test_gate_priced_below_hybrid_worst_path(self):
        m=snap(funding_profile=PROFILE)
        sf=projection(m,config(),(40,40),300,PROFILE); hy=projection(m,config(spot_first=False),(40,40),300,PROFILE)
        self.assertLess(sf['cost'],hy['cost'])
        cheap=projection(m,config(perp_taker_slippage=.0002),(40,40),300,PROFILE)
        self.assertLess(cheap['cost'],sf['cost'])
    def test_cost_feedback_blends_toward_measured(self):
        c=config(cost_feedback=True); m=snap(); q=300
        try:
            portfolio.FEEDBACK={}
            _,model=spot_first_cost(m,q,c)
            portfolio.FEEDBACK={id(m):(3,0.)}
            _,half=spot_first_cost(m,q,c)
            self.assertAlmostEqual(half,model/2)
            portfolio.FEEDBACK={id(m):(3,-.01)}  # spread capture never goes below zero
            self.assertAlmostEqual(spot_first_cost(m,q,c)[1],model/2)
        finally: portfolio.FEEDBACK={}
    def test_ledger_reconciles(self):
        c=config();s=new_state(c); m={'HYPE':snap(funding_profile=PROFILE)}
        tick(s,c,0,m);tick(s,c,1,m)
        self.assertIn('HYPE',s['positions'])
        q=s['positions']['HYPE']['units']
        self.assertTrue(close_position(s,c,m,lambda *e:None,'HYPE','trim',units=q/2,t=T+HOUR))
        self.assertAlmostEqual(sum(s['asset_costs']['HYPE'][k] for k in ('fees','shortfall','impact')),s['cost'])
        self.assertAlmostEqual(sum(v['total'] for v in s['execution_costs'].values()),s['cost'])

if __name__=='__main__': unittest.main()
