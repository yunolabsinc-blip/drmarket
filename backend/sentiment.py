"""시장 심리 지수 (0 = 극도의 공포, 100 = 극도의 탐욕) — 관리자 시험판

지수 일봉만으로 만드는 항목 2개 + 쌓이는 중인 ADR:
  1) 추세: 종가가 125일 이동평균보다 얼마나 위·아래에 있는지
  2) 변동성: 최근 20거래일 하루 등락폭의 표준편차(연율). 클수록 공포
  3) ADR(20거래일): 20일치가 모이면 자동으로 들어감 (70 이하 0점, 130 이상 100점)
1)·2)는 지난 1년(최대 250거래일) 동안의 자기 값과 비교한 백분위로 점수를 매긴다.
"""
import asyncio
import math

import kis_client as kis

_MARKETS = (("kospi", "0001", "코스피"), ("kosdaq", "1001", "코스닥"))
_LOOKBACK = 250   # 백분위 비교 기간(거래일)
_MIN_HIST = 60    # 비교할 값이 이만큼은 있어야 점수를 냄
_HISTORY = 60     # 화면에 보여 줄 최근 일수


def label(score: float | None) -> str:
    if score is None:
        return ""
    if score < 25:
        return "극도의 공포"
    if score < 45:
        return "공포"
    if score <= 55:
        return "중립"
    if score <= 75:
        return "탐욕"
    return "극도의 탐욕"


def _pct_rank(values: list[float], i: int, invert: bool = False) -> float | None:
    """values[i]가 직전 _LOOKBACK개(자기 포함) 중 몇 %에 해당하는지 0~100"""
    win = [v for v in values[max(0, i - _LOOKBACK + 1): i + 1] if v is not None]
    cur = values[i]
    if cur is None or len(win) < _MIN_HIST:
        return None
    below = sum(1 for v in win if v < cur) + 0.5 * (sum(1 for v in win if v == cur) - 1)
    p = below / (len(win) - 1) * 100
    return round(100 - p if invert else p, 1)


def _series(closes: list[float]) -> tuple[list, list]:
    n = len(closes)
    momentum: list[float | None] = [None] * n
    vol: list[float | None] = [None] * n
    rets = [None] + [math.log(closes[i] / closes[i - 1]) for i in range(1, n)]
    for i in range(n):
        if i >= 124:
            ma = sum(closes[i - 124: i + 1]) / 125
            momentum[i] = closes[i] / ma - 1
        if i >= 20:
            r = rets[i - 19: i + 1]
            m = sum(r) / 20
            vol[i] = math.sqrt(sum((x - m) ** 2 for x in r) / 19) * math.sqrt(250)
    return momentum, vol


def _adr_score(adr: float | None) -> float | None:
    if adr is None:
        return None
    return round(min(100, max(0, (adr - 70) / 60 * 100)), 1)


async def _market(code: str, breadth: dict | None) -> dict | None:
    candles = await kis.fetch_daily_chart(code, "D", is_index=True, pages=8)   # 70일 × 8 ≈ 380거래일
    if len(candles) < 125 + _MIN_HIST:
        return None
    closes = [c["c"] for c in candles]
    momentum, vol = _series(closes)
    adr = (breadth or {}).get("adr")
    history = []
    for i in range(max(0, len(candles) - _HISTORY), len(candles)):
        m, v = _pct_rank(momentum, i), _pct_rank(vol, i, invert=True)
        parts = [x for x in (m, v) if x is not None]
        history.append({"date": candles[i]["t"], "score": round(sum(parts) / len(parts), 1) if parts else None})
    last = len(candles) - 1
    m_s, v_s, a_s = _pct_rank(momentum, last), _pct_rank(vol, last, invert=True), _adr_score(adr)
    parts = [x for x in (m_s, v_s, a_s) if x is not None]
    score = round(sum(parts) / len(parts), 1) if parts else None
    return {
        "date": candles[last]["t"], "close": closes[last], "score": score, "label": label(score),
        "parts": [
            {"key": "momentum", "name": "추세 (125일 평균 대비)", "score": m_s,
             "value": f"{momentum[last] * 100:+.1f}%" if momentum[last] is not None else None},
            {"key": "volatility", "name": "변동성 (20일, 연율)", "score": v_s,
             "value": f"{vol[last] * 100:.1f}%" if vol[last] is not None else None},
            {"key": "adr", "name": "ADR (20거래일)", "score": a_s,
             "value": f"{adr:.1f}" if adr is not None else None,
             "pending": None if adr is not None else f"{(breadth or {}).get('days', 0)}/20일 모이는 중"},
        ],
        "history": history,   # 추세·변동성만으로 낸 지난 점수 (ADR은 지난 날짜치가 없어 빠짐)
    }


async def compute() -> dict:
    breadth = await kis.fetch_breadth()
    res = await asyncio.gather(*[_market(code, breadth.get(key)) for key, code, _ in _MARKETS])
    markets = {key: ({"name": name, **r} if r else None) for (key, _, name), r in zip(_MARKETS, res)}
    scores = [m["score"] for m in markets.values() if m and m["score"] is not None]
    total = round(sum(scores) / len(scores), 1) if scores else None
    return {"score": total, "label": label(total), "markets": markets}
