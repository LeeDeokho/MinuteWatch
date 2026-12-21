"""Local intraday monitor. OAuth client credentials and public quotes only."""
from __future__ import annotations
import collections
import concurrent.futures
import datetime as dt
import http.client
import json
import math
import re
import ssl
import statistics
import threading
import time
import urllib.parse
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
ET = ZoneInfo("America/New_York")
EXCHANGES = {"KR": ("KOSPI", "KOSDAQ"), "US": ("NYSE", "NASDAQ", "AMEX")}
CURRENCY = {"KR": "KRW", "US": "USD"}
DELAY = 5
ALLOWED = {"prices": .15, "orderbook": .15, "stocks": .35, "stocks/all": 1.1,
           "rankings": .35, "candles": .10, "market-calendar/KR": .5, "market-calendar/US": .5}
GROUP = {"orderbook": "prices", "market-calendar/US": "market-calendar/KR"}


def symbol_ok(s):
    return isinstance(s, str) and bool(re.fullmatch(r"[A-Z0-9][A-Z0-9.-]{0,19}", s))


def number(x):
    if isinstance(x, bool):
        raise ValueError
    x = float(x)
    if x <= 0 or not math.isfinite(x):
        raise ValueError
    return x


def validate(c):
    try:
        assert_keys = set(c) == {"watch","levels","scan_minutes","auto_candidates","moves_pct",
                                 "volume_multiple","max_spread_pct","cooldown_minutes","mac_notifications"}
        ok = (assert_keys and c["scan_minutes"] in (1,3,5) and type(c["scan_minutes"]) is int
              and type(c["auto_candidates"]) is int and 0 <= c["auto_candidates"] <= 40
              and set(c["watch"]) == set(c["levels"]) == {"KR","US"}
              and set(c["moves_pct"]) == {"1","3","5"} and type(c["mac_notifications"]) is bool)
        for m in EXCHANGES:
            levels, watch = c["levels"][m], c["watch"][m]
            ok = ok and isinstance(watch,list) and isinstance(levels,dict)
            ok = ok and len(set(watch) | set(levels)) <= 20 and all(symbol_ok(s) for s in watch + list(levels))
            for bounds in levels.values():
                ok = ok and isinstance(bounds, dict) and bool(bounds) and set(bounds) <= {"low","high"}
                ok = ok and all(type(v) in (int,float) and number(v) for v in bounds.values())
                ok = ok and bounds.get("low",0) < bounds.get("high",math.inf)
        for v in [*c["moves_pct"].values(), c["volume_multiple"],c["max_spread_pct"],c["cooldown_minutes"]]:
            ok = ok and type(v) in (int,float) and number(v) <= 10000
        if ok:
            return c
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        pass
    raise ValueError("settings.json 형식이나 범위를 확인하세요.")


def epoch(s):
    t = dt.datetime.fromisoformat(s.replace('Z', '+00:00'))
    if t.tzinfo is None:
        raise ValueError
    return t.timestamp()


def session(mkt, day, result):
    obj = result["today"]
    if obj['date'] != day:
        raise ValueError("calendar date")
    if mkt == "KR":
        obj = obj["integrated"]
    regular = obj["regularMarket"] if obj is not None else None
    if not regular:
        return None
    start = epoch(regular["startTime"])
    end = epoch(regular.get("singlePriceAuctionStartTime") or regular["endTime"])
    if not start < end:
        raise ValueError
    return start, end


class FeedError(Exception):
    pass


class RateGate:
    def __init__(self):
        self.lock = threading.Lock()
        self.until = {}

    def wait(self, group, interval, deadline):
        while True:
            with self.lock:
                now = time.monotonic()
                at = self.until.get(group, 0)
                if max(now, at) >= deadline:
                    raise FeedError("점검 시간 초과")
                if at <= now:
                    self.until[group] = now + interval
                    return
            time.sleep(at-now)


class Feed:
    """No arbitrary URLs, redirects, account APIs, or order methods."""
    def __init__(self, cid, secret):
        self.form = urllib.parse.urlencode(dict(grant_type="client_credentials",
                                                client_id=cid,client_secret=secret))
        self.lock = threading.Lock()
        self.gate = RateGate()
        self.local = threading.local()
        self.context = ssl.create_default_context()
        self.token = ""
        self.expiry = self.backoff = 0
        self.deadline = math.inf
        self.reason = ""

    def _request(self, endpoint, params=None, token=""):
        auth = endpoint == "oauth2/token"
        if not auth and endpoint not in ALLOWED:
            raise ValueError("시세 전용")
        if self.backoff > time.monotonic():
            raise FeedError(self.reason)
        if time.monotonic() >= self.deadline:
            raise FeedError("점검 시간 초과")
        headers = {"Accept":"application/json","User-Agent":"MinuteWatch/1.0"}
        path = "/oauth2/token" if auth else "/api/v1/" + endpoint
        if auth:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            headers["Authorization"] = "Bearer " + token
            if params:
                path += "?" + urllib.parse.urlencode(params, safe=",")
        if not hasattr(self.local, 'conn'):
            self.local.conn = http.client.HTTPSConnection("openapi.tossinvest.com", timeout=5,
                                                           context=self.context)
        conn = self.local.conn
        try:
            conn.request("POST" if auth else "GET", path, self.form if auth else None,headers)
            response = conn.getresponse()
            raw = response.read()
        except (OSError, http.client.HTTPException) as exc:
            conn.close()
            raise FeedError("통신 오류 · 연결 및 인증서 확인") from exc
        status = response.status
        if status != 200:
            if status in (401,403,429) or auth:
                self.reason = {401:"인증 오류 · 키 또는 중복 실행 확인",403:"접속 거부 · 토스 허용 IP 확인",
                               429:"API 호출 제한 · 다음 회차 재시도"}.get(status,"인증 발급 실패")
                self.backoff = time.monotonic() + (60 if status==429 else 120)
                if status == 401:
                    self.expiry = 0
                raise FeedError(self.reason)
            raise FeedError(f"시세 조회 실패 · HTTP {status}")
        payload = json.loads(raw)
        return payload if auth else payload['result']

    def access(self):
        with self.lock:
            if self.expiry <= time.monotonic():
                doc = self._request("oauth2/token")
                self.token = doc["access_token"]
                self.expiry = time.monotonic() + max(1,number(doc["expires_in"])-60)
            return self.token

    def get(self, endpoint, **params):
        if endpoint not in ALLOWED:
            raise ValueError("시세 전용")
        token = self.access()
        self.gate.wait(GROUP.get(endpoint,endpoint), ALLOWED[endpoint], self.deadline)
        return self._request(endpoint, params, token)


def is_stock(info):
    return (info.get("isCommonShare") is True and info.get("securityType") in ("STOCK","FOREIGN_STOCK")
            and symbol_ok(info.get("symbol")))


def check_info(info, market):
    if (not is_stock(info) or info.get("status") != "ACTIVE"
            or info.get("market") not in EXCHANGES[market] or info.get("currency") != CURRENCY[market]):
        return False
    if market == "KR":
        detail = info.get("koreanMarketDetail") or {}
        return detail.get("krxTradingSuspended") is False and detail.get("liquidationTrading") is False
    return True


def book_check(book, market, now, last, cap):
    if book["currency"] != CURRENCY[market] or not -2 <= now-epoch(book["timestamp"]) <= 20:
        return None, "호가 지연"
    ask = min(number(x['price']) for x in book["asks"] if float(x["volume"]) > 0)
    bid = max(number(x['price']) for x in book["bids"] if float(x["volume"]) > 0)
    spread = 200*(ask-bid)/(ask+bid)
    if ask <= bid:
        return None, "호가 겹침"
    if spread > cap:
        return spread, "호가 차이 과다"
    if not bid*.995 <= last <= ask*1.005:
        return spread, "종가와 호가 불일치"
    return spread, ""


def analyse(rows, market, end, start, cfg, levels):
    # The timestamps identify the END of each minute. Ignore open candles.
    bars = {}
    for x in rows:
        ts = epoch(x["timestamp"])
        if not start < ts <= end:
            continue
        if ts % 60 or ts in bars or x['currency'] != CURRENCY[market]:
            raise ValueError
        v = float(x['volume'])
        if not math.isfinite(v) or v < 0:
            raise ValueError
        bars[ts] = (number(x["closePrice"]), v)
    if end not in bars or bars[end][1] <= 0:
        raise ValueError("최근 체결 없음")
    last = bars[end][0]
    changes = {}
    for n in (1,3,5):
        if all(bars.get(end-60*i,(0,0))[1] > 0 for i in range(n+1)):
            changes[str(n)] = 100*(last/bars[end-n*60][0]-1)
    prev = [bars.get(end-i*60,(0,0))[1] for i in range(1,11)]
    base = statistics.median(prev) if min(prev)>0 else None
    multiple = bars[end][1]/base if base else None
    event = None
    if last <= levels.get('low',0):
        event = "하한 도달"
    elif last >= levels.get('high',math.inf):
        event = "상한 도달"
    elif multiple and multiple >= cfg["volume_multiple"]:
        hit = [pct for n,pct in changes.items() if abs(pct)+1e-9 >= cfg["moves_pct"][n]]
        if hit and (min(hit)>0 or max(hit)<0):
            event = "상승 포착" if hit[0]>0 else "하락 포착"
    return dict(price=last, moves=changes, multiple=multiple, event=event, time=end,
                spread=None, note="" if base else "거래량 기준 부족")


def cap_group(m,price,shares):
    value=number(price)*number(shares)
    small,large=(1e12,1e13) if m=='KR' else (2e9,1e10)
    return 'small' if value<small else 'large' if value>=large else 'medium'


def spread_sizes(m,ranked,info,prices,limit):
    """Round robin among liquid movers in each size band. Unknown sizes only fill vacancies."""
    groups={key:[] for key in ('small','medium','large')}
    tags={}
    for symbol in ranked:
        try:
            key=cap_group(m,prices[symbol],info[symbol]['sharesOutstanding'])
        except (ValueError,KeyError,TypeError,OverflowError):
            continue
        tags[symbol]=key
        groups[key].append(symbol)
    selected=[]
    for i in range(limit):
        for band in groups.values():
            if i<len(band):
                selected.append(band[i])
    return list(dict.fromkeys(selected+ranked))[:limit],tags


class Scanner:
    def __init__(self,feed,config,clock=time.time,markets=None):
        self.pool_data={}
        self.markets=tuple(EXCHANGES) if markets is None else tuple(markets)
        self.api, self.cfg, self.clock = feed,config,clock
        self.catalog = {}
        self.windows = {}
        self.recent = {}
        self.pool = concurrent.futures.ThreadPoolExecutor(max_workers=5)

    def calendar(self,market,now):
        day = dt.datetime.fromtimestamp(now,KST if market=="KR" else ET).date().isoformat()
        key = (market,day)
        if key not in self.windows:
            self.windows[key] = session(market,day,self.api.get("market-calendar/"+market,date=day))
        return day,self.windows[key]

    def universe(self,market,day):
        # Keep one session per market.
        if self.catalog.get(market,(None,))[0] != day:
            names = {}
            for exchange in EXCHANGES[market]:
                listing = self.api.get("stocks/all",market=exchange,status='ACTIVE',commonShare='true')
                eligible = {x["symbol"]:x["name"] for x in listing if is_stock(x)}
                if not eligible:
                    raise FeedError("종목 목록 확인 실패")
                names.update(eligible)
            self.catalog[market]=(day,names)
        return self.catalog[market][1]

    def select(self,market,day,names,end,report):
        cfg=self.cfg
        pinned = list(dict.fromkeys(list(cfg["levels"][market])+cfg["watch"][market]))
        if cfg['auto_candidates']==0:
            return pinned
        hist=self.recent.setdefault((market,day),collections.deque(maxlen=6))
        for k in list(self.recent):
            if k[0]==market and k[1]!=day:
                del self.recent[k]
        symbols = list(names)
        chunks = [symbols[i:i+180] for i in range(0,len(symbols),180)]
        def request(batch):
            return self.api.get("prices",symbols=','.join(batch))
        prices={}
        for future in concurrent.futures.as_completed([self.pool.submit(request,b) for b in chunks]):
            try:
                result=future.result()
                for item in result:
                    if not item.get('timestamp') or item.get('currency') != CURRENCY[market]:
                        continue
                    if not -2 <= self.clock()-epoch(item['timestamp']) <= 70:
                        continue
                    if item['symbol'] in names:
                        prices[item['symbol']]=number(item['lastPrice'])
            except FeedError as err:
                report['warning']=str(err)
            except (ValueError,TypeError,KeyError,AttributeError):
                report["warning"]="일부 시세 형식 오류"
        report["fresh"]=len(prices)
        scores={}
        for t,snapshot in hist:
            delay=int((end-t)/60)
            if delay not in (1,3,5):
                continue
            for symbol in prices.keys() & snapshot.keys():
                score=100*abs(prices[symbol]/snapshot[symbol]-1)/cfg["moves_pct"][str(delay)]
                scores[symbol]=max(score,scores.get(symbol,0))
        hist.append((end,prices))
        ranked=sorted(scores,key=lambda s:(-scores[s],s))
        # Bootstrap from current leaders; never treat the rank itself as a signal.
        if not ranked:
            tops=[]
            for kind in ("TOP_GAINERS","TOP_LOSERS"):
                try:
                    data=self.api.get("rankings",marketCountry=market,type=kind,duration="1d",
                                       excludeInvestmentCaution="true",count=50)
                    tops.append([r["symbol"] for r in data["rankings"] if r["symbol"] in prices])
                except FeedError as err:
                    report["warning"]=str(err)
            ranked=[s for i in range(50) for group in tops if i<len(group) for s in [group[i]]]
        ranked=list(dict.fromkeys(ranked+list(prices)))
        movers=[s for s in ranked if s not in pinned][:180]
        self.pool_data[market]=(movers,prices,pinned)
        return pinned+movers

    def inspect(self,market,symbol,end,start):
        page=self.api.get("candles",symbol=symbol,interval="1m",count=18,adjusted="false")
        bounds=self.cfg["levels"][market].get(symbol,{})
        row=analyse(page["candles"],market,end,start,self.cfg,bounds)
        if row["event"]:
            try:
                book=self.api.get("orderbook",symbol=symbol)
                spread,note=book_check(book,market,self.clock(),row["price"],self.cfg["max_spread_pct"])
                row["spread"]=spread
                if note:
                    row.update(event=None,note=note)
            except (ValueError,KeyError,TypeError,AttributeError):
                row.update(event=None,note="호가 확인 불가")
        row.update(symbol=symbol,market=market,pinned=(symbol in self.cfg["watch"][market] or bool(bounds)))
        return row

    def scan(self,now):
        end=int((now-DELAY)//60)*60
        self.api.deadline=time.monotonic()+max(0,end+55-now)
        status={}
        rows=[]
        for market in self.markets:
            rep=status[market]=dict(state="장외",total=0,fresh=0,checked=0,skipped=0,warning="")
            try:
                day,span=self.calendar(market,now)
                if not span:
                    rep["state"]="휴장"
                    continue
                start,stop=span
                if not start <= now < stop:
                    continue
                if end <= start:
                    rep["state"]="첫 분봉 대기"
                    continue
                rep["state"]="정규장"
                names=self.universe(market,day) if self.cfg["auto_candidates"] else {}
                rep["total"]=len(names)
                selected=self.select(market,day,names,end,rep)
                if not selected:
                    raise FeedError("신선한 가격 없음")
                info=self.api.get("stocks",symbols=','.join(selected))
                details={x['symbol']:x for x in info if check_info(x,market)}
                tags={}
                if self.cfg['auto_candidates']:
                    movers,prices,pinned=self.pool_data.pop(market)
                    shortlist,tags=spread_sizes(market,[s for s in movers if s in details],
                                                 details,prices,self.cfg['auto_candidates'])
                    selected=pinned+shortlist
                allowed={s:details[s]['name'] for s in selected if s in details}
                rep['skipped']=sum(s not in allowed for s in selected)
                rep['sizes']={key:sum(tags.get(s)==key for s in selected) for key in ('large','medium','small')}
                jobs=[self.pool.submit(self.inspect,market,s,end,start) for s in selected if s in allowed]
                for job in jobs:
                    try:
                        row=job.result()
                        row['name']=allowed[row['symbol']]
                        row['size']=tags.get(row['symbol'],'')
                        rows.append(row)
                        rep['checked']+=1
                    except FeedError as err:
                        rep["warning"]=str(err)
                        rep["skipped"]+=1
                    except (ValueError,KeyError,TypeError,AttributeError):
                        rep["skipped"]+=1
                if self.clock()>=min(end+60,stop):
                    rows=[x for x in rows if x["market"]!=market]
                    rep.update(state="지연",warning="만료된 점검 폐기")
            except FeedError as err:
                rep.update(state="조회 실패",warning=str(err))
            except Exception:
                rep.update(state="조회 실패",warning="데이터 형식 또는 일정 확인 필요")
        return status,rows
