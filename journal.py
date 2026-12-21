"""Local run history. A saved journal never authorizes a live request."""
from __future__ import annotations
import datetime as dt
from dataclasses import replace
import shared
from decimal import Decimal as D, ROUND_CEILING
import hashlib
import hmac
import json
import os
import re
import secrets

import capital
import closeout
import pair
import rules
from pair import require, amount, KST


def bind(number,salt):
    # Match the same account on recovery without storing the account number or credentials.
    return hashlib.pbkdf2_hmac('sha256',number.encode('ascii'),bytes.fromhex(salt),300000).hex()


def account_marker(number):
    salt=secrets.token_hex(16)
    return dict(salt=salt,binding=bind(number,salt))


def latest(root):
    paths=sorted((root/'runs').glob('*.jsonl'),key=lambda p:p.stat().st_mtime_ns,reverse=True)
    require(paths,'저장된 실행 기록이 없습니다.')
    return paths[0]


def read(path):
    require(not path.is_symlink() and path.is_file(),'올바른 실행 기록이 필요합니다.')
    if path.name.startswith('shared-'):
        shared.verify_file(path)
    try:
        rows=[json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
    except (OSError,ValueError) as err:
        raise pair.Stop('기록 손상 · 토스에서 거래 내역을 확인하세요.') from err
    require(rows and rows[0]['event']=='approved' and rows[0].get('version')==(3 if path.name.startswith('shared-') else 2),'이전 형식 기록은 3번에서 확인하세요.')
    return rows


def plan_for(rows,number):
    r=rows[0]
    require(r.get('binding') and hmac.compare_digest(bind(number,r['salt']),r['binding']),'이전 실행과 같은 계좌가 필요합니다.')
    plan=rules.Plan(**dict(r['rules'],markets=tuple(r['rules']['markets'])))
    first=dt.datetime.fromtimestamp(r['started'],KST).date()
    require(plan.end(first).isoformat()==r['end'] and first<=pair.today(),'승인 기간 불일치')
    return plan,first


def check_terms(grant,x,t):
    day=dt.date.fromisoformat(x['day'])
    first=dt.datetime.fromtimestamp(grant.started,KST).date()
    require(first<=day<=grant.end and t.expiry==min(grant.end,day+dt.timedelta(days=grant.plan.life-1)),
            '복구할 주문의 유효기간 불일치')
    prev=amount(x['previous'])
    last=amount(x['reference'])
    require(prev*97<=last*100<=prev*103,'복구할 기준 가격 불일치')
    try:
        policy=rules.strategy(grant.plan,dict(highPrice=x['high'],lowPrice=x['low']),prev,x['basis'])
    except rules.Skip as err:
        raise pair.Stop('주문 당시 근거와 변동폭 확인 필요') from err
    target=amount(x['target']) if x['target'] is not None else None
    require((x['discount'],x['stop_or_exit'],x['take'])==(policy.discount_bp,policy.exit_bp,policy.take_bp)
            and (t.buy,t.sell,target)==rules.prices(policy,last,t.market),'주문 가격과 승인 전략 불일치')
    return target


def replay(run,rows):
    """Rebuild the approved budget. Recheck every realized execution before granting any credit."""
    pending=None
    change=None
    if rows[0].get('version')==3:
        require(run.ledger is not None and run.ledger.seed()==rows[0]['ledger'],'보호 장부 불일치')
    for r in rows[1:]:
        event=r['event']
        if event=='protected_symbols':
            require(run.ledger and all(re.fullmatch('[a-f0-9]{64}',v) for v in r['added']),
                    '보호 종목 복구 불가')
            run.ledger.protected.update(r['added'])
            require(not run.active or not run.ledger.blocks(run.active[0].symbol),'진행 주문과 보호 목록 충돌')
        elif event=='renewed':
            first=dt.datetime.fromtimestamp(r['started'],KST).date()
            require(run.ledger and not pending and not change and not run.active
                    and r['started']>=run.grant.started and (first>run.grant.end or run.full)
                    and run.grant.plan.end(first).isoformat()==r['end'] and first<=pair.today(),
                    '기간 연장 기록 확인 불가')
            run.grant=replace(run.grant,started=r['started'])
            run.seen.clear()
        elif event=='prepared':
            require(not run.active and not pending and not run.full,'중복 주문 준비 기록')
            pending=r
        elif event=='registered':
            require(pending and pending['request']==r['request'] and r['identifier'] not in run.refs,
                    '등록 요청과 응답 불일치')
            x=pending
            t=pair.Ticket(x['market'],x['symbol'],x['qty'],amount(x['buy']),amount(x['sell']),
                          dt.date.fromisoformat(x['expiry']))
            key=(t.market,t.symbol)
            est=amount(x['estimate'])
            fx=amount(x['fx'])
            require(key not in run.seen and t.market in run.grant.plan.markets and
                    type(t.qty) is int and t.qty>0 and t.expiry<=run.grant.end and
                    re.fullmatch('[A-Za-z0-9_-]{1,300}',r['identifier']) and
                    0<est<=run.limit and est==D(r['used']) and
                    ((t.buy*t.qty+amount(x['fee'],True))*fx).to_integral_value(rounding=ROUND_CEILING)==est and
                    (t.unit=='KRW' and fx==1 or t.unit=='USD' and fx>1),'복구할 주문과 한도 불일치')
            if run.ledger:
                run.ledger.check_cost(t,amount(x['fee'],True))
            run.target=check_terms(run.grant,x,t)
            run.used=est
            run.turnover+=est
            run.fx=fx
            run.seen.add(key)
            run.refs.add(r['identifier'])
            run.active=(t,r['identifier'])
            pending=None
        elif event=='switching':
            require(run.active and not change and not run.buy_id and not run.exit_order
                    and run.active[1]==r['identifier'] and run.target,'조건 전환 기록 불일치')
            change=r
        elif event=='protected':
            require(change and change['event']=='switching' and change['request']==r['request'] and change['identifier']==r['previous']
                    and r['identifier'] not in run.refs and run.target,'전환 확인 불가')
            run.active=run.active[0],r['identifier']
            run.buy_id=r['buy_id']
            run.refs.add(r['identifier'])
            change=None
        elif event=='closing':
            require(run.active and run.active[1]==r['identifier'] and not change
                    and run.grant.plan.close_out and not run.exit_order and (not run.buy_id or run.buy_id==r['buy_id']),'마감 대조 실패')
            change=r
        elif event=='close_order':
            require(change and change['event']=='closing' and change['request']==r['request']
                    and change['buy_id']==r['buy_id'] and change['identifier']==r['identifier']
                    and r['order'] not in run.refs,'마감 주문 확인 불가')
            run.exit_order=r['buy_id'],r['order'],amount(r['price'])
            change=None
        elif event in ('completed','expired'):
            require(run.active and run.active[1]==r['identifier'] and not change,'중복 마감 기록')
            t,key=run.active
            # Broker history is authoritative. Do not accept locally edited profits.
            if run.exit_order:
                result=closeout.result(run.reader,run.grant.seq,t,run.exit_order,historical=True)
            else:
                result=capital.reconcile(run.reader,run.grant.seq,key,t,buy_id=run.buy_id,
                                         target=run.target,historical=True)
            if event=='completed':
                record=capital.close_record(t,result,run.fx)
                delta=record['pnl_krw']
                require(all(D(r[k])==v if isinstance(v,D) else r[k]==v for k,v in record.items())
                        and t.symbol==r['symbol'] and not ({r['buy_id'],r['sell_id']} & run.refs),
                        '과거 체결 내역 불일치')
                run.refs.update((r['buy_id'],r['sell_id']))
                if run.ledger:
                    run.ledger.credit(record)
                run.pnl+=delta
                require(run.balance==D(r['balance']),'복구 자금 불일치')
                run.closed+=1
                run.wins+=int(delta>0)
            else:
                require(result.state=='expired','만료 내역 불일치')
                run.expiries+=1
            run.active=run.buy_id=run.target=run.exit_order=None
            run.used=D(0)
        else:
            require(event in ('ended','resumed','skipped','phase','risk','outage','recovered','sync'),
                    '알 수 없는 기록 형식')
    require(not pending and not change,'전송 완료 확인 불가 · 재전송하지 말고 토스 내역을 대조하세요.')
    if not run.active and not run.ledger:
        pair.flat(run.reader,run.grant.seq)


def summary(rows):
    cap=rows[0]['rules']['cap']
    balance=peak=cap
    drawdown=D(0)
    trades=[]
    won=0
    active=None
    pending=False
    expires=0
    fees={'KRW':D(0),'USD':D(0)}
    taxes=dict(fees)
    for r in rows:
        if r['event'] in ('prepared','switching','closing'):
            pending=True
        if r['event']=='registered':
            active=r
            pending=False
        if r['event'] in ('protected','close_order'):
            pending=False
        if r['event']=='expired':
            expires+=1
            active=None
        if r['event']!='completed':
            continue
        require(active and balance+r['pnl_krw']==D(r['balance']),'기록의 자금 합계가 다릅니다.')
        active=None
        balance+=r['pnl_krw']
        peak=max(peak,balance)
        drawdown=max(drawdown,D(peak-balance)*100/peak)
        trades.append(r)
        won+=int(r['pnl_krw']>0)
        fees[r['currency']]+=D(r['commission'])
        taxes[r['currency']]+=D(r['tax'])
    return dict(cap=cap,balance=balance,pnl=balance-cap,rate=D(balance-cap)*100/cap,
                drawdown=drawdown,trades=trades,won=won,expired=expires,
                fees=fees,taxes=taxes,pending=pending,active=active)


def export(path):
    rows=read(path)
    s=summary(rows)
    flag=('전송 결과 확인 필요' if s['pending'] else
          '진행·보유 상태 확인 필요' if s['active'] else '기록상 진행 주문 없음')
    n=len(s['trades'])
    lines=['# MinuteWatch 실현 성과','',
           f"기록 기간 {rows[0]['at'][:16]} ~ {rows[-1]['at'][:16]} (한국 시간) · {flag}",'',
           f"시작 원금 **{s['cap']:,}원** · 실현 순손익 **{s['pnl']:+,}원** · 운용 기준액 **{s['balance']:,}원**",'',
           f"실현 수익률 {s['rate']:+.2f}% · 거래 종료 시점 기준 최대 낙폭 {s['drawdown']:.2f}% · 완료 {n}건 · 이익 {s['won']}건 · 미체결 종료 {s['expired']}건",'',
           '평가손익, 실제 환전손익, 미확인 비용과 별도 부과 세금은 제외합니다. USD 손익은 등록 시 참고 환율로 환산합니다. 체결내역과 현재 잔고를 토스에서 확인하세요.','',
           '| 통화 | 수수료 합계 | 거래세 등 합계 |','|---|---:|---:|']
    if rows[0]['version']==3:
        wallets={k:D(v) for k,v in rows[0]['ledger']['initial'].items()}
        for item in s['trades']:
            wallets[item['currency']]+=D(item['net'])
        lines[2:2]=['기존 계좌 전용 장부 · 개인 자산과 개인 매매 손익 제외',
                    f"전용 원화 {wallets['KRW']:,}원 · 전용 달러 {wallets['USD']:,}달러 (진행 주문 예약 전)",
                    '현금과 증권계좌 권한은 공유합니다. 조건주문과 실제 체결은 토스에서 확인하세요.','']
    for u in ('KRW','USD'):
        lines.append(f"| {u} | {s['fees'][u]:,} | {s['taxes'][u]:,} |")
    lines+=['','| 확인 일시 | 종목 | 수량 | 통화 | 매수액 | 매도액 | 순손익 | 환산 손익(원) | 기준액(원) |',
            '|---|---|---:|---|---:|---:|---:|---:|---:|']
    for r in s['trades']:
        require(re.fullmatch('[A-Za-z0-9.-]{1,20}',r['symbol']),'종목 형식 오류')
        lines.append(f"| {r['at'][:16]} | {r['symbol']} | {int(r['qty'])} | {r['currency']} | {D(r['buy_amount']):,} | {D(r['sell_amount']):,} | {D(r['net']):+,} | {r['pnl_krw']:+,} | {D(r['balance']):,} |")
    out=path.with_suffix('.md')
    tmp=out.with_suffix('.'+secrets.token_hex(8))
    with tmp.open('x',encoding='utf-8') as f:
        os.chmod(tmp,0o600)
        f.write('\n'.join(lines)+'\n')
    os.replace(tmp,out)
    return out,s
