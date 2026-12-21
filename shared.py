"""Opt-in shared account. Own only filled quantities from verified MinuteWatch orders."""
from __future__ import annotations

import hashlib
import re
import secrets
from decimal import Decimal as D, ROUND_FLOOR

import pair
import rules
from pair import require, amount, Stop

UNITS = ('KRW', 'USD')
LISTS = {'holdings':'items','orders':'orders','conditional-orders':'conditionalOrders'}
IDENTIFIERS = {'orders':'orderId','conditional-orders':'conditionalOrderId'}


def symbol(value):
    require(isinstance(value,str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.\-]{0,29}',value),
            '개인 종목 코드 확인 불가 · 주문 중단')
    # Treat spelling variants of a US share class as the same protected symbol.
    return value.upper().replace('-','.').strip()


def exclusions(text):
    codes={symbol(s) for s in re.split(r'[,\s]+',text.strip()) if s}
    require(all(re.fullmatch(r'[A-Z0-9]{6}|[A-Z][A-Z0-9]*(?:[.][A-Z0-9]+)*',s) for s in codes),
            '추가 보호 종목은 국내 6자리 코드 또는 미국 티커로 입력하세요.')
    return codes


def listing(api,seq,kind,**filters):
    if kind=='holdings':
        rows=api.get(kind,seq)['items']
        require(isinstance(rows,list),'보유 수량 목록 확인 불가')
        for row in rows:
            symbol(row['symbol'])
            amount(row['quantity'],True)
        return rows
    opts=dict(status='OPEN',**({} if kind=='orders' else {'limit':100}))
    opts.update(filters)
    cursor=None
    cursors=set()
    refs=set()
    rows=[]
    for _ in range(20):
        page=api.get(kind,seq,**opts)
        batch=page[LISTS[kind]]
        require(isinstance(batch,list),'주문 목록 확인 불가')
        for item in batch:
            symbol(item['symbol'])
            ref=item[IDENTIFIERS[kind]]
            require(isinstance(ref,str) and ref.strip() and ref not in refs,'주문 번호 중복 또는 누락')
            refs.add(ref)
        rows.extend(batch)
        cursor=page.get('nextCursor')
        if page['hasNext'] is False:
            require(not cursor,'페이지 끝 확인 불가')
            return rows
        require(page['hasNext'] is True and batch and isinstance(cursor,str) and cursor
                and cursor not in cursors,'추가 주문 내역 확인 불가')
        cursors.add(cursor)
        opts['cursor']=cursor
    raise Stop('주문 목록 전체 확인 불가 · 추가 전송 중단')


class Ledger:
    """Native cash compartments, plus a separate global KRW ceiling on the Run."""
    def __init__(self,seed,plan):
        self.salt=seed['salt']
        self.protected=set(seed['protected'])
        self.initial={u:amount(seed['initial'][u],True) for u in UNITS}
        self.reserve={u:amount(seed['reserve'][u],True) for u in UNITS}
        self.fx=amount(seed['fx'])
        self.cash=dict(self.initial)
        require(re.fullmatch('[a-f0-9]{32}',self.salt)
                and all(re.fullmatch('[a-f0-9]{64}',k) for k in self.protected)
                and (self.initial['USD']>0)==('US' in plan.markets)
                and (self.initial['KRW']>0)==('KR' in plan.markets)
                and (self.fx>1 if 'US' in plan.markets else self.fx==1)
                and self.initial['KRW']%1==0 and self.initial['USD']%D('.01')==0
                and 0<=D(plan.cap)-self.initial['KRW']-self.initial['USD']*self.fx<self.fx*D('.01'),
                '원금·통화 배정 또는 보호 목록 오류')

    @classmethod
    def open(cls,api,seq,plan,usd_won,extra):
        require(type(usd_won) is int and 0<=usd_won<=plan.cap,'미국 배정 금액 오류')
        fx=pair.dollar_rate(api) if usd_won else D(1)
        initial={'KRW':D(plan.cap-usd_won),'USD':(D(usd_won)/fx).quantize(D('.01'),rounding=ROUND_FLOOR)}
        reserve={}
        for unit,n in initial.items():
            reserve[unit]=D(0)
            if n:
                row=api.get('buying-power',seq,currency=unit)
                require(row['currency']==unit,'현금 통화 불일치')
                reserve[unit]=amount(row['cashBuyingPower'],True)-n
                require(reserve[unit]>=0,unit+' 현금 부족 · 개인 자금과 구분할 금액을 확인하세요.')
        ledger=cls(dict(salt=secrets.token_hex(16),protected=[],fx=str(fx),
                        initial={u:format(n,'f') for u,n in initial.items()},
                        reserve={u:format(n,'f') for u,n in reserve.items()}),plan)
        ledger.protected.update(ledger.token(s) for s in extra)
        ledger.observe(api,seq)
        return ledger

    def seed(self):
        return dict(salt=self.salt,protected=sorted(self.protected),fx=format(self.fx,'f'),
                    initial={u:format(n,'f') for u,n in self.initial.items()},
                    reserve={u:format(n,'f') for u,n in self.reserve.items()})

    def token(self,s):
        return hashlib.sha256((self.salt+'|'+symbol(s)).encode('ascii')).hexdigest()

    def blocks(self,s):
        return self.token(s) in self.protected

    def observe(self,api,seq,log=None,*,extra=(),active=None):
        names=set(extra)
        for kind in LISTS:
            for row in listing(api,seq,kind):
                s=symbol(row['symbol'])
                if not active or s!=symbol(active):
                    names.add(s)
        additions={self.token(s) for s in names}-self.protected
        if additions:
            if log:
                log('protected_symbols',added=sorted(additions))
            self.protected.update(additions)

    def spendable(self,unit,broker_cash):
        return max(D(0),min(self.cash[unit],broker_cash-self.reserve[unit]))

    def check_cost(self,t,fee):
        require(not self.blocks(t.symbol) and t.buy*t.qty+fee<=self.cash[t.unit],
                '개인 종목 또는 전용 통화 예산 초과')

    def credit(self,record):
        unit=record['currency']
        require(amount(str(record['buy_amount']))<=self.cash[unit],'실제 매수액과 전용 장부 불일치')
        self.cash[unit]+=D(record['net'])

    def explain(self):
        return (f"기존 계좌 전용 장부 · 개인 종목 {len(self.protected)}개 제외 · "
                f"원화 {self.cash['KRW']:,}원 / 달러 {self.cash['USD']:,}달러 (진행 주문 예약 전)\n"
                "처음 배정한 통화별 현금과 확인된 순손익만 사용합니다. 자동환전하지 않습니다.\n"
                "장부는 증권계좌의 권한·잔고를 분리하지 않습니다. 감시 중인 종목의 수동 거래·입출고를 피하세요.\n"
                "이미 등록한 조건은 중지 후에도 발동합니다. 충돌 시 토스에서 직접 조건·주문·체결을 확인하세요.")


class Target:
    """Read-only symbol-scoped view. Reject ambiguous data instead of treating it as empty."""
    def __init__(self,api,seq,ledger,ticket,day):
        self.api,self.seq,self.ledger,self.t,self.day=api,seq,ledger,ticket,day
        self.fills={}
        require(not ledger.blocks(ticket.symbol),'개인 보호 종목 접근 차단')

    def get(self,kind,seq=None,**params):
        if kind in LISTS:
            require(seq==self.seq and (not params if kind=='holdings' else params=={'status':'OPEN'}),
                    '주문 조회 범위 오류')
            rows=listing(self.api,seq,kind)
            same=[r for r in rows if symbol(r['symbol'])==symbol(self.t.symbol)]
            require(all(r['symbol']==self.t.symbol for r in same),'같은 종목의 다른 코드 발견')
            return {LISTS[kind]:same,'hasNext':False,'nextCursor':None}
        data=self.api.get(kind,seq,**params)
        if kind=='buying-power':
            unit=self.t.unit
            require(seq==self.seq and params.get('currency')==data['currency']==unit,'현금 조회 범위 오류')
            cash=self.ledger.spendable(unit,amount(data['cashBuyingPower'],True))
            return dict(data,cashBuyingPower=format(cash,'f'))
        return data

    def detail(self,kind,ref,seq):
        require(seq==self.seq,'장부 계좌 불일치')
        row=self.api.detail(kind,ref,seq)
        # capital.order validates price, side, id, currency and quantity before audit.
        if kind=='orders':
            require(ref not in self.fills,'연결 체결 번호 중복')
            qty=amount(row['execution']['filledQuantity'],True)
            self.fills[ref]=qty if row['side']=='BUY' else -qty
        return row

    def history(self):
        rows=listing(self.api,self.seq,'orders',status='CLOSED',symbol=self.t.symbol,
                     **{'from':self.day.isoformat(),'limit':100})
        require(all(r['symbol']==self.t.symbol for r in rows),'종목별 거래 내역 확인 불가')
        return {r['orderId'] for r in rows}

    def audit(self,key,*,terminal=False,watched=False):
        """An identical net position is insufficient if an unknown trade replaced our shares."""
        require(not self.ledger.blocks(self.t.symbol),'보호 목록과 진행 종목 충돌')
        trades=self.history()
        open_orders=self.get('orders',self.seq,status='OPEN')['orders']
        cond=self.get('conditional-orders',self.seq,status='OPEN')['conditionalOrders']
        shares=self.get('holdings',self.seq)['items']
        expected=sum(self.fills.values(),D(0))
        require(trades<=self.fills.keys() and all(o['orderId'] in self.fills for o in open_orders)
                and len(cond)<=1 and all(o['conditionalOrderId']==key for o in cond)
                and (not watched or (len(cond)==1 and cond[0]['status']=='WATCHING' and not open_orders))
                and (not terminal or (not cond and not open_orders and expected==0)),
                '같은 종목의 외부 거래·주문 또는 상태 불일치 · 토스에서 기존 조건을 즉시 확인하세요.')
        require(len(shares)==int(expected>0) and 0<=expected<=self.t.qty and
                (not shares or (shares[0]['marketCountry']==self.t.market and shares[0]['currency']==self.t.unit
                                and amount(shares[0]['quantity'])==expected)),
                '개인 주식과 프로그램 체결 수량 충돌 · 토스에서 기존 조건을 즉시 확인하세요.')


def ask_split(plan,ask=input):
    if len(plan.markets)==1:
        return plan.cap if plan.markets==('US',) else 0
    value=ask('시작 원금 중 미국에 배정할 원화 환산액 (나머지는 국내, 미리 환전한 달러 필요)  ').strip()
    require(re.fullmatch(r'[0-9]{1,6}',value) and 0<int(value)<plan.cap,'양쪽 시장에 양수 금액이 필요합니다.')
    return int(value)


# An independent checkpoint detects accidental file truncation and editing, not a
# malicious local user with write access to both the journal and the checkpoint.
def checkpoint(path):
    return path.parent.parent/'shared-state.txt'


def fingerprint(path):
    require(path.is_file() and not path.is_symlink(),'기존 계좌 장부 파일을 확인하세요.')
    return path.name+' '+hashlib.sha256(path.read_bytes()).hexdigest()


def verify_file(path):
    mark=checkpoint(path)
    require(mark.is_file() and not mark.is_symlink() and mark.read_text(encoding='ascii')==fingerprint(path),
            '기존 계좌 장부 누락·변경 · 새 한도로 시작하지 않습니다.')


def current(root):
    mark=root/'shared-state.txt'
    files=list((root/'runs').glob('shared-*.jsonl'))
    if not files and not mark.exists() and not mark.is_symlink():
        return None
    require(len(files)==1,'기존 계좌 장부 개수 불일치 · 새 실행 차단')
    verify_file(files[0])
    return files[0]


def checkpoint_write(path):
    import os
    mark=checkpoint(path)
    tmp=mark.with_suffix('.'+secrets.token_hex(8))
    with tmp.open('x',encoding='ascii') as f:
        os.chmod(tmp,0o600)
        f.write(fingerprint(path))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp,mark)
