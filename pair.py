"""One manually specified broker-native OTO ticket. No monitor imports or signal input."""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from decimal import Decimal as D, ROUND_CEILING
import getpass
import fcntl
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import ssl
import sys
import time
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
ROOT = Path.home() / "Library" / "Application Support" / "MinuteWatch"
CAP = D("500000")
HOST = "openapi.tossinvest.com"
READ_ONLY = {"accounts", "stocks", "prices", "exchange-rate", "commissions",
             "buying-power", "sellable-quantity", "holdings", "orders", "conditional-orders"}
US = {"NYSE","NASDAQ","AMEX"}
KR = {"KOSPI","KOSDAQ"}


class TemporaryRead(Exception):
    """A failed read. Never raised to retry submissions."""


class Stop(Exception):
    """Only emit non-sensitive user-facing errors."""


def require(ok, message):
    if not ok:
        raise Stop(message)


def today():
    return dt.datetime.now(KST).date()


def amount(raw, zero=False):
    require(isinstance(raw,str) and re.fullmatch(r"[0-9]{1,15}(?:[.][0-9]{1,10})?",raw),
            "숫자와 소수점만 사용하세요. 통화 단위, 쉼표, 부호는 빼세요.")
    n = D(raw)
    require(zero or n>0,"금액은 양수여야 합니다.")
    return n


def tick(price,market):
    if market=="US":
        return D(".01") if price>=1 else D(".0001")
    return D(next(step for floor,step in ((500000,1000),(200000,500),(50000,100),
                         (20000,50),(5000,10),(2000,5),(0,1)) if price>=floor))


def only(items,message):
    require(len(items)==1,message)
    return items[0]


@dataclass(frozen=True)
class Ticket:
    market: str
    symbol: str
    qty: int
    buy: D
    sell: D
    expiry: dt.date

    @property
    def unit(self):
        return "KRW" if self.market=="KR" else "USD"

    def check(self,*,limit=CAP):
        require(self.market in ("KR","US"),"시장은 KR 또는 US로 입력하세요.")
        form=r"[0-9A-Z]{6}" if self.market=="KR" else r"[A-Z][A-Z0-9.-]{0,18}"
        require(re.fullmatch(form,self.symbol),"종목 코드 형식을 확인하세요.")
        require(type(self.qty) is int and 0<self.qty<=999999999,"수량은 양의 정수만 가능합니다.")
        now=today()
        try:
            maximum=now.replace(year=now.year+1)
        except ValueError:
            maximum=now.replace(year=now.year+1,day=28)
        require(now<=self.expiry<=maximum,"만료일은 한국 기준 오늘부터 최대 1년까지입니다.")
        for px in (self.buy,self.sell):
            require(px.is_finite() and px>0 and px%tick(px,self.market)==0,"지정가의 호가 단위를 확인하세요.")
        require(self.sell!=self.buy,"두 가격이 같습니다. 의도한 가격을 확인하세요.")
        if self.market=="KR":
            require(self.qty*self.buy<=limit,"매수 원금이 가용 한도를 초과합니다.")

    def payload(self,ref,*,limit=CAP):
        self.check(limit=limit)
        def leg(side,px):
            s=format(px.normalize(),'f')
            return dict(orderSide=side,triggerPrice=s,orderPrice=s)
        return dict(type="OTO",symbol=self.symbol,quantity=str(self.qty),orderType="LIMIT",
                    expireDate=self.expiry.isoformat(),clientOrderId=ref,
                    first=leg("BUY",self.buy),second=leg("SELL",self.sell))


class Broker:
    """A separate, short-lived terminal session. No redirects. No retries."""
    def __init__(self,client,secret):
        self.ctx=ssl.create_default_context()
        data=urlencode(dict(grant_type='client_credentials',client_id=client,client_secret=secret))
        self.token=self._send("POST","/oauth2/token",{"Content-Type":"application/x-www-form-urlencoded"},data)["access_token"]
        require(isinstance(self.token,str) and self.token,"인증에 실패했습니다.")
        self.used=False
        self.last_info=0.0

    def _send(self,verb,path,headers,body=None):
        conn=http.client.HTTPSConnection(HOST,context=self.ctx,timeout=7)
        try:
            conn.request(verb,path,body,headers)
            r=conn.getresponse()
            if verb=="DELETE":
                require(r.status==204 and not r.read(),"조건 취소 응답 확인 불가")
                return None
            if verb=="GET" and r.status in (408,429,500,502,503,504):
                raise TemporaryRead("조회 일시 중단")
            require(r.status==200,f"토스 API 응답 HTTP {r.status}. 인증·허용 IP·이용 조건을 확인하세요.")
            return json.loads(r.read())
        finally:
            conn.close()

    def _headers(self,seq=None):
        h={"Authorization":"Bearer "+self.token,"Accept":"application/json"}
        if seq is not None:
            require(type(seq) is int and seq>0,"계좌 식별 오류")
            h["X-Tossinvest-Account"]=str(seq)
        return h

    def get(self,name,seq=None,**params):
        require(name in READ_ONLY,"허용되지 않은 조회입니다.")
        if name in ("commissions","buying-power"):
            time.sleep(max(0,self.last_info+.36-time.monotonic()))
            self.last_info=time.monotonic()
        path="/api/v1/"+name+("?"+urlencode(params) if params else "")
        return self._send("GET",path,self._headers(seq))["result"]

    def register(self,ticket,seq,ref):
        require(not self.used,"이미 한 번 전송을 시도했습니다.")
        body=json.dumps(ticket.payload(ref,limit=getattr(self,"ceiling",CAP)),separators=(',',':')).encode()
        self.used=True
        headers=self._headers(seq)
        headers['Content-Type']='application/json'
        return self._send("POST","/api/v1/conditional-orders",headers,body)["result"]


def account(api,entered):
    require(re.fullmatch(r"[0-9]{6,24}",entered),"계좌번호 형식을 확인하세요.")
    acct=only([a for a in api.get("accounts") if a["accountType"]=="BROKERAGE"
               and a["accountNo"].replace("-","")==entered],"일치하는 본인 종합매매 계좌가 없습니다.")
    require(type(acct["accountSeq"]) is int and acct["accountSeq"]>0,"계좌 조회 결과 오류")
    return acct["accountSeq"]


def dollar_rate(api):
    x=api.get("exchange-rate",baseCurrency="USD",quoteCurrency="KRW")
    require(x["baseCurrency"]=="USD" and x["quoteCurrency"]=="KRW","환율 통화 오류")
    start,end=[dt.datetime.fromisoformat(x[key].replace('Z','+00:00')) for key in ('validFrom','validUntil')]
    require(start<=dt.datetime.now(KST)<end,"최신 환율을 확인할 수 없습니다.")
    fx=amount(x["rate"])
    require(fx>1,"환율 정보 오류")
    return fx


def terms(api,t,seq):
    date=today().isoformat()
    fee=only([r for r in api.get("commissions",seq) if r["marketCountry"]==t.market
              and (not r.get("startDate") or r["startDate"]<=date)
              and (not r.get("endDate") or r["endDate"]>=date)],"현재 매수 수수료 확인 불가")
    rate=amount(fee["commissionRate"],True)
    require(rate<1,"수수료율 오류")
    fx=dollar_rate(api) if t.market=="US" else D(1)
    cash=api.get("buying-power",seq,currency=t.unit)
    require(cash["currency"]==t.unit,"매수 가능 통화 불일치")
    return rate,fx,amount(cash["cashBuyingPower"],True)


def estimate_cost(t,rate,fx):
    gross=t.qty*t.buy
    fee_amt=(gross*rate).quantize(D("1" if t.market=="KR" else ".01"),rounding=ROUND_CEILING)
    estimate=((gross+fee_amt)*fx).to_integral_value(rounding=ROUND_CEILING)
    return fee_amt,estimate


def budget(api,t,seq,*,limit=CAP):
    rate,fx,cash=terms(api,t,seq)
    fee_amt,estimate=estimate_cost(t,rate,fx)
    require(estimate<=limit,"매수대금과 추정 수수료가 가용 한도를 초과합니다.")
    require(cash>=t.qty*t.buy+fee_amt,
            "해당 통화의 현금 매수 여력이 부족합니다. 자동환전은 없습니다.")
    return fee_amt,fx,estimate


def verify(api,t,seq,*,limit=CAP):
    t.check(limit=limit)
    stock=only(api.get('stocks',symbols=t.symbol),"종목 조회 실패")
    require(stock['symbol']==t.symbol and stock["market"] in (US if t.market=="US" else KR)
            and stock['currency']==t.unit and stock['securityType'] in ("STOCK","FOREIGN_STOCK")
            and stock["isCommonShare"] is True and stock.get("leverageFactor") is None and stock['status']=="ACTIVE","거래 가능한 보통주를 확인하세요.")
    if t.market=='KR':
        details=stock.get("koreanMarketDetail") or {}
        require(details.get("krxTradingSuspended") is False and details.get("liquidationTrading") is False,
                "거래정지·정리매매 또는 상태 확인 불가")
    flat(api,seq)
    name=stock["name"]
    require(isinstance(name,str) and name and name.isprintable(),"종목명 확인 불가")
    return name,budget(api,t,seq,limit=limit)


def flat(api,seq):
    require(api.get('holdings',seq)['items']==[],"조회 범위에 보유 주식이 있습니다. 토스에서 수량을 확인하세요.")
    for endpoint,key in [('orders','orders'),('conditional-orders','conditionalOrders')]:
        result=api.get(endpoint,seq,status='OPEN')
        require(result[key]==[] and result["hasNext"] is False and not result.get("nextCursor"),
                "열린 주문 또는 조건주문이 있습니다. 토스에서 직접 확인하세요.")



def draft(text):
    # This parser only builds an immutable, unapproved preview.
    require(len(text)<=150 and text.isascii() and text.isprintable(),"주문안 형식 오류")
    parts=text.split(" ")
    require(len(parts)==8 and parts[0]=="MW1","주문안 형식 오류")
    _,stamp,market,code,shares,buy,sell,expiry=parts
    require(re.fullmatch(r"[0-9]{10}",stamp) and -3<=time.time()-int(stamp)<=600,
            "복사한 지 10분을 넘겼거나 기기 시각이 맞지 않습니다.")
    require(re.fullmatch(r"[1-9][0-9]{0,8}",shares),"수량 확인 필요")
    require(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}",expiry),"만료일 확인 필요")
    ticket=Ticket(market,code,int(shares),amount(buy),amount(sell),dt.date.fromisoformat(expiry))
    ticket.check()
    return ticket


def ask_ticket():
    first=input("시장 (KR / US) 또는 직접 작성한 주문안 붙여넣기  ").strip()
    if first.startswith("MW1 "):
        return draft(first)
    market=first.upper()
    code=input("종목 코드  ").strip().upper()
    qty=input("주식 수량 (정수)  ").strip()
    require(re.fullmatch(r"[1-9][0-9]{0,8}",qty),"수량을 확인하세요.")
    units="원" if market=="KR" else "달러"
    buy=amount(input(f"매수 감시가 겸 지정가 ({units})  ").strip())
    sell=amount(input(f"매도 감시가 겸 지정가 ({units})  ").strip())
    expiry=dt.date.fromisoformat(input("만료일 (YYYY-MM-DD)  ").strip())
    ticket=Ticket(market,code,int(qty),buy,sell,expiry)
    ticket.check()
    return ticket


def show_ticket(t):
    print(f"\n{t.market}  {t.symbol}  {t.qty:,}주  |  만료일 {t.expiry}  |  {t.unit}")
    print(f"① 매수 감시가 = 지정가 {t.buy:,}  ·  수수료 전 최대 매수대금 {t.qty*t.buy:,}")
    print(f"② 매수 체결 후 매도 감시가 = 지정가 {t.sell:,}  ·  동일 수량")
    print("미국은 시간외 포함 거래 가능 시간에 발동합니다." if t.market=="US" else "국내는 KRX 정규장에만 발동합니다.")
    if t.sell<t.buy:
        print("주의 · 매도 지정가가 매수 지정가보다 낮습니다. 손실이 날 수 있습니다.")
    print("매도 조건은 하나입니다. 조건 충족은 체결 보장이 아니며, 미체결·만료 후 주식이 남을 수 있습니다.")


def commit(api,t,seq,ref,path,*,on_receipt=None,modification=False):
    # Atomically reserve before the only possible submission. Never resend on timeout.
    path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    try:
        fd=os.open(path,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
    except FileExistsError:
        raise Stop("미확인 요청이 있어 중단합니다. 토스에서 주문 상태를 확인하세요.")
    with os.fdopen(fd,'w') as log:
        log.write(ref+'\n')
        log.flush()
        os.fsync(log.fileno())
    try:
        result=api.register(t,seq,ref)
        receipt=result["conditionalOrderId"]
        require(isinstance(receipt,str) and receipt.strip() and receipt.isprintable()
                and (modification or result.get("clientOrderId")==ref),"등록 응답 확인 불가")
        if on_receipt is not None:
            on_receipt(receipt)
        path.unlink()
    except (Exception,KeyboardInterrupt) as error:
        raise Stop("접수 여부 불명 · 자동 재전송하지 않습니다. 토스에서 조건주문·일반 주문·체결을 확인하세요. 요청 ID "+ref) from error
    return receipt


def review(api,t,seq,suffix,path,ask=input,emit=print):
    require(not path.exists(),"이전 미확인 요청이 있습니다. 토스에서 먼저 대조하세요.")
    name,(fee,fx,total)=verify(api,t,seq)
    ref=secrets.token_hex(16)
    code=secrets.token_hex(3).upper()
    emit(f"\n실계좌 끝 {suffix}  |  {name}")
    show_ticket(t)
    emit(f"예상 매수 수수료 {fee:,} {t.unit} 포함 약 {total:,}원 (등록 시점 기준)")
    if t.market=='US':
        emit(f"참고 환율 {fx:,}원/USD · 자동환전 없음 · 환율 변동으로 원화 가치가 달라집니다.")
    emit("종료해도 접수된 주문은 남습니다. 취소 시 토스에서 조건주문과 이미 발동된 주문을 각각 확인하세요.")
    emit(f"요청 ID {ref}")
    phrase=f"LIVE {t.symbol} {code}"
    started=time.monotonic()
    reply=ask(f'위 매수·매도 한 쌍을 실제 등록하려면 90초 내에 {phrase} 입력 (그 외 취소)  ')
    require(reply==phrase and time.monotonic()-started<=90,"미승인 또는 시간 초과 · 전송하지 않았습니다.")
    # Recheck after the user reviewed the exact, immutable pair.
    after,(new_fee,_,new_total)=verify(api,t,seq)
    require(after==name and new_fee<=fee and new_total<=total and time.monotonic()-started<=100,
            "검토 당시보다 비용이 늘었거나 검증 시간이 초과됐습니다. 전송하지 않았습니다.")
    receipt=commit(api,t,seq,ref,path)
    emit("조건주문 등록 응답 수신 · ID "+receipt)
    emit("아직 매수·매도 체결을 확인한 상태가 아닙니다. 토스 앱에서 등록 내역을 확인하세요.")


def main():
    ROOT.mkdir(mode=0o700,parents=True,exist_ok=True)
    with (ROOT/'pair.lock').open('a') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Stop("이미 이 맥에서 조건주문 작성기가 실행 중입니다.")
        manual_session()


def manual_session():
    require(sys.stdin.isatty() and sys.stdout.isatty(),"직접 연 터미널에서만 사용하세요.")
    require(len(sys.argv)==1,"주문 정보나 키를 실행 인자로 받지 않습니다.")
    path=ROOT/"pending.txt"
    require(not path.exists(),"이전 전송 결과 미확인 · 토스에서 조회 후 ORDERS.md의 복구 절차를 확인하세요.")
    print("MinuteWatch Pair  |  토스증권 OTO 한 건 작성  |  빈칸·오입력 시 중단")
    print("클립보드는 자동으로 읽지 않습니다. 붙여넣은 경우에도 미리보기를 확인하세요.")
    print("가격은 주당 가격입니다. 수량·가격·만료일을 직접 지정하세요. 자동 종목 선정과 재매수는 없습니다.")
    ticket=ask_ticket()
    show_ticket(ticket)
    print("\n여기까지는 오프라인입니다. 같은 키를 쓰는 감시 프로그램을 먼저 종료하세요.")
    if input("토스 실계좌 검증으로 이동하려면 CHECK 입력 (그 외 종료)  ")!="CHECK":
        print("종료 · 증권사 연결 및 주문 없음")
        return
    acct=getpass.getpass("분리된 종합매매 계좌번호 (본인 확인용, 화면에 표시 안 됨)  ").replace("-","").strip()
    client=getpass.getpass("Client ID  ").strip()
    secret=getpass.getpass("Client Secret  ").strip()
    require(acct and client and secret,"값이 비어 있습니다.")
    broker=Broker(client,secret)
    seq=account(broker,acct)
    review(broker,ticket,seq,acct[-4:],path)


if __name__=="__main__":
    try:
        main()
    except Stop as err:
        sys.exit(str(err))
    except (KeyboardInterrupt,EOFError):
        sys.exit("중단했습니다. 전송 중이었다면 토스에서 상태를 확인하세요.")
    except Exception:
        sys.exit("입력·통신·검증 오류로 중단했습니다. 주문 내역은 토스에서 확인하세요.")
