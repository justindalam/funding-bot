"""V6 forward paper execution worker. Simulated fills only; sends no orders.

Runs beside the hourly strategy loop. Each pass:
  1. advances in-flight hedge events (perp IOC attempts, deadline compensation),
  2. watches resting spot maker orders on the live public tape and starts an
     event when the paper fill rule is met.

Every state transition is committed to SQLite before the next one. An attempt
is persisted as 'pending' before it is simulated, so a crash in between is
seen on restart as an unknown outcome and halts (hedge.recover).

The hourly loop books terminal events into positions (portfolio.paper_fill).
"""
import time
from . import hedge
from .config import HOUR
from .store import Store

MINUTE = 60_000


def order_id(asset, o):
    return o.get('uid') or f"{asset}|{o['posted']}|{'entry' if o['opening'] else 'exit'}"


def now_ms():
    return int(time.time() * 1000)


class Executor:
    def __init__(self, path, cfg, api, notify=None, clock=None):
        self.path, self.cfg, self.api = path, cfg, api
        self.notify = notify or (lambda kind, asset, detail: print(f'{kind.upper():8} {asset:10} {detail}', flush=True))
        self.clock = clock or now_ms
        self.last_tape = {}
        self.recovered = False

    # ---------- helpers ----------
    def alert(self, store, t, kind, asset, detail):
        store.event(t // HOUR * HOUR, kind, asset, detail)
        self.notify(kind, asset, detail)

    def halt_state(self, store, t, asset, reason):
        s = store.get()
        if s is None: return
        s['halt'] = True
        store.save(s)
        self.alert(store, t, 'alert', asset, f'HALT: {reason}; manual reconciliation required')

    def equity(self, store):
        row = store.db.execute('SELECT value FROM equity ORDER BY t DESC LIMIT 1').fetchone()
        return row[0] if row else self.cfg.capital

    # ---------- restart safety ----------
    def recover(self, store):
        """Before any new work: unknown outcomes halt; state and events must agree."""
        t = self.clock()
        with store.transaction():
            for ev in store.events_where("status='hedging'"):
                hedge.recover(ev, t)
                if ev['status'] == hedge.HALTED:
                    store.put_event(ev, t); store.put_hedge_log(hedge.log_row(ev))
                    self.halt_state(store, t, ev['asset'], ev['halt_reason'])
            problems = reconcile(store.get(), store)
            for asset, why in problems:
                self.halt_state(store, t, asset, f'reconciliation mismatch: {why}')
        self.recovered = True
        return problems

    # ---------- main pass ----------
    def cycle(self):
        store = Store(self.path)
        try:
            if not self.recovered: self.recover(store)
            self.advance_all(store)
            self.watch_orders(store)
        finally:
            store.close()

    def advance_all(self, store):
        for ev in store.events_where("status='hedging'"):
            self.advance(store, ev['id'])

    def advance(self, store, eid):
        cfg = self.cfg
        while True:
            ev = store.get_event(eid); t = self.clock()
            if ev is None or ev['status'] != hedge.WORKING: return
            action = hedge.next_action(ev, t, cfg)
            if action is None:
                if hedge.residual(ev) <= hedge.EPS:
                    with store.transaction():
                        hedge.finish(ev, t); self.persist(store, ev, t)
                return
            coin = ev['asset']; spot_coin = ev.get('spot_coin')
            try:
                perp_book = self.api.book(coin)
                spot_book = self.api.book(spot_coin) if action[0] == 'compensate' and ev['opening'] else None
            except Exception as e:  # nothing was submitted; safe to try again next pass
                self.notify('error', coin, f'book fetch failed during hedge: {e}'); return
            # Persist the submission intent first (unknown-outcome guard), then the result.
            with store.transaction():
                cur = store.get_event(eid)
                if cur != ev: return
                q = hedge.residual(ev)
                kind = 'ioc' if action[0] == 'ioc' else 'compensation'
                hedge.mark_pending(ev, kind, t, None, q); store.put_event(ev, t)
            dust = 1.0 / max(ev['spot_px'], 1e-12)
            if action[0] == 'ioc':
                hedge.apply_ioc(ev, t, perp_book, action[1], cfg, dust=dust)
            else:
                hedge.apply_compensation(ev, t, perp_book, spot_book, cfg, dust=dust)
            with store.transaction():
                self.persist(store, ev, t)
                if ev['status'] == hedge.HALTED:
                    self.halt_state(store, t, coin, f"{ev['side']} hedge: {ev['halt_reason']}")
                elif ev['status'] == hedge.MATCHED:
                    self.alert(store, t, 'fill', coin, f"{ev['side']} pair matched: {hedge.matched(ev):.8g} units, "
                               f"{len(ev['attempts'])} IOC attempts" + ('; compensation used' if ev.get('comp') else ''))
                self.check_unmatched_cap(store, t)
            if ev['status'] != hedge.WORKING: return
            if ev['next_attempt'] > self.clock() and t < ev['deadline']: return

    def persist(self, store, ev, t):
        store.put_event(ev, t)
        if ev['status'] in hedge.TERMINAL: store.put_hedge_log(hedge.log_row(ev))

    def check_unmatched_cap(self, store, t):
        """Residual still unhedged after at least one IOC, across all assets.
        Breach blocks new entries (soft, clears itself). It is not a liquidation."""
        total = sum(hedge.residual(ev) * ev['perp_mid_at_fill'] for ev in store.events_where("status='hedging'")
                    if ev['attempts'])
        breach = total > self.cfg.max_unmatched_pct * self.equity(store)
        s = store.get()
        if s is None or bool(s.get('unmatched_block')) == breach: return
        s['unmatched_block'] = breach; store.save(s)
        self.alert(store, t, 'alert', '', f'Unmatched notional ${total:,.2f} ' +
                   ('exceeds cap; new entries blocked' if breach else 'back under cap; entries unblocked'))

    # ---------- fill detection on the live tape ----------
    def watch_orders(self, store):
        cfg = self.cfg; s = store.get()
        if not s: return
        live = {order_id(a, o) for a, o in s.get('maker_orders', {}).items()}
        open_rows = [r[0] for r in store.db.execute('SELECT order_id FROM order_log WHERE outcome IS NULL')]
        if any(oid not in live for oid in open_rows):
            with store.transaction():
                for oid in open_rows:
                    if oid not in live:
                        r = store.order_row(oid); r.update(outcome='canceled_or_expired', ended_at=self.clock()); store.put_order_row(r)
        for asset, o in list(s.get('maker_orders', {}).items()):
            if o.get('exec_id') or not o.get('spot_coin'): continue
            oid = order_id(asset, o); t = self.clock()
            if t < self.last_tape.get(oid, 0) + cfg.tape_poll_seconds * 1000: continue
            self.last_tape[oid] = t
            expiry = o['posted'] + cfg.maker_timeout_hours * HOUR
            try: trades = self.api.recent_trades(o['spot_coin'])
            except Exception as e: self.notify('error', asset, f'tape fetch failed: {e}'); continue
            row = store.order_row(oid) or self.new_order_row(oid, asset, o)
            fill = self.scan(row, o, trades, expiry)
            if fill is None and row['tape_gaps_new']:
                fill = self.backstop(row, o, expiry)
            row.pop('tape_gaps_new', None)
            if fill is None:
                with store.transaction(): store.put_order_row(row)
                continue
            self.start_event(store, asset, o, oid, row, fill)

    def new_order_row(self, oid, asset, o):
        return dict(order_id=oid, asset=asset, side='entry' if o['opening'] else 'exit', fill_rule=self.cfg.paper_fill_rule,
                    posted_level=o['limits'][0], posted_at=o.get('observed_at', o['posted']), touched=0, touched_at=None,
                    traded_through=0, through_at=None, through_volume=0., filled_at=None, outcome=None, ended_at=None,
                    last_trade_time=None, last_tid=None, tape_gaps=0, reprices=0)

    def scan(self, row, o, trades, expiry):
        """Apply the fill rule to unseen trades. Returns (time, px) of the fill or None."""
        level = o['limits'][0]; buy = o['opening']
        if abs(level - row['posted_level']) > 1e-12:
            row['posted_level'] = level; row['reprices'] += 1
        start = row['posted_at']; last = (row['last_trade_time'] or 0, row['last_tid'] or 0)
        trades = sorted(trades, key=lambda x: (x['time'], x['tid']))  # delivery order is not trusted
        fresh = [x for x in trades if (x['time'], x['tid']) > last and start < x['time'] < expiry]
        row['tape_gaps_new'] = bool(row['last_trade_time'] and trades and fresh and len(fresh) == len(trades)
                                    and trades[0]['time'] > row['last_trade_time'])
        if row['tape_gaps_new']: row['tape_gaps'] += 1
        fill = None
        for x in fresh:
            touched = x['px'] <= level if buy else x['px'] >= level
            through = x['px'] < level if buy else x['px'] > level
            if touched and not row['touched']: row['touched'], row['touched_at'] = 1, x['time']
            if through:
                row['through_volume'] += x['sz']
                if not row['traded_through']: row['traded_through'], row['through_at'] = 1, x['time']
            qualifies = through if self.cfg.paper_fill_rule == 'trade_through' else touched
            if qualifies and fill is None: fill = (x['time'], level)
        if fresh: row['last_trade_time'], row['last_tid'] = fresh[-1]['time'], fresh[-1]['tid']
        return fill

    def backstop(self, row, o, expiry):
        """Tape may have skipped trades between polls: check 1m candles over the gap."""
        level = o['limits'][0]; buy = o['opening']
        try: candles = self.api.minute_candles(o['spot_coin'], row['last_trade_time'] - MINUTE, self.clock())
        except Exception: return None
        for c in candles:
            if not (row['posted_at'] < c['T'] < expiry): continue
            through = c['low'] < level if buy else c['high'] > level
            touched = c['low'] <= level if buy else c['high'] >= level
            if touched and not row['touched']: row['touched'], row['touched_at'] = 1, c['T']
            if through and not row['traded_through']: row['traded_through'], row['through_at'] = 1, c['T']
            if through if self.cfg.paper_fill_rule == 'trade_through' else touched:
                return (c['T'], level)  # conservative: end of the minute
        return None

    def start_event(self, store, asset, o, oid, row, fill):
        cfg = self.cfg; trade_time, px = fill
        try:
            perp_book = self.api.book(asset); spot_book = self.api.book(o['spot_coin'])
        except Exception as e:
            self.notify('error', asset, f'book fetch at fill failed: {e}; fill retried next pass')
            return
        t = self.clock()
        with store.transaction():
            s = store.get(); cur = (s or {}).get('maker_orders', {}).get(asset)
            if cur is None or order_id(asset, cur) != oid or cur.get('exec_id'):
                return  # canceled or already filled under us; never double-start
            if o['opening'] and s.get('unmatched_block'):
                del s['maker_orders'][asset]; store.save(s)
                row.update(outcome='canceled_unmatched_cap', ended_at=t); store.put_order_row(row)
                self.alert(store, t, 'cancel', asset, 'Resting spot entry canceled: unmatched cap breached'); return
            if store.get_event(oid) is not None: return
            ev = hedge.start(oid, asset, o['opening'], cur['units'], px, trade_time, t, perp_book, spot_book, cfg)
            ev['spot_coin'] = o['spot_coin']; ev['posted_level'] = px
            cur['exec_id'] = oid; store.save(s)
            row.update(filled_at=trade_time, outcome='filled', ended_at=t); store.put_order_row(row)
            store.put_event(ev, t)
            self.alert(store, t, 'fill', asset, f"spot {'buy' if o['opening'] else 'sell'} {cur['units']:.8g} @ {px:.6g} "
                       f"({cfg.paper_fill_rule}); hedging perp")
        self.advance(store, oid)


def reconcile(s, store):
    """Paper 'balances' are the state plus the event ledger. They must agree."""
    problems = []
    orders = (s or {}).get('maker_orders', {})
    for asset, o in orders.items():
        if o.get('exec_id') and store.get_event(o['exec_id']) is None:
            problems.append((asset, f"order marked filled ({o['exec_id']}) but no execution event"))
    for ev in store.events_where("booked=0 AND status IN ('matched','halted')"):
        o = orders.get(ev['asset'])
        if o is None or o.get('exec_id') != ev['id']:
            problems.append((ev['asset'], f"finished event {ev['id']} has no matching order to book"))
    return problems


def attach(store, markets):
    """Give the hourly step the events it may book. Returns the ids attached."""
    ids = []
    for ev in store.events_where('booked=0'):
        markets.setdefault(ev['asset'], {}).setdefault('paper_exec', {})[ev['id']] = ev
        ids.append(ev['id'])
    return ids


def settle(store, s, ids):
    """After the step: events whose order was consumed are booked."""
    live = {o.get('exec_id') for o in s.get('maker_orders', {}).values()}
    for eid in ids:
        ev = store.get_event(eid)
        if ev and ev['status'] in hedge.TERMINAL and eid not in live: store.mark_booked(eid)


def startup_line(cfg, db):
    return ('V6 paper config | execution={} margin={} dynamic_entry={} forecast_days={:g} cost_multiple={:g} '
            'variant={} spot_first={} paper_live_execution={} fill_rule={} ioc_offsets_bps={} deadline_s={:g} '
            'comp_cap_bps={:g} max_unmatched_pct={:g} entry_apr={:g} db={}').format(
        cfg.execution_mode, cfg.margin_mode, cfg.dynamic_entry, cfg.forecast_days, cfg.cost_multiple, cfg.variant,
        cfg.spot_first, cfg.paper_live_execution, cfg.paper_fill_rule if cfg.paper_live_execution else 'n/a',
        list(cfg.hedge_ioc_offsets_bps), cfg.hedge_deadline_seconds, cfg.compensation_cap * 1e4,
        cfg.max_unmatched_pct, cfg.entry, db)
