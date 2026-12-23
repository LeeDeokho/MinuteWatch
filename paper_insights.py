"""Optional, read-only monitoring. No decision code, account secrets or broker endpoints."""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import queue
import select
import signal
import subprocess
import tempfile
import threading
import time

import paper_analysis
import paper_quotes as quotes


def quota_windows(result):
    limits = (result.get('rateLimitsByLimitId') or {}).get('codex') or result['rateLimits']
    windows = []
    for name in ('primary','secondary'):
        part = limits.get(name)
        if part is None:
            continue
        if not isinstance(part,dict):
            return []
        used, mins, reset = (part.get(k) for k in ('usedPercent','windowDurationMins','resetsAt'))
        if (type(used) in (int,float) and 0<=used<=100 and type(mins) is int and mins>0
                and type(reset) is int and 0<reset<10**11):
            windows.append(dict(remaining=100-used,minutes=mins,reset=reset))
        else:
            return []
    return windows


def account(login, cancel):
    """Read rate limits from the documented Codex stdio interface. Never start a model turn."""
    exe,env = login
    args = [exe,'app-server','--stdio','-c','mcp_servers={}','-c','features.hooks=false']
    with tempfile.TemporaryDirectory(prefix='mw-usage-') as folder:
        child = subprocess.Popen(args,env=env,cwd=folder,stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL,start_new_session=True)
        try:
            def send(**data):
                child.stdin.write(json.dumps(data).encode()+b'\n')
                child.stdin.flush()
            send(id=1,method='initialize',params=dict(clientInfo=dict(name='minutewatch',title='MinuteWatch',version='1.2')))
            deadline = time.monotonic()+12
            buffer = b''
            while not cancel.is_set() and time.monotonic()<deadline:
                if not select.select([child.stdout],[],[],.25)[0]:
                    continue
                chunk = os.read(child.stdout.fileno(),65536)
                if not chunk:
                    break
                buffer += chunk
                if len(buffer)>2_000_000:
                    break
                while b'\n' in buffer:
                    line,buffer = buffer.split(b'\n',1)
                    item = json.loads(line)
                    if item.get('id')==1 and 'result' in item:
                        send(method='initialized',params={})
                        send(id=2,method='account/rateLimits/read')
                    elif item.get('id')==2:
                        return quota_windows(item['result'])
        finally:
            with contextlib.suppress(OSError):
                child.stdin.close()
            try:
                child.wait(timeout=.5)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(child.pid,signal.SIGKILL)
                child.wait()
            child.stdout.close()
    return []


def observation(data, kind, currency, now, max_age):
    meta = data['meta']
    stamp = meta['regularMarketTime']
    if (meta['instrumentType']!=kind or meta['currency']!=currency or type(stamp) is not int
            or not 0<=now-stamp<=max_age):
        raise quotes.NoQuote('시세 기준 확인 필요')
    return stamp,float(quotes.positive(meta['regularMarketPrice']))


def record(tracks, key, point):
    series = tracks.setdefault(key,{})
    series.setdefault('first',point)
    if 'last' not in series or point['at']>=series['last']['at']:
        series.update(last=point,error=False)


def collect(tracks, watch, equity, cancel, *, clock=time.time):
    """Compare index prices at the same observation times as portfolio equity."""
    for m,symbol in quotes.INDEX.items():
        if cancel.is_set():
            return
        try:
            index = quotes.fetch(symbol)
            fx = quotes.fetch('KRW=X') if m=='US' else None
            now = int(clock())
            at,px = observation(index,'INDEX','USD' if fx else 'KRW',now,7*86400)
            if index['meta']['exchangeTimezoneName']!=quotes.ZONES[m].key:
                raise quotes.NoQuote()
            fx_at,rate = observation(fx,'CURRENCY','KRW',now,5*86400) if fx else (at,1)
            if fx and rate<=1:
                raise quotes.NoQuote()
            record(tracks,m,dict(at=now,stamp=at,px=px,fx=rate,fx_at=fx_at,equity=equity))
        except Exception:
            tracks.setdefault(m,{})['error'] = True

    # Use only fresh, post-decision market observations. Missing codes are never guessed.
    cache = {}
    for item in sorted(watch,key=lambda w:tracks.get(w['key'],{}).get('checked',0)):
        if cancel.is_set():
            return
        key = item['key']
        m = item['market']
        if not 0<=clock()-item['at']<=7*86400 or m not in quotes.ZONES:
            continue
        try:
            symbol = quotes.instrument(m,item['symbol'],item['venue'])
        except (ValueError,TypeError,quotes.NoQuote):
            tracks[key] = dict(unsupported=True)
            continue
        series = tracks.setdefault(key,{})
        local = dt.datetime.fromtimestamp(clock(),quotes.ZONES[m])
        if local.weekday()>=5 or not 9<=local.hour<17 or series.get('split'):
            continue
        if len(cache)>=12 and symbol not in cache:
            continue
        series['checked'] = int(clock())
        try:
            if symbol not in cache:
                cache[symbol] = quotes.fetch(symbol)
            data = cache[symbol]
            meta = data['meta']
            now = int(clock())
            if (meta['exchangeName'] not in quotes.EXCHANGES[item['venue']]
                    or (item['verify'] and meta.get('longName')!=item['verify'])):
                raise quotes.NoQuote()
            if any(s['date']>=item['at'] for s in (data.get('events',{}).get('splits') or {}).values()):
                series['split'] = True
                continue
            if not quotes.session(meta,m,now):
                continue
            at,px = observation(data,'EQUITY','USD' if m=='US' else 'KRW',now,quotes.MAX_AGE)
            if at>item['at']:
                record(tracks,key,dict(at=at,px=px))
        except Exception:
            series['error'] = True


def read_tracks(root, start):
    try:
        obj = json.loads((root/'tracking.json').read_text(encoding='utf-8'))
        if (isinstance(obj,dict) and start==obj.get('start') and isinstance(obj.get('tracks'),dict)
                and all(isinstance(v,dict) for v in obj['tracks'].values())):
            return obj['tracks']
    except (OSError,ValueError):
        pass
    return {}


def write_tracks(root, start, tracks):
    with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=root,delete=False) as tmp:
        json.dump(dict(start=start,tracks=tracks),tmp,allow_nan=False)
    os.replace(tmp.name,root/'tracking.json')


class Observer:
    """The worker receives copies. Only the main thread may access the ledger."""
    def __init__(self,root,start,login,cancel):
        self.root,self.start,self.login,self.cancel = root,start,login,cancel
        self.tracks = read_tracks(root,start)
        self.analysis = paper_analysis.read(root)
        self.quota = {}
        self.results = queue.SimpleQueue()
        self.busy = False
        self.previous = None
        self.next = 0
        self.error = False

    def schedule(self, snapshot):
        signature = (snapshot['stats']['all']['success']+snapshot['stats']['all']['failed'],
                     len(snapshot['stats']['watch']))
        if (self.busy or self.cancel.is_set() or (not self.login and not snapshot.get('reviews')) or
                (self.previous==signature and time.monotonic()<self.next)):
            return
        self.previous = signature
        self.busy = True
        self.next = time.monotonic()+900
        copy = {k:dict(v) for k,v in self.tracks.items()}
        threading.Thread(target=self.work,args=(copy,snapshot['stats']['watch']+snapshot.get('reviewWatch',[]),snapshot['equity'],
                                      [dict(r) for r in snapshot.get('reviews',[])]),
                         daemon=True,name='paper-metrics').start()

    def work(self,tracks,watch,equity,rows):
        windows = []
        try:
            windows = account(self.login,self.cancel)
        except Exception:
            pass
        self.results.put(('account',windows))
        try:
            self.results.put(('analysis',paper_analysis.collect(self.root,rows,self.cancel)))
        except Exception:
            pass
        try:
            collect(tracks,watch,equity,self.cancel)
            if not self.cancel.is_set():
                write_tracks(self.root,self.start,tracks)
            self.results.put(('tracks',tracks))
        except Exception:
            self.results.put(('tracks',None))

    def poll(self):
        changed = False
        while not self.results.empty():
            kind,value = self.results.get()
            changed = True
            if kind=='analysis':
                self.analysis=value
            elif kind=='tracks':
                self.busy = False
                self.error = value is None
                if value is not None:
                    self.tracks = value
            elif value:
                self.quota = dict(at=int(time.time()),windows=value)
            else:
                self.quota['error'] = True
        return changed
