"""Offline checks with fabricated public research, CLI, and order inputs."""
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from urllib.request import Request,urlopen
from urllib.error import HTTPError
import research as r
import watch
import pair
from test_watch import config


def date(now,delta=0):
    return (dt.datetime.fromtimestamp(now,r.KST).date()+dt.timedelta(days=delta)).isoformat()


def report(m='KR',t='',now=None):
    now=now or int(time.time())
    zone=r.KST if m=='KR' else r.ZoneInfo('America/New_York')
    close=dt.datetime.fromtimestamp(now,zone).date()-dt.timedelta(days=1)
    while close.weekday()>4:
        close-=dt.timedelta(days=1)
    return dict(basis='가치 회복',close_date=str(close),close_price='21500' if m=='KR' else '52.13',
        krw_per_unit='1' if m=='KR' else '1350.5',name='가상소재',symbol=t or ('010101' if m=='KR' else 'XYZ'),
        finding='예시 시세',valuation='이익 비교',catalyst='실적 예정',risk='모든 자료는 테스트용',
        event_date=date(now,20),timing='예상',result='검토',sources=[
            dict(kind='공시',date=date(now,-12),title='공시 예시',url='https://'+r.SOURCES[m][0]+'/example'),
            dict(kind='기사',date=date(now,-1),title='기사 예시',url='https://www.reuters.com/fixture')])


def fixture(m,t,now):
    return r.normalize(report(m,t,now),m,t,now)


class ResearchTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.now=int(time.time())
        self.book=r.Journal(self.root)
        self.no_broker=patch('pair.http.client.HTTPSConnection',side_effect=AssertionError('no external broker'))
        self.no_broker.start()
        self.addCleanup(self.no_broker.stop)

    def done(self,desk):
        for _ in range(200):
            if not desk.state()['active']:
                return
            time.sleep(.005)
        self.fail('worker timeout')

    def test_schema_is_not_a_ticket(self):
        self.assertEqual(fixture('US','',self.now)['result'],'검토')
        for val in [dict(quantity='1'),dict(orderPrice=0),dict(symbol='XYZ\n'),dict(name='\x1b[1m'),dict(sources=None)]:
            with self.assertRaises(ValueError):
                r.normalize(dict(report('US'),**val),'US','',self.now)
        with self.assertRaises(ValueError):
            r.normalize(report('US'),'US','ABC',self.now)
        with self.assertRaises(ValueError):
            r.prompt('KR','0012;echo junk',self.now)

    def test_sources_need_valid_domains_and_dates(self):
        for bad in ['https://sec.gov.evil.com/ir','http://sec.gov/ir','https://x@sec.gov/ir','https://127.0.0.1/abc','javascript:foo','https://sec.gov/','https://sec.gov\\@test.org/x','https://example.com/sec.gov/']:
            raw=report('US');raw['sources'][0]['url']=bad
            out=r.normalize(raw,'US','',self.now)
            self.assertEqual((out['result'],len(out['sources'])),('보류',1))
        for i,days in [(0,-181),(1,-15),(1,1)]:
            raw=report();raw['sources'][i]['date']=date(self.now,days)
            self.assertEqual(r.normalize(raw,'KR','',self.now)['result'],'보류')

    def test_no_promotion_or_unclear_catalyst(self):
        for d in [dict(event_date=date(self.now,63)),dict(event_date=date(self.now,-2)),
                  dict(timing='미정'),dict(valuation=''),dict(result='보류'),dict(sources=[])]:
            self.assertEqual(r.normalize(dict(report(),**d),'KR','',self.now)['result'],'보류')

    def test_public_close_and_currency(self):
        for m,fields in [('KR',{'close_price':'500001'}),('KR',{'close_price':'9.95'}),
                         ('US',{'close_price':'399.95'}),('US',{'krw_per_unit':''}),
                         ('US',{'close_price':'NaN'}),('KR',{'close_date':date(self.now,-7)}),
                         ('US',{'close_date':date(self.now,1)})]:
            item=r.normalize(dict(report(m,now=self.now),**fields),m,'',self.now)
            self.assertEqual(item['result'],'보류')
        item=fixture('US','',self.now)
        self.assertIn('1,350.5원',item['price_text'])
        before=dt.datetime(2026,12,21,15,29,tzinfo=r.KST).timestamp()
        fields=dict(report(now=before),close_date='2026-12-21')
        self.assertEqual(r.normalize(fields,'KR','',before)['result'],'보류')
        self.assertEqual(r.normalize(fields,'KR','',before+120)['result'],'검토')

    def test_quota_multithreaded_and_restart(self):
        now=int(dt.datetime.now(r.KST).replace(hour=9).timestamp())
        with ThreadPoolExecutor(6) as pool:
            ids=list(pool.map(lambda _:self.book.reserve('KR','',now),range(12)))
        self.assertEqual(sum(i is not None for i in ids),1)
        fresh=r.Journal(self.root)
        self.assertIsNotNone(fresh.reserve('KR','000111',now))
        self.assertIsNone(fresh.reserve('KR','000222',now+1799))
        self.assertIsNone(fresh.reserve('KR','000111',now+3700))
        self.assertIsNotNone(fresh.reserve('KR','000222',now+1800))
        self.assertIsNone(fresh.reserve('KR','000333',now+3600))
        self.assertIsNotNone(fresh.reserve('US','',now))
        self.assertIsNotNone(fresh.reserve('KR','',now+86400))

    def test_max_two_signals(self):
        now=int(dt.datetime.now(r.KST).replace(hour=9).timestamp())
        for i in range(3):
            self.assertEqual(self.book.reserve('US',chr(65+i),now+i*1800) is not None,i<2)
        self.assertIsNotNone(self.book.reserve('US','',now+6000))

    def test_noninteractive_cli_isolated(self):
        # A local executable fixture exercises the entire CLI argument and file interface.
        stub=self.root/'codex'
        stub.write_text('''#!/usr/bin/env python3
import sys,os,json,pathlib
if sys.argv[1:] == ["login","status"]:
    print("Logged in using ChatGPT",file=sys.stderr)
    sys.exit()
a=sys.argv
assert a[1]=="exec" and a[-1]=="-"
assert "read-only" in a and "features.shell_tool=false" in a and 'forced_login_method="chatgpt"' in a
assert "--ephemeral" in a and 'web_search="live"' in a
assert not any("API_KEY" in x or "TOSS" in x for x in os.environ)
data=sys.stdin.read()
assert "010101" in data and "TOPSECRET" not in data
s=json.loads(pathlib.Path(a[a.index("--output-schema")+1]).read_text())
assert not s["additionalProperties"]
pathlib.Path(a[a.index("--output-last-message")+1]).write_text('''+repr(json.dumps(report()))+''')
''')
        stub.chmod(0o700)
        with patch.dict(os.environ,{'PATH':str(self.root)+':'+os.environ['PATH'],
                'TOSS_CLIENT_SECRET':'TOPSECRET','OPENAI_API_KEY':'secret','CODEX_API_KEY':'secret'}):
            exe,env=r.environment(self.root)
            with patch('research.environment',return_value=(exe,env)):
                item=r.invoke('KR','010101',self.now)
        self.assertEqual(item['symbol'],'010101')
        self.assertEqual(item['result'],'검토')

    def test_api_login_stops_before_exec(self):
        for status in [b'Not logged in using ChatGPT',b'Not logged in',b'Logged in using an API key',b'Unknown']:
            with patch('research.environment',return_value=('codex',{'CODEX_HOME':str(self.root)})),\
                 patch('research.subprocess.run',return_value=subprocess.CompletedProcess([],0,status,b'')),\
                 patch('research.subprocess.Popen') as proc,self.assertRaises(r.ResearchError):
                r.invoke('KR','',self.now)
            proc.assert_not_called()

    def test_research_worker_pins_only_no_orders(self):
        alert=Mock()
        desk=r.Desk(self.book,fixture,on_result=alert)
        dash=watch.Dashboard(config(),desk=desk)
        with patch('pair.Broker') as broker:
            self.assertTrue(desk.start('KR'))
            self.done(desk)
            self.assertIn('010101',dash.scan_config(self.now+60)['watch']['KR'])
            self.assertNotIn('010101',dash.cfg['watch']['KR'])
            self.assertNotIn('010101',dash.scan_config(self.now+90000)['watch']['KR'])
            broker.assert_not_called()
        alert.assert_called_once()
        self.assertEqual(r.Desk(r.Journal(self.root),fixture).state()['items'][0]['symbol'],'010101')

    def test_failure_pauses_auto(self):
        broken=Mock(side_effect=RuntimeError('TOPSECRET'))
        d=r.Desk(self.book,broken);d.start('US');self.done(d)
        self.assertFalse(d.start('KR','010101'))
        self.assertNotIn('TOPSECRET',json.dumps(d.state()))
        self.assertEqual(d.state()['counts']['US'],1)
        self.assertEqual(d.state()['attempts'],['US'])
        self.assertFalse(d.state()['items'])

    def test_auto_filter(self):
        d=r.Desk(self.book,fixture)
        m={'KR':{'state':'정규장','checked':2,'warning':''}}
        row=dict(market='KR',symbol='012345',time=self.now,spread=.2,price=333)
        with patch.object(d,'start',return_value=True) as start:
            d.scan(m,[row],self.now);start.assert_called_once_with('KR','012345')
            start.reset_mock();d.scan(m,[row],self.now+71);start.assert_called_once_with('KR')
            start.reset_mock();m['KR']['warning']='통신 장애';d.scan(m,[row],self.now);start.assert_not_called()

    def test_browser_cannot_submit_orders(self):
        d=r.Desk(self.book,fixture)
        dash=watch.Dashboard(config(),desk=d,research_only=True)
        srv,url=watch.serve(dash)
        self.addCleanup(srv.server_close);self.addCleanup(srv.shutdown)
        origin='http://127.0.0.1:'+str(srv.server_port)
        def post(path,data,site=origin):
            req=Request(url+path,data=json.dumps(data).encode(),headers={'Origin':site,'Content-Type':'application/json'})
            with urlopen(req,timeout=3) as res:return res.status
        for path,data in [('orders',{}),('pair',{}),('research',{'market':'US','symbol':'ABC'}),('research',{'market':'US','price':0})]:
            with self.assertRaises(HTTPError):post(path,data)
        with self.assertRaises(HTTPError):post('research',{'market':'KR'},'http://example.org')
        self.assertEqual(post('research',{'market':'KR'}),204)
        self.done(d)
        with self.assertRaises(HTTPError):post('research',{'market':'KR'})
        with urlopen(url+'state') as res:
            view=json.load(res)
        self.assertTrue(view['researchOnly'])
        self.assertEqual(view['research']['items'][0]['symbol'],'010101')

    def test_draft_preview_only(self):
        stamp=self.now
        draft=f'MW1 {stamp} KR 010101 2 23000 24000 {pair.today()}'
        ticket=pair.draft(draft)
        self.assertEqual(ticket.qty,2)
        for wrong in [draft+' LIVE',draft.replace(str(stamp),str(stamp-610)),draft.replace('2 23000','80 23000'),
                      draft.replace('010101','script!'),draft.replace('2 23000','0 23000'),draft+'\nCHECK']:
            with self.assertRaises(pair.Stop):pair.draft(wrong)
        with patch('sys.stdin.isatty',return_value=True),patch('sys.stdout.isatty',return_value=True),\
             patch('sys.argv',['pair.py']),patch('builtins.input',side_effect=[draft,'']),\
             patch('builtins.print'),patch('pair.ROOT',self.root),patch('pair.Broker') as broker:
            pair.main()
            broker.assert_not_called()


if __name__=='__main__':
    unittest.main()
