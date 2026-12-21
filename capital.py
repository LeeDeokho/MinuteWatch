"""Reconcile a registered ticket with the broker before recycling a single won."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal as D, ROUND_FLOOR
import re

from pair import amount, flat, require, Stop


@dataclass(frozen=True)
class Fill:
    ref: str
    gross: D
    commission: D
    tax: D

    @property
    def costs(self):
        return self.commission+self.tax


@dataclass(frozen=True)
class Result:
    state: str
    buy: Fill|None = None
    sell: Fill|None = None


def order(api,seq,ref,t,side,price):
    require(isinstance(ref,str) and re.fullmatch('[A-Za-z0-9_-]{1,300}',ref),'연결 주문 ID 오류')
    row=api.detail('orders',ref,seq)
    require(row['orderId']==ref and row['symbol']==t.symbol and row['side']==side
            and row['currency']==t.unit and row['orderType']=='LIMIT'
            and amount(row['price'])==price and amount(row['quantity'])==t.qty,'연결 주문 변경·불일치')
    ex=row['execution']
    n=amount(ex['filledQuantity'],True)
    require(n<=t.qty,'체결 수량 오류')
    if row['status'] in ('PENDING','PARTIAL_FILLED'):
        return None
    if row['status'] in ('CANCELED','REJECTED') and n==0:
        return 'empty'
    require(row['status']=='FILLED' and n==t.qty,'주문 중단 또는 부분 체결 확인 필요')
    if any(ex.get(k) is None for k in ('filledAmount','commission','tax')):
        return 'costs'
    fill=Fill(ref,amount(ex['filledAmount']),amount(ex['commission'],True),amount(ex['tax'],True))
    limit=price*n
    require((fill.gross<=limit if side=='BUY' else fill.gross>=limit)
            and fill.costs<fill.gross,'체결금액·비용 불일치')
    return fill


def reconcile(api,seq,identifier,t,*,buy_id=None,target=None,historical=False):
    """An expired condition alone proves neither an empty order nor a closed position."""
    oco=buy_id is not None
    row=api.detail('conditional-orders',identifier,seq)
    require(row['conditionalOrderId']==identifier and row['type']==('OCO' if oco else 'OTO')
            and row['market']==t.market and row['symbol']==t.symbol
            and row['orderType']=='LIMIT' and amount(row['quantity'])==t.qty
            and row['expireDate']==t.expiry.isoformat(),'등록된 조건주문 변경·불일치')
    status=row['status']
    allowed=('WATCHING','ORDERING','ORDERED','COMPLETED','EXPIRED')
    require(status in allowed,'조건 일시정지 또는 상태 불명')
    a,b=row['first'],row['second']
    for leg,side,px in ((a,'SELL' if oco else 'BUY',target if oco else t.buy),(b,'SELL',t.sell)):
        require(leg['orderSide']==side and leg['type']=='STOP' and amount(leg['triggerPrice'])==px
                and amount(leg['orderPrice'])==px,'조건 가격 또는 방향 변경')
        require(leg['status'] in allowed+('HOLDING','CANCELED'),'조건 중지·상태 불명')
    x,y=a.get('triggeredOrderId'),b.get('triggeredOrderId')
    require(x is None or bool(x),'첫 주문 식별 오류')
    require(y is None or bool(y),'두 번째 주문 식별 오류')
    if oco:
        require(not (x and y),'두 매도 주문이 모두 발동됨')
        sell_id=x or y
        sell_px=target if x else t.sell
    else:
        buy_id,sell_id,sell_px=x,y,t.sell
    if not buy_id:
        require(not sell_id,'매수 ID 없이 매도 주문이 존재합니다.')
        if status=='EXPIRED' and a['status']=='EXPIRED' and b['status'] in ('HOLDING','CANCELED','EXPIRED'):
            if not historical: flat(api,seq)
            return Result('expired')
        require(status in ('WATCHING','ORDERING','ORDERED'),'매수 체결 상태 불명')
        return Result('waiting')
    buy=order(api,seq,buy_id,t,'BUY',t.buy)
    if buy=='empty' and status in ('COMPLETED','EXPIRED') and not sell_id and not oco:
        if not historical: flat(api,seq)
        return Result('expired')
    if buy=='costs':
        return Result('costs')
    if buy is None:
        require(not sell_id and not oco and status!='EXPIRED','매수 미완료 상태 확인 필요')
        return Result('partial')
    require(isinstance(buy,Fill),'매수 주문 취소·거절 확인 필요')
    if not sell_id:
        if status=='EXPIRED':
            return Result('exposed',buy)
        require(status in ('WATCHING','ORDERING','ORDERED'),'매도 주문 ID 확인 필요')
        if status=='WATCHING' and b['status']=='WATCHING' and not oco:
            return Result('protect',buy)
        return Result('holding',buy)
    require(buy_id!=sell_id,'주문 ID 중복')
    sell=order(api,seq,sell_id,t,'SELL',sell_px)
    if sell=='costs':
        return Result('costs',buy)
    if sell is None:
        return Result('selling',buy)
    require(isinstance(sell,Fill),'보유 주식과 매도 주문 확인 필요')
    if status not in ('COMPLETED','EXPIRED'):
        return Result('selling',buy)
    if not historical: flat(api,seq)
    return Result('closed',buy,sell)


def close_record(t,result,fx):
    """Budget translation uses one reference rate. No artificial FX gain or deposits."""
    buy,sell=result.buy,result.sell
    require(result.state=='closed' and isinstance(buy,Fill) and isinstance(sell,Fill)
            and buy.ref!=sell.ref,'양쪽 체결을 확인하지 못했습니다.')
    require((t.market=='KR' and fx==1) or (t.market=='US' and fx>1),'손익 환율 오류')
    net=sell.gross-buy.gross-buy.costs-sell.costs
    change=(net*fx).to_integral_value(rounding=ROUND_FLOOR)
    return dict(currency=t.unit,qty=t.qty,buy_id=buy.ref,sell_id=sell.ref,
                buy_amount=buy.gross,sell_amount=sell.gross,
                commission=buy.commission+sell.commission,tax=buy.tax+sell.tax,
                net=net,fx=fx,pnl_krw=int(change))
