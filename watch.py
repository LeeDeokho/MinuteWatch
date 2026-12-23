"""MinuteWatch desktop companion. Price signals stay in memory. No order submission."""
import argparse
import copy
import datetime as dt
import getpass
import http.server
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import threading
import time
import webbrowser
import research

from market import DELAY, KST, Feed, Scanner, validate

HERE=Path(__file__).resolve().parent
APPLE_SCRIPT = '''on run argv
display notification (item 1 of argv) with title "MinuteWatch" sound name "Glass"
end run'''


def notify(text):
    if sys.platform != "darwin":
        return
    try:
        subprocess.run(["/usr/bin/osascript","-e",APPLE_SCRIPT,"--",text],check=True,
                       stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=4)
    except (OSError,subprocess.SubprocessError):
        print("macOS 알림 실패 · 브라우저를 확인하세요.",flush=True)


def label(row):
    return f'{row["name"]} ({row["symbol"]}) · {row["event"]} · {row["price"]:,}'


def strength(row):
    return max([abs(v) for v in row["moves"].values()] or [0])


class Dashboard:
    def __init__(self,cfg,demo=False,desk=None,research_only=False):
        self.desk=desk
        self.research_only=research_only
        self.cfg=cfg
        self.lock=threading.Lock()
        self.demo=demo
        self.last={}
        self.previous=set()
        self.history=[]
        self.state={"demo":demo,"time":None,"markets":{},"rows":[],"history":[],"config":cfg}

    def snapshot(self):
        with self.lock:
            state=dict(self.state,researchOnly=self.research_only)
        if self.demo:
            sample=dict(symbol="K001",name="가상전기",market="KR",result="보류",
                finding="가격과 거래량이 동시에 올랐지만 상승 이유를 확인할 공시가 부족해요.",
                valuation="일회성 자산 매각 이익이 포함돼 있어 영업이익과 현금흐름을 다시 봐야 해요.",
                catalyst="다음 분기 실적 발표일이 아직 정해지지 않았어요.",risk="수주가 매출로 잡히기 전까지 원가 상승을 확인하세요.",
                time=state['time'],note="예시 자료 · 실제 기업이 아닙니다",sources=[],
                job="신호 조사",timing="미정",event_date="")
            state['research']=dict(counts={'KR':0,'US':0},active='',items=[sample],message='',limit=3,day='예시')
        elif self.desk:
            state['research']=self.desk.state()
        return state

    def scan_config(self,now):
        cfg=copy.deepcopy(self.cfg)
        if self.desk:
            for item in self.desk.state()['items']:
                m=item['market']
                sym=item['symbol']
                if (item['result']=='검토' and 0<=now-item['time']<86400
                        and sym not in cfg['watch'][m] and len(set(cfg['watch'][m])|set(cfg['levels'][m]))<20):
                    cfg['watch'][m].append(sym)
        return cfg

    def levels(self,entry):
        # Copy on write. A running scan always uses one complete snapshot.
        market=entry["market"]
        code=entry["symbol"]
        bounds=entry["bounds"]
        if not isinstance(bounds,dict):
            raise ValueError
        with self.lock:
            if not any(r["symbol"]==code and r["market"]==market
                       for r in self.state['rows']+self.history):
                raise ValueError
            cfg=copy.deepcopy(self.cfg)
            if bounds:
                cfg["levels"][market][code]=bounds
            else:
                cfg["levels"][market].pop(code,None)
            self.cfg=validate(cfg)
            self.state=dict(self.state,config=cfg)

    def publish(self,markets,rows,now):
        with self.lock:
            return self._publish(markets,rows,now)

    def _publish(self,markets,rows,now):
        current=set()
        alerts=[]
        rows.sort(key=lambda r:(not bool(r['event']),not r["pinned"],-strength(r),r["symbol"]))
        for row in rows:
            if not row["event"]:
                continue
            key=(row['market'],row['symbol'],row['event'])
            current.add(key)
            if key in self.previous or now-self.last.get(key,-1e10)<60*self.cfg["cooldown_minutes"]:
                continue
            self.last[key]=now
            alerts.append(row)
        self.previous=current
        self.history=(alerts+self.history)[:100]
        self.state={"demo":self.demo,"time":now,"markets":markets,"rows":rows,
                    "history":self.history,"config":self.cfg}
        return alerts

    def run(self,scanner):
        last=None
        failure=False
        while True:
            now=time.time()
            minute=int((now-DELAY)//60)
            if minute==last or not DELAY <= now%60 < 48 or (last is not None and
               0 < minute-last < self.cfg["scan_minutes"]):
                time.sleep(.5)
                continue
            last=minute
            try:
                scanner.cfg=self.scan_config(now)
                markets,rows=scanner.scan(now)
                issue=any(x["warning"] or (x["state"]=="정규장" and not x["checked"] and x["skipped"])
                          for x in markets.values())
                alerts=self.publish(markets,rows,time.time())
                if self.desk:
                    self.desk.scan(markets,alerts,time.time())
                notes=[f"{m} {d['state']} {d['checked']}개 {d['warning']}" for m,d in markets.items()]
                print(dt.datetime.now(KST).strftime('%H:%M:%S')," / ".join(notes),flush=True)
                for r in alerts:
                    print(" •",label(r),flush=True)
                if self.cfg["mac_notifications"]:
                    if alerts:
                        notify(label(alerts[0])+(f" 외 {len(alerts)-1}건" if len(alerts)>1 else ""))
                    if issue and not failure:
                        notify("일부 시세 감시 중단 · 화면을 확인하세요.")
                failure=issue
            except Exception:
                self.publish({"KR":{"state":"오류","warning":"점검 실패 · 다음 회차 재시도"}},[],time.time())
                print("점검 오류 · 다음 회차 재시도",flush=True)
                if not failure and self.cfg['mac_notifications']:
                    notify("감시 오류 · 연결 확인 필요")
                failure=True


def serve(dashboard,*,paper=False):
    # Random URL in addition to loopback binding and an exact Host check.
    route='/'+secrets.token_urlsafe(22)+'/'
    html=(HERE/('paper.html' if paper else 'dashboard.html')).read_bytes()
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self,*unused):
            pass
        def do_POST(self):
            if (getattr(dashboard,'readonly',False) or self.path not in (route+'levels',route+'research') or self.headers.get("Host")!=host
                or self.headers.get("Origin")!='http://'+host
                or self.headers.get('Content-Type')!='application/json'):
                self.send_error(403)
                return
            try:
                size=int(self.headers.get("Content-Length","0"))
                if not 0<size<=1024:
                    raise ValueError
                obj=json.loads(self.rfile.read(size))
                if self.path==route+'levels':
                    dashboard.levels(obj)
                else:
                    if dashboard.demo or not dashboard.desk or obj not in ({"market":"KR"},{"market":"US"}):
                        raise ValueError
                    if not dashboard.desk.start(obj['market'],manual=True):
                        self.send_error(409)
                        return
            except (ValueError,TypeError,KeyError,OverflowError,RecursionError):
                self.send_error(400)
                return
            self.send_response(204)
            self.end_headers()
        def do_GET(self):
            if self.headers.get("Host") != host or self.path not in (route,route+'state'):
                self.send_error(404)
                return
            is_json=self.path!=route
            body=json.dumps(dashboard.snapshot(),allow_nan=False).encode() if is_json else html
            self.send_response(200)
            self.send_header("Content-Type",("application/json" if is_json else "text/html")+"; charset=utf-8")
            self.send_header("Content-Length",str(len(body)))
            self.send_header("Cache-Control","no-store")
            self.send_header("X-Content-Type-Options","nosniff")
            self.send_header("Referrer-Policy","no-referrer")
            self.send_header("Content-Security-Policy","default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
            self.end_headers()
            self.wfile.write(body)
    server=http.server.ThreadingHTTPServer(("127.0.0.1",0),Handler)
    host=f"127.0.0.1:{server.server_port}"
    threading.Thread(target=server.serve_forever,daemon=True).start()
    return server,'http://'+host+route


def example(dash):
    # Only an offline UI check, never connected to the API.
    now=int(time.time()//60)*60
    data=[
        ("K001","가상전기",38450,1.32,2.07,2.94,3.6,"상승 포착",0.13),
        ("K002","가상소재",16750,-1.51,-2.35,-2.91,2.7,"하락 포착",0.18),
        ("K003","가상화학",86300,.28,.56,.91,1.3,None,None),
        ("K004","가상금융",25300,-.24,-.47,-.53,.8,None,None),
        ("K005","가상정밀",51100,.22,1.42,1.75,1.7,None,None),
        ("K006","가상통신",31500,-.19,-.14,.13,.6,None,None)]
    rows=[dict(market='KR',symbol=s,name=name,price=price,moves={"1":a,"3":b,"5":c},
               multiple=vol,spread=spread,event=event,pinned=i in (0,2),note="",time=now)
          for i,(s,name,price,a,b,c,vol,event,spread) in enumerate(data)]
    rep=dict(total=6,fresh=6,checked=6,skipped=0,warning="",state="화면 점검")
    dash.publish({"KR":rep,"US":dict(total=0,fresh=0,checked=0,skipped=0,warning="",state="장외 예시")},rows,now)


def main():
    parser=argparse.ArgumentParser(description="MinuteWatch · 기업 조사 및 시세 감시")
    group=parser.add_mutually_exclusive_group()
    group.add_argument('--research-only', action='store_true')
    group.add_argument('--auto-research', action='store_true')
    group.add_argument('--demo',action='store_true',help='예시 데이터로 화면 점검')
    parser.add_argument('--no-open',action='store_true',help='브라우저를 자동으로 열지 않음')
    args=parser.parse_args()
    try:
        cfg=validate(json.loads((HERE/'settings.json').read_text(encoding="utf-8")))
    except (ValueError,OSError):
        sys.exit("settings.json 설정 오류 · 안내서의 예시와 비교한 뒤 다시 실행하세요.")
    desk=None
    if args.research_only or args.auto_research:
        try:
            exe,env=research.environment()
            if not research.signed_in(exe,env):
                sys.exit("Connect.command에서 전용 ChatGPT 로그인을 먼저 진행하세요.")
            desk=research.Desk(research.Journal(),on_result=notify if cfg['mac_notifications'] else None)
        except research.ResearchError as err:
            sys.exit(str(err))
        except Exception:
            sys.exit("조사 기록 또는 Codex 설정을 읽지 못했습니다. README.md를 확인하세요.")
        print("기업 조사에 ChatGPT의 Codex 사용량이 차감됩니다. 유료 API로 자동 전환하지 않습니다.")
    dash=Dashboard(cfg,args.demo,desk,args.research_only)
    if args.research_only:
        print("Codex 기업 조사 전용 · 증권사 연결 없음")
    elif args.demo:
        example(dash)
    else:
        print("토스증권 시세 감시 전용 · 이 프로그램은 주문을 전송하지 않습니다.")
        print("인증키는 이 기기의 터미널에서만 입력하세요. 입력값은 화면에 보이지 않습니다.")
        if not sys.stdin.isatty():
            sys.exit("인증키는 대화형 터미널에서만 입력할 수 있습니다.")
        cid=getpass.getpass("Client ID: ").strip()
        secret=getpass.getpass("Client Secret: ").strip()
        if not cid or not secret:
            sys.exit("두 값이 모두 필요합니다.")
        scanner=Scanner(Feed(cid,secret),cfg)
        del cid,secret
    server,url=serve(dash)
    print("화면 주소",url,flush=True)
    print("종료는 터미널에서 Control+C · 브라우저를 닫아도 터미널은 실행 상태로 두세요.",flush=True)
    try:
        if not args.no_open:
            webbrowser.open(url)
        if args.demo or args.research_only:
            threading.Event().wait()
        else:
            dash.run(scanner)
    except KeyboardInterrupt:
        print("감시 종료")
    finally:
        server.shutdown()
        server.server_close()
        if not args.demo and not args.research_only:
            scanner.pool.shutdown(cancel_futures=True)
        if desk and desk.state()['active']:
            print("진행 중인 조사 한 건이 끝나면 종료합니다. 최대 3분 소요됩니다.")


if __name__=='__main__':
    main()
