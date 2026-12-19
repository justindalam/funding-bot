"""V6 pair-event state machine for spot-first execution (paper).

One event per spot maker fill. Pure functions over a JSON-safe dict so every
transition can be persisted before the next one runs.

Entry: spot BUY filled -> hedge by SELLING perp with limit IOCs.
       Residual at the deadline -> SELL the excess spot (taker, capped) so the
       pair is matched. Partial compensation -> HALTED.
Exit:  spot SELL filled -> hedge by BUYING BACK perp with limit IOCs.
       Residual at the deadline -> one final perp buyback at the compensation
       cap. Not filled in full -> HALTED. The spot leg is never re-bought:
       Rule 2 keeps the thin spot book maker-only outside emergencies.

Unknown outcome: an attempt is marked 'pending' (and persisted) before it is
submitted. Finding a pending attempt on restart means the outcome is unknown,
so the event halts. It is never blindly retried.
"""
from math import isfinite

WORKING, MATCHED, HALTED = 'hedging', 'matched', 'halted'
TERMINAL = (MATCHED, HALTED)
EPS = 1e-9


def levels(book, side):
    """book: Hyperliquid l2Book 'levels' [[bids],[asks]]; side 'bid' or 'ask'."""
    rows = book[0] if side == 'bid' else book[1]
    out = []
    for r in rows:
        px, sz = float(r['px']), float(r['sz'])
        if isfinite(px) and isfinite(sz) and px > 0 and sz > 0: out.append((px, sz))
    return out


def touch(book, side):
    lv = levels(book, side)
    if not lv: raise ValueError(f'empty {side} side')
    return lv[0][0]


def mid(book):
    return (touch(book, 'bid') + touch(book, 'ask')) / 2


def simulate_ioc(book, buy, qty, limit):
    """Walk the opposite side up to the limit. Returns (filled, vwap or None)."""
    filled = notional = 0.
    for px, sz in levels(book, 'ask' if buy else 'bid'):
        if (px > limit + EPS) if buy else (px < limit - EPS): break
        take = min(sz, qty - filled)
        filled += take; notional += take * px
        if filled >= qty - EPS: break
    return (filled, notional / filled) if filled > EPS else (0., None)


def _safe_mid(book):
    try: return mid(book)
    except ValueError: return None


def ioc_limit(book, buy, offset_bps, ref=None):
    """A limit 'offset past the touch'. The touch is the last one observed
    (ref) when given: the order is priced off what was seen, then meets the
    book that exists when it arrives, so it can miss if the market moved."""
    best = ref if ref is not None else touch(book, 'ask' if buy else 'bid')
    return best * (1 + offset_bps / 1e4) if buy else best * (1 - offset_bps / 1e4)


def start(event_id, asset, opening, qty, spot_px, trade_time, detected, perp_book, spot_book, cfg):
    """Open an event at a spot fill. Records the books at detection time."""
    buy = not opening  # entry sells perp, exit buys it back
    return dict(id=event_id, asset=asset, side='entry' if opening else 'exit', opening=opening,
                status=WORKING, spot_qty=qty, spot_px=spot_px, trade_time=trade_time, detected=detected,
                deadline=detected + int(cfg.hedge_deadline_seconds * 1000), next_attempt=detected,
                perp_mid_at_fill=mid(perp_book), perp_touch_at_fill=touch(perp_book, 'ask' if buy else 'bid'),
                ref_touch=touch(perp_book, 'ask' if buy else 'bid'),
                spot_mid_at_fill=mid(spot_book) if spot_book else None,
                hedged=0., hedge_notional=0., attempts=[], pending=None,
                comp=None, booked=False, closed_at=None, halt_reason=None)


def residual(ev):
    comp = ev['comp']['filled'] if ev.get('comp') else 0.
    return max(0., ev['spot_qty'] - ev['hedged'] - comp)


def matched(ev):
    """Units that form a matched pair (entry) or were closed as a pair (exit)."""
    return ev['hedged'] if ev['opening'] else ev['hedged'] + (ev['comp']['filled'] if ev.get('comp') else 0.)


def mark_pending(ev, kind, now, limit, qty):
    ev['pending'] = dict(kind=kind, t=now, limit=limit, qty=qty)
    return ev


def recover(ev, now):
    """Call on restart before anything else. A persisted pending submission has an unknown outcome."""
    if ev['status'] == WORKING and ev.get('pending'):
        return halt(ev, now, f"unknown outcome of {ev['pending']['kind']} submitted at {ev['pending']['t']}")
    return ev


def halt(ev, now, reason):
    ev['status'] = HALTED; ev['halt_reason'] = reason; ev['closed_at'] = now; ev['pending'] = None
    return ev


def due(ev, now):
    return ev['status'] == WORKING and (now >= ev['deadline'] or now >= ev['next_attempt'])


def next_action(ev, now, cfg):
    """('ioc', offset_bps) | ('compensate', cap_bps) | None."""
    if ev['status'] != WORKING or residual(ev) <= EPS: return None
    if now >= ev['deadline']: return ('compensate', cfg.compensation_cap * 1e4)
    if now < ev['next_attempt']: return None
    offs = cfg.hedge_ioc_offsets_bps
    return ('ioc', offs[min(len(ev['attempts']), len(offs) - 1)])


def apply_ioc(ev, now, book, offset_bps, cfg, dust=0.):
    """One perp IOC for the residual only."""
    buy = not ev['opening']; q = residual(ev)
    limit = ioc_limit(book, buy, offset_bps, ev.get('ref_touch'))
    mark_pending(ev, 'ioc', now, limit, q)   # caller may persist here
    filled, vwap = simulate_ioc(book, buy, q, limit)
    ev['pending'] = None
    ev['hedged'] += filled
    if filled: ev['hedge_notional'] += filled * vwap
    ev['attempts'].append(dict(t=now, offset_bps=offset_bps, limit=limit, qty=q, filled=filled, vwap=vwap,
                               residual=residual(ev), perp_mid=_safe_mid(book)))
    ev['next_attempt'] = now + int(cfg.hedge_retry_seconds * 1000)
    try: ev['ref_touch'] = touch(book, 'ask' if buy else 'bid')
    except ValueError: pass
    if residual(ev) <= max(EPS, dust): finish(ev, now)
    return ev


def apply_compensation(ev, now, perp_book, spot_book, cfg, dust=0.):
    """Deadline reached with residual. Entry sells excess spot; exit buys back the rest of the perp."""
    q = residual(ev); cap = cfg.compensation_cap * 1e4
    if ev['opening']:
        book, buy, leg = spot_book, False, 'spot'
    else:
        book, buy, leg = perp_book, True, 'perp'
    limit = ioc_limit(book, buy, cap)
    mark_pending(ev, 'compensation', now, limit, q)
    filled, vwap = simulate_ioc(book, buy, q, limit)
    ev['pending'] = None
    ev['comp'] = dict(t=now, leg=leg, side='buy' if buy else 'sell', limit=limit, qty=q, filled=filled, vwap=vwap)
    if filled < q - max(EPS, dust):
        return halt(ev, now, f'partial compensation: {filled:.8g} of {q:.8g} {leg}')
    return finish(ev, now)


def finish(ev, now):
    ev['status'] = MATCHED; ev['closed_at'] = now; ev['pending'] = None
    return ev


def hedge_vwap(ev):
    return ev['hedge_notional'] / ev['hedged'] if ev['hedged'] > EPS else None


def log_row(ev):
    """Flat per-event measurement row (spec item 4 / 6)."""
    vw = hedge_vwap(ev); comp = ev.get('comp') or {}
    pm = ev['perp_mid_at_fill']
    # Positive = cost. Entry sells perp (cost if below mid); exit buys (cost if above mid).
    slip = None if vw is None else ((pm - vw) / pm if ev['opening'] else (vw - pm) / pm) * 1e4
    basis = None if vw is None else (vw / ev['spot_px'] - 1) * 1e4
    return dict(event_id=ev['id'], asset=ev['asset'], side=ev['side'], status=ev['status'],
                trade_time=ev['trade_time'], detected=ev['detected'], closed_at=ev['closed_at'],
                detection_latency_ms=ev['detected'] - ev['trade_time'],
                unmatched_ms=(ev['closed_at'] or ev['detected']) - ev['trade_time'],
                spot_px=ev['spot_px'], spot_qty=ev['spot_qty'], spot_mid_at_fill=ev.get('spot_mid_at_fill'),
                perp_mid_at_fill=pm, perp_touch_at_fill=ev['perp_touch_at_fill'],
                attempts=len(ev['attempts']), hedged_qty=ev['hedged'], hedge_vwap=vw,
                residual_after=[a['residual'] for a in ev['attempts']],
                ioc_limits=[a['limit'] for a in ev['attempts']],
                ioc_fills=[dict(t=a['t'], offset_bps=a['offset_bps'], qty=a['qty'], filled=a['filled'], vwap=a['vwap'])
                           for a in ev['attempts']],
                comp_leg=comp.get('leg'), comp_qty=comp.get('qty'), comp_filled=comp.get('filled'), comp_px=comp.get('vwap'),
                matched_qty=matched(ev), hedge_slip_bps=slip, basis_vs_spot_fill_bps=basis,
                halt_reason=ev.get('halt_reason'))
