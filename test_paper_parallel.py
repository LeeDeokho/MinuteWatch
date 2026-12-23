"""Offline comparisons. All persistence, model invocations and quotes are local fixtures."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import paper
import paper_ai as ai
from paper_book import Book, SEED
from paper_demo import START, example, observation
from paper_parallel import Pool
import paper_service as service
import paper_strategy as plans

LIMITS={'KR':6,'US':6}
TOKENS=dict(input_tokens=123,cached_input_tokens=100,output_tokens=15)


def opened(m,now):
    return m=='KR'


def shared(doc,actions):
    return dict(facts={k:doc[k] for k in ai.FACTS['required']},
                **{'p'+str(i):{k:d[k] for k in ai.ACTION['required']} for i,d in enumerate(actions)})


class ParallelTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.path=self.root/'portfolio.sqlite3'
        self.main=Book(self.path,START)
        self.addCleanup(self.main.db.close)
        self.change('starters')
        self.main.tick(START)
        for source in ('paper_research.completion','paper_ai.login','paper_quotes.fetch'):
            block=patch(source,side_effect=AssertionError('unexpected real call'))
            block.start()
            self.addCleanup(block.stop)

    def change(self,action,key='base',**fields):
        rev=plans.load(self.root)['revision']
        return plans.command(self.root,dict(action=action,id=key,revision=rev,**fields))

    def pool(self,at=START):
        p=Pool(self.main,self.root)
        p.sync(at)
        return p

    def test_one_real_dispatch_four_separate_decisions(self):
        sample=example('K00001')
        result=shared(sample,[sample,dict(sample,target='10900'),dict(sample,action='관망',reason='위험'),
                              dict(sample,target='11000')])
        def respond(exe,env,schema,prompt,**kwargs):
            self.assertEqual(list(schema['properties']),['g0'])
            self.assertIn(ai.question(dict(market='KR',held=None,time=START,scope='large',strategy=plans.BASE,
                                          cash=SEED,end=self.main.s['end'],excluded=[])),prompt)
            self.assertIn('안정적',prompt)
            self.assertIn('할인 폭',prompt)
            kwargs['usage'].update(TOKENS)
            return dict(g0=result)
        with patch('paper.time.time',return_value=START),patch('paper.quotes.is_open',side_effect=opened), \
             patch('paper_plan.Guard.check',return_value=True) as protect,patch('paper_ai.login',return_value=('x',{})), \
             patch('paper_research.completion',side_effect=respond) as request,contextlib.redirect_stdout(io.StringIO()):
            paper.run(self.main,once=True,settings=self.root)
        self.assertEqual((protect.call_count,request.call_count),(1,1))
        with self.pool(START+10) as p:
            self.assertEqual(len(p.books),4)
            self.assertEqual([b.events()[-1]['kind'] for b in p.books.values()],['매수 대기','매수 대기','관망','보류'])
            snap=p.snapshot(START+20,write=True)
            self.assertEqual(snap['usage']['KR']['picks'],1)
            self.assertEqual(snap['stats']['today']['total'],1)
            self.assertEqual(snap['stats']['attempts'][0]['participants'],4)
            self.assertEqual(snap['stats']['all']['input_tokens'],123)
            self.assertTrue((self.root/'Parallel/s1/Reports/2026-12-22.md').is_file())
            self.assertNotIn(plans.STARTERS[0][1]['guide'],json.dumps(snap,ensure_ascii=False))
            self.assertEqual(len({b.s['end'] for b in p.books.values()}),1)
            cache={}
            with patch('paper.time.time',return_value=START+60),patch('paper.quotes.read',return_value=observation('K00001',START+60,10000)) as quote:
                for b in p.books.values():
                    paper.refresh(b,cache=cache)
            self.assertEqual(quote.call_count,1)
            self.assertEqual(p.main.s['asset']['qty'],49)
            self.assertEqual(p.books['s1'].s['asset']['qty'],29)
            for b in list(p.books.values())[:2]:
                b.mark(observation('K00001',START+125,10600),START+125)
            self.assertGreater(p.main.s['cash'],SEED)
            self.assertIsNone(p.main.s['asset'])
            self.assertEqual(p.books['s1'].s['asset']['qty'],29)
            self.assertEqual(p.books['s2'].s['cash'],SEED)
            self.assertEqual(p.books['s3'].s['cash'],SEED)
        with self.pool(START+150) as p:
            self.assertEqual(p.books['s1'].s['asset']['qty'],29)
            p.books['s1'].mark(observation('K00001',START+180,9500),START+180)
            self.assertLess(p.books['s1'].s['realized'],0)
            self.assertGreater(self.main.s['realized'],0)
            self.assertEqual(p.snapshot(START+181)['stats']['all']['converted'],1)

    def test_daily_budget_applies_even_after_retire_and_restart(self):
        with self.pool() as p:
            jobs=p.reserve(START,opened,LIMITS)
            p.accept(jobs,[None]*4,START+10,{},'테스트 실패')
            for key in ('s1','s2','s3'):
                self.change('retire',key)
            p.sync(START+100)
            self.assertFalse(p.reserve(START+5401,opened,{'KR':1,'US':0}))
            self.assertEqual(p.snapshot(START+5401)['stats']['all']['failed'],1)
        self.change('join','s3')
        with self.pool(START+6000) as p:
            self.assertFalse(p.reserve(START+6000,opened,{'KR':1,'US':0}))
            later=p.reserve(START+6000,opened,LIMITS)
            self.assertEqual(len(later),2)
            self.assertEqual(p.snapshot(START+6000,running=True)['stats']['today']['active'],1)
        with self.pool(START+7000) as p:
            self.assertEqual(p.snapshot(START+7000)['stats']['today']['stopped'],1)

    def test_previous_three_researches_block_new_books_until_rollover(self):
        for i in range(3):
            t=START+5400*i
            self.main.decision(self.main.reserve(t,opened),example('K00001','관망'),t+10)
        with self.pool(START+17000) as p:
            self.assertFalse(p.reserve(START+17000,opened,LIMITS))
            self.assertEqual(p.snapshot(START+17000)['stats']['today']['total'],3)
            self.assertEqual(len(p.reserve(START+86400,opened,LIMITS)),4)
            self.assertEqual(p.snapshot(START+86400)['stats']['today']['total'],1)

    def test_retire_drains_position_and_restores_same_balance(self):
        with self.pool() as p:
            jobs=p.reserve(START,opened,LIMITS)
            doc=example('K00001')
            self.change('retire','s1')
            p.sync(START+5)
            p.accept(jobs,[doc]*4,START+10,TOKENS)
            member=p.books['s1']
            self.assertTrue(p.active('s1'))
            member.mark(observation('K00001',START+100,10000),START+100)
            member.mark(observation('K00001',START+200,10800),START+200)
            self.assertFalse(p.active('s1'))
            cash=member.s['cash']
            self.assertGreater(cash,SEED)
        self.change('join','s1')
        with self.pool(START+300) as p:
            self.assertTrue(p.active('s1'))
            self.assertEqual(p.books['s1'].s['cash'],cash)
            self.assertEqual(p.books['s1'].s['closed'],1)

    def test_missing_side_db_is_not_reseeded(self):
        with self.pool() as p:
            self.assertEqual(p.snapshot(START)['activeBooks'],4)
        path=self.root/'Parallel/s1/portfolio.sqlite3'
        path.rename(path.with_suffix('.backup'))
        with self.pool(START+10) as p:
            self.assertIn('s1',p.errors)
            self.assertFalse(path.exists())
            self.assertEqual(p.reserve(START+60,opened,LIMITS),[])
            self.assertEqual(p.main.s['cash'],500000)

    def test_late_join_waits_and_does_not_take_the_primary_slot(self):
        self.main.decision(self.main.reserve(START,opened),example('K00001','관망'),START+15)
        with self.pool(START+500) as p:
            self.assertEqual(p.reserve(START+500,opened,LIMITS),[])
            jobs=p.reserve(START+5400,opened,LIMITS)
            self.assertEqual(len(jobs),4)
            self.assertEqual(jobs[0][1]['scope'],'medium')
            self.assertEqual(ai.groups([j for _,j in jobs]),[[0],[1,2,3]])

    def test_missing_folder_does_not_reset_capital(self):
        with self.pool() as p:
            self.assertEqual(len(p.books),4)
        folder=self.root/'Parallel'
        folder.rename(self.root/'disconnected')
        with self.pool(START+100) as p:
            self.assertEqual(len(p.books),1)
            self.assertEqual(len(p.errors),3)
            self.assertFalse(folder.exists())

    def test_distinct_holding_decisions_and_end_of_period(self):
        with self.pool() as p:
            jobs=p.reserve(START,opened,LIMITS)
            doc=example('K00001')
            p.accept(jobs,[doc]*4,START+10,TOKENS)
            for b in list(p.books.values())[:2]:
                b.mark(observation('K00001',START+30,10000),START+30)
            review=p.reserve(START+7200,opened,LIMITS)
            self.assertEqual([k for k,_ in review],['main','s1'])
            self.assertEqual(ai.groups([job for _,job in review]),[[0,1]])
            p.accept(review,[example('K00001','매도'),example('K00001','보유')],START+7250,TOKENS)
            self.main.mark(observation('K00001',START+7300,10200),START+7300)
            self.assertIsNone(self.main.s['asset'])
            self.assertIsNone(p.books['s1'].s['asset'].get('exit_at'))
            end=START+60*86400
            self.assertTrue(self.main.finished(end))
            self.assertFalse(p.finished(end))
            p.books['s1'].mark(observation('K00001',end,10000),end)
            self.assertTrue(p.finished(end))

    def test_invalid_decision_does_not_override_shared_facts(self):
        with self.pool() as p:
            batch=p.reserve(START,opened,LIMITS)
            jobs=[j for _,j in batch]
            doc=example('K00001')
            answer=shared(doc,[doc]*4)
            answer['p1']['symbol']='K00002'
            del answer['p2']
            with patch('paper_research.completion',return_value={'g0':answer}):
                rows=ai.decide_many(jobs,threading.Event(),{},login_info=('x',{}))
            self.assertIsNone(rows[1])
            self.assertIsNone(rows[2])
            self.assertEqual(rows[0]['symbol'],rows[3]['symbol'])
            p.accept(batch,rows,START+10,TOKENS)
            self.assertEqual(self.main.s['asset']['symbol'],'K00001')
            self.assertIsNone(p.books['s1'].s['asset'])

    def test_grouping_never_shares_wrong_scope_or_holding(self):
        job=self.main.reserve(START,opened)
        a=dict(job,scope='holding',held={'symbol':'K00001','venue':'KOSPI'})
        b=dict(job,scope='holding',held={'symbol':'K00002','venue':'KOSPI'})
        jobs=[job,dict(job,scope='medium'),a,b,a,job]
        self.assertEqual(ai.groups(jobs),[[0,5],[1],[2,4],[3]])
        shape,prompt=ai.shared_question(jobs)
        self.assertEqual(len(shape['properties']),4)
        self.assertIn('K00002',prompt)

    def test_version_is_fixed_and_main_choice_is_preserved(self):
        before=plans.load(self.root)
        self.assertEqual(plans.selected(before),plans.BASE)
        for op in ('apply','archive','join'):
            with self.assertRaises(plans.Invalid): self.change(op,'s1')
        with self.assertRaises(plans.Invalid): self.change('join','base')
        self.change('save','s1',rules=dict(plans.BASE['rules'],allocation=30))
        self.change('join','s4')
        with self.pool() as p:
            b=p.books
            self.assertEqual(b['s4'].choice['rules']['allocation'],30)
            self.assertEqual(b['s1'].choice['rules']['allocation'],60)
            self.assertEqual(b['main'].choice,plans.BASE)

    def test_snapshot_paused_does_not_write_or_start_side_clock(self):
        with patch.object(paper,'ROOT',self.root),patch('time.time',return_value=START):
            with patch('paper_service.send') as sender:
                service.snapshot()
                self.assertFalse((self.root/'Parallel').exists())
                self.assertEqual(sender.call_args.args[0]['mode'],'paused')
            with self.pool() as pool:
                pool.reserve(START,opened,LIMITS)
            db=self.root/'Parallel/s2/portfolio.sqlite3'
            before=db.read_bytes()
            with patch('paper_service.send') as sender:
                service.snapshot()
                view=sender.call_args.args[0]
                self.assertEqual(view['usage']['KR']['picks'],1)
                self.assertEqual(view['activeBooks'],4)
                self.assertEqual(view['comparisons'][0]['nextResearch']['KR'],'일시정지')
            self.assertEqual(db.read_bytes(),before)
