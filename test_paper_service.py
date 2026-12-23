"""Menu app regression tests. All workers use a separate, temporary paper ledger."""
import contextlib
import io
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

import paper
import paper_ai
from paper_book import Book, SEED
from paper_demo import START, example, observation
import paper_service as service
import paper_research as research


class DesktopTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        root = patch.object(paper, 'ROOT', self.home/'Paper')
        root.start()
        self.addCleanup(root.stop)
        self.path = paper.ROOT/'portfolio.sqlite3'
        for name in ('paper_quotes.fetch', 'paper_research.completion', 'paper_research.signed_in'):
            block = patch(name, side_effect=AssertionError(name))
            block.start()
            self.addCleanup(block.stop)

    def snapshot(self):
        with contextlib.redirect_stdout(io.StringIO()) as data:
            service.snapshot()
        return json.loads(data.getvalue())

    def test_first_launch_does_not_start_clock_or_create_ledger(self):
        s = self.snapshot()
        self.assertTrue(s['unstarted'])
        self.assertEqual((s['mode'], s['equity'], s['events']), ('paused', SEED, []))
        self.assertFalse(paper.ROOT.exists())

    def test_snapshot_does_not_rewrite_totals_or_yesterdays_usage(self):
        paper.ROOT.mkdir()
        book = Book(self.path, START)
        book.reserve(START, lambda *_: True)
        book.db.close()
        before = self.path.read_bytes()
        with patch('time.time', return_value=START+86400):
            self.assertEqual(self.snapshot()['usage']['KR']['picks'], 0)
        with patch('time.time', return_value=START+60*86400):
            self.assertEqual(self.snapshot()['mode'], 'ended')
        self.assertEqual(self.path.read_bytes(), before)

    def test_same_lock_as_terminal(self):
        with paper.exclusive(), self.assertRaises(research.ResearchError):
            service.run(threading.Event())
        self.assertFalse(self.path.exists())

    def test_pause_while_market_query_in_flight(self):
        cancel = threading.Event()

        def opened(*_):
            cancel.set()
            return True

        book = Book(':memory:', START)
        self.addCleanup(book.db.close)
        with patch('time.time', return_value=START), patch('paper.quotes.is_open', side_effect=opened):
            paper.run(book, cancel=cancel, desktop=True)
        self.assertEqual(book.s['usage']['KR']['picks'], 0)
        self.assertEqual(len(book.events()), 1)

    def test_pause_while_quote_in_flight(self):
        book = Book(':memory:', START)
        self.addCleanup(book.db.close)
        book.decision(book.reserve(START, lambda *_: True), example('K00001'), START+10)
        cancel = threading.Event()

        def read(_):
            cancel.set()
            return observation('K00001', START+30, 10000)

        with patch('time.time', return_value=START+30), patch('paper.quotes.read', side_effect=read):
            paper.run(book, cancel=cancel, desktop=True)
        self.assertEqual((book.s['asset']['qty'], book.s['cash']), (0, SEED))

    def test_pause_during_login_never_starts_completion(self):
        cancel = threading.Event()

        def login():
            cancel.set()
            return 'unused', {}

        with patch.object(paper_ai, 'login', side_effect=login), self.assertRaises(research.ResearchError):
            paper_ai.decide({}, cancel)

    def test_isolated_worker_stops_on_parent_eof_and_releases_lock(self):
        # A test double holds a research task until cancelled. No CLI, credentials or network.
        worker = """
import sys, pathlib
sys.path.insert(0, sys.argv[1])
import paper_service as service, paper, paper_ai, paper_insights, time
paper.ROOT = pathlib.Path(sys.argv[2])
paper_ai.login = lambda: None
paper_insights.account = lambda *_: [dict(remaining=75,minutes=10080,reset=int(time.time())+3600)]
paper.quotes.is_open = lambda *_: True
def research(job, cancel, usage, *, login_info=None):
    if not cancel.wait(8):
        raise AssertionError('missing cancellation')
    return {}
paper_ai.decide = research
sys.argv = ['paper_service.py','--run']
service.main()
"""
        cmd = [sys.executable, '-I', '-B', '-u', '-c', worker,
               str(Path(__file__).resolve().parent), str(paper.ROOT)]
        with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=dict(os.environ, HOME=str(self.home)),
                              bufsize=0) as child:
            try:
                for _ in range(2):
                    self.assertTrue(select.select([child.stdout], [], [], 5)[0])
                    row = json.loads(child.stdout.readline())
                    self.assertEqual(row['mode'], 'run')
                self.assertIn('GPT KR 조사 중', row['status'])
                child.stdin.close()
                child.stdin = None
                out, errors = child.communicate(timeout=5)
                self.assertEqual(child.returncode, 0, errors)
                stopped = json.loads(out)
                self.assertEqual((stopped['mode'], stopped['cash']), ('paused', SEED))
                self.assertEqual(stopped['usage']['KR']['picks'], 1)
                self.assertIsNone(stopped['asset'])
                self.assertEqual(stopped['events'][-1]['kind'], '조사')
            finally:
                if child.poll() is None:
                    child.kill()
        with paper.exclusive():
            self.assertEqual(self.snapshot()['events'], stopped['events'])


if __name__ == '__main__':
    unittest.main()
