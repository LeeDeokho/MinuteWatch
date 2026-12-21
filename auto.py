"""Interactive entry point for one finite rule session. Starts unarmed every time."""
from __future__ import annotations
import contextlib
import datetime as dt
import fcntl
import getpass
import json
import os
from pathlib import Path
import queue
import sys
import time
import webbrowser

import engine
import market
import pair
import research
import rules
import watch
from pair import KST, ROOT, Stop, require


def fixed_config():
    # Deliberately independent of the editable watch-only settings.
    return market.validate(dict(scan_minutes=1,watch={'KR':[],'US':[]},levels={'KR':{},'US':{}},
           auto_candidates=24,cooldown_minutes=10,max_spread_pct=.3,volume_multiple=2,
           moves_pct={'1':1,'3':1.8,'5':2.5},mac_notifications=True))


class Board(watch.Dashboard):
    readonly=True

    def __init__(self,desk,status):
        super().__init__(fixed_config(),desk=desk)
        self.status=status

    def snapshot(self):
        # Snapshot is a plain dict. No API client, action callback or credentials on the web server.
        return dict(super().snapshot(),policy=self.status)


def tell(text):
    print(dt.datetime.now(KST).strftime('%m-%d %H:%M:%S'),text,flush=True)
    watch.notify(text)


def cycle(run,board,scanner,reports,now):
    run.guard()
    run.feed.deadline=time.monotonic()+25
    was_open=bool(run.active)
    if was_open:
        run.reconcile()
        board.status=run.status()
        if not run.active:
            tell(run.note)
    if not run.active and run.full:
        return False
    now=run.clock()
    scanner.cfg=board.cfg
    states,rows=scanner.scan(now)
    alerts=board.publish(states,rows,time.time())
    run.guard()
    desk=board.desk
    run.feed.deadline=time.monotonic()+27
    if not run.active:
        require(not desk.blocked,'Codex 조사 오류 · 신규 등록 중지')
        if not reports.empty():
            result=reports.get_nowait()
            state=states[result['market']]
            try:
                rules.eligible(state.get('state')=='정규장' and state.get('checked') and not state.get('warning'),
                               '현재 정상 정규장 시세 미확인')
                run.evaluate(result)
            except rules.Skip as why:
                run.note=(result['symbol'] or result['market'])+' 제외 · '+str(why)
                run.log('skipped',symbol=result['symbol'],market=result['market'],reason=str(why))
            else:
                tell(run.note)
        run.guard()
        if not run.active and not run.full:
            allowed=run.grant.plan.markets
            eligible_states={}
            for m,state in states.items():
                if m not in allowed or state['state']!='정규장' or state.get('warning') or not state.get('checked'):
                    continue
                _,span=scanner.calendar(m,now)
                if span and span[0]+660<=now<span[1]-300:
                    eligible_states[m]=state
            signals=[x for x in alerts if x['market'] in eligible_states and (x['market'],x['symbol']) not in run.seen]
            if eligible_states:
                desk.scan(eligible_states,signals,time.time())
    board.status=run.status()
    print(dt.datetime.now(KST).strftime('%m-%d %H:%M'),run.note,
          f'누적 {run.used:,}원', ' / '.join(m+' '+x['state'] for m,x in states.items()),flush=True)
    return True


def monitor(run,desk,reports):
    board=Board(desk,run.status())
    scanner=market.Scanner(run.feed,board.cfg,markets=run.grant.plan.markets)
    server,url=watch.serve(board)
    print('읽기 전용 화면',url,flush=True)
    print('종료는 Control+C 또는 Stop.command · 토스에 등록한 주문은 남습니다.',flush=True)
    try:
        with contextlib.suppress(Exception):
            webbrowser.open(url)
        last=None
        while True:
            run.guard()
            now=time.time()
            minute=int((now-market.DELAY)//60)
            if minute!=last and market.DELAY<=now%60<32:
                last=minute
                if not cycle(run,board,scanner,reports,now):
                    return '승인한 등록 횟수 또는 매수 한도 도달'
            time.sleep(.5)
    finally:
        server.shutdown()
        server.server_close()
        scanner.pool.shutdown(cancel_futures=True)


def begin(plan,root):
    require(not (root/'pending.txt').exists(),'이전 접수 미확인 · ORDERS.md의 복구 절차를 확인하세요.')
    exe,env=research.environment()
    require(research.signed_in(exe,env),'Connect.command에서 ChatGPT 로그인을 먼저 확인하세요.')
    reports=queue.Queue()
    desk=research.Desk(research.Journal(root),on_report=reports.put)
    print('토스에서 분리한 현금 전용 일반 계좌와 권한, 허용 IP를 확인하세요.')
    print('시세 감시기 등 같은 키를 쓰는 다른 프로그램을 닫으세요. 입력은 이 맥에서만 하세요.')
    print('아래 입력 후 인증과 계좌 조회를 합니다. 최종 승인 전에는 주문을 전송하지 않습니다.')
    number=getpass.getpass('계좌번호  ').replace('-','').strip()
    client=getpass.getpass('Client ID  ').strip()
    secret=getpass.getpass('Client Secret  ').strip()
    require(number and client and secret,'빈 인증 정보')
    feed=market.Feed(client,secret)
    del client,secret
    reader=engine.Connection(feed)
    seq=pair.account(reader,number)
    pair.flat(reader,seq)
    grant=engine.approve(plan,seq,number[-4:],root)
    del number
    log=engine.Log(root)
    run=engine.Run(grant,root,feed,log)
    print('기록 파일',log.path,flush=True)
    reason='실행 또는 네트워크 오류 · 토스 내역 확인 필요'
    try:
        run.guard()
        pair.flat(reader,seq)
        reason=monitor(run,desk,reports)
    except Stop as err:
        reason=str(err)
    except KeyboardInterrupt:
        reason='터미널에서 종료 요청'
    finally:
        tell('자동 등록 종료 · '+reason+' · 접수된 주문과 체결은 토스에서 확인하세요.')
        log('ended',reason=reason,used=run.used,orders=len(run.seen))


def history(root):
    files=sorted((root/'runs').glob('*.jsonl'),reverse=True)
    if not files:
        print('이 맥에서 시작한 승인 실행 기록이 없습니다.')
        return
    print('최근 실행의 로컬 기록 · 현재 계좌 상태와 체결은 토스에서 확인하세요.')
    print(files[0])
    labels={'approved':'규칙 승인','prepared':'등록 준비','registered':'등록 응답','skipped':'후보 제외',
            'completed':'양쪽 체결 확인','ended':'실행 종료'}
    names={'symbol':'종목','qty':'수량','buy':'매수','sell':'매도','used':'추정 누적 원화',
           'reason':'사유','expiry':'만료','estimate':'추정 매수비용','end':'종료일','request':'요청 ID'}
    for line in files[0].read_text(encoding='utf-8').splitlines():
        row=json.loads(line)
        text='  '.join(n+' '+str(row[k]) for k,n in names.items() if k in row)
        print(''.join(c for c in str(row['at'])[:19]+'  '+labels[row['event']]+'  '+text if c.isprintable()))
    if (root/'pending.txt').exists():
        print('접수 여부 미확인 · 추가 등록 차단 중')


def preview():
    today=pair.today()
    board=Board(None,dict(markets='KR + US',cap=500000,used=0,n=0,count=3,
        end=str(today+dt.timedelta(days=29)),note='가상 후보 제외 · 일정 미확인',active=None))
    board.demo=True
    watch.example(board)
    server,url=watch.serve(board)
    print('가상 화면',url,'· 종료하려면 Control+C',flush=True)
    try:
        webbrowser.open(url)
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()


def main():
    os.umask(0o077)
    if sys.argv[1:]==['--stop']:
        engine.signal_stop(ROOT)
        print('이 맥의 신규 자동 등록 중지를 요청했습니다. 터미널에서 종료를 확인하세요.')
        print('이미 전송 중이거나 등록된 주문은 토스 앱에서 별도 확인·취소해야 합니다.')
        return
    require(len(sys.argv)==1 and sys.stdin.isatty() and sys.stdout.isatty(),'직접 연 터미널에서만 사용하세요.')
    print('MinuteWatch  /  기간 한정 규칙 실행')
    print('1  규칙 미리보기 · 로그인과 증권사 연결 없음')
    print('2  실계좌 자동 매매 설정 · 최종 승인 후 실제 주문 가능')
    print('3  최근 실행 내역 · 증권사 연결 없음')
    print('4  자동 매매 화면 예시 · 로그인과 증권사 연결 없음')
    mode=input('번호 선택 (그 외 종료)   ').strip()
    if mode=='4':
        preview()
        return
    if mode=='3':
        history(ROOT)
        return
    if mode not in ('1','2'):
        return
    print('단위는 원, 한국 날짜, 퍼센트입니다. 금액·퍼센트에는 기호와 쉼표를 넣지 마세요.')
    plan=rules.ask_plan()
    print(engine.describe(plan,pair.today()))
    if mode=='1':
        print('미리보기 종료 · 승인과 계좌 연결 없음')
        return
    ROOT.mkdir(parents=True,exist_ok=True,mode=0o700)
    with (ROOT/'pair.lock').open('a') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            raise Stop('이미 실행 중인 주문 프로그램이 있습니다.')
        begin(plan,ROOT)


if __name__=='__main__':
    try:
        main()
    except (Stop,research.ResearchError) as err:
        sys.exit(str(err))
    except (KeyboardInterrupt,EOFError):
        sys.exit('중단했습니다. 토스에 이미 전송한 주문은 남습니다.')
    except Exception:
        sys.exit('실행·통신·응답 오류로 중단했습니다. 추가 전송 전에 반드시 토스 내역을 확인하세요.')
