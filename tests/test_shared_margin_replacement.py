"""Explicit acceptance regressions for the shared-margin replacement."""
import unittest
from fundbot.config import Config, HOUR
from fundbot.engine import new_state, step, margin_ratio, check_risk, equity, validate_margin_mode
from test_engine import T, market, history


class SharedMarginReplacementTests(unittest.TestCase):
    def setUp(self):
        self.cfg = Config(execution_mode='taker')
        self.state = new_state(self.cfg)
        self.events = []
        self.emit = lambda *e: self.events.append(e)
        self.tick(T, market())

    def tick(self, t, m, rate=.00002):
        step(self.state, self.cfg, t, {'HYPE': m},
             {'HYPE': history(t, rate)}, {'HYPE': {h: m['mark'] for h in range(T,t+HOUR,HOUR)}},
             self.emit)

    def assert_healthy(self, ratio):
        self.assertIn('HYPE', self.state['positions'])
        self.assertAlmostEqual(self.state['positions']['HYPE']['margin_ratio'], ratio, delta=.01)
        self.assertFalse(self.state['halt'])
        self.assertNotIn('HYPE', self.state['entry_blocked'])
        self.assertFalse(any(e[0] in ('margin','exit','alert') for e in self.events), self.events)

    def test_required_entry_ratio_1_20_no_warning_no_block(self):
        self.assert_healthy(1.20)
        p=self.state['positions']['HYPE']; q=p['units']
        self.assertAlmostEqual(p['fees_paid'], q*(p['entry_spot']*self.cfg.spot_fee+p['entry_perp']*self.cfg.perp_fee))
        # Confirm exact fee deduction and the account equity cash debit only once.
        expected = (q*10 + p['margin'] + q*(p['entry_perp']-10)-p['fees_paid'])/(q*10)
        self.assertAlmostEqual(p['margin_ratio'],expected)
        self.assertAlmostEqual(equity(self.state,{'HYPE':market()}),self.cfg.capital-self.state['cost'])

    def test_required_both_legs_down_50pct_ratio_2_40_no_exit(self):
        self.tick(T+HOUR,market(5))
        self.assert_healthy(2.40)

    def test_required_both_legs_up_100pct_ratio_0_60_no_exit(self):
        self.tick(T+HOUR,market(20))
        self.assert_healthy(.60)

    def test_required_spot_down_15pct_perp_flat_basis_blowout(self):
        m=market(); m['spot']=8.5
        self.tick(T+HOUR,m)
        self.assertNotIn('HYPE',self.state['positions'])
        self.assertTrue(self.state['halt'])
        self.assertTrue(any(e[0]=='exit' and e[1]=='HYPE' and 'basis blowout' in e[2] for e in self.events))
        from fundbot.control import major_event
        self.assertTrue(any(major_event(*e) for e in self.events if e[0]=='exit'))

    def test_required_shared_topup_restores_ratio_0_40(self):
        # Both legs appreciate together until effective margin drops below 25%.
        # Matching prices avoid triggering the separate basis guard.
        m=market(60); p=self.state['positions']['HYPE']; q=p['units']
        self.assertLess(margin_ratio(p,'shared',60,60),.25)
        self.assertGreater(margin_ratio(p,'shared',60,60),.15)
        before_cash=self.state['cash']; before_margin=p['margin']
        check_risk(self.state,self.cfg,{'HYPE':m},self.emit,lambda *args:self.fail('Unexpected exit'),set())
        self.assertAlmostEqual(p['margin_ratio'],.40)
        self.assertAlmostEqual(p['margin']-before_margin,before_cash-self.state['cash'])
        self.assertAlmostEqual(margin_ratio(p,'shared',60,60),.40)
        self.assertFalse(self.state['halt'])
        self.assertNotIn('HYPE',self.state['entry_blocked'])

    def test_shared_basis_guard_upside_and_exact_boundary(self):
        for spot in (9.,11.):
            m=market();m['spot']=spot
            check_risk(self.state,self.cfg,{'HYPE':m},self.emit,lambda *args:self.fail('Boundary is not a blowout'),set())
        m=market();m['spot']=11.01
        self.tick(T+HOUR,m)
        self.assertNotIn('HYPE',self.state['positions'])
        self.assertTrue(any(e[0]=='exit' and 'basis blowout' in e[2] for e in self.events))

    def test_funding_counted_once_in_effective_margin(self):
        p=self.state['positions']['HYPE']; q=p['units']; initial=p['margin_ratio']
        self.tick(T+HOUR,market(),rate=.0002)
        self.assertAlmostEqual(p['funding'],q*10*.0002)
        self.assertAlmostEqual(p['margin_ratio'],initial+.0002)

    def test_legacy_open_shared_state_requires_fresh_database(self):
        del self.state['positions']['HYPE']['fees_paid']
        with self.assertRaisesRegex(ValueError,'fresh database'):
            validate_margin_mode(self.state,self.cfg)

    def test_telegram_summary_uses_corrected_ratio(self):
        from fundbot.control import state_summary
        p=self.state['positions']['HYPE']
        ratio=margin_ratio(p,'shared',5,5)
        self.assertAlmostEqual(ratio,2.40,delta=.01)
        self.assertIn(f'HYPE: margin {ratio:.1%}',state_summary(self.state,{'HYPE':market(5)}))

    def test_shared_block_recovery_uses_40pct_target(self):
        from fundbot.engine import recover_blocks
        self.state['entry_blocked'].add('HYPE')
        p=self.state['positions']['HYPE']
        p['margin_ratio']=.35
        for i in range(1,4):
            recover_blocks(self.state,self.cfg,T+i*HOUR,{'HYPE':market()},self.emit)
        self.assertIn('HYPE',self.state['entry_blocked'])
        p['margin_ratio']=.40
        for i in range(4,7):
            recover_blocks(self.state,self.cfg,T+i*HOUR,{'HYPE':market()},self.emit)
        self.assertNotIn('HYPE',self.state['entry_blocked'])
