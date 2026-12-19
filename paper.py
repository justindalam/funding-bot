import argparse,time,threading,logging,os
from logging.handlers import RotatingFileHandler
from pathlib import Path
from fundbot.runner import paper_cycle,now_hour,notify
from fundbot.risk import risk_cycle
from dataclasses import replace
from fundbot.config import Config
from fundbot.control import TelegramControl
from fundbot.executor import Executor, startup_line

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

def paper_config(execution,margin_mode,dynamic_entry=True,spot_first=True,fill_rule='trade_through'):
    """V6 defaults: cost-aware gate (30d, 2x) and spot-first live paper execution.
    --no-spot-first keeps the gate on the V5.1 control path; both flags off is
    exactly the pre-V6 paper config."""
    cfg=Config(execution_mode=execution,margin_mode=margin_mode)
    if spot_first and not dynamic_entry:
        raise ValueError('spot-first requires the dynamic entry gate; pass --no-spot-first with --no-dynamic-entry')
    if spot_first and execution!='maker':
        raise ValueError('spot-first requires --execution maker')
    if dynamic_entry: cfg=replace(cfg,dynamic_entry=True)
    if spot_first:
        # Same portfolio settings as the V5.11 study (portfolio_study.MAIN).
        cfg=replace(cfg,variant='portfolio',max_asset_share=.75,exit_maker_offset_bps=5,idle_yield_apr=0.,
                    spot_first=True,paper_live_execution=True,paper_fill_rule=fill_rule)
    return cfg

def main():
    p=argparse.ArgumentParser(); p.add_argument('--loop',action='store_true'); p.add_argument('--db',default='data/paper.sqlite'); p.add_argument('--risk-seconds',type=float,default=5); p.add_argument('--execution',choices=['taker','maker'],default=Config().execution_mode); p.add_argument('--margin-mode',choices=['isolated','shared'],default=Config().margin_mode)
    p.add_argument('--no-dynamic-entry',action='store_true',help='disable the 30d/2x cost-aware entry gate (pre-V6 behavior)')
    p.add_argument('--no-spot-first',action='store_true',help='disable spot-first live paper execution (atomic pair fills)')
    p.add_argument('--fill-rule',choices=['trade_through','touch'],default='trade_through',help='paper maker fill rule for the posted spot order')
    p.add_argument('--exec-seconds',type=float,default=1.,help='execution worker pass interval')
    a=p.parse_args()
    try: cfg=paper_config(a.execution,a.margin_mode,not a.no_dynamic_entry,not a.no_spot_first,a.fill_rule)
    except ValueError as e: p.error(str(e))
    if a.risk_seconds<2: p.error('risk interval must be at least 2 seconds')
    if not .5<=a.exec_seconds<=10: p.error('execution worker interval must be 0.5 to 10 seconds')
    log=logger_for(a.db)
    log.info(startup_line(cfg,a.db))
    control=TelegramControl.from_env()
    if not a.loop:
        if cfg.paper_live_execution:
            log.warning('Single-cycle mode runs no execution worker: spot-first orders can post but will never fill. Use --loop.')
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
    workers=[thread]
    if cfg.paper_live_execution:
        from fundbot.market import API
        from fundbot.runner import notify as alert
        executor=Executor(a.db,cfg,API(),notify=alert)
        def execute():
            fails=0
            while not stop.is_set():
                fails=attempt(executor.cycle,'Execution worker',fails,log); stop.wait(a.exec_seconds if not fails else 5)
        worker=threading.Thread(target=execute,daemon=True); worker.start(); workers.append(worker)
    try:
        while True:
            failures=attempt(lambda:paper_cycle(a.db,cfg,control=control) if control is not None else paper_cycle(a.db,cfg),'Strategy',failures,log)
            stop.wait(15 if failures else max(1,3600-time.time()%3600+30))
    finally:
        stop.set()
        for w in workers: w.join(timeout=2)
        for worker in telegram_threads: worker.join(timeout=2)
if __name__=='__main__': main()
