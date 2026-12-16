"""Consistent read-only dashboard snapshots, with bounded retries."""
import sqlite3,time
from pathlib import Path
from contextlib import closing

def snapshot(path, attempts=3):
    for i in range(attempts):
        try:
            with closing(sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True,timeout=5)) as db:
                db.execute('PRAGMA busy_timeout=5000'); db.execute('BEGIN')
                row=db.execute('SELECT payload FROM state WHERE id=1').fetchone()
                hist=db.execute('SELECT * FROM equity ORDER BY t').fetchall()
                events=db.execute('SELECT t,kind,asset,detail FROM events ORDER BY id DESC LIMIT 200').fetchall()
                return row,hist,events
        except sqlite3.OperationalError:
            if i==attempts-1: raise
            time.sleep(.25*2**i)
