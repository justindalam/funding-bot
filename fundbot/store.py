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
    def close(self): self.db.close()
