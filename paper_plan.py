"""Paper research timing, estimates and account-wide usage protection."""
from __future__ import annotations

import datetime as dt
import re
import time

import paper_ai
import paper_insights
import paper_quotes as quotes
import paper_strategy as strategies
import paper_research as research

DEFAULT_FLOOR = 10


def floor(root):
    try:
        value = (root/'reserve-percent').read_text(encoding='ascii').strip()
    except FileNotFoundError:
        return DEFAULT_FLOOR
    except (OSError,ValueError):
        return None
    return int(value) if re.fullmatch(r'(?:[0-9]|[1-9][0-9]|100)',value) else None


def protection(threshold,quota,now):
    if threshold is None:
        return '구독 보호 기준 설정 오류'
    if quota.get('error') or not quota.get('windows') or not 0<=now-quota.get('at',0)<=1200:
        return '구독 잔여량 확인 필요'
    if any(w['reset']<=now for w in quota['windows']):
        return '구독 한도 초기화 확인 필요'
    minimum = min(w['remaining'] for w in quota['windows'])
    if minimum<=threshold:
        return f'잔여 {minimum:g}% · 보호 기준 {threshold}% 이하'
    return ''


class Guard:
    """A successful check is good for one reservation only. Blocked checks never consume attempts."""
    def __init__(self, root, cancel):
        self.root,self.cancel = root,cancel
        self.quota = {}
        self.threshold = None
        self.retry = 0
        self.blocked = ''
        self.login = None

    def check(self):
        self.login = None
        threshold = floor(self.root)
        now = int(time.time())
        if threshold==self.threshold and now<self.retry:
            return False
        self.threshold = threshold
        windows = []
        if threshold is not None:
            try:
                login = paper_ai.login()
                windows = paper_insights.account(login,self.cancel)
            except Exception:
                # Trouble reading usage must not interrupt price-based simulation.
                pass
        now = int(time.time())
        self.quota = dict(at=now,windows=windows,error=not windows)
        self.blocked = protection(threshold,self.quota,now)
        if self.blocked:
            resets = [w['reset'] for w in windows if w['reset']>now]
            self.retry = min([now+300,*resets])
            return False
        self.retry = 0
        if self.cancel.is_set() or floor(self.root)!=threshold:
            return False
        self.login = login
        return True


def eligibility(state, market, now, limits, choice=strategies.BASE):
    """Earliest time allowed by the strategy, independent of exchange calendars."""
    local = dt.datetime.fromtimestamp(now,research.KST)
    asset = state['asset']
    if str(local.date())>state['end']:
        return None,'운용 기간 종료'
    plan = strategies.current(state,choice)
    if plan is None:
        return None,'전략 설정 확인 필요'
    rules = plan['rules']
    if market not in rules['markets']:
        return None,'전략에서 제외한 시장'
    if limits is None:
        return None,'한도 설정 확인 필요'
    if not limits[market]:
        return None,'조사 꺼짐'
    if asset:
        if market!=asset['market']:
            return None,'다른 시장 종목 진행 중'
        if not asset['qty']:
            return None,'매수 체결 대기'
        if asset.get('exit_at'):
            return None,'매도 체결 대기'
    used = state['usage'].get(market,{})
    last = used.get('at',0)
    earliest = last+rules['review' if asset else 'pick']*60
    reason = '재검토 간격 대기' if asset else '조사 간격 대기'
    if asset and earliest<asset['bought']+rules['hold']*60:
        earliest = asset['bought']+rules['hold']*60
        reason = '최소 보유 시간 대기'
    if state['day']==str(local.date()) and (used.get('reviews' if asset else 'picks',0)>=3 or
            used.get('picks',0)+used.get('reviews',0)>=limits[market]):
        tomorrow = dt.datetime.combine(local.date()+dt.timedelta(days=1),dt.time(),research.KST)
        earliest = max(earliest,int(tomorrow.timestamp()))
        reason = '오늘 조사 한도 도달'
    return max(earliest,now),reason if earliest>now else '개장·시세 확인 중'


# Display estimates for this 60-day portfolio. Actual eligibility ALWAYS uses live quotes.is_open.
# KRX regular market / NYSE hours & holidays. Outside this range show a weekday estimate only.
CLOSED = {'KR':{'2026-12-25','2026-12-31','2027-01-01','2027-02-08','2027-02-09'},
          'US':{'2026-12-25','2027-01-01','2027-01-18','2027-02-15'}}


def next_session(market, earliest):
    zone = quotes.ZONES[market]
    start = dt.datetime.fromtimestamp(earliest,zone)
    for offset in range(10):
        d = start.date()+dt.timedelta(days=offset)
        if d.weekday()>=5 or str(d) in CLOSED[market]:
            continue
        if market=='KR':
            opening = dt.time(10 if str(d)=='2027-01-04' else 9)
            close = dt.time(15,30)
        else:
            opening = dt.time(9,30)
            close = dt.time(13 if str(d)=='2026-12-24' else 16)
        candidate = max(start,dt.datetime.combine(d,opening,zone))
        if candidate.time()<close:
            return int(candidate.timestamp())
    return None


def forecast(state, now, limits, *, mode='run', active=None, blocked='', retry=0, choice=strategies.BASE, shared=None):
    def item(m):
        if mode!='run':
            return '운용 종료' if mode=='ended' else '일시정지'
        if active:
            return '조사 중' if m==active else '다른 조사 완료 대기'
        earliest,reason = eligibility(state,m,now,limits,choice)
        if earliest is None:
            return reason
        if shared and shared.get(m,0)>earliest:
            earliest,reason=shared[m],'공동 조사 대기'
        target = next_session(m,earliest)
        if not target:
            return '개장 확인 대기'
        local = dt.datetime.fromtimestamp(target,research.KST)
        if str(local.date())>state['end']:
            return '기간 내 추가 조사 없음'
        if blocked:
            if retry>now and target<=retry:
                return '구독 보호 · '+dt.datetime.fromtimestamp(retry,research.KST).strftime('%H:%M')+' 재확인'
            return '구독 보호 · 조사 보류'
        if target<=now:
            return '정규장·시세 확인 대기'
        if target>earliest and reason!='오늘 조사 한도 도달':
            reason = '정규장 대기'
        return local.strftime('%m/%d %H:%M')+' 이후 · '+reason
    return {m:item(m) for m in quotes.ZONES}
