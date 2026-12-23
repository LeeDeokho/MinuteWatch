"""Fixed fictional decisions and observations. Exercises the real paper ledger in memory."""
import datetime as dt

from paper_book import Book
import paper_research as research

START = int(dt.datetime(2026,12,22,9,20,tzinfo=research.KST).timestamp())


def example(symbol, action='매수'):
    return dict(symbol=symbol, name='가상기업 '+symbol[-1], venue='KOSPI', action=action,
                watch_symbol='',watch_venue='',
                reason='가상 실적 개선 시나리오' if action=='매수' else '가상 공시에서 수주 철회 확인',
                limit='10050', stop='9700', target='10500', basis='실적 개선',
                close_date='2026-12-21', close_price='10000', krw_per_unit='1',
                fair_low='11000', fair_high='12000', valuation_date='2026-12-22',
                valuation_currency='KRW', valuation_assumptions='가상 주당 이익 1,000원 및 11~12배',
                valuation_source='https://dart.fss.or.kr/fictional', event_source='https://www.reuters.com/fictional',
                finding='가상 수주 실적 증가', valuation='가상 동종사와 비교', catalyst='가상 실적 발표',
                risk='예시 데이터이며 실제 기업이 아닙니다.', event_date='2027-01-10',timing='확정',
                result='검토', sources=[
                    dict(kind='공시',date='2026-12-20',title='가상 공시',url='https://dart.fss.or.kr/fictional'),
                    dict(kind='기사',date='2026-12-21',title='가상 기사',url='https://www.reuters.com/fictional')])


def observation(symbol, at, price):
    return dict(market='KR',symbol=symbol,venue='KOSPI',at=at,price=str(price),fx='1',
                previous='10000',day='2026-12-21',volume=500000)


def replay():
    book = Book(':memory:',START)
    for n, (symbol, exit_price) in enumerate([('K00001',10700),('K00002',9600),('K00003',10300)]):
        t = START + n*5400
        job = book.reserve(t,lambda m,_: m=='KR')
        book.decision(job,example(symbol),t+20)
        book.mark(observation(symbol,t+60,10000),t+60)
        if n==2:
            t += 7200
            review = book.reserve(t,lambda m,_: m=='KR')
            book.decision(review,example(symbol,'매도'),t+20)
        book.mark(observation(symbol,t+120,exit_price),t+120)
    return book
