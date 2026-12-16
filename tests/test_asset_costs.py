"""Asset attribution must not modify the accounting or execution path totals."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import backtest
from fundbot.config import Config, HOUR, DAY
from fundbot.engine import new_state, record_cost, step
from fundbot.reporting import per_asset_results, record_funding, weekly_summary, track_hour, initialize_asset_costs
from fundbot.control import execute_command
from test_engine import T, history, market
from test_maker import mkt


class AssetCostTests(unittest.TestCase):
    def test_explicit_maker_taker_attribution_and_no_double_impact(self):
        s=new_state(Config())
        record_cost(s,'BTC','maker',2.,-1.,.5,t=T)
        record_cost(s,'ETH','taker',3.,4.,1.,t=T+HOUR)
        self.assertEqual(s['asset_costs'],{
            'BTC':dict(fees=2.,shortfall=-1.5,impact=.5,fills=2),
            'ETH':dict(fees=3.,shortfall=3.,impact=1.,fills=2)})
        self.assertEqual(s['execution_costs']['maker']['shortfall'],-1.)
        self.assertEqual(s['execution_costs']['taker']['shortfall'],4.)
        self.assertEqual(s['cost'],8.)
        self.assertEqual(s['cost'],sum(v['fees']+v['shortfall']+v['impact'] for v in s['asset_costs'].values()))
        self.assertEqual(set(s['cost_buckets'][str(T)]),{'BTC'})

    def test_actual_mixed_maker_fills_fallback_entries_and_exits(self):
        cfg=Config(execution_mode='maker')
        s=new_state(cfg)
        def tick(i,finish=False):
            t=T+i*HOUR
            def candle(cross):
                m=market(); m['spot_candle']={'low':9.98 if cross else 9.99,'high':10.02 if cross else 10.01,'volume':100000}
                m['perp_candle']=m['spot_candle'].copy();return m
            markets={'BTC':candle(True),'ETH':candle(False)}
            step(s,cfg,t,markets,{a:history(t) for a in markets},
                 {a:{t:10} for a in markets},lambda *e:None,finish=finish)
        tick(0);self.assertEqual(s['asset_costs'],{})
        tick(1);self.assertEqual(set(s['asset_costs']),{'BTC'})
        self.assertGreater(s['asset_costs']['BTC']['impact'],0)
        self.assertEqual(s['asset_costs']['BTC']['fills'],2)
        for i in range(2,5):tick(i)
        self.assertEqual(set(s['asset_costs']),{'BTC','ETH'})
        self.assertEqual(s['asset_costs']['ETH']['fills'],2)
        self.assertGreater(s['asset_costs']['ETH']['impact'],0)
        tick(5,True)
        self.assertFalse(s['positions'])
        self.assertEqual(s['asset_costs']['BTC']['fills'],4)
        self.assertEqual(s['asset_costs']['ETH']['fills'],4)
        self.assertAlmostEqual(s['cost'],sum(v['fees']+v['shortfall']+v['impact'] for v in s['asset_costs'].values()),places=12)
        self.assertAlmostEqual(s['impact_cost'],sum(v['impact'] for v in s['asset_costs'].values()))
        self.assertEqual(set(s['execution_costs']),{'maker','taker'})

    def test_rotation_books_old_exit_and_new_entry_to_each_asset(self):
        from dataclasses import replace
        from test_engine import CFG
        cfg=replace(CFG,slots=1,min_hold_hours=0,confirm_hours=24,rotation_horizon_days=90)
        s=new_state(cfg)
        for i in range(26):
            t=T+i*HOUR
            hist={'HYPE':history(t,.00002),'NEAR':history(t,.00004 if i else .000001)}
            step(s,cfg,t,{a:market() for a in hist},hist,{a:{t:10} for a in hist},lambda *e:None)
        self.assertEqual(set(s['positions']),{'NEAR'})
        self.assertEqual(s['asset_costs']['HYPE']['fills'],4)
        self.assertEqual(s['asset_costs']['NEAR']['fills'],2)
        self.assertAlmostEqual(s['cost'],sum(r['total_cost'] for r in per_asset_results(s).values()))

    def test_paper_book_fill_and_operator_exit_have_no_impact(self):
        cfg=Config(execution_mode='taker')
        s=new_state(cfg)
        m=mkt();m['spot_candle']['volume']=100
        step(s,cfg,T,{'BTC':m},{'BTC':history(T)},{},lambda *e:None)
        execute_command(('EXIT','BTC'),s,cfg,{'BTC':m},T+1234,lambda *e:None)
        self.assertFalse(s['positions'])
        self.assertEqual(s['asset_costs']['BTC']['impact'],0)
        self.assertEqual(s['asset_costs']['BTC']['fills'],4)
        self.assertEqual(set(s['cost_buckets'][str(T+1234)]),{'BTC'})
        self.assertAlmostEqual(s['cost'],per_asset_results(s)['BTC']['total_cost'])

    def test_legacy_total_preserved_but_not_fabricated(self):
        s=new_state(Config());s.pop('asset_costs');s.pop('cost_buckets')
        s['cost']=12.
        initialize_asset_costs(s)
        record_cost(s,'BTC','taker',1.,2.,0.,t=T)
        self.assertEqual(s['unattributed_legacy_cost'],12.)
        self.assertEqual(s['cost'],15.)
        self.assertEqual(per_asset_results(s)['BTC']['total_cost'],3.)
        self.assertIn('Pre-upgrade costs not attributed to assets: $12.00',weekly_summary(s,T))

    def test_weekly_costs_net_and_cutoff_no_fills_clean(self):
        s=new_state(Config())
        record_funding(s,'BTC',T,10)
        record_funding(s,'ETH',T,2)
        record_cost(s,'BTC','maker',2.,-1.,0.,t=T)
        record_cost(s,'ETH','taker',1.,2.,0.,t=T+1000)
        record_cost(s,'BTC','taker',99.,99.,0.,t=T-7*DAY)
        msg=weekly_summary(s,T,cost_t=T+1000)
        self.assertIn('7d fees $2.00 | 7d shortfall $-1.00 | 7d net $+9.00',msg)
        self.assertIn('7d fees $1.00 | 7d shortfall $2.00 | 7d net $-1.00',msg)
        later=T+8*DAY
        track_hour(s,later)
        msg=weekly_summary(s,later)
        self.assertNotIn('7d fees',msg)
        self.assertNotIn('7d net',msg)
        self.assertEqual(s['cost_buckets'],{})
        self.assertIn('BTC',per_asset_results(s))

    def test_backtest_json_per_asset_strategy_benchmark_reconcile(self):
        assets=('BTC','ETH','HYPE')
        class FakeAPI:
            def markets(self):return {a:dict(spot_coin='@'+a,max_leverage=10) for a in assets}
            def candles(self,coin,warm,end):
                return {h:dict(close=10.,high=10.02,low=9.98,volume=10000000.) for h in range(warm+HOUR,end+1,HOUR)}
        def rates(s,api,name,warm,end):
            return [(h,.00003 if name!='ETH' else 0.) for h in range(warm+HOUR,end+1,HOUR)]
        original=os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            try:
                os.chdir(tmp)
                with patch.object(backtest,'ASSETS',assets),patch.object(backtest,'API',FakeAPI),patch.object(backtest,'now_hour',return_value=1000*HOUR),patch.object(backtest,'refresh',side_effect=rates),patch('sys.argv',['backtest.py','--days','1','--execution','maker','--margin-mode','shared','--benchmark','HYPE']),contextlib.redirect_stdout(io.StringIO()):
                    backtest.main()
                results=json.loads(Path('data/backtest.json').read_text())['results']
                self.assertEqual(set(results['strategy']['per_asset']),{'BTC','HYPE'})
                self.assertEqual(set(results['benchmark']['per_asset']),{'HYPE'})
                for label in ('strategy','benchmark'):
                    r=results[label]; rows=r['per_asset'].values()
                    self.assertAlmostEqual(r['funding'],sum(v['funding'] for v in rows))
                    self.assertAlmostEqual(r['estimated_cost'],sum(v['total_cost'] for v in rows))
                    self.assertAlmostEqual(r['impact_cost'],sum(v['impact'] for v in rows))
                    self.assertAlmostEqual(r['funding']-r['estimated_cost'],sum(v['net'] for v in rows))
            finally:
                os.chdir(original)
