"""Optional last-session limit sell. No market orders, retries or blanket cancellation."""
from __future__ import annotations
import datetime as dt
from decimal import Decimal as D
import os
import re
import secrets

import capital
import market
import pair
from pair import require, Stop, KST
from rules import eligible


def last_window(feed,m,expiry,now):
    tz=KST if m=='KR' else market.ET
    day=dt.datetime.fromtimestamp(now,tz).date().isoformat()
    cal=feed.get('market-calendar/'+m,date=day)
    span=market.session(m,day,cal)
    following=cal.get('nextBusinessDay')
    if not span or not following or not following.get('date') or following['date']<=day:
        return None
    next_span=market.session(m,following['date'],dict(today=following))
    if not next_span:
        return None
    end=span[1]
    if dt.datetime.fromtimestamp(end,KST).date()<=expiry<dt.datetime.fromtimestamp(next_span[1],KST).date():
        return end
    return None


def ownership(api,seq,t,key):
    h=api.get('holdings',seq)['items']
    require(len(h)==1 and h[0]['symbol']==t.symbol and h[0]['currency']==t.unit
            and h[0]['marketCountry']==t.market and pair.amount(h[0]['quantity'])==t.qty,'마감 전 보유 수량 불일치')
    o=api.get('orders',seq,status='OPEN')
    require(o['orders']==[] and o['hasNext'] is False and not o.get('nextCursor'),'마감 전 미체결 주문 존재')
    c=api.get('conditional-orders',seq,status='OPEN')
    require(c['hasNext'] is False and not c.get('nextCursor'),'진행 조건 추가 확인 필요')
    if key:
        rows=c['conditionalOrders']
        require(len(rows)==1 and rows[0]['conditionalOrderId']==key and rows[0]['status']=='WATCHING'
                and rows[0]['symbol']==t.symbol,'마감 대상 조건 감시 확인 불가')
    else:
        require(c['conditionalOrders']==[],'조건 취소 완료 확인 불가')
        cash=api.get('sellable-quantity',seq,symbol=t.symbol)
        require(pair.amount(cash['sellableQuantity'],True)==t.qty,'마감 매도 가능 수량 불일치')


def sell_price(run,t):
    ob=run.feed.get('orderbook',symbol=t.symbol)
    last=pair.only(run.feed.get('prices',symbols=t.symbol),'마감 현재가 확인 불가')
    eligible(last['symbol']==t.symbol and last['currency']==t.unit,'현재가 통화 불일치')
    now=run.clock()
    ref=pair.amount(last['lastPrice'])
    spread,reason=market.book_check(ob,t.market,now,float(ref),.3)
    eligible(not reason and spread is not None,'마감 호가 불안정')
    stamp=min(market.epoch(last['timestamp']),market.epoch(ob['timestamp']))
    eligible(0<=now-stamp<=10 and market.epoch(last['timestamp'])<=now,'마감 시세 지연')
    bid=max(pair.amount(x['price']) for x in ob['bids'] if pair.amount(x['volume'],True)>0)
    eligible(bid%pair.tick(bid,t.market)==0,'마감 호가 단위 오류')
    return bid,stamp


def attempt(run,state,view):
    """Return True only if the exit was registered. A lost response blocks all further writes."""
    t,key=run.active
    g=run.grant
    if not g.plan.close_out or state.state not in ('protect','holding') or not state.buy:
        return False
    end=last_window(run.feed,t.market,t.expiry,run.clock())
    if not end or not end-900<=run.clock()<end-180:
        return False
    api=run.reader
    ownership(view,g.seq,t,key)
    price,stamp=sell_price(run,t)
    if run.ledger:
        view.audit(key,watched=True)
    require(isinstance(key,str) and re.fullmatch('[a-zA-Z0-9_-]{1,300}',key),'마감 대상 ID 오류')
    oid=secrets.token_hex(16)
    def barrier():
        run.guard()
        require(run.active==(t,key) and not run.exit_order and run.date()<=t.expiry
                and end-900<=run.clock()<end-120 and 0<=run.clock()-stamp<=15,'마감 주문 검증 시간 경과')
    barrier()
    path=run.root/'pending.txt'
    with path.open('x',encoding='ascii') as f:
        f.write(oid+'\n')
        f.flush()
        os.fsync(f.fileno())
    try:
        run.log('closing',identifier=key,buy_id=state.buy.ref,request=oid)
        api.cancel_watched(g.seq,key,barrier)
        ownership(view,g.seq,t,None)
        current,stamp=sell_price(run,t)
        if run.ledger:
            view.audit(None)
        # Limit slippage between the two fresh best bid snapshots.
        require(current>=price*D('.997'),'취소 중 가격 급변 · 토스 보유 상태 확인')
        response=api.sell_day(g.seq,t,current,oid,barrier)
        ref=response['orderId']
        require(response.get('clientOrderId')==oid and isinstance(ref,str)
                and re.fullmatch('[A-Za-z0-9_-]{1,300}',ref) and
                ref not in run.refs and ref!=state.buy.ref,'마감 주문 응답 불일치')
        run.log('close_order',identifier=key,buy_id=state.buy.ref,order=ref,price=current,request=oid)
        run.exit_order=(state.buy.ref,ref,current)
        run.note=t.symbol+' 만료 전 지정가 매도 접수 · 전량 체결 대기'
        path.unlink()
    except (Exception,KeyboardInterrupt) as err:
        raise Stop('마감 전환 미확인 · 기존 보호 조건이 해제됐을 수 있습니다. 토스에서 즉시 확인하세요.') from err
    return True


def result(api,seq,t,exit_order,*,historical=False):
    buy_id,sell_id,px=exit_order
    buy=capital.order(api,seq,buy_id,t,'BUY',t.buy)
    sell=capital.order(api,seq,sell_id,t,'SELL',px)
    if buy=='costs' or sell=='costs':
        return capital.Result('costs')
    require(isinstance(buy,capital.Fill),'마감 매수 내역 확인 필요')
    if sell is None:
        return capital.Result('selling',buy)
    require(isinstance(sell,capital.Fill),'마감 매도 체결 불가 · 보유 상태 확인')
    if not historical:
        pair.flat(api,seq)
    return capital.Result('closed',buy,sell)
