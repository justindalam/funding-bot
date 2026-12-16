import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fundbot.config import HOUR
from fundbot.control import TelegramControl, major_event, send_major_events, summary_since_last
from fundbot.risk import risk_cycle
from fundbot.runner import paper_cycle
from fundbot.store import Store
from fundbot.engine import new_state
from test_control import FakeTelegram, FakeMarket
from test_engine import CFG, T, market, run


class HourlyMarket(FakeMarket):
    def history(self, asset, start, end):
        return [(h,.00002) for h in range(start,end+1,HOUR)]
    def candles(self, asset, start, end):
        return {h:{'close':10} for h in range(start+HOUR,end+1,HOUR)}


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/'paper.sqlite'
        self.telegram=FakeTelegram()
        self.control=TelegramControl(self.telegram,self.telegram.chat)

    def seed(self, s, events=()):
        store=Store(self.path)
        with store.transaction():
            store.save(s)
            for e in events: store.event(T,*e)
        store.close()

    def get_state(self):
        store=Store(self.path)
        try: return store.get()
        finally: store.close()

    def hour(self,t):
        with patch('fundbot.runner.ASSETS',('HYPE',)),patch('fundbot.runner.notify'):
            result=paper_cycle(self.path,CFG,api=HourlyMarket(),clock=t,control=self.control)
        self.control.flush()
        return result

    def test_hourly_content_and_no_duplicate_summary(self):
        s=self.hour(T)
        self.assertEqual(len(self.telegram.sent),2)
        msg=self.telegram.sent[0]
        for text in ('PAPER status','Cash:','Equity:','Total settled funding:',
                     'Engine halt: OFF','Operator halt: OFF','HYPE: margin','funding $',
                     'ENTRY HYPE:','Events since last hourly summary:'):
            self.assertIn(text,msg)
        self.assertGreater(s['telegram_summary_event_id'],0)
        self.hour(T)
        self.assertEqual(len(self.telegram.sent),2)
        self.hour(T+HOUR)
        self.assertEqual(len(self.telegram.sent),3)
        self.assertIn('Events since last hourly summary:\nNone',self.telegram.sent[-1])

    def test_status_same_summary_does_not_advance_cursor(self):
        s=self.hour(T);cursor=s['telegram_summary_event_id']
        store=Store(self.path)
        with store.transaction(): store.event(T,'margin','HYPE','Transferred simulated reserve')
        store.close()
        self.telegram.message('STATUS');self.control.poll_once()
        risk_cycle(self.path,CFG,api=FakeMarket(),clock=T+1,control=self.control)
        self.control.flush()
        self.assertEqual(self.get_state()['telegram_summary_event_id'],cursor)
        self.assertIn('MARGIN HYPE: Transferred simulated reserve',self.telegram.sent[-1])
        self.assertTrue(self.telegram.sent[-1].startswith('PAPER status'))
        self.hour(T+HOUR)
        self.assertIn('MARGIN HYPE: Transferred simulated reserve',self.telegram.sent[-1])
        self.assertGreater(self.get_state()['telegram_summary_event_id'],cursor)

    def test_maintenance_alert_immediate_after_commit(self):
        s=new_state(CFG);run(s,T);self.seed(s)
        api=FakeMarket();api.markets=lambda:{'HYPE':market(20)}
        risk_cycle(self.path,CFG,api=api,clock=T+1,control=self.control)
        self.assertTrue(self.get_state()['halt'])
        self.assertFalse(self.get_state()['positions'])
        self.control.flush()
        self.assertEqual(len(self.telegram.sent),1)
        self.assertIn('PAPER RISK',self.telegram.sent[0])
        self.assertIn('maintenance breach',self.telegram.sent[0])

    def test_immediate_event_selection(self):
        events=[('exit','HYPE','emergency margin exit; taker fill'),
                ('alert','HYPE','Modeled maintenance breach'),
                ('margin','BTC','Transferred 5.00 simulated reserve'),
                ('alert','BTC','Margin warning: insufficient reserve'),
                ('entry','BTC','normal fill'),('exit','BTC','operator exit'),
                ('alert','BTC','Negative settled funding: -0.01')]
        send_major_events(self.control,events);self.control.flush()
        self.assertEqual(len(self.telegram.sent),4)
        for text in ('emergency margin exit','maintenance breach','simulated reserve','insufficient reserve'):
            self.assertTrue(any(text in msg for msg in self.telegram.sent))

    def test_immediate_margin_topup_from_monitor(self):
        s=new_state(CFG);run(s,T);self.seed(s)
        api=FakeMarket();api.markets=lambda:{'HYPE':market(13)}
        risk_cycle(self.path,CFG,api=api,clock=T+1,control=self.control)
        self.control.flush()
        self.assertTrue(any('PAPER RISK | MARGIN HYPE' in msg for msg in self.telegram.sent))
        self.assertGreater(self.get_state()['positions']['HYPE']['margin'],s['positions']['HYPE']['margin'])

    def test_summary_events_bounded(self):
        s=new_state(CFG)
        self.seed(s,[('alert','HYPE','warning '+str(i)+'x'*200) for i in range(40)])
        store=Store(self.path)
        try: summary=summary_since_last(store,s,{})
        finally: store.close()
        self.assertIn('22 earlier events in local log',summary)
        self.assertLess(len(summary),4000)

    def test_failed_hourly_write_sends_nothing(self):
        with patch.object(Store,'save',side_effect=RuntimeError('rollback')):
            with self.assertRaises(RuntimeError): self.hour(T)
        self.control.flush()
        self.assertFalse(self.telegram.sent)
        self.assertIsNone(self.get_state())

    def test_emergency_exit_immediate_and_insufficient_reserve_warning(self):
        s=new_state(CFG);run(s,T);s['cash']=0;self.seed(s)
        api=FakeMarket();api.markets=lambda:{'HYPE':market(13)}
        risk_cycle(self.path,CFG,api=api,clock=T+1,control=self.control)
        self.control.flush()
        self.assertFalse(self.get_state()['halt'])
        self.assertIn('HYPE',self.get_state()['entry_blocked'])
        self.assertIn('HYPE',self.get_state()['positions'])
        self.assertTrue(any('Margin warning: insufficient reserve' in msg for msg in self.telegram.sent))
        api.markets=lambda:{'HYPE':market(14)}
        risk_cycle(self.path,CFG,api=api,clock=T+2,control=self.control)
        self.control.flush()
        self.assertFalse(self.get_state()['positions'])
        self.assertTrue(any('emergency margin exit' in msg for msg in self.telegram.sent))
