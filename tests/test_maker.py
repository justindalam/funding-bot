import unittest,tempfile
from pathlib import Path
from dataclasses import replace
from unittest.mock import Mock, patch
from fundbot.config import Config, HOUR
from fundbot.engine import new_state, step, equity
from fundbot.market import maker_quote, maker_fill
from fundbot.runner import paper_cycle
from fundbot.store import Store
from live import maker_order, open_pair, poll_balances
from test_engine import T, history, market

BOOK=[[{'px':'9.99','sz':'10000'}],[{'px':'10.01','sz':'10000'}]]

def mkt(cross=False):
    m=market(); m.update(books=(BOOK,BOOK), historical=False,
        spot_candle={'low':9.98 if cross else 9.99,'high':10.02 if cross else 10.01},
        perp_candle={'low':9.98 if cross else 9.99,'high':10.02 if cross else 10.01})
    return m

class MakerEngineTests(unittest.TestCase):
    def setUp(self):
        self.cfg=Config(execution_mode='maker',margin_mode='isolated');self.s=new_state(self.cfg);self.events=[]
    def tick(self,i,m=None,rate=.00002,finish=False):
        t=T+i*HOUR; m=m if m is not None else mkt()
        step(self.s,self.cfg,t,{'HYPE':m},{'HYPE':history(t,rate)},
             {'HYPE':{h:10 for h in range(T,t+HOUR,HOUR)}},lambda *e:self.events.append(e),finish=finish)
    def test_maker_post_and_later_cross(self):
        self.tick(0,mkt(True));self.assertFalse(self.s['positions']);self.assertEqual(self.s['cash'],self.cfg.capital)
        self.assertEqual(self.s['maker_orders']['HYPE']['limits'],(9.99,10.01))
        self.tick(1,mkt(True));p=self.s['positions']['HYPE'];self.assertEqual(p['entry_spot'],9.99);self.assertEqual(p['entry_perp'],10.01)
        self.assertEqual(p['entered'],T+HOUR);self.assertEqual(self.s['funding'],0)
        self.assertAlmostEqual(self.s['execution_costs']['maker']['fees'],p['units']*(9.99*self.cfg.spot_maker_fee+10.01*self.cfg.perp_maker_fee))
        self.assertAlmostEqual(self.s['cost'],self.s['execution_costs']['maker']['total']);self.assertAlmostEqual(p['margin'],p['units']*10.01/self.cfg.leverage)
        self.tick(2);self.assertGreater(self.s['funding'],0)
    def test_timeout_walk_and_fee_attribution(self):
        self.tick(0)
        for i in range(1,4):self.tick(i);self.assertFalse(self.s['positions'])
        self.tick(4);p=self.s['positions']['HYPE'];self.assertEqual(p['entry_spot'],10.01);self.assertEqual(p['entry_perp'],9.99)
        self.assertNotIn('maker',self.s['execution_costs']);self.assertAlmostEqual(self.s['execution_costs']['taker']['fees'],p['units']*(10.01*self.cfg.spot_fee+9.99*self.cfg.perp_fee))
        self.assertGreater(self.s['execution_costs']['taker']['fees'],p['units']*(9.99*self.cfg.spot_maker_fee+10.01*self.cfg.perp_maker_fee))
    def test_never_fills_no_fallback_depth(self):
        self.tick(0)
        for i in range(1,4):self.tick(i)
        m=mkt();m['books']=([[{'px':'9.99','sz':'1'}],[{'px':'10.01','sz':'1'}]],BOOK)
        self.tick(4,m);self.assertFalse(self.s['positions']);self.assertFalse(self.s['maker_orders']);self.assertEqual(self.s['cash'],self.cfg.capital);self.assertEqual(self.s['cost'],0)
        self.assertTrue(any(e[0]=='cancel' and 'fallback unavailable' in e[2] for e in self.events))
    def test_touch_and_one_leg_cross_not_enough(self):
        self.tick(0);m=mkt();m['spot_candle']['low']=9.98;self.tick(1,m);self.assertFalse(self.s['positions']);self.tick(2);self.assertFalse(self.s['positions'])
    def test_no_prepost_candle_and_no_late_fill(self):
        m=mkt(True);o={'posted':T,'observed_at':T+1000,'opening':True,'units':10,'limits':(9.99,10.01)}
        self.assertIsNone(maker_fill(o,m,T+HOUR,self.cfg));self.assertEqual(maker_fill(o,m,T+2*HOUR,self.cfg)[2],'maker')
        self.assertEqual(maker_fill(o,m,T+5*HOUR,self.cfg)[2],'taker')
    def test_maker_exit_and_mixed_cost_total(self):
        self.cfg=replace(self.cfg,min_hold_hours=0);self.tick(0);self.tick(1,mkt(True));q=self.s['positions']['HYPE']['units']
        self.tick(2,rate=.000001);self.assertIn('HYPE',self.s['positions']);self.assertFalse(self.s['maker_orders']['HYPE']['opening'])
        self.assertEqual(self.s['maker_orders']['HYPE']['limits'],(10.01,9.99));self.tick(3,mkt(True),rate=.000001)
        self.assertFalse(self.s['positions']);self.assertEqual(self.s['execution_costs']['maker']['fills'],4)
        self.tick(4);self.tick(5,mkt(True));self.tick(6,finish=True)
        self.assertFalse(self.s['positions']);self.assertEqual(self.s['execution_costs']['taker']['fills'],2)
        self.assertAlmostEqual(self.s['cost'],sum(v['total'] for v in self.s['execution_costs'].values()))
    def test_halt_cancels_pending_entry(self):
        self.tick(0);self.s['halt']=True;self.tick(1,mkt(True));self.assertFalse(self.s['maker_orders']);self.assertFalse(self.s['positions'])
    def test_slot_reservation(self):
        cfg=replace(self.cfg,slots=1);s=new_state(cfg)
        step(s,cfg,T,{'HYPE':mkt(),'BTC':mkt()},{'HYPE':history(T),'BTC':history(T)},{},lambda *e:None)
        self.assertEqual(len(s['maker_orders']),1)
    def test_historical_proxy(self):
        m=market();sp,pp=maker_quote(m,10,True,self.cfg);self.assertAlmostEqual(sp,9.99);self.assertAlmostEqual(pp,10.01)
    def test_default_is_maker(self):
        self.assertEqual(Config().execution_mode,'maker')
    def test_risk_exit_bypasses_pending_maker(self):
        self.cfg=replace(self.cfg,min_hold_hours=0);self.tick(0);self.tick(1,mkt(True));self.tick(2,rate=.000001)
        self.assertIn('HYPE',self.s['maker_orders']);m=mkt();m['mark']=20;self.tick(3,m,rate=.000001)
        self.assertTrue(self.s['halt']);self.assertFalse(self.s['positions']);self.assertFalse(self.s['maker_orders'])

    def test_delayed_fill_checks_current_isolated_margin(self):
        self.tick(0);m=mkt(True);m['mark']=20;self.tick(1,m)
        self.assertTrue(self.s['halt']);self.assertFalse(self.s['positions']);self.assertFalse(self.s['maker_orders'])
    def test_runner_persists_alias_order_and_uses_aliased_candles(self):
        class Fake:
            def __init__(self):self.candle_calls=[];self.book_calls=[]
            def markets(self):
                m=mkt();m.pop('books');m.pop('spot_candle');m.pop('perp_candle');m.update(spot_coin='@142',spot_decimals=3,perp_decimals=3)
                return {'BTC':m}
            def history(self,a,start,end):return [(h,.00002) for h in range(start,end+1,HOUR)]
            def book(self,coin):self.book_calls.append(coin);return BOOK
            def candles(self,coin,start,end):
                self.candle_calls.append(coin);return {end:{'low':9.98,'high':10.02,'close':10,'volume':1e6}}
        with tempfile.TemporaryDirectory() as d, patch('fundbot.runner.ASSETS',('BTC',)), patch('fundbot.runner.notify'):
            path=Path(d)/'paper.sqlite';api=Fake()
            s=paper_cycle(path,self.cfg,api=api,clock=T);self.assertIn('BTC',s['maker_orders']);self.assertFalse(s['positions'])
            s=paper_cycle(path,self.cfg,api=api,clock=T+HOUR);self.assertIn('BTC',s['positions']);self.assertFalse(s['maker_orders'])
            self.assertIn('@142',api.book_calls);self.assertIn('@142',api.candle_calls);self.assertIn('BTC',api.candle_calls)
            store=Store(path);self.assertIn('maker',store.get()['execution_costs']);store.close()


def response(status):return {'status':'ok','response':{'data':{'statuses':[status]}}}
def order_status(oid,status,orig,left):return {'status':'order','order':{'status':status,'order':{'oid':oid,'origSz':str(orig),'sz':str(left)}}}

class TestnetMakerTests(unittest.TestCase):
    def test_full_resting_fill(self):
        ex=Mock();info=Mock();ex.order.return_value=response({'resting':{'oid':1}});info.query_order_by_oid.side_effect=[order_status(1,'open',10,10),order_status(1,'filled',10,0)]
        self.assertEqual(maker_order(ex,info,'addr','BTC',False,10,BOOK,interval=0),10)
        ex.order.assert_called_once_with('BTC',False,10,10.01,{'limit':{'tif':'Alo'}},reduce_only=False);ex.cancel.assert_not_called()
    def test_timeout_cancel_partial(self):
        ex=Mock();info=Mock();ex.order.return_value=response({'resting':{'oid':1}});info.query_order_by_oid.side_effect=[order_status(1,'open',10,4),order_status(1,'canceled',10,4)]
        self.assertEqual(maker_order(ex,info,'addr','@142',True,10,BOOK,timeout=0),6);ex.cancel.assert_called_once_with('@142',1)
    def test_timeout_cancel_zero(self):
        ex=Mock();info=Mock();ex.order.return_value=response({'resting':{'oid':1}});info.query_order_by_oid.side_effect=[order_status(1,'open',10,10),order_status(1,'canceled',10,10)]
        self.assertEqual(maker_order(ex,info,'addr','@142',True,10,BOOK,timeout=0),0);ex.cancel.assert_called_once()
    def test_unknown_status_fails_closed(self):
        ex=Mock();info=Mock();ex.order.return_value=response({'resting':{'oid':1}});info.query_order_by_oid.return_value={'status':'unknownOid'}
        with self.assertRaises(RuntimeError):maker_order(ex,info,'addr','BTC',False,10,BOOK,timeout=0)
        ex.cancel.assert_called_once()
    def test_partial_net_spot_hedged_and_reconciled(self):
        ex=Mock();info=Mock();api=Mock();api.book.return_value=BOOK
        ex.order.side_effect=[response({'resting':{'oid':1}}),response({'filled':{'totalSz':'5.99'}})]
        info.query_order_by_oid.side_effect=[order_status(1,'open',10,4),order_status(1,'canceled',10,4)]
        read=Mock(side_effect=[(5.996,0),(5.996,0),(5.996,-5.99),(5.996,-5.99)])
        # No real waiting or network; force timeout of first order to test cancel and net sizing.
        from live import maker_order as actual
        with patch('live.maker_order',side_effect=lambda *a,**kw:actual(*a,**kw,timeout=0,interval=0)),patch('live.time.sleep'):
            expected=open_pair(ex,info,'addr',api,'BTC',{'spot_coin':'@142','spot_decimals':2},10,0,2,.0061,read,Config(),'maker')
        self.assertEqual(expected,5.99);self.assertEqual(ex.order.call_args_list[1].args[2],5.99);ex.cancel.assert_called_once_with('@142',1);ex.market_open.assert_not_called()
    def test_immediate_partial_without_oid_is_ambiguous(self):
        ex=Mock();info=Mock();ex.order.return_value=response({'filled':{'totalSz':'2'}})
        with self.assertRaises(RuntimeError):maker_order(ex,info,'addr','BTC',False,10,BOOK,timeout=0)
    def test_immediate_partial_with_oid_is_canceled(self):
        ex=Mock();info=Mock();ex.order.return_value=response({'filled':{'totalSz':'2','oid':7}})
        info.query_order_by_oid.side_effect=[order_status(7,'open',10,8),order_status(7,'canceled',10,8)]
        self.assertEqual(maker_order(ex,info,'addr','BTC',False,10,BOOK,timeout=0),2);ex.cancel.assert_called_once_with('BTC',7)
    def test_partial_short_compensates_excess_spot_at_taker(self):
        ex=Mock();info=Mock();api=Mock();api.book.return_value=BOOK
        ex.order.side_effect=[response({'filled':{'totalSz':'10'}}),response({'resting':{'oid':2}})]
        info.query_order_by_oid.side_effect=[order_status(2,'open',9.99,3.99),order_status(2,'canceled',9.99,3.99)]
        ex.market_open.return_value=response({'filled':{'totalSz':'3.99'}})
        read=Mock(side_effect=[(9.99,0),(9.99,0),(9.99,-6),(9.99,-6)])
        from live import maker_order as actual
        with patch('live.maker_order',side_effect=lambda *a,**kw:actual(*a,**kw,timeout=0,interval=0)),patch('live.time.sleep'):
            expected=open_pair(ex,info,'addr',api,'BTC',{'spot_coin':'@142','spot_decimals':2},10,0,2,.005,read,Config(),'maker')
        self.assertAlmostEqual(expected,6);ex.cancel.assert_called_once_with('BTC',2);ex.market_open.assert_called_once_with('@142',False,3.99,slippage=Config().max_slippage)
