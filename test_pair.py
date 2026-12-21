"""Offline only. All network calls replaced with local fixtures."""
from contextlib import redirect_stdout
from datetime import datetime,timedelta
import io
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import Mock,patch
from decimal import Decimal as D
import pair as p


class Fixture:
    def __init__(self):
        self.submissions=[]
        self.overrides={}
        self.flag=False
        self.us=False

    def get(self,name,seq=None,**params):
        if name in self.overrides:
            return self.overrides[name]
        symbol='XYZ' if self.us else '001234'
        currency='USD' if self.us else 'KRW'
        now=datetime.now(p.KST)
        responses={
            'accounts':[dict(accountType='BROKERAGE',accountNo='00000000001',accountSeq=5)],
            'stocks':[dict(symbol=symbol,name='테스트',market='NASDAQ' if self.us else 'KOSPI',currency=currency,
                        securityType='STOCK',isCommonShare=True,status='ACTIVE',
                        koreanMarketDetail=dict(krxTradingSuspended=False,liquidationTrading=False))],
            'holdings':dict(items=[]),
            'orders':dict(orders=[],hasNext=False,nextCursor=None),
            'conditional-orders':dict(conditionalOrders=[],hasNext=False),
            'commissions':[dict(marketCountry='US' if self.us else 'KR',commissionRate='0.001')],
            'exchange-rate':dict(baseCurrency='USD',quoteCurrency='KRW',rate='1350',
                                  validFrom=(now-timedelta(minutes=1)).isoformat(),
                                  validUntil=(now+timedelta(minutes=1)).isoformat()),
            'buying-power':dict(currency=currency,cashBuyingPower='400.00' if self.us else '500000')
        }
        return responses[name]

    def register(self,ticket,seq,ref):
        self.submissions.append((seq,ticket.payload(ref)))
        if self.flag:
            raise TimeoutError
        return {'conditionalOrderId':'fixture-receipt','clientOrderId':ref}


class PairTests(unittest.TestCase):
    def setUp(self):
        network=patch('pair.http.client.HTTPSConnection',side_effect=AssertionError("real network forbidden"))
        network.start()
        self.addCleanup(network.stop)
        tmp=tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(tmp.cleanup)
        self.path=Path(tmp.name)/"pending.txt"
        self.api=Fixture()
        self.t=p.Ticket('KR','001234',3,D('10000'),D('11000'),p.today()+timedelta(days=2))

    def run_review(self,reply):
        with redirect_stdout(io.StringIO()):
            p.review(self.api,self.t,5,"0001",self.path,ask=reply,emit=lambda x:None)

    @staticmethod
    def confirm(prompt):
        return re.search(r"LIVE [A-Z0-9]+ [A-F0-9]{6}",prompt).group()

    def test_single_pair_after_review(self):
        self.run_review(self.confirm)
        self.assertEqual(len(self.api.submissions),1)
        seq,obj=self.api.submissions[0]
        self.assertEqual(seq,5)
        self.assertEqual(obj['first'],{'orderSide':'BUY','triggerPrice':'10000','orderPrice':'10000'})
        self.assertEqual(obj['second'],{'orderSide':'SELL','triggerPrice':'11000','orderPrice':'11000'})
        self.assertEqual((obj['symbol'],obj['quantity'],obj['orderType'],obj['type']),('001234','3','LIMIT','OTO'))
        self.assertFalse(self.path.exists())

    def test_decline(self):
        for reply in ["","Y","LIVE","CHECK","approve all"]:
            with self.assertRaises(p.Stop):
                self.run_review(lambda _:reply)
        self.assertFalse(self.api.submissions)

    def test_expired_confirmation(self):
        with patch('pair.time.monotonic',side_effect=[0,91]),self.assertRaises(p.Stop):
            self.run_review(self.confirm)
        self.assertFalse(self.api.submissions)

    def test_account(self):
        self.assertEqual(p.account(self.api,'00000000001'),5)
        with self.assertRaises(p.Stop):
            p.account(self.api,'11111111')

    def test_reject_occupied_or_insufficient(self):
        for k,v in [('holdings',{'items':[{}]}),('orders',{'orders':[{}]}),
                    ('conditional-orders',{'conditionalOrders':[],'hasNext':True}),
                    ('buying-power',dict(currency='KRW',cashBuyingPower='30000')),('commissions',[])]:
            self.api.overrides={k:v}
            with self.assertRaises(p.Stop):
                self.run_review(self.confirm)
        self.assertFalse(self.api.submissions)

    def test_account_changed(self):
        def change(text):
            self.api.overrides['holdings']=dict(items=[{'symbol':'ABC'}])
            return self.confirm(text)
        with self.assertRaises(p.Stop):
            self.run_review(change)
        self.assertFalse(self.api.submissions)

    def test_invalid_price_or_date(self):
        from dataclasses import replace
        for change in [dict(buy=D('10001')),dict(qty=0),dict(sell=D('-1')),
                       dict(expiry=p.today()-timedelta(days=1)),dict(symbol='../orders')]:
            with self.assertRaises(p.Stop):
                replace(self.t,**change).check()

    def test_fee_included_in_cap(self):
        self.t=p.Ticket("KR","001234",50,D("10000"),D("11500"),p.today())
        with self.assertRaises(p.Stop):
            self.run_review(self.confirm)
        self.assertFalse(self.api.submissions)

    def test_us_cash_and_fx(self):
        self.api.us=True
        self.t=p.Ticket("US","XYZ",2,D("180.22"),D("190.05"),p.today())
        self.run_review(self.confirm)
        self.assertEqual(self.api.submissions[0][1]["first"]["orderPrice"],"180.22")
        self.api.overrides['buying-power']=dict(currency='USD',cashBuyingPower='0')
        with self.assertRaises(p.Stop):
            self.run_review(self.confirm)
        self.api.overrides={'exchange-rate':dict(self.api.get('exchange-rate'),rate="1500")}
        with self.assertRaises(p.Stop):
            self.run_review(self.confirm)
        self.assertEqual(len(self.api.submissions),1)

    def test_no_repeat_after_timeout(self):
        self.api.flag=True
        with self.assertRaises(p.Stop):
            self.run_review(self.confirm)
        self.assertTrue(self.path.exists())
        with self.assertRaises(p.Stop):
            self.run_review(self.confirm)
        self.assertEqual(len(self.api.submissions),1)

    def test_transport_only_once(self):
        def reply(doc):
            a=Mock(status=200)
            a.read.return_value=json.dumps(doc).encode()
            return a
        with patch("pair.http.client.HTTPSConnection") as http:
            conn=http.return_value
            conn.getresponse.side_effect=[reply({'access_token':'TEST'}),
                                         reply({'result':{'conditionalOrderId':'sample','clientOrderId':'abc'}})]
            client=p.Broker("local","fake")
            client.register(self.t,5,"abc")
            with self.assertRaises(p.Stop):
                client.register(self.t,5,"abc")
            self.assertEqual(conn.request.call_count,2)
            verb,path,body,headers=conn.request.call_args.args
            self.assertEqual((verb,path),("POST","/api/v1/conditional-orders"))
            self.assertEqual(json.loads(body),self.t.payload("abc"))
            self.assertEqual(headers["X-Tossinvest-Account"],"5")
            self.assertEqual(headers["Authorization"],"Bearer TEST")

    def test_offline_preview_no_authentication(self):
        with patch("builtins.input",side_effect=["KR","001234","1","10000","11000",str(p.today()),""]), \
             patch("sys.argv",["pair.py"]),patch('sys.stdin.isatty',return_value=True),\
             patch('sys.stdout.isatty',return_value=True),patch('builtins.print'),patch('pair.Broker') as api,\
             patch('pair.ROOT',self.path.parent):
            p.main()
            api.assert_not_called()

if __name__=='__main__':
    unittest.main()
