import copy
import datetime as dt
import json
import time
import unittest
from unittest.mock import Mock
import urllib.request as http
from urllib.error import HTTPError
import market as m
from watch import Dashboard, HERE, serve, example

BASE=m.epoch("2026-03-25T09:30:00+09:00")
def config():
    return m.validate(json.loads((HERE/'settings.json').read_text()))

def iso(t):
    return dt.datetime.fromtimestamp(t,m.KST).isoformat()

def candles(t=BASE,close=102,vol=350):
    return [dict(timestamp=iso(t-i*60),currency='KRW',volume=str(100 if i else vol),
                 closePrice=str(100 if i else close)) for i in range(12)]

def book(t):
    return dict(currency="KRW",timestamp=iso(t),asks=[dict(price=105,volume=20),dict(price=102.1,volume=10)],
                bids=[dict(price=101.9,volume=10),dict(price=101.8,volume=2)])

class MockFeed:
    def __init__(self):
        self.seen=[]
        self.now=BASE+6
    def get(self,path,**args):
        self.seen.append(path)
        if path.startswith('market-calendar'):
            regular={'startTime':iso(BASE-1800),'endTime':iso(BASE+7200),
                     'singlePriceAuctionStartTime':iso(BASE+6600)}
            return dict(today=dict(date=args['date'],integrated=dict(regularMarket=regular),regularMarket=None))
        if path=='stocks/all':
            return [dict(symbol=f'{i:06}',name=f'예시{i}',isCommonShare=True,securityType="STOCK") for i in range(405)]
        if path=='prices':
            assert len(args["symbols"].split(','))<=200
            return [dict(symbol=s,timestamp=iso(self.now-2),currency='KRW',
                         lastPrice=102 if s=='000401' and self.now>BASE+60 else 100) for s in args['symbols'].split(',')]
        if path=='rankings':
            return dict(rankings=[dict(symbol="000004")])
        if path=='stocks':
            return [dict(symbol=s,name=s,isCommonShare=True,securityType='STOCK',market='KOSPI',
                         status="ACTIVE",currency='KRW',koreanMarketDetail=dict(
                         krxTradingSuspended=s=='005930',liquidationTrading=False)) for s in args['symbols'].split(',')]
        if path=='candles':
            return dict(candles=candles(self.now-6))
        if path=='orderbook':
            return book(self.now-1)
        raise AssertionError(path)


class Tests(unittest.TestCase):
    def runbars(self,bars,levels=None):
        return m.analyse(bars,'KR',BASE,BASE-1800,config(),levels or {})

    def test_interval_config(self):
        for v in [0,2,True,10]:
            with self.assertRaises(ValueError):
                m.validate(dict(config(),scan_minutes=v))
        for v in [1,3,5]:
            m.validate(dict(config(),scan_minutes=v))
        for v in [{'high':2,'low':3},{'low':-1},{'high':float('inf')},{'invalid':10}]:
            with self.assertRaises(ValueError):
                m.validate(dict(config(),levels={'KR':{'000270':v},'US':{}}))

    def test_open_candle_ignored(self):
        bars=candles()
        r=self.runbars([dict(bars[0],timestamp=iso(BASE+60),closePrice=60)]+bars)
        self.assertEqual(r['event'],'상승 포착')
        self.assertEqual(r['multiple'],3.5)
        self.assertAlmostEqual(r['moves']['5'],2)

    def test_down_and_windows(self):
        self.assertEqual(self.runbars(candles(close=97))['event'],'하락 포착')
        bars=candles(close=100)
        bars[3]['closePrice']=98
        self.assertEqual(self.runbars(bars)['event'],'상승 포착')
        bars[5]['closePrice']=104
        self.assertIsNone(self.runbars(bars)['event'])

    def test_insufficient_or_stale(self):
        self.assertIsNone(self.runbars(candles()[:10])['event'])
        self.assertIsNone(self.runbars(candles(vol=110))['event'])
        bars=candles()
        bars[6]['volume']=0
        self.assertIsNone(self.runbars(bars)['event'])
        for d in [candles()[1:],candles(vol=0),candles(close=float('nan')),candles()+candles()]:
            with self.assertRaises(ValueError):
                self.runbars(d)

    def test_user_bound(self):
        self.assertEqual(self.runbars(candles(vol=40),dict(high=102))['event'],'상한 도달')
        self.assertEqual(self.runbars(candles(close=89),dict(low=91))['event'],'하한 도달')

    def test_orderbook(self):
        data=book(BASE)
        check=lambda: m.book_check(data,'KR',BASE+1,102,.3)[1]
        self.assertEqual(check(),'')
        data['timestamp']=iso(BASE-30)
        self.assertEqual(check(),'호가 지연')
        data['timestamp']=iso(BASE)
        data['asks'][1]['price']=104
        self.assertEqual(check(),'호가 차이 과다')
        data['asks'][1]['price']=101
        self.assertEqual(check(),'호가 겹침')

    def test_market_hours(self):
        day='2026-03-25'
        api=MockFeed()
        k=m.session("KR",day,api.get('market-calendar/KR',date=day))
        self.assertEqual(k[1],BASE+6600)
        self.assertIsNone(m.session('US',day,dict(today=dict(date=day,regularMarket=None))))
        us=m.session('US',day,dict(today=dict(date=day,regularMarket=dict(
                   startTime=day+'T22:30:00+09:00',endTime="2026-03-26T05:00:00+09:00"))))
        self.assertEqual(us[1]-us[0],6.5*3600)
        self.assertEqual(dt.datetime.fromtimestamp(us[1],m.ET).date().isoformat(),day)
        with self.assertRaises(ValueError):
            m.session('KR','2026-03-26',api.get('market-calendar/KR',date=day))

    def test_full_scan_and_halt(self):
        api=MockFeed()
        scan=m.Scanner(api,dict(config(),auto_candidates=3),clock=lambda:api.now)
        self.addCleanup(scan.pool.shutdown)
        status,rows=scan.scan(api.now)
        self.assertEqual(status['US']['state'],'휴장')
        self.assertEqual(status['KR']['fresh'],405)
        self.assertEqual(status['KR']['skipped'],1)
        self.assertIn('000004',[r['symbol'] for r in rows])
        api.now+=60
        status,rows=scan.scan(api.now)
        self.assertIn('000401',[r['symbol'] for r in rows])
        self.assertEqual(len(rows),4)
        self.assertNotIn('005930',[r['symbol'] for r in rows])
        self.assertTrue(all(r['event']=='상승 포착' for r in rows))
        self.assertEqual(api.seen.count('stocks/all'),2)
        self.assertEqual(api.seen.count('prices'),6)
        self.assertFalse(set(api.seen)-set(m.ALLOWED))

    def test_dedup(self):
        d=Dashboard(config())
        r={'symbol':'C','market':'US','event':'상승 포착','moves':{},'pinned':False}
        self.assertEqual(len(d.publish({},[r],BASE)),1)
        self.assertFalse(d.publish({},[r],BASE+60))
        d.publish({},[],BASE+120)
        self.assertFalse(d.publish({},[r],BASE+180))
        d.publish({},[],BASE+600)
        self.assertTrue(d.publish({},[r],BASE+660))
        self.assertTrue(d.publish({},[dict(r,event='하락 포착')],BASE+720))

    def test_credential_scope(self):
        api=m.Feed('example','example')
        for path in ['orders','accounts','holdings','orders/123','conditional-orders','../orders','oauth2/token']:
            with self.assertRaises(ValueError):
                api.get(path)
        api._request=Mock(side_effect=[{'access_token':'example','expires_in':86400},[],[]])
        api.get('prices',symbols='AAPL')
        api.get('stocks',symbols='AAPL')
        self.assertEqual(api._request.call_count,3)

    def test_dashboard_access(self):
        d=Dashboard(config(),True)
        example(d)
        srv,url=serve(d)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        with http.urlopen(url+'state') as r:
            self.assertIn('history', json.load(r))
        for req in [http.Request(url+'state',headers={'Host':'unrelated.example'}),
                    http.Request(url+'levels',data=b'{}',headers={'Origin':'https://unrelated.example'}),
                    http.Request(url+'settings.json')]:
            with self.assertRaises(HTTPError):
                http.urlopen(req)

if __name__=="__main__":
    unittest.main()
