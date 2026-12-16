import unittest
from dataclasses import replace
from fundbot.config import Config, HOUR, DAY
from fundbot.engine import new_state, step, check_risk, recover_blocks
from test_engine import CFG, T, market, history, run

class AssetBlockTests(unittest.TestCase):
    def test_topup_targets_thirty(self):
        s=new_state(CFG);run(s,T);run(s,T+HOUR,13)
        self.assertAlmostEqual(s['positions']['HYPE']['margin_ratio'],.30)
    def test_block_does_not_halt_other_entries(self):
        s=new_state(CFG);run(s,T);s['cash']=0
        run(s,T+HOUR,13)
        self.assertEqual(s['entry_blocked'],{'HYPE'});self.assertFalse(s['halt'])
        # Give free capital and submit opportunities including a blocked asset.
        s['positions'].clear();s['cash']=CFG.capital
        t=T+2*HOUR
        step(s,CFG,t,{a:market() for a in ('HYPE','BTC')},{a:history(t) for a in ('HYPE','BTC')},{},lambda *e:None)
        self.assertEqual(set(s['positions']),{'BTC'})
    def test_recovery_requires_consecutive_hours(self):
        s=new_state(CFG);run(s,T);s['entry_blocked'].add('HYPE')
        m={'HYPE':market()}
        for t in (T+HOUR,T+3*HOUR,T+4*HOUR):
            recover_blocks(s,CFG,t,m,lambda *e:None)
            self.assertIn('HYPE',s['entry_blocked'])
        recover_blocks(s,CFG,T+5*HOUR,m,lambda *e:None)
        self.assertNotIn('HYPE',s['entry_blocked'])
    def test_blocked_rotation_and_pending_entry(self):
        cfg=replace(CFG,slots=1,min_hold_hours=0,confirm_hours=0)
        s=new_state(cfg);s['entry_blocked'].add('BTC')
        step(s,cfg,T,{'HYPE':market()},{'HYPE':history(T)},{},lambda *e:None)
        t=T+HOUR
        step(s,cfg,t,{'HYPE':market(),'BTC':market()},{'HYPE':history(t),'BTC':history(t,.0001)},{'HYPE':{t:10}},lambda *e:None)
        self.assertEqual(set(s['positions']),{'HYPE'})
        cfg=replace(cfg,execution_mode='maker')
        s=new_state(cfg);step(s,cfg,T,{'BTC':market()},{'BTC':history(T)},{},lambda *e:None)
        s['entry_blocked'].add('BTC')
        step(s,cfg,t,{'BTC':market()},{'BTC':history(t)},{},lambda *e:None)
        self.assertFalse(s['maker_orders']);self.assertFalse(s['positions'])

class RealizedFundingTests(unittest.TestCase):
    def test_seven_complete_days_excludes_today_and_older_days(self):
        from fundbot.engine import realized_funding_7d
        day=T//DAY*DAY
        p={'daily':{str(day-i*DAY):{'x':v} for i,v in [(0,100),(1,-3),(3,1),(7,-2),(8,100)]}}
        self.assertEqual(realized_funding_7d(p,T),-4)
    def test_negative_realized_exit_after_min_hold(self):
        for mature in (False,True):
            s=new_state(CFG);run(s,T);p=s['positions']['HYPE']
            p['entered']=T-(CFG.min_hold_hours*HOUR if mature else 0)
            p['daily']={str(T//DAY*DAY-DAY):{'x':-5}}
            events=[];t=T+HOUR
            step(s,CFG,t,{'HYPE':market()},{'HYPE':history(t)},{'HYPE':{t:10}},lambda *e:events.append(e))
            self.assertEqual(not s['positions'],mature)
            self.assertEqual(any('negative realized funding 7d' in e[2] for e in events),mature)
    def test_retains_ten_prior_days(self):
        s=new_state(CFG);run(s,T);p=s['positions']['HYPE'];day=T//DAY*DAY
        p['daily']={str(day-i*DAY):{'x':1} for i in range(1,12)}
        run(s,T+HOUR)
        self.assertIn(str(day-10*DAY),p['daily'])
        self.assertNotIn(str(day-11*DAY),p['daily'])

class SharedMarginTests(unittest.TestCase):
    def test_sizing_and_effective_ratio(self):
        from fundbot.engine import margin_ratio
        cfg=Config(execution_mode='taker')
        self.assertEqual(cfg.margin_mode,'shared')
        self.assertAlmostEqual(cfg.notional,cfg.allocation/(1+.20+cfg.spot_fee+cfg.perp_fee+2*cfg.max_slippage))
        s=new_state(cfg)
        step(s,cfg,T,{'HYPE':market()},{'HYPE':history(T)},{},lambda *e:None)
        p=s['positions']['HYPE'];q=p['units']
        self.assertAlmostEqual(p['margin'],q*p['entry_perp']*.20)
        self.assertAlmostEqual(margin_ratio(p,'shared',12,12),(q*12+p['margin']+q*(p['entry_perp']-12)-p['fees_paid'])/(q*12))
        self.assertAlmostEqual(margin_ratio(p,'isolated',12,12),(p['margin']+q*(p['entry_perp']-12))/(q*12))
    def test_mode_mismatch_and_legacy(self):
        from fundbot.engine import validate_margin_mode
        for s in (new_state(CFG),{'positions':{}}):
            with self.assertRaisesRegex(ValueError,'fresh database'): validate_margin_mode(s,Config())
            validate_margin_mode(s,CFG);self.assertEqual(s['margin_mode'],'isolated')
    def test_portfolio_guard_no_forced_exit(self):
        from fundbot.engine import portfolio_guard
        cfg=Config();s=new_state(cfg)
        s['cash']=0;s['positions']['X']=dict(units=1,entry_perp=10,entry_spot=10,margin=2,last_spot=10,last_mark=30)
        portfolio_guard(s,cfg,{},lambda *e:None)
        self.assertTrue(s['halt']);self.assertIn('X',s['positions'])
    def test_shared_spot_rise_avoids_isolated_breach(self):
        cfg=Config(execution_mode='taker');s=new_state(cfg)
        step(s,cfg,T,{'HYPE':market()},{'HYPE':history(T)},{},lambda *e:None)
        t=T+HOUR
        step(s,cfg,t,{'HYPE':market(20)},{'HYPE':history(t)},{'HYPE':{t:20}},lambda *e:None)
        self.assertFalse(s['halt']);self.assertIn('HYPE',s['positions'])

class DefaultExecutionTests(unittest.TestCase):
    def test_default_posts_instead_of_filling(self):
        cfg=Config();s=new_state(cfg)
        step(s,cfg,T,{'HYPE':market()},{'HYPE':history(T)},{},lambda *e:None)
        self.assertIn('HYPE',s['maker_orders']);self.assertFalse(s['positions'])
        with self.assertRaisesRegex(ValueError,'Pending maker orders'):
            step(s,replace(cfg,execution_mode='taker'),T+HOUR,{}, {},{},lambda *e:None)

class WeeklyTests(unittest.TestCase):
    def test_hourly_tracking_and_rolling_funding(self):
        from fundbot.reporting import track_hour,record_funding,weekly_summary
        s=new_state(CFG);s['last']=T;s['halt']=True;s['entry_blocked'].add('HYPE')
        record_funding(s,'HYPE',T-8*DAY,3);record_funding(s,'HYPE',T,2)
        track_hour(s,T+HOUR);s['last']=T+HOUR
        self.assertEqual(s['halted_seconds'],3600);self.assertEqual(s['blocked_seconds'],{'HYPE':3600})
        s['halt']=False;s['entry_blocked'].clear();track_hour(s,T+2*HOUR)
        self.assertEqual(s['halted_seconds'],3600)
        s['execution_costs']={'maker':{'total':1},'taker':{'total':2}}
        msg=weekly_summary(s,T+2*HOUR)
        self.assertIn('HYPE: $+2.00 | $+5.00 | 0.6%',msg)
        self.assertIn('Global engine halt: 0.6%',msg)
        self.assertIn('maker $1.00 | taker $2.00',msg)
    def test_weekly_schedule_and_command_and_heartbeat(self):
        import tempfile,os
        from pathlib import Path
        from unittest.mock import patch
        from fundbot.reporting import week_start
        from fundbot.control import TelegramControl,parse_command
        from fundbot.runner import paper_cycle
        from fundbot.risk import risk_cycle
        from test_control import FakeTelegram
        from test_telegram_updates import HourlyMarket
        from fundbot.store import Store
        monday=week_start(T)+7*DAY
        self.assertEqual(week_start(monday),monday)
        self.assertEqual(parse_command('weekly'),('WEEKLY',None))
        fake=FakeTelegram();control=TelegramControl(fake,fake.chat)
        with tempfile.TemporaryDirectory() as d,patch('fundbot.runner.ASSETS',('HYPE',)),patch('fundbot.runner.requests.get') as get,patch.dict(os.environ,{'FUNDBOT_HEARTBEAT_URL':'https://example.invalid/ping'}):
            path=Path(d)/'paper.db'
            for t in (monday-HOUR,monday,monday,monday+HOUR):
                paper_cycle(path,CFG,api=HourlyMarket(),clock=t,control=control)
            control.flush()
            self.assertEqual(sum(x.startswith('PAPER weekly') for x in fake.sent),2)
            self.assertEqual(get.call_count,3)
            fake.message('WEEKLY');control.poll_once()
            risk_cycle(path,CFG,api=HourlyMarket(),clock=monday+HOUR+1,control=control);control.flush()
            self.assertTrue(fake.sent[-1].startswith('PAPER weekly'))
            store=Store(path);self.assertEqual(store.get()['telegram_weekly_week'],monday);store.close()
            get.side_effect=RuntimeError('unavailable')
            paper_cycle(path,CFG,api=HourlyMarket(),clock=monday+2*HOUR,control=control)
            self.assertEqual(get.call_count,4)

class HistoricalImpactTests(unittest.TestCase):
    def test_participation_actual_fill_notional_and_cap(self):
        from fundbot.market import quote
        m=market();m['spot_candle']={'volume':100000}
        sp,pp=quote(m,20,True,CFG)
        self.assertAlmostEqual(sp/10-1,CFG.historical_slippage+.5*20*sp/100000)
        self.assertAlmostEqual(1-pp/10,CFG.historical_slippage+.5*20*pp/100000)
        m['spot_candle']['volume']=10
        self.assertAlmostEqual(quote(m,20,True,CFG)[0],10.06)
        self.assertAlmostEqual(quote(m,20,True,CFG)[1],9.94)
        for volume in (0,None):
            m['spot_candle']['volume']=volume
            self.assertAlmostEqual(quote(m,20,True,CFG)[0],10.01)
    def test_impact_charged_and_attributed_on_entry_and_exit(self):
        from fundbot.engine import equity
        m=market();m['spot_candle']={'volume':10000}
        s=new_state(CFG);step(s,CFG,T,{'HYPE':m},{'HYPE':history(T)},{},lambda *e:None)
        self.assertGreater(s['impact_cost'],0)
        self.assertAlmostEqual(CFG.capital-equity(s,{'HYPE':m}),s['cost'])
        first=s['impact_cost'];t=T+HOUR
        step(s,CFG,t,{'HYPE':m},{'HYPE':history(t)},{'HYPE':{t:10}},lambda *e:None,finish=True)
        self.assertGreater(s['impact_cost'],first)
        self.assertAlmostEqual(s['impact_cost'],s['execution_costs']['taker']['impact'])
        self.assertAlmostEqual(CFG.capital+s['funding']-s['cash'],s['cost'])
    def test_maker_limit_unchanged_impact_cash_debit(self):
        from fundbot.engine import equity
        cfg=replace(CFG,execution_mode='maker');s=new_state(cfg)
        m=market();m['spot_candle']={'volume':10000,'low':9,'high':11};m['perp_candle']={'low':9,'high':11}
        step(s,cfg,T,{'HYPE':m},{'HYPE':history(T)},{},lambda *e:None)
        limits=s['maker_orders']['HYPE']['limits'];t=T+HOUR
        step(s,cfg,t,{'HYPE':m},{'HYPE':history(t)},{},lambda *e:None)
        p=s['positions']['HYPE']
        self.assertEqual((p['entry_spot'],p['entry_perp']),limits)
        self.assertGreater(s['execution_costs']['maker']['impact'],0)
        self.assertAlmostEqual(cfg.capital-equity(s,{'HYPE':m}),s['cost'])
    def test_book_fills_never_charge_impact(self):
        from fundbot.market import historical_impact,quote
        from test_maker import mkt
        m=mkt();m['historical']=True;m['spot_candle']={'volume':1}
        self.assertEqual(historical_impact(m,1,*quote(m,1,True,CFG),'taker',CFG),0)
