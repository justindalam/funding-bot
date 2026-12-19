"""V6: paper wiring, spot-first live paper execution, IOC residual handling, fill rule."""
import json, tempfile, unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import paper
from fundbot import hedge
from fundbot.config import Config, HOUR
from fundbot.engine import new_state
from fundbot.executor import Executor, reconcile, order_id
from fundbot.runner import paper_cycle
from fundbot.store import Store
from fundbot.control import execute_command
from test_engine import T, market

CFG = Config(dynamic_entry=True, variant='portfolio', max_asset_share=.75, exit_maker_offset_bps=5,
             idle_yield_apr=0., spot_first=True, paper_live_execution=True)
S = 1000  # one second in ms


def book(bid, ask, bsz=1e6, asz=1e6):
    return [[{'px': str(bid), 'sz': str(bsz), 'n': 1}], [{'px': str(ask), 'sz': str(asz), 'n': 1}]]


def entry_event(qty=100., perp=(10., 10.01), cfg=CFG, t=T):
    return hedge.start('e1', 'HYPE', True, qty, 10., t, t, book(*perp), book(9.99, 10.01), cfg)


def exit_event(qty=100., perp=(9.99, 10.), cfg=CFG, t=T):
    return hedge.start('x1', 'HYPE', False, qty, 10.01, t, t, book(*perp), book(9.99, 10.01), cfg)


class HedgeStateMachine(unittest.TestCase):
    def test_entry_ioc_zero_fill_then_retry_fills(self):
        ev = entry_event()                               # touch seen at fill: bid 10.00
        a = hedge.next_action(ev, T, CFG); self.assertEqual(a, ('ioc', 2.))
        hedge.apply_ioc(ev, T, book(9.9, 9.92), 2., CFG)   # market fell before arrival: misses
        self.assertEqual(ev['hedged'], 0); self.assertEqual(ev['status'], hedge.WORKING)
        self.assertIsNone(hedge.next_action(ev, T + 1 * S, CFG))  # waits for retry interval
        a = hedge.next_action(ev, T + 2 * S, CFG); self.assertEqual(a, ('ioc', 5.))
        hedge.apply_ioc(ev, T + 2 * S, book(9.9, 9.92), 5., CFG)
        self.assertEqual(ev['status'], hedge.MATCHED); self.assertAlmostEqual(ev['hedged'], 100)
        self.assertAlmostEqual(hedge.hedge_vwap(ev), 9.9)

    def test_entry_partial_fill_retries_residual_only(self):
        ev = entry_event()
        hedge.apply_ioc(ev, T, book(10., 10.01, bsz=40), 2., CFG)
        self.assertAlmostEqual(ev['hedged'], 40); self.assertAlmostEqual(hedge.residual(ev), 60)
        hedge.apply_ioc(ev, T + 2 * S, book(10., 10.01, bsz=1e6), 5., CFG)
        self.assertAlmostEqual(ev['attempts'][1]['qty'], 60)   # residual only
        self.assertEqual(ev['status'], hedge.MATCHED); self.assertAlmostEqual(ev['hedged'], 100)

    def test_offsets_widen_then_hold_at_cap(self):
        ev = entry_event()
        seen = []
        for i in range(8):
            t = T + 2 * S * i
            seen.append(hedge.next_action(ev, t, CFG)[1]); hedge.apply_ioc(ev, t, book(9., 9.02), seen[-1], CFG)
            ev['ref_touch'] = 10.   # keep the market away so every attempt misses
        self.assertEqual(seen, [2, 5, 10, 20, 30, 30, 30, 30])
        self.assertLessEqual(max(a['offset_bps'] for a in ev['attempts']), CFG.max_slippage * 1e4)

    def test_entry_deadline_compensation_restores_matched_pair(self):
        ev = entry_event()
        hedge.apply_ioc(ev, T, book(10., 10.01, bsz=70), 2., CFG)
        dl = ev['deadline']; self.assertEqual(dl, T + 60 * S)
        self.assertEqual(hedge.next_action(ev, dl, CFG)[0], 'compensate')
        hedge.apply_compensation(ev, dl, book(10., 10.01), book(9.99, 10.01), CFG)
        self.assertEqual(ev['status'], hedge.MATCHED)
        self.assertEqual(ev['comp']['leg'], 'spot'); self.assertEqual(ev['comp']['side'], 'sell')
        self.assertAlmostEqual(ev['comp']['filled'], 30); self.assertAlmostEqual(hedge.matched(ev), 70)
        self.assertAlmostEqual(hedge.residual(ev), 0)

    def test_entry_partial_compensation_halts(self):
        ev = entry_event()
        hedge.apply_ioc(ev, T, book(10., 10.01, bsz=70), 2., CFG)
        hedge.apply_compensation(ev, ev['deadline'], book(10., 10.01), book(9.99, 10.01, bsz=10), CFG)
        self.assertEqual(ev['status'], hedge.HALTED); self.assertIn('partial compensation', ev['halt_reason'])
        self.assertIsNone(hedge.next_action(ev, ev['deadline'] + S, CFG))  # never blind-retried

    def test_exit_zero_then_retry_and_partial_then_retry(self):
        ev = exit_event()                                # buys perp back; touch seen ask 10.00
        hedge.apply_ioc(ev, T, book(10.08, 10.1), 2., CFG)
        self.assertEqual(ev['hedged'], 0)
        hedge.apply_ioc(ev, T + 2 * S, book(10.08, 10.1, asz=30), 5., CFG)
        self.assertAlmostEqual(ev['hedged'], 30)
        hedge.apply_ioc(ev, T + 4 * S, book(10.08, 10.1), 10., CFG)
        self.assertEqual(ev['status'], hedge.MATCHED); self.assertAlmostEqual(hedge.matched(ev), 100)
        row = hedge.log_row(ev); self.assertGreater(row['hedge_slip_bps'], 0)  # bought above mid: a cost

    def test_exit_deadline_compensation_or_halt(self):
        ev = exit_event()
        hedge.apply_ioc(ev, T, book(9.99, 10., asz=60), 2., CFG)
        hedge.apply_compensation(ev, ev['deadline'], book(9.99, 10.), None, CFG)
        self.assertEqual(ev['status'], hedge.MATCHED); self.assertEqual(ev['comp']['leg'], 'perp')
        self.assertEqual(ev['comp']['side'], 'buy'); self.assertAlmostEqual(hedge.matched(ev), 100)
        bad = exit_event()
        hedge.apply_ioc(bad, T, book(9.99, 10., asz=60), 2., CFG)
        hedge.apply_compensation(bad, bad['deadline'], book(9.99, 10., asz=5), None, CFG)
        self.assertEqual(bad['status'], hedge.HALTED); self.assertAlmostEqual(hedge.matched(bad), 65)

    def test_pending_submission_on_restart_is_unknown_outcome(self):
        ev = entry_event(); hedge.mark_pending(ev, 'ioc', T, 9.99, 100)
        hedge.recover(ev, T + 5 * S)
        self.assertEqual(ev['status'], hedge.HALTED); self.assertIn('unknown outcome', ev['halt_reason'])

    def test_log_row_fields(self):
        ev = entry_event(); hedge.apply_ioc(ev, T + 300, book(10., 10.01), 2., CFG)
        r = hedge.log_row(ev)
        for k in ('asset', 'trade_time', 'detected', 'spot_px', 'spot_qty', 'perp_mid_at_fill', 'perp_touch_at_fill',
                  'ioc_limits', 'ioc_fills', 'residual_after', 'unmatched_ms', 'comp_qty', 'comp_px', 'hedge_slip_bps', 'basis_vs_spot_fill_bps'):
            self.assertIn(k, r)
        self.assertAlmostEqual(r['hedge_slip_bps'], (10.005 - 10.) / 10.005 * 1e4)
        self.assertEqual(r['unmatched_ms'], 300)
        json.dumps(r, allow_nan=False)


class FakeAPI:
    """Live-book stand-in: queued books per coin, a mutable public tape."""
    def __init__(self):
        self.books = {'HYPE': [book(10., 10.01)], '@107': [book(9.99, 10.01)]}; self.tape = {'@107': []}
        self.candles1m = []; self.calls = []
    def book(self, coin):
        q = self.books[coin]; self.calls.append(('book', coin))
        return q.pop(0) if len(q) > 1 else q[0]
    def recent_trades(self, coin):
        self.calls.append(('trades', coin)); return list(self.tape.get(coin, []))
    def minute_candles(self, coin, start, end): return list(self.candles1m)


def trade(px, sz=5., t=T + 10 * S, tid=1):
    return dict(px=px, sz=sz, time=t, tid=tid, side='A')


class ExecutorTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory(); self.path = str(Path(self.dir.name) / 'paper.sqlite')
        self.api = FakeAPI(); self.now = [T + 20 * S]; self.alerts = []
    def tearDown(self): self.dir.cleanup()

    def seed(self, opening=True, cfg=CFG, units=100., level=10.):
        s = new_state(cfg)
        if not opening:
            s['positions']['HYPE'] = dict(units=units, entry_spot=10., entry_perp=10.02, margin=200., entered=T - HOUR,
                                          last_funding=T, funding=0., daily={}, last_spot=10., last_mark=10., margin_ratio=0.)
        s['maker_orders'] = {'HYPE': dict(units=units, opening=opening, limits=(level, level), posted=T, observed_at=T,
                                          reason='entry' if opening else 'funding below exit threshold', spot_coin='@107',
                                          uid=f"HYPE|{T}|{'entry' if opening else 'exit'}|{T}")}
        st = Store(self.path)
        with st.transaction(): st.save(s)
        st.close()

    def ex(self, cfg=CFG):
        return Executor(self.path, cfg, self.api, notify=lambda *a: self.alerts.append(a), clock=lambda: self.now[0])

    def state(self):
        st = Store(self.path)
        try: return st.get(), st.events_where(), [dict(r) for r in [st.order_row(x[0]) for x in st.db.execute('SELECT order_id FROM order_log')]]
        finally: st.close()

    def test_touch_is_not_a_fill_trade_through_is(self):
        self.seed(); ex = self.ex()
        self.api.tape['@107'] = [trade(10.0, tid=1)]            # traded AT our bid: touch only
        ex.cycle(); s, evs, rows = self.state()
        self.assertFalse(evs); self.assertNotIn('exec_id', s['maker_orders']['HYPE'])
        self.assertEqual(rows[0]['touched'], 1); self.assertEqual(rows[0]['traded_through'], 0)
        self.api.tape['@107'] = [trade(10.0, tid=1), trade(9.98, sz=7, t=T + 30 * S, tid=2)]
        self.now[0] = T + 40 * S; ex.cycle(); s, evs, rows = self.state()
        self.assertEqual(len(evs), 1); self.assertEqual(evs[0]['spot_px'], 10.)   # filled at the posted level
        self.assertEqual(evs[0]['trade_time'], T + 30 * S)
        self.assertEqual(rows[0]['traded_through'], 1); self.assertEqual(rows[0]['through_volume'], 7)
        self.assertEqual(rows[0]['outcome'], 'filled'); self.assertEqual(evs[0]['status'], hedge.MATCHED)

    def test_touch_rule_is_configurable_and_logged(self):
        cfg = replace(CFG, paper_fill_rule='touch'); self.seed(cfg=cfg); ex = self.ex(cfg)
        self.api.tape['@107'] = [trade(10.0, tid=1)]
        ex.cycle(); _, evs, rows = self.state()
        self.assertEqual(len(evs), 1); self.assertEqual(rows[0]['fill_rule'], 'touch')

    def test_duplicate_and_out_of_order_fills_do_not_double_hedge(self):
        self.seed(); ex = self.ex()
        self.api.tape['@107'] = [trade(9.97, tid=3, t=T + 12 * S), trade(9.98, tid=2, t=T + 11 * S)]
        ex.cycle()
        self.now[0] += 10 * S
        self.api.tape['@107'] = [trade(9.98, tid=2, t=T + 11 * S), trade(9.97, tid=3, t=T + 12 * S), trade(9.96, tid=4, t=T + 25 * S)]
        ex.cycle(); ex2 = self.ex(); ex2.cycle()
        s, evs, _ = self.state()
        self.assertEqual(len(evs), 1); self.assertAlmostEqual(evs[0]['hedged'], 100)
        self.assertEqual(evs[0]['trade_time'], T + 11 * S)  # earliest qualifying trade
        # A second start on the same order is refused even if called directly.
        ex.start_event(Store(self.path), 'HYPE', s['maker_orders']['HYPE'], evs[0]['id'],
                       ex.new_order_row(evs[0]['id'], 'HYPE', s['maker_orders']['HYPE']), (T + 30 * S, 10.))
        self.assertEqual(len(self.state()[1]), 1)

    def test_tape_gap_uses_minute_candle_backstop(self):
        self.seed(); ex = self.ex()
        self.api.tape['@107'] = [trade(10.05, tid=1, t=T + 5 * S)]; ex.cycle()
        self.now[0] = T + 200 * S
        self.api.tape['@107'] = [trade(10.04, tid=9, t=T + 190 * S)]          # older trades scrolled off
        self.api.candles1m = [dict(t=T + 60 * S, T=T + 120 * S - 1, low=9.97, high=10.05, volume=10.)]
        ex.cycle(); _, evs, rows = self.state()
        self.assertEqual(len(evs), 1); self.assertEqual(rows[0]['tape_gaps'], 1)
        self.assertEqual(evs[0]['trade_time'], T + 120 * S - 1)

    def test_compensation_partial_halts_state_and_alerts(self):
        self.seed(); ex = self.ex()
        self.api.books['HYPE'] = [book(10., 10.01), book(10., 10.01, bsz=50), book(10., 10.01, bsz=1e-6)]  # 50 hedged, then a dry book
        self.api.books['@107'] = [book(9.99, 10.01), book(9.99, 10.01, bsz=5)]  # comp sale finds only 5
        self.api.tape['@107'] = [trade(9.98)]
        ex.cycle()
        for k in range(1, 40):
            self.now[0] = T + 20 * S + 2 * S * k; ex.cycle()
        s, evs, _ = self.state()
        self.assertEqual(evs[0]['status'], hedge.HALTED); self.assertTrue(s['halt'])
        self.assertTrue(any('HALT' in a[2] for a in self.alerts))
        st = Store(self.path); log = json.loads(st.db.execute('SELECT row FROM hedge_log').fetchone()[0]); st.close()
        self.assertEqual(log['comp_filled'], 5); self.assertEqual(log['status'], 'halted')

    def test_restart_with_persisted_unmatched_residual(self):
        self.seed(); ex = self.ex()
        self.api.books['HYPE'] = [book(10., 10.01), book(10., 10.01, bsz=60), book(9., 9.02)]
        self.api.tape['@107'] = [trade(9.98)]; ex.cycle()
        _, evs, _ = self.state(); self.assertAlmostEqual(evs[0]['hedged'], 60); self.assertEqual(evs[0]['status'], 'hedging')
        # Process dies. Restart after the deadline passed while down.
        self.now[0] = T + 120 * S; self.api.books['@107'] = [book(9.99, 10.01)]
        ex2 = self.ex(); problems = ex2.recover(Store(self.path)); self.assertEqual(problems, [])
        ex2.cycle(); s, evs, _ = self.state()
        self.assertEqual(evs[0]['status'], hedge.MATCHED); self.assertAlmostEqual(evs[0]['comp']['filled'], 40)
        self.assertFalse(s['halt'])

    def test_restart_with_pending_submission_halts(self):
        self.seed(); ex = self.ex()
        self.api.books['HYPE'] = [book(10., 10.01), book(10., 10.01, bsz=60), book(9., 9.02)]
        self.api.tape['@107'] = [trade(9.98)]; ex.cycle()
        st = Store(self.path); ev = st.get_event(f"HYPE|{T}|entry|{T}")
        with st.transaction(): hedge.mark_pending(ev, 'ioc', self.now[0], 9.99, 40); st.put_event(ev, self.now[0])
        st.close()
        ex2 = self.ex(); ex2.cycle(); s, evs, _ = self.state()
        self.assertEqual(evs[0]['status'], hedge.HALTED); self.assertTrue(s['halt'])

    def test_reconcile_flags_mismatch(self):
        self.seed(); st = Store(self.path); s = st.get(); s['maker_orders']['HYPE']['exec_id'] = 'ghost'
        self.assertTrue(reconcile(s, st)); st.close()

    def test_unmatched_cap_blocks_new_entries_and_clears(self):
        self.seed(units=300.)   # $3,000 spot; cap 10% of $10,000
        ex = self.ex()
        self.api.books['HYPE'] = [book(10., 10.01), book(10., 10.01, bsz=50), book(9., 9.02), book(10., 10.01)]
        self.api.tape['@107'] = [trade(9.98)]; ex.cycle()
        s, _, _ = self.state(); self.assertTrue(s['unmatched_block'])
        from fundbot.engine import entries_halted; self.assertTrue(entries_halted(s))
        for k in range(1, 4):
            self.now[0] += 2 * S; ex.cycle()
        s, evs, _ = self.state(); self.assertEqual(evs[0]['status'], hedge.MATCHED); self.assertFalse(s['unmatched_block'])

    def test_exit_event_buys_back_perp(self):
        self.seed(opening=False, level=10.02); ex = self.ex()
        self.api.books['HYPE'] = [book(10., 10.01)]
        self.api.tape['@107'] = [trade(10.03)]; ex.cycle()
        _, evs, _ = self.state()
        self.assertEqual(evs[0]['side'], 'exit'); self.assertEqual(evs[0]['status'], hedge.MATCHED)
        self.assertAlmostEqual(hedge.hedge_vwap(evs[0]), 10.01)

    def test_in_flight_order_survives_operator_and_risk_halt(self):
        self.seed(); ex = self.ex()
        self.api.books['HYPE'] = [book(10., 10.01), book(10., 10.01, bsz=60), book(9., 9.02)]
        self.api.tape['@107'] = [trade(9.98)]; ex.cycle()
        s, _, _ = self.state()
        execute_command(('HALT', None), s, CFG, {}, T, lambda *e: None)
        self.assertIn('HYPE', s['maker_orders'])          # a filled spot leg is not a resting order


class PaperConfigTests(unittest.TestCase):
    def test_defaults_turn_on_gate_and_spot_first(self):
        c = paper.paper_config('maker', 'shared')
        self.assertTrue(c.dynamic_entry); self.assertEqual(c.variant, 'portfolio'); self.assertTrue(c.spot_first)
        self.assertTrue(c.paper_live_execution); self.assertEqual((c.forecast_days, c.cost_multiple, c.entry), (30, 2, 10))
        self.assertEqual(c.paper_fill_rule, 'trade_through')

    def test_flags_off_reproduce_prior_behavior(self):
        self.assertEqual(paper.paper_config('maker', 'shared', False, False), Config(execution_mode='maker', margin_mode='shared'))
        self.assertEqual(paper.paper_config('taker', 'isolated', False, False), Config(execution_mode='taker', margin_mode='isolated'))
        self.assertEqual(paper.paper_config('maker', 'shared', True, False), Config(execution_mode='maker', margin_mode='shared', dynamic_entry=True))
        with self.assertRaises(ValueError): paper.paper_config('maker', 'shared', False, True)
        with self.assertRaises(ValueError): paper.paper_config('taker', 'shared', True, True)

    def test_startup_line_shows_gate_and_spot_first(self):
        from fundbot.executor import startup_line
        line = startup_line(paper.paper_config('maker', 'shared'), 'data/paper.sqlite')
        for part in ('dynamic_entry=True', 'forecast_days=30', 'cost_multiple=2', 'variant=portfolio', 'spot_first=True',
                     'fill_rule=trade_through', 'db=data/paper.sqlite', 'execution=maker', 'margin=shared'):
            self.assertIn(part, line)

    def test_backtest_ignores_paper_settings(self):
        with self.assertRaises(ValueError): Config(paper_live_execution=True)
        with self.assertRaises(ValueError): replace(CFG, hedge_ioc_offsets_bps=(5., 2.))
        with self.assertRaises(ValueError): replace(CFG, hedge_ioc_offsets_bps=(2., 40.))


class EndToEnd(unittest.TestCase):
    """Hourly loop posts, worker fills and hedges on the live tape, next hour books it."""
    def test_paper_cycle_books_worker_fill(self):
        class Live(FakeAPI):
            def markets(self):
                m = market(); m.update(spot_coin='@107', spot_decimals=2, perp_decimals=2, books=None)
                m.pop('books'); return {'HYPE': m}
            def history(self, a, start, end): return [(h, .0002) for h in range(start, end + 1, HOUR)]
            def candles(self, coin, start, end): return {end: {'low': 10, 'high': 10, 'close': 10, 'volume': 1e7}}
        api = Live()
        with tempfile.TemporaryDirectory() as d, patch('fundbot.runner.ASSETS', ('HYPE',)), patch('fundbot.runner.notify'):
            path = str(Path(d) / 'paper.sqlite')
            s = paper_cycle(path, CFG, api=api, clock=T)
            self.assertIn('HYPE', s['maker_orders']); o = s['maker_orders']['HYPE']
            self.assertEqual(o['spot_coin'], '@107'); self.assertTrue(o['uid'])
            level = o['limits'][0]
            api.tape['@107'] = [trade(level * .999, t=T + 15 * 60 * S)]
            ex = Executor(path, CFG, api, notify=lambda *a: None, clock=lambda: T + 15 * 60 * S + 3 * S)
            ex.cycle()
            st = Store(path); ev = st.events_where()[0]; st.close()
            self.assertEqual(ev['status'], hedge.MATCHED)
            s = paper_cycle(path, CFG, api=api, clock=T + HOUR)
            self.assertIn('HYPE', s['positions']); self.assertFalse(s['maker_orders'])
            self.assertAlmostEqual(s['positions']['HYPE']['units'], ev['spot_qty'])
            self.assertAlmostEqual(s['positions']['HYPE']['entry_spot'], level)
            st = Store(path)
            self.assertTrue(st.is_booked(ev['id'])); self.assertEqual(reconcile(st.get(), st), [])
            self.assertEqual(st.db.execute('SELECT COUNT(*) FROM hedge_log').fetchone()[0], 1)
            st.close()

    def test_entry_patience_cancels_without_fill(self):
        class Live(FakeAPI):
            def markets(self):
                m = market(); m.update(spot_coin='@107', spot_decimals=2, perp_decimals=2); m.pop('books', None); return {'HYPE': m}
            def history(self, a, start, end): return [(h, .0002) for h in range(start, end + 1, HOUR)]
            def candles(self, coin, start, end): return {end: {'low': 9, 'high': 11, 'close': 10, 'volume': 1e7}}
        api = Live()
        with tempfile.TemporaryDirectory() as d, patch('fundbot.runner.ASSETS', ('HYPE',)), patch('fundbot.runner.notify'):
            path = str(Path(d) / 'paper.sqlite')
            s = paper_cycle(path, CFG, api=api, clock=T); self.assertIn('HYPE', s['maker_orders'])
            for h in range(1, 5): s = paper_cycle(path, CFG, api=api, clock=T + h * HOUR)
            # Hourly candles crossed the level every hour, but only the live tape can fill in V6 paper.
            self.assertNotIn('HYPE', s['positions']); self.assertEqual(s['cost'], 0)


class EngineBooking(unittest.TestCase):
    """The hourly step books terminal events as they happened, and never drops in-flight ones."""
    def run_step(self, s, ev, i=1, **mk):
        from fundbot.engine import step
        from test_engine import history
        t = T + i * HOUR; m = market(); m.update(mk); m['paper_exec'] = {ev['id']: ev} if ev else {}
        out = []
        step(s, CFG, t, {'HYPE': m}, {'HYPE': history(t, .0002)}, {'HYPE': {t: 10}}, lambda *e: out.append(e),
             prepared_signals={'HYPE': (40, 40)})
        return out

    def order(self, opening=True, units=100.):
        return dict(units=units, opening=opening, limits=(10., 10.), posted=T, observed_at=T, reason='entry' if opening else 'x',
                    add=False, rotate_to=None, spot_coin='@107', uid='e1', exec_id='e1')

    def test_compensated_entry_books_matched_units_and_comp_cost(self):
        s = new_state(CFG); s['maker_orders'] = {'HYPE': self.order()}
        ev = entry_event(); ev['id'] = 'e1'
        hedge.apply_ioc(ev, T, book(10., 10.01, bsz=70), 2., CFG)
        hedge.apply_compensation(ev, ev['deadline'], book(10., 10.01), book(9.99, 10.01), CFG)
        out = self.run_step(s, ev)
        self.assertAlmostEqual(s['positions']['HYPE']['units'], 70); self.assertFalse(s['maker_orders'])
        self.assertAlmostEqual(s['positions']['HYPE']['entry_perp'], 10.)
        self.assertTrue(any('compensated' in e[2] for e in out)); self.assertFalse(s['halt'])
        self.assertAlmostEqual(sum(v['total'] for v in s['execution_costs'].values()), s['cost'])

    def test_halted_entry_books_matched_part_and_halts(self):
        s = new_state(CFG); s['maker_orders'] = {'HYPE': self.order()}
        ev = entry_event(); ev['id'] = 'e1'
        hedge.apply_ioc(ev, T, book(10., 10.01, bsz=70), 2., CFG)
        hedge.apply_compensation(ev, ev['deadline'], book(10., 10.01), book(9.99, 10.01, bsz=10), CFG)
        out = self.run_step(s, ev)
        self.assertAlmostEqual(s['positions']['HYPE']['units'], 70); self.assertTrue(s['halt'])
        self.assertTrue(any('manual reconciliation' in e[2] for e in out))

    def test_in_flight_order_is_not_dropped_or_timed_out(self):
        s = new_state(CFG); s['maker_orders'] = {'HYPE': self.order()}; s['unmatched_block'] = True
        ev = entry_event(); ev['id'] = 'e1'
        self.run_step(s, ev, i=1); self.assertIn('HYPE', s['maker_orders'])     # entries halted hour
        s['unmatched_block'] = False
        self.run_step(s, ev, i=6); self.assertIn('HYPE', s['maker_orders'])     # past patience, still hedging
        self.assertFalse(s['positions'])

    def test_exit_event_closes_position(self):
        s = new_state(CFG)
        s['positions']['HYPE'] = dict(units=100., entry_spot=10., entry_perp=10.02, margin=200., entered=T - 400 * HOUR,
                                      last_funding=T + HOUR, funding=0., daily={}, last_spot=10., last_mark=10., margin_ratio=0., basis_only=False, fees_paid=1.)
        o = self.order(opening=False); o['reason'] = 'funding below exit threshold'; s['maker_orders'] = {'HYPE': o}
        ev = exit_event(); ev['id'] = 'e1'; hedge.apply_ioc(ev, T, book(9.99, 10.), 2., CFG)
        out = self.run_step(s, ev)
        self.assertNotIn('HYPE', s['positions']); self.assertFalse(s['halt'])
        self.assertTrue(any(e[0] == 'exit' and 'maker_spot' in e[2] for e in out))


if __name__ == '__main__':
    unittest.main()
