import unittest
from dataclasses import replace

from fundbot.config import Config, HOUR
from fundbot.engine import new_state
from test_engine import T
from test_variants import snap, tick

NEGATIVE = dict(apr24=-100, apr72=-80)


class RepricedExitTests(unittest.TestCase):
    def setup_exit(self, variant='exit_reprice'):
        c = replace(Config(dynamic_entry=True), variant=variant)
        s = new_state(c)
        tick(s, c, 0)
        tick(s, c, 1)
        self.assertIn('HYPE', s['positions'])
        tick(s, c, 2, {'HYPE': snap(funding_profile=NEGATIVE)})
        self.assertEqual(s['maker_orders']['HYPE']['reason'], 'negative forward carry forecast')
        return c, s

    def test_reprices_after_failed_hour_and_fills_only_later(self):
        c, s = self.setup_exit()
        old = s['maker_orders']['HYPE'].copy()
        m = snap(12, 12, funding_profile=NEGATIVE)
        events = tick(s, c, 3, {'HYPE': m})
        self.assertIn('HYPE', s['positions'])
        order = s['maker_orders']['HYPE']
        self.assertEqual(order['posted'], old['posted'])
        self.assertEqual(order['observed_at'], T+3*HOUR)
        self.assertAlmostEqual(order['limits'][0], 12.012)
        self.assertAlmostEqual(order['limits'][1], 11.988)
        self.assertTrue(any(k=='reprice' for k,a,d in events))
        events = tick(s, c, 4, {'HYPE': m}, rate=-.0001)
        self.assertNotIn('HYPE', s['positions'])
        self.assertTrue(any(k=='exit' and 'maker fill' in d for k,a,d in events))
        self.assertTrue(any(k=='funding' and d.startswith('-') for k,a,d in events))

    def test_original_exit_does_not_reprice(self):
        c, s = self.setup_exit('exit')
        old = s['maker_orders']['HYPE'].copy()
        events = tick(s, c, 3, {'HYPE': snap(12, 12, funding_profile=NEGATIVE)})
        self.assertEqual(s['maker_orders']['HYPE'], old)
        self.assertFalse(any(k=='reprice' for k,a,d in events))

    def test_no_fill_preserves_original_timeout_and_taker_cost_path(self):
        c, s = self.setup_exit()
        original = s['maker_orders']['HYPE']['posted']
        m = snap(10, 10, spot_candle=dict(volume=1e8, high=10, low=10),
                 perp_candle=dict(volume=1e8, high=10, low=10), funding_profile=NEGATIVE)
        for i in (3, 4, 5):
            tick(s, c, i, {'HYPE': m})
            self.assertEqual(s['maker_orders']['HYPE']['posted'], original)
        events = tick(s, c, 6, {'HYPE': m})
        self.assertNotIn('HYPE', s['positions'])
        self.assertNotIn('HYPE', s['maker_orders'])
        self.assertTrue(any(k=='exit' and 'taker fill' in d for k,a,d in events))
        self.assertGreater(s['execution_costs']['taker']['fees'], 0)

    def test_risk_exit_overrides_pending_order(self):
        c, s = self.setup_exit()
        events = tick(s, c, 3, {'HYPE': snap(8.5, 10, funding_profile=NEGATIVE)})
        self.assertNotIn('HYPE', s['positions'])
        self.assertNotIn('HYPE', s['maker_orders'])
        self.assertTrue(s['halt'])
        self.assertTrue(any(k=='exit' and 'basis blowout; taker fill' in d for k,a,d in events))

    def test_ordinary_exit_does_not_reprice(self):
        c = replace(Config(dynamic_entry=True), variant='exit_reprice', min_hold_hours=1)
        s = new_state(c)
        tick(s,c,0)
        tick(s,c,1)
        tick(s,c,2,signals={'HYPE':(4,4)})
        old=s['maker_orders']['HYPE'].copy()
        self.assertEqual(old['reason'], 'funding below exit threshold')
        tick(s,c,3,{'HYPE':snap(12,12)}, signals={'HYPE':(4,4)})
        self.assertEqual(s['maker_orders']['HYPE'],old)

    def test_requires_maker_and_historical_mode(self):
        with self.assertRaisesRegex(ValueError,'maker execution'):
            Config(dynamic_entry=True, variant='exit_reprice', execution_mode='taker')
        c=replace(Config(dynamic_entry=True),variant='exit_reprice')
        with self.assertRaisesRegex(ValueError,'historical'):
            tick(new_state(c),c,0,{'HYPE':snap(historical=False)})

    def test_tight_historical_quote_requires_later_cross_and_books_unchanged(self):
        from fundbot.variants import forward_maker_quote
        from fundbot.market import maker_quote
        c = replace(Config(dynamic_entry=True), variant='exit_reprice', exit_maker_offset_bps=2)
        s = new_state(c)
        tick(s, c, 0)
        tick(s, c, 1)
        narrow = snap(10, 10, funding_profile=NEGATIVE,
                      spot_candle=dict(volume=1e8,high=10.004,low=9.996),
                      perp_candle=dict(volume=1e8,high=10.004,low=9.996))
        tick(s, c, 2, {'HYPE': narrow})
        order=s['maker_orders']['HYPE']
        self.assertAlmostEqual(order['limits'][0],10.002)
        self.assertAlmostEqual(order['limits'][1],9.998)
        self.assertIn('HYPE',s['positions'])
        events=tick(s,c,3,{'HYPE':narrow})
        self.assertTrue(any(k=='exit' and 'maker fill' in d for k,a,d in events))
        self.assertNotIn('HYPE',s['positions'])
        book=[[{'px':'9.99','sz':'100000'}],[{'px':'10.01','sz':'100000'}]]
        m=snap(books=(book,book))
        self.assertEqual(forward_maker_quote(m,200,c), maker_quote(m,200,False,c))
        with self.assertRaises(ValueError): replace(c,exit_maker_offset_bps=0)
        with self.assertRaises(ValueError): replace(c,variant='exit')
