"""Order controls for the local rule runner. No API call at import time."""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import secrets
import time
import dataclasses
from decimal import Decimal as D

import pair
import rules
from pair import KST, Stop, require
from rules import eligible


class Connection(pair.Broker):
    """Share the monitor's single OAuth token. Each order has its own single-use transport."""
    def __init__(self,feed,barrier=None):
        self.ctx=feed.context
        self.feed=feed
        self.barrier=barrier
        self.used=False
        self.last_info=0.

    @property
    def token(self):
        token=self.feed.access()
        require(isinstance(token,str) and token.isascii() and token.isprintable() and token,'토큰 확인 실패')
        return token

    def _send(self,verb,path,headers,body=None):
        if verb!='GET':
            require(verb=='POST' and path=='/api/v1/conditional-orders' and self.barrier is not None,'승인되지 않은 쓰기')
            self.barrier()
        return super()._send(verb,path,headers,body)

    def pause(self,key,delay):
        self.feed.gate.wait(key,delay,time.monotonic()+8)

    def get(self,name,seq=None,**params):
        key,delay={'accounts':('accounts',1.1),'stocks':('stocks',.35),'exchange-rate':('market-calendar/KR',.5),
                   'commissions':('order-info',.38),'buying-power':('order-info',.38),
                   'orders':('orders',.25),'conditional-orders':('conditional-orders',.15),
                   'holdings':('holdings',.25)}[name]
        self.pause(key,delay)
        return super().get(name,seq,**params)

    def warnings(self,symbol):
        require(re.fullmatch(r'[0-9A-Z]{6}',symbol),'국내 종목 코드 확인 필요')
        self.pause('stocks',.35)
        return self._send('GET','/api/v1/stocks/'+symbol+'/warnings',self._headers())['result']

    def detail(self,kind,identifier,seq):
        require(kind in ('orders','conditional-orders') and isinstance(identifier,str)
                and re.fullmatch(r'[A-Za-z0-9_-]{1,300}',identifier),'조회 식별자 오류')
        self.pause(kind,.25)
        return self._send('GET','/api/v1/'+kind+'/'+identifier,self._headers(seq))['result']


class Log:
    """Local append-only history. The file never grants permission on a subsequent run."""
    def __init__(self,root):
        path=root/'runs'
        path.mkdir(mode=0o700,parents=True,exist_ok=True)
        self.path=path/(dt.datetime.now(KST).strftime('%Y%m%d-%H%M%S')+'-'+secrets.token_hex(4)+'.jsonl')
        self.path.touch(mode=0o600,exist_ok=False)

    def __call__(self,event,**fields):
        row=dict(at=dt.datetime.now(KST).isoformat(timespec='seconds'),event=event,**fields)
        with self.path.open('a',encoding='utf-8') as f:
            f.write(json.dumps(row,ensure_ascii=False,default=str)+'\n')
            f.flush()
            os.fsync(f.fileno())


def signal_stop(root):
    root.mkdir(mode=0o700,parents=True,exist_ok=True)
    tmp=root/('halt-'+secrets.token_hex(8))
    tmp.write_bytes(secrets.token_bytes(16))
    os.replace(tmp,root/'HALT')


def halt_stamp(root):
    try:
        return (root/'HALT').read_bytes()
    except FileNotFoundError:
        return None


def describe(plan,day):
    return plan.summary(day)+"""
등록 전 조건
 • 이 실행 안에서 얻은 30분 이내 Codex 조사 중 공시·기사 링크와 확정 일정이 있는 후보
 • 토스 전 거래일 종가가 일치하는 활성 보통주만 대상, 국내 경고 조회 시 제외
 • 전일 종가 × 거래량 기준 국내 10억 원, 미국 100만 달러 이상, 전일 종가 1,000원 또는 5달러 이상
 • 현재가 전일 대비 ±3% 이내, 호가 차이 0.3% 이내, 정보 지연 15초 이내
 • 정규장 개장 11분 후부터 마감 5분 전까지 등록, 한국은 종가 단일가 전 기준
 • 한 쌍씩만 등록, 잔여 한도와 해당 통화 현금으로 가능한 최대 정수 수량
 • 수수료와 참고 환율을 반영한 누적 한도, 매도·미체결 때도 복원 안 함, 같은 종목 재등록 없음
 • 중복·기존 보유·진행 주문이 있으면 차단, 자동 환전·신용·미수 사용 안 함
실제 거래에 적용되는 내용
 • 토스 매수 체결 후 매도 조건 하나만 감시합니다. 두 조건 모두 지정가와 감시가가 같습니다.
 • 미국은 시간외에도 발동 가능합니다. 만료 시 청산을 보장하지 않으며 전액 손실이 가능합니다.
 • Codex 조사 오류와 허위 자료 가능성이 있습니다. 시장별 한국 날짜 하루 최대 3회 사용합니다.
 • 중지·종료해도 등록된 조건과 발동 주문은 남습니다. 취소는 토스에서 직접 해야 합니다.
 • 승인 후 이 프로세스가 끝날 때까지 개별 주문을 다시 묻지 않습니다."""


@dataclasses.dataclass(frozen=True)
class Grant:
    plan: rules.Plan
    seq: int
    started: float
    stop: bytes|None

    @property
    def end(self):
        return self.plan.end(dt.datetime.fromtimestamp(self.started,KST).date())


def approve(plan,seq,suffix,root,ask=input,emit=print):
    require(type(seq) is int and seq>0 and re.fullmatch('[0-9]{4}',suffix),'계좌 식별 오류')
    mark=halt_stamp(root)
    day=pair.today()
    emit(f'\n실계좌 끝 {suffix} · 라이브 규칙 승인\n'+describe(plan,day))
    phrase=f'LIVE {suffix} {plan.cap} {secrets.token_hex(3).upper()}'
    start=time.monotonic()
    answer=ask('실제 자동 주문을 승인할 때만 180초 이내에 입력  '+phrase+'\n그 외 취소  ')
    require(answer==phrase and time.monotonic()-start<=180 and day==pair.today(),'미승인 또는 승인 시한 경과')
    require(mark==halt_stamp(root),'중지 요청됨')
    return Grant(plan,seq,time.time(),mark)


class Run:
    def __init__(self,grant,root,feed,log,clock=time.time):
        self.grant,self.root,self.feed,self.log,self.clock=grant,root,feed,log,clock
        self.reader=Connection(feed)
        self.used=D(0)
        self.seen=set()
        self.active=None
        self.last_time=grant.started
        self.note='승인 완료 · 새 조사 대기'
        self.log('approved',rules=dataclasses.asdict(grant.plan),end=grant.end)

    def date(self):
        return dt.datetime.fromtimestamp(self.clock(),KST).date()

    def guard(self):
        g=self.grant
        now=self.clock()
        require(now>=self.last_time-2 and now>=g.started,'시계가 이전으로 변경되었습니다.')
        self.last_time=max(self.last_time,now)
        require(self.date()<=g.end,'승인 기간 종료')
        require(halt_stamp(self.root)==g.stop,'사용자 중지 요청')
        require(0<=self.used<=g.plan.cap and len(self.seen)<=g.plan.count,'한도 상태 오류')

    @property
    def limit(self):
        return min(D(self.grant.plan.cap)-self.used,D(self.grant.plan.per_order))

    @property
    def full(self):
        return self.limit<=0 or len(self.seen)>=self.grant.plan.count

    def status(self):
        g=self.grant
        active=None
        if self.active:
            t,_=self.active
            active=f'{t.symbol} · {t.qty}주 · {t.buy:,} → {t.sell:,} {t.unit} · 만료 {t.expiry}'
        return dict(markets=' + '.join(g.plan.markets),cap=g.plan.cap,used=int(self.used),n=len(self.seen),
                    count=g.plan.count,end=str(g.end),note=self.note,active=active)

    def reconcile(self):
        self.guard()
        if not self.active:
            return
        ticket,key=self.active
        require(ticket.expiry>=self.date(),'조건 만료 · 체결과 잔고 확인 필요')
        if rules.settled(self.reader,self.grant.seq,key,ticket):
            self.log('completed',symbol=ticket.symbol,identifier=key)
            self.active=None
            self.note=ticket.symbol+' 매수·매도 전량 체결 확인'
        else:
            self.note=ticket.symbol+' 등록됨 · 양쪽 체결 확인 전까지 신규 등록 정지'

    def evaluate(self,report):
        self.guard()
        g=self.grant
        require(not self.full and self.active is None,'진행 주문 또는 한도 도달')
        require(not (self.root/'pending.txt').exists(),'이전 요청 확인 필요')
        item=rules.qualify(report,g.plan,g.started,self.clock(),self.seen)
        m,s=item['market'],item['symbol']
        # Every candidate is independently checked even when the report supplied an accurate price.
        before=self.clock()
        prev,until=rules.previous(self.feed,item,before)
        if m=='KR':
            eligible(self.reader.warnings(s)==[],'활성 매수 유의사항')
        base,_=rules.quote(self.feed,m,s,prev,self.clock)
        day=self.date()
        proto=rules.template(g.plan,item,base,day,g.end)
        ticket=rules.size(proto,pair.terms(self.reader,proto,g.seq),self.limit)
        _,(fee,fx,total)=pair.verify(self.reader,ticket,g.seq)
        eligible(total<=self.limit,'비용이 잔여 한도 초과')
        last,fresh_until=rules.quote(self.feed,m,s,prev,self.clock)
        # No repricing after the final check. A price move requests a fresh future study.
        eligible(rules.template(g.plan,item,last,day,g.end)==proto,'조회 중 기준 가격 변경')
        def guard_before_send():
            self.guard()
            require(self.active is None and not self.full and (m,s) not in self.seen,'등록 상태 변경')
            require(self.date()==day and self.clock()<min(until,item['time']+1800,fresh_until,before+25),
                    '확인 시간 초과 · 등록 중지')
            require(ticket.qty>=1 and total>0 and total<=self.limit and fx>0,'누적·건별 한도 초과')
            ticket.check()
        guard_before_send()
        key=secrets.token_hex(16)
        self.log('prepared',symbol=s,market=m,qty=ticket.qty,buy=ticket.buy,sell=ticket.sell,
                 expiry=ticket.expiry,estimate=total,fx=fx,fee=fee,request=key,
                 report_time=item['time'],previous=prev,reference=last)
        def receipt(identifier):
            require(re.fullmatch(r'[a-zA-Z0-9_-]{1,300}',identifier),'주문 식별자 확인 필요')
            self.log('registered',request=key,identifier=identifier,used=self.used+total)
            self.seen.add((m,s))
            self.used+=total
            self.active=ticket,identifier
        sender=Connection(self.feed,guard_before_send)
        guard_before_send()
        pair.commit(sender,ticket,g.seq,key,self.root/'pending.txt',on_receipt=receipt)
        self.note=s+' 조건등록 응답 수신 · 체결 대기'
