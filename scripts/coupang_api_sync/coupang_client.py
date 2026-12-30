#!/usr/bin/env python3
"""coupang_client.py — 쿠팡 파트너스 Open API 클라이언트 (표준 라이브러리만 사용, 의존성 0)

쿠팡 파트너스 Open API는 모든 요청에 HMAC-SHA256 CEA 서명 헤더가 필요하다.
    Authorization: CEA algorithm=HmacSHA256, access-key=..., signed-date=..., signature=...

    message    = signed-date + METHOD + path + query
    signed-date = UTC 시각 yyMMdd'T'HHmmss'Z'   (예: 261230T030000Z)
    signature  = hex( HMAC-SHA256( secret_key, message ) )

지원 엔드포인트 (base: https://api-gateway.coupang.com/v2/providers/affiliate_open_api/apis/openapi/v1)
    · 상품 검색        GET  /products/search?keyword=..&limit=10
    · 딥링크 생성      POST /deeplink
    · 카테고리 베스트   GET  /products/bestcategories/{categoryId}
    · 골드박스          GET  /products/goldbox
    · 실적 리포트       GET  /reports/{clicks|orders|cancels|commission}

안전장치
    · 최소 호출 간격 레이트 리밋(RateLimiter) — 기본 1.5초(분당 40회 이하; 문서상 검색 상한 50회/분보다 보수적)
    · 네트워크 오류·5xx는 지수 백오프(2s → 4s → 8s, ±10% 지터)로 최대 3회 재시도
    · HTTP 429 / 403(과다 호출·정지) · HTTP 401(키 오류/만료)은 재시도 없이 즉시 회로 차단
      (RateLimitStop, 401은 CoupangAuthError 겸용) — 이후 모든 호출 중단
    · 키 마스킹: 로그·예외 메시지에 access/secret key 원문을 절대 남기지 않는다
    · 환경변수 COUPANG_ACCESS_KEY / COUPANG_SECRET_KEY 가 없으면 안내만 출력하고 안전하게 종료

단독 실행 (네트워크 호출 없음):
    python3 coupang_client.py --dry-run
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import logging
import os
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Optional, Sequence

# ---------------------------------------------------------------------------
# 상수
# ---------------------------------------------------------------------------
API_HOST = "https://api-gateway.coupang.com"
BASE_PATH = "/v2/providers/affiliate_open_api/apis/openapi/v1"

SEARCH_PATH = f"{BASE_PATH}/products/search"
DEEPLINK_PATH = f"{BASE_PATH}/deeplink"
BEST_CATEGORIES_PATH = f"{BASE_PATH}/products/bestcategories"
GOLDBOX_PATH = f"{BASE_PATH}/products/goldbox"
REPORT_PATHS = {
    "clicks": f"{BASE_PATH}/reports/clicks",
    "orders": f"{BASE_PATH}/reports/orders",
    "cancels": f"{BASE_PATH}/reports/cancels",
    "commission": f"{BASE_PATH}/reports/commission",
}

ACCESS_KEY_ENV = "COUPANG_ACCESS_KEY"
SECRET_KEY_ENV = "COUPANG_SECRET_KEY"
PARTNER_ID_ENV = "COUPANG_PARTNER_ID"

DEFAULT_MIN_INTERVAL_SEC = 1.5   # 분당 40회 — 문서상 검색 50회/분 상한보다 보수적
DEFAULT_TIMEOUT_SEC = 15.0
DEFAULT_MAX_RETRIES = 3
DEFAULT_BACKOFF_BASE_SEC = 2.0
DEFAULT_BACKOFF_MAX_SEC = 30.0
DEFAULT_JITTER_RATIO = 0.10
MAX_SEARCH_LIMIT = 10
MAX_BEST_LIMIT = 100
MAX_KEYWORD_LENGTH = 50   # 쿠팡 상품 검색 API 제한: keyword 최대 50자 (초과 시 400)

LOGGER_NAME = "coupang_client"


# ---------------------------------------------------------------------------
# 검색어(keyword) 정규화 — 쿠팡 검색 API 50자 제한 대비
# ---------------------------------------------------------------------------
_BRACKET_CLAUSE_RE = re.compile(r"[\(\[{（【][^\)\]）}】]*[\)\]）}】]")
_STRAY_BRACKET_RE = re.compile(r"[\(\)\[\]{}（【】）]")
_COMMA_SEP_RE = re.compile(r"[,|·•]+")
_SPACED_SLASH_RE = re.compile(r"\s+/\s+")
_WS_RE = re.compile(r"\s+")
_TRAILING_COUNT_RE = re.compile(r"\s+(?:\d+\s*)?(?:개입|개|세트|장|팩|박스|묶음|입|p)$", re.IGNORECASE)
_DANGLING_TAIL_RE = re.compile(r"(?:\s+(?:x|×|\*|&|\||\+|·|•|-))+$", re.IGNORECASE)
_KEYWORD_EDGE_CHARS = " ,/|·•+-&_=:"
# 모델명처럼 보이는 토큰(영문+숫자 혼합, 예: BC-370, SPE-B2PA10DPQ, HX4039/23)
_MODEL_TOKEN_RE = re.compile(r"^(?=.*[A-Za-z])(?=.*\d)[A-Za-z0-9][A-Za-z0-9\-_/+.]{2,}$")
# 모델명이 아닌 수량·단위 토큰(예: 65W, 10000mAh, 60cm, 3개)
_UNIT_TOKEN_RE = re.compile(
    r"^\d+(?:\.\d+)?(?:mah|w|v|a|cm|mm|m|kg|g|ml|l|gb|tb|p|개|입|세트|인치|호)$", re.IGNORECASE
)


def _collapse_ws(text: Any) -> str:
    return _WS_RE.sub(" ", str(text or "")).strip()


def _keyword_compare_key(text: Any) -> str:
    return re.sub(r"[^0-9a-z가-힣]+", "", str(text or "").lower())


def _trim_keyword_to_len(text: str, max_len: int) -> str:
    """공백(단어 경계) 기준으로 max_len 이하 절단. 단어 하나가 최대보다 길면 하드 컷."""
    s = _collapse_ws(text)
    if len(s) <= max_len:
        return s
    cut = s[:max_len]
    # 잘린 마지막 단어가 중간에서 끊겼으면 그 단어를 통째로 버린다.
    if not s[max_len].isspace() and " " in cut:
        head = cut.rsplit(" ", 1)[0]
        if head.strip(_KEYWORD_EDGE_CHARS):
            cut = head
    cut = cut.strip(_KEYWORD_EDGE_CHARS)
    # "60cm x"처럼 연결어(×, x, + 등)로 끝나면 그 연결어를 덜어 낸다.
    cut = _DANGLING_TAIL_RE.sub("", cut).strip(_KEYWORD_EDGE_CHARS)
    if not cut:
        cut = s[:max_len].strip(_KEYWORD_EDGE_CHARS)
    if not cut:
        cut = s[:max_len]
    return cut


def _ensure_brand_in_keyword(keyword: str, brand: str, max_len: int) -> str:  # noqa: D401
    brand_s = _collapse_ws(brand)
    if not brand_s or _keyword_compare_key(brand_s) in _keyword_compare_key(keyword):
        return keyword
    merged = _trim_keyword_to_len(f"{brand_s} {keyword}", max_len)
    if _keyword_compare_key(brand_s) in _keyword_compare_key(merged):
        return merged
    return keyword


def _find_model_tokens(text: Any) -> list[str]:
    models: list[str] = []
    for raw in str(text or "").split():
        token = raw.strip("()[]{},/")
        if _MODEL_TOKEN_RE.match(token) and not _UNIT_TOKEN_RE.match(token):
            models.append(token)
    return models


def _ensure_model_in_keyword(keyword: str, source: str, max_len: int) -> str:
    """절단 과정에서 떨어져 나간 모델명을 자리에 맞게 다시 끼워 넣는다."""
    kw_key = _keyword_compare_key(keyword)
    missing = [m for m in _find_model_tokens(source) if _keyword_compare_key(m) not in kw_key]
    for model in reversed(missing):  # 상품명 끝쪽 모델명부터
        if len(model) + 1 >= max_len:
            continue
        room = max_len - len(model) - 1
        prefix = _trim_keyword_to_len(keyword, room)
        candidate = _collapse_ws(f"{prefix} {model}" if prefix else model)
        if len(candidate) <= max_len and _keyword_compare_key(model) in _keyword_compare_key(candidate):
            return candidate
    return keyword


# 홍보성 수식어 — 검색어(쿼리)에서는 걸러 낸다(상품명 매칭 자체에는 영향 없음)
_PROMO_WORDS = frozenset({
    "무료배송", "당일배송", "당일발송", "빠른배송", "로켓배송", "정품", "정식", "공식",
    "증정", "사은품", "한정", "특가", "최저가", "쿠폰", "할인", "기획", "단독", "역대급",
})
# 쉼표 기준으로 옵션 절을 나눈다 (모델명 안의 붙여 쓴 슬래시 "HX4039/23"나
# "현미·흑미·보리" 같은 이름 속 가운뎃점은 보존)
_CLAUSE_SPLIT_RE = re.compile(r"[,，]+")


def _strip_brackets(text: str) -> str:
    cleaned = _BRACKET_CLAUSE_RE.sub(" ", text)
    cleaned = _STRAY_BRACKET_RE.sub(" ", cleaned)
    return _collapse_ws(cleaned).strip(_KEYWORD_EDGE_CHARS)


def core_clause(name: Any) -> str:
    """상품명에서 옵션 절(색상·수량·용량 등)을 떼어 낸 '핵심 상품명' — 첫 번째 절.

    예: "락앤락 음식물 쓰레기통, 브라운, 2개" → "락앤락 음식물 쓰레기통"
        "쾌청 책상 ... 라운딩, 투명, 60cm x 60cm x 2mm, 1개" → "쾌청 책상 ... 라운딩"
    괄호 부가설명과 홍보 수식어도 함께 걷어 낸다.
    """
    s = _collapse_ws(name)
    if not s:
        return ""
    cleaned = _strip_brackets(s)
    for part in _CLAUSE_SPLIT_RE.split(cleaned or s):
        words = [w for w in part.split() if w.strip(".,").lower() not in _PROMO_WORDS]
        clause = _collapse_ws(" ".join(words)).strip(_KEYWORD_EDGE_CHARS)
        if clause:
            return clause
    return (cleaned or s).strip(_KEYWORD_EDGE_CHARS)


def build_core_search_keyword(name: str, brand: str = "", max_len: int = MAX_KEYWORD_LENGTH) -> str:
    """검색 API에 보낼 '핵심 쿼리' — 브랜드 + 핵심 상품명(옵션 절 제거) + 모델명(영문+숫자 코드).

    옵션 절(색상·수량·용량)까지 붙은 긴 상품명을 그대로 검색하면 쿠팡 검색 결과가
    흩어지기 쉬워, 첫 절(핵심 상품명)만 남기고 브랜드·모델명을 보장한다.
    결과는 항상 max_len(기본 50)자 이하이며, 너무 짧으면 전체 상품명 정규화로 대체한다.
    """
    try:
        limit = max(1, int(max_len))
    except (TypeError, ValueError):
        limit = MAX_KEYWORD_LENGTH
    s = _collapse_ws(name)
    if not s:
        return ""
    clause = core_clause(s)
    if not clause:
        clause = s
    kw = _trim_keyword_to_len(clause, limit)
    kw = _ensure_brand_in_keyword(kw, brand, limit)
    kw = _ensure_model_in_keyword(kw, s, limit)
    if len(kw) > limit:
        kw = kw[:limit].rstrip()
    if len(_keyword_compare_key(kw)) < 2:
        return normalize_search_keyword(s, brand=brand, max_len=limit)
    return kw


def normalize_search_keyword(name: str, brand: str = "", max_len: int = MAX_KEYWORD_LENGTH) -> str:
    """쿠팡 상품 검색 API keyword를 max_len(기본 50)자 이하로 정규화한다.

    - 공백 정리 후 이미 max_len 이내면 원문 그대로 반환(멱등).
    - 초과 시 쉼표/괄호 부가설명·수량/단위 꼬리를 먼저 정리하고,
      그래도 길면 공백(단어 경계) 기준으로 절단한다.
      브랜드·핵심 상품명·모델명(예: BC-370, HX4039/23)은 보존한다.
    - 반환값은 항상 len <= max_len. 비어 있지 않은 입력이면 비어 있지 않다.
    """
    try:
        limit = max(1, int(max_len))
    except (TypeError, ValueError):
        limit = MAX_KEYWORD_LENGTH

    s = _collapse_ws(name)
    if not s:
        return ""
    if len(s) <= limit:
        return s

    # 1) 괄호 부가설명 제거 · 쉼표/공백 슬래시 구분자를 공백으로
    #    (모델명 안의 붙여 쓴 슬래시 "HX4039/23"는 보존)
    cleaned = _BRACKET_CLAUSE_RE.sub(" ", s)
    cleaned = _STRAY_BRACKET_RE.sub(" ", cleaned)
    cleaned = _COMMA_SEP_RE.sub(" ", cleaned)
    cleaned = _SPACED_SLASH_RE.sub(" ", cleaned)
    cleaned = _collapse_ws(cleaned).strip(_KEYWORD_EDGE_CHARS)

    # 2) 수량·단위 꼬리 제거 (예: "1개", "2세트", "3개입")
    cleaned = _TRAILING_COUNT_RE.sub("", cleaned).strip(_KEYWORD_EDGE_CHARS)
    if not cleaned:
        cleaned = s

    kw = _trim_keyword_to_len(cleaned, limit)
    if not kw:
        kw = _trim_keyword_to_len(s, limit)
    kw = _ensure_brand_in_keyword(kw, brand, limit)
    kw = _ensure_model_in_keyword(kw, cleaned, limit)
    if len(kw) > limit:  # 최종 안전 가드 — 어떤 입력이든 초과 불가
        kw = kw[:limit].rstrip()
    return kw


# ---------------------------------------------------------------------------
# 예외
# ---------------------------------------------------------------------------
class CoupangError(Exception):
    """쿠팡 클라이언트 공통 예외."""


class MissingCredentialsError(CoupangError):
    """COUPANG_ACCESS_KEY / COUPANG_SECRET_KEY 가 없을 때."""


class CoupangAPIError(CoupangError):
    """API가 오류 응답(rCode != 0) 또는 비정상 HTTP 상태를 반환했을 때."""

    def __init__(
        self,
        message: str,
        *,
        status: Optional[int] = None,
        r_code: Optional[str] = None,
        r_message: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.r_code = r_code
        self.r_message = r_message


class RateLimitStop(CoupangError):
    """HTTP 429/403 · HTTP 401 또는 호출 제한 응답 — 회로를 열고 남은 호출을 모두 중단한다."""

    def __init__(self, message: str, *, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.status = status


class CoupangAuthError(CoupangAPIError, RateLimitStop):
    """HTTP 401 — 키 오류·서명 오류·서버 시계 불일치.

    429/403과 동일하게 재시도 없이 즉시 회로를 연다(RateLimitStop으로도 잡힌다).
    """


class BudgetExhausted(CoupangError):
    """이번 실행의 최대 호출 수(max_calls)에 도달했을 때."""


class TransportError(CoupangError):
    """재시도를 모두 소진해도 네트워크 오류가 해결되지 않았을 때."""


# ---------------------------------------------------------------------------
# 키 마스킹 / 비밀값 가리기
# ---------------------------------------------------------------------------
def mask_key(value: Optional[str]) -> str:
    """키를 로그에 남길 때 쓰는 마스킹 형식: 앞부분은 지우고 마지막 4자리만."""
    if value is None:
        return "(미설정)"
    text = str(value).strip()
    if not text:
        return "(미설정)"
    if len(text) <= 4:
        return "****"
    return "****" + text[-4:]


def redact_secrets(text: Any, secrets: Sequence[Optional[str]]) -> str:
    """문자열 안에 우연히 섞여 들어간 비밀값 원문을 마스킹으로 바꾼다."""
    out = str(text)
    for secret in secrets:
        if secret and len(str(secret)) >= 3:
            out = out.replace(str(secret), mask_key(str(secret)))
    return out


# ---------------------------------------------------------------------------
# HMAC 서명 / 쿼리 생성
# ---------------------------------------------------------------------------
def signed_date(now: Optional[datetime] = None) -> str:
    """UTC 시각을 yyMMdd'T'HHmmss'Z' 형식으로."""
    dt = now if now is not None else datetime.now(timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%y%m%dT%H%M%SZ")


def build_signature_message(signed_date_str: str, method: str, path: str, query: str = "") -> str:
    """서명 대상 문자열: signed-date + METHOD + path + query (query는 실제 전송 문자열 그대로)."""
    return f"{signed_date_str}{method.upper()}{path}{query or ''}"


def generate_signature(secret_key: str, signed_date_str: str, method: str, path: str, query: str = "") -> str:
    message = build_signature_message(signed_date_str, method, path, query)
    return hmac.new(
        str(secret_key).encode("utf-8"),
        message.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def generate_authorization(
    method: str,
    path: str,
    query: str,
    access_key: str,
    secret_key: str,
    now: Optional[datetime] = None,
) -> str:
    """쿠팡 파트너스 Open API용 Authorization 헤더 값(CEA 서명)."""
    sd = signed_date(now)
    signature = generate_signature(secret_key, sd, method, path, query)
    return (
        f"CEA algorithm=HmacSHA256, access-key={access_key}, "
        f"signed-date={sd}, signature={signature}"
    )


def build_query(params: Optional[Mapping[str, Any]]) -> str:
    """쿼리스트링 생성 — 서명에 쓰는 문자열과 실제 전송 문자열이 100% 같도록 한 곳에서 만든다."""
    if not params:
        return ""
    pairs: list[tuple[str, str]] = []
    for key, value in params.items():
        if value is None:
            continue
        if isinstance(value, bool):
            sval = "true" if value else "false"
        else:
            sval = str(value)
        pairs.append((str(key), sval))
    # quote_via=quote → 공백을 %20으로 (기본 +와 달리 검색어 인코딩이 안정적)
    return urllib.parse.urlencode(pairs, quote_via=urllib.parse.quote)


# ---------------------------------------------------------------------------
# 전송 계층 (테스트에서 가짜 transport를 주입할 수 있게 분리)
# ---------------------------------------------------------------------------
@dataclass
class TransportResponse:
    status: int
    body: bytes
    headers: dict[str, str] = field(default_factory=dict)


Transport = Callable[[str, str, dict[str, str], Optional[bytes], float], TransportResponse]


def urllib_transport(
    method: str,
    url: str,
    headers: dict[str, str],
    body: Optional[bytes],
    timeout: float,
) -> TransportResponse:
    """표준 라이브러리 urllib 기반 전송. HTTP 4xx/5xx도 예외 대신 응답으로 돌려준다."""
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return TransportResponse(
                status=int(getattr(resp, "status", 200)),
                body=resp.read(),
                headers=dict(resp.headers.items()) if resp.headers else {},
            )
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read() if exc.fp else b""
        except Exception:  # noqa: BLE001 — 본문 읽기 실패는 무시
            raw = b""
        return TransportResponse(
            status=int(exc.code),
            body=raw or b"",
            headers=dict(exc.headers.items()) if exc.headers else {},
        )


# ---------------------------------------------------------------------------
# 레이트 리미터
# ---------------------------------------------------------------------------
class RateLimiter:
    """호출 사이 최소 간격을 보장하는 레이트 리미터.

    sleep/monotonic을 주입할 수 있어 테스트에서는 가짜 시계로 검증한다.
    """

    def __init__(
        self,
        min_interval_sec: float = DEFAULT_MIN_INTERVAL_SEC,
        max_calls: Optional[int] = None,
        *,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.min_interval_sec = max(0.0, float(min_interval_sec))
        self.max_calls = None if max_calls in (None, 0) else int(max_calls)
        self._sleep = sleep
        self._monotonic = monotonic
        self._last_call_at: Optional[float] = None
        self.calls = 0
        self.total_wait_sec = 0.0

    def acquire(self) -> None:
        """호출 직전에 부르면 최소 간격이 될 때까지 sleep한다. 한도 초과 시 BudgetExhausted."""
        if self.max_calls is not None and self.calls >= self.max_calls:
            raise BudgetExhausted(f"이번 실행 최대 호출 수({self.max_calls}회)에 도달했습니다")
        if self._last_call_at is not None and self.min_interval_sec > 0:
            elapsed = self._monotonic() - self._last_call_at
            wait = self.min_interval_sec - elapsed
            if wait > 0:
                self._sleep(wait)
                self.total_wait_sec += wait
        self._last_call_at = self._monotonic()
        self.calls += 1


# ---------------------------------------------------------------------------
# 클라이언트
# ---------------------------------------------------------------------------
class CoupangClient:
    """쿠팡 파트너스 Open API 클라이언트."""

    def __init__(
        self,
        access_key: str,
        secret_key: str,
        *,
        sub_id: Optional[str] = None,
        min_interval_sec: float = DEFAULT_MIN_INTERVAL_SEC,
        max_calls: Optional[int] = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        backoff_base_sec: float = DEFAULT_BACKOFF_BASE_SEC,
        backoff_max_sec: float = DEFAULT_BACKOFF_MAX_SEC,
        jitter_ratio: float = DEFAULT_JITTER_RATIO,
        timeout_sec: float = DEFAULT_TIMEOUT_SEC,
        host: str = API_HOST,
        transport: Optional[Transport] = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        utcnow: Optional[Callable[[], datetime]] = None,
        rng: Optional[random.Random] = None,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        access_key = (access_key or "").strip()
        secret_key = (secret_key or "").strip()
        if not access_key or not secret_key:
            raise MissingCredentialsError(missing_credentials_guidance())

        self._access_key = access_key
        self._secret_key = secret_key
        self._secrets: tuple[str, ...] = (secret_key, access_key)
        self.sub_id = (sub_id or "").strip() or None
        self.host = host.rstrip("/")
        self.timeout_sec = float(timeout_sec)
        self.max_retries = max(0, int(max_retries))
        self.backoff_base_sec = float(backoff_base_sec)
        self.backoff_max_sec = float(backoff_max_sec)
        self.jitter_ratio = max(0.0, float(jitter_ratio))

        self._transport: Transport = transport or urllib_transport
        self._sleep = sleep
        self._monotonic = monotonic
        self._utcnow: Callable[[], datetime] = utcnow or (lambda: datetime.now(timezone.utc))
        self._rng = rng or random.Random()
        self._logger = logger or logging.getLogger(LOGGER_NAME)

        self.rate_limiter = RateLimiter(
            min_interval_sec=min_interval_sec,
            max_calls=max_calls,
            sleep=sleep,
            monotonic=monotonic,
        )
        self.call_count = 0
        self.retry_count = 0
        self._stopped_reason: Optional[str] = None

    # ---- 로그(항상 마스킹 경유) -------------------------------------------------
    def _log(self, level: int, message: str) -> None:
        self._logger.log(level, redact_secrets(message, self._secrets))

    @property
    def stopped_reason(self) -> Optional[str]:
        return self._stopped_reason

    @property
    def masked_credentials(self) -> str:
        return (
            f"access-key={mask_key(self._access_key)}, "
            f"secret-key={mask_key(self._secret_key)}"
        )

    # ---- 백오프 ---------------------------------------------------------------
    def _backoff_delay(self, attempt: int) -> float:
        delay = min(self.backoff_max_sec, self.backoff_base_sec * (2 ** attempt))
        if self.jitter_ratio > 0:
            delay += delay * self.jitter_ratio * self._rng.random()
        return max(0.0, delay)

    # ---- 핵심 요청 메서드 -------------------------------------------------------
    def request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Mapping[str, Any]] = None,
        body: Optional[Mapping[str, Any]] = None,
    ) -> dict[str, Any]:
        """서명·레이트 리밋·재시도·회로 차단을 모두 적용한 요청. 성공 시 파싱된 JSON(dict) 반환."""
        method = method.upper()
        if not str(path).startswith("/"):
            raise ValueError("path는 '/'로 시작해야 합니다")
        if self._stopped_reason:
            raise RateLimitStop(
                f"이전 호출에서 차단되어 중단된 상태입니다: {self._stopped_reason}"
            )

        query = build_query(params)
        body_bytes: Optional[bytes] = None
        if body is not None:
            body_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
        base_headers = {
            "Accept": "application/json",
            "Content-Type": "application/json;charset=UTF-8",
        }
        url = f"{self.host}{path}" + (f"?{query}" if query else "")
        total_attempts = self.max_retries + 1

        for attempt in range(total_attempts):
            # 최소 호출 간격 보장 + 한도 확인 (재시도도 한 번의 호출로 센다)
            try:
                self.rate_limiter.acquire()
            except BudgetExhausted:
                raise

            now = self._utcnow()
            authorization = generate_authorization(
                method, path, query, self._access_key, self._secret_key, now=now
            )
            headers = dict(base_headers)
            headers["Authorization"] = authorization

            self.call_count += 1
            # 요청 로그에는 Authorization 헤더·키를 절대 넣지 않는다.
            self._log(logging.DEBUG, f"요청 {method} {path}" + (f"?{query}" if query else ""))

            try:
                resp = self._transport(method, url, headers, body_bytes, self.timeout_sec)
            except Exception as exc:  # noqa: BLE001 — 전송 계층 예외는 모두 재시도 대상
                if attempt < self.max_retries:
                    delay = self._backoff_delay(attempt)
                    self.retry_count += 1
                    self._log(
                        logging.WARNING,
                        f"{method} {path}: 네트워크 오류({type(exc).__name__}) "
                        f"→ {delay:.2f}초 후 재시도 {attempt + 1}/{self.max_retries}",
                    )
                    self._sleep(delay)
                    continue
                raise TransportError(
                    f"네트워크 오류로 {total_attempts}회 시도 모두 실패 ({type(exc).__name__})"
                ) from exc

            status = int(resp.status)

            # 429 / 403 → 과다 호출·정지 위험. 재시도 없이 즉시 회로 차단.
            if status in (429, 403):
                detail = _extract_error_detail(resp.body)
                reason = f"HTTP {status}" + (f" · {detail}" if detail else "")
                self._stopped_reason = redact_secrets(reason, self._secrets)
                self._log(
                    logging.ERROR,
                    f"{method} {path}: {reason} — 과다 호출/권한 차단으로 판단해 "
                    f"이후 호출을 모두 중단합니다.",
                )
                raise RateLimitStop(
                    redact_secrets(
                        f"호출 차단({reason}) — 24시간 기다린 뒤 다시 시도하세요. 남은 대상은 건너뜁니다.",
                        self._secrets,
                    ),
                    status=status,
                )

            # 5xx → 지수 백오프 재시도
            if status >= 500:
                detail = _extract_error_detail(resp.body)
                if attempt < self.max_retries:
                    delay = self._backoff_delay(attempt)
                    self.retry_count += 1
                    self._log(
                        logging.WARNING,
                        f"{method} {path}: HTTP {status} 서버 오류 → "
                        f"{delay:.2f}초 후 재시도 {attempt + 1}/{self.max_retries}",
                    )
                    self._sleep(delay)
                    continue
                raise CoupangAPIError(
                    redact_secrets(
                        f"HTTP {status} 서버 오류로 {total_attempts}회 시도 모두 실패"
                        + (f" · {detail}" if detail else ""),
                        self._secrets,
                    ),
                    status=status,
                    r_message=detail,
                )

            # 401(키 오류·만료·서명 불일치) → 429/403과 동일하게 재시도 없이 즉시 회로 차단.
            # 잘못된 키로 남은 상품을 계속 호출하면 차단 위험만 커지므로 여기서 멈춘다.
            if status == 401:
                detail = _extract_error_detail(resp.body)
                reason = "HTTP 401" + (f" · {detail}" if detail else "")
                self._stopped_reason = redact_secrets(reason, self._secrets)
                self._log(
                    logging.ERROR,
                    f"{method} {path}: {reason} — 인증 실패(키 오류/만료)로 판단해 "
                    f"이후 호출을 모두 중단합니다.",
                )
                raise CoupangAuthError(
                    redact_secrets(
                        "HTTP 401 인증 실패 — Access/Secret 키와 서버 시계(UTC)를 확인하세요"
                        + (f" · {detail}" if detail else ""),
                        self._secrets,
                    ),
                    status=401,
                    r_message=detail,
                )

            if status >= 400:
                detail = _extract_error_detail(resp.body)
                raise CoupangAPIError(
                    redact_secrets(
                        f"HTTP {status} 요청 오류" + (f" · {detail}" if detail else ""),
                        self._secrets,
                    ),
                    status=status,
                    r_message=detail,
                )

            # 2xx — 반드시 JSON + rCode == "0" 이어야 성공으로 본다.
            # (딥링크 API는 HTTP 200인데 rCode 400인 경우가 있음 → 모호/실패로 처리)
            try:
                payload = json.loads(resp.body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise CoupangAPIError(
                    f"응답이 JSON이 아닙니다(HTTP {status}) — 모호 응답으로 처리",
                    status=status,
                    r_code="invalid_json",
                ) from exc
            if not isinstance(payload, dict):
                raise CoupangAPIError(
                    "응답 JSON이 객체가 아닙니다 — 모호 응답으로 처리",
                    status=status,
                    r_code="invalid_json",
                )

            r_code = payload.get("rCode")
            r_message = str(payload.get("rMessage") or payload.get("message") or "")
            if str(r_code) != "0":
                if str(r_code) in ("429", "403") or "rate limit" in r_message.lower():
                    self._stopped_reason = redact_secrets(
                        f"rCode={r_code} {r_message}".strip(), self._secrets
                    )
                    self._log(
                        logging.ERROR,
                        f"{method} {path}: 호출 제한 응답(rCode={r_code}) — 이후 호출 중단",
                    )
                    raise RateLimitStop(
                        redact_secrets(
                            f"호출 제한 응답(rCode={r_code}) — 남은 대상 건너뜀: {r_message}",
                            self._secrets,
                        ),
                        status=status,
                    )
                raise CoupangAPIError(
                    redact_secrets(
                        f"API 오류 rCode={r_code} · {r_message}", self._secrets
                    ),
                    status=status,
                    r_code=None if r_code is None else str(r_code),
                    r_message=r_message,
                )

            self._log(logging.DEBUG, f"응답 {method} {path}: HTTP {status} rCode=0")
            return payload

        # 정상적으로는 for 문 안에서 return/raise 된다.
        raise CoupangAPIError("요청 처리 실패(알 수 없음)")

    # ---- 고수준 API -----------------------------------------------------------
    def search_products(
        self,
        keyword: str,
        limit: int = MAX_SEARCH_LIMIT,
        *,
        sub_id: Optional[str] = None,
        image_size: Optional[str] = None,
        srp_link_only: Optional[bool] = None,
    ) -> dict[str, Any]:
        """상품 검색: GET /products/search (limit 최대 10, keyword 최대 50자로 자동 제한)."""
        keyword = str(keyword or "").strip()
        if not keyword:
            raise ValueError("검색어(keyword)가 비어 있습니다")
        # 전송 직전 최종 가드 — 쿠팡 API는 50자 초과 시 400 "keyword maximum length is 50"을 돌려준다.
        keyword = normalize_search_keyword(keyword, max_len=MAX_KEYWORD_LENGTH)
        if not keyword:
            raise ValueError("검색어(keyword)가 비어 있습니다")
        lim = max(1, min(int(limit), MAX_SEARCH_LIMIT))
        params: dict[str, Any] = {"keyword": keyword, "limit": lim}
        sid = self.sub_id if sub_id is None else (sub_id.strip() or None)
        if sid:
            params["subId"] = sid
        if image_size:
            params["imageSize"] = image_size
        if srp_link_only is not None:
            params["srpLinkOnly"] = bool(srp_link_only)
        return self.request("GET", SEARCH_PATH, params=params)

    def deeplink(
        self,
        coupang_urls: Sequence[str],
        sub_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """딥링크 생성: POST /deeplink — 쿠팡 상품 URL을 제휴 단축 링크로 변환."""
        urls = [str(u).strip() for u in coupang_urls if str(u).strip()]
        if not urls:
            raise ValueError("coupangUrls가 비어 있습니다")
        body: dict[str, Any] = {"coupangUrls": urls}
        sid = self.sub_id if sub_id is None else (sub_id.strip() or None)
        if sid:
            body["subId"] = sid
        return self.request("POST", DEEPLINK_PATH, body=body)

    def best_categories(
        self,
        category_id: int | str,
        limit: int = 10,
        *,
        sub_id: Optional[str] = None,
    ) -> dict[str, Any]:
        """카테고리 베스트: GET /products/bestcategories/{categoryId}."""
        cid = urllib.parse.quote(str(category_id).strip(), safe="")
        if not cid:
            raise ValueError("category_id가 비어 있습니다")
        lim = max(1, min(int(limit), MAX_BEST_LIMIT))
        params: dict[str, Any] = {"limit": lim}
        sid = self.sub_id if sub_id is None else (sub_id.strip() or None)
        if sid:
            params["subId"] = sid
        return self.request("GET", f"{BEST_CATEGORIES_PATH}/{cid}", params=params)

    def goldbox(self) -> dict[str, Any]:
        """골드박스 상품: GET /products/goldbox."""
        return self.request("GET", GOLDBOX_PATH)

    def report(
        self,
        kind: str,
        start_date: str,
        end_date: str,
        *,
        sub_id: Optional[str] = None,
        page: Optional[int] = None,
    ) -> dict[str, Any]:
        """실적 리포트: GET /reports/{clicks|orders|cancels|commission} (날짜 yyyyMMdd)."""
        path = REPORT_PATHS.get(str(kind).strip().lower())
        if path is None:
            raise ValueError("kind는 clicks/orders/cancels/commission 중 하나여야 합니다")
        _validate_yyyymmdd(start_date, "start_date")
        _validate_yyyymmdd(end_date, "end_date")
        if start_date > end_date:
            raise ValueError("start_date가 end_date보다 뒤입니다")
        params: dict[str, Any] = {"startDate": start_date, "endDate": end_date}
        sid = self.sub_id if sub_id is None else (sub_id.strip() or None)
        if sid:
            params["subId"] = sid
        if page is not None:
            params["page"] = int(page)
        return self.request("GET", path, params=params)


def _validate_yyyymmdd(value: str, name: str) -> None:
    text = str(value or "").strip()
    if len(text) != 8 or not text.isdigit():
        raise ValueError(f"{name}는 yyyyMMdd 8자리 숫자여야 합니다: {value!r}")
    try:
        datetime.strptime(text, "%Y%m%d")
    except ValueError as exc:
        raise ValueError(f"{name}가 올바른 날짜가 아닙니다: {value!r}") from exc


def _extract_error_detail(body: bytes) -> str:
    text = body.decode("utf-8", errors="replace").strip() if body else ""
    if not text:
        return ""
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            parts = [
                str(obj.get(k))
                for k in ("rCode", "rMessage", "code", "message")
                if obj.get(k) not in (None, "")
            ]
            if parts:
                return " ".join(parts)[:300]
    except json.JSONDecodeError:
        pass
    return " ".join(text.split())[:200]


def extract_product_data(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """검색 응답 payload에서 productData 목록만 안전하게 꺼낸다 (없으면 빈 목록)."""
    if not isinstance(payload, Mapping):
        return []
    data = payload.get("data")
    items: Any = None
    if isinstance(data, Mapping):
        items = data.get("productData")
    elif isinstance(data, list):
        items = data
    if not isinstance(items, list):
        return []
    return [x for x in items if isinstance(x, dict)]


# ---------------------------------------------------------------------------
# 환경변수 / 안내문
# ---------------------------------------------------------------------------
def missing_credentials_guidance() -> str:
    return (
        "[안내] 환경변수 COUPANG_ACCESS_KEY / COUPANG_SECRET_KEY 가 없습니다.\n"
        "       실제 API 호출을 건너뛰고 기존 가격·링크를 그대로 보존합니다.\n"
        "       먼저 네트워크 없이 대상을 확인하려면 dry-run을 실행하세요:\n"
        "         python3 sync_prices.py --dry-run --limit 5\n"
        "       (GitHub Actions에서는 Settings → Secrets and variables → Actions에 "
        "COUPANG_ACCESS_KEY·COUPANG_SECRET_KEY를 등록하면 자동 실행됩니다.)"
    )


def credentials_from_env(env: Optional[Mapping[str, str]] = None) -> Optional[tuple[str, str]]:
    """환경변수에서 (access_key, secret_key)를 읽는다. 없으면 None."""
    source: Mapping[str, str] = os.environ if env is None else env
    access_key = (source.get(ACCESS_KEY_ENV) or "").strip()
    secret_key = (source.get(SECRET_KEY_ENV) or "").strip()
    if not access_key or not secret_key:
        return None
    return access_key, secret_key


def partner_id_from_env(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    source: Mapping[str, str] = os.environ if env is None else env
    pid = (source.get(PARTNER_ID_ENV) or "").strip()
    return pid or None


# ---------------------------------------------------------------------------
# 단독 실행 (네트워크 0회)
# ---------------------------------------------------------------------------
def _cli(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="쿠팡 파트너스 Open API 클라이언트 자가 확인 (기본 동작은 네트워크 호출 없음)"
    )
    ap.add_argument("--dry-run", action="store_true", help="설정·엔드포인트·키 마스킹만 확인 (네트워크 0회)")
    ap.add_argument("--check-credentials", action="store_true", help="키 환경변수 존재 여부만 확인 (네트워크 0회)")
    args = ap.parse_args(argv)

    print("[coupang_client] 쿠팡 파트너스 Open API 클라이언트")
    print(f"  · gateway          : {API_HOST}")
    print(f"  · 상품 검색        : GET  {SEARCH_PATH}?keyword=<검색어>&limit=10")
    print(f"  · 딥링크 생성      : POST {DEEPLINK_PATH}")
    print(f"  · 카테고리 베스트  : GET  {BEST_CATEGORIES_PATH}/{{categoryId}}?limit=10")
    print(f"  · 골드박스         : GET  {GOLDBOX_PATH}")
    print(f"  · 실적 리포트      : GET  {BASE_PATH}/reports/{{clicks|orders|cancels|commission}}")
    print(f"  · 레이트 리밋      : 최소 간격 {DEFAULT_MIN_INTERVAL_SEC}초 · 5xx 백오프 {DEFAULT_BACKOFF_BASE_SEC}초×2^n (최대 {DEFAULT_MAX_RETRIES}회 재시도)")
    print("  · 안전장치         : HTTP 429/403/401 → 재시도 없이 즉시 중단 · 로그에 키 원문 금지(마스킹)")

    creds = credentials_from_env()
    if creds is None:
        print(missing_credentials_guidance())
        return 0
    access_key, secret_key = creds
    print(f"  · 키 상태          : {mask_key(access_key)} / {mask_key(secret_key)} (마스킹 표시)")
    if args.dry_run or args.check_credentials:
        print("[coupang_client] dry-run 확인 완료 — 네트워크 호출 0회")
        return 0
    print("[coupang_client] 실제 호출은 sync_prices.py를 사용하세요.")
    print("  먼저: python3 sync_prices.py --dry-run --limit 5")
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli())
