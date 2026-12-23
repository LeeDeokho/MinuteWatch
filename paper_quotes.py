"""Read-only public quotes. No broker authentication, accounts or trading endpoints."""
from __future__ import annotations

import datetime as dt
from decimal import Decimal as D
import http.client
import json
import re
import time
from urllib.parse import quote
from zoneinfo import ZoneInfo

import paper_research as research

ZONES = {'KR': research.KST, 'US': ZoneInfo('America/New_York')}
EXCHANGES = {'KOSPI': {'KSC'}, 'KOSDAQ': {'KOE'}, 'NASDAQ': {'NMS','NGM','NCM'},
             'NYSE': {'NYQ'}, 'AMEX': {'ASE'}}
INDEX = {'KR': '^KS11', 'US': '^GSPC'}
MAX_AGE = 20 * 60  # Public quotes may be delayed. Never backdate a fill.


class NoQuote(Exception):
    pass


def fetch(symbol,period='5d'):
    conn = http.client.HTTPSConnection('query1.finance.yahoo.com', timeout=6)
    try:
        path = '/v8/finance/chart/' + quote(symbol, safe='=') + f'?range={period}&interval=1d&events=splits'
        conn.request('GET', path, headers={'User-Agent': 'MinuteWatch/1.0'})
        response = conn.getresponse()
        if response.status != 200:
            raise Unavailable(f'공개 시세 조회 실패 HTTP {response.status}')
        data = json.loads(response.read(512000), parse_float=D)['chart']['result'][0]
        if data['meta']['symbol'] != symbol:
            raise NoQuote('시세 종목 불일치')
        return data
    finally:
        conn.close()


def positive(x):
    value = D(str(x))
    if not value.is_finite() or not 0 < value < 10**12:
        raise NoQuote('가격 확인 불가')
    return value


def session(meta, m, now):
    current = meta['currentTradingPeriod']['regular']
    stamp = meta['regularMarketTime']
    local = dt.datetime.fromtimestamp(now, ZONES[m])
    return (meta['exchangeTimezoneName'] == ZONES[m].key and local.weekday() < 5
            and current['start'] <= stamp <= now < current['end']
            and now - stamp <= MAX_AGE)


def is_open(m, now):
    local = dt.datetime.fromtimestamp(now, ZONES[m])
    if local.weekday() >= 5 or not 9 <= local.hour < 17:
        return False
    try:
        meta = fetch(INDEX[m])['meta']
    except (Unavailable,OSError,http.client.HTTPException,json.JSONDecodeError):
        try:
            return backup_open(m,int(time.time()))
        except (ValueError,KeyError,TypeError,IndexError,ArithmeticError,http.client.HTTPException,OSError) as exc:
            raise NoQuote('시장 개장 여부 미확인') from exc
    return session(meta, m, int(time.time()))


def instrument(m, symbol, venue):
    if not research.code_ok(m, symbol) or not re.fullmatch('[A-Z0-9][A-Z0-9.-]*', symbol):
        raise NoQuote('종목 형식 오류')
    if m == 'KR' and venue in ('KOSPI','KOSDAQ'):
        return symbol + ('.KS' if venue == 'KOSPI' else '.KQ')
    if m == 'US' and venue in ('NASDAQ','NYSE','AMEX'):
        return symbol.replace('.', '-')
    raise NoQuote('거래소 불일치')


def primary_read(asset, clock=time.time):
    m, s, venue = asset['market'], asset['symbol'], asset['venue']
    data = fetch(instrument(m, s, venue))
    meta = data['meta']
    if (meta['instrumentType'] != 'EQUITY' or meta['exchangeName'] not in EXCHANGES[venue]
            or meta['currency'] != ('KRW' if m == 'KR' else 'USD')):
        raise NoQuote('종목 유형·거래소·통화 불일치')
    now = int(clock())
    if not session(meta, m, now):
        raise NoQuote('정규장 외 또는 지연 시세')
    for event in (data.get('events', {}).get('splits') or {}).values():
        if event['date'] >= asset['created']:
            raise NoQuote('주식 분할 감지 · 수량 대조 전 모의 체결 보류')
    fx = D(1)
    if m == 'US':
        rate = fetch('KRW=X')['meta']
        if (rate['instrumentType'] != 'CURRENCY' or rate['currency'] != 'KRW'
                or not 0 <= clock() - rate['regularMarketTime'] <= MAX_AGE):
            raise NoQuote('원달러 환율 지연')
        fx = positive(rate['regularMarketPrice'])
        if fx <= 1:
            raise NoQuote('환율 확인 불가')
    today = dt.datetime.fromtimestamp(now, ZONES[m]).date()
    bars = data['indicators']['quote'][0]
    prior = [(i,dt.datetime.fromtimestamp(ts, ZONES[m]).date()) for i,ts in enumerate(data['timestamp'])]
    i, day = next((i,d) for i,d in reversed(prior) if d < today)
    prev = positive(bars['close'][i]).quantize(D(1) if m == 'KR' else D('.01'))
    return dict(market=m, symbol=s, venue=venue, at=meta['regularMarketTime'],
                price=str(positive(meta['regularMarketPrice'])), fx=str(fx),
                previous=str(prev), day=str(day), volume=bars['volume'][i])


class Unavailable(NoQuote):
    """Transport failure. A contradictory first quote is never a reason to shop for another."""


def backup_time(doc,market,now,code,kind):
    if (doc['reutersCode']!=code or doc['stockEndType']!=kind or
            doc['nationType']!=('KOR' if market=='KR' else 'USA')):
        raise NoQuote('보조 시세 종목 불일치')
    local=dt.datetime.fromisoformat(doc['localTradedAt'])
    if not local.tzinfo:
        raise NoQuote('보조 시각 확인 필요')
    at=int(local.timestamp())
    local=local.astimezone(ZONES[market])
    current=dt.datetime.fromtimestamp(now,ZONES[market])
    opens,closes=(dt.time(9),dt.time(15,30)) if market=='KR' else (dt.time(9,30),dt.time(16))
    if (doc.get('marketStatus')!='OPEN' or doc.get('marketSessionType','regularMarket')!='regularMarket'
            or local.date()!=current.date() or current.weekday()>=5 or not 0<=now-at<=MAX_AGE
            or not opens<=local.time()<=current.time()<closes):
        raise NoQuote('보조 정규장 시세 대기')
    return at


def backup_open(m,now):
    from paper_analysis import naver
    code='KOSPI' if m=='KR' else '.INX'
    doc=naver(m,'index',code,'basic')
    backup_time(doc,m,now,code,'index')
    return True


def backup_fx(now):
    from paper_analysis import get
    data=json.loads(get('api.stock.naver.com','/marketindex/exchange/FX_USDKRW'))['exchangeInfo']
    stamp=dt.datetime.fromisoformat(data['localTradedAt'])
    if (data['reutersCode']!='FX_USDKRW' or data['symbolCode']!='USD' or not stamp.tzinfo or
            not 0<=now-stamp.timestamp()<=MAX_AGE):
        raise NoQuote('보조 환율 지연')
    fx=positive(data['closePrice'].replace(',',''))
    if fx<=1:
        raise NoQuote('보조 환율 오류')
    return fx


def backup_read(asset,clock=time.time):
    from paper_analysis import code_for,naver,get
    m,s,venue=(asset[k] for k in ('market','symbol','venue'))
    code=code_for(m,s,venue)
    doc=naver(m,'stock',code,'basic')
    now=int(clock())
    at=backup_time(doc,m,now,code,'stock')
    if (doc['stockExchangeName']!=venue or doc.get('isEtf') or doc.get('tradableStatus','tradable')!='tradable'
            or (m=='US' and (doc['symbolCode']!=s or doc['currencyType']['code']!='USD'
                             or doc.get('stockCodeClassificationType')!='ORD'))):
        raise NoQuote('보조 종목·통화 확인 필요')
    today=dt.datetime.fromtimestamp(now,ZONES[m]).date()
    # No corporate-action feed here. A previous-day position needs a primary check today.
    if dt.datetime.fromtimestamp(asset['created'],ZONES[m]).date()!=today and asset.get('checkedDay')!=str(today):
        raise NoQuote('주식 분할 확인 전 보조 체결 보류')
    if m=='KR':
        # The daily feed may include after-hours NXT. Use the previous KRX closing auction.
        chart=json.loads(get('api.stock.naver.com',f'/chart/domestic/item/{code}?periodType=day'))
        if chart['code']!=code or chart['stockExchangeType']!='KRX' or chart.get('tradeStop'):
            raise NoQuote('보조 거래소 확인 필요')
        pairs=[(dt.date.fromisoformat(q['localDateTime'][:8]),dict(q,closePrice=q['currentPrice']))
               for q in chart['lastPriceInfos'] if q['localDateTime'][8:]=='153000']
    else:
        first=today-dt.timedelta(days=12)
        path=f'/chart/foreign/item/{code}/day?startDateTime={first:%Y%m%d}&endDateTime={today:%Y%m%d}'
        bars=json.loads(get('api.stock.naver.com',path))
        pairs=[(dt.date.fromisoformat(q['localDate']),q) for q in bars]
    day,prior=max((t,b) for t,b in pairs if t<today)
    price=positive(doc['closePrice'].replace(',',''))
    prev=positive(str(prior['closePrice']).replace(',',''))
    delta=D(doc['compareToPreviousClosePrice'].replace(',',''))
    if (today-day).days>7 or abs(price-prev-delta)>D('.01'):
        raise NoQuote('보조 전일 종가 대조 실패')
    return dict(market=m,symbol=s,venue=venue,at=at,price=str(price),fx=str(backup_fx(now) if m=='US' else 1),
                previous=str(prev),day=str(day),volume=int(prior['accumulatedTradingVolume']),provider='네이버')


def read(asset,clock=time.time):
    try:
        return primary_read(asset,clock)
    except (Unavailable,OSError,http.client.HTTPException,json.JSONDecodeError):
        try:
            return backup_read(asset,clock)
        except (ValueError,KeyError,TypeError,IndexError,ArithmeticError,http.client.HTTPException,OSError) as exc:
            raise NoQuote('보조 시세 조회 실패') from exc
