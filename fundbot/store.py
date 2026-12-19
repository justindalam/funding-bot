import sqlite3, json, time
from contextlib import contextmanager
from pathlib import Path

class Store:
    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA busy_timeout=30000')
        self.db.executescript('''CREATE TABLE IF NOT EXISTS funding(asset TEXT,t INTEGER,rate REAL,PRIMARY KEY(asset,t));
        CREATE TABLE IF NOT EXISTS coverage(asset TEXT PRIMARY KEY,start INTEGER,end INTEGER);
        CREATE TABLE IF NOT EXISTS state(id INTEGER PRIMARY KEY CHECK(id=1),payload TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY,t INTEGER,kind TEXT,asset TEXT,detail TEXT);
        CREATE TABLE IF NOT EXISTS equity(t INTEGER PRIMARY KEY,value REAL,funding REAL,cost REAL);
        CREATE TABLE IF NOT EXISTS exec_events(id TEXT PRIMARY KEY,asset TEXT,side TEXT,status TEXT,booked INTEGER NOT NULL DEFAULT 0,updated INTEGER,payload TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS hedge_log(event_id TEXT PRIMARY KEY,asset TEXT,side TEXT,status TEXT,trade_time INTEGER,hedge_slip_bps REAL,unmatched_ms INTEGER,row TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS order_log(order_id TEXT PRIMARY KEY,asset TEXT,side TEXT,fill_rule TEXT,posted_level REAL,posted_at INTEGER,touched INTEGER NOT NULL DEFAULT 0,touched_at INTEGER,traded_through INTEGER NOT NULL DEFAULT 0,through_at INTEGER,through_volume REAL NOT NULL DEFAULT 0,filled_at INTEGER,outcome TEXT,ended_at INTEGER,last_trade_time INTEGER,last_tid INTEGER,tape_gaps INTEGER NOT NULL DEFAULT 0,reprices INTEGER NOT NULL DEFAULT 0);
        ''')
    @contextmanager
    def transaction(self):
        self.db.execute('BEGIN IMMEDIATE')
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback(); raise
    def get(self):
        row=self.db.execute('SELECT payload FROM state WHERE id=1').fetchone()
        if not row: return None
        s=json.loads(row[0])
        if 'entry_blocked' in s: s['entry_blocked']=set(s['entry_blocked'])
        return s
    def save(self,s):
        self.db.execute('INSERT OR REPLACE INTO state VALUES(1,?)',(json.dumps({**s, **({'entry_blocked':sorted(s['entry_blocked'])} if 'entry_blocked' in s else {})},allow_nan=False),))
    def event(self,t,kind,asset,detail):
        self.db.execute('INSERT INTO events(t,kind,asset,detail) VALUES(?,?,?,?)',(t,kind,asset,detail))
    def record(self,t,s,value):
        self.db.execute('INSERT OR REPLACE INTO equity VALUES(?,?,?,?)',(t,value,s['funding'],s['cost']))
    def rows(self,asset,start,end):
        return self.db.execute('SELECT t,rate FROM funding WHERE asset=? AND t>? AND t<=? ORDER BY t',(asset,start,end)).fetchall()
    # V6 execution events: the payload is the hedge.py event dict.
    def put_event(self,ev,now):
        self.db.execute('INSERT OR REPLACE INTO exec_events(id,asset,side,status,booked,updated,payload) VALUES(?,?,?,?,COALESCE((SELECT booked FROM exec_events WHERE id=?),0),?,?)',
                        (ev['id'],ev['asset'],ev['side'],ev['status'],ev['id'],now,json.dumps(ev,allow_nan=False)))
    def get_event(self,eid):
        row=self.db.execute('SELECT payload FROM exec_events WHERE id=?',(eid,)).fetchone()
        return json.loads(row[0]) if row else None
    def events_where(self,clause='1',args=()):
        return [json.loads(r[0]) for r in self.db.execute(f'SELECT payload FROM exec_events WHERE {clause} ORDER BY id',args)]
    def mark_booked(self,eid):
        self.db.execute('UPDATE exec_events SET booked=1 WHERE id=?',(eid,))
    def is_booked(self,eid):
        row=self.db.execute('SELECT booked FROM exec_events WHERE id=?',(eid,)).fetchone()
        return bool(row and row[0])
    def put_hedge_log(self,row):
        self.db.execute('INSERT OR REPLACE INTO hedge_log VALUES(?,?,?,?,?,?,?,?)',(row['event_id'],row['asset'],row['side'],row['status'],
                        row['trade_time'],row['hedge_slip_bps'],row['unmatched_ms'],json.dumps(row,allow_nan=False)))
    def order_row(self,oid):
        cur=self.db.execute('SELECT * FROM order_log WHERE order_id=?',(oid,)); row=cur.fetchone()
        return dict(zip([c[0] for c in cur.description],row)) if row else None
    def put_order_row(self,r):
        cols=list(r); self.db.execute(f'INSERT OR REPLACE INTO order_log({",".join(cols)}) VALUES({",".join("?"*len(cols))})',[r[c] for c in cols])
    def close(self): self.db.close()
