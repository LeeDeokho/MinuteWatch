"""Paper-only financial checks, review, backtesting, failover and multi-position invariants."""
import datetime as dt
from decimal import Decimal as D
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import paper
import paper_analysis as audit
import paper_backtest as replay
from paper_book import Book, SEED
from paper_demo import START,example,observation
import paper_quotes as quotes
import paper_review as review
import paper_strategy as plans
from paper_parallel import Pool


class Lab(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root=Path(temp.name)
        block=patch('http.client.HTTPSConnection',side_effect=AssertionError('offline test'))
        block.start()
        self.addCleanup(block.stop)

    def test_decimal_check_and_no_expression_evaluation(self):
        sample=dict(example('K11111'),market='KR',valuation_assumptions='추정 [PER 1000 11 12]')
        self.assertEqual(audit.arithmetic(sample)['status'],'계산 일치')
        self.assertEqual(audit.arithmetic(dict(sample,fair_low='10800'))['status'],'계산 불일치')
        self.assertEqual(audit.arithmetic(dict(sample,valuation_assumptions='[PER 10*100 11 12]'))['status'],'산식 확인 불가')
        self.assertEqual(audit.arithmetic(dict(sample,valuation_currency='USD'))['status'],'통화 불일치')

    def test_filing_host_and_exact_evidence(self):
        link='https://www.sec.gov/Archives/edgar/data/123/000000012300123456/form.htm'
        def check(url):
            return audit.filing(dict(market='US',valuation_source=url,sources=[dict(kind='공시',url=url)],
                                     valuation_assumptions='【Revenue 1,500】'),'AAA')
        with patch.object(audit,'get',return_value='<ix:nonNumeric name="dei:TradingSymbol">AAA</ix:nonNumeric>Revenue <b>1,500</b>') as get:
            check('https://www.sec.gov.evil.example/file.htm')
            check('https://www.sec.gov/Archives/edgar/data/123/000000012300123456/../../foo')
            get.assert_not_called()
            self.assertIn('문구 일치',check(link)['status'])
            get.return_value='<ix:nonNumeric name="dei:TradingSymbol">BBB</ix:nonNumeric>Revenue 1,500'
            self.assertIn('확인 불가',check(link)['status'])
            get.side_effect=ValueError('HTTP 403')
            self.assertIn('미확인',check(link)['status'])

    def test_collect_excludes_estimates_and_reuses(self):
        bank=[dict(reutersCode='005930',stockExchangeName='KOSPI',stockName='가상'),
              dict(itemCode='005930',financeInfo=dict(trTitleList=[
                  dict(isConsensus='N',key='a',title='2024'),dict(isConsensus='Y',key='b',title='2025')],
                  rowList=[dict(title='매출액',columns={'a':dict(value='1,222'),'b':dict(value='9,999')})]))]
        entry=dict(market='KR',symbol='005930',venue='KOSPI',filing=dict(market='KR',sources=[]))
        with patch.object(audit,'naver',side_effect=bank) as fetch:
            data=audit.collect(self.root,[entry,entry],threading.Event())
            self.assertEqual(audit.collect(self.root,[entry],threading.Event()),data)
            self.assertEqual(fetch.call_count,2)
            self.assertEqual(data[audit.key(entry)]['statement']['rows'][0]['values'],['1222'])

    def test_watch_uses_only_post_decision_observations(self):
        def outcome(first,last):
            r=dict(kind='관망',at=START,track='q',audit='key',filing={})
            data=dict(reviews=[r],tracks={'q':dict(first=dict(at=first,px=5),last=dict(at=last,px=6))})
            review.enrich(data,START+700000,{})
            return r
        self.assertNotIn('move',outcome(START,START+100))
        self.assertNotIn('move',outcome(START+1,START+604801))
        self.assertAlmostEqual(outcome(START+1,START+100)['move'],20)

    def test_fx_attribution_reconciles(self):
        result=review.components(dict(qty=2,px='10',fx='1000',total=20060),
                                 dict(px='11',fx='1100',net=4067,at=START,reason='기간 종료'))
        self.assertEqual((result['price'],result['exchange'],result['costs']),(2000,2200,-133))
        self.assertEqual(result['net'],sum(result[k] for k in ('price','exchange','costs')))

    def test_replay_no_lookahead_and_stop_before_target(self):
        bars=[dict(open=D(10000),high=D(12000),low=D(8000),close=D(10000),day=str(i),fx=D(1),volume=200000) for i in range(21)]
        bars[20]['close']=D(8100)
        self.assertFalse(replay.run(bars,'KR',plans.BASE)['trades'])
        bars[19]['close']=D(9600)
        result=replay.run(bars,'KR',plans.BASE)
        self.assertEqual(result['trades'][0]['reason'],'손절')
        self.assertLess(result['cash'],SEED)
        self.assertEqual(result['cash'],SEED+result['trades'][0]['net'])
        self.assertLess(result['drawdown'],0)
        self.assertEqual(replay.run(bars,'KR',plans.BASE,'trend')['cash'],SEED)

    def test_bad_symbols_are_rejected_before_download(self):
        with patch.object(quotes,'fetch') as get:
            with self.assertRaises(quotes.NoQuote):
                replay.execute(dict(symbol='../',venue='KOSPI',sessions=126,signal='dip'),self.root)
            get.assert_not_called()

    def test_backup_works_only_on_transport_failure(self):
        a=dict(market='KR',venue='KOSPI',symbol='005930',created=START)
        doc=dict(reutersCode='005930',stockEndType='stock',nationType='KOR',localTradedAt='2026-12-22T09:20:00+09:00',
                 marketStatus='OPEN',stockExchangeName='KOSPI',closePrice='10,100',compareToPreviousClosePrice='100')
        prior=dict(code='005930',stockExchangeType='KRX',lastPriceInfos=[
            dict(localDateTime='20261221153000',currentPrice=10000,accumulatedTradingVolume=200000),
            dict(localDateTime='20261221195900',currentPrice=10500,accumulatedTradingVolume=230000)])
        with patch.object(quotes,'fetch',side_effect=quotes.Unavailable()),patch.object(audit,'naver',return_value=doc),patch.object(audit,'get',return_value=json.dumps(prior)):
            self.assertEqual(quotes.read(a,lambda:START)['previous'],'10000')
            with self.assertRaises(quotes.NoQuote): quotes.read(a,lambda:START+1300)
            with self.assertRaises(quotes.NoQuote): quotes.read(dict(a,created=START-86400),lambda:START)
            doc['stockExchangeName']='KOSDAQ'
            with self.assertRaises(quotes.NoQuote): quotes.read(a,lambda:START)
        with patch.object(quotes,'primary_read',side_effect=quotes.NoQuote('분할')),patch.object(quotes,'backup_read') as alternate:
            with self.assertRaises(quotes.NoQuote): quotes.read(a)
            alternate.assert_not_called()

    def portfolio(self,n=3):
        path=self.root/'portfolio.sqlite3'
        b=Book(path,START)
        self.addCleanup(b.db.close)
        b.choice=dict(plans.BASE,id='s1',family='s1',name='분산',rules=dict(plans.BASE['rules'],slots=n))
        return b

    def buy(self,b,i,t):
        job=b.reserve(t,lambda m,n:m=='KR')
        self.assertIsNone(job['held'])
        symbol=f'K0000{i}'
        b.decision(job,example(symbol),t+1)
        b.mark(observation(symbol,t+60,10000),t+60)
        return job

    def test_independent_exit_restore_and_costs(self):
        b=self.portfolio()
        for i in range(3):
            job=self.buy(b,i,START+i*5400)
            self.assertEqual(len(job['excluded']),i)
            self.assertEqual(job['cash'],SEED//3)
        self.assertEqual(len(b.positions()),3)
        self.assertNotIn('guide',json.dumps(b.snapshot()))
        b.db.close()
        t=START+11000
        recovered=Book(self.root/'portfolio.sqlite3',t)
        self.addCleanup(recovered.db.close)
        for i in [1,2,0]:
            t+=60
            recovered.mark(observation(f'K0000{i}',t,10600 if i else 9300),t)
            recovered.check(t)
        rows=review.decisions(recovered.events())
        self.assertEqual([r['outcome'] for r in rows],['손절 기준 도달','익절 기준 도달','익절 기준 도달'])
        self.assertEqual(recovered.equity(),SEED+sum(r['result']['net'] for r in rows))
        self.assertEqual(recovered.s['closed'],3)
        self.assertGreater(recovered.snapshot()['stats']['performance']['drawdown'],-10)

    def test_duplicate_rejected_and_pending_expiry_preserves_earlier_stock(self):
        b=self.portfolio()
        self.buy(b,1,START)
        for i in (1,2):
            t=START+i*5400
            job=b.reserve(t,lambda m,n:m=='KR')
            b.decision(job,example(f'K0000{i}'),t+1)
            self.assertEqual(len(b.positions()),i)
        b.tick(t+1801)
        self.assertEqual([a['symbol'] for a in b.positions()],['K00001'])

    def test_review_rotation_and_retire_no_refill(self):
        b=self.portfolio(3)
        self.buy(b,1,START)
        self.buy(b,2,START+5400)
        b.allow_entries=False
        for n in (1,2):
            t=START+5400+n*7200
            job=b.reserve(t,lambda m,stamp:m=='KR')
            self.assertEqual(job['held']['symbol'],f'K0000{n}')
            b.decision(job,example(f'K0000{n}','보유'),t+5)
        self.assertEqual(len(b.positions()),2)

    def test_main_and_side_share_slots_budget(self):
        b=self.portfolio(2)
        rules=b.choice['rules']
        plans.command(self.root,dict(id='base',action='copy',name='분산',rules=rules,revision=0))
        plans.command(self.root,dict(id='s1',action='join',revision=1))
        with Pool(b,self.root) as pool:
            pool.sync(START)
            jobs=pool.reserve(START,lambda m,t:m=='KR',{'KR':6,'US':6})
            self.assertEqual([j['cash'] for _,j in jobs],[500000,250000])
            pool.accept(jobs,[example('K00001')]*2,START+20,{})
            for book in pool.books.values():
                book.mark(observation('K00001',START+60,10000),START+60)
            jobs=pool.reserve(START+5400,lambda m,t:m=='KR',{'KR':6,'US':6})
            self.assertEqual([k for k,j in jobs],['s1'])
            self.assertEqual(jobs[0][1]['excluded'],['K00001'])
            self.assertEqual(pool.snapshot(START+5400)['usage']['KR']['picks'],2)
