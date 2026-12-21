"""Full execution amounts are broker fixtures. No credentials, model or external network."""
import datetime as dt
from dataclasses import replace
from decimal import Decimal as D
import json
from pathlib import Path
import queue
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import auto
import capital
import engine
import journal
import market
import pair
import research
import rules
import test_rules
from test_research import fixture


class ReinvestmentTests(unittest.TestCase):
    def setUp(self):
        case=test_rules.RuleTests('test_single_slot_and_never_repeat')
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.c=case

    def reset(self,**kw):
        self.c.plan=replace(self.c.plan,**kw)
        self.c.create()

    def test_gain_above_initial_cap_and_no_deposit_credit(self):
        self.reset(per_order=500000)
        c=self.c
        c.reader.overrides['buying-power']=dict(currency='KRW',cashBuyingPower='8000000')
        r=c.run1
        r.evaluate(c.item)
        self.assertEqual(r.used,495495)
        r.reconcile()
        self.assertEqual(r.balance,524600)
        self.assertEqual(r.pnl,24600)
        self.assertEqual(r.limit,524600)
        r.reconcile()
        self.assertEqual(r.closed,1)
        c.feed.symbol='001235'
        c.reader.overrides['stocks']=[dict(c.reader.get('stocks')[0],symbol=c.feed.symbol)]
        r.evaluate(c.feed.quote_report())
        self.assertEqual(r.active[0].qty,52)
        self.assertGreater(r.used,500000)
        self.assertLessEqual(r.used,r.balance)
        self.assertEqual(r.turnover,495495+515315)
        with self.assertRaises(pair.Stop):
            r.active[0].payload('manual')
        self.assertEqual(len(c.orders),2)

    def test_loss_and_actual_cash_still_bind(self):
        self.reset(per_order=500000,exit_bp=-500)
        c=self.c
        r=c.run1
        r.evaluate(c.item)
        t=r.active[0]
        r.reconcile()
        self.assertEqual(r.balance,500000+(t.sell-t.buy)*t.qty-400)
        self.assertLess(r.limit,500000)
        c.feed.symbol='001235'
        c.reader.overrides['stocks']=[dict(c.reader.get('stocks')[0],symbol=c.feed.symbol)]
        c.reader.overrides['buying-power']=dict(currency='KRW',cashBuyingPower='20000')
        r.evaluate(c.feed.quote_report())
        self.assertEqual(r.active[0].qty,2)

    def test_foreign_pnl_not_gross_proceeds(self):
        c=self.c
        c.create('US')
        r=c.run1
        r.evaluate(c.item)
        t=r.active[0]
        r.reconcile()
        self.assertEqual(r.pnl,((t.sell-t.buy)*t.qty-D('0.02'))*1350//1)
        self.assertEqual(r.balance,500000+r.pnl)
        self.assertEqual(r.used,0)

    def test_missing_fees_delay_reuse(self):
        c=self.c
        r=c.run1
        r.evaluate(c.item)
        def missing(*args):
            row=c.detail(*args)
            if args[0]=='orders':
                row['execution']['tax']=None
            return row
        c.reader.detail.side_effect=missing
        r.reconcile()
        self.assertEqual(r.phase,'costs')
        self.assertEqual(r.pnl,0)
        self.assertTrue(r.active)
        c.reader.detail.side_effect=c.detail
        r.reconcile()
        self.assertEqual(r.balance,509600)

    def expired(self):
        c=self.c
        r=c.run1
        r.evaluate(c.item)
        doc=c.detail('conditional-orders',r.active[1],5)
        doc['status']='EXPIRED'
        doc['first'].update(status='EXPIRED',triggeredOrderId=None)
        doc['second'].update(status='CANCELED',triggeredOrderId=None)
        c.reader.detail=Mock(return_value=doc)
        return r

    def test_no_fill_expiry_returns_reservation(self):
        r=self.expired()
        r.reconcile()
        self.assertEqual((r.used,r.balance,r.closed,r.expiries),(0,500000,0,1))
        self.assertIsNone(r.active)
        self.assertFalse(r.full)

    def test_expiry_does_not_release_held_funds(self):
        r=self.expired()
        self.c.reader.overrides['holdings']=dict(items=[{'quantity':'1'}])
        with self.assertRaises(pair.Stop):
            r.reconcile()
        self.assertGreater(r.used,0)
        self.assertTrue(r.active)

    def test_exposed_expiry_and_partial(self):
        c=self.c
        r=c.run1
        r.evaluate(c.item)
        def sold(*args):
            row=c.detail(*args)
            if args[0]=='conditional-orders':
                row['status']='EXPIRED'
                row['second'].update(status='EXPIRED',triggeredOrderId=None)
            return row
        c.reader.detail.side_effect=sold
        with self.assertRaises(pair.Stop):
            r.reconcile()
        self.assertEqual(r.phase,'exposed')
        self.assertEqual(r.balance,500000)
        self.assertTrue(r.active)

    def test_rebuild_rechecks_fills_and_rejects_tampering(self):
        c=self.c
        r=c.run1
        r.evaluate(c.item)
        active=r.active
        r.reconcile()
        rows=journal.read(c.log.path)
        with patch.object(c,'run1',Mock(active=active)):
            restored=engine.Run(c.grant,c.root,c.feed,Mock(),lambda:c.feed.now,restoring=True)
            restored.reader=c.reader
            journal.replay(restored,rows)
            self.assertEqual(restored.balance,509600)
            self.assertEqual(restored.seen,r.seen)
            rows[-1]['pnl_krw']+=500000
            fresh=engine.Run(c.grant,c.root,c.feed,Mock(),lambda:c.feed.now,restoring=True)
            fresh.reader=c.reader
            with self.assertRaises(pair.Stop):
                journal.replay(fresh,rows)

    def test_resume_open_does_not_submit(self):
        c=self.c
        c.run1.evaluate(c.item)
        rows=journal.read(c.log.path)
        after=engine.Run(c.grant,c.root,c.feed,Mock(),lambda:c.feed.now,restoring=True)
        after.reader=c.reader
        journal.replay(after,rows)
        self.assertEqual(after.used,c.run1.used)
        self.assertEqual(after.active,c.run1.active)
        self.assertEqual(len(c.orders),1)
        with self.assertRaises(pair.Stop):
            journal.replay(engine.Run(c.grant,c.root,c.feed,Mock(),restoring=True),rows[:-1])

    def test_account_binding_and_original_period(self):
        c=self.c
        marker=journal.account_marker('00000000001')
        fresh=engine.Log(c.root)
        engine.Run(c.grant,c.root,c.feed,fresh,lambda:c.feed.now,marker=marker)
        rows=journal.read(fresh.path)
        self.assertNotIn('00000000001',fresh.path.read_text())
        plan,first=journal.plan_for(rows,'00000000001')
        self.assertEqual(plan.end(first),c.grant.end)
        with self.assertRaises(pair.Stop):
            journal.plan_for(rows,'00000000002')

    def test_replay_validates_adaptive_ticket_and_rejects_changed_terms(self):
        self.reset(exit_bp=-200,take_bp=400,adaptive=True)
        c=self.c
        quote=c.feed.get
        def candle(kind,**params):
            data=quote(kind,**params)
            if kind=='candles':
                data['candles'][0].update(lowPrice='9750',highPrice='10250')
            return data
        c.feed.get=candle
        c.run1.evaluate(dict(c.item,basis='실적 개선'))
        def replay(change):
            run=engine.Run(c.grant,c.root,c.feed,Mock(),lambda:c.feed.now,restoring=True)
            rows=journal.read(c.log.path)
            next(row for row in rows if row['event']=='prepared').update(change)
            journal.replay(run,rows)
            return run
        self.assertEqual(replay({}).target,c.run1.target)
        for change in (dict(take=5000),dict(target='100000'),dict(basis='가치 회복'),
                       dict(day='2026-12-23'),dict(high='13000'),dict(fee='0'),dict(fx='0.1')):
            with self.subTest(change=change),self.assertRaises(pair.Stop):
                replay(change)
        self.assertEqual(len(c.orders),1)

    def test_replay_verifies_completed_costs_even_when_total_is_unchanged(self):
        c=self.c
        c.run1.evaluate(c.item)
        original=c.run1.active
        c.run1.reconcile()
        rows=journal.read(c.log.path)
        rows[-1].update(commission='0',tax='400')
        with patch.object(c,'run1',Mock(active=original)),self.assertRaises(pair.Stop):
            run=engine.Run(c.grant,c.root,c.feed,Mock(),lambda:c.feed.now,restoring=True)
            run.reader=c.reader
            journal.replay(run,rows)

    def test_closing_through_real_request_builders(self):
        r=self.scheduled()
        c=self.c
        r.reader=engine.Connection(c.feed)
        t,key=r.active
        sequence=[]
        def wire(verb,path,headers,body=None):
            self.assertEqual(headers['X-Tossinvest-Account'],'5')
            self.assertTrue(path.startswith('/api/v1/'))
            sequence.append((verb,path))
            if verb=='DELETE':
                self.assertEqual(path,'/api/v1/conditional-orders/'+key)
                c.reader.overrides.pop('conditional-orders')
                return
            if verb=='POST':
                self.assertEqual(path,'/api/v1/orders')
                request=json.loads(body)
                self.assertEqual(request,dict(side='SELL',orderType='LIMIT',timeInForce='DAY',
                                 clientOrderId=request['clientOrderId'],symbol=t.symbol,price='10000',quantity=str(t.qty)))
                return dict(result=dict(orderId='SELL_END',clientOrderId=request['clientOrderId']))
            self.assertEqual(verb,'GET')
            endpoint=path.split('?')[0].split('/')[3:]
            if len(endpoint)==2:
                return dict(result=c.reader.detail(*endpoint,5))
            return dict(result=c.reader.get(endpoint[0],5))
        with patch.object(pair.Broker,'_send',side_effect=wire):
            r.reconcile()
            c.reader.overrides.clear()
            r.reconcile()
        self.assertEqual([m for m,_ in sequence if m!='GET'],['DELETE','POST'])
        query=('GET','/api/v1/sellable-quantity?symbol='+t.symbol)
        self.assertLess(sequence.index(('DELETE','/api/v1/conditional-orders/'+key)),sequence.index(query))
        self.assertLess(sequence.index(query),sequence.index(('POST','/api/v1/orders')))
        self.assertEqual(r.pnl,1600)
        self.assertEqual(r.closed,1)

    def test_size_scope_requires_matching_shares(self):
        c=self.c
        c.reader.overrides['stocks']=[dict(c.reader.get('stocks')[0],sharesOutstanding='35000000')]
        with self.assertRaises(rules.Skip):
            c.run1.evaluate(dict(c.item,scope='large'))
        self.assertFalse(c.orders)
        c.run1.evaluate(dict(c.item,scope='small'))
        self.assertEqual(len(c.orders),1)

    def test_replay_us_net_proceeds_and_revalidate_quantities(self):
        c=self.c
        c.create('US')
        c.run1.evaluate(c.item)
        active=c.run1.active
        c.run1.reconcile()
        rows=journal.read(c.log.path)
        with patch.object(c,'run1',Mock(active=active)):
            def restore():
                run=engine.Run(c.grant,c.root,c.feed,Mock(),lambda:c.feed.now,restoring=True)
                run.reader=c.reader
                journal.replay(run,rows)
                return run
            run=restore()
            self.assertEqual(run.balance,D(rows[-1]['balance']))
            self.assertEqual(run.closed,1)
            rows[-1]['qty']+=1
            with self.assertRaises(pair.Stop):
                restore()

    def test_report(self):
        self.reset(exit_bp=-500)
        c=self.c
        c.run1.evaluate(c.item)
        c.run1.reconcile()
        path,stats=journal.export(c.log.path)
        self.assertEqual(stats['pnl'],c.run1.pnl)
        self.assertEqual(stats['taxes']['KRW'],200)
        self.assertEqual(stats['fees']['KRW'],200)
        self.assertGreater(stats['drawdown'],0)
        self.assertNotIn('receipt1',path.read_text())
        self.assertIn('실현 순손익',path.read_text())

    def test_protection_modify_and_oco_exit(self):
        self.reset(exit_bp=-300,take_bp=600)
        c=self.c
        r=c.run1
        r.evaluate(c.item)
        t,identifier=r.active
        initial=c.detail('conditional-orders',identifier,5)
        initial.update(status='WATCHING')
        initial['second'].update(status='WATCHING',triggeredOrderId=None)
        c.reader.overrides['holdings']=dict(items=[dict(symbol=t.symbol,marketCountry='KR',currency='KRW',quantity=str(t.qty))])
        c.reader.overrides['conditional-orders']=dict(conditionalOrders=[initial],hasNext=False)
        c.reader.overrides['sellable-quantity']=dict(sellableQuantity=str(t.qty))
        def details(kind,ref,seq):
            if kind=='conditional-orders' and ref==identifier:
                return initial
            row=c.detail(kind,ref,seq)
            if kind=='conditional-orders':
                row['type']='OCO'
                row['first'].update(orderSide='SELL',triggerPrice=str(r.target),orderPrice=str(r.target),
                                    triggeredOrderId='SELL_TOP')
                row['second'].update(status='CANCELED',triggeredOrderId=None)
            elif ref=='SELL_TOP':
                row['price']=str(r.target)
                row['execution']['filledAmount']=str(r.target*t.qty)
            return row
        c.reader.detail.side_effect=details
        with patch.object(pair.Broker,'_send',return_value={'result':{'conditionalOrderId':'new-id'}}) as send:
            r.reconcile()
            self.assertEqual(send.call_count,1)
            self.assertEqual(send.call_args.args[1],'/api/v1/conditional-orders/receipt1/modify')
            request=json.loads(send.call_args.args[3])
            self.assertEqual(request['type'],'OCO')
            self.assertTrue(all(request[k]['orderSide']=='SELL' for k in ['first','second']))
            self.assertGreater(D(request['first']['orderPrice']),D(request['second']['orderPrice']))
        self.assertEqual(r.active[1],'new-id')
        c.reader.overrides.clear()
        r.reconcile()
        self.assertEqual(r.closed,1)
        self.assertGreater(r.pnl,0)
        self.assertIsNone(r.active)

    def test_volatile_strategy_uses_bounded_ranges(self):
        plan=replace(self.c.plan,adaptive=True,exit_bp=-200,take_bp=400)
        low=rules.strategy(plan,dict(lowPrice='999',highPrice='1001'),D(1000))
        high=rules.strategy(plan,dict(lowPrice='500',highPrice='1500'),D(1000))
        self.assertEqual((low.discount_bp,low.exit_bp,low.take_bp),(30,-100,200))
        self.assertEqual((high.discount_bp,high.exit_bp,high.take_bp),(200,-400,800))
        with self.assertRaises(rules.Skip):
            rules.strategy(plan,dict(lowPrice='1000',highPrice='1000'),D(1000))

    def test_transient_read_cannot_retry_writes(self):
        c=self.c
        board=auto.Board(Mock(),c.run1.status())
        with patch('auto.tell'),patch('auto.cycle',side_effect=[pair.TemporaryRead(),True]):
            self.assertTrue(auto.checked_cycle(c.run1,board,None,None,c.feed.now))
            self.assertTrue(board.outage)
            self.assertTrue(auto.checked_cycle(c.run1,board,None,None,c.feed.now))
            self.assertFalse(board.outage)
        self.assertEqual(c.orders,[])
        with patch('auto.cycle',side_effect=pair.Stop('unknown submit')),self.assertRaises(pair.Stop):
            auto.checked_cycle(c.run1,board,None,None,c.feed.now)


    def scheduled(self):
        self.reset(life=1,close_out=True)
        c=self.c
        get=c.feed.get
        def with_next(name,**params):
            v=get(name,**params)
            if name.startswith('market-calendar'):
                v['nextBusinessDay']=dict(date='2026-12-23',integrated=dict(regularMarket=dict(
                    startTime='2026-12-23T09:00:00+09:00',endTime='2026-12-23T16:00:00+09:00')))
            return v
        c.feed.get=with_next
        r=c.run1
        r.evaluate(c.item)
        t,key=r.active
        c.feed.now=dt.datetime(2026,12,22,15,50,tzinfo=pair.KST).timestamp()
        data=c.detail('conditional-orders',key,5)
        data.update(status='WATCHING')
        data['second'].update(status='WATCHING',triggeredOrderId=None)
        def read(kind,ref,seq):
            if kind=='conditional-orders':
                return data
            row=c.detail(kind,ref,seq)
            if ref=='SELL_END':
                row['price']='10000'
                row['execution']['filledAmount']=str(t.qty*D('10000'))
            return row
        c.reader.detail.side_effect=read
        c.reader.overrides['holdings']=dict(items=[dict(symbol=t.symbol,marketCountry='KR',currency=t.unit,quantity=str(t.qty))])
        c.reader.overrides['conditional-orders']=dict(conditionalOrders=[data],hasNext=False)
        c.reader.overrides['sellable-quantity']=dict(sellableQuantity=str(t.qty))
        def cancel(seq,identifier,barrier):
            barrier()
            self.assertEqual(identifier,key)
            c.reader.overrides.pop('conditional-orders')
        def sell(seq,ticket,price,ref,barrier):
            barrier()
            self.assertEqual(ticket,t)
            self.assertEqual(price,10000)
            return dict(orderId='SELL_END',clientOrderId=ref)
        c.reader.cancel_watched=Mock(side_effect=cancel)
        c.reader.sell_day=Mock(side_effect=sell)
        return r

    def test_final_sale_reconciled_once(self):
        r=self.scheduled()
        r.reconcile()
        self.assertTrue(r.exit_order)
        self.assertFalse((self.c.root/'pending.txt').exists())
        self.c.reader.overrides.clear()
        r.reconcile()
        r.reconcile()
        self.c.reader.cancel_watched.assert_called_once()
        self.c.reader.sell_day.assert_called_once()
        self.assertEqual(r.pnl,1600)
        self.assertEqual(r.closed,1)

    def test_cancel_timeout_or_open_order_prevents_second_sale(self):
        r=self.scheduled()
        self.c.reader.cancel_watched.side_effect=TimeoutError
        with self.assertRaises(pair.Stop):
            r.reconcile()
        self.c.reader.sell_day.assert_not_called()
        self.assertTrue((self.c.root/'pending.txt').exists())

    def test_cancellation_not_confirmed_blocks_sale(self):
        r=self.scheduled()
        self.c.reader.cancel_watched.side_effect=None
        with self.assertRaises(pair.Stop):
            r.reconcile()
        self.c.reader.sell_day.assert_not_called()

    def test_before_close_window_no_action(self):
        r=self.scheduled()
        self.c.feed.now-=3600
        r.reconcile()
        self.c.reader.cancel_watched.assert_not_called()
        self.c.reader.sell_day.assert_not_called()

    def test_protection_off_by_default(self):
        self.assertFalse(self.c.plan.close_out)
        r=self.scheduled()
        r.grant=replace(r.grant,plan=replace(r.grant.plan,close_out=False))
        r.reconcile()
        self.c.reader.cancel_watched.assert_not_called()

    def test_adaptive_entry_depends_on_evidence_not_model_order_price(self):
        plan=replace(self.c.plan,adaptive=True,exit_bp=-200,take_bp=400)
        bar=dict(lowPrice='980',highPrice='1020')
        self.assertEqual(rules.strategy(plan,bar,D(1000),'실적 개선').discount_bp,100)
        self.assertEqual(rules.strategy(plan,bar,D(1000),'가치 회복').discount_bp,200)
        with self.assertRaises(rules.Skip):
            rules.strategy(plan,bar,D(1000),'불명확')

    def test_advanced_setup(self):
        inputs=iter(['BOTH','52','500000','500000','10','3','7','6','2'])
        p=rules.ask_plan(lambda _:next(inputs),advanced=True)
        self.assertTrue(p.adaptive and p.close_out)
        self.assertEqual(p.daily,6)
        self.assertIn('가용 자금 전액',p.summary(pair.today()))

    def test_holding_review_priority(self):
        r=self.c.run1
        r.evaluate(self.c.item)
        c=self.c
        data=c.detail('conditional-orders',r.active[1],5)
        data['status']='WATCHING'
        data['second'].update(status='WATCHING',triggeredOrderId=None)
        c.reader.detail.side_effect=lambda kind,ref,seq: data if kind=='conditional-orders' else c.detail(kind,ref,seq)
        desk=Mock(blocked=False)
        board=auto.Board(desk,r.status())
        scanner=Mock()
        scanner.scan.return_value=({'KR':dict(state='정규장',checked=1,warning='')},[])
        with patch('auto.tell'),patch('builtins.print'):
            auto.cycle(r,board,scanner,queue.Queue(),c.feed.now)
        desk.start.assert_called_once_with('KR','001234',job='holding')
        self.assertEqual(scanner.cfg['watch']['KR'],['001234'])
        desk.scan.assert_not_called()


class CoverageTests(unittest.TestCase):
    def test_market_groups(self):
        keys=['A','B','C','D','E']
        prices=dict.fromkeys(keys,100)
        info={k:dict(sharesOutstanding=n) for k,n in zip(keys,('300000000','250000000','30000000','200000','10000'))}
        selected,tags=market.spread_sizes('US',keys,info,prices,3)
        self.assertEqual({tags[s] for s in selected},{'large','medium','small'})
        self.assertEqual(market.cap_group('KR',10000,1000000000),'large')
        self.assertEqual(market.cap_group('KR',10000,100000000),'medium')

    def test_review_cannot_enter_buy_queue(self):
        with tempfile.TemporaryDirectory() as d:
            book=research.Journal(Path(d),limit=6)
            signals=queue.Queue()
            alerts=queue.Queue()
            desk=research.Desk(book,fixture,on_report=signals.put,on_risk=alerts.put)
            self.assertTrue(desk.start('US','XYZ',job='holding'))
            self.assertEqual( alerts.get(timeout=3)['scope'],'holding')
            self.assertTrue(signals.empty())
            for _ in range(150):
                if not desk.state()['active']:
                    break
                time.sleep(.01)
            self.assertFalse(desk.start('US','XYZ',job='holding'))
            self.assertEqual(desk.state()['items'][0]['job'],'위험 점검')

    def test_quotas_and_cooldown(self):
        with tempfile.TemporaryDirectory() as d:
            book=research.Journal(Path(d),limit=6)
            now=int(dt.datetime(2026,12,22,12,tzinfo=market.KST).timestamp())
            self.assertIsNotNone(book.reserve('US','',now,'large'))
            self.assertIsNone(book.reserve('US','',now+80,'small'))
            self.assertIsNotNone(book.reserve('US','',now+901,'medium'))
            self.assertIsNotNone(book.reserve('US','',now+1802,'small'))
            for i in range(3):
                self.assertIsNotNone(book.reserve('US','TEST'+str(i),now+2400+300*i))
            self.assertIsNone(book.reserve('US','XY',now+4000))
            self.assertEqual(book.read(now)[0]['US'],6)
            self.assertIsNone(research.Journal(Path(d)).reserve('US','',now+4500))


if __name__=='__main__':
    unittest.main()
