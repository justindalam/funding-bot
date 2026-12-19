"""Optional Telegram control for simulated positions only.

Polling never accesses portfolio state. The monitor is the sole command
consumer; replies are queued only after its SQLite transaction commits.
"""
import os
import queue
import threading
from collections import deque

import requests

from .engine import close_position, defer_funding, equity, margin_ratio

HELP = 'Commands: STATUS, HALT, RESUME, EXIT <ASSET>, EXIT ALL, WEEKLY, HELP'


def parse_command(text):
    words = text.strip().upper().split()
    if len(words) == 1 and words[0] in ('STATUS', 'HALT', 'RESUME', 'HELP', 'WEEKLY'):
        return words[0], None
    if len(words) == 2 and words[0] == 'EXIT':
        return 'EXIT', words[1]
    return 'UNKNOWN', None


class TelegramTransport:
    def __init__(self, token, chat_id):
        self._url = 'https://api.telegram.org/bot' + token + '/'
        self._chat_id = chat_id

    def _call(self, method, payload, timeout):
        # Never propagate requests exceptions, URLs, response bodies or secrets.
        try:
            response = requests.post(self._url + method, json=payload, timeout=timeout)
            response.raise_for_status()
            data = response.json()
            if not data.get('ok'):
                raise ValueError()
            return data['result']
        except Exception:
            raise RuntimeError('Telegram request failed') from None

    def updates(self, offset):
        return self._call('getUpdates', {'offset': offset, 'timeout': 10,
                          'allowed_updates': ['message']}, 15)

    def send(self, text):
        self._call('sendMessage', {'chat_id': self._chat_id, 'text': text}, 10)


class TelegramControl:
    def __init__(self, transport, chat_id):
        self.transport = transport
        self.chat_id = str(chat_id)
        self.offset = 0
        self._commands = deque()
        self._lock = threading.Lock()
        self._outgoing = queue.Queue()

    @classmethod
    def from_env(cls):
        token = os.environ.get('TELEGRAM_BOT_TOKEN')
        chat = os.environ.get('TELEGRAM_CHAT_ID')
        if not token or not chat:
            return None
        return cls(TelegramTransport(token, chat), chat)

    def poll_once(self):
        for update in self.transport.updates(self.offset):
            update_id = update.get('update_id')
            if not isinstance(update_id, int) or update_id < self.offset:
                continue
            message = update.get('message') or {}
            text = message.get('text')
            if str((message.get('chat') or {}).get('id')) == self.chat_id and isinstance(text, str):
                with self._lock:
                    self._commands.append(parse_command(text))
            self.offset = update_id + 1

    def pending(self):
        with self._lock:
            return list(self._commands)

    def acknowledge(self, count):
        with self._lock:
            for _ in range(count):
                self._commands.popleft()

    def send(self, message):
        self._outgoing.put(message[:4000])

    def _deliver(self, message):
        try:
            self.transport.send(message)
        except Exception:
            # Do not log a transport exception: it may include the token URL.
            print('Telegram delivery failed', flush=True)

    def flush(self):
        while True:
            try:
                message = self._outgoing.get_nowait()
            except queue.Empty:
                return
            self._deliver(message)

    def start(self, stop):
        def poll():
            while not stop.is_set():
                try:
                    self.poll_once()
                except Exception:
                    print('Telegram polling failed', flush=True)
                    stop.wait(2)

        def deliver():
            while not stop.is_set() or not self._outgoing.empty():
                try:
                    message = self._outgoing.get(timeout=.5)
                except queue.Empty:
                    continue
                self._deliver(message)

        threads = [threading.Thread(target=fn, daemon=True) for fn in (poll, deliver)]
        for thread in threads:
            thread.start()
        return threads


def state_summary(s, markets):
    lines = ['PAPER status',
             f"Cash: ${s['cash']:,.2f} | Equity: ${equity(s, markets):,.2f}",
             f"Total settled funding: ${s['funding']:+,.2f}",
             f"Engine halt: {'ON' if s['halt'] else 'OFF'} | Operator halt: {'ON' if s.get('operator_halt') else 'OFF'}",
             'Margin mode: '+s.get('margin_mode','isolated'),
             'Entry blocked: '+(', '.join(sorted(s.get('entry_blocked',set()))) or 'None'),
             'Open positions:']
    lines.extend(f"{a}: margin {margin_ratio(p,s.get('margin_mode','isolated'),markets.get(a,{}).get('spot') or p['last_spot'],markets.get(a,{}).get('mark') or p['last_mark']):.1%} | funding ${p['funding']:+.2f}"
                 for a, p in sorted(s['positions'].items()))
    if not s['positions']:
        lines.append('None')
    return '\n'.join(lines)


SUMMARY_KINDS = ('entry','exit','margin','alert')
MAX_SUMMARY_EVENTS = 18


def summary_since_last(store,s,markets,extra=()):
    """Include committed events and, for commands, events in the current tick.

    STATUS never consumes the hourly event cursor. The hourly caller advances
    it in the same transaction as its ledger write.
    """
    cursor=s.get('telegram_summary_event_id',0)
    where="WHERE id>? AND kind IN ('entry','exit','margin','alert')"
    count=store.db.execute('SELECT COUNT(*) FROM events '+where,(cursor,)).fetchone()[0]
    rows=store.db.execute('SELECT kind,asset,detail FROM events '+where+
                          ' ORDER BY id DESC LIMIT ?',(cursor,MAX_SUMMARY_EVENTS)).fetchall()
    extra=[e for e in extra if e[0] in SUMMARY_KINDS]
    events=(list(reversed(rows))+extra)[-MAX_SUMMARY_EVENTS:]
    lines=[state_summary(s,markets),'Events since last hourly summary:']
    omitted=count+len(extra)-len(events)
    if omitted: lines.append(f'({omitted} earlier events in local log)')
    for kind,asset,detail in events:
        compact=' '.join(detail.split())[:140]
        lines.append(f'{kind.upper()} {asset}: {compact}')
    if not events: lines.append('None')
    return '\n'.join(lines)


def major_event(kind,asset,detail):
    """Risk events that warrant an immediate post-commit notification."""
    if kind=='margin': return True  # margin warning triggered a top-up attempt
    if kind=='exit' and any(reason in detail.lower() for reason in ('emergency margin exit','basis blowout')): return True
    return kind=='alert' and not detail.lower().startswith('negative settled funding:')


def send_major_events(control,events):
    if control is None: return
    for kind,asset,detail in events:
        if major_event(kind,asset,detail):
            label='Margin warning: ' if kind=='margin' else ''
            control.send(f'PAPER RISK | {kind.upper()} {asset}: {label}{detail}')


def execute_command(command, s, cfg, markets, t, emit):
    """Called only inside the monitor's state transaction."""
    name, asset = command
    if name == 'HALT':
        s['operator_halt'] = True
        s['confirm'] = {}
        for a,o in list(s.get('maker_orders',{}).items()):
            if o['opening'] and not o.get('exec_id'):  # a filled spot leg is not a resting order
                del s['maker_orders'][a]
                emit('cancel',a,'Pending maker entry canceled by operator halt')
        result = 'HALT: new entries disabled; existing positions remain open.'
    elif name == 'RESUME':
        s['operator_halt'] = False
        result = 'RESUME: operator halt cleared.'
        if s['halt']:
            result += ' Engine halt remains active; entries still blocked.'
    elif name == 'EXIT':
        assets = list(s['positions']) if asset == 'ALL' else [asset] if asset in s['positions'] else []
        if not assets:
            result = 'EXIT: no open positions.' if asset == 'ALL' else f'EXIT: no open position for {asset}.'
        else:
            results = []
            for a in assets:
                p = s['positions'][a].copy()
                if s.get('maker_orders',{}).pop(a,None) is not None:
                    emit('cancel',a,'Pending maker pair canceled by operator exit')
                if close_position(s,cfg,markets,emit,a,'operator exit',t=t):
                    defer_funding(s,a,p,t)
                    results.append(f'{a}: closed at taker')
                else:
                    results.append(f'{a}: exit blocked; position remains open')
            result = 'EXIT: ' + '; '.join(results)
    elif name in ('STATUS','WEEKLY'):
        result = name
    else:
        result = HELP if name == 'HELP' else 'Unknown command. ' + HELP
    return result
