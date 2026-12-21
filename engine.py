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
import capital
import closeout
import shared
import market
from pair import KST, Stop, require
from rules import eligible


class Connection(pair.Broker):
    """Share the monitor's single OAuth token. Each order has its own single-use transport."""
    def __init__(self,feed,barrier=None,*,ceiling=pair.CAP,modify=None):
        self.ceiling=ceiling
        self.modify=modify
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
            expected='/api/v1/conditional-orders'
            if self.modify:
                require(re.fullmatch('[A-Za-z0-9_-]{1,300}',self.modify),'수정 ID 오류')
                expected+='/'+self.modify+'/modify'
            require(verb=='POST' and path==expected and self.barrier is not None,'승인되지 않은 쓰기')
            self.barrier()
        try:
            return super()._send(verb,path,headers,body)
        except (OSError,pair.http.client.HTTPException) as err:
            if verb=='GET':
                raise pair.TemporaryRead('토스 조회 지연') from err
            raise

    def register(self,ticket,seq,ref):
        if not self.modify:
            return super().register(ticket,seq,ref)
        require(not self.used and isinstance(ticket,ExitPair),'매도 조건 전환 오류')
        self.used=True
        headers=self._headers(seq)
        headers['Content-Type']='application/json'
        result=self._send('POST','/api/v1/conditional-orders/'+self.modify+'/modify',
                          headers,json.dumps(ticket.payload()).encode())['result']
        return result

    def cancel_watched(self,seq,key,barrier):
        require(re.fullmatch('[a-zA-Z0-9_-]{1,300}',key),'주문 식별자 오류')
        headers=self._headers(seq)
        barrier()
        return super()._send('DELETE','/api/v1/conditional-orders/'+key,headers)

    def sell_day(self,seq,t,price,ref,barrier):
        headers=self._headers(seq)
        headers['Content-Type']='application/json'
        payload=dict(clientOrderId=ref,symbol=t.symbol,quantity=str(t.qty),side='SELL',
                     orderType='LIMIT',price=format(price.normalize(),'f'),timeInForce='DAY')
        barrier()
        return super()._send('POST','/api/v1/orders',headers,json.dumps(payload).encode())['result']

    def pause(self,key,delay):
        self.feed.gate.wait(key,delay,time.monotonic()+8)

    def get(self,name,seq=None,**params):
        key,delay={'accounts':('accounts',1.1),'stocks':('stocks',.35),'exchange-rate':('market-calendar/KR',.5),
                   'commissions':('order-info',.38),'buying-power':('order-info',.38),
                   'sellable-quantity':('order-info',.38),'orders':('orders',.25),'conditional-orders':('conditional-orders',.15),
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


@dataclasses.dataclass(frozen=True)
class ExitPair:
    ticket: pair.Ticket
    target: D

    def payload(self):
        t=self.ticket
        require(t.sell<t.buy<self.target and self.target%pair.tick(self.target,t.market)==0,
                '양방향 매도 가격 오류')
        def sell(px):
            return dict(orderSide='SELL',triggerPrice=format(px,'f'),orderPrice=format(px,'f'))
        return dict(type='OCO',quantity=str(t.qty),orderType='LIMIT',expireDate=str(t.expiry),
                    first=sell(self.target),second=sell(t.sell))


class Log:
    """Local append-only history. The file never grants permission on a subsequent run."""
    def __init__(self,root,existing=None,*,combined=False):
        self.combined=existing.name.startswith('shared-') if existing else combined
        if existing:
            self.path=existing
            if self.combined:
                shared.verify_file(self.path)
            return
        if self.combined:
            require(shared.current(root) is None,'기존 계좌 운용 장부가 이미 있습니다.')
        path=root/'runs'
        path.mkdir(mode=0o700,parents=True,exist_ok=True)
        self.path=path/(('shared-' if self.combined else '')+dt.datetime.now(KST).strftime('%Y%m%d-%H%M%S')+'-'+secrets.token_hex(4)+'.jsonl')
        self.path.touch(mode=0o600,exist_ok=False)
        if self.combined:
            shared.checkpoint_write(self.path)

    def __call__(self,event,**fields):
        if self.combined:
            shared.verify_file(self.path)
        row=dict(at=dt.datetime.now(KST).isoformat(timespec='seconds'),event=event,**fields)
        with self.path.open('a',encoding='utf-8') as f:
            f.write(json.dumps(row,ensure_ascii=False,default=str)+'\n')
            f.flush()
            os.fsync(f.fileno())
        if self.combined:
            shared.checkpoint_write(self.path)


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


def describe(plan,day,*,existing=False):
    scope=("개인 종목과 같은 종목의 주문은 차단" if existing else "중복·기존 보유·진행 주문이 있으면 차단")
    return plan.summary(day)+f"""
등록 전 조건
 • 이 실행 안에서 얻은 30분 이내 Codex 조사 중 공시·기사 링크와 확정 일정이 있는 후보
 • 토스 전 거래일 종가가 일치하는 활성 보통주만 대상, 국내 경고 조회 시 제외
 • 전일 종가 × 거래량 기준 국내 10억 원, 미국 100만 달러 이상, 전일 종가 1,000원 또는 5달러 이상
 • 현재가 전일 대비 ±3% 이내, 호가 차이 0.3% 이내, 정보 지연 15초 이내
 • 정규장 개장 11분 후부터 마감 5분 전까지 등록, 한국은 종가 단일가 전 기준
 • 한 쌍씩만 등록, 잔여 한도와 해당 통화 현금으로 가능한 최대 정수 수량
 • 전량 왕복 체결 시 비용 차감 후 수익은 더하고 손실은 뺍니다. 미체결 만료는 대조 후 해제합니다.
 • {scope}, 자동 환전·신용·미수 사용 안 함
실제 거래에 적용되는 내용
 • 한 방향은 매도 조건 하나, 양방향은 하락 조건부터 등록한 뒤 매수 전량 체결 확인 후 OCO 전환을 시도합니다.
 • 전환은 기존 조건을 취소하고 재등록합니다. 전환 실패·응답 불명 시 매도 보호가 남지 않을 수 있습니다.
 • 마감 매도를 선택하면 취소·재주문 사이에 보호가 사라질 수 있고 매수 원금보다 훨씬 낮은 가격에 팔릴 수 있습니다.
 • 미국은 시간외에도 발동 가능합니다. 만료 시 청산을 보장하지 않으며 전액 손실이 가능합니다.
 • Codex 조사 오류와 허위 자료 가능성이 있습니다. 확인한 일일 한도 내에서 구독 사용량 또는 보유 크레딧이 차감됩니다.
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


def approve(plan,seq,suffix,root,ask=input,emit=print,*,first=None,ledger=None):
    require(type(seq) is int and seq>0 and re.fullmatch('[0-9]{4}',suffix),'계좌 식별 오류')
    mark=halt_stamp(root)
    day=pair.today()
    emit(f'\n실계좌 끝 {suffix} · 라이브 규칙 승인\n'+describe(plan,first or day,existing=ledger is not None))
    if ledger:
        emit(ledger.explain())
    phrase=f'LIVE {suffix} {plan.cap} {secrets.token_hex(3).upper()}'
    start=time.monotonic()
    answer=ask('실제 자동 주문을 승인할 때만 180초 이내에 입력  '+phrase+'\n그 외 취소  ')
    require(answer==phrase and time.monotonic()-start<=180 and day==pair.today(),'미승인 또는 승인 시한 경과')
    require(mark==halt_stamp(root),'중지 요청됨')
    return Grant(plan,seq,time.time(),mark)


class Run:
    def __init__(self,grant,root,feed,log,clock=time.time,*,marker=None,restoring=False,ledger=None):
        self.grant,self.root,self.feed,self.log,self.clock=grant,root,feed,log,clock
        self.reader=Connection(feed)
        self.ledger=ledger
        self.used=D(0)  # amount reserved while one ticket is outstanding
        self.pnl=D(0)
        self.turnover=D(0)
        self.fx=D(1)
        self.buy_id=self.target=None
        self.exit_order=None
        self.held=False
        self.closed=self.wins=self.expiries=0
        self.refs=set()
        self.risk=''
        self.reviewed=0
        self.phase=''
        self.last_alert=0
        self.seen=set()
        self.active=None
        self.last_time=grant.started
        self.note='승인 완료 · 새 조사 대기'
        if ledger and isinstance(log,Log):
            require(log.combined,'공유 장부 전용 파일 필요')
        if not restoring:
            fields=dict(marker or {})
            if ledger:
                fields['ledger']=ledger.seed()
            self.log('approved',version=3 if ledger else 2,rules=dataclasses.asdict(grant.plan),
                     end=grant.end,started=grant.started,**fields)

    def view(self,t):
        if not self.ledger:
            return self.reader
        start=dt.datetime.fromtimestamp(self.grant.started,KST).date()
        return shared.Target(self.reader,self.grant.seq,self.ledger,t,start)

    def refresh(self,*,extra=()):
        if self.ledger:
            self.ledger.observe(self.reader,self.grant.seq,self.log,extra=extra,
                                active=self.active[0].symbol if self.active else None)
        elif not self.active:
            pair.flat(self.reader,self.grant.seq)


    def date(self):
        return dt.datetime.fromtimestamp(self.clock(),KST).date()

    def guard(self):
        g=self.grant
        if self.ledger and isinstance(self.log,Log):
            shared.verify_file(self.log.path)
        now=self.clock()
        require(now>=self.last_time-2 and now>=g.started,'시계가 이전으로 변경되었습니다.')
        self.last_time=max(self.last_time,now)
        require(self.date()<=g.end,'승인 기간 종료')
        require(halt_stamp(self.root)==g.stop,'사용자 중지 요청')
        require(0<=self.used<=max(0,self.balance) and len(self.seen)<=g.plan.count,'한도 상태 오류')

    @property
    def balance(self):
        return D(self.grant.plan.cap)+self.pnl

    @property
    def limit(self):
        plan=self.grant.plan
        available=max(D(0),self.balance-self.used)
        return available if plan.per_order==plan.cap else min(available,D(plan.per_order))

    @property
    def full(self):
        return self.limit<=0 or len(self.seen)>=self.grant.plan.count

    def status(self):
        g=self.grant
        active=None
        if self.active:
            t,_=self.active
            active=f'{t.symbol} · {t.qty}주 · {t.buy:,} → {t.sell:,} {t.unit} · 만료 {t.expiry}'
            if self.exit_order:
                active=f'{t.symbol} · {t.qty}주 · 마감 매도 {self.exit_order[2]:,} {t.unit}'
            elif self.target:
                active+=f' · 상승 {self.target:,} '+('OCO 전환됨' if self.buy_id else '전환 대기')
        fund=None
        if self.ledger:
            fund=dict(protected=len(self.ledger.protected),krw=str(self.ledger.cash['KRW']),
                      usd=str(self.ledger.cash['USD']))
        return dict(shared=fund,balance=int(self.balance),available=int(max(0,self.balance-self.used)),limit=int(self.limit),
                    pnl=int(self.pnl),turnover=int(self.turnover),closed=self.closed,wins=self.wins,
                    expired=self.expiries,risk=self.risk,markets=' + '.join(g.plan.markets),cap=g.plan.cap,used=int(self.used),n=len(self.seen),
                    count=g.plan.count,end=str(g.end),note=self.note,active=active)

    def promote(self,t,key,buy,view):
        """Upgrade only a watched, fully owned exit. Never cancel and issue a second order locally."""
        seq=self.grant.seq
        holdings=view.get('holdings',seq)['items']
        eligible(len(holdings)==1 and holdings[0]['symbol']==t.symbol
                 and holdings[0]['marketCountry']==t.market and holdings[0]['currency']==t.unit
                 and pair.amount(holdings[0]['quantity'])==t.qty,'보유 수량 대조 대기')
        opened=view.get('orders',seq,status='OPEN')
        eligible(opened['orders']==[] and opened['hasNext'] is False and not opened.get('nextCursor'),'일반 주문 진행 중')
        conditions=view.get('conditional-orders',seq,status='OPEN')
        eligible(conditions['hasNext'] is False and not conditions.get('nextCursor')
                 and len(conditions['conditionalOrders'])==1 and conditions['conditionalOrders'][0]['status']=='WATCHING'
                 and conditions['conditionalOrders'][0]['symbol']==t.symbol
                 and conditions['conditionalOrders'][0]['conditionalOrderId']==key,'감시 조건 대조 대기')
        net=view.get('sellable-quantity',seq,symbol=t.symbol)
        eligible(pair.amount(net['sellableQuantity'],True)==t.qty,'매도 가능 수량 대기')
        price=pair.only(self.feed.get('prices',symbols=t.symbol),'전환 시세 확인 불가')
        stamp=market.epoch(price['timestamp'])
        eligible(price['symbol']==t.symbol and price['currency']==t.unit
                 and t.sell<pair.amount(price['lastPrice'])<self.target
                 and 0<=self.clock()-stamp<=10,'OCO 전환 가격 대기')
        if self.ledger:
            view.audit(key,watched=True)
        ref=secrets.token_hex(16)
        def barrier():
            self.guard()
            require(self.active==(t,key) and not self.buy_id and self.date()<=t.expiry
                    and 0<=self.clock()-stamp<=15,'전환 기한·상태 확인 필요')
        def confirmed(new_id):
            require(new_id!=key and re.fullmatch('[a-zA-Z0-9_-]{1,300}',new_id)
                    and new_id not in self.refs,'새 조건 ID 오류')
            self.log('protected',previous=key,identifier=new_id,buy_id=buy.ref,request=ref)
            self.refs.add(new_id)
            self.active=t,new_id
            self.buy_id=buy.ref
        barrier()
        self.log('switching',identifier=key,request=ref)
        pair.commit(Connection(self.feed,barrier,modify=key),ExitPair(t,self.target),seq,
                    ref,self.root/'pending.txt',on_receipt=confirmed,modification=True)
        self.note=t.symbol+' 상승·하락 OCO 등록 응답 수신'

    def reconcile(self,*,read_only=False):
        if not read_only:
            self.guard()
        if not self.active:
            return
        t,key=self.active
        view=self.view(t)
        if self.exit_order:
            state=closeout.result(view,self.grant.seq,t,self.exit_order)
        else:
            state=capital.reconcile(view,self.grant.seq,key,t,buy_id=self.buy_id,target=self.target)
        if self.ledger:
            view.audit(None if self.exit_order else key,terminal=state.state in ('closed','expired'))
        self.held=state.buy is not None or state.state in ('partial','costs')
        if state.state in ('closed','expired'):
            if state.state=='closed':
                record=capital.close_record(t,state,self.fx)
                change=record['pnl_krw']
                require(not ({record['buy_id'],record['sell_id']} & self.refs),'중복 체결 ID')
                if self.ledger:
                    self.ledger.credit(record)
                self.log('completed',symbol=t.symbol,identifier=key,balance=self.balance+change,**record)
                self.refs.update((record['buy_id'],record['sell_id']))
                self.pnl+=change
                self.closed+=1
                self.wins+=int(change>0)
                self.note=f'{t.symbol} 전량 체결 · 순손익 {change:+,}원'
            else:
                self.log('expired',symbol=t.symbol,identifier=key,released=self.used)
                self.expiries+=1
                self.note=t.symbol+' 미체결 종료 · 예약금 해제'
            self.used=D(0)
            self.active=self.target=self.buy_id=self.exit_order=None
            self.phase=self.risk=''
            self.held=False
            self.reviewed=0
            return
        if state.state!=self.phase:
            self.log('phase',symbol=t.symbol,phase=state.state)
            self.phase=state.state
        require(state.state!='exposed','매수 체결 후 매도 조건 만료 · 토스 보유 주식을 확인하세요.')
        require(self.date()<=t.expiry or state.state=='costs','조건 기한 경과 · 토스 대조 필요')
        if not read_only and not self.exit_order and self.grant.plan.close_out:
            try:
                if closeout.attempt(self,state,view):
                    return
            except rules.Skip as why:
                self.note=t.symbol+' · '+str(why)
                return
        if not read_only and self.target and state.state=='protect' and not self.buy_id:
            try:
                self.promote(t,key,state.buy,view)
            except rules.Skip as why:
                self.note=f'{t.symbol} 하락 조건 감시 · {why}'
            return
        label={'costs':'체결 비용 미확정 · 재투자 보류','selling':'매도 체결 대기',
               'protect':'매수 체결 · 매도 조건 감시','holding':'매도 조건 감시',
               'partial':'매수 체결 진행 중','waiting':'매수 조건 감시'}
        self.note=t.symbol+' · '+label[state.state]

    def evaluate(self,report):
        self.guard()
        g=self.grant
        require(not self.full and self.active is None,'진행 주문 또는 한도 도달')
        require(not (self.root/'pending.txt').exists(),'이전 요청 확인 필요')
        item=rules.qualify(report,g.plan,g.started,self.clock(),self.seen,capital=self.balance)
        m,s=item['market'],item['symbol']
        if self.ledger:
            self.refresh()
            eligible(not self.ledger.blocks(s),'보호 종목 제외')
        # Every candidate is independently checked even when the report supplied an accurate price.
        before=self.clock()
        prev,until,bar=rules.previous(self.feed,item,before)
        if report.get('scope') in ('large','medium','small'):
            stock=pair.only(self.reader.get('stocks',symbols=s),'시가총액 종목 조회 오류')
            eligible(stock['symbol']==s and market.check_info(stock,m)
                     and market.cap_group(m,prev,stock['sharesOutstanding'])==report['scope'],
                     '토스 발행주식 수 기준 시가총액 구간 불일치')
        policy=rules.strategy(g.plan,bar,prev,item['basis'])
        if m=='KR':
            eligible(self.reader.warnings(s)==[],'활성 매수 유의사항')
        base,_=rules.quote(self.feed,m,s,prev,self.clock)
        day=self.date()
        proto=rules.template(policy,item,base,day,g.end,limit=self.limit)
        if policy.close_out:
            eligible(dt.datetime.fromtimestamp(until+300,KST).date()<=proto.expiry,'만료일 안에 정규장 마감 없음')
            end=closeout.last_window(self.feed,m,proto.expiry,self.clock())
            eligible(end is None or self.clock()<end-1200,'마감 정리 구간 신규 진입 제한')
            if end:
                until=min(until,end-1200)
        _,_,target=rules.prices(policy,base,m)
        view=self.view(proto)
        if self.ledger and view.history():
            self.refresh(extra=[s])
            raise rules.Skip('기존 거래 종목 제외')
        ticket=rules.size(proto,pair.terms(view,proto,g.seq),self.limit)
        _,(fee,fx,total)=pair.verify(view,ticket,g.seq,limit=self.limit)
        eligible(total<=self.limit,'비용이 잔여 한도 초과')
        last,fresh_until=rules.quote(self.feed,m,s,prev,self.clock)
        # No repricing after the final check. A price move requests a fresh future study.
        eligible(rules.template(policy,item,last,day,g.end,limit=self.limit)==proto,'조회 중 기준 가격 변경')
        if self.ledger:
            self.ledger.check_cost(ticket,fee)
            view.audit(None,terminal=True)
            available=view.get('buying-power',g.seq,currency=ticket.unit)
            eligible(pair.amount(available['cashBuyingPower'],True)>=ticket.buy*ticket.qty+fee,
                     '전용 현금이 변경되어 등록 보류')
        def guard_before_send():
            self.guard()
            require(self.active is None and not self.full and (m,s) not in self.seen,'등록 상태 변경')
            require(self.date()==day and self.clock()<min(until,item['time']+1800,fresh_until,before+25),
                    '확인 시간 초과 · 등록 중지')
            require(ticket.qty>=1 and total>0 and total<=self.limit and fx>0,'가용 금액·종목당 한도 초과')
            if self.ledger:
                self.ledger.check_cost(ticket,fee)
            ticket.check(limit=self.limit)
        guard_before_send()
        key=secrets.token_hex(16)
        self.log('prepared',symbol=s,market=m,qty=ticket.qty,buy=ticket.buy,sell=ticket.sell,
                 expiry=ticket.expiry,target=target,estimate=total,fx=fx,fee=fee,request=key,
                 day=day,report_time=item['time'],basis=item['basis'],previous=prev,reference=last,
                 high=bar.get('highPrice'),low=bar.get('lowPrice'),
                 discount=policy.discount_bp,stop_or_exit=policy.exit_bp,take=policy.take_bp)
        def receipt(identifier):
            require(re.fullmatch(r'[a-zA-Z0-9_-]{1,300}',identifier),'주문 식별자 확인 필요')
            require(identifier not in self.refs,'기존 주문 식별자 재사용')
            self.log('registered',request=key,identifier=identifier,used=total)
            self.refs.add(identifier)
            self.fx,self.target=fx,target
            self.turnover+=total
            self.seen.add((m,s))
            self.used+=total
            self.active=ticket,identifier
        sender=Connection(self.feed,guard_before_send,ceiling=self.limit)
        guard_before_send()
        pair.commit(sender,ticket,g.seq,key,self.root/'pending.txt',on_receipt=receipt)
        self.note=s+' 조건등록 응답 수신 · 체결 대기'
