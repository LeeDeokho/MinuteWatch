"""Offline timing, account protection and recovery tests. Never schedule a real model turn."""
import contextlib
import datetime as dt
import io
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import paper
import paper_insights
import paper_plan as plan
import paper_service
from paper_book import Book, SEED
from paper_demo import START, example, observation
import paper_research as research

LIMITS = {'KR':6,'US':6}


def ts(text):
    return int(dt.datetime.fromisoformat(text).replace(tzinfo=research.KST).timestamp())


def window(remaining, minutes=10080, reset=START+9000):
    return dict(remaining=remaining,minutes=minutes,reset=reset)


class PlanTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root/'portfolio.sqlite3'
        self.b = Book(self.path,START)
        self.addCleanup(self.b.db.close)
        for name in ('paper_quotes.fetch','paper_research.completion','paper_research.signed_in'):
            block = patch(name,side_effect=AssertionError(name))
            block.start()
            self.addCleanup(block.stop)

    def run_check(self, windows, when=START):
        with patch('paper.time.time',return_value=when),patch('paper.quotes.is_open',return_value=True), \
             patch('paper_ai.login',return_value=('fake',{})),patch('paper_insights.account',return_value=windows), \
             patch('paper_ai.decide',return_value=example('K00001','관망')) as ai,contextlib.redirect_stdout(io.StringIO()):
            paper.run(self.b,once=True,settings=self.root)
        return ai.call_count

    def test_guard_equal_below_other_window_and_expired_never_reserve(self):
        self.assertEqual(plan.floor(self.root),10)
        for windows in ([],[window(10)],[window(9)],[window(80),window(5,300)],[window(50,reset=START)]):
            self.assertEqual(self.run_check(windows),0)
        self.assertEqual(self.b.s['usage']['KR']['picks'],0)
        self.assertEqual(len(self.b.events()),1)
        self.assertEqual(self.run_check([window(11)]),1)
        self.assertEqual(self.b.s['usage']['KR']['picks'],1)

    def test_bad_settings_and_unusable_account_block(self):
        config = self.root/'reserve-percent'
        for value in ['','-1','101','NaN','false','12.5','05']:
            config.write_text(value)
            self.assertIsNone(plan.floor(self.root))
            self.assertEqual(self.run_check([window(95)]),0)
        config.write_text('100')
        self.assertEqual(self.run_check([window(100)]),0)
        config.write_text('0')
        self.assertEqual(self.run_check([window(0)]),0)
        self.assertEqual(self.run_check([window(1)]),1)
        for broken in (dict(usedPercent=-5),dict(usedPercent=30,windowDurationMins=0,resetsAt=START)):
            self.assertEqual(paper_insights.quota_windows(dict(rateLimits=dict(
                primary=broken,secondary=dict(usedPercent=10,windowDurationMins=300,resetsAt=START)))),[])

    def test_cooldown_recheck_and_threshold_update(self):
        guard = plan.Guard(self.root,threading.Event())
        with patch('paper_ai.login',return_value=('fake',{})),patch('time.time',return_value=START) as now, \
             patch('paper_insights.account',side_effect=[OSError(),[window(6)],[window(6)]]) as api:
            self.assertFalse(guard.check())
            now.return_value+=200
            self.assertFalse(guard.check())
            self.assertEqual(api.call_count,1)
            now.return_value+=101
            self.assertFalse(guard.check())
            (self.root/'reserve-percent').write_text('5')
            self.assertTrue(guard.check())
            self.assertEqual(api.call_count,3)
            self.assertEqual(guard.login,('fake',{}))
        self.assertTrue(plan.protection(10,dict(at=START,windows=[window(50)]),START+1201))

    def test_guard_never_stops_automatic_exits(self):
        b = self.b
        b.decision(b.reserve(START,lambda *_:True),example('K00001'),START+10)
        b.mark(observation('K00001',START+60,10000),START+60)
        with patch('paper.quotes.read',return_value=observation('K00001',START+7250,10100)):
            self.assertEqual(self.run_check([window(1)],START+7250),0)
        self.assertEqual(b.s['usage']['KR']['reviews'],0)
        self.assertEqual(b.s['asset']['price'],'10100')
        with patch('paper.quotes.read',return_value=observation('K00001',START+7350,9400)):
            self.assertEqual(self.run_check([window(1)],START+7350),0)
        self.assertEqual(b.events()[-1]['reason'],'손절 기준 도달')
        self.assertIsNone(b.s['asset'])

    def test_market_offsets_midnight_limits_and_holidays(self):
        at=ts('2026-12-22T23:55')
        self.b.reserve(at,lambda m,_:m=='US')
        now=ts('2026-12-23T00:01')
        s=self.b.s
        result=plan.forecast(s,now,LIMITS)
        self.assertIn('01:25',result['US'])
        self.assertIn('09:00',result['KR'])
        self.assertIn('꺼짐',plan.forecast(s,now,dict(KR=0,US=6))['KR'])
        self.assertIn('일시정지',plan.forecast(s,now,LIMITS,mode='paused')['US'])
        self.assertIn('보호',plan.forecast(s,now,LIMITS,blocked='부족')['US'])
        self.assertIn('조사 중',plan.forecast(s,now,LIMITS,active='US')['US'])
        self.assertEqual(plan.next_session('US',ts('2026-12-25T03:01')),ts('2026-12-28T23:30'))
        self.assertEqual(plan.next_session('KR',ts('2026-12-31T09:00')),ts('2027-01-04T10:00'))
        self.assertEqual(plan.next_session('US',ts('2027-07-06T11:00')),ts('2027-07-06T22:30'))
        self.assertIn('한도',plan.forecast(s,at+30,dict(KR=6,US=1))['US'])

    def test_forecast_for_order_and_review(self):
        b = self.b
        b.decision(b.reserve(START,lambda *_:True),example('K00001'),START+10)
        self.assertIn('매수 체결',plan.forecast(b.s,START+30,LIMITS)['KR'])
        b.mark(observation('K00001',START+60,10000),START+60)
        result=plan.forecast(b.s,START+120,LIMITS)
        self.assertIn('11:20',result['KR'])
        self.assertIn('다른 시장',result['US'])
        job=b.reserve(START+7200,lambda *_:True)
        b.decision(job,example('K00001','매도'),START+7300)
        self.assertIn('매도 체결',plan.forecast(b.s,START+7301,LIMITS)['KR'])

    def test_recovery_preserves_holdings_counters_and_detects_ledger_damage(self):
        b=self.b
        b.decision(b.reserve(START,lambda *_:True),example('K00001'),START+10)
        b.mark(observation('K00001',START+60,10000),START+60)
        before=self.path.read_bytes()
        paper_service.validate_recovery(self.path,START+70)
        self.assertEqual(self.path.read_bytes(),before)
        with contextlib.closing(Book(self.path,START+71).db) as db:
            state=json.loads(db.execute('SELECT data FROM state').fetchone()[0])
            self.assertEqual(state['asset']['qty'],49)
            self.assertEqual(state['usage']['KR']['picks'],1)
            with db:
                db.execute('DELETE FROM events WHERE id=(SELECT max(id) FROM events)')
        with self.assertRaises(ValueError):
            paper_service.validate_recovery(self.path,START+80)
        missing=self.root/'missing.sqlite3'
        with self.assertRaises(paper.sqlite3.Error):
            paper_service.validate_recovery(missing,START+80)
        self.assertFalse(missing.exists())

    def test_stop_byte_and_parent_loss_differ(self):
        for data,expected in [(b'\x01',False),(b'',True)]:
            cancel,orphan = threading.Event(),threading.Event()
            with patch('paper_service.os.read',return_value=data):
                paper_service.observe_parent(cancel,orphan)
            self.assertTrue(cancel.is_set())
            self.assertEqual(orphan.is_set(),expected)

    def test_supervised_process_only_requests_host_after_unexpected_eof(self):
        program = """
import sys, pathlib
sys.path.insert(0,sys.argv[1])
import paper, paper_service, paper_ai
paper.ROOT=pathlib.Path(sys.argv[2])
paper_ai.login=lambda:None
paper.quotes.is_open=lambda *_:False
paper_service.reopen_app=lambda p: print("REOPEN",flush=True)
sys.argv=['paper_service.py','--run','--supervised']
paper_service.main()
"""
        for command in (b'',b'X'):
            with tempfile.TemporaryDirectory() as tmp:
                cmd=[sys.executable,'-I','-B','-u','-c',program,str(Path(__file__).resolve().parent),tmp]
                with subprocess.Popen(cmd,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE) as proc:
                    self.assertEqual(json.loads(proc.stdout.readline())['mode'],'run')
                    out,err=proc.communicate(command,timeout=5)
                    self.assertEqual(proc.returncode,0,err)
                    self.assertEqual(b'REOPEN' in out,command==b'')
                    self.assertEqual(b'"mode":"paused"' in out,command!=b'')


if __name__=='__main__':
    unittest.main()
