"""MinuteWatch Paper. Public quotes and virtual money only."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import contextlib
import datetime as dt
import fcntl
import http.client
import os
import sqlite3
import subprocess
import threading
import time
import webbrowser

import paper_ai
import paper_plan
from paper_parallel import Pool
import paper_stats
import paper_strategy as strategies
from paper_book import Book
import paper_quotes as quotes
import paper_research as research

ROOT = research.ROOT/'Paper'
READ_ERRORS = (OSError,http.client.HTTPException,KeyError,TypeError,ValueError,
               IndexError,ArithmeticError,StopIteration,quotes.NoQuote)


class Board:
    readonly = True

    def __init__(self, book, mode):
        self.mode = mode
        self.update(book, {'demo':'예시 거래 재현 완료 · 운용 중지',
                           'report':'저장 기록 조회 전용 · 이 창에서는 자동 운용하지 않습니다.'}.get(mode,'모의 장부 준비 완료'))

    def update(self, book, status):
        now = int(time.time())
        snapshot = book.pool.snapshot(now) if book.pool else book.snapshot()
        self.state = dict(snapshot, mode=self.mode, status=status, updated=now)

    def snapshot(self):
        return self.state


def display(book):
    s = book.snapshot()
    print(f"모의 자산 {s['equity']:,}원 · 현금 {s['cash']:,}원 · 실현 순손익 {s['realized']:+,}원 · 완료 {s['closed']}건")
    for e in s['events'][-12:]:
        print(dt.datetime.fromtimestamp(e['at'],research.KST).strftime('%m-%d %H:%M'),
              e['kind'],e.get('symbol',''),e['reason'],f"· 잔액 {e['cash']:,}원")
        if e.get('tokens'):
            t=e['tokens']
            print(f"  입력 {t['input_tokens']:,} (캐시 {t['cached_input_tokens']:,} 포함) · 출력 {t['output_tokens']:,} 토큰")


def refresh(book, cancel=None, cache=None):
    now = int(time.time())
    ended = book.tick(now)
    if not book.positions():
        return '운용 종료' if ended else '정규장 또는 다음 조사 차례 대기'
    results=[]
    for a in book.positions():
        if cancel is not None and cancel.is_set():
            return '일시정지 요청'
        results.append(refresh_position(book,a,cancel,cache))
    return ' · '.join(dict.fromkeys(results))


def refresh_position(book,a,cancel,cache):
    now=int(time.time())
    try:
        local = dt.datetime.fromtimestamp(now,quotes.ZONES[a['market']])
        if local.weekday()>=5 or not 9<=local.hour<17:
            return '정규장 대기 · 마지막 평가액 표시'
        key = (a['market'],a['symbol'],a['venue'],a['created'],a.get('checkedDay'))
        if cache is not None and key in cache:
            q = cache[key]
        else:
            q = quotes.read(a)
            if cache is not None:
                cache[key] = q
        if cancel is not None and cancel.is_set():
            return '일시정지 요청'
        book.mark(q,int(time.time()))
    except quotes.NoQuote as err:
        return str(err)
    except READ_ERRORS:
        return '시세·환율 확인 실패 · 체결 보류'
    return ('새 시세 반영' if book.s['asset'] else '모의 처리 완료')+(' · 보조 시세' if q.get('provider') else '')


def run(book, board=None, *, once=False, cancel=None, desktop=False, settings=None):
    cancel = cancel or threading.Event()
    guard = paper_plan.Guard(settings or ROOT,cancel)
    if desktop and board:
        board.guard = guard

    def opened(market, now):
        # A menu pause can arrive while waiting for a market data request.
        if cancel.is_set() or not quotes.is_open(market,now) or cancel.is_set():
            return False
        if not guard.check() or cancel.is_set():
            return False
        # An account check may cross midnight, or the user may have changed a limit.
        checked = int(time.time())
        return (dt.datetime.fromtimestamp(checked,research.KST).date()==dt.datetime.fromtimestamp(now,research.KST).date()
                and (not settings or (paper_stats.limits(settings)==limits and
                     strategies.load(settings)==group.library)))

    future = None
    batch = []
    message = ''
    next_check = 0
    with Pool(book,settings) as group, ThreadPoolExecutor(max_workers=1) as pool:
        try:
            while not cancel.is_set():
                if desktop and board:
                    board.poll(book)
                if future and future.done():
                    now = int(time.time())
                    error = ''
                    try:
                        answers = future.result()
                    except (research.ResearchError,subprocess.TimeoutExpired,ValueError,OSError) as err:
                        error = str(err) if isinstance(err,research.ResearchError) else 'GPT 조사 실패 또는 시간 초과'
                        answers = [None]*len(batch)
                    message = group.accept(batch,answers,now,usage,error)
                    future = None
                    if board:
                        if desktop:
                            board.inflight = False
                            board.active = None
                            board.activePlan = None
                        board.update(book,message)
                    if once:
                        break
                if time.monotonic() >= next_check:
                    next_check = time.monotonic()+60
                    group.sync(int(time.time()))
                    cache = {}
                    for key,member in group.books.items():
                        if cancel.is_set():
                            break
                        if group.active(key):
                            group.messages[key] = refresh(member,cancel,cache)
                    message = group.messages['main']
                    if cancel.is_set():
                        break
                    now = int(time.time())
                    if desktop and group.finished(now):
                        return 'ended'
                    if not future:
                        batch = []
                        try:
                            limits = paper_stats.limits(settings) if settings else paper_stats.DEFAULT_LIMITS
                            if limits is None:
                                message = '조사 한도 설정 오류 · 신규 GPT 조사 중단'
                            elif group.errors or group.library is None:
                                message = '전략 설정 또는 비교 장부 오류 · 신규 GPT 조사 중단'
                            else:
                                batch = group.reserve(now,opened,limits)
                        except READ_ERRORS:
                            message = '시장 개장 여부 미확인 · 조사 대기'
                        if cancel.is_set():
                            break
                        if batch:
                            usage = {}
                            future = pool.submit(paper_ai.decide_many,[j for _,j in batch],cancel,usage,login_info=guard.login)
                        elif guard.blocked and guard.retry>int(time.time()) and not book.s['asset']:
                            message = 'GPT 조사 보류 · '+guard.blocked
                    if future:
                        message += ' · GPT '+batch[0][1]['market']+' 조사 중'
                        if len(batch)>1:
                            message += f' · {len(batch)}개 장부 공동 조사'
                    if not desktop:
                        print(dt.datetime.now(research.KST).strftime('%H:%M'),message,flush=True)
                    if board:
                        if desktop:
                            board.inflight = future is not None
                            board.active = batch[0][1]['market'] if future else None
                            board.activePlan = next((j['strategy'] for k,j in batch if k=='main'),None) if future else None
                        board.update(book,message)
                    if once and not future:
                        break
                cancel.wait(.5)
        finally:
            cancel.set()


@contextlib.contextmanager
def dashboard(book, mode):
    import watch
    board = Board(book,mode)
    server,url = watch.serve(board,paper=True)
    try:
        print('모의 운용 화면',url,'· 종료는 Control+C',flush=True)
        with contextlib.suppress(Exception):
            webbrowser.open(url)
        yield board
    finally:
        server.shutdown()
        server.server_close()


@contextlib.contextmanager
def exclusive():
    ROOT.mkdir(mode=0o700,parents=True,exist_ok=True)
    with (ROOT/'paper.lock').open('a') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            raise research.ResearchError('다른 모의 운용이 실행 중입니다. 먼저 해당 운용을 종료하세요.') from None
        yield


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument('--mode',choices=('run','once','demo','report','replay'))
    mode = parser.parse_args().mode
    if not mode:
        print('MinuteWatch Paper  /  가상 원금 50만 원 · 실제 주문 기능 없음')
        print('1  GPT 자동 모의매매 시작·이어가기 (시장별 하루 조사 최대 6건 · 건당 구독 사용량은 달라짐)')
        print('2  오프라인 예시 · 가상 시세와 가상 판단으로 전 과정 재현')
        print('3  저장된 모의 운용 결과 조회 · 인터넷과 GPT 사용 없음')
        mode = {'1':'run','2':'demo','3':'report'}.get(input('번호 선택 (그 외 종료)  ').strip())
        if not mode:
            return
    demo = mode in ('demo','replay')
    with contextlib.ExitStack() as stack:
        if demo:
            from paper_demo import replay
            book = replay()
        else:
            path = ROOT/'portfolio.sqlite3'
            if mode=='report' and not path.exists():
                print('저장된 모의 운용 기록이 없습니다.')
                return
            ROOT.mkdir(mode=0o700,parents=True,exist_ok=True)
            if mode!='report':
                stack.enter_context(exclusive())
                paper_ai.login()
                print('모의매매 전용 · ChatGPT 로그인 확인 · 한·미 시장별 하루 최대 6회 조사')
            book = Book(path,int(time.time()))
            book.choice = strategies.selected(strategies.load(ROOT))
        stack.callback(book.db.close)
        if mode=='once':
            run(book,once=True,settings=ROOT)
        display(book)
        if mode in ('once','replay'):
            return
        with dashboard(book,mode) as board:
            if mode=='run':
                run(book,board,settings=ROOT)
            else:
                while True:
                    time.sleep(1)


if __name__=='__main__':
    try:
        main()
    except KeyboardInterrupt:
        print('\n모의 모드 종료 · 실제 주문 없음')
    except research.ResearchError as err:
        raise SystemExit(str(err))
    except (sqlite3.Error,OSError,KeyError,ValueError,TypeError):
        raise SystemExit('모의 장부·입력 오류 · 기존 장부를 보존하고 종료합니다.')
