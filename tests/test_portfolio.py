import unittest
from dataclasses import replace
from fundbot.config import Config, HOUR
from fundbot.engine import new_state, equity, close_position
from fundbot.portfolio import basis_fraction, projection, fill, waterfill, free_cash, reserved, leg_costs, capital_needed
from test_variants import snap, tick
from test_engine import T

PROFILE=dict(apr6=40,apr24=40,apr72=40,positive7=1.)
def config(**kw):
    return replace(Config(dynamic_entry=True,variant='portfolio',max_asset_share=.75,
                          exit_maker_offset_bps=5,idle_yield_apr=0),**kw)

class PortfolioTests(unittest.TestCase):
    def test_weighted_waterfill_and_cap(self):
        self.assertEqual(waterfill(8500,{'a':1},{'a':7500}),{'a':7500})
        self.assertEqual(waterfill(8500,{'a':1,'b':1},{'a':7500,'b':7500}),{'a':4250,'b':4250})
        self.assertEqual(waterfill(8500,{'a':2,'b':1},{'a':3000,'b':7500}),{'a':3000,'b':5500})
    def test_single_position_sized_from_account_and_reserve(self):
        c=config();s=new_state(c); m={'HYPE':snap(funding_profile=PROFILE)}
        tick(s,c,0,m)
        o=s['maker_orders']['HYPE']
        self.assertGreater(capital_needed(m['HYPE'],o['units'],c),7300)
        self.assertLessEqual(reserved(s,m,c),7500+1e-8)
        tick(s,c,1,m)
        self.assertIn('HYPE',s['positions'])
        self.assertGreater(s['positions']['HYPE']['units']*10,6000)
        self.assertGreaterEqual(s['cash'],1500)
    def test_basis_only_and_positive_persistence(self):
        c=config();m=snap(10,10.25,previous_basis=.025,prior_basis_median=.001,funding_profile=PROFILE)
        self.assertAlmostEqual(basis_fraction(m,c),.012)
        r=projection(m,c,(4,4),200,PROFILE)
        self.assertTrue(r['eligible']);self.assertTrue(r['basis_only'])
        self.assertFalse(projection(m,replace(c,portfolio_basis=False),(4,4),200,PROFILE)['eligible'])
        self.assertEqual(basis_fraction(dict(m,previous_basis=.0001),c),0)
        self.assertIsNone(projection(m,c,(4,4),200,dict(PROFILE,apr6=-1)))
        self.assertEqual(basis_fraction(dict(m,prior_basis_median=None),c),0)
    def test_hybrid_one_leg_and_timeout(self):
        c=config(); m=snap(); o=dict(posted=T,observed_at=T,opening=True,units=100,limits=(9.99,10.01))
        solo=snap(spot_candle=dict(low=9.98,high=10.02,volume=1e8),
                  perp_candle=dict(low=9.99,high=10.,volume=1e8))
        self.assertIsNone(fill(o,solo,T,c))
        self.assertEqual(fill(o,solo,T+HOUR,c)[2],'maker_spot')
        self.assertGreater(fill(o,solo,T+HOUR,c)[1],0)
        # An opening short taker fill must be below the current mid.
        self.assertLess(fill(o,solo,T+HOUR,c)[1],10)
        no=snap(spot_candle=dict(low=10,high=10,volume=1e8),perp_candle=dict(low=10,high=10,volume=1e8))
        self.assertIsNone(fill(o,no,T+HOUR,c)); self.assertEqual(fill(o,no,T+4*HOUR,c)[2],'taker')
    def test_hybrid_fee_and_ledger_reconcile(self):
        c=config();s=new_state(c); m={'HYPE':snap(funding_profile=PROFILE)}
        tick(s,c,0,m);tick(s,c,1,m)
        self.assertEqual(s['execution_costs']['maker']['fills'],1)
        self.assertEqual(s['execution_costs']['taker']['fills'],1)
        self.assertEqual(s['asset_costs']['HYPE']['fills'],2)
        q=s['positions']['HYPE']['units']; before=equity(s,m)
        self.assertTrue(close_position(s,c,m,lambda *e:None,'HYPE','test trim',units=q/2,t=T+HOUR))
        self.assertAlmostEqual(s['positions']['HYPE']['units'],q/2)
        self.assertLess(equity(s,m),before)
        self.assertAlmostEqual(sum(s['asset_costs']['HYPE'][k] for k in ('fees','shortfall','impact')),s['cost'])
        self.assertAlmostEqual(sum(v['total'] for v in s['execution_costs'].values()),s['cost'])
    def test_risk_ladder_unchanged_and_no_lookahead(self):
        c=config();s=new_state(c);m={'HYPE':snap(funding_profile=PROFILE)}
        tick(s,c,0,m);tick(s,c,1,m)
        events=tick(s,c,2,{'HYPE':snap(8.5,10,funding_profile=PROFILE)})
        self.assertTrue(s['halt']);self.assertFalse(s['positions'])
        self.assertTrue(any(k=='exit' and 'basis blowout; taker fill' in d for k,a,d in events))
        with self.assertRaisesRegex(ValueError,'historical'):
            tick(new_state(c),c,0,{'HYPE':snap(historical=False)})
    def test_new_candidate_uses_cash_without_rotating(self):
        c=config();s=new_state(c); h=snap(funding_profile=PROFILE)
        tick(s,c,0,{'HYPE':h});tick(s,c,1,{'HYPE':h})
        t=tick(s,c,2,{'HYPE':h,'BTC':h},{'HYPE':(40,40),'BTC':(45,45)})
        self.assertIn('BTC',s['maker_orders']);self.assertTrue(s['maker_orders']['BTC']['opening'])
        self.assertIn('HYPE',s['positions'])
        self.assertGreaterEqual(free_cash(s,{'HYPE':h,'BTC':h},c,equity(s,{'HYPE':h,'BTC':h})),0)
    def test_basis_only_entry_and_convergence_exit(self):
        c=config(portfolio_hybrid=False);s=new_state(c)
        m=snap(10,10.25,previous_basis=.025,prior_basis_median=.001,funding_profile=PROFILE)
        tick(s,c,0,{'HYPE':m},{'HYPE':(4,4)})
        tick(s,c,1,{'HYPE':m},{'HYPE':(4,4)})
        self.assertTrue(s['positions']['HYPE']['basis_only'])
        n=snap(10.15,10.16,previous_basis=.025,prior_basis_median=.001,funding_profile=PROFILE)
        tick(s,c,2,{'HYPE':n},{'HYPE':(4,4)})
        self.assertIn('basis convergence',s['maker_orders']['HYPE']['reason'])
        tick(s,c,3,{'HYPE':n},{'HYPE':(4,4)})
        self.assertNotIn('HYPE',s['positions'])

    def test_liquidity_caps_total_existing_exposure(self):
        from fundbot.portfolio import capacity
        c=config()
        m=snap(volume=1e6)
        p=dict(units=250,entry_spot=10,margin=500,funding=0)
        self.assertEqual(capacity(m,c,10000,p),0)
        self.assertGreater(capacity(m,c,10000),0)

    def test_rotation_waits_and_partially_reallocates_after_cash_used(self):
        c=config(portfolio_hybrid=False,min_hold_hours=1,confirm_hours=2)
        s=new_state(c); h=snap(funding_profile=PROFILE)
        tick(s,c,0,{'HYPE':h});tick(s,c,1,{'HYPE':h})
        initial=s['positions']['HYPE']['units']
        events=[]
        for i in range(2,37):
            e=tick(s,c,i,{'HYPE':h,'BTC':h},{'HYPE':(8,8),'BTC':(100,100)})
            events.extend((i,*x) for x in e)
        rotations=[(i,d) for i,k,a,d in events if k=='exit' and d.startswith('rotate to BTC')]
        self.assertTrue(rotations,events[-20:])
        self.assertTrue(all(i>=26 for i,d in rotations))
        self.assertTrue(any('; partial ' in d for _,d in rotations))
        self.assertLess(s['positions']['HYPE']['units'],initial)
        self.assertIn('BTC',s['positions'])
        self.assertGreaterEqual(s['cash'],c.capital*c.reserve-1e-8)

    def test_basis_profitability_rechecked_at_execution_prices(self):
        from fundbot.portfolio import fill_projection
        c=config(portfolio_hybrid=False)
        m=snap(10,10.25,previous_basis=.025,prior_basis_median=.001,funding_profile=PROFILE)
        r=projection(m,c,(4,4),200,PROFILE)
        self.assertTrue(r['eligible'])
        self.assertFalse(fill_projection(r,m,200,10,10,c)['eligible'])

    def test_pending_partial_cannot_limit_emergency_close(self):
        c=config();s=new_state(c);m={'HYPE':snap(funding_profile=PROFILE)}
        tick(s,c,0,m);tick(s,c,1,m)
        q=s['positions']['HYPE']['units']
        s['maker_orders']['HYPE']=dict(units=q/2,opening=False,posted=T+HOUR,
            observed_at=T+HOUR,limits=(10.01,9.99),reason='rotate to BTC',rotate_to='BTC')
        tick(s,c,2,{'HYPE':snap(8.5,10,funding_profile=PROFILE)})
        self.assertFalse(s['positions']);self.assertFalse(s['maker_orders']);self.assertTrue(s['halt'])

    def test_market_depth_stress_and_hybrid_cost_stress(self):
        c=config(); m=snap(10,10,spot_candle=dict(low=9.95,high=10.1,volume=1e8),
                          perp_candle=dict(low=9.9,high=10.05,volume=1e8))
        o=dict(posted=T,observed_at=T,opening=False,units=100,limits=(10.01,9.99))
        x=fill(o,m,T+HOUR,c); y=fill(o,m,T+HOUR,replace(c,hybrid_worst_candle=True))
        self.assertIn(x[2],('maker_spot','maker_perp'))
        self.assertIn(y[2],('maker_spot','maker_perp'))
        def total(z,cfg):
            return sum(r[1]+r[2] for r in leg_costs(m,100,*z,False,cfg))
        self.assertGreater(total(y,replace(c,hybrid_worst_candle=True)),total(x,c))

if __name__=='__main__':unittest.main()
