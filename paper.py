import argparse,time,threading,logging,os
from logging.handlers import RotatingFileHandler
from pathlib import Path
from fundbot.runner import paper_cycle,now_hour,notify
from fundbot.risk import risk_cycle
from fundbot.config import Config
from fundbot.control import TelegramControl

def logger_for(db):
    path=Path(db).parent/'paper-errors.log'; path.parent.mkdir(parents=True,exist_ok=True)
    log=logging.getLogger('fundbot'); log.setLevel(logging.INFO)
    if not log.handlers:
        for h in (logging.StreamHandler(),RotatingFileHandler(path,maxBytes=2_000_000,backupCount=3)):
            h.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s')); log.addHandler(h)
    return log

def attempt(fn, label, failures, log):
    try: fn(); return 0
    except Exception:
        failures+=1; log.exception('%s failed (%s consecutive)',label,failures)
        if failures==3 or failures%12==0:
            try: notify('error','',f'{label}: {failures} consecutive failures; see paper-errors.log')
            except Exception: log.exception('Alert delivery failed')
        return failures

def main():
    p=argparse.ArgumentParser(); p.add_argument('--loop',action='store_true'); p.add_argument('--db',default='data/paper.sqlite'); p.add_argument('--risk-seconds',type=float,default=5); p.add_argument('--execution',choices=['taker','maker'],default=Config().execution_mode); p.add_argument('--margin-mode',choices=['isolated','shared'],default=Config().margin_mode); a=p.parse_args(); cfg=Config(execution_mode=a.execution,margin_mode=a.margin_mode)
    if a.risk_seconds<2: p.error('risk interval must be at least 2 seconds')
    log=logger_for(a.db)
    control=TelegramControl.from_env()
    if not a.loop:
        try:
            if control is not None:
                paper_cycle(a.db,cfg,control=control); control.flush()
            else: paper_cycle(a.db,cfg)
        except Exception: log.exception('Paper cycle failed'); raise
        return
    stop=threading.Event()
    telegram_threads=control.start(stop) if control is not None else []
    def monitor():
        failures=0
        while not stop.is_set():
            failures=attempt(lambda:risk_cycle(a.db,cfg,control=control) if control is not None else risk_cycle(a.db,cfg),'Risk monitor',failures,log); stop.wait(a.risk_seconds)
    thread=threading.Thread(target=monitor,daemon=True); thread.start(); failures=0
    try:
        while True:
            failures=attempt(lambda:paper_cycle(a.db,cfg,control=control) if control is not None else paper_cycle(a.db,cfg),'Strategy',failures,log)
            stop.wait(15 if failures else max(1,3600-time.time()%3600+30))
    finally:
        stop.set(); thread.join(timeout=2)
        for worker in telegram_threads: worker.join(timeout=2)
if __name__=='__main__': main()
