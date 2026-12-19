import unittest
from dataclasses import replace

from fundbot.config import Config, HOUR
from fundbot.engine import new_state, step
from fundbot.variants import (funding_profile, persistent, forecast_exit, rotation_edge,
                              entry_quantity, pending_budget, liquidity_notional,
                              free_excess_cash, early_basis_trigger)
from upgrades import configs, PRIMARY, annotate
from study import shocked_rate
from test_engine import T, history, market


def snap(spot=10., perp=10., volume=1e8, perp_volume=None, **kwargs):
    m=market(perp)
    m.update(spot=spot,spot_volume=volume*24,perp_volume=(perp_volume if perp_volume is not None else volume)*24,
             spot_candle=dict(volume=volume,low=spot*.98,high=spot*1.02),
             perp_candle=dict(volume=perp_volume if perp_volume is not None else volume,low=perp*.98,high=perp*1.02))
    m.update(kwargs)
    return m


def cfg(variant, **kwargs):
    return replace(Config(dynamic_entry=True,execution_mode='taker'),variant=variant,**kwargs)


def tick(s,c,i,markets=None,signals=None,rate=.00005,finish=False):
    t=T+i*HOUR
    markets=markets if markets is not None else {'HYPE':snap()}
    signals=signals if signals is not None else {a:(40,40) for a in markets}
    rates={a:history(t,rate) for a in markets}
    prices={a:{t:m['mark']} for a,m in markets.items()}
    events=[]
    step(s,c,t,markets,rates,prices,lambda *e:events.append(e),finish=finish,prepared_signals=signals)
    return events


class VariantTests(unittest.TestCase):
    def test_isolation(self):
        cs=configs()
        base=cs[PRIMARY]
        self.assertTrue(all(c.dynamic_entry for c in cs.values()))
        self.assertEqual(len({c.variant for c in cs.values()}),8)
        for c in cs.values():
            self.assertEqual(replace(c,variant='control'),base)
        with self.assertRaises(ValueError): Config(variant='idle')

    def test_historical_only(self):
        c=cfg('idle'); s=new_state(c)
        with self.assertRaisesRegex(ValueError,'historical'):
            tick(s,c,0,{'HYPE':snap(historical=False)})

    def test_profile_no_lookahead_and_missing(self):
        rows=history(T,.00004)
        p=funding_profile(rows+[(T+HOUR,-.01)],T)
        self.assertEqual(p,funding_profile(rows,T))
        self.assertAlmostEqual(p['apr24'],35.04)
        self.assertIsNone(funding_profile(rows[1:],T))

    def test_persistence_blocks_recent_reversal(self):
        c=cfg('persistence')
        rows=[(t,-.001 if i<6 else .001) for i,(t,r) in enumerate(history(T))]
        p=funding_profile(rows,T)
        self.assertGreater(p['apr24'],0)
        self.assertFalse(persistent(p,c))
        self.assertTrue(persistent(funding_profile(history(T),T),c))
        self.assertFalse(persistent(dict(apr6=10,apr24=10,positive7=.5),c))
        m={'HYPE':snap(funding_profile=p)}
        for variant,held in [('control',True),('persistence',False)]:
            test_cfg=cfg(variant)
            s=new_state(test_cfg); tick(s,test_cfg,0,m)
            self.assertEqual(bool(s['positions']),held)

    def test_persistence_rechecks_maker_entry(self):
        c=cfg('persistence',execution_mode='maker')
        s=new_state(c)
        tick(s,c,0,{'HYPE':snap(funding_profile=dict(apr6=40,apr24=40,positive7=1))})
        self.assertIn('HYPE',s['maker_orders'])
        tick(s,c,1,{'HYPE':snap(funding_profile=dict(apr6=-1,apr24=40,positive7=1))})
        self.assertFalse(s['maker_orders'])
        self.assertFalse(s['positions'])

    def test_persistence_discounts_ranking(self):
        c=cfg('persistence',execution_mode='maker',slots=1)
        s=new_state(c)
        m={'HYPE':snap(funding_profile=dict(apr6=40,apr24=40,positive7=.75)),
           'BTC':snap(funding_profile=dict(apr6=40,apr24=40,positive7=1))}
        tick(s,c,0,m,{'HYPE':(40,40),'BTC':(36,36)})
        self.assertEqual(set(s['maker_orders']),{'BTC'})

    def test_shocks_use_only_settlement_timestamp(self):
        self.assertEqual(shocked_rate('BTC',T-1,.001,T,'Opening funding reversal'),.001)
        self.assertEqual(shocked_rate('BTC',T,.001,T,'Opening funding reversal'),-.0001)
        after=T+45*24*HOUR
        self.assertEqual(shocked_rate('BTC',after,.001,T,'Temporary ETH spike'),.001)
        self.assertEqual(shocked_rate('ETH',after,.001,T,'Temporary ETH spike'),.0006)
        self.assertEqual(shocked_rate('ETH',after+48*HOUR,.001,T,'Temporary ETH spike'),-.0001)
        self.assertEqual(shocked_rate('ETH',after+96*HOUR,.001,T,'Temporary ETH spike'),.001)

    def test_dynamic_exit_cost_and_early_hold(self):
        c=cfg('exit')
        self.assertFalse(forecast_exit(snap(),dict(units=200),dict(apr24=-1,apr72=-1),c))
        self.assertFalse(forecast_exit(snap(),dict(units=200),dict(apr24=-100,apr72=2),c))
        self.assertTrue(forecast_exit(snap(),dict(units=200),dict(apr24=-100,apr72=-80),c))
        for variant,held in [('control',True),('exit',False)]:
            cc=cfg(variant); s=new_state(cc); tick(s,cc,0)
            events=tick(s,cc,1,{'HYPE':snap(funding_profile=dict(apr24=-100,apr72=-80))})
            self.assertEqual(bool(s['positions']),held)
            self.assertEqual(any('negative forward carry forecast' in d for k,a,d in events),not held)

    def test_rotation_uses_conservative_forecast(self):
        c=cfg('rotation')
        self.assertIsNone(rotation_edge(snap(),snap(),200,200,(80,28),(25,25),c))
        self.assertIsNone(rotation_edge(snap(volume=1000),snap(volume=1000),200,200,(31,31),(25,25),c))
        self.assertIsNotNone(rotation_edge(snap(),snap(),200,200,(80,80),(25,25),c))

    def test_rotation_confirmation_and_min_hold(self):
        c=cfg('rotation',slots=1,min_hold_hours=1,confirm_hours=2)
        s=new_state(c)
        m={'HYPE':snap(),'BTC':snap()}
        tick(s,c,0,m,{'HYPE':(30,30),'BTC':(1,1)})
        for i in range(1,3):
            tick(s,c,i,m,{'HYPE':(30,30),'BTC':(80,31)})
            self.assertIn('HYPE',s['positions'])
        for i in range(3,5):
            tick(s,c,i,m,{'HYPE':(30,30),'BTC':(80,80)})
            self.assertIn('HYPE',s['positions'])
        events=tick(s,c,5,m,{'HYPE':(30,30),'BTC':(80,80)})
        self.assertIn('BTC',s['positions'])
        self.assertTrue(any(k=='exit' and 'rotate to BTC' in d for k,a,d in events))

    def test_sizing_scales_and_caps(self):
        c=cfg('sizing',execution_mode='maker')
        s=new_state(c); m=snap()
        high=entry_quantity(s,m,{'HYPE':m},c,(50,50))
        low=entry_quantity(s,m,{'HYPE':m},c,(8,8))
        self.assertGreater(high*10,c.notional)
        self.assertLess(low*10,c.notional)
        s['cash']=c.capital*c.reserve+100
        self.assertLess(entry_quantity(s,m,{'HYPE':m},c,(50,50))*10,100)

    def test_pending_cash_reserved(self):
        c=cfg('sizing',execution_mode='maker')
        s=new_state(c); m={a:snap() for a in ('HYPE','BTC','ETH')}
        tick(s,c,0,m)
        self.assertLessEqual(pending_budget(s,m,c),c.capital*(1-c.reserve)+1e-6)
        tick(s,c,1,m)
        self.assertGreaterEqual(s['cash'],c.capital*c.reserve)
        for p in s['positions'].values():
            self.assertLessEqual(p['units']*p['entry_spot']+p['margin']+p['fees_paid'],c.capital*c.max_asset_share)

    def test_liquidity_uses_both_legs_and_trailing_volume(self):
        c=cfg('liquidity'); m=snap(volume=1e6,perp_volume=4e5)
        self.assertEqual(liquidity_notional(m,c),1000)
        m['spot_volume']=24*2e5
        self.assertEqual(liquidity_notional(m,c),500)
        self.assertEqual(liquidity_notional(snap(perp_volume=0),c),0)

    def test_liquidity_rechecks_fill_and_exits_unrestricted(self):
        c=cfg('liquidity',execution_mode='maker')
        s=new_state(c)
        tick(s,c,0,{'HYPE':snap(volume=1e6,perp_volume=4e5)})
        self.assertLessEqual(s['maker_orders']['HYPE']['units']*10,1000)
        tick(s,c,1,{'HYPE':snap(volume=1e6,perp_volume=100)})
        self.assertFalse(s['maker_orders'])
        self.assertFalse(s['positions'])
        tick(s,c,2)
        tick(s,c,3)
        self.assertIn('HYPE',s['positions'])
        tick(s,c,4,{'HYPE':snap(volume=100,perp_volume=100)},finish=True)
        self.assertFalse(s['positions'])

    def test_basis_two_checks_and_reset(self):
        c=cfg('basis'); s=new_state(c)
        self.assertFalse(early_basis_trigger(s,'HYPE',snap(spot=9.55),T,c))
        self.assertFalse(early_basis_trigger(s,'HYPE',snap(),T+HOUR,c))
        self.assertFalse(early_basis_trigger(s,'HYPE',snap(spot=9.55),T+2*HOUR,c))
        self.assertTrue(early_basis_trigger(s,'HYPE',snap(spot=9.55),T+3*HOUR,c))

    def test_basis_exit_cooldown_and_hard_guard(self):
        c=cfg('basis'); s=new_state(c); tick(s,c,0)
        events=tick(s,c,1,{'HYPE':snap(spot=9.45)})
        self.assertFalse(s['halt'])
        self.assertFalse(s['positions'])
        self.assertTrue(any(k=='exit' and 'early basis protection' in d for k,a,d in events))
        tick(s,c,2)
        self.assertFalse(s['positions'])
        tick(s,c,25)
        self.assertIn('HYPE',s['positions'])
        events=tick(s,c,26,{'HYPE':snap(spot=8.5)})
        self.assertTrue(s['halt'])
        self.assertTrue(any(k=='exit' and 'basis blowout' in d for k,a,d in events))

    def test_idle_cash_interest_only_on_preceding_snapshot(self):
        c=cfg('idle'); s=new_state(c)
        signals={'HYPE':(0,0)}
        tick(s,c,0,signals=signals)
        self.assertEqual(s.get('idle_yield',0),0)
        self.assertEqual(s['idle_eligible_cash'],8500)
        tick(s,c,1,signals=signals)
        exp=8500*.05/(365*24)
        self.assertAlmostEqual(s['idle_yield'],exp)
        self.assertAlmostEqual(s['cash'],10000+exp)
        self.assertEqual(s['funding'],0)
        s['halt']=True
        tick(s,c,2,signals=signals)
        self.assertAlmostEqual(s['idle_yield'],exp)

    def test_idle_excludes_pending_and_reserve(self):
        c=cfg('idle',execution_mode='maker')
        s=new_state(c); m={'HYPE':snap()}
        tick(s,c,0,m)
        self.assertIn('HYPE',s['maker_orders'])
        self.assertAlmostEqual(s['idle_eligible_cash'],8500-pending_budget(s,m,c))
        self.assertAlmostEqual(free_excess_cash(s,m,c),s['idle_eligible_cash'])
        expected=s['idle_eligible_cash']*.05/(365*24)
        tick(s,c,1,m)
        self.assertAlmostEqual(s['idle_yield'],expected)
        self.assertIn('HYPE',s['positions'])

    def test_annotation(self):
        control=dict(metrics=dict(return_pct=1,capital=10000),curve=[10100],trades=[])
        other=dict(metrics=dict(return_pct=2,capital=10000),curve=[10200],
                   trades=[[T,'exit','BTC','rotate to ETH'],[T,'exit','HYPE','negative forward carry forecast']])
        annotate(dict(control=control,other=other),control)
        self.assertEqual(other['metrics']['delta_pp'],1)
        self.assertEqual(other['metrics']['rotations'],1)
        self.assertEqual(other['metrics']['early_exits'],1)
