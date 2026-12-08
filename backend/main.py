"""
닥터마켓 백엔드 서버
FastAPI + 한국투자증권 Open API
Railway 배포용
"""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import random
import re
import time
from contextlib import asynccontextmanager
from datetime import datetime

import httpx
from fastapi import BackgroundTasks, FastAPI, WebSocket, WebSocketDisconnect, HTTPException, Query, Request, Header
from pydantic import BaseModel
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse

import kis_client as kis
import market_events
import macro_events
import news
import ranking
import stock_master
import world
import stats
import sentiment

# ──────────────────────────────────────────────
# 로깅
# ──────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-7s  %(name)s — %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("drmarket")

# ──────────────────────────────────────────────
# WebSocket 연결 관리자
# ──────────────────────────────────────────────
class ConnectionManager:
    def __init__(self):
        self.active: list[WebSocket] = []

    async def connect(self, ws: WebSocket):
        await ws.accept()
        self.active.append(ws)
        logger.info("[WS] 클라이언트 연결 (총 %d)", len(self.active))

    def disconnect(self, ws: WebSocket):
        if ws in self.active:
            self.active.remove(ws)
        logger.info("[WS] 클라이언트 해제 (총 %d)", len(self.active))

    async def broadcast(self, message: dict):
        dead = []
        for ws in self.active:
            try:
                await ws.send_json(message)
            except Exception:
                dead.append(ws)
        for ws in dead:
            if ws in self.active:
                self.active.remove(ws)


manager = ConnectionManager()

# 기본 구독 종목 (WebSocket 브로드캐스트용)
DEFAULT_WATCH = [
    "097230","000100","009540","042660","030520","319400",
    "096690","234690","034020","009290","005930","009150",
    "145020","263720","078520","950130","950200","095500",
    "035620","058420","036800","033560","046310","044990",
    "058990","302430","000990","047560","373220","006400",
    "051910","000270","012450","047050","064350","272210",
    "028300","207940","068270","000020",
]

# ──────────────────────────────────────────────
# 백그라운드: 실시간 가격 → 모든 클라이언트에 브로드캐스트
# ──────────────────────────────────────────────
async def _broadcast_loop():
    """KIS 실시간 스트림 → 연결된 모든 WebSocket 클라이언트에 전달"""
    logger.info("[BG] 브로드캐스트 루프 시작")
    async for tick in kis.realtime_price_stream(DEFAULT_WATCH):
        if manager.active:
            await manager.broadcast({"type": "price", "data": tick})


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Vercel 같은 서버리스에서는 상시 실행 루프를 돌릴 수 없으므로 REST 폴링만 사용
    if os.getenv("VERCEL"):
        logger.info("[서버] 서버리스 모드 — 실시간 WebSocket 비활성화 (%s)", kis.KIS_MODE)
        yield
        return
    task = asyncio.create_task(_broadcast_loop())
    logger.info("[서버] 시작 완료 — 모드: %s", kis.KIS_MODE)
    yield
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


# ──────────────────────────────────────────────
# FastAPI 앱
# ──────────────────────────────────────────────
app = FastAPI(
    title="닥터마켓 API",
    description="한국 실시간 주식 정보 서버 (한국투자증권 Open API 연동)",
    version="1.0.0",
    lifespan=lifespan,
)

# CORS
allowed_origins = os.getenv("ALLOWED_ORIGINS", "*").split(",")
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 누구에게나 같은 공용 데이터는 Vercel CDN에 잠깐 저장 (경로 앞부분, 신선 초, 오래돼도 먼저 주는 초)
# — 서버가 잠들어 있어도(콜드 스타트) 첫 화면이 바로 뜨고, 증권사 호출도 줄어든다. 차트는 엔드포인트에서 따로 지정.
_CDN_RULES = [
    ("/api/market/indices", 2, 30),
    ("/api/stock/batch/prices", 1, 10),
    ("/api/ranking/", 5, 60),
    ("/api/market/overview", 10, 120),
    ("/api/news", 120, 1800),
    ("/api/market/calendar", 600, 86400),
    ("/api/stock/", 3, 60),   # /price, /detail, /news, /events, /limit-ups
]
_CDN_LONG = {"/news": (120, 1800), "/events": (600, 86400), "/limit-ups": (3600, 86400)}
_CDN_SKIP = ("/orderbook", "/chart")


# 시세 이용 계약 전까지 사이트 비밀번호를 넣은 사람만 응답 (코스콤: 증권사 API 시세의 외부 표출 금지)
# 앱은 비밀번호로 만든 접속 키를 주소 끝(?k=)에 붙여 보낸다. 주소에 붙여야 CDN 저장분도 키별로 나뉜다
_GATE_HASH = "50843e2dec5ec262b2e4a87247f220a006e12ae27de01d92ea9b1bf6b7376aa9"   # sha256(접속 키)
_GATE_OPEN = ("/api/stats", "/api/feedback", "/api/admin/", "/api/market/calendar")   # 통계·의견·관리자(자체 키)·일정(시세 아님, 매일 예약 호출)은 그대로


@app.middleware("http")
async def access_gate(request: Request, call_next):
    path = request.url.path
    if request.method != "OPTIONS" and path.startswith("/api/") and not path.startswith(_GATE_OPEN):
        k = request.query_params.get("k", "")
        if hashlib.sha256(k.encode()).hexdigest() != _GATE_HASH:
            return JSONResponse({"detail": "접속 권한이 없습니다."}, status_code=403,
                                headers={"Access-Control-Allow-Origin": "*", "Cache-Control": "no-store"})
    return await call_next(request)


@app.middleware("http")
async def cdn_cache(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    # CDN에 저장되는 응답에는 접속 허용(CORS) 표시를 늘 붙인다 — 브라우저가 아닌 곳에서 먼저 받아 간 응답이
    # 표시 없이 저장되면, 그걸 받은 앱 화면이 막혔다 (시장종합·차트가 가끔 "불러오지 못했습니다")
    if request.method == "GET" and allowed_origins == ["*"] and "access-control-allow-origin" not in response.headers:
        response.headers["Access-Control-Allow-Origin"] = "*"
    if request.method != "GET" or response.status_code != 200 or "cdn-cache-control" in response.headers:
        return response
    if path.endswith(_CDN_SKIP):
        return response
    for prefix, fresh, stale in _CDN_RULES:
        if path.startswith(prefix):
            if prefix == "/api/stock/":
                for tail, rule in _CDN_LONG.items():
                    if path.endswith(tail):
                        fresh, stale = rule
            response.headers["CDN-Cache-Control"] = f"public, max-age={fresh}, stale-while-revalidate={stale}"
            if "cache-control" not in response.headers:
                response.headers["Cache-Control"] = "public, max-age=0, must-revalidate"
            break
    return response


# ──────────────────────────────────────────────
# 헬스체크
# ──────────────────────────────────────────────
@app.get("/", include_in_schema=False)
async def root():
    return HTMLResponse("""
<!DOCTYPE html>
<html lang="ko">
<head>
  <meta charset="UTF-8">
  <title>닥터마켓 API</title>
  <style>
    body{font-family:system-ui,sans-serif;max-width:600px;margin:60px auto;padding:20px;color:#2D2318;}
    h1{color:#D97757;} code{background:#FDF0E8;padding:2px 8px;border-radius:4px;font-size:14px;}
    a{color:#D97757;} .tag{background:#D97757;color:#fff;padding:2px 8px;border-radius:4px;font-size:12px;margin-right:6px;}
    ul{line-height:2;}
  </style>
</head>
<body>
  <h1>🩺 닥터마켓 API 서버</h1>
  <p>한국투자증권 Open API 기반 실시간 주식 정보 서버입니다.</p>
  <hr>
  <h3>주요 엔드포인트</h3>
  <ul>
    <li><span class="tag">GET</span><code>/api/market/indices</code> — 시장 지수 (코스피, 코스닥)</li>
    <li><span class="tag">GET</span><code>/api/stock/{code}/price</code> — 종목 현재가</li>
    <li><span class="tag">GET</span><code>/api/stock/{code}/news</code> — 종목 관련 뉴스</li>
    <li><span class="tag">GET</span><code>/api/ranking/amount</code> — 거래대금 상위</li>
    <li><span class="tag">GET</span><code>/api/ranking/change</code> — 상승률 상위</li>
    <li><span class="tag">GET</span><code>/api/ranking/volume</code> — 거래량 상위</li>
    <li><span class="tag">WS</span><code>/ws/prices</code> — 실시간 체결가 스트림</li>
  </ul>
  <p><a href="/docs">📖 Swagger UI (전체 API 문서)</a></p>
  <hr>
  <p style="font-size:12px;color:#9C8878;">
    모드: <strong>""" + kis.KIS_MODE + """</strong> |
    API 키: <strong>""" + ("설정됨 ✅" if kis._is_configured() else "미설정 — 시뮬레이션 모드 ⚠️") + """</strong>
  </p>
</body>
</html>
""")


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "mode": kis.KIS_MODE,
        "api_configured": kis._is_configured(),
        "market": kis.KIS_MARKET,   # UN=KRX+NXT 통합
        "realtime_ws": not os.getenv("VERCEL"),
        "ws_clients": len(manager.active),
        "time": datetime.now().isoformat(),
    }


# ──────────────────────────────────────────────
# 시장 지수
# ──────────────────────────────────────────────
@app.get("/api/market/indices", summary="시장 지수")
async def get_market_indices():
    """
    코스피, 코스닥, 나스닥선물, 나스닥, 다우, 코스피야간선물 지수를 반환합니다.
    - 한투 API 설정 시 코스피·코스닥은 실시간, 해외 지수는 근사 시뮬레이션
    """
    return {"indices": await kis.fetch_market_indices()}


async def _global() -> list[dict]:
    """미국 지수·해외 선물·환율·유가(네이버) + 코스피200 야간선물(한투)"""
    global_, night = await asyncio.gather(world.fetch_world(), kis.fetch_night_futures())
    if not global_:   # 네이버를 못 받으면 한투 해외지수로
        global_ = await kis.fetch_global_indices()
    if night:   # 코스피200 야간선물은 해외 선물 뒤에
        at = next((i + 1 for i, g in enumerate(global_) if g["code"] == "EScv1"), len(global_))
        global_ = [*global_[:at], night, *global_[at:]]
    return global_


@app.get("/api/market/global", summary="해외 지수·야간선물 (빠른 갱신용)")
async def get_market_global():
    """시장종합의 해외 부분만 — 미국 장·야간선물이 열려 있을 때 앱이 3초마다 받는다"""
    return JSONResponse({"global": await _global()}, headers={"Cache-Control": "no-store"})


@app.get("/api/market/overview", summary="시장종합")
async def get_market_overview(background: BackgroundTasks):
    """투자자별 순매수(코스피·코스닥), 코스피 업종별 등락, 미국 주요 지수"""
    async def compute():
        kospi, kosdaq, sec_p, sec_q, global_, breadth = await asyncio.gather(
            kis.fetch_investor_flow("kospi"), kis.fetch_investor_flow("kosdaq"),
            kis.fetch_sectors("kospi"), kis.fetch_sectors("kosdaq"), _global(), kis.fetch_breadth(),
        )
        return {"investors": {"kospi": kospi, "kosdaq": kosdaq},
                "sectors": sec_p, "sectors_by_market": {"kospi": sec_p, "kosdaq": sec_q}, "global": global_,
                "breadth": breadth}
    # 새로 켜진 서버도 다른 서버가 받아 둔 결과를 바로 줌 (1초 넘게 걸리던 첫 응답)
    return await _shared("overview", 10, compute, background)


# ──────────────────────────────────────────────
# 종목 현재가
# ──────────────────────────────────────────────
@app.get("/api/stock/{code}/price", summary="종목 현재가")
async def get_stock_price(code: str):
    """
    6자리 종목 코드로 현재가를 조회합니다.
    예) 005930 = 삼성전자
    """
    return await kis.fetch_stock_price(code)


@app.get("/api/stock/batch/prices", summary="복수 종목 현재가")
async def get_batch_prices(codes: str = Query(..., description="쉼표 구분 종목코드, 예) 005930,000660,028300")):
    """최대 150개 종목 동시 조회"""
    code_list = list(dict.fromkeys(c.strip().lstrip("A") for c in codes.split(",") if c.strip()))[:150]
    return {"stocks": await kis.fetch_batch_prices(code_list), "poll": kis.price_poll_hint()}


@app.get("/api/stock/{code}/detail", summary="종목 상세")
async def get_stock_detail(code: str):
    """현재가와 시가·고가·저가, 52주 고저, 시가총액, PER/PBR"""
    d = await kis.fetch_stock_detail(code)
    if not d:
        raise HTTPException(503, "시세 조회 실패")
    return d


@app.get("/api/stock/{code}/orderbook", summary="호가")
async def get_orderbook(code: str):
    """10단계 매도·매수 호가와 잔량"""
    d = await kis.fetch_orderbook(code)
    if not d:
        raise HTTPException(503, "호가 조회 실패")
    return {**d, "next_ms": kis.poll_hint()}   # 클라이언트 갱신 간격 권장값


@app.get("/api/stock/{code}/investors", summary="투자자별 매매동향")
async def get_stock_investors(code: str, market: str = Query("UN", description="UN 통합 · J KRX · NX 넥스트레이드")):
    """일별 개인·외국인·기관(세부 포함) 순매수 수량·대금"""
    d = await kis.fetch_stock_investors(code, market)
    if d is None:
        raise HTTPException(503, "투자자 동향 조회 실패")
    return d


def _cdn(body: dict, fresh: int, stale: int) -> JSONResponse:
    """Vercel CDN에 잠깐 저장 — 같은 차트를 다시 여는 사람은 서버·증권사 조회 없이 바로 받는다.
    오래된 것은 먼저 주고 뒤에서 새로 받음(stale-while-revalidate). 브라우저는 매번 다시 확인."""
    return JSONResponse(body, headers={
        "Cache-Control": "public, max-age=0, must-revalidate",
        "CDN-Cache-Control": f"public, max-age={fresh}, stale-while-revalidate={stale}",
    })


_refreshing: set[str] = set()


async def _shared(name: str, fresh: int, compute, background: BackgroundTasks, keep: int = 86400, first=None):
    """느린 결과를 서버들끼리 공유(Upstash). 오래됐어도 일단 돌려주고 뒤에서 새로 계산 —
    서버가 새로 켜졌거나 캐시가 지난 뒤에도 사용자는 기다리지 않는다. 처음 한 번만 직접 계산."""
    mem = kis._cache_get(f"shared:{name}", fresh)
    if mem is not None:
        return mem
    rkey = f"drmarket:shared:v1:{name}"

    async def refresh():
        if name in _refreshing:
            return None
        _refreshing.add(name)
        try:
            body = await compute()
            if body:
                kis._cache_set(f"shared:{name}", body)
                await kis._redis("SET", rkey, json.dumps({"at": time.time(), "body": body}, ensure_ascii=False, separators=(",", ":")), "EX", str(keep))
            return body
        finally:
            _refreshing.discard(name)

    raw = await kis._redis("GET", rkey)
    if raw:
        try:
            saved = json.loads(raw)
            if time.time() - saved["at"] < fresh:
                kis._cache_set(f"shared:{name}", saved["body"])
            else:
                background.add_task(refresh)
            return saved["body"]
        except Exception:
            pass
    if first is not None:   # 아무도 받아 둔 적 없으면 가벼운 일부를 먼저 주고 전체는 뒤에서
        background.add_task(refresh)
        return await first()
    body = await refresh()
    return body if body is not None else await compute()


def _market_open() -> bool:
    return ranking._max_age() < 600   # 평일 08:00~20:00


@app.get("/api/stock/{code}/chart/past", summary="종목 지난 거래일 분봉")
async def get_stock_chart_past(background: BackgroundTasks, code: str, period: str = Query("1m", description="1m/3m/5m/10m/30m/60m")):
    n = int(period[:-1]) if period.endswith("m") and period[:-1].isdigit() else 0
    if n not in (1, 3, 5, 10, 30, 60):
        raise HTTPException(400, "분봉은 1, 3, 5, 10, 30, 60분만 지원합니다.")
    past = await kis.fetch_minute_past(code, wait_all=False)
    body = {"period": period, "session": past["session"], "candles": kis.aggregate_minutes(past["rows"], n)}
    if past.get("partial"):   # 가까운 날만 먼저 — 나머지 날은 응답 뒤에 받아 두고 앱이 곧 다시 묻는다
        background.add_task(kis.fetch_minute_past_bg, code)
        return JSONResponse({**body, "partial": True}, headers={"Cache-Control": "no-store"})
    return _cdn(body, 300, 3600) if past["rows"] else JSONResponse(body, headers={"Cache-Control": "no-store"})


@app.get("/api/stock/{code}/chart", summary="종목 차트")
async def get_stock_chart(background: BackgroundTasks, code: str,
                          period: str = Query("D", description="1m/3m/5m/10m/30m/60m (당일 분봉) · D/W/M/Y (일/주/월/년봉)"),
                          quick: bool = Query(False, description="분봉: 처음 열 때 최근 1시간만 먼저")):
    if period.endswith("m") and period[:-1].isdigit():
        n = int(period[:-1])
        if n not in (1, 3, 5, 10, 30, 60):
            raise HTTPException(400, "분봉은 1, 3, 5, 10, 30, 60분만 지원합니다.")
        rows = await kis.fetch_minute_chart(code, quick=quick)
        body = {"period": period, "candles": kis.aggregate_minutes(rows, n)}
        if kis.minute_partial(code):
            background.add_task(kis.fetch_minute_chart, code)   # 나머지 앞부분은 응답 뒤에 채움
            return JSONResponse({**body, "partial": True}, headers={"Cache-Control": "no-store"})
        return _cdn(body, 2, 20) if _market_open() else _cdn(body, 60, 600)
    if period not in ("D", "W", "M", "Y"):
        raise HTTPException(400, "period는 1m/3m/5m/10m/30m/60m 또는 D/W/M/Y 입니다.")
    open_ = _market_open()

    async def compute():
        candles = await kis.fetch_daily_chart(code, period)
        return {"period": period, "candles": candles} if candles else None

    async def first():   # 처음 보는 종목: 최근 구간(일봉 약 100개)만 먼저 — 2.5초 걸리던 첫 차트
        candles = await kis.fetch_daily_chart(code, period, pages=1)
        return {"period": period, "candles": candles, "partial": True}

    # 서버끼리 공유 — 새로 켜진 서버도, 다른 사람이 본 종목은 바로 준다 (마지막 봉은 앱이 실시간 시세로 덧그림)
    body = await _shared(f"chart2:{code}:{period}", 60 if open_ else 600, compute, background,
                         keep=3 * 86400, first=first if quick and period != "Y" else None)
    if not body or not body.get("candles"):
        return {"period": period, "candles": []}
    if body.get("partial"):
        return JSONResponse(body, headers={"Cache-Control": "no-store"})
    return _cdn(body, 20, 120) if open_ else _cdn(body, 300, 3600)


@app.get("/api/world/{code}/chart", summary="해외 지수·선물·환율·유가 차트")
async def get_world_chart(code: str, period: str = Query("D", description="D/W/M/Y (환율·유가는 D만)")):
    """네이버 증권 지연 시세 기준"""
    candles = await world.fetch_world_chart(code, period)
    body = {"period": period, "candles": candles}
    fresh = (3 if period.endswith("m") else 30) if code.startswith("KRW-") else 300   # 비트코인은 24시간 움직임
    return _cdn(body, fresh, 3600) if candles else body


@app.get("/api/index/{code}/chart", summary="지수 차트")
async def get_index_chart(code: str, period: str = Query("D", description="D / W / M / Y")):
    """code: 0001=코스피, 1001=코스닥"""
    body = {"period": period, "candles": await kis.fetch_daily_chart(code, period, is_index=True)}
    if not body["candles"]:
        return body
    return _cdn(body, 20, 120) if _market_open() else _cdn(body, 300, 3600)


# ──────────────────────────────────────────────
# 뉴스
# ──────────────────────────────────────────────
@app.get("/api/stock/{code}/news", summary="종목 뉴스")
async def get_stock_news(background: BackgroundTasks, code: str, name: str = Query("", description="종목명"),
                         count: int = Query(10, ge=1, le=30)):
    """종목명으로 검색한 최신 뉴스 (제목·매체·시각·링크)"""
    async def compute():
        stock_name = name
        if not stock_name:
            d = await kis.fetch_stock_price(code)
            stock_name = d.get("name") or code
        return {"news": await news.stock_news(stock_name, count)}
    return await _shared(f"stocknews:{code}:{count}", 300, compute, background, keep=6 * 3600)


@app.get("/api/news", summary="통합 뉴스")
async def get_market_news(topic: str = Query("market", description="market / feature / global / economy"), count: int = Query(30, ge=1, le=50)):
    """시장 뉴스. 특징주 기사가 없으면(휴장일 등) 증시 뉴스로 대체하고 fallback 으로 알린다"""
    items = await news.market_news(topic, count)
    fallback = None
    if not items and topic == "feature":
        items, fallback = await news.market_news("market", count), "market"
    return {"topic": topic, "fallback": fallback, "news": items}


@app.get("/api/news/themes", summary="테마별 오늘의 주요 기사")
async def get_theme_news(background: BackgroundTasks, ids: str = Query("", description="쉼표 구분 테마 id")):
    id_list = sorted({i.strip() for i in ids.split(",") if i.strip()})
    if len(id_list) <= 3:
        return {"news": await news.theme_news(id_list)}
    # 홈·테마 화면은 늘 같은 테마 묶음을 요청하므로 묶음째 공유
    tag = hashlib.md5(",".join(id_list).encode()).hexdigest()[:12]
    return await _shared(f"themenews:{tag}", 300, lambda: _theme_news(id_list), background, keep=6 * 3600)


async def _theme_news(id_list):
    return {"news": await news.theme_news(id_list)}


@app.get("/api/news/headlines", summary="주요 뉴스")
async def get_headlines(count: int = Query(5, ge=1, le=10)):
    return {"news": await news.headlines(count)}


@app.get("/api/market/calendar", summary="시장 일정")
async def get_calendar(background: BackgroundTasks, days: int = Query(60, ge=7, le=90)):
    """휴장·공모주·배당·주총·무상증자·감자·합병 + 경제지표·금리 결정·실적 발표·만기·주요 행사"""
    return await _shared(f"calendar:{days}:{datetime.now().strftime('%Y%m%d')}", 1800, lambda: _calendar(days), background)


async def _calendar(days: int):
    ksd, macro = await asyncio.gather(market_events.fetch_calendar(days), macro_events.fetch_macro(days))
    order = {"holiday": 0, "rate": 1, "macro": 2, "expiry": 3, "event": 4, "ipo": 5, "listing": 6, "earnings": 7,
             "us_earnings": 8, "ir": 9, "dividend": 10, "bonus": 11, "meeting": 12, "capdec": 13, "merger": 14}
    events = sorted(ksd + macro, key=lambda e: (e["date"], order.get(e["type"], 99), e["title"]))
    return {"events": events}


@app.get("/api/stock/{code}/events", summary="종목 일정")
async def get_stock_events(background: BackgroundTasks, code: str, days: int = Query(90, ge=7, le=180)):
    """배당 기준일·주주총회·무상증자·감자·합병 등 해당 종목의 예정 일정"""
    async def compute():
        return {"events": await market_events.fetch_stock_events(code, days)}
    return await _shared(f"events:{code}:{days}", 3600, compute, background)


@app.get("/api/stock/{code}/limit-ups", summary="상한가 기록")
async def get_limit_ups(background: BackgroundTasks, code: str, years: int = Query(2, ge=1, le=3)):
    """최근 N년 상한가·하한가 마감일"""
    return await _shared(f"limitups:{code}:{years}", 6 * 3600, lambda: market_events.fetch_limit_ups(code, years), background, keep=3 * 86400)


@app.get("/api/stocks", summary="검색용 주식 목록")
async def get_stocks():
    """[[코드, 종목명, 시장(P/Q)], ...] — 신규 상장·폐지·사명 변경 반영 (3시간마다 갱신)"""
    stocks = await stock_master.get_stocks()
    if not stocks:
        raise HTTPException(503, "종목 목록을 불러오지 못했습니다.")
    return JSONResponse(stocks, headers={"Cache-Control": "public, max-age=1800"})


# ──────────────────────────────────────────────
# 랭킹
# ──────────────────────────────────────────────
_warm_at = {"t": 0.0}


async def _warm_popular(rows: list[dict]):
    """거래대금 상위 8종목의 오늘·지난 분봉을 미리 받아 둔다 — 많이 보는 종목은 처음 열어도 바로 뜨게.
    10분에 한 번, 한 종목씩 차례로 (사용자 요청을 밀어내지 않게). 받아 둔 것은 공유 저장소에 남아 다음엔 거의 조회가 없다"""
    if time.time() - _warm_at["t"] < 600:
        return
    _warm_at["t"] = time.time()
    kis.low_priority.set(True)   # 사용자 요청(차트·시세)이 기다리면 양보
    for s in rows[:8]:
        code = s.get("code")
        if not code or not kis.APP_KEY:
            continue
        if kis.price_poll_hint()["all"] > 2000:   # 증권사 한도에 걸린 직후면 이번 차례는 그만
            break
        try:
            await kis.fetch_minute_chart(code)
            await kis.fetch_minute_past(code)
        except Exception as e:
            logger.warning("[warm] %s 실패: %s", code, e)


@app.get("/api/ranking/amount", summary="거래대금 상위")
async def ranking_amount(
    background: BackgroundTasks,
    market: str = Query("all", description="all / kospi / kosdaq"),
):
    """거래대금 기준 상위 종목"""
    if market == "all" and (r := await ranking.get_ranking("amount", background)):
        background.add_task(_warm_popular, r["ranking"])
        return r
    m = "J" if market == "kospi" else ("Q" if market == "kosdaq" else "all")
    return {"ranking": await kis.fetch_volume_rank(m, "amount")}


@app.get("/api/ranking/volume", summary="거래량 상위")
async def ranking_volume(
    background: BackgroundTasks,
    market: str = Query("all", description="all / kospi / kosdaq"),
):
    """거래량 기준 상위 종목"""
    if market == "all" and (r := await ranking.get_ranking("volume", background)):
        return r
    m = "J" if market == "kospi" else ("Q" if market == "kosdaq" else "all")
    return {"ranking": await kis.fetch_volume_rank(m, "volume")}


@app.get("/api/ranking/change", summary="등락률 상위")
async def ranking_change(
    background: BackgroundTasks,
    direction: str = Query("up", description="up (상승률) / down (하락률)"),
):
    """상승률 또는 하락률 기준 상위 종목"""
    if direction not in ("up", "down"):
        raise HTTPException(400, "direction은 'up' 또는 'down'이어야 합니다.")
    if r := await ranking.get_ranking(direction, background):
        return r
    return {"ranking": await kis.fetch_change_rank(direction)}


# ──────────────────────────────────────────────
# WebSocket — 실시간 가격 스트림
# ──────────────────────────────────────────────
@app.websocket("/ws/prices")
async def ws_prices(websocket: WebSocket):
    """
    실시간 체결가 WebSocket 엔드포인트.

    연결 후 서버는 1~2초 간격으로 아래 형식의 JSON을 전송합니다:
    ```json
    {
      "type": "price",
      "data": {
        "code": "005930",
        "price": 70300,
        "change": 1500,
        "change_rate": 2.18,
        "volume": 8120544,
        "trading_value": 571075702200
      }
    }
    ```
    클라이언트에서 메시지 전송:
    ```json
    {"action": "ping"}
    ```
    """
    await manager.connect(websocket)
    await websocket.send_json({
        "type": "status",
        "source": "live" if kis._is_configured() else "demo",
        "mode": kis.KIS_MODE,
    })
    try:
        while True:
            # 클라이언트 핑 수신 (연결 유지)
            try:
                msg = await asyncio.wait_for(websocket.receive_text(), timeout=30)
                if msg:
                    data = json.loads(msg)
                    if data.get("action") == "ping":
                        await websocket.send_json({"type": "pong"})
            except asyncio.TimeoutError:
                pass
            except Exception:
                break
    except WebSocketDisconnect:
        pass
    finally:
        manager.disconnect(websocket)


# ──────────────────────────────────────────────
# 익명 사용 통계 · 의견 보내기
# ──────────────────────────────────────────────
class StatsIn(BaseModel):
    v: str = ""
    pages: dict = {}
    events: dict = {}


class FeedbackIn(BaseModel):
    text: str
    contact: str = ""
    page: str = ""


@app.post("/api/stats", include_in_schema=False)
async def post_stats(body: StatsIn):
    pages = {k: v for k, v in body.pages.items() if isinstance(v, list) and len(v) == 2}
    await stats.record(body.v, pages, body.events)
    return {"ok": True}


@app.post("/api/feedback", summary="의견 보내기")
async def post_feedback(body: FeedbackIn, request: Request):
    ip = request.headers.get("x-forwarded-for", "").split(",")[0].strip() or (request.client.host if request.client else "")
    ok, msg = await stats.add_feedback(body.text, body.contact, body.page, ip)
    if not ok:
        raise HTTPException(400, msg)
    return {"ok": True}


async def _check_admin(request: Request, x_admin_key: str):
    """관리자 비밀번호(숫자 6자리). 대입 공격을 막기 위해 같은 곳에서 5번 틀리면 15분,
    전체 실패가 1시간에 50번을 넘으면 그 시간 동안 관리자 로그인을 막는다."""
    ip = request.headers.get("x-forwarded-for", "").split(",")[0].strip() or (request.client.host if request.client else "")
    locked, msg = await stats.admin_locked(ip)
    if locked:
        raise HTTPException(429, msg)
    key = re.sub(r"\D", "", os.getenv("ADMIN_KEY", ""))
    given = re.sub(r"\D", "", x_admin_key or "")
    if len(key) != 6 or not hmac.compare_digest(given, key):
        left = await stats.admin_fail(ip)
        raise HTTPException(401, f"비밀번호가 올바르지 않습니다. ({left}번 더 틀리면 15분간 잠깁니다)" if left > 0
                            else "비밀번호를 여러 번 틀려 15분간 잠겼습니다.")
    await stats.admin_ok(ip)


@app.get("/api/admin/stats", include_in_schema=False)
async def admin_stats(request: Request, days: int = 14, x_admin_key: str = Header("")):
    await _check_admin(request, x_admin_key)
    return await stats.summary(days)


@app.get("/api/admin/sentiment", include_in_schema=False)
async def admin_sentiment(request: Request, x_admin_key: str = Header("")):
    """시장 심리 지수 시험판 (관리자만) — 공개 전 값이 그럴듯한지 확인용"""
    await _check_admin(request, x_admin_key)
    return JSONResponse(await sentiment.compute(), headers={"Cache-Control": "no-store"})


# ──────────────────────────────────────────────
# 토큰 상태 (디버그용)
# ──────────────────────────────────────────────
@app.get("/api/token/status", include_in_schema=False)
async def token_status():
    import time
    cache = kis._token_cache
    return {
        "mode":       kis.KIS_MODE,
        "configured": kis._is_configured(),
        "has_token":  bool(cache["access_token"]),
        "expires_in": max(0, int(cache["expires_at"] - time.time())),
        "shared_store": bool(kis._REDIS_URL),
        "last_errors": kis.last_errors,
    }


# ──────────────────────────────────────────────
# 엔트리포인트
# ──────────────────────────────────────────────
if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", 8000))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=False, log_level="info")

