"""야후 일봉 보정 공용 함수

장 마감 직후 야후 일봉은 마지막 날 행은 있는데 Close 가 비어 있을 때가 있음.
이걸 ffill 하면 전일 종가가 그날 종가로 둔갑하고(2026-10-29 전 종목 하루 지연 사고),
dropna 만 하면 그 종목만 하루 늦은 값이 됨.
→ 마지막 날 빈 종가는 그 날 하루만 다시 받아 채우고, 그래도 비면 현재가(fast_info.lastPrice), 못 채우면 그 날은 뺀다.

장중에 받으면 오늘 행이 장중 시세로 들어감 (2026-12-02: 05:13 KST 수집 → 12-01 이 마감 47분 전 값).
→ 장 마감(+15분) 전이면 오늘 행은 뺀다 (drop_unclosed). 미국은 뉴욕 시각, 한국은 서울 시각 기준.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf


MARKETS = {  # 시장: (시간대, 마감 + 여유)
    "us": ("America/New_York", time(16, 15)),
    "kr": ("Asia/Seoul", time(15, 45)),
}


def unclosed_day(market="us", now=None):
    """아직 장이 안 끝난 '오늘' 날짜 (끝났으면 None). now 는 시험용"""
    tz, close_t = MARKETS[market]
    n = (now or datetime.now(ZoneInfo("UTC"))).astimezone(ZoneInfo(tz))
    return n.date() if n.time() < close_t else None


def drop_unclosed(obj, market="us", now=None):
    """Series/DataFrame(날짜 index) 에서 장 마감 전인 오늘 행을 뺀다"""
    d = unclosed_day(market, now)
    if d is None or len(obj) == 0:
        return obj
    keep = [pd.Timestamp(i).date() != d for i in obj.index]
    if all(keep):
        return obj
    print(f"⏸ {d} 장 마감 전 → 오늘 시세 제외")
    return obj[keep]


def last_day_close(symbols, day):
    """그 날 하루만 다시 받은 종가 {티커: 값}.
    야후는 여러 날 요청(period=2y 등)에선 마지막 날 종가가 비어도 그 날만 요청하면 값이 나올 때가 있음
    (2026-12-02: 12-01 이 2y 요청 0/474, 하루 요청은 정상). 한 번에 묶어 받아서 CI 에서 요청 수도 적음"""
    if not symbols:
        return {}
    try:
        day = pd.Timestamp(day).normalize()
        raw = yf.download(list(symbols), start=day.strftime("%Y-%m-%d"),
                          end=(day + pd.Timedelta(days=1)).strftime("%Y-%m-%d"),
                          auto_adjust=True, progress=False, group_by="column")
        c = raw["Close"] if isinstance(raw.columns, pd.MultiIndex) else raw[["Close"]].set_axis(list(symbols), axis=1)
        c.index = pd.to_datetime(c.index).tz_localize(None).normalize()
        if day not in c.index:
            return {}
        row = c.loc[day]
        return {k: float(v) for k, v in row.items() if pd.notna(v) and v > 0}
    except Exception as e:
        print(f"  (하루치 다시 받기 실패: {str(e)[:80]})")
        return {}


def last_price(symbol):
    try:
        v = yf.Ticker(symbol).fast_info['lastPrice']
        return float(v) if v and v > 0 else None
    except Exception:
        return None


def fix_last_close(close, symbol, market="us"):
    """한 종목 종가 Series. 장 마감 전인 오늘 행은 빼고, 마지막 값이 비면 현재가로 채우고, 못 채우면 빈 꼬리를 잘라냄"""
    close = drop_unclosed(close, market)
    if close.empty or pd.notna(close.iloc[-1]):
        return close
    close = close.copy()
    p = last_day_close([symbol], close.index[-1]).get(symbol) or last_price(symbol)
    if p is not None:
        close.iloc[-1] = p
        return close
    lv = close.last_valid_index()
    return close.loc[:lv] if lv is not None else close.iloc[0:0]


def fix_last_row(prices, max_workers=8, market="us"):
    """여러 종목 종가 DataFrame(열=티커). 장 마감 전인 오늘 행은 빼고, 마지막 행에서 빈 종목만 현재가로 채움.
    못 채운 종목은 그대로 NaN (각 스크립트가 dropna 로 처리)"""
    prices = drop_unclosed(prices, market)
    if prices.empty:
        return prices
    last = prices.index[-1]
    missing = list(prices.columns[prices.loc[last].isna()])
    if not missing:
        return prices
    prices = prices.copy()
    filled = last_day_close(missing, last)
    print(f"  하루치 다시 받기: {len(filled)}/{len(missing)}개")
    rest = [m for m in missing if m not in filled]
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        filled.update({k: v for k, v in zip(rest, ex.map(last_price, rest))})
    n = 0
    for sym, p in filled.items():
        if p is not None:
            prices.loc[last, sym] = p
            n += 1
    print(f"🩹 마지막 거래일({str(last)[:10]}) 빈 종가 {len(missing)}개 중 {n}개 보정")
    # 절반 넘게 비면 야후가 그날 일봉을 아직 못 만든 것 → 그 날은 통째로 빼고 다음 실행에 맡김
    # (2026-12-02: 12-01 빈 종가 474개, 현재가 보정 0개 → 섹터 RS 계산 IndexError)
    if prices.loc[last].isna().mean() > 0.5:
        print(f"⏸ {str(last)[:10]} 종가 절반 이상 비어 있음 → 그 날 제외")
        prices = prices.iloc[:-1]
    return prices
