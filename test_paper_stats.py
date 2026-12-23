"""Offline regression coverage for the desktop update. Never touches the real ledger."""
import datetime as dt
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import paper
from paper_book import Book, SEED
from paper_demo import START, example, observation, replay
import paper_insights as insights
import paper_stats as stats
import paper_research as research


def korea(m,_):
    return m=='KR'


def us(m,_):
    return m=='US'


def kst(day,hour,minute):
    return int(dt.datetime(2026,12,day,hour,minute,tzinfo=research.KST).timestamp())


class AnalysisTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root/'portfolio.sqlite3'
        for target in ('paper_quotes.fetch','paper_research.completion','paper_ai.login','paper_research.subprocess.Popen'):
            mock = patch(target,side_effect=AssertionError(target))
            mock.start()
            self.addCleanup(mock.stop)

    def book(self,now=START):
        b = Book(self.path,now)
        self.addCleanup(b.db.close)
        return b

    def test_us_midnight_results_spacing_relaunch_and_daily_attribution(self):
        at = kst(22,23,55)
        b = self.book(at)
        job = b.reserve(at,us)
        b.tick(at+320)
        b.decision(job,dict(example('XYZ','관망'),venue='NASDAQ'),at+360,
                   usage=dict(input_tokens=675,cached_input_tokens=350,output_tokens=126))
        self.assertEqual(b.events()[-1]['kind'],'관망')
        self.assertIsNone(b.reserve(at+361,us))
        b.db.close()
        b = self.book(at+500)
        self.assertIsNone(b.reserve(at+5399,us))
        self.assertEqual(b.s['usage']['US']['picks'],0)
        s = b.snapshot()['stats']
        self.assertEqual((s['today']['total'],s['week']['total'],s['week']['input_tokens']),(0,1,675))
        self.assertEqual(s['days'][0]['usage']['success'],1)
        self.assertEqual(s['days'][1]['decisions'][0]['kind'],'관망')
        self.assertIsNotNone(b.reserve(at+5400,us))

    def test_us_review_still_waits_two_hours_after_rollover(self):
        t = kst(22,23,34)
        b = self.book(t)
        item = dict(example('XYZ'),venue='NASDAQ',valuation_currency='USD',limit='50.25',stop='48',
                    target='52',fair_low='56',fair_high='60',close_price='50',krw_per_unit='1350')
        item['valuation_source']=item['sources'][0]['url']='https://www.sec.gov/fictional'
        b.decision(b.reserve(t,us),item,t+5)
        q=dict(observation('XYZ',t+120,50),market='US',venue='NASDAQ',previous='50',fx='1350')
        b.mark(q,t+120)
        self.assertIsNone(b.reserve(t+7199,us))
        self.assertEqual(b.reserve(t+7200,us)['scope'],'holding')

    def test_legacy_book_without_equity_table_and_untagged_research(self):
        b = self.book()
        job=b.reserve(START,korea)
        b.decision(job,example('K00001','관망'),START+10)
        events=b.events()
        events[1].pop('market')
        events[1].pop('scope')
        with b.db:
            b.db.execute('DROP TABLE equity')
            b.db.execute('UPDATE events SET data=? WHERE id=2',(json.dumps(events[1]),))
        b.db.close()
        before=self.path.read_bytes()
        paused=Book(self.path,START+20,readonly=True)
        self.assertEqual(paused.snapshot()['stats']['all']['KR'],1)
        paused.db.close()
        self.assertEqual(before,self.path.read_bytes())
        b=self.book(START+30)
        self.assertEqual(events,b.events())
        self.assertEqual(b.snapshot()['stats']['all']['measured'],0)
        self.assertIsNone(b.reserve(START+50,korea))
        self.assertEqual(b.equity(),SEED)

    def test_operator_limits_and_unreadable_settings_block_new_research_only(self):
        b = self.book()
        file = self.root/'limits.json'
        self.assertEqual(stats.limits(self.root),{'KR':6,'US':6})
        file.write_text('{"KR":1,"US":0}')
        limits=stats.limits(self.root)
        self.assertIsNone(b.reserve(START,us,limits=limits))
        b.decision(b.reserve(START,korea,limits=limits),example('K00001'),START+20)
        b.mark(observation('K00001',START+60,10000),START+60)
        b.mark(observation('K00001',START+120,10600),START+120)
        self.assertEqual(b.s['closed'],1)
        b.db.close()
        b = self.book(START+5400)
        self.assertIsNone(b.reserve(START+5400,korea,limits=stats.limits(self.root)))
        for bad in ['{','{"KR":7,"US":0}','{"KR":true,"US":2}','{"KR":1}']:
            file.write_text(bad)
            self.assertIsNone(stats.limits(self.root))
        with patch('paper.time.time',return_value=START+5401), patch('paper.quotes.is_open') as opened:
            paper.run(b,once=True,settings=self.root,desktop=True)
            opened.assert_not_called()
        self.assertEqual(b.s['usage']['KR']['picks'],1)

    def test_replay_metrics_and_conversions(self):
        book=replay()
        self.addCleanup(book.db.close)
        s=book.snapshot()
        p=s['stats']['performance']
        self.assertAlmostEqual(p['win'],200/3)
        buys=[e for e in s['events'] if e['kind']=='매수']
        sells=[e for e in s['events'] if e['kind']=='매도']
        self.assertAlmostEqual(p['mean'],sum(e['net']/b['total'] for b,e in zip(buys,sells))*100/3)
        self.assertEqual(p['holding'],2460)
        self.assertEqual(s['equity'],520314)
        self.assertEqual(s['stats']['all']['converted'],4)
        self.assertEqual(s['stats']['days'][0]['realized'],20314)

    def test_intraday_drawdown_survives_recovery_without_sell(self):
        b=self.book()
        b.decision(b.reserve(START,korea),example('K00001'),START+10)
        for t,p in [(60,10000),(120,10450),(180,9750),(240,10480)]:
            b.mark(observation('K00001',START+t,p),START+t)
            if t==120:
                peak=b.equity()
            if t==180:
                trough=b.equity()
        b.db.close()
        snapshot=self.book(START+250).snapshot()
        self.assertEqual(snapshot['closed'],0)
        self.assertAlmostEqual(snapshot['stats']['performance']['drawdown'],100*(trough/peak-1))
        self.assertIsNone(snapshot['stats']['performance']['mean'])

    def test_failures_interruption_monday_rollover_and_reports(self):
        t=kst(27,23,56)  # synthetic Sunday market
        b=self.book(t)
        b.reserve(t,us)
        b.save(t+5,'조사 실패','시간 초과',tokens=dict(input_tokens=300,cached_input_tokens=42,output_tokens=20))
        b.reserve(t+6000,us)
        s=b.snapshot(running=True)['stats']
        self.assertEqual(s['today']['active'],1)
        s=b.snapshot()['stats']
        self.assertEqual((s['week']['total'],s['week']['stopped'],s['week']['failed']),(1,1,0))
        self.assertEqual((s['all']['measured'],s['all']['failed'],s['all']['success']),(1,1,0))
        stats.write_reports(self.root,s['days'])
        first=self.root/'Reports'/'2026-12-27.md'
        self.assertIn('조사 실패',first.read_text())
        self.assertIn('입력 300',first.read_text())
        modified=first.stat().st_mtime_ns
        stats.write_reports(self.root,s['days'])
        self.assertEqual(first.stat().st_mtime_ns,modified)
        self.assertEqual(len(list(first.parent.glob('*.md'))),2)

    def test_analytics_cannot_open_or_rewrite_a_position(self):
        b=self.book()
        raw=dict(example('K00001','관망'),symbol='',watch_symbol='K00001',watch_venue='KOSPI')
        b.decision(b.reserve(START,korea),raw,START+5)
        s=b.snapshot()
        self.assertIsNone(s['asset'])
        self.assertEqual(s['stats']['watch'][0]['symbol'],'K00001')
        self.assertEqual(s['stats']['all']['converted'],0)
        b.decision(b.reserve(START+5500,korea),example('K00002'),START+5510)
        b.cancel(START+5520,'매수 대기 만료')
        self.assertEqual(b.snapshot()['stats']['watch'][-1]['symbol'],'K00002')
        self.assertEqual(b.equity(),SEED)

    def test_observations_and_split_stale_error_and_currency(self):
        stop=threading.Event()
        now=START+120
        def sample(symbol):
            m='KR' if symbol in ('^KS11','K00001.KS') else 'US'
            return dict(meta=dict(symbol=symbol,exchangeTimezoneName=insights.quotes.ZONES[m].key,
                regularMarketTime=now,regularMarketPrice=1300 if symbol=='KRW=X' else 100,
                currency='USD' if symbol=='^GSPC' else 'KRW',exchangeName='KSC',
                instrumentType='INDEX' if symbol.startswith('^') else 'CURRENCY' if symbol=='KRW=X' else 'EQUITY',
                currentTradingPeriod=dict(regular=dict(start=now-30,end=now+5000))))
        w=dict(at=START,market='KR',venue='KOSPI',symbol='K00001',key='A',verify='')
        tracks={}
        with patch('paper_quotes.fetch',side_effect=sample):
            insights.collect(tracks,[w],SEED,stop,clock=lambda:now)
        self.assertEqual(tracks['US']['first']['fx'],1300)
        self.assertEqual(tracks['A']['first']['at'],now)
        now+=600
        with patch('paper_quotes.fetch',side_effect=sample):
            insights.collect(tracks,[w],503000,stop,clock=lambda:now)
        self.assertEqual((tracks['US']['first']['equity'],tracks['US']['last']['equity']),(500000,503000))
        split=sample('K00001.KS')
        split['events']={'splits':{'abc':{'date':now}}}
        with patch('paper_quotes.fetch',return_value=split):
            insights.collect(tracks,[w],SEED,stop,clock=lambda:now)
        self.assertTrue(tracks['A']['split'])
        self.assertTrue(tracks['US']['error'])
        self.assertEqual(tracks['US']['first']['equity'],SEED)
        insights.write_tracks(self.root,START,tracks)
        self.assertEqual(insights.read_tracks(self.root,START),tracks)
        self.assertEqual(insights.read_tracks(self.root,START+1),{})

    def test_account_only_uses_reported_windows_and_discards_sensitive_fields(self):
        result=dict(rateLimits=dict(primary=dict(usedPercent=33,windowDurationMins=10080,resetsAt=START),
                                    secondary=None,credits={'balance':'private'}))
        self.assertEqual(insights.quota_windows(result),[dict(remaining=67,minutes=10080,reset=START)])
        result['rateLimits']['primary']['usedPercent']=-1
        self.assertEqual(insights.quota_windows(result),[])


if __name__=='__main__':
    unittest.main()
