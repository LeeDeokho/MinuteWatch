"""Close-of-day signals and next-session fills. No AI, order path or ledger writes."""
import datetime as dt
from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR
import json
from pathlib import Path
import sys
import time

if __name__=='__main__':
    sys.path.insert(0,str(Path(__file__).resolve().parent))

import paper_quotes as quotes
from paper_book import execution, SEED
import paper_strategy as plans


def bars(m,symbol,venue,n,now):
    doc=quotes.fetch(quotes.instrument(m,symbol,venue),'2y')
    meta=doc['meta']
    if (meta['instrumentType']!='EQUITY' or meta['exchangeName'] not in quotes.EXCHANGES[venue]
            or meta['currency']!=('KRW' if m=='KR' else 'USD') or meta['exchangeTimezoneName']!=quotes.ZONES[m].key):
        raise ValueError
    zone=quotes.ZONES[m]
    today=dt.datetime.fromtimestamp(now,zone).date()
    fx={}
    if m=='US':
        rate=quotes.fetch('KRW=X','2y')
        if rate['meta']['currency']!='KRW' or rate['meta']['instrumentType']!='CURRENCY':
            raise ValueError
        for stamp,x in zip(rate['timestamp'],rate['indicators']['quote'][0]['close'],strict=True):
            if x is not None:
                # Daily FX bar is complete before the following trading day.
                fx[dt.datetime.fromtimestamp(stamp,dt.timezone.utc).date()]=quotes.positive(x)
    q=doc['indicators']['quote'][0]
    result=[]
    indices=[i for i,t in enumerate(doc['timestamp']) if dt.datetime.fromtimestamp(t,zone).date()<today]
    for i in indices[-(n+20):]:
        at=doc['timestamp'][i]
        day=dt.datetime.fromtimestamp(at,zone).date()
        entry={k:quotes.positive(q[k][i]) for k in ('open','close','low','high')}
        if (not entry['low']<=min(entry['close'],entry['open'])<=max(entry['close'],entry['open'])<=entry['high']
                or result and str(day)<=result[-1]['day']):
            raise ValueError
        rate=D(1)
        if m=='US':
            # Leave a full intervening day so a cross-zone closing rate cannot leak into the open.
            rate=next((fx[day-dt.timedelta(days=j)] for j in range(2,8) if day-dt.timedelta(days=j) in fx),None)
        result.append(dict(entry,at=at,day=str(day),fx=rate,volume=int(q['volume'][i])))
    result=result[-(n+20):]
    if len(result)<21 or m=='US' and any(not b['fx'] or b['fx']<=1 for b in result[20:]):
        raise ValueError
    return result


def run(series,m,plan,signal='dip'):
    rules=plan['rules']
    cash=SEED
    peak=SEED
    dd=0
    realized=0
    position=None
    trades=[]
    curve=[]
    stopPct=D(rules['stopMin']+rules['stopMax'])/200
    goalPct=D(rules['targetMin']+rules['targetMax'])/200
    for idx in range(20,len(series)):
        b=series[idx]
        prev=series[idx-1]
        opening,fx=b['open'],b['fx']
        mean=sum(row['close'] for row in series[idx-20:idx])/20
        ref=prev['close']
        candidate=ref<=mean*D('.97') if signal=='dip' else ref>=mean*D('1.03')
        floor,minValue=(1000,10**9) if m=='KR' else (5,10**6)
        if not position and candidate and ref>=floor and prev['volume']*ref>=minValue:
            px,unit=execution(m,opening,fx,True)
            budget=plans.budget(dict(cash=cash,realized=realized),plan)
            qty=int(budget//unit)
            if qty and abs(px/ref-1)*100<=rules['band']:
                cost=int((unit*qty).to_integral_value(rounding=ROUND_CEILING))
                cash-=cost
                position=dict(start=b['day'],entry=float(px),cost=cost,qty=qty,
                              stop=px*(1-stopPct),target=px*(1+goalPct))
        equity=cash
        if position:
            p=position
            # If both thresholds were crossed within one bar, use the adverse one first.
            if opening<=p['stop'] or opening>=p['target']:
                raw,why=opening,'시초가 손절' if opening<=p['stop'] else '시초가 익절'
            elif b['low']<=p['stop']:
                raw,why=p['stop'],'손절'
            elif b['high']>=p['target']:
                raw,why=p['target'],'익절'
            else:
                raw,why=b['close'],'기간 종료' if idx==len(series)-1 else ''
            px,unit=execution(m,raw,fx,False)
            total=int((unit*p['qty']).to_integral_value(rounding=ROUND_FLOOR))
            equity+=total
            if why:
                gain=total-p['cost']
                cash=equity
                realized+=gain
                trades.append(dict(start=p['start'],end=b['day'],entry=p['entry'],exit=float(px),
                                   qty=p['qty'],reason=why,net=gain))
                position=None
        curve.append(equity)
        peak=max(peak,equity)
        dd=min(dd,100*(equity-peak)/peak)
    return dict(plan=plans.label(plan),cash=cash,profit=cash-SEED,rate=100*(cash-SEED)/SEED,
                trades=trades,curve=curve,drawdown=dd,wins=sum(t['net']>0 for t in trades))


def execute(request,root):
    symbol,venue,n,signal=[request[k] for k in ('symbol','venue','sessions','signal')]
    m='KR' if venue in ('KOSPI','KOSDAQ') else 'US'
    if n not in (63,126,252) or signal not in ('dip','trend'):
        raise ValueError
    quotes.instrument(m,symbol,venue)
    lib=plans.load(root)
    chosen=[p for p in lib['items'] if p['family'] not in lib['archived'] and m in p['rules']['markets']]
    if not chosen:
        raise ValueError
    series=bars(m,symbol,venue,n,int(time.time()))
    return dict(symbol=symbol,market=m,start=series[20]['day'],end=series[-1]['day'],sessions=len(series)-20,
                signal=signal,results=[run(series,m,p,signal) for p in chosen])


if __name__=='__main__':
    try:
        payload=execute(json.loads(sys.stdin.buffer.read(32769)),Path.home()/'Library/Application Support/MinuteWatch/Paper')
        print(json.dumps(payload,allow_nan=False))
    except Exception:
        print(json.dumps(dict(error='종목·거래소 및 과거 주가·환율 자료를 확인하세요. 검증 가능한 데이터가 부족합니다.')))
