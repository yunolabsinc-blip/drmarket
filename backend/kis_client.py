"""
한국투자증권 (KIS) Open API 클라이언트
- 토큰 자동 발급/갱신 (24시간)
- 실전투자 / 모의투자 자동 전환
- 실패 시 현실적인 시뮬레이션 데이터 반환
"""

import asyncio
import contextvars
import json
import logging
import os
import time
import random
from datetime import datetime, timedelta
from typing import Any

import httpx
import websockets
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

# ──────────────────────────────────────────────
# 설정
# ──────────────────────────────────────────────
KIS_MODE = os.getenv("KIS_MODE", "paper").lower()          # "real" | "paper"

_cfg = {
    "real": {
        "base_url":  "https://openapi.koreainvestment.com:9443",
        "ws_url":    "wss://openapi.koreainvestment.com:9443",
        "app_key":   os.getenv("KIS_APP_KEY", ""),
        "app_secret": os.getenv("KIS_APP_SECRET", ""),
        "tr_cont": "N",
    },
    "paper": {
        "base_url":  "https://openapivts.koreainvestment.com:29443",
        "ws_url":    "wss://openapivts.koreainvestment.com:29443",
        "app_key":   os.getenv("KIS_PAPER_APP_KEY", ""),
        "app_secret": os.getenv("KIS_PAPER_APP_SECRET", ""),
        "tr_cont": "N",
    },
}

# 시세 범위: UN=KRX+넥스트레이드 통합, J=KRX만, NX=넥스트레이드만
# (순위 API는 통합을 지원하지 않아 항상 KRX 기준)
KIS_MARKET = os.getenv("KIS_MARKET", "UN").upper()
if KIS_MARKET not in ("UN", "J", "NX"):
    KIS_MARKET = "UN"

CFG = _cfg[KIS_MODE]
BASE_URL = CFG["base_url"]
APP_KEY  = CFG["app_key"]
APP_SECRET = CFG["app_secret"]

# ──────────────────────────────────────────────
# 토큰 캐시
# ──────────────────────────────────────────────
_token_cache: dict[str, Any] = {"access_token": None, "expires_at": 0, "approval_key": None}
_token_lock = asyncio.Lock()

# KIS 초당 호출 한도: 실전 20건, 모의 2건 → 여유를 두고 제한
_RATE_PER_SEC = 15 if KIS_MODE == "real" else 2
_rate_lock = asyncio.Lock()
_last_call = 0.0


# 순위 계산처럼 뒤에서 도는 대량 조회는 낮은 우선순위: 사용자 요청(차트·시세)이 기다리고 있으면 양보한다
low_priority = contextvars.ContextVar("kis_low_priority", default=False)
_hi_waiting = 0


async def _throttle():
    global _last_call, _hi_waiting
    low = low_priority.get()
    if low:
        while _hi_waiting:
            await asyncio.sleep(0.02)
    else:
        _hi_waiting += 1
    try:
        async with _rate_lock:
            wait = _last_call + 1 / _RATE_PER_SEC - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            _last_call = time.monotonic()
    finally:
        if not low:
            _hi_waiting -= 1


# 연결 재사용 (호출마다 TLS 연결을 새로 맺지 않도록). 이벤트 루프마다 하나씩
_http: dict[tuple, httpx.AsyncClient] = {}


def _client(verify: bool = True) -> httpx.AsyncClient:
    k = (id(asyncio.get_running_loop()), verify)
    c = _http.get(k)
    if c is None or c.is_closed:
        c = httpx.AsyncClient(timeout=httpx.Timeout(10, connect=3), verify=verify,   # 접속이 안 되면 3초 만에 포기
                              limits=httpx.Limits(max_connections=30, max_keepalive_connections=20))
        _http[k] = c
    return c


# 짧은 응답 캐시 (같은 데이터를 여러 클라이언트가 동시에 요청할 때 KIS 호출 절약)
_resp_cache: dict[str, tuple[float, Any]] = {}
_DOWN_SEC = 20   # KIS 접속 실패 뒤 이만큼은 호출하지 않고 바로 지난 값/빈 값으로 응답
# 최근 KIS 오류 (디버그용, /api/token/status 에 노출)
last_errors: dict[str, str] = {}
# 부하 감지: 최근 호출 한도 초과 시각, 최근 10초간 호가를 본 종목들
_load = {"rate_limited_at": float("-inf"), "hits": [], "down_until": float("-inf")}   # 0이면 막 켜진 서버(monotonic이 작음)를 한도 초과 직후로 오인


def _rate_limited() -> bool:
    """사용자 요청이 최근 10초에 3번 이상 한도에 걸렸을 때만 '혼잡' — 순간적으로 한두 번 걸린 것으로는 늦추지 않는다"""
    now = time.monotonic()
    _load["hits"] = [t for t in _load["hits"] if now - t < 10]
    return len(_load["hits"]) >= 3
_book_watch: dict[str, float] = {}


def poll_hint() -> int:
    """호가 갱신 간격(ms) 권장값. 한도 초과가 났거나 동시에 보는 종목이 많으면 늘린다."""
    now = time.monotonic()
    for c in [c for c, t in _book_watch.items() if now - t > 10]:
        _book_watch.pop(c, None)
    if _rate_limited():
        return 2000
    n = len(_book_watch)
    # 증권사 한도(초당 20회) 중 순위 계산이 ~6회를 쓰므로, 보는 종목이 적을 때만 1초
    return 700 if n <= 3 else 1000 if n <= 6 else 1500 if n <= 10 else 3000 if n <= 20 else 5000 if n <= 40 else 8000


def price_poll_hint() -> dict:
    """시세 갱신 간격(ms) 권장값: 평소 전체 4초·보는 종목 1초, 한도에 자주 걸리는 동안만 조금 늦춘다"""
    # 전체(테마 종목 약 450개 = 증권사 호출 15번)는 4초, 지금 보는 종목은 1초
    if _rate_limited():
        return {"all": 6000, "fast": 2000}
    return {"all": 4000, "fast": 1000}


def _cache_get(key: str, ttl: float):
    hit = _resp_cache.get(key)
    if hit and time.monotonic() - hit[0] < ttl:
        return hit[1]
    return None


def _cache_set(key: str, value: Any):
    _resp_cache[key] = (time.monotonic(), value)

# ──────────────────────────────────────────────
# Mock 데이터 (API 미설정 시 사용)
# ──────────────────────────────────────────────
_MOCK_STOCKS = {
    "005930": {"name": "삼성전자",     "base": 70300,  "market": "KOSPI"},
    "000660": {"name": "SK하이닉스",   "base": 178500, "market": "KOSPI"},
    "373220": {"name": "LG에너지솔루션","base": 412000,"market": "KOSPI"},
    "207940": {"name": "삼성바이오로직스","base":998000,"market":"KOSPI"},
    "028300": {"name": "HLB",          "base": 42350,  "market": "KOSDAQ"},
    "068270": {"name": "셀트리온",     "base": 182500, "market": "KOSPI"},
    "042660": {"name": "한화오션",     "base": 117600, "market": "KOSPI"},
    "012450": {"name": "한화에어로스페이스","base":382000,"market":"KOSPI"},
    "035420": {"name": "네이버",       "base": 198000, "market": "KOSPI"},
    "035720": {"name": "카카오",       "base": 63900,  "market": "KOSPI"},
    "009540": {"name": "HD현대중공업", "base": 480500, "market": "KOSPI"},
    "097230": {"name": "HJ중공업",     "base": 13190,  "market": "KOSPI"},
    "352820": {"name": "하이브",       "base": 198000, "market": "KOSPI"},
    "036800": {"name": "사피엔반도체", "base": 57700,  "market": "KOSDAQ"},
    "950200": {"name": "와이랩",       "base": 12550,  "market": "KOSDAQ"},
    "058990": {"name": "키네마스터",   "base": 7250,   "market": "KOSDAQ"},
    "302430": {"name": "이노뎁",       "base": 16140,  "market": "KOSDAQ"},
}

_MOCK_INDICES = [
    {"name": "코스피",      "value": 2621.45, "change": 18.32,  "changeRate": 0.70,  "flag": "🇰🇷"},
    {"name": "코스닥",      "value": 748.12,  "change": 6.45,   "changeRate": 0.87,  "flag": "🇰🇷"},
    {"name": "코스피야간",  "value": 357.85,  "change": -1.20,  "changeRate": -0.33, "flag": "🌙"},
    {"name": "나스닥선물",  "value": 19842.50,"change": 123.40, "changeRate": 0.63,  "flag": "🇺🇸"},
    {"name": "나스닥",      "value": 19432.10,"change": -45.20, "changeRate": -0.23, "flag": "🇺🇸"},
    {"name": "다우",        "value": 42315.65,"change": 210.80, "changeRate": 0.50,  "flag": "🇺🇸"},
]


def _simulate_price(base: float) -> dict:
    """기준가 기반 시뮬레이션 현재가 생성"""
    ratio = 1 + random.uniform(-0.05, 0.08)
    price = round(base * ratio / 10) * 10 if base >= 1000 else round(base * ratio)
    prev_close = round(base * (1 + random.uniform(-0.03, 0.03)) / 10) * 10 if base >= 1000 else round(base * (1 + random.uniform(-0.03, 0.03)))
    change_rate = round((price - prev_close) / prev_close * 100, 2)
    volume = random.randint(500_000, 15_000_000)
    trading_value = price * volume
    return {
        "price": price,
        "prev_close": prev_close,
        "change": price - prev_close,
        "change_rate": change_rate,
        "volume": volume,
        "trading_value": trading_value,
    }


def _is_configured() -> bool:
    placeholders = ("your_", "change_me", "example")
    values = (APP_KEY.strip().lower(), APP_SECRET.strip().lower())
    return all(
        len(value) > 10 and not any(marker in value for marker in placeholders)
        for value in values
    )


# ──────────────────────────────────────────────
# 인증
# ──────────────────────────────────────────────
# 서버리스에서는 인스턴스가 자주 새로 뜨므로, 공유 저장소(Upstash Redis)가 연결돼 있으면
# 토큰을 거기에 보관해 모든 인스턴스가 같은 토큰을 쓴다. (Vercel Marketplace 연결 시 환경변수 자동 생성)
_REDIS_URL = os.getenv("KV_REST_API_URL") or os.getenv("UPSTASH_REDIS_REST_URL") or ""
_REDIS_TOKEN = os.getenv("KV_REST_API_TOKEN") or os.getenv("UPSTASH_REDIS_REST_TOKEN") or ""
_REDIS_KEY = f"drmarket:kis_token:{KIS_MODE}"
_TOKEN_RETRY_SEC = 20   # 발급 실패 후 재시도 대기 (KIS 토큰 발급은 1분당 1회 제한)


async def _redis(*cmd: str):
    if not (_REDIS_URL and _REDIS_TOKEN):
        return None
    try:
        resp = await _client().post(_REDIS_URL, json=list(cmd), timeout=3,
                                    headers={"Authorization": f"Bearer {_REDIS_TOKEN}"})
        return resp.json().get("result")
    except Exception as e:
        logger.warning("[REDIS] %s 실패: %s", cmd[0], e)
        return None


def _token_valid() -> bool:
    return bool(_token_cache["access_token"]) and time.time() < _token_cache["expires_at"] - 300


async def get_access_token() -> str | None:
    """액세스 토큰: 메모리 → 공유 저장소 → 신규 발급 순으로 확보"""
    if _token_valid():
        return _token_cache["access_token"]

    if not _is_configured():
        logger.warning("[KIS] API 키 미설정 — 시뮬레이션 모드")
        return None

    # 동시 요청이 각자 토큰을 발급받지 않도록 직렬화
    async with _token_lock:
        if _token_valid():
            return _token_cache["access_token"]
        shared = await _redis("GET", _REDIS_KEY)
        if shared:
            try:
                item = json.loads(shared)
                if time.time() < item["expires_at"] - 300:
                    _token_cache.update(access_token=item["token"], expires_at=item["expires_at"])
                    return item["token"]
            except Exception:
                pass
        # 최근 발급 실패 직후면 바로 포기 (요청마다 재시도하며 지연되는 것 방지)
        if time.time() < _token_cache.get("retry_at", 0):
            return None
        token = await _issue_token()
        if token:
            ttl = max(60, int(_token_cache["expires_at"] - time.time()))
            await _redis("SET", _REDIS_KEY,
                         json.dumps({"token": token, "expires_at": _token_cache["expires_at"]}), "EX", str(ttl))
        else:
            _token_cache["retry_at"] = time.time() + _TOKEN_RETRY_SEC
        return token


async def _issue_token() -> str | None:
    now = time.time()
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(
                f"{BASE_URL}/oauth2/tokenP",
                json={
                    "grant_type": "client_credentials",
                    "appkey": APP_KEY,
                    "appsecret": APP_SECRET,
                },
            )
            data = resp.json()
            if "access_token" not in data:
                last_errors["tokenP"] = f"{data.get('error_code', resp.status_code)} {data.get('error_description', '')}"
                logger.error("[KIS] 토큰 발급 실패: %s", last_errors["tokenP"])
                return None
            _token_cache["access_token"] = data["access_token"]
            _token_cache["expires_at"] = now + data.get("expires_in", 86400)
            logger.info("[KIS] 토큰 발급 성공 (%s 모드)", KIS_MODE)
            return _token_cache["access_token"]
    except Exception as e:
        last_errors["tokenP"] = f"{type(e).__name__}: {str(e)[:120]}"
        logger.error("[KIS] 토큰 발급 실패: %s", e)
        return None


async def get_ws_approval_key() -> str | None:
    """WebSocket 실시간 접속 키 발급"""
    if _token_cache["approval_key"]:
        return _token_cache["approval_key"]
    if not _is_configured():
        return None
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(
                f"{BASE_URL}/oauth2/Approval",
                json={"grant_type": "client_credentials", "appkey": APP_KEY, "secretkey": APP_SECRET},
            )
            resp.raise_for_status()
            key = resp.json().get("approval_key")
            _token_cache["approval_key"] = key
            return key
    except Exception as e:
        logger.error("[KIS] WebSocket 키 발급 실패: %s", e)
        return None


def _auth_headers(token: str, tr_id: str, extra: dict | None = None) -> dict:
    h = {
        "Content-Type": "application/json; charset=utf-8",
        "authorization": f"Bearer {token}",
        "appkey": APP_KEY,
        "appsecret": APP_SECRET,
        "tr_id": tr_id,
        "custtype": "P",
    }
    if extra:
        h.update(extra)
    return h


# ──────────────────────────────────────────────
# REST API 호출 헬퍼
# ──────────────────────────────────────────────
async def _get(path: str, params: dict, tr_id: str) -> dict | None:
    # KIS 서버에 접속이 안 되는 동안은 기다리지 않고 바로 포기 (화면이 10초씩 멈추던 문제)
    if time.monotonic() < _load["down_until"]:
        return None
    token = await get_access_token()
    if not token:
        return None
    for attempt in range(2):
        await _throttle()
        try:
            resp = await _client(verify=False).get(
                f"{BASE_URL}{path}",
                params=params,
                headers=_auth_headers(token, tr_id),
            )
            data = resp.json()
        except Exception as e:
            logger.error("[KIS] GET %s 실패: %s %s", path, type(e).__name__, e)
            if isinstance(e, (httpx.ConnectTimeout, httpx.ConnectError)):
                _load["down_until"] = time.monotonic() + _DOWN_SEC
            status = locals().get("resp").status_code if locals().get("resp") is not None else "-"
            last_errors[tr_id] = f"HTTP {status} {type(e).__name__}: {str(e)[:120]}"
            return None
        if data.get("rt_cd") == "0":
            return data
        # EGW00201 = 초당 거래건수 초과 → 잠깐 쉬고 한 번 더
        if data.get("msg_cd") == "EGW00201":
            _load["rate_limited_at"] = time.monotonic()
            if not low_priority.get():   # 뒤에서 도는 대량 조회가 걸린 것은 화면 갱신 속도에 반영하지 않음
                _load["hits"].append(time.monotonic())
            if attempt == 0:
                await asyncio.sleep(1)
                continue
        logger.warning("[KIS] API 오류 %s %s: %s", tr_id, data.get("msg_cd"), data.get("msg1"))
        last_errors[tr_id] = f"{data.get('msg_cd')} {data.get('msg1')}"
        return None
    return None


# ──────────────────────────────────────────────
# 시장 지수
# ──────────────────────────────────────────────
async def fetch_market_indices() -> list[dict]:
    """코스피·코스닥 지수 조회"""
    cached = _cache_get("indices", 3)
    if cached:
        return cached
    token = await get_access_token()
    if not token:
        return _mock_indices()

    results = []
    index_map = [
        ("0001", "코스피",   "🇰🇷"),
        ("1001", "코스닥",   "🇰🇷"),
    ]
    for code, name, flag in index_map:
        data = await _get(
            "/uapi/domestic-stock/v1/quotations/inquire-index-price",
            {"FID_COND_MRKT_DIV_CODE": "U", "FID_INPUT_ISCD": code},
            "FHPUP02100000",
        )
        if data and data.get("output"):
            o = data["output"]
            cur  = float(o.get("bstp_nmix_prpr", 0))
            chg  = round(float(o.get("bstp_nmix_prdy_vrss", 0)), 2)
            rate = round(float(o.get("bstp_nmix_prdy_ctrt", 0)), 2)
            results.append({"name": name, "value": cur, "change": chg, "changeRate": rate, "flag": flag, "source": "live",
                            # 시장 전체 당일 거래대금 (백만원 → 원)
                            "trading_value": int(float(o.get("acml_tr_pbmn", 0) or 0)) * 1_000_000,
                            # 오른·내린·보합 종목 수 (상한가·하한가 포함)
                            "breadth": {"up": _num(o.get("ascn_issu_cnt"), int), "down": _num(o.get("down_issu_cnt"), int),
                                        "flat": _num(o.get("stnr_issu_cnt"), int),
                                        "up_limit": _num(o.get("uplm_issu_cnt"), int), "down_limit": _num(o.get("lslm_issu_cnt"), int)}})

    if any(r.get("source") == "live" for r in results):
        _cache_set("indices", results)
    return results


# ──────────────────────────────────────────────
# 시장 폭: 오른 종목 수 / 내린 종목 수, ADR(20거래일 합계 비율)
# 증권사 자료는 그날 수만 주므로 매일 장중·장 마감 뒤의 수를 공유 저장소에 쌓아 20일치를 만든다
# ──────────────────────────────────────────────
_BREADTH_KEY = "drmarket:breadth"
_breadth_saved = {"at": float("-inf")}


async def _load_breadth() -> dict:
    raw = await _redis("GET", _BREADTH_KEY)
    try:
        return json.loads(raw) if raw else {}
    except Exception:
        return {}


async def record_breadth(indices: list[dict]) -> None:
    """평일 09:00~20:00에 받은 그날 수를 날짜별로 저장 (5분에 한 번). 휴장일에는 전 거래일 수가 그대로 오므로 같은 수면 저장하지 않음"""
    now = datetime.utcnow() + timedelta(hours=9)
    if now.weekday() >= 5 or not (9 <= now.hour < 20) or time.monotonic() - _breadth_saved["at"] < 300:
        return
    live = {i["name"]: i["breadth"] for i in indices if i.get("source") == "live" and i.get("breadth", {}).get("up")}
    if not live:
        return
    _breadth_saved["at"] = time.monotonic()
    today = now.strftime("%Y-%m-%d")
    store = await _load_breadth()
    changed = False
    for name, b in live.items():
        days = store.setdefault(name, {})
        prev = [v for d, v in sorted(days.items()) if d < today]
        row = [b["up"], b["down"], b["flat"]]
        if prev and prev[-1] == row:
            continue
        if days.get(today) != row:
            days[today] = row
            changed = True
        for d in sorted(days)[:-40]:   # 최근 40거래일만
            days.pop(d, None)
    if changed:
        await _redis("SET", _BREADTH_KEY, json.dumps(store, separators=(",", ":")))


async def fetch_breadth() -> dict:
    """시장별 오늘 수와 ADR. ADR = 최근 20거래일 오른 종목 수 합 / 내린 종목 수 합 × 100 (20일이 안 모이면 null)"""
    try:
        indices = await fetch_market_indices()
        await record_breadth(indices)
        store = await _load_breadth()
    except Exception as e:   # 시장종합 전체가 실패하지 않게
        logger.warning("breadth failed: %s", e)
        return {}
    out = {}
    for key, name in (("kospi", "코스피"), ("kosdaq", "코스닥")):
        today = next((i.get("breadth") for i in indices if i.get("name") == name and i.get("source") == "live"), None)
        rows = sorted((store.get(name) or {}).items())[-20:]
        ups, downs = sum(r[1][0] for r in rows), sum(r[1][1] for r in rows)
        out[key] = {
            "today": today,
            "days": len(rows),
            "adr": round(ups / downs * 100, 1) if len(rows) >= 20 and downs else None,
            "history": [{"date": d, "up": v[0], "down": v[1]} for d, v in rows],
        }
    return out


def _mock_index_for(name: str, flag: str) -> dict:
    base_map = {"코스피": (2621.45, 18.32, 0.70), "코스닥": (748.12, 6.45, 0.87)}
    b = base_map.get(name, (1000, 0, 0))
    return {"name": name, "value": round(b[0] + random.uniform(-5, 5), 2), "change": round(b[1] + random.uniform(-1, 1), 2), "changeRate": round(b[2] + random.uniform(-0.1, 0.1), 2), "flag": flag}


def _mock_indices() -> list[dict]:
    results = []
    for idx in _MOCK_INDICES:
        results.append({
            **idx,
            "value":      round(idx["value"] + random.uniform(-idx["value"]*0.005, idx["value"]*0.005), 2),
            "change":     round(idx["change"] + random.uniform(-1, 1), 2),
            "changeRate": round(idx["changeRate"] + random.uniform(-0.1, 0.1), 2),
        })
    return results


# ──────────────────────────────────────────────
# 주식 현재가
# ──────────────────────────────────────────────
async def fetch_stock_price(code: str) -> dict:
    """단일 종목 현재가 조회 (source: live=실제, demo=키 미설정 시뮬레이션, error=조회 실패)"""
    cached = _cache_get(f"price:{code}", 3)
    if cached:
        return cached
    if not _is_configured():
        meta = _MOCK_STOCKS.get(code, {"name": code, "base": 10000, "market": "KOSPI"})
        return {"code": code, "name": meta["name"], "market": meta["market"], "source": "demo",
                **_simulate_price(meta["base"])}

    data = await _get(
        "/uapi/domestic-stock/v1/quotations/inquire-price",
        {"FID_COND_MRKT_DIV_CODE": KIS_MARKET, "FID_INPUT_ISCD": code},
        "FHKST01010100",
    )
    if data and data.get("output"):
        o = data["output"]
        price      = int(o.get("stck_prpr", 0))
        prev_close = int(o.get("stck_sdpr", price))
        change     = int(o.get("prdy_vrss", 0))
        change_rate = float(o.get("prdy_ctrt", 0))
        volume     = int(o.get("acml_vol", 0))
        t_value    = int(o.get("acml_tr_pbmn", 0))
        result = {
            "code": code,
            "source": "live",
            "price": price,
            "prev_close": prev_close,
            "change": change,
            "change_rate": change_rate,
            "volume": volume,
            "trading_value": t_value,
            "open": int(o.get("stck_oprc", 0) or 0),
            "high": int(o.get("stck_hgpr", 0) or 0),
            "low": int(o.get("stck_lwpr", 0) or 0),
        }
        if o.get("hts_kor_isnm"):   # 종목별 시세 응답에는 이름이 비어 오는 때가 많음 → 빈 이름은 보내지 않음 (화면은 종목 목록의 이름을 씀)
            result["name"] = o["hts_kor_isnm"]
        _cache_set(f"price:{code}", result)
        return result

    # 키는 있는데 조회 실패 — 가짜 가격을 만들지 않고 실패로 알림
    return {"code": code, "source": "error", "price": 0}


async def fetch_batch_prices(codes: list[str]) -> list[dict]:
    """
    여러 종목 현재가. 실전 모드는 관심종목 멀티 시세(30종목/1회)로 조회하고,
    실패하거나 모의 모드면 종목별 조회로 대체.
    """
    results: dict[str, dict] = {}
    for c in codes:   # 1초 안에 받은 시세는 그대로 (여러 사람이 같은 종목을 볼 때 호출 절약)
        hit = _cache_get(f"price:{c}", 1)
        if hit:
            results[c] = hit
    if _is_configured() and KIS_MODE == "real":
        todo = [c for c in codes if c not in results]

        async def one(chunk):
            params = {}
            for n, c in enumerate(chunk, 1):
                params[f"FID_COND_MRKT_DIV_CODE_{n}"] = KIS_MARKET
                params[f"FID_INPUT_ISCD_{n}"] = c
            data = await _get("/uapi/domestic-stock/v1/quotations/intstock-multprice", params, "FHKST11300006")
            for o in (data or {}).get("output", []) or []:
                c = o.get("inter_shrn_iscd", "")
                price = int(float(o.get("inter2_prpr", 0) or 0))
                if not c or price <= 0:
                    continue
                prev = price - int(float(o.get("inter2_prdy_vrss", 0) or 0))
                item = {
                    "code": c,
                    "name": o.get("inter_kor_isnm", ""),
                    "source": "live",
                    "price": price,
                    "prev_close": prev,
                    "change": int(float(o.get("inter2_prdy_vrss", 0) or 0)),
                    "change_rate": float(o.get("prdy_ctrt", 0) or 0),
                    "volume": int(float(o.get("acml_vol", 0) or 0)),
                    "trading_value": int(float(o.get("acml_tr_pbmn", 0) or 0)),
                    "open": int(float(o.get("inter2_oprc", 0) or 0)),
                    "high": int(float(o.get("inter2_hgpr", 0) or 0)),
                    "low": int(float(o.get("inter2_lwpr", 0) or 0)),
                }
                _cache_set(f"price:{c}", item)
                results[c] = item

        # 30종목씩 나눈 묶음을 동시에 조회
        await asyncio.gather(*[one(todo[k:k + 30]) for k in range(0, len(todo), 30)])

    # 묶음 조회가 한도에 걸려 빠진 종목: 종목별로 다시 부르면(묶음 하나에 30번) 한도에 더 걸려 전체가 느려지므로
    # 2분 안에 받은 마지막 시세를 그대로 쓰고, 한 번도 받은 적 없는 종목만 최대 5개 종목별로 조회
    missing = [c for c in codes if c not in results]
    retry = []
    for c in missing:
        last = _resp_cache.get(f"price_last:{c}")
        if last and time.monotonic() - last[0] < 120:
            results[c] = {**last[1], "stale": True}
        elif len(retry) < 5:
            retry.append(c)
        else:
            results[c] = {"code": c, "source": "error", "price": 0}
    for item in await asyncio.gather(*[fetch_stock_price(c) for c in retry]):
        results[item["code"]] = item
    for c in codes:
        item = results[c]
        if item.get("source") == "live" and not item.get("stale"):
            _resp_cache[f"price_last:{c}"] = (time.monotonic(), item)
    return [results[c] for c in codes]


# ──────────────────────────────────────────────
# 거래대금/거래량/상승률 순위
# ──────────────────────────────────────────────
async def fetch_volume_rank(market: str = "J", sort: str = "amount") -> list[dict]:
    """
    거래대금(amount) / 거래량(volume) 상위 종목
    market: J=KOSPI, Q=KOSDAQ, 전체=''
    """
    # FID_INPUT_ISCD: 0000=전체, 0001=KOSPI, 1001=KOSDAQ
    mrkt_code = "0001" if market == "J" else ("1001" if market == "Q" else "0000")
    # FID_BLNG_CLS_CODE: 0=평균거래량, 3=거래금액순
    blng_code = "3" if sort == "amount" else "0"
    cache_key = f"vrank:{mrkt_code}:{blng_code}"
    cached = _cache_get(cache_key, 10)
    if cached:
        return cached
    if not _is_configured():
        return _mock_ranking("amount" if sort == "amount" else "volume")

    data = await _get(
        "/uapi/domestic-stock/v1/quotations/volume-rank",
        {
            "FID_COND_MRKT_DIV_CODE": "J",
            "FID_COND_SCR_DIV_CODE":  "20171",
            "FID_INPUT_ISCD":         mrkt_code,
            "FID_DIV_CLS_CODE":       "0",
            "FID_BLNG_CLS_CODE":      blng_code,
            "FID_TRGT_CLS_CODE":      "111111111",
            "FID_TRGT_EXLS_CLS_CODE": "0000000000",
            "FID_INPUT_PRICE_1":      "0",
            "FID_INPUT_PRICE_2":      "0",
            "FID_VOL_CNT":            "0",
            "FID_INPUT_DATE_1":       "",
        },
        "FHPST01710000",
    )

    if data and data.get("output"):
        rows = []
        for i, o in enumerate(data["output"][:20], 1):
            price = int(o.get("stck_prpr", 0))
            prev  = price - int(o.get("prdy_vrss", 0))
            rows.append({
                "rank":         i,
                "code":         o.get("mksc_shrn_iscd", ""),
                "name":         o.get("hts_kor_isnm", ""),
                "source":       "live",
                "market":       "KOSPI" if o.get("bstp_kor_isnm","").startswith("코스피") else "KOSDAQ",
                "price":        price,
                "prev_close":   prev,
                "change":       price - prev,
                "change_rate":  float(o.get("prdy_ctrt", 0)),
                "volume":       int(o.get("acml_vol", 0)),
                "trading_value": int(o.get("acml_tr_pbmn", 0)),
            })
        _cache_set(cache_key, rows)
        return rows

    return []


async def fetch_change_rank(direction: str = "up") -> list[dict]:
    """상승률(up) / 하락률(down) 상위 종목"""
    cache_key = f"crank:{direction}"
    cached = _cache_get(cache_key, 10)
    if cached:
        return cached
    if not _is_configured():
        return _mock_ranking("change_up" if direction == "up" else "change_down")

    data = await _get(
        "/uapi/domestic-stock/v1/ranking/fluctuation",
        {
            "FID_COND_MRKT_DIV_CODE": "J",
            "FID_COND_SCR_DIV_CODE":  "20170",
            "FID_INPUT_ISCD":         "0000",
            "FID_RANK_SORT_CLS_CODE": "0" if direction == "up" else "1",
            "FID_INPUT_CNT_1":        "0",
            "FID_PRC_CLS_CODE":       "1",   # 0=저가(고가) 대비, 1=전일 종가 대비 → 일반적인 등락률
            "FID_INPUT_PRICE_1":      "",
            "FID_INPUT_PRICE_2":      "",
            "FID_VOL_CNT":            "",
            "FID_TRGT_CLS_CODE":      "0",
            "FID_TRGT_EXLS_CLS_CODE": "0",
            "FID_DIV_CLS_CODE":       "0",
            "FID_RSFL_RATE1":         "",
            "FID_RSFL_RATE2":         "",
        },
        "FHPST01700000",
    )

    if data and data.get("output"):
        rows = []
        for i, o in enumerate(data["output"][:20], 1):
            price = int(o.get("stck_prpr", 0))
            prev  = price - int(o.get("prdy_vrss", 0))
            rows.append({
                "rank":         i,
                "code":         o.get("stck_shrn_iscd", "") or o.get("mksc_shrn_iscd", ""),
                "name":         o.get("hts_kor_isnm", ""),
                "source":       "live",
                "market":       "KOSDAQ" if o.get("mksc_shrn_iscd","").startswith("9") else "KOSPI",
                "price":        price,
                "prev_close":   prev,
                "change":       price - prev,
                "change_rate":  float(o.get("prdy_ctrt", 0)),
                "volume":       int(o.get("acml_vol", 0)),
                "trading_value": int(o.get("acml_tr_pbmn", 0)),
            })
        # 감자·거래재개 등으로 반대 방향 종목이 섞여 나오는 경우 제외
        rows = [r for r in rows if (r["change_rate"] > 0) == (direction == "up")]
        rows.sort(key=lambda r: r["change_rate"], reverse=(direction == "up"))
        for i, r in enumerate(rows, 1):
            r["rank"] = i
        _cache_set(cache_key, rows)
        return rows

    last_errors["FHPST01700000"] = "빈 응답" if data else last_errors.get("FHPST01700000", "응답 없음")
    return []


# ──────────────────────────────────────────────
# Mock 랭킹 데이터
# ──────────────────────────────────────────────
_MOCK_RANK_BASE = [
    ("005930", "삼성전자",      "KOSPI",  70300),
    ("042660", "한화오션",      "KOSPI",  117600),
    ("373220", "LG에너지솔루션","KOSPI",  412000),
    ("234690", "네이처셀",      "KOSDAQ", 20200),
    ("012450", "한화에어로스페이스","KOSPI",382000),
    ("352820", "하이브",        "KOSPI",  198000),
    ("028300", "HLB",           "KOSDAQ", 42350),
    ("030520", "아이티켐",      "KOSDAQ", 31950),
    ("068270", "셀트리온",      "KOSPI",  182500),
    ("036800", "사피엔반도체",  "KOSDAQ", 57700),
    ("097230", "HJ중공업",      "KOSPI",  13190),
    ("950200", "와이랩",        "KOSDAQ", 12550),
    ("058990", "키네마스터",    "KOSDAQ", 7250),
    ("302430", "이노뎁",        "KOSDAQ", 16140),
    ("009540", "HD현대중공업",  "KOSPI",  480500),
]


def _mock_ranking(sort_key: str) -> list[dict]:
    rows = []
    for i, (code, name, market, base) in enumerate(_MOCK_RANK_BASE):
        sim = _simulate_price(base)
        rows.append({
            "rank": i + 1,
            "code": code,
            "name": name,
            "market": market,
            **sim,
        })

    if sort_key == "amount":
        rows.sort(key=lambda x: x["trading_value"], reverse=True)
    elif sort_key == "volume":
        rows.sort(key=lambda x: x["volume"], reverse=True)
    elif sort_key == "change_up":
        rows.sort(key=lambda x: x["change_rate"], reverse=True)
    elif sort_key == "change_down":
        rows.sort(key=lambda x: x["change_rate"])

    for i, r in enumerate(rows):
        r["rank"] = i + 1
    return rows[:15]


# ──────────────────────────────────────────────
# 뉴스 (네이버 검색 API)
# ──────────────────────────────────────────────
async def fetch_stock_news(stock_name: str, count: int = 5) -> list[dict]:
    client_id     = os.getenv("NAVER_CLIENT_ID", "")
    client_secret = os.getenv("NAVER_CLIENT_SECRET", "")

    if not (client_id and client_secret):
        return []

    try:
        async with httpx.AsyncClient(timeout=8) as client:
            resp = await client.get(
                "https://openapi.naver.com/v1/search/news.json",
                params={"query": f"{stock_name} 주가", "display": count, "sort": "date"},
                headers={"X-Naver-Client-Id": client_id, "X-Naver-Client-Secret": client_secret},
            )
            resp.raise_for_status()
            items = resp.json().get("items", [])
            return [
                {
                    "title":   _strip_html(item.get("title", "")),
                    "source":  item.get("originallink", ""),
                    "link":    item.get("link", "") or item.get("originallink", ""),
                    "time":    item.get("pubDate", ""),
                    "tag":     "뉴스",
                }
                for item in items
            ]
    except Exception as e:
        logger.warning("[NAVER] 뉴스 조회 실패: %s", e)
        return []


def _strip_html(text: str) -> str:
    import re
    return re.sub(r"<[^>]+>", "", text).replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"')


def _mock_news(name: str) -> list[dict]:
    now = datetime.now()
    templates = [
        f"{name}, 외국인 순매수 유입에 강세",
        f"[특징주] {name} 52주 신고가 경신",
        f"{name} 관련 테마주 동반 상승 주목",
        f"증권가 '{name} 목표주가 상향'…매수의견 유지",
        f"{name}, 2분기 실적 기대감에 선반영 매수",
    ]
    return [
        {"title": t, "source": "", "time": (now - timedelta(minutes=i*15)).strftime("%H:%M"), "tag": "뉴스"}
        for i, t in enumerate(templates)
    ]


# ──────────────────────────────────────────────
# WebSocket 실시간 시세 스트림 (제너레이터)
# ──────────────────────────────────────────────
async def realtime_price_stream(codes: list[str]):
    """
    구독 종목의 실시간 체결가를 비동기 제너레이터로 산출.
    - KIS WebSocket 연결 성공 시 실제 데이터
    - 실패 시 시뮬레이션 데이터 (1.5초 간격)
    """
    approval_key = await get_ws_approval_key()

    if not approval_key:
        logger.info("[WS] 시뮬레이션 스트림 시작 (%d 종목)", len(codes))
        while True:
            for code in codes:
                meta = _MOCK_STOCKS.get(code, {"name": code, "base": 10000})
                sim  = _simulate_price(meta["base"])
                yield {"code": code, "name": meta.get("name", code), "source": "demo", **sim}
            await asyncio.sleep(1.5)
        return

    # ── KIS WebSocket 연결 ──
    ws_url = CFG["ws_url"] + "/tryitout/H0STCNT0"
    logger.info("[WS] KIS 실시간 연결: %s", ws_url)

    while True:
        try:
            async with websockets.connect(ws_url, ping_interval=30) as ws:
                # 종목 구독
                for code in codes:
                    sub_msg = json.dumps({
                        "header": {
                            "approval_key": approval_key,
                            "custtype":     "P",
                            "tr_type":      "1",   # 1=등록
                            "content-type": "utf-8",
                        },
                        "body": {
                            "input": {"tr_id": "H0STCNT0", "tr_key": code}
                        },
                    })
                    await ws.send(sub_msg)

                async for raw in ws:
                    try:
                        # KIS는 '|' 구분 pipe 포맷
                        if raw.startswith("{"):
                            continue  # 시스템 메시지 무시
                        parts = raw.split("|")
                        if len(parts) < 4:
                            continue
                        tr_id = parts[1]
                        if tr_id != "H0STCNT0":
                            continue
                        fields = parts[3].split("^")
                        code   = fields[0]
                        price  = int(fields[2])
                        prev   = int(fields[9]) if len(fields) > 9 else price
                        rate   = float(fields[5]) if len(fields) > 5 else 0.0
                        vol    = int(fields[8]) if len(fields) > 8 else 0
                        yield {
                            "code":        code,
                            "source":      "live",
                            "price":       price,
                            "prev_close":  prev,
                            "change":      price - prev,
                            "change_rate": rate,
                            "volume":      vol,
                        }
                    except Exception:
                        continue

        except Exception as e:
            logger.error("[WS] 연결 오류: %s — 5초 후 재연결", e)
            await asyncio.sleep(5)


# ──────────────────────────────────────────────
# 종목 상세 · 차트 (실데이터)
# ──────────────────────────────────────────────
def _num(v, cast=float):
    try:
        return cast(float(v))
    except (TypeError, ValueError):
        return cast(0)


async def fetch_stock_detail(code: str) -> dict | None:
    """현재가 + 시가/고가/저가, 52주 고저, 시가총액, PER/PBR 등"""
    cached = _cache_get(f"detail:{code}", 5)
    if cached:
        return cached
    data = await _get(
        "/uapi/domestic-stock/v1/quotations/inquire-price",
        {"FID_COND_MRKT_DIV_CODE": KIS_MARKET, "FID_INPUT_ISCD": code},
        "FHKST01010100",
    )
    if not data or not data.get("output"):
        last = _resp_cache.get(f"detail_last:{code}")
        if last and time.monotonic() - last[0] < 300:
            return {**last[1], "stale": True}
        return None
    o = data["output"]
    result = {
        "code": code,
        "source": "live",
        "price": _num(o.get("stck_prpr"), int),
        "change": _num(o.get("prdy_vrss"), int),
        "change_rate": _num(o.get("prdy_ctrt")),
        "open": _num(o.get("stck_oprc"), int),
        "high": _num(o.get("stck_hgpr"), int),
        "low": _num(o.get("stck_lwpr"), int),
        "prev_close": _num(o.get("stck_sdpr"), int),
        "upper_limit": _num(o.get("stck_mxpr"), int),
        "lower_limit": _num(o.get("stck_llam"), int),
        "volume": _num(o.get("acml_vol"), int),
        "trading_value": _num(o.get("acml_tr_pbmn"), int),
        "market_cap": _num(o.get("hts_avls"), int) * 100_000_000,   # 억원 → 원
        "per": _num(o.get("per")),
        "pbr": _num(o.get("pbr")),
        "eps": _num(o.get("eps")),
        "w52_high": _num(o.get("w52_hgpr"), int),
        "w52_low": _num(o.get("w52_lwpr"), int),
        "foreign_ratio": _num(o.get("hts_frgn_ehrt")),
        "sector": o.get("bstp_kor_isnm", ""),
    }
    _cache_set(f"detail:{code}", result)
    _resp_cache[f"detail_last:{code}"] = (time.monotonic(), result)
    return result


# 기간별 조회 범위: (한 번에 요청할 일수, 페이지 수). KIS는 1회 최대 100봉.
_CHART_SPAN = {"D": (140, 3), "W": (700, 3), "M": (3000, 2), "Y": (36500, 1)}


async def fetch_daily_chart(code: str, period: str = "D", is_index: bool = False, pages: int | None = None) -> list[dict]:
    """일(D)/주(W)/월(M)/년(Y)봉. 여러 구간을 동시에 받아 이어 붙인다 (일봉 약 300개, 주봉 약 6년, 월봉 약 16년)"""
    period = period if period in _CHART_SPAN else "D"
    span_days, default_pages = _CHART_SPAN[period]
    if is_index and period != "Y":   # 지수는 한 번에 50봉까지만 줘서 구간을 반으로 (안 그러면 몇 달씩 비었음)
        span_days, default_pages = span_days // 2, default_pages * 2
    pages = pages or default_pages
    key = f"chart2:{'U' if is_index else KIS_MARKET}:{code}:{period}:{pages}"
    cached = _cache_get(key, 60)
    if cached:
        return cached
    if is_index:
        path, tr = "/uapi/domestic-stock/v1/quotations/inquire-daily-indexchartprice", "FHKUP03500100"
        f = ("bstp_nmix_oprc", "bstp_nmix_hgpr", "bstp_nmix_lwpr", "bstp_nmix_prpr")
    else:
        path, tr = "/uapi/domestic-stock/v1/quotations/inquire-daily-itemchartprice", "FHKST03010100"
        f = ("stck_oprc", "stck_hgpr", "stck_lwpr", "stck_clpr")

    async def page(n: int):
        end = datetime.now() - timedelta(days=span_days * n)
        start = end - timedelta(days=span_days)
        params = {
            "FID_COND_MRKT_DIV_CODE": "U" if is_index else KIS_MARKET,
            "FID_INPUT_ISCD": code,
            "FID_INPUT_DATE_1": start.strftime("%Y%m%d"),
            "FID_INPUT_DATE_2": end.strftime("%Y%m%d"),
            "FID_PERIOD_DIV_CODE": period,
        }
        if not is_index:
            params["FID_ORG_ADJ_PRC"] = "0"   # 수정주가
        data = await _get(path, params, tr)
        if data is None:   # 실패하면 한 번 더 (빈 구간과 실패를 구분 — 실패한 채로 이어 붙이면 중간이 비어 저장됨)
            await asyncio.sleep(0.5)
            data = await _get(path, params, tr)
        return None if data is None else (data.get("output2", []) or [])

    outs = await asyncio.gather(*[page(n) for n in range(pages)])
    if any(out is None for out in outs):
        return []   # 일부 구간이 빠진 차트는 주지도 저장하지도 않음 (앞서 저장된 차트가 그대로 쓰임)
    seen: dict[str, dict] = {}
    for out in outs:
        for o in out:
            d = o.get("stck_bsop_date")
            if not d or _num(o.get(f[3])) <= 0:
                continue
            seen[d] = {
                "t": f"{d[:4]}-{d[4:6]}-{d[6:]}",
                "o": _num(o.get(f[0])), "h": _num(o.get(f[1])),
                "l": _num(o.get(f[2])), "c": _num(o.get(f[3])),
                "v": _num(o.get("acml_vol"), int),
                "a": _num(o.get("acml_tr_pbmn"), int),   # 거래대금(원)
                "s": o.get("prdy_vrss_sign", ""),   # 1=상한, 2=상승, 3=보합, 4=하한, 5=하락
            }
    rows = [seen[k] for k in sorted(seen)]   # 오래된 → 최신
    if rows:
        _cache_set(key, rows)
    return rows


def aggregate_minutes(rows: list[dict], n: int) -> list[dict]:
    """1분봉 → n분봉 (장 시작 시각 기준으로 n분 단위 묶음). 지난 날 분봉은 t 앞에 날짜가 붙는다("11/06 09:00")"""
    if n <= 1 or not rows:
        return rows
    out: list[dict] = []
    for r in rows:
        day, hm = r["t"][:-5], r["t"][-5:]
        hh, mm = int(hm[:2]), int(hm[3:5])
        bucket = (day, (hh * 60 + mm) // n)
        if out and out[-1]["_b"] == bucket:
            cur = out[-1]
            cur["h"] = max(cur["h"], r["h"])
            cur["l"] = min(cur["l"], r["l"])
            cur["c"] = r["c"]
            cur["v"] += r["v"]
        else:
            start = bucket[1] * n
            out.append({"_b": bucket, "t": f"{day}{start // 60:02d}:{start % 60:02d}", **{k: r[k] for k in ("o", "h", "l", "c", "v")}})
    for r in out:
        del r["_b"]
    return out


_minute_locks: dict[str, asyncio.Lock] = {}
QUICK_WINDOWS = 2   # 처음 열 때 먼저 보내는 최근 구간 수 (30분 × 2 = 1시간 — 나머지는 바로 이어 채움)


def _windows(top: datetime, start_t: datetime, stop_t: datetime | None = None) -> list[str]:
    """top 시각부터 30분씩 거슬러 올라가는 조회 끝 시각들 (장 시작까지, 또는 stop_t를 덮을 때까지)"""
    out = []
    t = top
    while t >= start_t:   # 장 시작 봉(08:00)까지 포함
        out.append(t.strftime("%H%M%S"))
        if stop_t is not None and t - timedelta(minutes=29) <= stop_t:   # 1회 30개 = 30분
            break
        t -= timedelta(minutes=30)
    return out


def minute_partial(code: str) -> bool:
    """오늘 분봉을 아직 최근 1시간치만 받아 둔 상태인지"""
    for k, (_, v) in list(_resp_cache.items()):
        if k.startswith(f"minute_full:{code}:") and isinstance(v, dict):
            return bool(v.get("from"))
    return False


async def fetch_minute_chart(code: str, quick: bool = False) -> list[dict]:
    """당일 1분봉. KIS는 1회 30개씩이라 30분 간격 구간을 동시에 조회해 이어 붙인다.
    quick=True면 처음 열 때 최근 1시간만 먼저 받고(조회 2회), 나머지는 다음 호출(응답 뒤 백그라운드)에서 채운다."""
    key = f"minute:{code}"
    cached = _cache_get(key, 5)
    if cached:
        return cached
    lock = _minute_locks.setdefault(code, asyncio.Lock())
    async with lock:   # 같은 종목을 동시에 여러 번 받지 않도록
        cached = _cache_get(key, 5)
        if cached:
            return cached
        return await _fetch_minute(code, key, quick)


async def _no_nxt(code: str) -> bool:
    """넥스트레이드에서 거래되지 않는 종목으로 확인된 적이 있는지 (공유 저장소, 7일)"""
    hit = _cache_get(f"nonxt:{code}", 600)
    if hit is not None:
        return hit["v"]
    v = bool(await _redis("GET", f"drmarket:nonxt:{code}"))
    _cache_set(f"nonxt:{code}", {"v": v})
    return v


async def _mark_no_nxt(code: str):
    _cache_set(f"nonxt:{code}", {"v": True})
    await _redis("SET", f"drmarket:nonxt:{code}", "1", "EX", str(7 * 86400))


def _premarket_dead(rows_by_hour: dict, now_hour: str) -> bool:
    """정규장이 시작됐는데 프리마켓(08:00~08:50) 통합 분봉이 전부 거래량 0 → 넥스트레이드 미거래 종목으로 본다"""
    if now_hour < "090000":
        return False
    pre = [v for h, v in rows_by_hour.items() if "080000" <= h < "085000"]
    return len(pre) >= 30 and not any(pre)


async def _fetch_minute(code: str, key: str, quick: bool, mkt: str | None = None) -> list[dict]:
    # 통합 시세는 넥스트레이드 프리마켓(08:00)부터 애프터마켓(20:00)까지.
    # 넥스트레이드에 없는 종목(신규 상장주 등)은 통합 분봉이 하루 종일 기준가·거래량 0으로 오므로 거래소(J) 분봉으로
    now = datetime.utcnow() + timedelta(hours=9)

    # 오늘 받아 둔 1분봉(seen)과 어디까지 받았는지(upto), 아직 못 받은 앞부분(from)을 기억해
    # 그 뒤 구간(보통 최근 30분 1회)과 빠진 앞부분만 새로 받는다.
    # 다른 인스턴스가 받아 둔 것도 공유 저장소(Upstash)에서 가져온다.
    day = now.strftime('%Y%m%d')
    full_key = f"minute_full:{code}:{day}"
    rkey = f"drmarket:minute:{code}:{day}"
    base = _cache_get(full_key, 6 * 3600) if mkt is None else None
    if not base and mkt is None:
        raw = await _redis("GET", rkey)
        if raw:
            try:
                base = json.loads(raw)
            except Exception:
                base = None
    if mkt is None and KIS_MARKET != "J" and (not base or base.get("mkt", KIS_MARKET) != "J") and await _no_nxt(code):
        base, mkt = None, "J"   # 넥스트레이드 미거래로 확인된 종목은 처음부터 거래소 분봉
    if base and base.get("mkt", KIS_MARKET) != "J":
        # 받아 둔 통합 분봉의 정규장 구간이 통째로 거래량 0이면 넥스트레이드 미거래 종목 → 거래소 분봉으로
        seen0 = base.get("seen", {})
        regular = [r for h, r in seen0.items() if "093000" <= h <= "153000"]
        if len(regular) >= 30 and not any(r["v"] for r in regular):
            await _mark_no_nxt(code)
            base, mkt = None, "J"
        elif _premarket_dead({h: r["v"] for h, r in seen0.items()}, now.strftime("%H%M%S")):
            base, mkt = None, "J"
    mkt = mkt or (base or {}).get("mkt") or KIS_MARKET
    day_start, day_end = ("080000", "200000") if mkt != "J" else ("090000", "153000")
    hour = min(now.strftime("%H%M%S"), day_end)
    if hour < day_start:
        hour = day_end   # 장 시작 전에는 직전 거래일 마감까지
    # 새 거래일이 시작됐거나(시각이 되돌아감), 빈 구간이 있던 하루치를 받은 지 10분이 지났으면 처음부터
    if base and (hour < base.get("upto", "") or base.get("mkt", KIS_MARKET) != mkt or (base.get("holes") and time.time() - base.get("full_at", 0) > 600)):
        base = None

    fmt = "%H%M%S"
    start_t = datetime.strptime(day_start, fmt)
    top = datetime.strptime(hour, fmt)
    if base:
        ends = _windows(top, start_t, datetime.strptime(base["upto"], fmt))
        if base.get("from"):   # 빠진 앞부분 채우기
            ends += _windows(datetime.strptime(base["from"], fmt) - timedelta(minutes=30), start_t)
        missing_from = ""
    else:
        ends = _windows(top, start_t)
        missing_from = ""
        if quick and len(ends) > QUICK_WINDOWS:
            ends = ends[:QUICK_WINDOWS]
            missing_from = ends[-1]
    if mkt != "J" and not any("092900" <= e <= "153000" for e in ends) and hour > "153000" and not base:
        ends.append("153000")   # 정규장 구간 하나는 꼭 받아 통합 분봉이 제대로 오는지 확인

    async def window(end_hour: str):
        # 응답 지연으로 한 구간이 비면 차트에 구멍이 나므로 한 번 더 시도
        for _ in range(2):
            data = await _get(
                "/uapi/domestic-stock/v1/quotations/inquire-time-itemchartprice",
                {"FID_ETC_CLS_CODE": "", "FID_COND_MRKT_DIV_CODE": mkt, "FID_INPUT_ISCD": code,
                 "FID_INPUT_HOUR_1": end_hour, "FID_PW_DATA_INCU_YN": "N"},
                "FHKST03010200",
            )
            out = [o for o in ((data or {}).get("output2", []) or []) if o.get("stck_cntg_hour")]
            if out:
                return out
        return []

    results = await asyncio.gather(*[window(e) for e in ends])
    if mkt != "J":
        # 정규장(09:00~15:30) 안의 30분 구간이 통째로 거래량 0이면 넥스트레이드 미거래 종목 → 거래소 분봉으로 다시
        for e, out in zip(ends, results):
            if "092900" <= e <= "153000" and out and not any(_num(o.get("cntg_vol"), int) for o in out):
                await _mark_no_nxt(code)
                return await _fetch_minute(code, key, quick, "J")
        vols = {o["stck_cntg_hour"]: _num(o.get("cntg_vol"), int) for out in results for o in out
                if o.get("stck_cntg_hour", "") >= day_start}
        if _premarket_dead(vols, now.strftime("%H%M%S")):
            return await _fetch_minute(code, key, quick, "J")

    seen: dict[str, dict] = dict((base or {}).get("seen", {}))
    for out in results:
        for o in out:
            h = o["stck_cntg_hour"]
            if h < day_start:
                continue
            seen[h] = {
                "t": f"{h[:2]}:{h[2:4]}",
                "o": _num(o.get("stck_oprc")), "h": _num(o.get("stck_hgpr")),
                "l": _num(o.get("stck_lwpr")), "c": _num(o.get("stck_prpr")),
                "v": _num(o.get("cntg_vol"), int),
            }
    rows = [seen[k] for k in sorted(seen)]
    if rows:
        complete = not missing_from
        if complete:
            _cache_set(key, rows)   # 앞부분이 빠진 상태는 짧은 캐시에 두지 않음 (바로 이어 채우도록)
        fresh = not base or bool(base.get("from"))   # 하루치를 (처음 또는 채워서) 다 받은 순간
        state = {
            "seen": seen, "upto": hour, "from": missing_from, "mkt": mkt,
            # 거래가 없거나 응답이 비어 빈 구간이 생긴 하루치는 10분 뒤 다시 전부 받는다
            "holes": any(not r for r in results) if fresh else base.get("holes", False),
            "full_at": time.time() if fresh else base.get("full_at", time.time()),
        }
        _cache_set(full_key, state)
        # 공유 저장소는 하루치를 새로 받았을 때와 이후 1분에 한 번만 갱신 (요청마다 쓰지 않음)
        last_put = _resp_cache.get(f"minute_put:{code}")
        if fresh or not last_put or time.monotonic() - last_put[0] > 60:
            _cache_set(f"minute_put:{code}", True)
            await _redis("SET", rkey, json.dumps(state, separators=(",", ":")), "EX", "86400")
    return rows


# ──────────────────────────────────────────────
# 지난 거래일 분봉 (차트에서 오늘 분봉 앞에 이어 붙임)
# ──────────────────────────────────────────────
PAST_MINUTE_DAYS = 5   # 오늘을 뺀 최근 거래일 수
_past_locks: dict[str, asyncio.Lock] = {}


async def _past_day_saved(code: str, date: str) -> list[dict] | None:
    """받아 둔 지난 날 분봉 (없으면 None — 증권사에 묻지 않음)"""
    rkey = f"drmarket:mpast2:{code}:{date}"
    mem = _cache_get(rkey, 86400)
    if mem is not None:
        return mem
    raw = await _redis("GET", rkey)
    if raw:
        try:
            rows = json.loads(raw)
            _cache_set(rkey, rows)
            return rows
        except Exception:
            pass
    return None


async def _past_day_minutes(code: str, date: str, mkt: str) -> list[dict]:
    """date(YYYYMMDD) 하루치 1분봉. 지난 날은 바뀌지 않으므로 받은 것은 공유 저장소에 10일 보관"""
    rkey = f"drmarket:mpast2:{code}:{date}"
    saved = await _past_day_saved(code, date)
    if saved is not None:
        return saved
    day_start, day_end = ("080000", "200000") if mkt != "J" else ("090000", "153000")
    # 1회 최대 120개(2시간)지만 응답이 덜 오는 구간이 있어, 1시간씩만 당겨 앞뒤 구간이 겹치게 받는다
    ends, t = [], datetime.strptime(day_end, "%H%M%S")
    while True:
        ends.append(t.strftime("%H%M%S"))
        t -= timedelta(minutes=60)
        if t.strftime("%H%M%S") < day_start:
            break

    async def window(end_hour: str):
        for _ in range(2):
            data = await _get(
                "/uapi/domestic-stock/v1/quotations/inquire-time-dailychartprice",
                {"FID_COND_MRKT_DIV_CODE": mkt, "FID_INPUT_ISCD": code, "FID_INPUT_HOUR_1": end_hour,
                 "FID_INPUT_DATE_1": date, "FID_PW_DATA_INCU_YN": "N", "FID_FAKE_TICK_INCU_YN": ""},
                "FHKST03010230",
            )
            out = [o for o in ((data or {}).get("output2", []) or []) if o.get("stck_cntg_hour")]
            if out:
                return out
        return []

    seen: dict[str, dict] = {}
    results = await asyncio.gather(*[window(e) for e in ends])
    for out in results:
        for o in out:
            h = o["stck_cntg_hour"]
            if o.get("stck_bsop_date") != date or not day_start <= h <= day_end:
                continue
            seen[h] = {
                "t": f"{date[4:6]}/{date[6:]} {h[:2]}:{h[2:4]}",
                "o": _num(o.get("stck_oprc")), "h": _num(o.get("stck_hgpr")),
                "l": _num(o.get("stck_lwpr")), "c": _num(o.get("stck_prpr")),
                "v": _num(o.get("cntg_vol"), int),
            }
    rows = [seen[k] for k in sorted(seen)]
    # 넥스트레이드에 없는 종목은 통합 분봉이 비거나 거래량 0으로 오므로 거래소 분봉으로
    if mkt != "J" and not any(r["v"] for r in rows if "09:30" <= r["t"][-5:] <= "15:00"):
        if rows:
            await _mark_no_nxt(code)
        return await _past_day_minutes(code, date, "J")
    if len(rows) >= 30 and all(results):   # 빈 구간이 있으면 저장하지 않고 다음에 다시
        _cache_set(rkey, rows)
        await _redis("SET", rkey, json.dumps(rows, separators=(",", ":")), "EX", str(10 * 86400))
    return rows


async def fetch_minute_past(code: str, days: int = PAST_MINUTE_DAYS, wait_all: bool = True) -> dict:
    """오늘(지금 차트에 나오는 거래일)을 뺀 최근 거래일들의 1분봉. {"session": 오늘 분봉의 날짜 "MM/DD", "rows": [...]}
    wait_all=False면 받아 둔 날 + 아직 없는 가장 가까운 하루만 받아 바로 돌려주고 "partial": True (나머지는 호출한 쪽이 뒤에서)"""
    key = f"minute_past:{code}:{days}"
    cached = _cache_get(key, 600)
    if cached:
        return cached
    if not wait_all:
        return await _minute_past_first(code, days)
    lock = _past_locks.setdefault(code, asyncio.Lock())
    async with lock:
        cached = _cache_get(key, 600)
        if cached:
            return cached
        now = datetime.utcnow() + timedelta(hours=9)
        today = now.strftime("%Y-%m-%d")
        dates = [c["t"] for c in await fetch_daily_chart(code, "D", pages=1)]
        if not dates:
            return {"session": "", "rows": []}
        # 오늘 분봉이 나오는 거래일: 오늘 일봉이 있거나 평일 장 시작(08:00) 뒤면 오늘, 아니면 마지막 거래일
        session = today if dates[-1] == today or (now.weekday() < 5 and now.strftime("%H%M") >= "0800") else dates[-1]
        past = [d.replace("-", "") for d in dates if d < session][-days:]
        rows: list[dict] = []
        for d in past:   # 하루씩 (한 번에 몰아 보내면 다른 사람 요청이 밀림)
            rows += await _past_day_minutes(code, d, KIS_MARKET)
        body = {"session": f"{session[5:7]}/{session[8:]}", "rows": rows}
        if rows:
            _cache_set(key, body)
        return body


async def fetch_minute_past_bg(code: str):
    """응답 뒤에 나머지 날을 받는 작업 — 사용자 요청에 양보"""
    token = low_priority.set(True)
    try:
        await fetch_minute_past(code)
    finally:
        low_priority.reset(token)


async def _past_sessions(code: str, days: int) -> tuple[str, list[str]]:
    """(오늘 분봉의 거래일 YYYY-MM-DD, 그 앞 거래일들 YYYYMMDD 오래된 → 최근)"""
    now = datetime.utcnow() + timedelta(hours=9)
    today = now.strftime("%Y-%m-%d")
    dates = [c["t"] for c in await fetch_daily_chart(code, "D", pages=1)]
    if not dates:
        return "", []
    session = today if dates[-1] == today or (now.weekday() < 5 and now.strftime("%H%M") >= "0800") else dates[-1]
    return session, [d.replace("-", "") for d in dates if d < session][-days:]


async def _minute_past_first(code: str, days: int) -> dict:
    """받아 둔 날은 그대로, 아직 없는 날 중 가장 가까운 하루만 받아 먼저 돌려준다 (처음 7초 → 1~2초)"""
    session, past = await _past_sessions(code, days)
    if not session:
        return {"session": "", "rows": []}
    saved = await asyncio.gather(*[_past_day_saved(code, d) for d in past])
    missing = [d for d, rows in zip(past, saved) if rows is None]
    if missing:
        newest = missing[-1]
        saved[past.index(newest)] = await _past_day_minutes(code, newest, KIS_MARKET)
    # 가장 가까운 날부터 끊김 없이 이어진 날만 보낸다 (중간이 빈 채로 붙이지 않음)
    keep: list[list[dict]] = []
    for rows in reversed(saved):
        if rows is None:
            break
        keep.insert(0, rows)
    body = {"session": f"{session[5:7]}/{session[8:]}", "rows": [r for rows in keep for r in rows],
            "partial": len(missing) > 1}
    if not body["partial"] and body["rows"]:
        _cache_set(f"minute_past:{code}:{days}", body)
    return body


async def fetch_orderbook(code: str) -> dict | None:
    """10단계 매도·매수 호가와 잔량. 조회 실패(한도 초과 등) 시 마지막 값을 stale 표시로 돌려준다"""
    _book_watch[code] = time.monotonic()
    # 동시에 보는 종목이 많을수록 캐시를 길게 (같은 종목을 여러 명이 봐도 KIS 호출은 1번)
    ttl = poll_hint() / 1000 - 0.5
    cached = _cache_get(f"book:{code}", ttl)
    if cached:
        return cached
    data = await _get(
        "/uapi/domestic-stock/v1/quotations/inquire-asking-price-exp-ccn",
        {"FID_COND_MRKT_DIV_CODE": KIS_MARKET, "FID_INPUT_ISCD": code},
        "FHKST01010200",
    )
    o = (data or {}).get("output1")
    if not o:
        last = _resp_cache.get(f"book_last:{code}")
        if last and time.monotonic() - last[0] < 120:
            return {**last[1], "stale": True}
        return None
    asks = [{"price": _num(o.get(f"askp{i}"), int), "qty": _num(o.get(f"askp_rsqn{i}"), int)} for i in range(1, 11)]
    bids = [{"price": _num(o.get(f"bidp{i}"), int), "qty": _num(o.get(f"bidp_rsqn{i}"), int)} for i in range(1, 11)]
    exp = (data or {}).get("output2") or {}
    result = {
        "code": code,
        "source": "live",
        "time": o.get("aspr_acpt_hour", ""),
        "asks": [a for a in asks if a["price"] > 0],   # 1호가(가장 낮은 매도)부터
        "bids": [b for b in bids if b["price"] > 0],   # 1호가(가장 높은 매수)부터
        "total_ask": _num(o.get("total_askp_rsqn"), int),
        "total_bid": _num(o.get("total_bidp_rsqn"), int),
        "expected_price": _num(exp.get("antc_cnpr"), int),
        "price": _num(exp.get("stck_prpr"), int),   # 호가와 같은 순간의 현재가 (화면 현재가·차트 마지막 봉에 같이 씀)
        "open": _num(exp.get("stck_oprc"), int),
        "high": _num(exp.get("stck_hgpr"), int),
        "low": _num(exp.get("stck_lwpr"), int),
        "vi_code": (exp.get("vi_cls_code") or "").strip(),   # 변동성완화장치: N·0·빈값 = 없음
    }
    _cache_set(f"book:{code}", result)
    _resp_cache[f"book_last:{code}"] = (time.monotonic(), result)
    return result


# ──────────────────────────────────────────────
# 시장종합: 투자자별 순매수 · 업종별 등락 · 해외 지수
# ──────────────────────────────────────────────
async def fetch_investor_flow(market: str = "kospi") -> dict | None:
    """시장별 투자자 순매수 대금(원). 최근 거래일 + 직전 5거래일 추이"""
    key = f"investor:{market}"
    cached = _cache_get(key, 10)
    if cached:
        return cached
    iscd, cls = ("0001", "KSP") if market == "kospi" else ("1001", "KSQ")
    today = (datetime.utcnow() + timedelta(hours=9)).strftime("%Y%m%d")
    data = await _get(
        "/uapi/domestic-stock/v1/quotations/inquire-investor-daily-by-market",
        {"FID_COND_MRKT_DIV_CODE": "U", "FID_INPUT_ISCD": iscd, "FID_INPUT_DATE_1": today,
         "FID_INPUT_ISCD_1": cls, "FID_INPUT_DATE_2": today, "FID_INPUT_ISCD_2": iscd},
        "FHPTJ04040000",
    )
    rows = (data or {}).get("output") or []
    if not rows:
        return None
    won = lambda v: _num(v, int) * 1_000_000   # 백만원 → 원
    days = [{
        "date": r.get("stck_bsop_date", ""),
        "foreign": won(r.get("frgn_ntby_tr_pbmn")),
        "institution": won(r.get("orgn_ntby_tr_pbmn")),
        "individual": won(r.get("prsn_ntby_tr_pbmn")),
    } for r in rows[:5]]
    result = {"market": market, "source": "live", **days[0], "history": days}
    _cache_set(key, result)
    return result


# 종목별 투자자 매매동향(일별) — 시장 구분: UN 통합 · J KRX · NX 넥스트레이드
# 당일 줄은 장중 잠정치, 확정은 장 마감 뒤. 대금 단위는 시장별 API와 같은 백만원으로 보고 원으로 바꾼다(운영 확인 필요)
INVESTOR_PBMN_UNIT = 1_000_000
_INV_GROUPS = {   # 이름: (수량 필드, 대금 필드)
    "individual": ("prsn_ntby_qty", "prsn_ntby_tr_pbmn"),
    "foreign": ("frgn_ntby_qty", "frgn_ntby_tr_pbmn"),
    "institution": ("orgn_ntby_qty", "orgn_ntby_tr_pbmn"),
    "pension": ("fund_ntby_qty", "fund_ntby_tr_pbmn"),
    "trust": ("ivtr_ntby_qty", "ivtr_ntby_tr_pbmn"),
    "finance": ("scrt_ntby_qty", "scrt_ntby_tr_pbmn"),
    "private_fund": ("pe_fund_ntby_vol", "pe_fund_ntby_tr_pbmn"),
    "insurance": ("insu_ntby_qty", "insu_ntby_tr_pbmn"),
    "bank": ("bank_ntby_qty", "bank_ntby_tr_pbmn"),
    "etc_corp": ("etc_corp_ntby_vol", "etc_corp_ntby_tr_pbmn"),
}


async def _investors_detail(code: str, market: str) -> list[dict] | None:
    """세부 투자자(연기금·투신·사모…)까지 있는 일별 동향. 증권사가 00:00~15:40에는 막아 둔다(OPSQ2001)"""
    today = (datetime.utcnow() + timedelta(hours=9)).strftime("%Y%m%d")
    data = await _get(
        "/uapi/domestic-stock/v1/quotations/investor-trade-by-stock-daily",
        {"FID_COND_MRKT_DIV_CODE": market, "FID_INPUT_ISCD": code, "FID_INPUT_DATE_1": today,
         "FID_ORG_ADJ_PRC": "", "FID_ETC_CLS_CODE": ""},
        "FHPTJ04160001",
    )
    if data is None:
        return None
    days = []
    for r in data.get("output2") or []:
        date = (r.get("stck_bsop_date") or "").strip()
        if not date:
            continue
        day = {
            "date": date,
            "close": _num(r.get("stck_clpr"), int),
            "rate": _num(r.get("prdy_ctrt")),
            "volume": _num(r.get("acml_vol"), int),
        }
        for name, (qf, pf) in _INV_GROUPS.items():
            day[name] = {"qty": _num(r.get(qf), int), "amt": _num(r.get(pf), int) * INVESTOR_PBMN_UNIT}
        days.append(day)
    return days


async def _investors_basic(code: str, market: str) -> list[dict] | None:
    """개인·외국인·기관만 있는 일별 동향(시간 제한 없음). KRX 기준만 믿을 수 있다
    (넥스트레이드는 빈 값이나 몇 달 전 자료가 와서 쓰지 않음) → 통합도 15:40 전에는 KRX 기준"""
    if market == "NX":
        return []
    market = "J"
    data = await _get(
        "/uapi/domestic-stock/v1/quotations/inquire-investor",
        {"FID_COND_MRKT_DIV_CODE": market, "FID_INPUT_ISCD": code},
        "FHKST01010900",
    )
    if data is None:
        return None
    days = []
    for r in data.get("output") or []:
        date = (r.get("stck_bsop_date") or "").strip()
        if not date:
            continue
        close = _num(r.get("stck_clpr"), int)
        diff = _num(r.get("prdy_vrss"), int)
        if str(r.get("prdy_vrss_sign", "")) in ("4", "5") and diff > 0:
            diff = -diff
        prev = close - diff
        day = {"date": date, "close": close, "rate": round(diff / prev * 100, 2) if prev > 0 else 0, "volume": None}
        for name, qf, pf in (("individual", "prsn_ntby_qty", "prsn_ntby_tr_pbmn"),
                             ("foreign", "frgn_ntby_qty", "frgn_ntby_tr_pbmn"),
                             ("institution", "orgn_ntby_qty", "orgn_ntby_tr_pbmn")):
            day[name] = {"qty": _num(r.get(qf), int), "amt": _num(r.get(pf), int) * INVESTOR_PBMN_UNIT}
        # 장중에는 오늘 줄이 0으로 비어 있다 → 빼기
        if not any(day[g]["qty"] for g in ("individual", "foreign", "institution")):
            continue
        days.append(day)
    return days


async def fetch_stock_investors(code: str, market: str = "UN") -> dict | None:
    """종목 투자자별 순매수(일별, 최근 약 30거래일). market: UN·J·NX
    15:40 뒤에는 세부 투자자까지 받아 공유 저장소에 하루 넘게 둔다.
    그 전(증권사 시간 제한)에는 저장해 둔 세부 자료, 없으면 개인·외국인·기관만 보여 준다"""
    market = market.upper() if market.upper() in ("UN", "J", "NX") else "UN"
    key = f"inv:{code}:{market}"
    cached = _cache_get(key, 60)
    if cached:
        return cached
    # 넥스트레이드 미거래 표시(_no_nxt)는 분봉 추정이라 대형주도 잘못 걸릴 수 있어 여기서는 쓰지 않는다
    store = f"drmarket:inv:{code}:{market}"
    detail = True
    days = await _investors_detail(code, market)
    if days:
        await _redis("SET", store, json.dumps(days), "EX", str(4 * 86400))
    else:
        raw = await _redis("GET", store)
        try:
            days = json.loads(raw) if raw else None
        except Exception:
            days = None
        basic = await _investors_basic(code, market)
        # 저장분이 없거나, 기본 자료에 더 최근 거래일이 있으면 기본 자료로 (세부는 15:40 뒤에)
        if not days or (basic and basic[0]["date"] > days[0]["date"]):
            detail = False
            days = basic
    if days is None:
        return None
    result = {"code": code, "market": market, "available": bool(days), "detail": detail, "days": days}
    if not detail:
        kst = datetime.utcnow() + timedelta(hours=9)
        before = kst.hour * 60 + kst.minute < 15 * 60 + 40
        result["basis"] = ("after_close" if before else "none") if market == "NX" else "krx"   # 화면 안내용
    _cache_set(key, result)
    return result


# 업종지수 중 산업 분류만 (종합·규모별·제조 등 집계 지수 제외)
_SECTOR_CODES = {f"{n:04d}" for n in range(5, 31)} - {"0027"}


# 코스닥 업종지수 (KIS가 여러 묶음으로 나눠 주므로 코드 목록으로 골라 합친다)
_KOSDAQ_SECTORS = {
    "1006": "일반서비스", "1011": "유통", "1013": "운송·창고", "1014": "금융", "1015": "오락·문화",
    "1019": "음식료·담배", "1020": "섬유·의류", "1021": "종이·목재", "1022": "출판·매체복제", "1023": "화학",
    "1024": "제약", "1025": "비금속", "1026": "금속", "1027": "기계·장비", "1028": "전기·전자",
    "1029": "의료·정밀기기", "1030": "운송장비·부품", "1031": "기타제조", "1032": "통신", "1033": "IT 서비스",
}


def _sector_rows(rows: list[dict], allowed) -> list[dict]:
    out = {}
    for o in rows or []:
        code = o.get("bstp_cls_code")
        if code not in allowed or code in out:
            continue
        name = allowed[code] if isinstance(allowed, dict) else o.get("hts_kor_isnm", "")
        out[code] = {
            "code": code,
            "name": name,
            "value": _num(o.get("bstp_nmix_prpr")),
            "change_rate": _num(o.get("bstp_nmix_prdy_ctrt")),
            "trading_value": _num(o.get("acml_tr_pbmn"), int) * 1_000_000,
        }
    return sorted(out.values(), key=lambda r: r["change_rate"], reverse=True)


async def fetch_sectors(market: str = "kospi") -> list[dict]:
    """업종별 등락률·거래대금 (kospi / kosdaq)"""
    key = f"sectors:{market}"
    cached = _cache_get(key, 9)
    if cached:
        return cached
    path, tr = "/uapi/domestic-stock/v1/quotations/inquire-index-category-price", "FHPUP02140000"
    if market == "kosdaq":
        groups = await asyncio.gather(*[
            _get(path, {"FID_COND_MRKT_DIV_CODE": "U", "FID_INPUT_ISCD": "1001", "FID_COND_SCR_DIV_CODE": "20214",
                        "FID_MRKT_CLS_CODE": "Q", "FID_BLNG_CLS_CODE": b}, tr)
            for b in ("3", "1", "7")
        ])
        rows = _sector_rows([o for g in groups for o in ((g or {}).get("output2") or [])], _KOSDAQ_SECTORS)
    else:
        data = await _get(path, {"FID_COND_MRKT_DIV_CODE": "U", "FID_INPUT_ISCD": "0001", "FID_COND_SCR_DIV_CODE": "20214",
                                 "FID_MRKT_CLS_CODE": "K", "FID_BLNG_CLS_CODE": "0"}, tr)
        rows = _sector_rows((data or {}).get("output2"), _SECTOR_CODES)
    if rows:
        _cache_set(key, rows)
    return rows


# (시장 구분 N=해외지수·X=환율, 코드, 이름, 장 시간 구분) — 받지 못한 항목은 화면에서 빠짐
_GLOBAL_INDICES = [
    ("N", "COMP", "나스닥", "us"), ("N", "SPX", "S&P 500", "us"), ("N", ".DJI", "다우존스", "us"),
    ("N", "NDX", "나스닥 100", "us"), ("N", "SOX", "필라델피아 반도체", "us"), ("X", "FX@KRW", "원/달러 환율", "fx"),
]


async def fetch_global_indices() -> list[dict]:
    """미국 주요 지수 (최근 종가 기준)"""
    cached = _cache_get("global", 120)
    if cached:
        return cached
    end = datetime.utcnow()
    start = end - timedelta(days=20)
    results = []
    for div, code, name, market in _GLOBAL_INDICES:
        data = await _get(
            "/uapi/overseas-price/v1/quotations/inquire-daily-chartprice",
            {"FID_COND_MRKT_DIV_CODE": div, "FID_INPUT_ISCD": code, "FID_INPUT_DATE_1": start.strftime("%Y%m%d"),
             "FID_INPUT_DATE_2": end.strftime("%Y%m%d"), "FID_PERIOD_DIV_CODE": "D"},
            "FHKST03030100",
        )
        days = [d for d in (data or {}).get("output2", []) or [] if _num(d.get("ovrs_nmix_prpr")) > 0]
        if len(days) < 2:
            continue
        cur, prev = _num(days[0]["ovrs_nmix_prpr"]), _num(days[1]["ovrs_nmix_prpr"])
        d = days[0]["stck_bsop_date"]
        results.append({
            "code": code, "name": name, "market": market, "source": "live",
            "value": cur, "change": round(cur - prev, 2),
            "changeRate": round((cur - prev) / prev * 100, 2) if prev else 0,
            "date": f"{d[4:6]}/{d[6:]}",
            "spark": [_num(x["ovrs_nmix_prpr"]) for x in reversed(days[:10])],
        })
    if results:
        _cache_set("global", results)
    return results


def _kospi200_front_month(now: datetime | None = None) -> str:
    """코스피200 선물 최근월물 코드 (예: 2026년 12월물 → A01612). 만기는 3·6·9·12월 둘째 목요일"""
    now = now or datetime.utcnow() + timedelta(hours=9)
    y, m = now.year, now.month
    while True:
        q = ((m - 1) // 3 + 1) * 3
        if q > 12:
            y, q = y + 1, 3
        first = datetime(y, q, 1)
        expiry = first + timedelta(days=(3 - first.weekday()) % 7 + 7)   # 둘째 목요일
        if (y, q) != (now.year, now.month) or now.date() <= expiry.date():
            return f"A01{y % 10}{q:02d}"
        y, m = (y, q + 1) if q < 12 else (y + 1, 1)


async def fetch_night_futures() -> dict | None:
    """코스피200 야간선물 (한국거래소 야간시장, 18:00~다음날 06:00) — 기준가는 그날 주간 종가"""
    cached = _cache_get("night_futures", 2)
    if cached:
        return cached
    code = _kospi200_front_month()
    d = await _get("/uapi/domestic-futureoption/v1/quotations/inquire-price",
                   {"FID_COND_MRKT_DIV_CODE": "CM", "FID_INPUT_ISCD": code}, "FHMIF10000000")
    o = (d or {}).get("output1") or {}
    value = _num(o.get("futs_prpr"))
    if value <= 0:
        return None
    item = {
        "code": code, "name": "코스피200 야간선물", "market": "kn", "source": "live",
        "value": value, "change": _num(o.get("futs_prdy_vrss")), "changeRate": _num(o.get("futs_prdy_ctrt")),
        "date": "", "spark": None,
    }
    _cache_set("night_futures", item)
    return item
