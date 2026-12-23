"""Offline simulation tests. No ChatGPT session, broker or remote price service required."""
import contextlib
import datetime as dt
from decimal import Decimal as D
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import paper
import paper_ai
from paper_book import Book, SEED, execution
from paper_demo import START, example, observation, replay
import paper_quotes as quotes
import paper_research as research
import watch


def opened(m, now):
    return m=='KR'


def filled(now=START):
    book = Book(':memory:',now)
    book.decision(book.reserve(now,opened),example('K00001'),now+20)
    book.mark(observation('K00001',now+60,10000),now+60)
    return book


class PaperTests(unittest.TestCase):
    def setUp(self):
        for name in ('paper_quotes.http.client.HTTPSConnection','paper_research.subprocess.Popen',
                     'pair.Broker.register','engine.Connection.sell_day','engine.Connection.cancel_watched'):
            no = patch(name,side_effect=AssertionError(name))
            no.start()
            self.addCleanup(no.stop)
        self.book = Book(':memory:',START)
        self.addCleanup(self.book.db.close)

    def test_full_replay_reinvests_only_realized_proceeds(self):
        book = replay()
        self.addCleanup(book.db.close)
        buys = [e for e in book.events() if e['kind']=='매수']
        sells = [e for e in book.events() if e['kind']=='매도']
        self.assertEqual([e['qty'] for e in buys],[49,53,50])
        self.assertGreater(buys[1]['total'],SEED)
        self.assertEqual([e['reason'] for e in sells],['익절 기준 도달','손절 기준 도달','GPT 매도 판단'])
        self.assertEqual(sum(e['net'] for e in sells),20314)
        self.assertEqual(book.snapshot()['equity'],520314)
        self.assertEqual(book.s['closed'],3)
        self.assertEqual(book.s['wins'],2)
        self.assertIsNone(book.s['asset'])
        self.assertTrue(all(e['cash']>=0 for e in book.events()))

    def test_rejects_missing_sources_wrong_dates_bad_ranges_and_external_qty(self):
        for data in [dict(sources=[]),dict(event_date='2027-02-20'),dict(limit='11000'),
                     dict(fair_low='9900'),dict(timing='예상'),dict(action='매도'),
                     dict(target='NaN'),dict(stop='10051'),dict(venue='NYSE'),
                     dict(valuation_currency='USD'),dict(reason=''),dict(valuation_source='')]:
            with self.subTest(data=data):
                book = Book(':memory:',START)
                book.decision(book.reserve(START,opened),dict(example('K00001'),**data),START+20)
                self.assertIsNone(book.s['asset'])
                self.assertEqual(book.s['cash'],SEED)
                book.db.close()
        b = self.book
        b.decision(b.reserve(START,opened),dict(example('K00001'),qty=9999),START+20)
        b.mark(observation('K00001',START+60,10000),START+60)
        self.assertEqual(b.s['asset']['qty'],49)

    def test_waiting_no_duplicate_or_backdated_fills(self):
        b=self.book
        b.decision(b.reserve(START,opened),example('K00001'),START+20)
        for t in (START,START+20,START+65):
            with self.assertRaises(quotes.NoQuote):
                b.mark(observation('K00001',t,9900),START+60)
        with self.assertRaises(quotes.NoQuote):
            b.mark(observation('K00002',START+60,9900),START+60)
        b.mark(observation('K00001',START+60,10050),START+60)
        self.assertEqual(b.s['cash'],SEED)  # includes slippage
        b.mark(observation('K00001',START+120,10000),START+120)
        with self.assertRaises(quotes.NoQuote):
            b.mark(observation('K00001',START+120,13000),START+180)
        self.assertEqual(b.s['closed'],0)
        self.assertIsNone(b.reserve(START+180,opened))
        self.assertLess(b.snapshot()['equity'],SEED)
        b.mark(observation('K00001',START+240,9100),START+240)
        self.assertLess(b.s['cash'],SEED)
        self.assertEqual(b.s['closed'],1)
        b.mark(observation('K00001',START+300,11000),START+300)
        self.assertEqual(b.s['closed'],1)
        b.decision(b.reserve(START+5500,opened),example('K00001'),START+5550)
        self.assertIsNone(b.s['asset'])

    def test_no_stale_fills_with_delay_expiry_or_previous_close_mismatch(self):
        b=self.book
        b.decision(b.reserve(START,opened),example('K00001'),START+20)
        with self.assertRaises(quotes.NoQuote):
            b.mark(observation('K00001',START+21,10000),START+1300)
        b.mark(observation('K00001',START+1820,10000),START+1820)
        self.assertIsNone(b.s['asset'])
        b.decision(b.reserve(START+5500,opened),example('K00002'),START+5520)
        b.mark(dict(observation('K00002',START+5600,10000),previous='9000'),START+5600)
        self.assertEqual(b.s['cash'],SEED)
        self.assertIsNone(b.s['asset'])

    def test_gpt_sell_requires_new_quote(self):
        b = filled()
        self.addCleanup(b.db.close)
        review = b.reserve(START+7200,opened)
        self.assertEqual(review['held']['entry'],'10005')
        b.decision(review,example('K00001','매도'),START+7300)
        b.mark(observation('K00001',START+7280,10200),START+7310)
        self.assertEqual(b.s['closed'],0)
        b.mark(observation('K00001',START+7350,10200),START+7350)
        self.assertEqual(b.s['closed'],1)
        self.assertGreater(b.s['cash'],SEED)

    def test_invalid_review_and_late_review_cannot_sell(self):
        b=filled()
        self.addCleanup(b.db.close)
        job = b.reserve(START+7200,opened)
        b.decision(job,example('K00002','매도'),START+7220)
        self.assertNotIn('exit_at',b.s['asset'])
        b.mark(observation('K00001',START+7240,11000),START+7240)
        b.decision(job,example('K00001','매도'),START+7300)
        self.assertIsNone(b.s['asset'])
        self.assertEqual(b.s['closed'],1)

    def test_end_waits_for_new_observation_then_stops(self):
        b=filled()
        self.addCleanup(b.db.close)
        end = START+60*86400
        self.assertIsNone(b.reserve(end,opened))
        self.assertIsNotNone(b.s['asset'])
        b.mark(observation('K00001',end,10000),end)
        self.assertTrue(b.tick(end))
        self.assertEqual(b.events()[-1]['reason'],'운용 기간 종료')
        self.assertIsNone(b.reserve(end+100,opened))

    def test_fresh_usd_valuation_and_costs(self):
        b = self.book
        now = int(dt.datetime(2026,12,22,9,40,tzinfo=quotes.ZONES['US']).timestamp())
        job = b.reserve(now,lambda m,t:m=='US')
        raw = dict(example('XYZ'),venue='NASDAQ',valuation_currency='USD',limit='50.25',stop='48',target='52',
                   fair_low='56',fair_high='60',close_price='50',krw_per_unit='1350')
        raw['valuation_source']=raw['sources'][0]['url']='https://www.sec.gov/fictional'
        b.decision(job,raw,now+10)
        q = dict(observation('XYZ',now+120,50),market='US',venue='NASDAQ',previous='50',fx='1350')
        b.mark(q,now+120)
        self.assertEqual(b.s['asset']['qty'],7)
        self.assertEqual(b.s['asset']['entry'],'50.03')
        # A gain in USD can be a loss in KRW after conversion.
        b.mark(dict(q,price='52',fx='1200',at=now+180),now+180)
        self.assertLess(b.s['realized'],0)
        self.assertEqual(b.s['cash'],SEED+b.s['realized'])
        self.assertEqual(execution('US',D('50'),D('1350'),True)[1],D('50.03')*1350*D('1.003'))

    def test_persist_pending_position_profit_and_quota(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d)/'portfolio.sqlite3'
            b=Book(path,START)
            job=b.reserve(START,opened)
            b.decision(job,example('K00001'),START+10)
            b.db.close()
            b=Book(path,START+60)
            b.mark(observation('K00001',START+60,10000),START+60)
            b.db.close()
            b=Book(path,START+120)
            self.assertEqual(b.s['asset']['qty'],49)
            b.mark(observation('K00001',START+120,11000),START+120)
            cash=b.s['cash']
            b.db.close()
            b=Book(path,START+180)
            self.assertEqual(b.s['cash'],cash)
            self.assertGreater(cash,SEED)
            self.assertIsNone(b.reserve(START+180,opened))
            self.assertEqual(b.reserve(START+5500,opened)['scope'],'medium')
            self.assertEqual(b.reserve(START+11000,opened)['scope'],'small')
            self.assertIsNone(b.reserve(START+17000,opened))
            self.assertEqual(len(list(Path(d).iterdir())),1)
            b.db.close()

    def test_read_only_dashboard_and_replay_never_contact_broker(self):
        board=paper.Board(self.book,'demo')
        srv,url=watch.serve(board,paper=True)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        with urlopen(url,timeout=3) as res:
            html=res.read().decode()
        self.assertIn('모의 투자 전용',html)
        self.assertNotIn('Pair.command',html)
        with urlopen(url+'state',timeout=3) as res:
            self.assertEqual(json.load(res)['cash'],SEED)
        for name in ('orders','research','levels','approve'):
            with self.assertRaises(HTTPError) as err:
                urlopen(Request(url+name,data=b'{}'),timeout=3)
            self.assertEqual(err.exception.code,403)
        with patch('sys.argv',['paper.py','--mode','replay']),patch('paper.paper_ai.login') as login,contextlib.redirect_stdout(io.StringIO()):
            paper.main()
            login.assert_not_called()

    def test_once_runs_gpt_to_simulation_only(self):
        def measured(job,cancel,usage,*,login_info):
            self.assertEqual(login_info,('fake',{}))
            usage.update(input_tokens=2000,cached_input_tokens=900,output_tokens=600)
            return example('K00001')
        with patch('paper.time.time',return_value=START),patch('paper.quotes.is_open',side_effect=opened), \
             patch('paper_ai.login',return_value=('fake',{})),patch('paper_plan.floor',return_value=10), \
             patch('paper_insights.account',return_value=[dict(remaining=50,minutes=300,reset=START+3600)]), \
             patch('paper.paper_ai.decide',side_effect=measured) as ai,contextlib.redirect_stdout(io.StringIO()):
            paper.run(self.book,once=True)
            ai.assert_called_once()
        self.assertEqual(self.book.s['asset']['qty'],0)
        self.assertEqual(self.book.s['cash'],SEED)
        self.assertEqual(self.book.snapshot()['events'][-1]['tokens']['input_tokens'],2000)

    def test_cli_token_metadata_only(self):
        counters=dict(input_tokens=500,cached_input_tokens=300,output_tokens=80)
        stream=(b'{"type":"item.completed","data":"DO NOT STORE"}\n'+
                json.dumps(dict(type='turn.completed',usage=dict(counters,reasoning_output_tokens=65))).encode())
        def emulate(args,**kwargs):
            self.assertIn('--json',args)
            self.assertIn('--ignore-user-config',args)
            self.assertIn('--no-subagents',args)
            self.assertIn('read-only',args)
            Path(args[args.index('--output-last-message')+1]).write_text(json.dumps(example('K00001')))
            from unittest.mock import Mock
            child=Mock(returncode=0)
            child.communicate.return_value=(stream,None)
            return child
        usage={}
        with patch('paper_research.subprocess.Popen',side_effect=emulate),patch('paper_ai.login',return_value=('codex',{})):
            paper_ai.decide(self.book.reserve(START,opened),threading.Event(),usage)
        self.assertEqual(usage,counters)
        self.assertEqual(research.reported_tokens(b'not-json'),{})
        self.assertEqual(research.reported_tokens(b'{"type":"turn.failed"}'),{})
        bad=dict(counters,cached_input_tokens=501)
        self.assertEqual(research.reported_tokens(json.dumps(dict(type='turn.completed',usage=bad)).encode()),{})

    def test_no_api_key_fallback_or_implicit_trade_tools(self):
        job = self.book.reserve(START,opened)
        self.assertIn('모의 투자',paper_ai.question(job))
        with patch('paper_research.environment',return_value=('codex',{})),patch('paper_research.signed_in',return_value=False), \
             patch('paper_research.completion') as complete,self.assertRaises(research.ResearchError):
            paper_ai.decide(job,None)
        complete.assert_not_called()

    def test_quote_source_rejects_delayed_or_wrong_asset(self):
        meta=dict(instrumentType='EQUITY',currency='KRW',exchangeName='KSC',regularMarketPrice=10000,
                  exchangeTimezoneName='Asia/Seoul',regularMarketTime=START,
                  currentTradingPeriod={'regular':dict(start=START-1200,end=START+12000)})
        result=dict(meta=meta,timestamp=[START-86400,START],indicators={'quote':[dict(close=[10000,9900],volume=[500000,4000])]})
        a=dict(market='KR',symbol='K00001',venue='KOSPI',created=START-20)
        with patch('paper_quotes.fetch',return_value=result) as fetch:
            self.assertEqual(quotes.read(a,lambda:START)['previous'],'10000')
            fetch.assert_called_once_with('K00001.KS')
            with self.assertRaises(quotes.NoQuote):
                quotes.read(a,lambda:START+1201)
            meta['instrumentType']='ETF'
            with self.assertRaises(quotes.NoQuote):
                quotes.read(a,lambda:START)
            meta['instrumentType']='EQUITY'
            result['events']={'splits':{'new':{'date':START}}}
            with self.assertRaises(quotes.NoQuote):
                quotes.read(a,lambda:START)
        with self.assertRaises(quotes.NoQuote):
            quotes.instrument('US','../test','NYSE')
