"""Isolated strategy editing, pinned decisions, live reload and paper accounting."""
import contextlib
from copy import deepcopy
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import paper
import paper_ai
import paper_plan
import paper_service
import paper_strategy as plans
from paper_book import Book
from paper_demo import START, example, observation

def custom(**changes):
    return dict(plans.BASE,id='s1',family='s1',name='선택 전략',rules=dict(plans.BASE['rules'],**changes))


def kr(market,now):
    return market=='KR'


class StrategyTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.book=Book(self.root/'test.sqlite3',START)
        self.addCleanup(self.book.db.close)
        for target in ('paper_ai.login','paper_research.completion','paper_quotes.fetch'):
            p=patch(target,side_effect=AssertionError('unexpected '+target))
            p.start()
            self.addCleanup(p.stop)

    def send(self,action,key='base',**args):
        revision=plans.load(self.root)['revision']
        return plans.command(self.root,dict(action=action,id=key,revision=revision,**args))['library']

    def test_save_explicit_apply_restore_archive_and_conflict(self):
        self.assertEqual(plans.selected(plans.load(self.root)),plans.BASE)
        self.assertFalse((self.root/plans.FILE).exists())
        first=self.send('copy',name='현금흐름',rules=custom(band=2)['rules'])
        self.assertEqual(first['selected'],'base')
        self.send('apply','s1')
        second=self.send('save','s1',rules=custom(band=3)['rules'])
        self.assertEqual(second['selected'],'s1')
        self.assertEqual(second['items'][-1]['version'],'1.1')
        self.assertEqual(plans.selected(second)['rules']['band'],2)
        self.assertEqual(self.send('apply','s2')['selected'],'s2')
        for action,key in [('archive','base'),('archive','s1'),('save','base')]:
            with self.assertRaises(plans.Invalid):
                self.send(action,key,rules=custom()['rules'])
        self.send('apply','s1')
        self.send('apply')
        self.send('archive','s2')
        with self.assertRaises(plans.Invalid):
            self.send('apply','s1')
        with self.assertRaises(plans.Invalid):
            plans.command(self.root,dict(action='restore',id='s1',revision=1))
        self.assertEqual(self.send('restore','s1')['items'],second['items'])
        self.assertEqual((self.root/plans.FILE).stat().st_mode&0o777,0o600)

    def test_invalid_inputs_never_replace_good_config(self):
        self.send('copy',name='원본',rules=custom()['rules'])
        path=self.root/plans.FILE
        previous=path.read_bytes()
        for changes in [dict(markets=[]),dict(scopes=['other']),dict(bases=[]),dict(hold=-1),
                        dict(band=6),dict(stopMin=9,stopMax=6),dict(targetMax=26),dict(guide=' '),
                        dict(allocation=True),dict(wait=0),dict(reinvest=101),dict(guide='x'*1501),
                        dict(review=2.5),dict(guide='hi\x00'),dict(unknown='x')]:
            with self.subTest(changes=changes),self.assertRaises(plans.Invalid):
                self.send('copy',name='다른 전략',rules=custom(**changes)['rules'])
        self.assertEqual(previous,path.read_bytes())
        with patch('paper_strategy.os.replace',side_effect=OSError),self.assertRaises(OSError):
            self.send('apply','s1')
        self.assertEqual(previous,path.read_bytes())
        path.write_text('{"bad":1}')
        self.assertIsNone(plans.load(self.root))
        self.book.choice=plans.selected(plans.load(self.root))
        self.assertIsNone(self.book.reserve(START,lambda *_: self.fail('unexpected reservation')))

    def test_prompt_preserves_base_and_quotes_preferences(self):
        b=self.book
        job=b.reserve(START,kr)
        original=paper_ai.question(job)
        self.assertIn('±5% 이내',original)
        self.assertNotIn(plans.BASE['rules']['guide'],original)
        r=custom(guide='현금흐름 우선\n"우량주"',stopMin=2,stopMax=4,targetMax=11,band=2,bases=['실적 개선'])
        question=paper_ai.question(dict(job,strategy=r))
        for part in ['2~4%','1~11%','±2%',json.dumps(r['rules']['guide'],ensure_ascii=False),'확정된 사건 날짜']:
            self.assertIn(part,question)
        self.assertEqual(paper_ai.question(job),original)

    def test_eligibility_and_scope_cycle_do_not_reset_daily_limits(self):
        b=self.book
        b.choice=custom(markets=['KR'],scopes=['small','medium'],pick=2)
        self.assertIn('제외',paper_plan.forecast(b.s,START,{'KR':6,'US':6},choice=b.choice)['US'])
        self.assertEqual(b.reserve(START,kr)['scope'],'small')
        self.assertIsNone(b.reserve(START+119,kr))
        self.assertEqual(b.reserve(START+120,kr)['scope'],'medium')
        self.assertEqual(b.reserve(START+240,kr)['scope'],'small')
        b.choice=plans.BASE
        self.assertIsNone(b.reserve(START+6000,kr))
        self.assertEqual(b.s['usage']['KR']['picks'],3)

    def test_pinned_inflight_wait_holding_and_exit_after_restart(self):
        b=self.book
        plan=custom(wait=3,allocation=50,review=10,hold=15,guide='가상의 지침')
        b.choice=plan
        job=b.reserve(START,kr)
        b.choice=plans.BASE
        self.assertEqual(job['cash'],250000)
        b.decision(job,example('K00001'),START+10)
        self.assertEqual(b.s['asset']['until'],START+190)
        b.db.close()
        b=Book(self.root/'test.sqlite3',START+15)
        self.addCleanup(b.db.close)
        b.mark(observation('K00001',START+60,10000),START+60)
        self.assertEqual(b.s['asset']['qty'],24)
        self.assertNotIn('가상의 지침',json.dumps(b.snapshot(),ensure_ascii=False))
        self.assertIsNone(b.reserve(START+959,kr))
        review=b.reserve(START+960,kr)
        self.assertIn('가상의 지침',paper_ai.question(review))
        b.decision(review,example('K00001','매도'),START+970)
        b.mark(observation('K00001',START+980,10300),START+980)
        self.assertIsNone(b.s['asset'])
        self.assertTrue(all(e['strategyId']=='s1' for e in b.events()[1:]))
        self.assertEqual(b.reserve(START+6400,kr)['strategy'],plans.BASE)
        stats=b.snapshot()['stats']['strategies']
        self.assertEqual((stats['s1']['research'],stats['s1']['closed'],stats['s1']['wins']),(2,1,1))
        self.assertGreater(stats['s1']['mean'],0)
        self.assertEqual(stats['s1']['net'],b.s['realized'])
        self.assertEqual(stats['base']['research'],1)

    def test_wait_expiry_market_exit_and_pinned_strategy_on_failed_load(self):
        b=self.book
        b.choice=custom(wait=2,pick=1)
        b.decision(b.reserve(START,kr),example('K00001'),START+5)
        b.choice=None
        b.tick(START+125)
        self.assertEqual(b.events()[-1]['strategyId'],'s1')
        b.choice=custom(wait=2,pick=1)
        b.decision(b.reserve(START+126,kr),example('K00001'),START+130)
        b.choice=None
        b.mark(observation('K00001',START+160,10000),START+160)
        b.mark(observation('K00001',START+200,10700),START+200)
        self.assertEqual(b.events()[-1]['kind'],'매도')
        self.assertEqual(b.events()[-1]['strategyId'],'s1')

    def test_enforced_even_if_model_ignores_guidance(self):
        for r in (custom(stopMax=2),custom(stopMin=4),custom(targetMax=3),custom(targetMin=5),
                  custom(band=0),custom(bases=['가치 회복'])):
            with self.subTest(r=r['rules']):
                b=Book(':memory:',START)
                self.addCleanup(b.db.close)
                b.choice=r
                b.decision(b.reserve(START,kr),example('K00001'),START+5)
                self.assertIsNone(b.s['asset'])
                self.assertEqual(b.events()[-1]['strategyId'],'s1')

    def test_reinvestment_never_invents_money(self):
        for cash,rate,ratio,expected in [(490000,0,100,490000),(520000,0,100,500000),
                                        (520000,50,50,255000),(520003,50,100,510001),(520003,100,100,520003)]:
            state=dict(cash=cash,realized=cash-500000)
            self.assertEqual(plans.budget(state,custom(allocation=ratio,reinvest=rate)),expected)

    def test_service_loads_selected_and_worker_uses_it(self):
        self.send('copy',name='신규',rules=custom(allocation=35,scopes=['medium'])['rules'])
        self.send('apply','s1')
        with patch.object(paper,'ROOT',self.root),patch('paper_service.send') as emit, \
             patch('paper_service.time.time',return_value=START):
            board=paper_service.DesktopBoard()
            board.publish(self.book,'paused','test')
            payload=emit.call_args.args[0]
            self.assertEqual(payload['strategy']['id'],'s1')
            self.assertEqual(payload['budget'],175000)
            self.assertIsNone(payload['lockedStrategy'])
        with patch('paper.time.time',return_value=START),patch('paper.quotes.is_open',side_effect=kr), \
             patch('paper_plan.Guard.check',return_value=True),patch('paper_ai.decide',return_value=example('K00001')) as ai, \
             contextlib.redirect_stdout(io.StringIO()):
            paper.run(self.book,once=True,settings=self.root)
        job=ai.call_args.args[0]
        self.assertEqual((job['scope'],job['cash'],job['strategy']['name']),('medium',175000,'신규'))
