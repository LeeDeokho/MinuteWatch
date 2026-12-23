"""Reconstruct paper decisions from committed events. No hindsight changes to orders."""
from decimal import Decimal as D

import paper_analysis as analysis
import paper_stats
import paper_strategy as strategies


def components(buy,sell):
    """Net change = fill-price change + currency movement + explicit costs/rounding."""
    size=buy['qty']
    px,fx=D(buy['px']),D(buy['fx'])
    end,rate=D(sell['px']),D(sell['fx'])
    price=round(size*(end-px)*fx)
    exchange=round(size*end*(rate-fx))
    return dict(price=price,exchange=exchange,costs=sell['net']-price-exchange,net=sell['net'],
                change=100*sell['net']/buy['total'],exit=sell['reason'],sold=sell['at'])


def decisions(events,book='main'):
    rows=[]
    pending={}
    opened={}
    exits={}
    for e in events:
        kind,symbol=e['kind'],e.get('symbol','')
        if kind=='매수':
            opened[symbol]=(pending.pop(symbol,None),e)
            continue
        if kind=='취소':
            entry=pending.pop(symbol,None)
            if entry:
                entry['outcome']='미체결 · '+e['reason']
            continue
        if kind=='매도':
            entry,buy=opened.pop(symbol,(None,None))
            review=exits.pop(symbol,None)
            if review and buy:
                review.update(outcome=e['reason'],result=components(buy,e))
            if entry and buy:
                entry.update(outcome=e['reason'],result=components(buy,e))
            continue
        r=e.get('report')
        if not r or 'action' not in r:
            continue
        watch=paper_stats.candidates([e])
        issuer=watch[0] if watch else r
        symbol=issuer.get('symbol','')
        venue=issuer.get('venue','')
        m=r['market']
        track='watch-'+str(e['at']) if watch and book=='main' else f"follow-{book}-{e['at']}"
        filing={k:r.get(k,'') for k in ('market','valuation_source','valuation_assumptions')}
        filing['sources']=[s for s in r.get('sources',[]) if s['kind']=='공시']
        row=dict(at=e['at'],action=r['action'],kind=kind,symbol=symbol,name=r['name'],market=m,venue=venue,
                 book=book,plan=e.get('strategyLabel',strategies.label(strategies.BASE)),
                 reason=r['reason'],note=r.get('note',''),track=track,filing=filing,
                 verify=issuer.get('verify',''),math=analysis.arithmetic(r),risk=r.get('risk',''),assumptions=r.get('valuation_assumptions',''),
                 outcome={'매수 대기':'체결 대기','매도 대기':'매도 체결 대기','보류':e['reason']}.get(kind,'이후 시세 대기'))
        row['audit']=analysis.key(row)
        rows.append(row)
        if kind=='매수 대기':
            pending[symbol]=row
        if kind=='매도 대기' and symbol in opened:
            row['outcome']='매도 체결 대기'
            exits[symbol]=row
    for symbol,(entry,buy) in opened.items():
        if entry:
            entry['outcome']='보유 중 · 미실현'
    return rows


def prepare(group,data):
    rows=[]
    for key,b in group.books.items():
        rows.extend(decisions(b.events(),key))
    rows.sort(key=lambda r:r['at'],reverse=True)
    data['reviews']=rows
    data['reviewWatch']=[dict(at=r['at'],symbol=r['symbol'],venue=r['venue'],market=r['market'],
                             verify=r['verify'],key=r['track']) for r in rows if r['symbol'] and
                         r['kind'] in ('보유','매도 대기','보류','관망') and not r['track'].startswith('watch-')]


def enrich(data,now,checks):
    tracks=data.get('tracks',{})
    for r in data['reviews']:
        r.pop('filing')
        r['evidence']=checks.get(r.pop('audit'))
        series=tracks.get(r['track'],{})
        if r['kind'] not in ('보유','매도 대기','보류','관망'):
            continue
        if series.get('split') or series.get('unsupported'):
            r['follow']='분할 또는 코드 확인 필요'
            continue
        first,last=series.get('first'),series.get('last')
        if not first or not last or not r['at']<first['at']<last['at']<=r['at']+604800 or first['px']<=0:
            r['follow']='관측 부족' if now-r['at']>604800 else '판단 이후 시세 대기'
            continue
        rate=100*(last['px']/first['px']-1)
        detail='보합'
        if rate!=0:
            if r['kind']=='보유':
                detail='보유 후 상승' if rate>0 else '보유 후 하락'
            elif r['kind']=='매도 대기':
                detail='매도 판단 후 추가 상승' if rate>0 else '매도 판단 후 하락'
            else:
                detail='놓친 상승 가능성' if rate>0 else '피한 하락 가능성'
        r.update(follow=detail,move=rate,first=first,last=last)
    data.pop('reviewWatch',None)
