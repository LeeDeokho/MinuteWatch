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
    take_bp: int = 0
    adaptive: bool = False
    daily: int = 3
    close_out: bool = False

    def __post_init__(self):
        require(self.markets in (('KR',),('US',),('KR','US')), '시장 선택 오류')
        for value,low,high in [(self.days,1,62),(self.cap,1,500000),(self.per_order,1,self.cap),
                 (self.count,1,62),(self.discount_bp,10,1500),(abs(self.exit_bp),10,3000),
                 (self.life,1,self.days)]:
            require(type(value) is int and low<=value<=high, '규칙이 허용 범위를 벗어났습니다.')
        require(type(self.exit_bp) is int,'매도 조건 오류')
        require(type(self.take_bp) is int and (self.take_bp==0 or
                (self.exit_bp<0 and 10<=self.take_bp<=3000)), '양방향 조건 불일치')
        require(type(self.adaptive) is bool and (not self.adaptive or self.take_bp>0),'변동성 모드 조건 오류')
        require(type(self.close_out) is bool,'만료 처리 선택 오류')
        require(type(self.daily) is int and 3<=self.daily<=24,'시장별 일일 조사 한도 오류')

    def end(self,day):
        return day+dt.timedelta(days=self.days-1)

    def summary(self,day):
        sizing='가용 자금 전액까지' if self.per_order==self.cap else f'최대 {self.per_order:,}원'
        if self.adaptive:
            how='Codex 근거 분류 및 전일 변동폭 연동(실적 개선 ¼, 가치 회복 ½, 불명확 제외) · 매수 할인 0.3~2%, 하락 1~4%, 상승 2~8%'
        else:
            how=f'현재가 대비 매수 -{D(self.discount_bp)/100}% · 매수가 대비 매도 {D(self.exit_bp)/100:+}%'
            if self.take_bp:
                how+=f' · 상승 +{D(self.take_bp)/100}%'
        wind='마지막 정규장 마감 전 기존 매도 조건 취소 후 최우선 매수호가에 지정가 매도 시도' if self.close_out else '조건 유지 · 만료 자동 매도 없음'
        return (f"{' + '.join(self.markets)} 보통주  |  {day} ~ {self.end(day)} (한국 날짜, 양끝 포함)\n"
                f"시작 원금 {self.cap:,}원 · 실현 순손익 전액 반영 · 한 번에 {sizing} · 최대 {self.count}쌍\n"
                f"{how} · 호가 단위 적용\n"
                f"등록일 포함 {self.life}일 이내 · 승인 종료일 이내 · 시장별 하루 조사 최대 {self.daily}회\n{wind}")


def ask_plan(ask=input,*,advanced=False):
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
    days=integer('기간 (오늘 포함 1~62일)   ')
    cap=integer('시작 원금 (원, 최대 500000)   ')
    each=integer('종목당 한도 (원, 원금과 같은 금액 입력 시 수익도 전액 사용)   ')
    count=integer('허용할 등록 횟수 (1~62)   ')
    mode=ask('1 고정 한 방향 / 2 고정 양방향 / 3 AI 근거 분류·변동폭 연동 양방향   ') if advanced else '1'
    require(mode in ('1','2','3'),'전략 선택 오류')
    if mode=='3':
        discount,exit_bp,take=100,-200,400
    else:
        discount=percent('현재가보다 낮게 걸 매수 폭 (0.1~15%, 양수)   ')
        if mode=='1':
            exit_bp=percent('매도 폭 (0.1~30%, 상승은 양수, 하락은 음수)   ')
            take=0
        else:
            exit_bp=-percent('하락 매도 폭 (0.1~30%, 양수)   ')
            take=percent('상승 매도 폭 (0.1~30%, 양수)   ')
            require(take>0 and exit_bp<0,'두 폭 모두 양수로 입력하세요.')
    life=integer('각 조건의 유효기간 (등록일 포함, 전체 기간 이내)   ')
    daily=integer('시장별 일일 Codex 조사 횟수 상한 (3~24, 사용량 차감)   ') if advanced else 3
    wind=ask('만료 처리 1 기존 조건만 유지 / 2 마지막 정규장 마감 전 조건 취소 후 지정가 매도 시도   ') if advanced else '1'
    require(wind in ('1','2'),'만료 처리 선택 오류')
    return Plan(('KR','US') if m=='BOTH' else (m,),days,cap,each,count,discount,
                exit_bp,life,take,mode=='3',daily,wind=='2')


def strategy(plan,bar,price,basis='실적 개선'):
    if not plan.adaptive:
        return plan
    low,high=amount(bar['lowPrice']),amount(bar['highPrice'])
    eligible(low<=price<=high and high>low,'전일 변동폭 부족')
    width=int((high-low)*10000/price)
    eligible(basis in ('실적 개선','가치 회복'),'기업 조사 근거 분류 불명확')
    entry=max(30,min(200,width//(4 if basis=='실적 개선' else 2)))
    risk=max(100,min(400,width//2))
    return replace(plan,discount_bp=entry,exit_bp=-risk,take_bp=2*risk)


def rounded(price,m,up=False):
    step=pair.tick(price,m)
    return (price/step).to_integral_value(rounding=ROUND_CEILING if up else ROUND_FLOOR)*step


def prices(plan,last,m):
    buy=rounded(last*(10000-plan.discount_bp)/10000,m)
    sell=rounded(buy*(10000+plan.exit_bp)/10000,m,plan.exit_bp>0)
    target=rounded(buy*(10000+plan.take_bp)/10000,m,True) if plan.take_bp else None
    return buy,sell,target


def template(plan,report,last,day,end,*,limit=pair.CAP):
    m,s=report['market'],report['symbol']
    eligible(m in plan.markets and research.code_ok(m,s),'대상 시장·코드 불일치')
    buy,sell,_=prices(plan,last,m)
    eligible(buy>0 and sell>0 and buy<last and buy!=sell,'가격 단위 불일치')
    t=Ticket(m,s,1,buy,sell,min(end,day+dt.timedelta(days=plan.life-1)))
    eligible(m!="KR" or buy<=limit,"한 주 매수 예산 부족")
    t.check(limit=limit)
    return t


def size(ticket,terms,limit):
    rate,fx,cash=terms
    require(D(0)<=rate<1 and fx>0 and cash>=0 and
            ((ticket.market=='KR' and fx==1) or (ticket.market=='US' and fx>1)), '비용 또는 환율 정보 오류')
    require(0<limit,'잔여 예산 오류')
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


def qualify(report,plan,started,now,seen,*,capital=pair.CAP):
    """Only use a result from this process. Never parse order terms from model text."""
    m,s=report['market'],report['symbol']
    eligible(m in plan.markets and research.code_ok(m,s) and (m,s) not in seen,'허용 시장·중복 조건 미충족')
    ts=report['time']
    eligible(type(ts) is int and started<=ts<=now and now-ts<=1800,'신규 조사 유효시간 초과')
    checked=research.normalize({k:report[k] for k in research.SCHEMA['required']},m,s,ts,ceiling=capital)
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
    return price,span[1]-300,rows[0]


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
