"""Private child process of the menu bar app. stdin is the parent's lifeline."""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
import threading
import time

if __name__ == '__main__':
    # The embedded interpreter is isolated (-I), even from the working directory.
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import paper
import paper_ai
import paper_review
import paper_analysis
import paper_insights
import paper_plan
import paper_stats
import paper_strategy as strategies
from paper_parallel import Pool,forecast_state
from paper_book import Book, day
import paper_research as research


def send(data):
    print(json.dumps(data, allow_nan=False, separators=(',', ':')), flush=True)


class DesktopBoard:
    def __init__(self, observer=None):
        self.observer = observer
        self.status = ''
        self.reports_written = None
        self.inflight = False
        self.active = None
        self.activePlan = None
        self.guard = None
        self.settings = None
        self.check_settings = 0

    def poll(self,book):
        changed = bool(self.observer and self.observer.poll())
        if time.monotonic()>=self.check_settings:
            self.check_settings = time.monotonic()+3
            changed |= self.settings!=(paper_stats.limits(paper.ROOT),paper_plan.floor(paper.ROOT),
                                      strategies.load(paper.ROOT))
        if changed:
            self.publish(book,'run',self.status)

    def update(self, book, status):
        self.status = status
        self.publish(book, 'run', status)

    def publish(self, book, mode, status, *, unstarted=False):
        now = int(time.time())
        context = contextlib.nullcontext(book.pool) if book.pool else Pool(book,paper.ROOT,readonly=True)
        with context as group:
            group.sync(now)
            data = group.snapshot(now,running=self.inflight,write=mode=='run')
            paper_review.prepare(group,data)
            library = group.library
            if mode=='ended' and not group.finished(now):
                mode,status = 'paused','비교 장부 청산 대기 · 운용을 재개하세요.'
        data['lockedStrategy'] = strategies.current(book.s,self.activePlan)
        data['mainInvestigating'] = self.inflight and 'main' in group.live
        data['strategyError'] = book.choice is None
        if data['day'] != str(day(now)):
            data['usage'] = {m:dict(picks=0, reviews=0, at=0) for m in ('KR','US')}
        if unstarted:
            data['events'] = []
        data['limits'] = paper_stats.limits(paper.ROOT)
        if self.observer:
            if self.guard and self.guard.login:
                self.observer.login = self.guard.login
            self.observer.schedule(data)
            data['tracks'] = self.observer.tracks
            data['account'] = self.observer.quota
            data['trackingWarning'] = self.observer.error
        else:
            data['tracks'] = paper_insights.read_tracks(paper.ROOT,data['start'])
        paper_review.enrich(data,now,self.observer.analysis if self.observer else paper_analysis.read(paper.ROOT))
        quota = data.get('account',{})
        threshold = paper_plan.floor(paper.ROOT)
        self.settings = data['limits'],threshold,library
        retry = 0
        if self.guard and self.guard.quota.get('at',0)>=quota.get('at',0):
            quota = self.guard.quota
            if threshold==self.guard.threshold:
                retry = self.guard.retry
        reason = paper_plan.protection(threshold,quota,now) if mode=='run' else ''
        data['account'] = quota
        data['protection'] = dict(threshold=threshold,reason=reason,retry=retry)
        def schedule(member):
            state = forecast_state(member,data['usage'],now)
            shared = group.shared_start(member,data['usage'],now,data['limits'])
            return {m:paper_plan.forecast(member.research_state(state,m,now,data['limits']),now,data['limits'],
                     mode=mode,active=self.active,blocked=reason,retry=retry,choice=member.choice,shared=shared)[m]
                    for m in ('KR','US')}
        data['nextResearch'] = schedule(book)
        for row in data['comparisons']:
            member=group.books[row['id']]
            if group.active(row['id']):
                row['nextResearch']=schedule(member)
        if mode=='run':
            version = (len(data['events']),data['equity'],str(day(now)),data['stats']['all']['active'])
            if self.reports_written!=version:
                try:
                    paper_stats.write_reports(paper.ROOT,data['stats']['days'])
                    self.reports_written = version
                except (OSError,ValueError):
                    data['reportError'] = True
        send(dict(data, mode=mode, status=status, updated=now, unstarted=unstarted))


def snapshot():
    path = paper.ROOT/'portfolio.sqlite3'
    now = int(time.time())
    exists = path.exists()
    book = Book(path if exists else ':memory:', now, readonly=exists)
    with contextlib.closing(book.db):
        if book.finished(now):
            DesktopBoard().publish(book, 'ended', '모의 운용 기간 종료 · 최종 기록')
        else:
            DesktopBoard().publish(book, 'paused', '일시정지 · 시세 확인과 GPT 조사를 중단했습니다.',
                                   unstarted=not exists)


def validate_recovery(path, now):
    # Never initialize or repair a missing/corrupt portfolio during a restart.
    with contextlib.closing(Book(path,now,readonly=True).db) as db:
        if db.execute('PRAGMA quick_check').fetchall()!=[('ok',)]:
            raise ValueError('장부 무결성 오류')
        state = json.loads(db.execute('SELECT data FROM state WHERE id=1').fetchone()[0])
        last = db.execute('SELECT data FROM events ORDER BY id DESC LIMIT 1').fetchone()
        if last is None:
            raise ValueError('운용 기록 누락')
        event = json.loads(last[0])
        if event['at']>state['last'] or any(event[k]!=state[k] for k in ('cash','realized')):
            raise ValueError('최종 장부 대조 실패')
        for used in state['usage'].values():
            if not (0<=used['at']<=state['last'] and 0<=used['picks']<=3 and 0<=used['reviews']<=3):
                raise ValueError('조사 횟수 대조 실패')


def run(cancel, *, restore=False, orphan=None):
    with paper.exclusive():
        path = paper.ROOT/'portfolio.sqlite3'
        if restore:
            validate_recovery(path,int(time.time()))
        try:
            login = paper_ai.login()
        except research.ResearchError:
            login = None  # Keep marking holdings. The preflight check will retry login.
        if not cancel.is_set():
            book = Book(path, int(time.time()))
            with contextlib.closing(book.db):
                board = DesktopBoard(paper_insights.Observer(paper.ROOT,book.s['start'],login,cancel))
                board.update(book, '모의 운용 시작 · 장부 확인 완료')
                paper.run(book, board, cancel=cancel, desktop=True,settings=paper.ROOT)
                if login:
                    try:
                        paper_stats.write_reports(paper.ROOT,book.snapshot(int(time.time()))['stats']['days'])
                    except (OSError,ValueError):
                        pass
    # Publish only committed state, after worker shutdown and lock release.
    if orphan is None or not orphan.is_set():
        snapshot()


def observe_parent(cancel, orphan=None):
    try:
        # A byte means explicit stop. Bare EOF means the supervising app disappeared.
        if not os.read(0,1) and orphan is not None and not cancel.is_set():
            orphan.set()
    finally:
        cancel.set()


def reopen_app(parent):
    bundle = Path(__file__).resolve().parents[2]
    if bundle.name!='MinuteWatch.app' or parent<=1:
        return
    time.sleep(2)
    if os.getppid()==parent:
        return
    # The worker has already released its lock and cancelled any pending model job.
    subprocess.run(['/usr/bin/open','-g',str(bundle),'--args','--recovered-host'],
                   stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=10)


def main():
    os.umask(0o077)
    if sys.argv[1:] == ['--snapshot']:
        snapshot()
    elif sys.argv[1:] in (['--run'],['--run','--supervised'],['--run','--supervised','--restore']):
        parent = os.getppid()
        orphan = threading.Event() if '--supervised' in sys.argv else None
        cancel = threading.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda *_: cancel.set())
        threading.Thread(target=observe_parent,args=(cancel,orphan),daemon=True).start()
        try:
            run(cancel,restore='--restore' in sys.argv,orphan=orphan)
        finally:
            if orphan is not None and orphan.is_set():
                reopen_app(parent)
    else:
        raise SystemExit(2)


if __name__ == '__main__':
    try:
        main()
    except BrokenPipeError:
        raise SystemExit(0)
    except research.ResearchError as err:
        send(dict(mode='error', status=str(err)))
        raise SystemExit(1)
    except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, ArithmeticError):
        send(dict(mode='error', status='모의 장부를 확인할 수 없습니다. 저장 위치와 시스템 시각을 확인하세요.'))
        raise SystemExit(1)
