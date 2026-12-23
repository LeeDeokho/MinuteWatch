"""Read-only analysis of recorded decisions, attempts and virtual fills."""
from __future__ import annotations

import datetime as dt
import json
import os
import tempfile

import paper_research as research
import paper_strategy as strategies

TOKEN_KEYS = ('input_tokens', 'cached_input_tokens', 'output_tokens')
RESULTS = {'관망','보유','매수 대기','매도 대기','보류','조사 실패'}
DEFAULT_LIMITS = {'KR':6,'US':6}


def limits(root):
    try:
        data = json.loads((root/'limits.json').read_text(encoding='utf-8'))
        if (isinstance(data,dict) and set(data)==set(DEFAULT_LIMITS)
                and all(type(n) is int and 0<=n<=6 for n in data.values())):
            return data
    except FileNotFoundError:
        return DEFAULT_LIMITS.copy()
    except (ValueError,OSError):
        pass
    return None  # Never increase a user-selected cap when settings are unreadable.


def date(at):
    return dt.datetime.fromtimestamp(at,research.KST).date()


def attempts(events, running):
    """There is one in-flight job at most. Attribute usage to its reservation, even past midnight."""
    rows = []
    pending = None
    fills = {e['research_at'] for e in events if e.get('research_at')}
    for event in events:
        kind = event['kind']
        if kind == '조사':
            pending = dict(at=event['at'],market=event.get('market',event['reason'][:2]),scope=event.get('scope',''),
                           label=event['reason'],result='중단',tokens=None,converted=event['at'] in fills)
            rows.append(pending)
        elif kind in RESULTS and pending:
            counters = event.get('tokens') or {}
            if all(type(counters.get(k)) is int and counters[k]>=0 for k in TOKEN_KEYS):
                pending['tokens'] = {k:counters[k] for k in TOKEN_KEYS}
            pending.update(result=kind,completed=event['at'],symbol=event.get('symbol',''))
            pending = None
    if running and pending:
        pending['result'] = '진행 중'
    return rows


def usage(rows):
    measured = [r['tokens'] for r in rows if r['tokens'] is not None]
    failed = sum(r['result']=='조사 실패' for r in rows)
    stopped = sum(r['result']=='중단' for r in rows)
    active = sum(r['result']=='진행 중' for r in rows)
    return dict(total=len(rows),measured=len(measured),failed=failed,stopped=stopped,active=active,
                success=len(rows)-failed-stopped-active,converted=sum(r['converted'] for r in rows),
                **{m:sum(r['market']==m for r in rows) for m in DEFAULT_LIMITS},
                **{k:sum(t[k] for t in measured) for k in TOKEN_KEYS})


def candidates(events):
    items = []
    for e in events:
        r = e.get('report',{})
        if e['kind']=='취소':
            r = e
        elif e['kind'] not in ('관망','보류') or not r or r.get('scope')=='holding':
            continue
        m,name = r.get('market'), r.get('name','')
        symbol = r.get('watch_symbol') or r.get('symbol','')
        venue = r.get('watch_venue') or r.get('venue','')
        # Old reports may omit a ticker entirely. Only accept a known exact issuer,
        # and require a matching provider name before recording the first price.
        verify = ''
        if not symbol and (m,name)==('US','엔비디아 (NVIDIA Corporation)'):
            symbol,venue,verify = 'NVDA','NASDAQ','NVIDIA Corporation'
        if not name and not symbol:
            continue
        items.append(dict(at=e['at'],market=m,symbol=symbol,name=name,venue=venue,
                          kind=e['kind'],verify=verify,key='watch-'+str(e['at'])))
    return items


def summarize(book,events,now,running):
    state = book.s
    today = date(now)
    monday = today - dt.timedelta(days=today.weekday())
    rows = attempts(events,running)
    by_date = {}

    def daily(at):
        key = str(date(at))
        return by_date.setdefault(key,dict(day=key,buys=0,sells=0,realized=0,decisions=[],last=at))

    seed = state['seed']
    daily(state['start'])['equity'] = seed
    closed, opened = [], {}
    versions = {}
    for e in events:
        d = daily(e['at'])
        d['last'] = e['at']
        kind = e['kind']
        key = e.get('strategyId','base')
        label = e.get('strategyLabel',strategies.label(strategies.BASE))
        result = versions.setdefault(key,dict(label=label,research=0,closed=0,wins=0,net=0,returns=[]))
        if kind=='조사':
            result['research'] += 1
        if kind in RESULTS or kind in ('매수','매도','취소'):
            d['decisions'].append(dict(at=e['at'],kind=kind,reason=e['reason'],strategy=label,
                                       name=e.get('symbol') or e.get('report',{}).get('name','')))
        if kind == '매수':
            d['buys'] += 1
            opened[e['symbol']] = e
        elif kind == '매도':
            d['sells'] += 1
            d['realized'] += e['net']
            if not book.has_equity:
                d['equity'] = e['cash']
            result['closed'] += 1
            result['wins'] += int(e['net']>0)
            result['net'] += e['net']
            entry=opened.pop(e['symbol'],None)
            if entry:
                closed.append((e['net']/entry['total']*100,e['at']-entry['at']))
                result['returns'].append(closed[-1][0])

    high, drawdown = seed, 0
    path = book.db.execute('SELECT at,won FROM equity ORDER BY id') if book.has_equity else ()
    # Orders before the update have no intraday prices. Use their realized balances.
    points = [(e['at'],e['cash']) for e in events if e['kind']=='매도']
    if book.has_equity and any(e.get('multiple') for e in events):
        points=[]
    points.extend(path)
    points.append((now,book.equity()))
    for at,won in sorted(points,key=lambda p:p[0]):
        high = max(high,won)
        drawdown = min(drawdown,100*(won-high)/high)
        d = daily(at)
        d['equity'] = won
        d['last'] = max(at,d['last'])
    prior = seed
    grouped = {}
    for row in rows:
        grouped.setdefault(str(date(row['at'])),[]).append(row)
    days = []
    for key in sorted(by_date):
        d = by_date[key]
        d.setdefault('equity',prior)
        d['change'] = d['equity']-prior
        d['usage'] = usage(grouped.get(key,[]))
        prior = d['equity']
        days.append(d)
    count = len(closed)
    for result in versions.values():
        rates = result.pop('returns')
        result['mean'] = sum(rates)/len(rates) if rates else None
    return dict(days=days,attempts=rows,today=days[-1]['usage'],strategies=versions,
                week=usage([r for r in rows if monday<=date(r['at'])<=today]),
                since=str(monday),all=usage(rows),watch=candidates(events),
                performance=dict(win=100*state['wins']/count if count else None,
                                 mean=sum(r for r,_ in closed)/count if count else None,
                                 holding=round(sum(s for _,s in closed)/count) if count else None,
                                 drawdown=drawdown))


def write_reports(root,days):
    """Idempotent Korean daily summaries. Only update a file if its content changed."""
    folder = root/'Reports'
    folder.mkdir(mode=0o700,parents=True,exist_ok=True)
    for d in days:
        u = d['usage']
        text = [f"# MinuteWatch 모의 운용 일지 · {d['day']} (한국 시간)",'',
                f"- 평가자산 {d['equity']:,}원 · 전 기록일 대비 {d['change']:+,}원",
                f"- 모의 매수 {d['buys']}건 · 매도 {d['sells']}건 · 실현 순손익 {d['realized']:+,}원",
                f"- GPT 조사 {u['total']}회 (한국 {u['KR']}회 · 미국 {u['US']}회)",
                f"- 응답 {u['success']}회 · 실패 {u['failed']}회 · 중단 {u['stopped']}회 · 진행 중 {u['active']}회",
                f"- 조사 후 체결 {u['converted']}건 · 조사 시작일 기준",
                (f"- 측정 {u['measured']}/{u['total']}건 · 입력 {u['input_tokens']:,} "
                 f"(캐시 {u['cached_input_tokens']:,} 포함) · 출력 {u['output_tokens']:,} 토큰"
                 if u['measured'] else '- 토큰 측정 기록 없음'),'','## 판단과 거래','']
        for e in d['decisions']:
            stamp = dt.datetime.fromtimestamp(e['at'],research.KST).strftime('%H:%M')
            text.append(f"- {stamp} {e['kind']} {e['name']} · {e['reason']} · {e['strategy']}")
        if not d['decisions']:
            text.append('기록된 판단과 거래가 없습니다.')
        content = '\n'.join(text)+'\n'
        path = folder/(d['day']+'.md')
        if path.exists() and path.read_text(encoding='utf-8') == content:
            continue
        with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=folder,delete=False) as tmp:
            tmp.write(content)
        os.replace(tmp.name,path)
