"""No network: mixed personal positions, API order history and per-currency accounting."""
import datetime as dt
import io
import json
from contextlib import redirect_stdout
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock,patch

import auto
import engine
import journal
import pair
import rules
import shared
import test_rules


class SharedTests(unittest.TestCase):
    def setUp(self):
        self.c=c=test_rules.RuleTests('test_single_slot_and_never_repeat')
        c.setUp()
        self.addCleanup(c.doCleanups)
        self.free={'KRW':'4500000','USD':'1700'}
        self.shares=[dict(symbol='005930',quantity='8',marketCountry='KR',currency='KRW'),
                     dict(symbol='AAPL',quantity='1.13',marketCountry='US',currency='USD')]
        self.opened=[dict(orderId='personal',symbol='000660')]
        self.watches=[dict(conditionalOrderId='personal2',symbol='SPY')]
        self.past=[]
        self.own=None

    def launch(self,m='KR',split=0,**settings):
        c=self.c
        c.plan=replace(c.plan,markets=('KR','US') if split else (m,),per_order=500000,**settings)
        c.create(m)
        reader=c.reader
        fallback=reader.get
        def read(kind,seq=None,**kw):
            if kind=='buying-power':
                return dict(currency=kw['currency'],cashBuyingPower=self.free[kw['currency']])
            if kind=='holdings':
                return dict(items=list(self.shares))
            if kind=='orders':
                if kw['status']=='CLOSED':
                    self.assertIn('from',kw)
                    return dict(orders=[item for item in self.past if item['symbol']==kw['symbol']],hasNext=False)
                return dict(orders=list(self.opened),hasNext=False)
            if kind=='conditional-orders':
                return dict(conditionalOrders=list(self.watches),hasNext=False)
            if kind=='sellable-quantity':
                return dict(sellableQuantity=str(self.own.qty))
            return fallback(kind,seq,**kw)
        reader.get=read
        self.reader=reader
        ledger=shared.Ledger.open(reader,5,c.plan,split if m=='KR' or split else c.plan.cap,
                                  shared.exclusions('AMZN, 011700 brk.b'))
        c.log=engine.Log(c.root,combined=True)
        c.run1=engine.Run(c.grant,c.root,c.feed,c.log,lambda:c.feed.now,ledger=ledger,
                          marker=journal.account_marker('00000000001'))
        c.run1.reader=reader
        return c.run1

    def restore(self):
        c=self.c
        path=shared.current(c.root)
        rows=journal.read(path)
        ledger=shared.Ledger(rows[0]['ledger'],c.plan)
        run=engine.Run(c.grant,c.root,c.feed,engine.Log(c.root,existing=path),lambda:c.feed.now,
                       ledger=ledger,restoring=True)
        run.reader=c.reader
        journal.replay(run,rows)
        return run

    def test_personal_symbols_never_candidate_even_after_personal_sale(self):
        r=self.launch()
        self.shares.clear()
        self.watches.clear()
        self.opened.clear()
        for name in ['005930','000660','011700']:
            with self.assertRaises(rules.Skip):
                r.evaluate(dict(self.c.item,symbol=name))
        for name in ['AAPL','SPY','AMZN','BRK-B']:
            self.assertTrue(r.ledger.blocks(name))
        self.assertFalse(self.c.orders)
        self.assertNotIn('AAPL',self.c.log.path.read_text())
        self.assertNotIn('005930',json.dumps(r.status()))
        self.assertTrue(self.restore().ledger.blocks('005930'))

    def test_new_manual_trade_seen_even_if_position_now_empty(self):
        r=self.launch()
        self.past.append(dict(symbol=self.c.item['symbol'],orderId='outside'))
        with self.assertRaises(rules.Skip):
            r.evaluate(self.c.item)
        self.assertTrue(self.restore().ledger.blocks(self.c.item['symbol']))
        self.assertFalse(self.c.orders)

    def test_new_personal_order_stays_blocked_after_cancel(self):
        r=self.launch()
        self.opened.append(dict(orderId='other',symbol='001234'))
        with self.assertRaises(rules.Skip):
            r.evaluate(self.c.item)
        self.opened.clear()
        self.assertTrue(self.restore().ledger.blocks('001234'))
        self.assertEqual(self.c.orders,[])

    def test_late_manual_buy_blocks_submission(self):
        r=self.launch()
        self.c.feed.trigger=lambda:self.shares.append(dict(symbol='001234',quantity='1'))
        with self.assertRaises(pair.Stop):
            r.evaluate(self.c.item)
        self.assertFalse(self.c.orders)

    def test_recheck_cash_after_quote(self):
        r=self.launch()
        self.c.feed.trigger=lambda:self.free.update(KRW='4000000')
        with self.assertRaises(rules.Skip):
            r.evaluate(self.c.item)
        self.assertFalse(self.c.orders)

    def test_cash_floor_and_deposit_do_not_expand_limit(self):
        r=self.launch()
        self.assertEqual(r.ledger.reserve['KRW'],4000000)
        self.free['KRW']='4011000'
        r.evaluate(self.c.item)
        self.assertEqual(r.active[0].qty,1)
        self.assertEqual(r.ledger.spendable('KRW',D(24000000)),500000)
        self.assertEqual(r.ledger.spendable('KRW',D(3500000)),0)

    def test_two_wallets_and_reinvestment(self):
        r=self.launch(split=270000)
        self.assertEqual(r.ledger.cash,dict(KRW=D(230000),USD=D(200)))
        r.evaluate(self.c.item)
        self.assertEqual(r.active[0].qty,23)
        active=r.active
        r.reconcile()
        self.assertEqual(r.pnl,11100)
        self.assertEqual(r.ledger.cash,dict(KRW=D(241100),USD=D(200)))
        self.assertEqual(r.balance,511100)
        self.assertEqual([x['symbol'] for x in self.shares],['005930','AAPL'])
        self.assertEqual(len(self.c.orders),1)
        with patch.object(self.c,'run1',Mock(active=active)):
            restored=self.restore()
            self.assertEqual(restored.ledger.cash,r.ledger.cash)
            self.assertEqual(restored.balance,r.balance)
        out,stats=journal.export(self.c.log.path)
        self.assertIn('241,100원',out.read_text())
        self.assertNotIn('005930',out.read_text())

    def test_dollar_profit_does_not_create_won(self):
        r=self.launch(m='US',split=270000)
        r.evaluate(self.c.item)
        t=r.active[0]
        self.assertEqual(t.qty,3)
        r.reconcile()
        self.assertEqual(r.ledger.cash['KRW'],230000)
        self.assertEqual(r.ledger.cash['USD'],D('199.98')+(t.sell-t.buy)*3)

    def test_loss_cannot_be_replenished_from_other_cash(self):
        r=self.launch(exit_bp=-500,count=1)
        r.evaluate(self.c.item)
        original=r.active
        r.reconcile()
        self.assertLess(r.balance,500000)
        self.assertEqual(r.balance,r.ledger.cash['KRW'])
        self.free['KRW']='9000000'
        self.c.log('renewed',started=r.grant.started,end=r.grant.end)
        with patch.object(self.c,'run1',Mock(active=original,date=r.date)):
            next_run=self.restore()
            self.assertEqual(next_run.seen,set())
            self.assertEqual(next_run.ledger.spendable('KRW',D(9000000)),r.balance)
            self.assertEqual(next_run.balance,r.balance)

    def test_short_dollar_cash_and_bad_allocation(self):
        self.free['USD']='199.99'
        with self.assertRaises(pair.Stop):
            self.launch(split=270000)
        for val in ('0','-1','500000','500001'):
            with self.assertRaises(pair.Stop):
                shared.ask_split(self.c.plan,lambda _:val)

    def test_personal_order_pagination(self):
        api=Mock()
        api.get.side_effect=[
            dict(conditionalOrders=[self.watches[0]],hasNext=True,nextCursor='abc'),
            dict(conditionalOrders=[dict(conditionalOrderId='last',symbol='XYZ')],hasNext=False)]
        rows=shared.listing(api,5,'conditional-orders')
        self.assertEqual(rows[-1]['symbol'],'XYZ')
        self.assertEqual(api.get.call_args.kwargs['cursor'],'abc')
        api.get.side_effect=[dict(conditionalOrders=[],hasNext=True,nextCursor=None)]
        with self.assertRaises(pair.Stop):
            shared.listing(api,5,'conditional-orders')

    def holding(self,**kw):
        r=self.launch(exit_bp=-300,take_bp=600,**kw)
        c=self.c
        r.evaluate(c.item)
        t,key=r.active
        self.own=t
        self.shares.append(dict(symbol=t.symbol,marketCountry='KR',currency='KRW',quantity=str(t.qty)))
        self.past.append(dict(orderId='BUY_'+t.symbol,symbol=t.symbol))
        data=c.detail('conditional-orders',key,5)
        data.update(status='WATCHING')
        data['second'].update(status='WATCHING',triggeredOrderId=None)
        self.watches.append(data)
        c.reader.detail.side_effect=lambda kind,ref,seq:data if kind=='conditional-orders' else c.detail(kind,ref,seq)
        return r

    def test_only_modify_our_condition(self):
        r=self.holding()
        with patch.object(pair.Broker,'_send',return_value={'result':{'conditionalOrderId':'new'}}) as posted:
            r.reconcile()
        self.assertEqual(posted.call_count,1)
        self.assertEqual(posted.call_args.args[1],'/api/v1/conditional-orders/receipt1/modify')
        self.assertEqual(self.watches[0]['conditionalOrderId'],'personal2')
        self.assertEqual(r.active[1],'new')
        self.assertEqual(self.restore().active,r.active)

    def test_own_symbol_sold_and_repurchased_identical_quantity(self):
        r=self.holding()
        self.past.append(dict(orderId='not_ours',symbol=self.own.symbol))
        with patch.object(pair.Broker,'_send') as posted,self.assertRaises(pair.Stop):
            r.reconcile()
        posted.assert_not_called()
        self.assertEqual(r.pnl,0)

    def test_extra_fraction_on_same_symbol_blocks_oco(self):
        r=self.holding()
        self.shares[-1]['quantity']=str(self.own.qty)+'.1'
        with patch.object(pair.Broker,'_send') as posted,self.assertRaises(pair.Stop):
            r.reconcile()
        posted.assert_not_called()

    def test_personal_condition_on_bot_position_stops(self):
        r=self.holding()
        self.watches.append(dict(symbol=self.own.symbol,conditionalOrderId='user'))
        with patch.object(pair.Broker,'_send') as posted,self.assertRaises(pair.Stop):
            r.reconcile()
        posted.assert_not_called()

    def test_closeout_only_cancels_owned_watch(self):
        r=self.holding(close_out=True)
        cancel=self.reader.cancel_watched=Mock(side_effect=lambda *a:self.watches.pop())
        def sell(seq,t,price,ref,guard):
            guard()
            return dict(clientOrderId=ref,orderId='sell_last')
        self.reader.sell_day=Mock(side_effect=sell)
        with patch('closeout.last_window',return_value=self.c.feed.now+600):
            r.reconcile()
        self.assertEqual(cancel.call_args.args[1],'receipt1')
        self.assertEqual(self.reader.sell_day.call_args.args[1],self.own)
        self.assertEqual(len(self.watches),1)
        self.assertEqual(self.watches[0]['conditionalOrderId'],'personal2')

    def test_manual_order_during_cancellation_blocks_sale(self):
        r=self.holding(close_out=True)
        def collision(*args):
            self.watches.pop()
            self.past.append(dict(orderId='untracked',symbol=self.own.symbol))
        self.reader.cancel_watched=Mock(side_effect=collision)
        self.reader.sell_day=Mock()
        with patch('closeout.last_window',return_value=self.c.feed.now+600),self.assertRaises(pair.Stop):
            r.reconcile()
        self.reader.sell_day.assert_not_called()
        self.assertTrue((self.c.root/'pending.txt').exists())

    def test_tampered_log_cannot_recover_or_reset_cap(self):
        r=self.launch()
        self.c.log.path.write_text(self.c.log.path.read_text().replace('500000','100000'))
        with self.assertRaises(pair.Stop):
            self.restore()
        with self.assertRaises(pair.Stop):
            engine.Log(self.c.root,combined=True)
        with self.assertRaises(pair.Stop):
            r.guard()

    def test_non_shared_account_restriction_preserved(self):
        self.launch()
        with self.assertRaises(pair.Stop):
            pair.flat(self.c.reader,5)

    def start_in_terminal(self,root,plan,*,number='00000000001',extra=(),combined=True):
        c=self.c
        real=engine.Run
        def frozen(*args,**kwargs):
            return real(*args,clock=lambda:c.feed.now,**kwargs)
        with patch('auto.market.Feed',return_value=c.feed), patch('auto.engine.Connection',return_value=c.reader), \
             patch('auto.getpass.getpass',side_effect=[number,'fake','fake']), patch('auto.check_login'), \
             patch('auto.monitor',return_value='done') as monitor, patch('auto.tell'), \
             patch('auto.engine.Run',side_effect=frozen), patch('auto.engine.approve',return_value=c.grant), \
             redirect_stdout(io.StringIO()):
            auto.begin(plan,root,combined=combined,split=0,extra=extra)
            return monitor.call_args.args[0]

    def test_fresh_start_then_relaunch_same_account(self):
        self.launch()
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            run=self.start_in_terminal(root,self.c.plan,extra={'MSFT'})
            self.assertTrue(run.ledger.blocks('005930'))
            self.assertEqual(run.ledger.cash['KRW'],500000)
            first=shared.current(root)
            self.shares.clear()
            run=self.start_in_terminal(root,None,extra={'NVDA'})
            self.assertEqual(first,shared.current(root))
            for ticker in ['005930','MSFT','NVDA']:
                self.assertTrue(run.ledger.blocks(ticker))
            self.assertEqual(self.c.orders,[])

    def test_wrong_account_or_dedicated_mode_cannot_start_over(self):
        self.launch()
        with patch('auto.pair.account',return_value=6):
            with self.assertRaisesRegex(pair.Stop,'같은 계좌'):
                self.start_in_terminal(self.c.root,None,number='00000000002')
        self.shares.clear()
        self.opened.clear()
        self.watches.clear()
        with self.assertRaisesRegex(pair.Stop,'6번'):
            self.start_in_terminal(self.c.root,self.c.plan,combined=False)
        self.assertEqual(self.c.orders,[])

    def test_exclusion_codes_must_be_valid(self):
        for name in ['삼성전자','05930','BRK..B']:
            with self.assertRaises(pair.Stop):
                shared.exclusions(name)
        self.assertEqual(shared.exclusions('005930,aapl,BRK-B'),{'005930','AAPL','BRK.B'})

    def test_manual_sale_while_checking_oco_price_blocks_change(self):
        r=self.holding()
        self.c.feed.n=1
        self.c.feed.trigger=lambda:self.past.append(dict(orderId='outside',symbol=self.own.symbol))
        with patch.object(pair.Broker,'_send') as post,self.assertRaises(pair.Stop):
            r.reconcile()
        post.assert_not_called()

    def test_manual_same_size_trade_during_final_bid_blocks_close(self):
        r=self.holding(close_out=True)
        self.reader.cancel_watched=Mock(side_effect=lambda *a:self.watches.pop())
        self.reader.sell_day=Mock()
        self.c.feed.n=0
        self.c.feed.trigger=lambda:self.past.append(dict(orderId='manual',symbol=self.own.symbol))
        with patch('closeout.last_window',return_value=self.c.feed.now+600),self.assertRaises(pair.Stop):
            r.reconcile()
        self.reader.cancel_watched.assert_called_once()
        self.reader.sell_day.assert_not_called()
        self.assertTrue((self.c.root/'pending.txt').exists())
