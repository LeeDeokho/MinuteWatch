"""Versioned local settings for the paper portfolio. No trading, login or network calls."""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import sys
import tempfile
import unicodedata

BASE = dict(id='base', family='base', name='기본 전략', version='1.0', rules=dict(
    markets=['KR','US'], scopes=['large','medium','small'], bases=['실적 개선','가치 회복'],
    allocation=100, reinvest=100, band=5, stopMin=1, stopMax=10, targetMin=1, targetMax=25,
    wait=30, pick=90, review=120, hold=60,
    guide='공시와 독립 기사로 실적 개선이나 가치 회복의 근거를 확인합니다. 저평가된 종목 중 운용 기간 내 확정 일정이 있는 기업을 찾습니다. 근거가 부족하면 관망하고, 보유 중에는 매수 근거가 여전히 유효한지 재검토합니다.'))
BOUNDS = {
    'allocation': (1,100), 'reinvest': (0,100), 'band': (0,5),
    'stopMin': (1,10), 'stopMax': (1,10), 'targetMin': (1,25), 'targetMax': (1,25),
    'wait': (1,30), 'pick': (1,1440), 'review': (1,1440), 'hold': (0,1440),
}
FILE = 'strategies.json'

# Opt-in starter portfolios. All retain the baseline evidence gates and cadence.
STARTERS = [
    ('안정형',dict(allocation=60,reinvest=50,band=2,stopMin=2,stopMax=5,targetMin=4,targetMax=10,
               guide='영업현금흐름과 반복 이익이 안정적이고 부채 부담이 작은 기업을 선호합니다. 실적 변동과 유동성 위험이 크면 관망합니다.')),
    ('공격형',dict(stopMin=5,targetMin=10,bases=['실적 개선'],
               guide='반복 영업이익 성장과 확정된 실적 개선 계기를 우선합니다. 일회성 이익과 기대만으로는 매수하지 않습니다.')),
    ('가치투자형',dict(allocation=90,band=3,stopMin=3,stopMax=8,targetMin=7,targetMax=18,bases=['가치 회복'],
                 guide='과거와 동종사 대비 할인 폭, 현금 창출력, 가치 회복을 뒷받침하는 확정 일정을 검토합니다. 구조적으로 수익성이 훼손된 기업은 제외합니다.')),
]


class Invalid(ValueError):
    pass


def require(condition, message='전략 데이터 형식이 올바르지 않습니다.'):
    if not condition:
        raise Invalid(message)


def label(item):
    return f"{item['name']} v{item['version']}"


def validate(item):
    require(isinstance(item,dict) and item.keys()==BASE.keys())
    name, rules = item['name'], item['rules']
    require(isinstance(name,str) and name==name.strip() and name.isprintable() and 1<=len(name)<=30,
            '전략 이름을 1~30자로 입력하세요.')
    require(isinstance(rules,dict) and rules.keys()-{'slots'}==BASE['rules'].keys())
    require(type(rules.get('slots',1)) is int and 1<=rules.get('slots',1)<=5,'동시 종목 수는 1~5개입니다.')
    for key in ('markets','scopes','bases'):
        values = rules[key]
        require(isinstance(values,list) and values and
                values==[v for v in BASE['rules'][key] if v in values],
                '시장, 종목 규모, 투자 근거를 각각 하나 이상 선택하세요.')
    for k,(low,high) in BOUNDS.items():
        require(type(rules[k]) is int and low<=rules[k]<=high, '매매 조건의 정수 범위를 확인하세요.')
    for k in ('stop','target'):
        require(rules[k+'Min']<=rules[k+'Max'],'손절·익절 범위는 최솟값부터 입력하세요.')
    guide = rules['guide']
    require(isinstance(guide,str) and guide.strip() and len(guide)<=1500 and
            all(c.isprintable() or c=='\n' for c in guide),'투자 지침을 1~1,500자로 입력하세요.')
    if item['id']=='base':
        require(item==BASE,'기본 전략은 변경할 수 없습니다.')
    else:
        require(all(isinstance(item[k],str) and item[k] for k in ('id','family','version')))
    return item


def check_library(lib):
    require(isinstance(lib,dict))
    lib.setdefault('parallel',{})  # Pre-comparison libraries had only a main strategy.
    require(set(lib)=={'revision','items','selected','archived','parallel'})
    require(type(lib['revision']) is int and lib['revision']>=0)
    items, archived = lib['items'],lib['archived']
    require(isinstance(items,list) and items and items[0]==BASE and isinstance(archived,list))
    families, names = {}, set()
    for i,item in enumerate(items):
        validate(item)
        key, family = item['id'],item['family']
        require(key==('base' if not i else f's{i}'))
        if family not in families:
            name = unicodedata.normalize('NFC',item['name']).casefold()
            require(family==key and name not in names,'이미 있는 전략 이름입니다. 다른 이름을 입력하세요.')
            names.add(name)
            families[family] = [item['name'],0]
        title, version = families[family]
        require(title==item['name'] and item['version']==f'1.{version}' and (not i or family!='base'))
        families[family][1] += 1
    require(all(isinstance(k,str) and k in families and k!='base' for k in archived)
            and len(archived)==len(set(archived)))
    require(any(item['id']==lib['selected'] and item['family'] not in archived for item in items),
            '적용 중인 전략은 보관할 수 없습니다. 먼저 다른 전략을 적용하세요.')
    ids = {item['id']:item['family'] for item in items}
    require(isinstance(lib['parallel'],dict))
    for key,enabled in lib['parallel'].items():
        require(key in ids and type(enabled) is bool)
        if enabled:
            require(key!=lib['selected'],'동일한 버전이 이미 운용 중입니다. 비교 운용을 먼저 중지하세요.')
            require(ids[key] not in archived,'비교 중인 버전은 중지한 뒤 보관하세요.')
    return lib


def load(root):
    if root is None:
        return dict(revision=0,items=[BASE],selected='base',archived=[],parallel={})
    try:
        return check_library(json.loads((root/FILE).read_text(encoding='utf-8')))
    except FileNotFoundError:
        return load(None)
    except (OSError,ValueError,RecursionError):
        return None  # Never silently switch strategies on invalid data.


def selected(lib):
    if lib is not None:
        return next(x for x in lib['items'] if x['id']==lib['selected'])


def current(state, choice):
    asset = state['asset']
    return asset.get('strategy',BASE) if asset else choice


def budget(state, item):
    r = item['rules']
    # Only the selected part of cumulative positive realized profit is reusable.
    reserved = (max(0,state['realized'])*(100-r['reinvest'])+99)//100
    available=max(0,state['cash']-reserved)
    slots=r.get('slots',1)
    if slots==1:
        return available*r['allocation']//100
    cost=sum(a.get('cost',0) for a in [state.get('asset'),*state.get('others',[])] if a)
    cap=(available+cost)*r['allocation']//100
    return min(available,cap//slots,max(0,cap-cost))


def edit(lib, request):
    require(isinstance(request,dict) and type(request.get('revision')) is int)
    require(lib['revision']==request['revision'],'목록이 바뀌었습니다. 최신 목록을 확인한 뒤 다시 시도하세요.')
    action = request.get('action')
    source = next((x for x in lib['items'] if x['id']==request.get('id')),None)
    require(source is not None,'원본 전략을 확인하세요.')
    family, key = source['family'],source['id']
    archived = lib['archived'][:]
    items = lib['items'][:]
    chosen = lib['selected']
    parallel = lib['parallel'].copy()
    if action=='starters':
        require(len(items)==1 and not parallel,'초기 전략 목록에서만 예시 전략을 추가할 수 있습니다.')
        for name,changes in STARTERS:
            sid=f's{len(items)}'
            items.append(dict(id=sid,family=sid,name=name,version='1.0',rules=dict(BASE['rules'],**changes)))
            parallel[sid]=True
    elif action in ('copy','save'):
        key = f's{len(items)}'
        if action=='copy':
            family = key
            name = request.get('name')
        else:
            require(family!='base' and family not in archived,'기본 전략이나 보관한 전략은 복제해서 편집하세요.')
            name = source['name']
        version = sum(x['family']==family for x in items)
        items.append(dict(id=key, family=family, name=name, version=f'1.{version}',rules=request.get('rules')))
    elif action=='apply':
        require(family not in archived,'보관함에서 먼저 복원하세요.')
        chosen = key
    elif action=='join':
        require(not parallel.get(key),'이미 비교 운용 중입니다.')
        parallel[key] = True
    elif action=='retire':
        require(parallel.get(key),'비교 운용 중인 버전을 선택하세요.')
        parallel[key] = False
    elif action=='archive':
        require(family!='base' and family not in archived,'기본 전략은 보관할 수 없습니다.')
        archived.append(family)
    elif action=='restore':
        require(family in archived)
        archived.remove(family)
    else:
        raise Invalid('지원하지 않는 요청입니다.')
    result = dict(items=items,selected=chosen,archived=archived,revision=lib['revision']+1,parallel=parallel)
    return check_library(result),key


def command(root,request):
    root.mkdir(mode=0o700,parents=True,exist_ok=True)
    with (root/'strategies.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        lib = load(root)
        require(lib is not None,'저장된 전략을 읽을 수 없습니다. 파일을 확인하세요.')
        if request=={'action':'read'}:
            return dict(library=lib,id=lib['selected'])
        result,key = edit(lib,request)
        with tempfile.NamedTemporaryFile(dir=root,mode='w',encoding='utf-8',delete=False) as tmp:
            path = Path(tmp.name)
            try:
                json.dump(result,tmp,ensure_ascii=False,separators=(',',':'))
                tmp.flush()
                os.fsync(tmp.fileno())
                os.replace(path,root/FILE)
            finally:
                path.unlink(missing_ok=True)
        return dict(library=result,id=key)


if __name__=='__main__':
    os.umask(0o077)
    try:
        result = command(Path.home()/'Library/Application Support/MinuteWatch/Paper',
                         json.loads(sys.stdin.buffer.read(32769)))
    except Invalid as error:
        result = dict(error=str(error))
    except (ValueError,OSError,RecursionError):
        result = dict(error='전략을 저장하지 못했습니다. 입력 내용과 저장 공간을 확인하세요.')
    print(json.dumps(result,ensure_ascii=False))
