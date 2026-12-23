"""A persistent, cash-only paper portfolio. No broker access."""
from __future__ import annotations

import datetime as dt
from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR
import json
import re
import sqlite3

import paper_quotes as quotes
import paper_stats
import paper_plan
import paper_strategy as strategies
import paper_research as research

SEED = 500_000
DAYS = 60
# Hypothetical costs, not broker rates. All accounting is in whole KRW.
FEE = D('.001')
FX_COST = D('.002')
SELL_COST_KR = D('.002')
SLIP = D('.0005')


def day(at):
    return dt.datetime.fromtimestamp(at, research.KST).date()


def session_day(market, at):
    return dt.datetime.fromtimestamp(at, quotes.ZONES[market]).date()


def value(text):
    if not isinstance(text, str) or not re.fullmatch(r'[0-9]{1,10}(?:[.][0-9]{1,6})?', text):
        raise ValueError('금액 형식')
    return quotes.positive(text)


def execution(m, price, fx, buy):
    """Return local price after slippage and net KRW per share before cash rounding."""
    unit = D(1) if m == 'KR' else D('.01')
    sign = 1 if buy else -1
    px = (price*(1 + sign*SLIP)).quantize(unit, rounding=ROUND_CEILING if buy else ROUND_FLOOR)
    costs = FEE + (FX_COST if m == 'US' else (0 if buy else SELL_COST_KR))
    return px, px*fx*(1 + sign*costs)


def validate_entry(report, raw, end, now, plan=strategies.BASE):
    r = plan['rules']
    if report['result'] != '검토' or report['timing'] != '확정' or report['basis'] not in r['bases']:
        return report['note'] or '확정 일정 또는 분석 근거 부족'
    if not day(now) < dt.date.fromisoformat(report['event_date']) <= dt.date.fromisoformat(end):
        return '운용 기간 밖의 일정'
    limit, stop, target = (value(raw[k]) for k in ('limit','stop','target'))
    prev = value(report['close_price'])
    if not (prev*(100-r['band']) <= limit*100 <= prev*(100+r['band']) and
            limit*(100-r['stopMax']) <= stop*100 <= limit*(100-r['stopMin']) and
            limit*(100+r['targetMin']) <= target*100 <= limit*(100+r['targetMax'])):
        return '모의 매수·손절·익절 가격 범위 이탈'
    if limit >= value(report['fair_low']) or target > value(report['fair_high']):
        return '추정 적정가와 매매 기준 불일치'
    if report['market'] == 'KR' and (limit%1 or stop%1 or target%1):
        return '원화 기준가는 정수만 허용'
    return ''


class Book:
    """State and its supporting event are committed together, even during recovery."""
    def __init__(self, path, now, *, readonly=False, comparison=None, end=None):
        self.choice = strategies.BASE
        self.pool = None
        self.allow_entries = True
        self.db = sqlite3.connect(path.as_uri()+'?mode=ro',uri=True) if readonly else sqlite3.connect(path)
        try:
            self.load(now,readonly,comparison,end)
        except BaseException:
            self.db.close()
            raise

    def load(self, now, readonly,comparison,end):
        with self.db:
            if not readonly:
                self.db.execute('CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY, data TEXT NOT NULL)')
                self.db.execute('CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, data TEXT NOT NULL)')
                self.db.execute('CREATE TABLE IF NOT EXISTS equity (id INTEGER PRIMARY KEY, at INTEGER, won INTEGER)')
            self.has_equity = bool(self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='equity'").fetchone())
            row = self.db.execute('SELECT data FROM state WHERE id=1').fetchone()
            if row:
                self.s = json.loads(row[0])
                if self.s['version'] != 1 or self.s['seed'] != SEED:
                    raise ValueError('장부 버전 불일치')
            else:
                if readonly or self.db.execute('SELECT 1 FROM events LIMIT 1').fetchone():
                    raise ValueError('모의 장부 상태 누락')
                self.s = dict(version=1, seed=SEED, start=now, end=str(day(now)+dt.timedelta(days=DAYS-1)),
                              cash=SEED, realized=0, asset=None, closed=0, wins=0, day='', usage={},
                              excluded=[], report=None, last=now)
                if comparison is not None:
                    self.s.update(comparison=strategies.validate(comparison),end=end)
                self.save(now, '시작', '모의 원금 500,000원')
        if self.s['asset']:
            strategies.validate(strategies.current(self.s,None))
        self.check(now)

    def positions(self):
        return ([self.s['asset']] if self.s['asset'] else [])+self.s.get('others',[])

    def focus(self,asset):
        if asset is not self.s['asset']:
            others=[a for a in self.positions() if a is not asset]
            if asset not in self.positions():
                raise ValueError('보유 종목 변경')
            self.s.update(asset=asset,others=others)

    def remove(self):
        self.s['asset']=self.s['others'].pop(0) if self.s.get('others') else None

    def room(self):
        positions=self.positions()
        return (self.allow_entries and self.choice is not None and len(positions)<self.choice['rules'].get('slots',1)
                and all(a['qty'] and a.get('strategy',strategies.BASE)==self.choice for a in positions)
                and strategies.budget(self.s,self.choice)>0)

    def research_state(self,state,m,now,limits):
        # At most one new order at once. Rotate reviews by last review time, even across restarts.
        assets=sorted(self.positions(),key=lambda a:a.get('reviewed',a.get('bought',0)))
        if not assets:
            return state
        choices=([None] if self.room() else [])+[a for a in assets if a['market']==m]
        if not choices:
            return state
        views=[dict(state,asset=a) for a in choices]
        def priority(view):
            due,_=paper_plan.eligibility(view,m,now,limits,self.choice)
            return due if due is not None else float('inf')
        return min(views,key=priority)

    def check(self, now):
        s = self.s
        positions=self.positions()
        cost=sum(a.get('cost',0) for a in positions)
        if s.get('others'):
            if (not s['asset'] or len({a['symbol'] for a in positions})!=len(positions)
                    or sum(not a['qty'] for a in positions)>1
                    or len(positions)>s['asset']['strategy']['rules'].get('slots',1)
                    or any(strategies.validate(a['strategy'])!=s['asset']['strategy'] for a in positions)):
                raise ValueError('보유 목록 대조 실패')
        if (now < s['last'] or type(s['cash']) is not int or s['cash'] < 0
                or s['cash'] + cost != SEED + s['realized']):
            raise ValueError('모의 시각 또는 잔고 대조 실패')

    def save(self, now, kind='', reason='', *, plan=None, **fields):
        self.check(now)
        self.s['last'] = now
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO state VALUES(1,?)',(json.dumps(self.s,ensure_ascii=False),))
            # Keep the intraday path, including unrealized drawdowns and exit costs.
            last = self.db.execute('SELECT won FROM equity ORDER BY id DESC LIMIT 1').fetchone()
            equity = self.equity()
            if last != (equity,):
                self.db.execute('INSERT INTO equity(at,won) VALUES(?,?)',(now,equity))
            if kind:
                if kind!='시작':
                    item = plan or strategies.current(self.s, self.choice) or strategies.BASE
                    fields.update(strategyId=item['id'],strategyLabel=strategies.label(item))
                event = dict(at=now, kind=kind, reason=reason, cash=self.s['cash'],
                             realized=self.s['realized'], **fields)
                self.db.execute('INSERT INTO events(data) VALUES(?)',(json.dumps(event,ensure_ascii=False),))

    def events(self):
        return [json.loads(r[0]) for r in self.db.execute('SELECT data FROM events ORDER BY id')]

    def tick(self, now):
        self.check(now)
        s = self.s
        date = str(day(now))
        if date != s['day']:
            s.update(day=date, usage={m:dict(picks=0,reviews=0,at=s['usage'].get(m,{}).get('at',0))
                                      for m in quotes.ZONES},excluded=[])
            self.save(now)
        for a in self.positions():
            if not a['qty'] and (now >= a['until'] or date > s['end']):
                self.focus(a)
                self.cancel(now,'매수 대기 만료')
        return self.finished(now)

    def finished(self, now):
        return str(day(now)) > self.s['end'] and not self.s['asset']

    def reserve(self, now, opened, *, limits=None, selected=None):
        """Charge each GPT attempt before starting it, including failed attempts."""
        if self.tick(now) or self.s['day'] > self.s['end']:
            return None
        s=self.s
        limits=paper_stats.DEFAULT_LIMITS if limits is None else limits
        for m in quotes.ZONES:
            if selected and m!=selected['market']:
                continue
            state=selected or self.research_state(s,m,now,limits)
            a=state['asset']
            plan=strategies.current(state,self.choice)
            if plan is None or not a and s['asset'] and not self.room():
                continue
            scopes=plan['rules']['scopes']
            used=s['usage'][m]
            due,_=paper_plan.eligibility(state,m,now,limits,plan)
            key = 'reviews' if a else 'picks'
            if due is None or due>now or not opened(m, now):
                continue
            scope = 'holding' if a else scopes[used[key]%len(scopes)]
            held = {k:a[k] for k in ('symbol','venue','entry','stop','target','price','bought')} if a else None
            job = dict(time=now,market=m,held=held,scope=scope,strategy=plan,
                       cash=s['cash'] if a else strategies.budget(s,plan),
                       excluded=list(s['excluded'])+([] if a else [p['symbol'] for p in self.positions()]),end=s['end'])
            if a and plan['rules'].get('slots',1)>1:
                a['reviewed']=now
            used[key] += 1
            used['at'] = now
            self.save(now,'조사',m+' '+('보유 종목 재검토' if a else research.SIZES[scope]+' 후보 탐색'),
                      market=m,scope=scope,plan=plan)
            return job
        return None

    def decision(self, job, raw, now, *, usage=None):
        self.check(now)
        s, a = self.s, self.s['asset']
        m, held = job['market'], job['held']
        plan = strategies.validate(job.get('strategy',strategies.BASE))
        if held:
            a=next((p for p in self.positions() if p['symbol']==held['symbol'] and p['venue']==held['venue']
                    and p.get('bought')==held['bought']),None)
            if a:
                self.focus(a)
        else:
            a=None
        fits=not held and (len(self.positions())<plan['rules'].get('slots',1)
                  and all(p['qty'] and p.get('strategy',strategies.BASE)==plan for p in self.positions()))
        if not (0 <= now-job['time'] <= 1800 and session_day(m,job['time']) == session_day(m,now)
                and str(day(now)) <= s['end'] and bool(a) == bool(held)
                and (fits or held and a['bought'] == held['bought'])):
            self.save(now,'보류','조사 중 시각 또는 보유 상태 변경',tokens=usage,plan=plan)
            return
        try:
            doc = {k:raw[k] for k in research.SCHEMA['required']}
            item = research.normalize(doc,m,held['symbol'] if held else '',job['time'],ceiling=job['cash'])
            reason, action = raw['reason'],raw['action']
            if (not isinstance(reason,str) or not reason.strip() or len(reason)>600 or not reason.isprintable()
                    or action not in (('매도','보유') if held else ('매수','관망'))):
                raise ValueError
            symbol = item['symbol']
            report = dict(item, action=action, reason=reason, scope=job['scope'],venue=raw.get('venue',''))
            if action == '관망':
                report.update(watch_symbol=raw.get('watch_symbol',''),watch_venue=raw.get('watch_venue',''))
            if action in ('관망','보유'):
                s['report'] = report
                self.save(now,action,reason,symbol=symbol,report=report,tokens=usage,plan=plan)
                return
            venue = raw['venue']
            quotes.instrument(m, symbol, venue)
            if held:
                if venue != a['venue'] or {x['kind'] for x in item['sources']} != {'공시','기사'}:
                    raise ValueError
                a.update(exit_at=now,exit_reason=reason,exit_job=job['time'])
                kind = '매도 대기'
            else:
                issue = validate_entry(item, raw, s['end'], now,plan)
                if symbol in (p['symbol'] for p in self.positions()):
                    issue='이미 보유한 종목 제외'
                if symbol in s['excluded']:
                    issue = '당일 매도 종목 재진입 제외'
                if issue:
                    s['report'] = report
                    self.save(now,'보류',issue,symbol=symbol,report=report,tokens=usage,plan=plan)
                    return
                if s['asset']:
                    s['others']=self.positions()
                s['asset'] = dict(market=m,symbol=symbol,venue=venue,name=item['name'],qty=0,
                                  strategy=plan,created=now,until=now+60*plan['rules']['wait'],
                                  entry_job=job['time'],previous=item['close_price'],day=item['close_date'],
                                  limit=raw['limit'],stop=raw['stop'],target=raw['target'],at=now)
                kind = '매수 대기'
        except (ValueError,KeyError,TypeError,quotes.NoQuote):
            self.save(now,'보류','모의 판단 형식·종목·근거 확인 실패',tokens=usage,plan=plan)
            return
        s['report'] = report
        self.save(now,kind,reason,symbol=symbol,report=report,tokens=usage,plan=plan)

    def cancel(self, now, reason):
        a = self.s['asset']
        self.remove()
        self.save(now,'취소',reason,plan=a.get('strategy',strategies.BASE),
                  **{k:a[k] for k in ('market','symbol','venue','name')})

    def mark(self, q, now):
        """Only consume observations made strictly after a decision and the last quote."""
        if self.tick(now) or not self.s['asset']:
            return
        for candidate in self.positions():
            if all(q[k]==candidate[k] for k in ('market','symbol','venue')):
                self.focus(candidate)
                break
        s, a = self.s,self.s['asset']
        if (any(q[k]!=a[k] for k in ('market','symbol','venue')) or type(q['at']) is not int
                or not 0<=now-q['at']<=quotes.MAX_AGE or q['at']<=a['at']):
            raise quotes.NoQuote('새 정규장 시세 대기')
        m = a['market']
        price,fx = value(q['price']),value(q['fx'])
        if (m=='KR' and fx!=1) or (m=='US' and fx<=1):
            raise quotes.NoQuote('환율 확인 필요')
        if not a['qty']:
            prev = value(q['previous'])
            floor, min_volume = (1000,10**9) if m=='KR' else (5,10**6)
            if (q['day']!=a['day'] or prev!=value(a['previous']) or prev<floor
                    or prev*quotes.positive(q['volume'])<min_volume):
                self.cancel(now,'직전 거래일·종가 또는 유동성 조건 불일치')
                return
        a.update(at=q['at'],price=str(price),fx=str(fx),provider=q.get('provider','Yahoo'))
        if a['provider']=='Yahoo':
            a['checkedDay']=str(session_day(m,q['at']))
        stop, target = value(a['stop']),value(a['target'])
        if not a['qty']:
            px, unit = execution(m,price,fx,True)
            if price<=stop:
                self.cancel(now,'매수 전 손절 기준 이탈')
                return
            if px>value(a['limit']):
                self.save(now)
                return
            qty = int(strategies.budget(s,strategies.current(s,self.choice))//unit)
            if qty<1:
                self.cancel(now,'비용 포함 1주 매수 여력 부족')
                return
            total = int((unit*qty).to_integral_value(rounding=ROUND_CEILING))
            s['cash'] -= total
            a.update(qty=qty,entry=str(px),bought=now,cost=total)
            self.save(now,'매수','GPT 매수 한도 이내',symbol=a['symbol'],qty=qty,px=str(px),
                      market=m,fx=str(fx),total=total,quote_at=q['at'],research_at=a.get('entry_job'))
            return
        reason = ('손절 기준 도달' if price<=stop else '익절 기준 도달' if price>=target
                  else 'GPT 매도 판단' if a.get('exit_at') and q['at']>a['exit_at']
                  else '운용 기간 종료' if str(day(q['at']))>s['end'] else '')
        if not reason:
            self.save(now)
            return
        px,unit = execution(m,price,fx,False)
        total = int((unit*a['qty']).to_integral_value(rounding=ROUND_FLOOR))
        change = total - a['cost']
        self.remove()
        s.update(cash=s['cash']+total,realized=s['realized']+change,
                 closed=s['closed']+1,wins=s['wins']+int(change>0))
        s['excluded'].append(a['symbol'])
        self.save(now,'매도',reason,symbol=a['symbol'],qty=a['qty'],px=str(px),market=m,
                  plan=a.get('strategy',strategies.BASE),multiple=bool(s['asset']),
                  fx=str(fx),total=total,net=change,quote_at=q['at'],
                  research_at=a.get('exit_job') if reason=='GPT 매도 판단' else None)

    def equity(self):
        s, a = self.s, self.s['asset']
        equity = s['cash']
        for a in self.positions():
            if not a['qty']:
                continue
            _,unit = execution(a['market'],value(a['price']),value(a['fx']),False)
            equity += int((unit*a['qty']).to_integral_value(rounding=ROUND_FLOOR))
        return equity

    def snapshot(self, now=None, *, running=False):
        s, a = self.s, self.s['asset']
        events = self.events()
        history = [{k:v for k,v in e.items() if k!='report'} for e in events]
        stats = paper_stats.summarize(self,events,now or s['last'],running)
        # Public read-only dashboards never receive the user's free-form instructions.
        item = strategies.current(s,self.choice)
        summary = dict(item,rules={k:v for k,v in item['rules'].items() if k!='guide'}) if item else None
        asset = {k:v for k,v in a.items() if k!='strategy'} if a else None
        public = {k:v for k,v in s.items() if k not in ('comparison','others')}
        public['positions']=[{k:v for k,v in p.items() if k!='strategy'} for p in self.positions()]
        return dict(public,asset=asset,equity=self.equity(),events=history,stats=stats,strategy=summary,
                    budget=strategies.budget(s,item) if item and (not a or self.room()) else None,
                    usage={k:dict(v) for k,v in s['usage'].items()})
