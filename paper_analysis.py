"""Read-only checks. Issuer evidence and arithmetic never create or amend a paper order."""
from __future__ import annotations

import datetime as dt
from decimal import Decimal as D, ROUND_HALF_UP
import hashlib
import html
import http.client
import json
import os
import re
import tempfile
import time
from urllib.parse import urlsplit, parse_qs

import paper_quotes as quotes
import paper_research as research


def get(host,path,limit=2_000_000):
    # Fixed providers only. Never follow a redirect supplied in a model's evidence.
    conn=http.client.HTTPSConnection(host,timeout=5)
    try:
        conn.request('GET',path,headers={'User-Agent':'MinuteWatch/1.6 (https://github.com/LeeDeokho/MinuteWatch)'})
        response=conn.getresponse()
        if response.status!=200:
            raise ValueError('HTTP '+str(response.status))
        data=response.read(limit+1)
        if len(data)>limit:
            raise ValueError('자료 크기 초과')
        return data.decode('utf-8',errors='replace')
    finally:
        conn.close()


def naver(m,kind,code,part):
    domain='m.stock.naver.com' if m=='KR' else 'api.stock.naver.com'
    prefix='/api' if m=='KR' else ''
    return json.loads(get(domain,prefix+'/'+kind+'/'+code+'/'+part))


def code_for(m,symbol,venue):
    quotes.instrument(m,symbol,venue)
    return symbol+('.O' if venue=='NASDAQ' else '')


def statement(m,symbol,venue):
    code=code_for(m,symbol,venue)
    basic=naver(m,'stock',code,'basic')
    if basic.get('reutersCode')!=code or basic.get('stockExchangeName')!=venue:
        raise ValueError('기업 코드 불일치')
    doc=naver(m,'stock',code,'finance/annual')
    if m=='KR':
        if doc['itemCode']!=code:
            raise ValueError
        doc=doc['financeInfo']
    elif doc.get('isKrw') is not False or not doc.get('unit','').startswith('USD(백만)'):
        raise ValueError
    cols=[v for v in doc['trTitleList'] if v.get('isConsensus')=='N']
    rows=[]
    for row in doc['rowList']:
        if row['title'] not in ('매출액','영업이익','당기순이익','부채비율','EPS','BPS','EBIT','EBITDA','PER','PBR'):
            continue
        values=[]
        for col in cols:
            val=str((row['columns'].get(col['key']) or {}).get('value','')).replace(',','')
            values.append(val if re.fullmatch(r'-?[0-9]{1,19}(?:[.][0-9]{1,8})?',val) else '')
        if any(values):
            rows.append(dict(title=row['title'],values=values))
    if not rows:
        raise ValueError
    return dict(periods=[v['title'] for v in cols],rows=rows,name=basic['stockName'],
                unit='억원 · 주당 원' if m=='KR' else '백만 USD · 주당 USD')


NUM=r'([0-9]{1,18}(?:[.][0-9]{1,12})?)'


def arithmetic(r):
    # One explicitly declared valuation base per share. Do not evaluate free-form expressions.
    text=r.get('valuation_assumptions','').replace(',','')
    match=re.search(r'\[(PER|PBR|PSR)\s+'+NUM+r'\s+'+NUM+r'\s+'+NUM+r'\]',text)
    if match:
        method=match[1]
        unit,lo,hi=map(D,match.groups()[1:])
    else:
        multiple=re.search(r'(PER|PBR|PSR)\s*'+NUM+r'\s*[~–-]\s*'+NUM+r'\s*배',text)
        if not multiple:
            return dict(status='산식 확인 불가')
        method=multiple[1]
        lo,hi=map(D,multiple.groups()[1:])
        base=re.search({'PER':'EPS','PBR':'BPS','PSR':'SPS'}[method]+r'(?:는|은)?\s*'+NUM+r'(?:달러|원)',text)
        ratio=re.search(r'자본\s*'+NUM+r'(?:달러|원)\s*÷\s*발행주식\s*'+NUM+r'주',text)
        sales=re.search(r'매출\s*'+NUM+r'(?:달러|원)에\s*'+NUM+r'/'+NUM+r'을 곱하고.{0,50}?발행주식\s*'+NUM+r'주',text)
        if base:
            unit=D(base[1])
        elif method=='PBR' and ratio and D(ratio[2]):
            unit=D(ratio[1])/D(ratio[2])
        elif method=='PSR' and sales and D(sales[3])*D(sales[4]):
            unit=D(sales[1])*D(sales[2])/D(sales[3])/D(sales[4])
        else:
            return dict(status='주당 지표 확인 필요')
    if not 0<lo<=hi<=10000 or not 0<unit<10**12:
        return dict(status='산식 범위 오류')
    currency='USD' if r['market']=='US' else 'KRW'
    if r.get('valuation_currency')!=currency:
        return dict(status='통화 불일치')
    tick=D('.01') if currency=='USD' else D(1)
    values=[(unit*factor).quantize(tick,rounding=ROUND_HALF_UP) for factor in (lo,hi)]
    given=[r.get(k,'') for k in ('fair_low','fair_high')]
    valid=all(re.fullmatch(NUM,x) for x in given)
    status='적정가 누락' if not valid else '계산 일치' if list(map(D,given))==values else '계산 불일치'
    return dict(status=status,method=method,unit=str(unit.quantize(D('.000001'))),low=str(lo),high=str(hi),
                computed=list(map(str,values)),given=given,currency=currency)


def filing(r,symbol):
    m=r['market']
    options=[s for s in r.get('sources',[]) if s['kind']=='공시']
    url=r.get('valuation_source') or (options[0]['url'] if options else '')
    if not any(s['url']==url for s in options) or not research.safe_link(url,research.SOURCES[m]):
        return dict(status='대조할 공시 없음')
    parsed=urlsplit(url)
    result=dict(url=url,status='지원하지 않는 공시 주소')
    try:
        if m=='US':
            path=parsed.path
            if (parsed.hostname not in ('www.sec.gov','sec.gov') or parsed.query or
                    not re.fullmatch(r'/Archives/edgar/data/\d{1,10}/\d{18}/[\w-]{1,100}\.html?',path)):
                return result
            body=get('www.sec.gov',path,14_000_000)
            symbols=re.findall(r'''(?is)name=["']dei:TradingSymbol["'][^>]*>(.*?)</ix:nonnumeric>''',body)
            match=any(re.sub('<[^>]*>','',x).strip().upper()==symbol for x in symbols)
        else:
            no=parse_qs(parsed.query).get('rcpNo',[''])[0]
            if (parsed.hostname!='dart.fss.or.kr' or parsed.path!='/dsaf001/main.do'
                    or not re.fullmatch('[0-9]{14}',no)):
                return result
            body=get('dart.fss.or.kr','/dsaf001/main.do?rcpNo='+no)
            match=bool(re.search(r'(?<!\w)'+re.escape(symbol)+r'(?!\w)',body))
            # DART loads the consolidated statement section separately.
            for node in re.split(r'(?=node\d+\s*=\s*\{)',body):
                if '연결 재무제표' not in node and '연결재무제표' not in node:
                    continue
                fields=dict(re.findall(r'''\[["'](dcmNo|eleId|offset|length)["']\]\s*=\s*["'](\d{1,12})["']''',node))
                if len(fields)==4:
                    target='/report/viewer.do?rcpNo='+no+''.join('&'+k+'='+v for k,v in fields.items())+'&dtd=dart3.xsd'
                    body+=' '+get('dart.fss.or.kr',target,6_000_000)
                    break
        if not match:
            return dict(result,status='원문에서 종목 확인 불가')
        plain=' '.join(html.unescape(re.sub(r'<[^>]{1,4000}>',' ',body)).split())
        # Exact quoted evidence, never infer a match merely from the link.
        fragment=re.search('【([^】]{8,140})】',r.get('valuation_assumptions',''))
        if not fragment:
            return dict(result,status='종목 일치 · 대조 문구 없음')
        quote=' '.join(fragment[1].split())
        return dict(result,status='종목·인용 문구 일치' if quote in plain else '종목 일치 · 문구 미확인')
    except (ValueError,OSError,http.client.HTTPException) as err:
        return dict(result,status='원문 미확인'+(' · '+str(err) if re.fullmatch('HTTP [0-9]{3}',str(err)) else ''))


def key(row):
    return hashlib.sha256(json.dumps([row['market'],row['symbol'],row['venue'],row['filing']],
                                     ensure_ascii=False,sort_keys=True).encode()).hexdigest()[:32]


def read(root):
    try:
        data=json.loads((root/'analysis.json').read_text())
        return data if isinstance(data,dict) else {}
    except (OSError,ValueError):
        return {}


def collect(root,rows,cancel):
    results=read(root)
    now=int(time.time())
    cache={}
    for row in rows:
        if cancel.is_set():
            return results
        k=key(row)
        if now-results.get(k,{}).get('at',0)<86400:
            continue
        symbol=row['symbol']
        stock=row['market'],symbol,row['venue']
        if stock not in cache:
            try:
                cache[stock]=statement(*stock)
            except Exception:
                cache[stock]=None
        if cancel.is_set():
            return results
        try:
            proof=filing(row['filing'],symbol)
        except Exception:
            proof=dict(status='공시 대조 실패')
        results[k]=dict(at=now,statement=cache[stock],proof=proof)
        if len(cache)>=8:
            break
    if not cancel.is_set():
        with tempfile.NamedTemporaryFile(mode='w',dir=root,delete=False) as handle:
            json.dump(results,handle,ensure_ascii=False)
        os.replace(handle.name,root/'analysis.json')
    return results
