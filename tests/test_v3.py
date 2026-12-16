import unittest,tempfile,logging
from pathlib import Path
from unittest.mock import patch
from fundbot.config import Config,HOUR
from fundbot.engine import new_state,step
from fundbot.market import liquid,API
from fundbot.store import Store
from fundbot.risk import risk_cycle
from fundbot.reader import snapshot
from live import round_down,dust_limit,poll_balances
from paper import attempt
from test_engine import T,history,market,run,CFG

class V3Tests(unittest.TestCase):
    def test_net_fee_rounding(self):
        self.assertEqual(round_down(9.993,2),9.99)
        self.assertEqual(round_down(.003987,4),.0039)
        self.assertLess(dust_limit(2,100),.001)
    def test_delayed_balance(self):
        data=iter([(0,0),(9.993,0),(9.993,0)])
        self.assertEqual(poll_balances(lambda:next(data),lambda s,p:s>9,interval=0),(9.993,0))
    def test_timeout(self):
        with self.assertRaises(RuntimeError):poll_balances(lambda:(0,0),lambda s,p:False,timeout=0)
    def test_unknown_oi_policy(self):
        m=market();m['oi']=None
        self.assertFalse(liquid(m,Config()));m['allow_unknown_oi']=True
        self.assertTrue(liquid(m,Config()));m['historical']=False
        self.assertFalse(liquid(m,Config()))
    def test_usd_volume(self):
        api=API();api.post=lambda p:[dict(t=0,c='0.01',h='.02',l='.005',v='100000')]
        self.assertEqual(api.candles('X',0,HOUR)[HOUR]['volume'],1000)
    def test_alternate_benchmark(self):
        s=new_state(CFG);step(s,CFG,T,{'ETH':market()},{},{},lambda *e:None,benchmark=True,benchmark_asset='ETH')
        self.assertIn('ETH',s['positions'])
    def test_risk_and_pending_settlements(self):
        class Fake:
            def markets(self):return {'HYPE':market(20)}
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'x.sqlite'; store=Store(path);s=new_state(CFG);run(s,T);q=s['positions']['HYPE']['units']
            with store.transaction():store.save(s)
            store.close();risk_cycle(path,CFG,api=Fake(),clock=T+HOUR+1000)
            store=Store(path);s=store.get();self.assertTrue(s['halt']);self.assertFalse(s['positions']);self.assertEqual(s['last'],T);self.assertEqual(len(s['pending_funding']),1)
            run(s,T+2*HOUR,20);self.assertAlmostEqual(s['funding'],q*20*.00002);self.assertFalse(s['pending_funding']);store.close()
    def test_dashboard_concurrent_read(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'x.sqlite';store=Store(path)
            with store.transaction():store.save({'value':1})
            with store.transaction():
                store.save({'value':2});row,_,_=snapshot(path);self.assertIn('1',row[0]);self.assertNotIn('2',row[0])
            self.assertIn('2',snapshot(path)[0][0]);store.close()
    def test_failure_escalation(self):
        log=logging.getLogger('test-failures');log.addHandler(logging.NullHandler())
        def fail():raise ValueError('test')
        with patch('paper.notify') as notify:
            self.assertEqual(attempt(fail,'Strategy',2,log),3);notify.assert_called_once()
            self.assertEqual(attempt(lambda:None,'Strategy',3,log),0)
