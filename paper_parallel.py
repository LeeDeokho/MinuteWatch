"""A single scheduler for independent paper ledgers, with account-wide call accounting."""
from __future__ import annotations

import datetime as dt
import json
from contextlib import closing
import re
import sqlite3

from paper_book import Book, day
import paper_plan
import paper_stats
import paper_strategy as plans


def combine(rows):
    """One supervisor starts at most one model invocation per tick, including after recovery."""
    calls = {}
    for record in rows:
        key = record['at'],record['market']
        if key not in calls:
            calls[key] = dict(record,participants=1)
            continue
        call = calls[key]
        call['participants'] += 1
        call['converted'] |= record['converted']
        if record.get('tokens'):
            call['tokens'] = record['tokens']
        if call['result']!=record['result'] and call['result']!='진행 중':
            call['result'] = '공동 판단' if record['result']!='진행 중' else '진행 중'
    result = sorted(calls.values(),key=lambda x:x['at'])
    for call in result:
        if call['participants']>1:
            call['label'] += f" · {call['participants']}개 장부"
    return result


def counts(calls, now):
    used = {market:dict(picks=0,reviews=0,at=0) for market in paper_stats.DEFAULT_LIMITS}
    for call in calls:
        row = used[call['market']]
        row['at'] = max(row['at'],call['at'])
        if day(call['at'])==day(now):
            row['reviews' if call['scope']=='holding' else 'picks'] += 1
    return used


def forecast_state(book, total, now):
    # The daily cap is shared, but a strategy's own interval and scope rotation are local.
    usage = {m:dict(v,at=book.s['usage'].get(m,{}).get('at',0)) for m,v in total.items()}
    return dict(book.s,usage=usage,day=str(day(now)))


class Pool:
    def __init__(self, main, root, *, readonly=False):
        self.main,self.root,self.readonly = main,root,readonly
        self.books = {'main':main}
        self.errors = {}
        self.enabled = {}
        self.live = set()
        self.library = None
        self.reports = {}
        self.messages = {}

    def __enter__(self):
        self.main.pool = self
        return self

    def __exit__(self,*_):
        self.main.pool = None
        for key,book in self.books.items():
            if key!='main':
                book.db.close()

    def open_book(self, path, item, now):
        fresh = not path.parent.exists()
        if not fresh:
            # An existing slot may never be re-seeded even if its DB has been lost.
            with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as check:
                if check.execute('PRAGMA quick_check').fetchone()!=('ok',):
                    raise ValueError
                saved=json.loads(check.execute('SELECT data FROM state WHERE id=1').fetchone()[0])
                last=json.loads(check.execute('SELECT data FROM events ORDER BY id DESC LIMIT 1').fetchone()[0])
                original=plans.validate(saved['comparison'])
                if (original['id']!=path.parent.name or item is not None and item!=original or
                        saved['end']!=self.main.s['end'] or last['at']>saved['last'] or
                        any(last[k]!=saved[k] for k in ('cash','realized'))):
                    raise ValueError
        elif self.readonly or not item or str(day(now))>self.main.s['end']:
            return None
        else:
            path.parent.mkdir(mode=0o700,parents=True,exist_ok=False)
        b=Book(path,now,readonly=self.readonly,comparison=item,end=self.main.s['end'])
        b.choice=b.s['comparison']
        return b

    def sync(self,now):
        lib = self.library = plans.load(self.root)
        self.main.choice = plans.selected(lib)
        if self.root is None:
            return
        self.enabled = lib['parallel'] if lib else {}
        items = {p['id']:p for p in lib['items']} if lib else {}
        folder = self.root/'Parallel'
        keys = list(self.enabled)
        # Only a roster lives beside the main ledger. A lost directory must not
        # silently create another 500,000 won or erase an already charged attempt.
        db = self.main.db
        registered = {}
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='parallel_roster'").fetchone():
            registered = dict(db.execute('SELECT slot,started FROM parallel_roster'))
        for key in registered:
            if not re.fullmatch('base|s[1-9][0-9]*',key):
                self.errors['roster']='비교 목록 확인 필요'
                continue
            if key not in keys:
                self.errors[key]='전략 설정 누락'
                keys.append(key)
            if not (folder/key/'portfolio.sqlite3').is_file():
                self.errors[key]='기존 장부 누락'
        # Missing settings must never strand a holding or reset already spent daily quota.
        if folder.exists():
            for path in sorted(folder.iterdir()):
                if re.fullmatch('base|s[1-9][0-9]*',path.name) and path.name not in keys:
                    keys.append(path.name)
                    self.errors[path.name]='전략 설정 누락'
        for key in keys:
            if key in self.books:
                continue
            path=folder/key/'portfolio.sqlite3'
            if not path.parent.exists() and (key in registered or not self.enabled.get(key)):
                continue
            try:
                b=self.open_book(path,items.get(key),now)
                if b:
                    self.books[key]=b
                    if key in registered and b.s['start']!=registered[key]:
                        self.errors[key]='장부 시작 시각 불일치'
                    elif key not in registered and not self.readonly:
                        with db:
                            db.execute('CREATE TABLE IF NOT EXISTS parallel_roster(slot TEXT PRIMARY KEY,started INTEGER NOT NULL)')
                            db.execute('INSERT INTO parallel_roster VALUES(?,?)',(key,b.s['start']))
            except (ValueError,KeyError,TypeError,OSError,sqlite3.Error,ArithmeticError):
                self.errors[key]='장부 무결성 확인 필요'

        for key,b in self.books.items():
            b.allow_entries=key=='main' or self.enabled.get(key,False)

    def active(self,key):
        return key=='main' or self.enabled.get(key,False) or self.books[key].s['asset'] is not None

    def finished(self,now):
        return all(b.finished(now) for b in self.books.values())

    def shared_start(self,b,total,now,limits):
        # A late join or a shorter custom interval must not spend the remaining
        # shared slots ahead of an upcoming main-book pick (or review).
        times={}
        if b is not self.main:
            for m in paper_stats.DEFAULT_LIMITS:
                state=self.main.research_state(forecast_state(self.main,total,now),m,now,limits)
                other=b.research_state(forecast_state(b,total,now),m,now,limits)
                if bool(state['asset'])==bool(other['asset']):
                    times[m]=paper_plan.eligibility(state,m,now,limits,self.main.choice)[0] or 0
        return times

    def reserve(self,now,opened,limits):
        if limits is None or self.errors or self.library is None:
            return []
        calls = combine(r for b in self.books.values() for r in paper_stats.attempts(b.events(),False))
        total = counts(calls,now)
        for m in paper_stats.DEFAULT_LIMITS:
            due=[]
            for key,b in self.books.items():
                if not self.active(key):
                    continue
                state = b.research_state(forecast_state(b,total,now),m,now,limits)
                at,_=paper_plan.eligibility(state,m,now,limits,b.choice)
                if at is not None and at<=now and self.shared_start(b,total,now,limits).get(m,0)<=now:
                    due.append((key,b,state))
            if not due or not opened(m,now):
                continue
            # A single invocation is either a new pick or a review, never charged as both.
            reviewing=bool(due[0][2]['asset'])
            batch=[]
            for key,b,state in due:
                if bool(state['asset'])!=reviewing:
                    continue
                job=b.reserve(now,lambda market,_: market==m,limits=limits,selected=dict(state,market=m))
                if job:
                    batch.append((key,job))
            if batch:
                self.live={key for key,_ in batch}
                return batch
        return []

    def accept(self,batch,answers,now,tokens,error=''):
        for i,(key,job) in enumerate(batch):
            b=self.books[key]
            # The model reports combined tokens. Attribute them once, never per portfolio.
            usage=tokens if i==0 else None
            if answers[i] is None:
                b.save(now,'조사 실패',error or '공동 응답에서 해당 전략 판단을 확인할 수 없습니다.',
                       tokens=usage,plan=job['strategy'])
            else:
                b.decision(job,answers[i],now,usage=usage)
            self.messages[key]=b.events()[-1]['reason']
        self.live=set()
        return self.messages[batch[0][0]]

    def snapshot(self,now,*,running=False,write=False):
        data = self.main.snapshot(now,running=running and ('main' in self.live or not self.live))
        data['comparisons']=[]
        data['activeBooks']=sum(self.active(k) for k in self.books)
        data['comparisonErrors']=self.errors
        if len(self.books)==1:
            return data
        entries=[]
        for key,b in self.books.items():
            view=data if key=='main' else b.snapshot(now,running=key in self.live)
            st=view['stats']
            entries.extend(st['attempts'])
            if key=='main':
                continue
            fields=('seed','start','end','equity','cash','realized','closed','wins','asset','report','strategy','events','budget','positions')
            summary={k:view[k] for k in fields}
            summary.update(id=key,enabled=self.enabled.get(key,False),investigating=key in self.live,
                           performance=st['performance'],message=self.messages.get(key,''),
                           calls=st['all']['total'],finished=b.finished(now))
            data['comparisons'].append(summary)
            if write:
                signature=(len(view['events']),view['equity'],str(day(now)),key in self.live)
                if self.reports.get(key)!=signature:
                    try:
                        paper_stats.write_reports(self.root/'Parallel'/key,st['days'])
                        self.reports[key]=signature
                    except (OSError,ValueError):
                        data['reportError']=True
        st=data['stats']
        calls=combine(entries)
        today=day(now)
        monday=today-dt.timedelta(days=today.weekday())
        st.update(attempts=calls,all=paper_stats.usage(calls),
                  today=paper_stats.usage([r for r in calls if day(r['at'])==today]),
                  week=paper_stats.usage([r for r in calls if monday<=day(r['at'])<=today]))
        data['usage']=counts(calls,now)
        data['day']=str(today)
        return data
