import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fundbot.config import HOUR
from fundbot.control import HELP, TelegramControl, parse_command
from fundbot.engine import new_state, step
from fundbot.risk import risk_cycle
from fundbot.store import Store
from test_engine import CFG, T, history, market, run


class FakeTelegram:
    # Synthetic chat identity, never real credentials.
    def __init__(self):
        self.chat = 17
        self.updates_buffer = []
        self.sent = []
        self.next_id = 1

    def message(self, text, chat=None):
        self.updates_buffer.append(dict(update_id=self.next_id,
            message=dict(chat=dict(id=self.chat if chat is None else chat),text=text)))
        self.next_id += 1

    def updates(self, offset):
        return [u for u in self.updates_buffer if u['update_id'] >= offset]

    def send(self, text):
        self.sent.append(text)


class FakeMarket:
    def markets(self):
        return {'HYPE':market()}


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/'paper.sqlite'
        self.telegram=FakeTelegram()
        self.control=TelegramControl(self.telegram,self.telegram.chat)

    def seed(self, s):
        store=Store(self.path)
        with store.transaction(): store.save(s)
        store.close()

    def state(self):
        store=Store(self.path)
        try: return store.get()
        finally: store.close()

    def queue(self,*texts):
        for text in texts: self.telegram.message(text)
        self.control.poll_once()

    def tick(self):
        risk_cycle(self.path,CFG,api=FakeMarket(),clock=T+HOUR+1,control=self.control)
        self.control.flush()

    def test_parse(self):
        for text,expected in [(' status ',('STATUS',None)),('HaLt',('HALT',None)),
             ('resume',('RESUME',None)),('exit hype',('EXIT','HYPE')),
             ('EXIT  ALL',('EXIT','ALL')),('help',('HELP',None)),
             ('EXIT',('UNKNOWN',None)),('HALT now',('UNKNOWN',None))]:
            self.assertEqual(parse_command(text),expected)

    def test_disabled_without_env(self):
        with patch.dict(os.environ,{},clear=True):
            self.assertIsNone(TelegramControl.from_env())

    def test_wrong_chat_silent_and_queue_only(self):
        self.telegram.message('HALT', chat=999)
        self.telegram.message('STATUS')
        self.control.poll_once(); self.control.poll_once()
        self.assertEqual(self.control.pending(),[('STATUS',None)])
        self.assertFalse(self.telegram.sent)
        self.assertIsNone(self.state())
        self.tick()
        self.assertEqual(len(self.telegram.sent),1)
        self.assertIn('PAPER status',self.telegram.sent[0])
        self.assertFalse(self.state()['operator_halt'])

    def test_rollback_retains_queue_no_confirmation(self):
        self.queue('HALT')
        with patch.object(Store,'save',side_effect=RuntimeError('test rollback')):
            with self.assertRaises(RuntimeError): self.tick()
        self.assertEqual(self.control.pending(),[('HALT',None)])
        self.assertFalse(self.telegram.sent)
        self.assertIsNone(self.state())
        self.tick()
        self.assertTrue(self.state()['operator_halt'])
        self.assertFalse(self.control.pending())
        self.assertIn('Operator halt: ON',self.telegram.sent[-1])

    def test_halt_blocks_entries_resume_allows(self):
        self.queue('HALT');self.tick()
        s=self.state()
        run(s,T)
        self.assertFalse(s['positions'])
        self.seed(s);self.queue('RESUME');self.tick()
        s=self.state();run(s,T+HOUR)
        self.assertIn('HYPE',s['positions'])

    def test_resume_preserves_engine_halt(self):
        s=new_state(CFG);s['halt']=True;s['operator_halt']=True;self.seed(s)
        self.queue('resume');self.tick()
        self.assertTrue(self.state()['halt'])
        self.assertFalse(self.state()['operator_halt'])
        self.assertIn('Engine halt remains',self.telegram.sent[-1])
        s=self.state();run(s,T)
        self.assertFalse(s['positions'])

    def test_exit_pending_maker_under_both_halts(self):
        s=new_state(CFG);run(s,T);q=s['positions']['HYPE']['units']
        s['maker_orders']={'HYPE':{'opening':False}}
        s['operator_halt']=True;s['halt']=True;self.seed(s)
        self.queue('exit HYPE');self.tick()
        s=self.state()
        self.assertFalse(s['positions']);self.assertFalse(s['maker_orders'])
        self.assertEqual(s['pending_funding'],[dict(asset='HYPE',units=q,last_funding=T,through=T+HOUR)])
        self.assertIn('HYPE: closed at taker',self.telegram.sent[-1])
        self.assertTrue(s['halt']);self.assertTrue(s['operator_halt'])
        prior=s['funding'];run(s,T+HOUR)
        self.assertAlmostEqual(s['funding']-prior,q*10*.00002)

    def test_exit_nonheld_does_not_cancel_pending_entry(self):
        s=new_state(CFG);s['maker_orders']={'BTC':{'opening':True}};self.seed(s)
        self.queue('EXIT BTC');self.tick()
        self.assertEqual(self.state()['maker_orders'],s['maker_orders'])
        self.assertIn('no open position for BTC',self.telegram.sent[-1])

    def test_halt_cancels_pending_entries_only(self):
        s=new_state(CFG);s['maker_orders']={'BTC':{'opening':True},'HYPE':{'opening':False}};self.seed(s)
        self.queue('HALT');self.tick()
        self.assertEqual(self.state()['maker_orders'],{'HYPE':{'opening':False}})

    def test_exit_all_and_unknown_help(self):
        s=new_state(CFG);run(s,T);self.seed(s)
        self.queue('EXIT ALL','nonsense','HELP');self.tick()
        self.assertFalse(self.state()['positions'])
        self.assertEqual(len(self.telegram.sent),3)
        self.assertIn('HYPE: closed at taker',self.telegram.sent[0])
        self.assertIn(HELP,self.telegram.sent[1]);self.assertIn(HELP,self.telegram.sent[2])

    def test_stale_quote_does_not_consume_command(self):
        s=new_state(CFG);run(s,T);self.seed(s)
        self.queue('HALT')
        def changed():
            newer=self.state();newer['cash']+=1;self.seed(newer)
            return {'HYPE':market()}
        api=FakeMarket();api.markets=changed
        risk_cycle(self.path,CFG,api=api,clock=T+HOUR+1,control=self.control)
        self.control.flush()
        self.assertEqual(self.control.pending(),[('HALT',None)])
        self.assertFalse(self.telegram.sent)
        self.tick();self.assertTrue(self.state()['operator_halt'])
