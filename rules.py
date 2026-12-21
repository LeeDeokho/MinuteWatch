"""Finite cash-only policy. All amounts and limits are computed locally."""
from __future__ import annotations
import datetime as dt
import re
import time
from dataclasses import dataclass,replace
from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR
from zoneinfo import ZoneInfo

import market as data
import pair
import research
from pair import amount, require, only, KST, Ticket

class Skip(Exception):
    """A candidate did not qualify. This is never a transport retry."""


def eligible(condition, reason):
    if not condition:
        raise Skip(reason)


@dataclass(frozen=True)
class Plan:
    markets: tuple[str,...]
    days: int
    cap: int
    per_order: int
    count: int
    discount_bp: int
    exit_bp: int
    life: int

    def __post_init__(self):
        require(self.markets in (('KR',),('US',),('KR','US')), '시장 선택 오류')
        for value,low,high in [(self.days,1,62),(self.cap,1,500000),(self.per_order,1,self.cap),
                 (self.count,1,62),(self.discount_bp,10,1500),(abs(self.exit_bp),10,3000),
                 (self.life,1,self.days)]:
            require(type(value) is int and low<=value<=high, '규칙이 허용 범위를 벗어났습니다.')
        require(type(self.exit_bp) is int,'매도 조건 오류')

    def end(self,day):
        return day+dt.timedelta(days=self.days-1)

    def summary(self,day):
        return (f"{' + '.join(self.markets)} 보통주  |  {day} ~ {self.end(day)} (한국 날짜, 양끝 포함)\n"
                f"등록 시점 추정 매수비용 누적 {self.cap:,}원 · 한 번에 {self.per_order:,}원 · 최대 {self.count}쌍\n"
                f"현재가에서 {D(self.discount_bp)/100}% 낮게 매수 · 매수 지정가 대비 {D(self.exit_bp)/100:+}%에 매도\n"
                f"조건 만료는 등록일 포함 {self.life}일 이내 · 승인 종료일 이내 · 호가 단위 적용")


def ask_plan(ask=input):
    def integer(label):
        val=ask(label).strip()
        require(re.fullmatch('[0-9]{1,7}',val),'숫자만 입력하세요.')
        return int(val)
    def percent(label):
        val=ask(label).strip()
        require(re.fullmatch(r'[+-]?[0-9]{1,2}(?:[.][0-9]{1,2})?',val),'퍼센트 숫자를 소수 둘째 자리까지 입력하세요.')
        return int(D(val)*100)
    m=ask('대상 시장  KR / US / BOTH   ').strip().upper()
    require(m in ('KR','US','BOTH'),'시장을 선택하세요.')
    return Plan(('KR','US') if m=='BOTH' else (m,),
        integer('기간 (오늘 포함 1~62일)   '),
        integer('승인 기간 누적 매수 한도 (원, 최대 500000)   '),
        integer('한 종목당 매수 한도 (원, 누적 한도 이내)   '),
        integer('허용할 주문 쌍 수 (1~62)   '),
        percent('현재가보다 낮게 걸 매수 폭 (0.1~15%, 양수)   '),
        percent('매수 지정가 대비 매도 폭 (0.1~30%, 상승은 양수, 하락은 음수)   '),
        integer('각 조건의 유효기간 (등록일 포함, 전체 기간 이내)   '))


def rounded(price,m,up=False):
    step=pair.tick(price,m)
    return (price/step).to_integral_value(rounding=ROUND_CEILING if up else ROUND_FLOOR)*step


def template(plan,report,last,day,end):
    m,s=report['market'],report['symbol']
    eligible(m in plan.markets and research.code_ok(m,s),'대상 시장·코드 불일치')
    buy=rounded(last*(10000-plan.discount_bp)/10000,m)
    sell=rounded(buy*(10000+plan.exit_bp)/10000,m,plan.exit_bp>0)
    eligible(buy>0 and sell>0 and buy<last and buy!=sell,'가격 단위 불일치')
    t=Ticket(m,s,1,buy,sell,min(end,day+dt.timedelta(days=plan.life-1)))
    t.check()
    return t


def size(ticket,terms,limit):
    rate,fx,cash=terms
    require(D(0)<=rate<1 and fx>0 and cash>=0 and
            ((ticket.market=='KR' and fx==1) or (ticket.market=='US' and fx>1)), '비용 또는 환율 정보 오류')
    require(0<limit<=pair.CAP,'잔여 예산 오류')
    lo,hi=0,min(999999999,int(min(D(limit)/fx,cash)/ticket.buy))
    while lo<hi:
        n=(lo+hi+1)//2
        fee,total=pair.estimate_cost(replace(ticket,qty=n),rate,fx)
        if total<=limit and ticket.buy*n+fee<=cash:
            lo=n
        else:
            hi=n-1
    eligible(lo>0,'한도 또는 해당 통화 현금 부족')
    return replace(ticket,qty=lo)


def qualify(report,plan,started,now,seen):
    """Only use a result from this process. Never parse order terms from model text."""
    m,s=report['market'],report['symbol']
    eligible(m in plan.markets and research.code_ok(m,s) and (m,s) not in seen,'허용 시장·중복 조건 미충족')
    ts=report['time']
    eligible(type(ts) is int and started<=ts<=now and now-ts<=1800,'신규 조사 유효시간 초과')
    checked=research.normalize({k:report[k] for k in research.SCHEMA['required']},m,s,ts)
    eligible(checked['result']=='검토' and checked['timing']=='확정','공시·기사·확정 일정 조건 미충족')
    eligible(dt.date.fromisoformat(checked['event_date'])>dt.datetime.fromtimestamp(now,KST).date(),'일정 도래')
    return checked


def previous(feed,report,now):
    """Use the broker calendar and an unadjusted daily candle for the prior session."""
    m,s=report['market'],report['symbol']
    tz=KST if m=='KR' else ZoneInfo('America/New_York')
    date=dt.datetime.fromtimestamp(now,tz).date().isoformat()
    cal=feed.get('market-calendar/'+m,date=date)
    span=data.session(m,date,cal)
    eligible(span and span[0]+660<=now<span[1]-300,'정규장 외 또는 개장·마감 인접')
    prev=cal['previousBusinessDay']['date']
    eligible(prev==report['close_date'] and prev<date,'전 거래일 불일치')
    bars=feed.get('candles',symbol=s,interval='1d',count=5,adjusted='false')['candles']
    rows=[x for x in bars if dt.datetime.fromtimestamp(data.epoch(x['timestamp']),tz).date().isoformat()==prev]
    eligible(len(rows)==1 and rows[0]['currency']==data.CURRENCY[m],'일봉 검증 실패')
    price=amount(rows[0]['closePrice'])
    eligible(price==amount(report['close_price']),'토스 전일 종가와 조사 종가 불일치')
    eligible(price>=(1000 if m=='KR' else 5),'저가주 제외')
    eligible(price*amount(rows[0]['volume'],True)>=(1000000000 if m=='KR' else 1000000),'전일 거래대금 근사치 부족')
    return price,span[1]-300


def quote(feed,m,s,prev,clock=time.time):
    price=only(feed.get('prices',symbols=s),'현재가 확인 실패')
    eligible(price['symbol']==s and price['currency']==data.CURRENCY[m],'시세 대상 불일치')
    last=amount(price['lastPrice'])
    stamp=data.epoch(price['timestamp'])
    eligible(prev*97<=last*100<=prev*103,'전일 대비 3% 범위 이탈')
    book=feed.get('orderbook',symbol=s)
    now=clock()
    eligible(0<=now-stamp<=15 and 0<=now-data.epoch(book['timestamp'])<=15,'시세·호가 지연')
    spread,note=data.book_check(book,m,now,float(last),.3)
    eligible(not note and spread is not None,'호가 차이 또는 현재가 불일치')
    return last,min(stamp,data.epoch(book['timestamp']))+15


def same_order(api,seq,identifier,ticket,side,px):
    order=api.detail('orders',identifier,seq)
    require(order['orderId']==identifier and order['symbol']==ticket.symbol and order['side']==side
        and order['currency']==ticket.unit and order['orderType']=='LIMIT'
        and amount(order['price'])==px and amount(order['quantity'])==ticket.qty,'연결 주문 변경·불일치')
    require(order['status'] in ('PENDING','PARTIAL_FILLED','FILLED'),'주문 취소·거절·변경 확인 필요')
    if order['status']!='FILLED':
        return False
    require(amount(order['execution']['filledQuantity'])==ticket.qty,'일부 수량만 체결됨')
    return True


def settled(api,seq,identifier,ticket):
    """Only a verified two-sided fill releases the slot. Expiry is not liquidation."""
    result=api.detail('conditional-orders',identifier,seq)
    require(result['conditionalOrderId']==identifier and result['type']=='OTO'
            and result['market']==ticket.market and result['symbol']==ticket.symbol
            and result['orderType']=='LIMIT' and amount(result['quantity'])==ticket.qty
            and result['expireDate']==ticket.expiry.isoformat(),'조건주문 정보가 변경되었습니다.')
    active=('WATCHING','ORDERING','ORDERED','COMPLETED')
    require(result['status'] in active,'조건 만료·일시정지 또는 상태 불명')
    done=[]
    for leg,side,px in [('first','BUY',ticket.buy),('second','SELL',ticket.sell)]:
        item=result[leg]
        require(item['orderSide']==side and item['type']=='STOP' and amount(item['triggerPrice'])==px
                and amount(item['orderPrice'])==px,'조건주문 금액 또는 방향 변경')
        require(item['status'] in active or (leg=='second' and item['status']=='HOLDING'),'조건 중단·만료 확인 필요')
        ref=item.get('triggeredOrderId')
        done.append(bool(ref) and same_order(api,seq,ref,ticket,side,px))
    if result['status']!='COMPLETED' or not all(done):
        return False
    pair.flat(api,seq)
    return True
