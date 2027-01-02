#!/usr/bin/env python3
"""test_sync.py — coupang_client / sync_prices mock 단위 테스트 (네트워크 호출 0회)

실행:  python3 test_sync.py
검증 범위
  · HMAC-SHA256 CEA 서명 포맷(고정 시각 독립 재계산) · 엔드포인트/쿼리 인코딩
  · 레이트 리밋 간격 · 지수 백오프 · 429/403/401 즉시 회로 차단
  · 키 마스킹(로그·예외·stdout·파일에 키 원문 0건)
  · 1회 관측은 data.js를 바꾸지 않음 · 2회 연속 일치 → proposed_updates.json ready → --apply 반영
  · 값이 다르면 pending 리셋 · 2배 이상 급변 보류 · 모호 응답/미매칭/오류 시 기존 값 보존
  · `빠른배송` 표기 통일 · 제휴 링크(link.coupang.com) 무손상 · 기록 전 검증
"""
from __future__ import annotations

import contextlib
import copy
import hashlib
import hmac
import io
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import coupang_client as cc  # noqa: E402
import sync_prices as sp  # noqa: E402


def _resolve_reference_data_path() -> Path:
    """참조 data.js 탐색: env 오버라이드 → 저장소 루트(CI 레이아웃) → 작업 폴더 참조본."""
    override = (os.environ.get("COUPANG_TEST_DATA_JS") or "").strip()
    if override:
        return Path(override).expanduser().resolve()
    repo_root_candidate = HERE.parent.parent / "data.js"          # scripts/coupang_api_sync → repo 루트 data.js
    work_candidate = HERE.parent / "altteulmarket-v39-prod" / "data.js"  # work/coupang_api_sync → work 참조본
    for candidate in (repo_root_candidate, work_candidate):
        if candidate.exists():
            return candidate.resolve()
    return work_candidate.resolve()


REFERENCE_DATA_PATH = _resolve_reference_data_path()
# sync_prices 모듈도 같은 참조 파일을 보게 맞진다 (resolve_data_path 기본값과 동일).
sp.REFERENCE_DATA_PATH = REFERENCE_DATA_PATH

# 테스트 출력에서 의도적인 경고 로그(429/5xx 시나리오)를 조용히 한다.
logging.getLogger(cc.LOGGER_NAME).setLevel(logging.CRITICAL + 1)

ACCESS_KEY = "AK_TEST_RAW_ACCESS_1234"
SECRET_KEY = "SK_TEST_RAW_SECRET_5678"
CREDS_ENV = {"COUPANG_ACCESS_KEY": ACCESS_KEY, "COUPANG_SECRET_KEY": SECRET_KEY}
FIXED_NOW = datetime(2026, 12, 30, 3, 0, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# 공용 헬퍼 (가짜 시계 · 가짜 전송 · 작은 data.js)
# ---------------------------------------------------------------------------
class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += seconds


class FakeTransport:
    """응답 목록을 순서대로 돌려주는 가짜 전송. 호출 기록을 남긴다."""

    def __init__(self, responses, clock: FakeClock | None = None) -> None:
        self.responses = list(responses)
        self.calls: list[dict] = []
        self.clock = clock

    def __call__(self, method, url, headers, body, timeout):
        self.calls.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers),
                "body": body,
                "timeout": timeout,
                "t": self.clock.t if self.clock else None,
            }
        )
        if not self.responses:
            raise AssertionError("예상치 못한 추가 네트워크 호출이 발생했습니다")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        if callable(item):
            item = item(method, url, headers, body)
        return item


def json_resp(payload, status: int = 200) -> cc.TransportResponse:
    return cc.TransportResponse(
        status=status,
        body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )


def search_ok(items) -> dict:
    return {
        "rCode": "0",
        "rMessage": "",
        "data": {
            "landingUrl": "https://link.coupang.com/re/AFFSRP?x=1",
            "productData": items,
        },
    }


def cand(pid, name, price, *, rocket=None, **extra) -> dict:
    d = {"productId": pid, "productName": name, "productPrice": price}
    if rocket is not None:
        d["isRocket"] = rocket
    d.update(extra)
    return d


def make_product(
    code: str = "087",
    name: str = "퐁퐁 베이킹소다 주방세제 깔끔한 민트향 리필형, 1.2L × 2개",
    brand: str = "퐁퐁",
    price: int = 5490,
    reviews: int = 76127,
    rocket: int = 1,
    soldout: int = 0,
    date: str = "2026-12-26",
    meta: str | None = None,
    link: str | None = None,
    pid: str = "dishsoap-pongpong",
) -> dict:
    if meta is None:
        meta = f"리뷰 {reviews:,}개 · 1.2L×2개(총 2.4L) · 빠른배송 · 12월 26일 기준"
    if link is None:
        link = f"https://link.coupang.com/a/test{code}"
    return {
        "code": code,
        "id": pid,
        "cat": "kitchen",
        "name": name,
        "brand": brand,
        "price": price,
        "unit": "100ml당 약 229원",
        "reviews": reviews,
        "fit": "테스트",
        "con": "테스트",
        "pass": "테스트",
        "link": link,
        "img": f"img/{pid}.jpg",
        "date": date,
        "rocket": rocket,
        "soldout": soldout,
        "meta": meta,
        "kw": "테스트",
        "ph": 0,
    }


def make_data(products: list[dict]) -> dict:
    return {
        "meta": {"schema": "test", "productCount": len(products)},
        "categories": [],
        "products": products,
        "pairs": [],
        "guides": [],
        "catGuides": {},
    }


def write_data(dirpath: Path, products: list[dict], name: str = "data.js") -> Path:
    path = dirpath / name
    path.write_text(sp.dump_data_js(make_data(products)), encoding="utf-8")
    return path


def run_main(argv, transport, *, env=CREDS_ENV, clock: FakeClock | None = None):
    clock = clock or FakeClock()
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = sp.main(
            argv,
            env=env,
            transport=transport,
            sleep=clock.sleep,
            monotonic=clock.monotonic,
            jitter_ratio=0.0,
        )
    return code, buf.getvalue(), clock


class CaptureHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record))


def make_capture_logger(name: str):
    logger = logging.getLogger(name)
    logger.handlers[:] = []
    logger.propagate = False
    logger.setLevel(logging.DEBUG)
    handler = CaptureHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)
    return logger, handler


# ===========================================================================
# 1. HMAC 서명 · 엔드포인트
# ===========================================================================
class TestHmacAndEndpoints(unittest.TestCase):
    def test_authorization_format_exact(self):
        query = "keyword=%ED%90%81%ED%90%81&limit=10"
        auth = cc.generate_authorization(
            "GET", cc.SEARCH_PATH, query, "AKTEST1234", "SKTEST5678", now=FIXED_NOW
        )
        expected_sig = hmac.new(
            b"SKTEST5678",
            ("261230T030000Z" + "GET" + cc.SEARCH_PATH + query).encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        self.assertEqual(
            auth,
            "CEA algorithm=HmacSHA256, access-key=AKTEST1234, "
            f"signed-date=261230T030000Z, signature={expected_sig}",
        )
        self.assertRegex(auth, r"^CEA algorithm=HmacSHA256, access-key=.+, signed-date=\d{6}T\d{6}Z, signature=[0-9a-f]{64}$")

    def test_signed_date_converts_kst_to_utc(self):
        kst_noon = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone(timedelta(hours=9)))
        self.assertEqual(cc.signed_date(kst_noon), "261230T030000Z")

    def test_signature_message_method_path_query(self):
        self.assertEqual(
            cc.build_signature_message("261230T030000Z", "post", cc.DEEPLINK_PATH, ""),
            "261230T030000Z" + "POST" + cc.DEEPLINK_PATH,
        )
        self.assertEqual(
            cc.SEARCH_PATH,
            "/v2/providers/affiliate_open_api/apis/openapi/v1/products/search",
        )
        self.assertEqual(cc.DEEPLINK_PATH, "/v2/providers/affiliate_open_api/apis/openapi/v1/deeplink")

    def test_build_query_is_stable_and_url_encoded(self):
        q = cc.build_query({"keyword": "퐁퐁 세제", "limit": 10, "srpLinkOnly": True, "subId": None})
        expected = "keyword=" + urllib.parse.quote("퐁퐁 세제") + "&limit=10&srpLinkOnly=true"
        self.assertEqual(q, expected)
        self.assertNotIn("+", q)
        self.assertEqual(cc.build_query(None), "")
        self.assertEqual(cc.build_query({}), "")

    def test_search_request_uses_signature_over_sent_query_and_clamps_limit(self):
        transport = FakeTransport(
            [json_resp(search_ok([cand(111, "퐁퐁 베이킹소다 주방세제", 4990, rocket=True)]))]
        )
        client = cc.CoupangClient(
            "AKTEST1234", "SKTEST5678", transport=transport,
            utcnow=lambda: FIXED_NOW, sleep=lambda s: None, monotonic=lambda: 0.0, jitter_ratio=0.0,
        )
        payload = client.search_products("퐁퐁 세제", limit=50)
        call = transport.calls[0]
        url = call["url"]
        self.assertTrue(url.startswith(cc.API_HOST + cc.SEARCH_PATH + "?"))
        sent_query = url.split("?", 1)[1]
        self.assertIn("limit=10", sent_query)  # 50 → 10 클램프
        expected_auth = cc.generate_authorization(
            "GET", cc.SEARCH_PATH, sent_query, "AKTEST1234", "SKTEST5678", now=FIXED_NOW
        )
        self.assertEqual(call["headers"]["Authorization"], expected_auth)
        sig = call["headers"]["Authorization"].split("signature=")[1]
        independent = hmac.new(
            b"SKTEST5678",
            ("261230T030000Z" + "GET" + cc.SEARCH_PATH + sent_query).encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        self.assertEqual(sig, independent)
        self.assertEqual(cc.extract_product_data(payload)[0]["productPrice"], 4990)
        self.assertEqual(client.call_count, 1)

    def test_deeplink_post_body_and_signature(self):
        transport = FakeTransport(
            [json_resp({"rCode": "0", "rMessage": "", "data": [{"shortenUrl": "https://link.coupang.com/a/x"}]})]
        )
        client = cc.CoupangClient(
            "AKTEST1234", "SKTEST5678", sub_id="SUB1", transport=transport,
            utcnow=lambda: FIXED_NOW, sleep=lambda s: None, monotonic=lambda: 0.0, jitter_ratio=0.0,
        )
        client.deeplink(["https://www.coupang.com/vp/products/1"])
        call = transport.calls[0]
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["url"], cc.API_HOST + cc.DEEPLINK_PATH)
        self.assertEqual(
            json.loads(call["body"].decode("utf-8")),
            {"coupangUrls": ["https://www.coupang.com/vp/products/1"], "subId": "SUB1"},
        )
        expected = cc.generate_authorization(
            "POST", cc.DEEPLINK_PATH, "", "AKTEST1234", "SKTEST5678", now=FIXED_NOW
        )
        self.assertEqual(call["headers"]["Authorization"], expected)

    def test_best_categories_and_report_paths(self):
        transport = FakeTransport(
            [json_resp({"rCode": "0", "data": []}), json_resp({"rCode": "0", "data": []})]
        )
        client = cc.CoupangClient(
            "AKTEST1234", "SKTEST5678", transport=transport,
            utcnow=lambda: FIXED_NOW, sleep=lambda s: None, monotonic=lambda: 0.0, jitter_ratio=0.0,
        )
        client.best_categories(1001, limit=5)
        self.assertEqual(
            transport.calls[0]["url"],
            cc.API_HOST + cc.BEST_CATEGORIES_PATH + "/1001?limit=5",
        )
        client.report("clicks", "20261201", "20261230")
        self.assertIn("/reports/clicks?", transport.calls[1]["url"])
        self.assertIn("startDate=20261201", transport.calls[1]["url"])
        self.assertIn("endDate=20261230", transport.calls[1]["url"])
        with self.assertRaises(ValueError):
            client.report("unknown", "20261201", "20261230")
        with self.assertRaises(ValueError):
            client.report("clicks", "2026-12-01", "20261230")

    def test_http_200_with_nonzero_rcode_is_error(self):
        transport = FakeTransport([json_resp({"rCode": "400", "rMessage": "url convert failed"})])
        client = cc.CoupangClient(
            "AKTEST1234", "SKTEST5678", transport=transport,
            utcnow=lambda: FIXED_NOW, sleep=lambda s: None, monotonic=lambda: 0.0, jitter_ratio=0.0,
        )
        with self.assertRaises(cc.CoupangAPIError) as ctx:
            client.deeplink(["https://www.coupang.com/vp/products/1"])
        self.assertEqual(ctx.exception.r_code, "400")
        self.assertIn("url convert failed", str(ctx.exception))

    def test_http_200_html_body_is_error(self):
        transport = FakeTransport([cc.TransportResponse(status=200, body=b"<html>oops</html>")])
        client = cc.CoupangClient(
            "AKTEST1234", "SKTEST5678", transport=transport,
            utcnow=lambda: FIXED_NOW, sleep=lambda s: None, monotonic=lambda: 0.0, jitter_ratio=0.0,
        )
        with self.assertRaises(cc.CoupangAPIError):
            client.search_products("x")


# ===========================================================================
# 2. 레이트 리밋 · 지수 백오프
# ===========================================================================
class TestRateLimiterAndBackoff(unittest.TestCase):
    def test_rate_limiter_min_interval(self):
        clock = FakeClock()
        limiter = cc.RateLimiter(1.5, sleep=clock.sleep, monotonic=clock.monotonic)
        limiter.acquire()
        self.assertEqual(clock.t, 0.0)
        limiter.acquire()
        self.assertEqual(clock.t, 1.5)
        limiter.acquire()
        self.assertEqual(clock.t, 3.0)
        self.assertEqual(clock.sleeps, [1.5, 1.5])
        self.assertEqual(limiter.calls, 3)

    def test_rate_limiter_max_calls(self):
        clock = FakeClock()
        limiter = cc.RateLimiter(0.0, max_calls=2, sleep=clock.sleep, monotonic=clock.monotonic)
        limiter.acquire()
        limiter.acquire()
        with self.assertRaises(cc.BudgetExhausted):
            limiter.acquire()

    def test_client_spaces_calls_by_min_interval(self):
        clock = FakeClock()
        transport = FakeTransport(
            [json_resp(search_ok([])) for _ in range(3)], clock=clock
        )
        client = cc.CoupangClient(
            "AKTEST1234", "SKTEST5678", transport=transport,
            min_interval_sec=1.5, sleep=clock.sleep, monotonic=clock.monotonic,
            utcnow=lambda: FIXED_NOW, jitter_ratio=0.0,
        )
        for _ in range(3):
            client.search_products("x")
        self.assertEqual([c["t"] for c in transport.calls], [0.0, 1.5, 3.0])

    def test_exponential_backoff_on_5xx_then_success(self):
        clock = FakeClock()
        transport = FakeTransport(
            [
                json_resp({"message": "err"}, status=500),
                json_resp({"message": "err"}, status=503),
                json_resp(search_ok([cand(1, "상품", 1000)])),
            ],
            clock=clock,
        )
        client = cc.CoupangClient(
            "AKTEST1234", "SKTEST5678", transport=transport,
            min_interval_sec=0.5, backoff_base_sec=1.0, max_retries=3, jitter_ratio=0.0,
            sleep=clock.sleep, monotonic=clock.monotonic, utcnow=lambda: FIXED_NOW,
        )
        payload = client.search_products("x")
        self.assertEqual(payload["rCode"], "0")
        self.assertEqual(client.call_count, 3)
        self.assertEqual(client.retry_count, 2)
        self.assertEqual(clock.sleeps, [1.0, 2.0])
        self.assertEqual([c["t"] for c in transport.calls], [0.0, 1.0, 3.0])

    def test_backoff_exhausted_raises(self):
        clock = FakeClock()
        transport = FakeTransport([json_resp({"message": "err"}, status=500) for _ in range(4)], clock=clock)
        client = cc.CoupangClient(
            "AKTEST1234", "SKTEST5678", transport=transport,
            min_interval_sec=0.0, backoff_base_sec=1.0, max_retries=3, jitter_ratio=0.0,
            sleep=clock.sleep, monotonic=clock.monotonic, utcnow=lambda: FIXED_NOW,
        )
        with self.assertRaises(cc.CoupangAPIError) as ctx:
            client.search_products("x")
        self.assertEqual(ctx.exception.status, 500)
        self.assertEqual(clock.sleeps, [1.0, 2.0, 4.0])
        self.assertEqual(client.call_count, 4)

    def test_network_error_is_retried(self):
        clock = FakeClock()
        transport = FakeTransport(
            [urllib.error.URLError("boom"), json_resp(search_ok([cand(1, "상품", 1000)]))],
            clock=clock,
        )
        client = cc.CoupangClient(
            "AKTEST1234", "SKTEST5678", transport=transport,
            min_interval_sec=0.0, backoff_base_sec=1.0, max_retries=2, jitter_ratio=0.0,
            sleep=clock.sleep, monotonic=clock.monotonic, utcnow=lambda: FIXED_NOW,
        )
        self.assertEqual(client.search_products("x")["rCode"], "0")
        self.assertEqual(client.retry_count, 1)
        self.assertEqual(clock.sleeps, [1.0])

    def test_backoff_jitter_bounds(self):
        client = cc.CoupangClient(
            "AKTEST1234", "SKTEST5678", transport=FakeTransport([]), jitter_ratio=0.1,
            backoff_base_sec=2.0, backoff_max_sec=30.0,
            sleep=lambda s: None, monotonic=lambda: 0.0,
        )
        for attempt in range(5):
            base = min(30.0, 2.0 * (2 ** attempt))
            delay = client._backoff_delay(attempt)  # noqa: SLF001 — 테스트에서만 내부 확인
            self.assertGreaterEqual(delay, base)
            self.assertLessEqual(delay, base * 1.1)


# ===========================================================================
# 3. 429/403 즉시 회로 차단
# ===========================================================================
class TestRateLimitStop(unittest.TestCase):
    def _client(self, responses, clock=None):
        clock = clock or FakeClock()
        transport = FakeTransport(responses, clock=clock)
        client = cc.CoupangClient(
            ACCESS_KEY, SECRET_KEY, transport=transport,
            min_interval_sec=0.0, max_retries=3, jitter_ratio=0.0,
            sleep=clock.sleep, monotonic=clock.monotonic, utcnow=lambda: FIXED_NOW,
        )
        return client, transport, clock

    def test_429_stops_immediately_without_retry_and_opens_circuit(self):
        client, transport, clock = self._client(
            [
                json_resp({"rCode": "429", "rMessage": "Too many requests"}, status=429),
                json_resp(search_ok([])),
            ]
        )
        with self.assertRaises(cc.RateLimitStop):
            client.search_products("x")
        self.assertEqual(len(transport.calls), 1)  # 재시도 없음
        self.assertEqual(clock.sleeps, [])         # 백오프 sleep도 없음
        self.assertIn("429", client.stopped_reason or "")
        # 회로가 열린 뒤에는 전송 계층을 아예 부르지 않는다
        with self.assertRaises(cc.RateLimitStop):
            client.search_products("x")
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(client.call_count, 1)

    def test_403_stops_immediately(self):
        client, transport, _ = self._client([json_resp({"message": "Forbidden"}, status=403)])
        with self.assertRaises(cc.RateLimitStop):
            client.search_products("x")
        self.assertEqual(len(transport.calls), 1)
        self.assertIn("403", client.stopped_reason or "")

    def test_401_stops_immediately_without_retry_and_opens_circuit(self):
        client, transport, clock = self._client(
            [
                json_resp({"rCode": "401", "rMessage": "invalid access key"}, status=401),
                json_resp(search_ok([])),
            ]
        )
        with self.assertRaises(cc.CoupangAuthError) as ctx:
            client.search_products("x")
        self.assertIsInstance(ctx.exception, cc.RateLimitStop)  # 429/403과 동일한 회로 차단 예외로도 잡힘
        self.assertEqual(len(transport.calls), 1)  # 재시도 없음
        self.assertEqual(clock.sleeps, [])         # 백오프 sleep도 없음
        self.assertIn("401", client.stopped_reason or "")
        # 회로가 열린 뒤에는 전송 계층을 아예 부르지 않는다
        with self.assertRaises(cc.RateLimitStop):
            client.search_products("x")
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(client.call_count, 1)

    def test_rcode_429_with_http_200_stops(self):
        client, transport, _ = self._client([json_resp({"rCode": "429", "rMessage": "rate limit exceeded"})])
        with self.assertRaises(cc.RateLimitStop):
            client.search_products("x")
        self.assertEqual(len(transport.calls), 1)
        with self.assertRaises(cc.RateLimitStop):
            client.search_products("x")
        self.assertEqual(len(transport.calls), 1)

    def test_rate_limit_error_does_not_leak_keys(self):
        client, _, _ = self._client(
            [json_resp({"rCode": "429", "rMessage": f"limit for {ACCESS_KEY}"}, status=429)]
        )
        with self.assertRaises(cc.RateLimitStop) as ctx:
            client.search_products("x")
        self.assertNotIn(ACCESS_KEY, str(ctx.exception))
        self.assertNotIn(SECRET_KEY, str(ctx.exception))


# ===========================================================================
# 4. 키 마스킹
# ===========================================================================
class TestKeyMasking(unittest.TestCase):
    def test_mask_key_formats(self):
        self.assertEqual(cc.mask_key("ABCDEFGH1234"), "****1234")
        self.assertEqual(cc.mask_key("1234"), "****")
        self.assertEqual(cc.mask_key(""), "(미설정)")
        self.assertEqual(cc.mask_key(None), "(미설정)")

    def test_redact_secrets_replaces_raw_values(self):
        text = f"Authorization: CEA access-key={ACCESS_KEY}, secret={SECRET_KEY}, signature=deadbeef"
        out = cc.redact_secrets(text, [SECRET_KEY, ACCESS_KEY])
        self.assertNotIn(ACCESS_KEY, out)
        self.assertNotIn(SECRET_KEY, out)
        self.assertIn("****1234", out)
        self.assertIn("****5678", out)

    def test_logs_and_exceptions_never_contain_raw_keys(self):
        logger, handler = make_capture_logger("test_mask_client_logger")
        transport = FakeTransport(
            [
                urllib.error.URLError(f"network fail {ACCESS_KEY}"),
                json_resp({"rCode": "401", "rMessage": f"bad key {SECRET_KEY} / {ACCESS_KEY}"}, status=401),
            ]
        )
        client = cc.CoupangClient(
            ACCESS_KEY, SECRET_KEY, transport=transport, logger=logger,
            max_retries=1, backoff_base_sec=0.01, min_interval_sec=0.0, jitter_ratio=0.0,
            sleep=lambda s: None, monotonic=lambda: 0.0, utcnow=lambda: FIXED_NOW,
        )
        with self.assertRaises(cc.CoupangAuthError) as ctx:
            client.search_products("테스트")
        combined = "\n".join(handler.lines) + "\n" + str(ctx.exception)
        self.assertNotIn(ACCESS_KEY, combined)
        self.assertNotIn(SECRET_KEY, combined)
        self.assertNotIn("signature=", combined)  # Authorization 헤더 자체를 로그에 남기지 않음
        self.assertIn("****5678", combined)       # 마스킹된 형태는 남는다

    def test_masked_credentials_property(self):
        client = cc.CoupangClient(
            ACCESS_KEY, SECRET_KEY, transport=FakeTransport([]),
            sleep=lambda s: None, monotonic=lambda: 0.0,
        )
        masked = client.masked_credentials
        self.assertNotIn(ACCESS_KEY, masked)
        self.assertNotIn(SECRET_KEY, masked)
        self.assertIn("****1234", masked)

    def test_missing_credentials_raise_on_init(self):
        with self.assertRaises(cc.MissingCredentialsError):
            cc.CoupangClient("", "", transport=FakeTransport([]))
        self.assertIn("--dry-run", cc.missing_credentials_guidance())


# ===========================================================================
# 5. 이름 매칭
# ===========================================================================
class TestMatching(unittest.TestCase):
    P = make_product()
    NAME = P["name"]

    def test_pinned_product_id_wins(self):
        cands = [
            cand(999, "전혀 다른 상품", 1000, rocket=False),
            cand(111, "다른 이름이지만 같은 productId, 1.2L × 2개", 4990, rocket=True),
        ]
        m = sp.match_product(self.P, cands, pinned_product_id="111")
        self.assertEqual(m.method, "product_id")
        self.assertEqual(str(m.candidate["productId"]), "111")

    def test_pinned_product_id_missing_is_not_fuzzy_matched(self):
        cands = [cand(111, self.NAME, 4990, rocket=True)]
        m = sp.match_product(self.P, cands, pinned_product_id="222")
        self.assertIsNone(m.candidate)
        self.assertEqual(m.reason, "pinned_product_id_not_found")

    def test_fuzzy_match_when_confident(self):
        cands = [
            cand(111, "퐁퐁 베이킹소다 주방세제 깔끔한 민트향 리필형 1.2L x 2개", 4990, rocket=True),
            cand(555, "다른 브랜드 세제 1L", 3000, rocket=False),
        ]
        m = sp.match_product(self.P, cands)
        self.assertEqual(m.method, "name_fuzzy")
        self.assertEqual(str(m.candidate["productId"]), "111")
        self.assertIsNone(m.reason)

    def test_ambiguous_candidates_are_held(self):
        cands = [
            cand(111, "퐁퐁 베이킹소다 주방세제 깔끔한 민트향 리필형 1.2L x 2개", 4990, rocket=True),
            cand(222, "퐁퐁 베이킹소다 주방세제 깔끔한 민트향 리필형 1.2L x 2개", 5290, rocket=True),
        ]
        m = sp.match_product(self.P, cands)
        self.assertIsNone(m.candidate)
        self.assertEqual(m.reason, "ambiguous_match")

    def test_low_similarity_does_not_match(self):
        cands = [cand(111, "퐁퐁 주방세제 1.2L × 2개", 2000, rocket=False)]
        m = sp.match_product(self.P, cands)
        self.assertIsNone(m.candidate)
        self.assertEqual(m.reason, "no_confident_match")

    def test_spec_conflict_candidate_is_blocked(self):
        # 용량·개수가 정면 충돌(1.2L×2개 vs 500ml 1개) → 점수와 무관하게 차단
        cands = [cand(111, "퐁퐁 주방세제 500ml 1개", 2000, rocket=False)]
        m = sp.match_product(self.P, cands)
        self.assertIsNone(m.candidate)
        self.assertEqual(m.reason, "spec_conflict")

    def test_brand_mismatch_does_not_match(self):
        cands = [cand(111, "베이킹소다 주방세제 깔끔한 민트향 리필형 1.2L x 2개", 4990, rocket=True)]
        m = sp.match_product(self.P, cands)
        self.assertIsNone(m.candidate)
        self.assertEqual(m.reason, "no_confident_match")

    def test_invalid_price_on_pinned_candidate_is_flagged(self):
        cands = [cand(111, self.NAME, 0, rocket=True)]
        m = sp.match_product(self.P, cands, pinned_product_id="111")
        self.assertEqual(m.method, "product_id")
        self.assertEqual(m.reason, "invalid_price")
        self.assertIsNotNone(m.candidate)
        rec = sp.apply_candidate(dict(self.P), m.candidate, today="2026-12-30")
        self.assertEqual(rec["status"], "failed_invalid_response")
        self.assertEqual(rec["reason_code"], "invalid_price")

    def test_name_similarity_normalizes_symbols(self):
        self.assertGreater(sp.name_similarity(self.P["name"], "퐁퐁 베이킹소다 주방세제 깔끔한 민트향 리필형 1.2L x 2개"), 0.95)

    def test_build_keyword_truncates(self):
        prod = make_product(name="가" * 50 + " " + "나" * 50)
        kw = sp.build_keyword(prod)
        self.assertLessEqual(len(kw), 50)  # 쿠팡 API keyword 최대 50자
        self.assertGreater(len(kw), 0)
        self.assertEqual(sp.build_keyword(prod, "커스텀 검색어"), "커스텀 검색어")


# ===========================================================================
# 5-2. 매칭 v2 — 옵션 절 제거 · 양방향 토큰 커버리지 · 스펙 충돌 차단
#      (2026-12-30 Run 52698033366 '이름 유사도 미달' 60종 분석 기반)
# ===========================================================================
class TestMatchingV2(unittest.TestCase):
    def test_option_suffix_in_store_name_still_matches(self):
        # 2026-12-31 P0: 후보 API 상품명에 '2개' 수량 토큰이 없으면 단품 가격 오염을 막기 위해 차단한다.
        p = make_product(code="160", name="락앤락 음식물 쓰레기통, 브라운, 2개", brand="락앤락")
        blocked = [cand(111, "락앤락 음식물 쓰레기통", 8900, rocket=True)]
        mb = sp.match_product(p, blocked)
        self.assertIsNone(mb.candidate)
        self.assertEqual(mb.reason, "spec_conflict")
        # 수량이 일치하는 후보는 색상 옵션이 빠져도 정상 매칭
        cands = [cand(111, "락앤락 음식물 쓰레기통, 2개", 17800, rocket=True)]
        m = sp.match_product(p, cands)
        self.assertEqual(m.method, "name_fuzzy")
        self.assertEqual(str(m.candidate["productId"]), "111")
        self.assertIsNone(m.reason)
        self.assertGreaterEqual(sp.name_match_score(p["name"], cands[0]["productName"]), 0.85)

    def test_candidate_with_option_variant_name_matches_the_right_one(self):
        p = make_product(code="175", name="코코도르 디퓨저, 프렌치라벤더, 200ml, 5개", brand="코코도르")
        cands = [
            cand(1, "코코도르 디퓨저 리필 우디호텔 500ml", 9900, rocket=True),
            cand(2, "코코도르 디퓨저 프렌치라벤더 200ml, 5개", 19900, rocket=True),
            cand(3, "코코도르 디퓨저 리필액 너의 비누향 200ml", 7700, rocket=True),
        ]
        m = sp.match_product(p, cands)
        self.assertEqual(m.method, "name_fuzzy")
        self.assertEqual(str(m.candidate["productId"]), "2")

    def test_word_order_and_spacing_variation_passes(self):
        p = make_product(code="223", name="송월타월 호텔 수건 200g 40수 코마사, 화이트, 10개", brand="송월타월")
        cands = [cand(111, "송월타월 호텔수건 40수 코마사 200g 화이트, 10개", 32000, rocket=True)]
        m = sp.match_product(p, cands)
        self.assertEqual(m.method, "name_fuzzy")
        self.assertIsNone(m.reason)

    def test_one_syllable_spelling_variant_passes(self):
        # 2026-12-30 실측 #223: '세면타월' vs '세면타올' 같은 한 글자 차이는 통과
        p = make_product(
            code="223",
            name="송월타월 클린무지 세면타월 150g 30수 면사, 화이트, 10개",
            brand="송월타월",
        )
        cands = [cand(111, "송월타월 클린무지 세면타올 150g 30수 면사, 10개", 32000, rocket=True)]
        m = sp.match_product(p, cands)
        self.assertEqual(m.method, "name_fuzzy")
        self.assertIsNone(m.reason)

    def test_quantity_conflict_blocks(self):
        p = make_product(code="171", name="오스람 안정기내장형램프 20W E26, 주광색, 25개", brand="오스람")
        cands = [cand(111, "오스람 안정기내장형램프 20W E26, 주광색, 6개", 38840, rocket=True)]
        m = sp.match_product(p, cands)
        self.assertIsNone(m.candidate)
        self.assertEqual(m.reason, "spec_conflict")
        self.assertIn("cnt", sp.spec_conflicts(p["name"], cands[0]["productName"]))

    def test_volume_conflict_blocks(self):
        p = make_product(code="184", name="피죤 레귤러 섬유유연제 핑크로즈 리필, 2.1L, 6개", brand="피죤")
        cands = [cand(111, "피죤 레귤러 섬유유연제 핑크로즈 리필 1.5L 6개", 15000, rocket=True)]
        m = sp.match_product(p, cands)
        self.assertIsNone(m.candidate)
        self.assertIn("vol", sp.spec_conflicts(p["name"], cands[0]["productName"]))

    def test_weight_conflict_blocks(self):
        p = make_product(code="220", name="송월타월 호텔 수건 180g 40수 코마사, 진청, 10개", brand="송월타월")
        cands = [cand(111, "송월타월 호텔수건 170g 40수 코마사, 화이트, 10개", 26000, rocket=True)]
        m = sp.match_product(p, cands)
        self.assertIsNone(m.candidate)
        self.assertIn("wt", sp.spec_conflicts(p["name"], cands[0]["productName"]))

    def test_dimension_conflict_blocks(self):
        p = make_product(code="229", name="컴포리빙 욕실 욕조 현관 미끄럼방지매트 일반 90 x 150 cm, 하늘, 1개", brand="컴포리빙")
        cands = [cand(111, "컴포리빙 욕실 욕조 현관 미끄럼방지매트 일반 120 x 150 cm", 25000, rocket=True)]
        m = sp.match_product(p, cands)
        self.assertIsNone(m.candidate)
        self.assertIn("dims", sp.spec_conflicts(p["name"], cands[0]["productName"]))

    def test_model_code_conflict_blocks(self):
        p = make_product(
            code="159",
            name="아이리스 국내생산 시스템 수납함 슬라이딩 서랍장 BC-370, 1단, 클리어 + 화이트, 3개",
            brand="아이리스",
        )
        cands = [cand(111, "아이리스 시스템 수납함 슬라이딩 서랍장 BC-380 1단", 45000, rocket=True)]
        m = sp.match_product(p, cands)
        self.assertIsNone(m.candidate)
        self.assertIn("model", sp.spec_conflicts(p["name"], cands[0]["productName"]))

    def test_shape_variant_conflict_blocks(self):
        p = make_product(code="230", name="미리내 변기커버 O자, 화이트, 3개", brand="미리내")
        cands = [cand(111, "미리내 변기커버 D자 화이트", 12000, rocket=True)]
        m = sp.match_product(p, cands)
        self.assertIsNone(m.candidate)
        self.assertIn("model", sp.spec_conflicts(p["name"], cands[0]["productName"]))

    def test_pinned_candidate_with_spec_conflict_is_blocked(self):
        p = make_product(code="171", name="오스람 안정기내장형램프 20W E26, 주광색, 25개", brand="오스람")
        cands = [cand(111, "오스람 안정기내장형램프 20W E26, 주광색, 6개", 38840, rocket=True)]
        m = sp.match_product(p, cands, pinned_product_id="111")
        self.assertIsNone(m.candidate)
        self.assertEqual(m.reason, "spec_conflict")

    def test_pinned_spec_conflict_records_conflict_detail(self):
        # 2027-01-02: 핀 후보가 스펙 충돌로 차단될 때도 진단 정보(후보 가격·이름·비율·충돌 항목)를 남긴다.
        #  차단 동작(candidate None · method none · reason spec_conflict)은 종전과 100% 같아야 한다.
        p = make_product(code="171", name="오스람 안정기내장형램프 20W E26, 주광색, 25개", brand="오스람", price=38840)
        cands = [cand(111, "오스람 안정기내장형램프 20W E26, 주광색, 6개", 19000, rocket=True)]
        m = sp.match_product(p, cands, pinned_product_id="111")
        self.assertIsNone(m.candidate)
        self.assertEqual(m.method, "none")
        self.assertEqual(m.reason, "spec_conflict")
        self.assertIsNone(m.alternatives)
        self.assertEqual(
            m.conflict_detail,
            {
                "productId": "111",
                "productName": "오스람 안정기내장형램프 20W E26, 주광색, 6개",
                "productPrice": 19000,
                "ratio": round(19000 / 38840, 3),
                "conflicts": ["cnt"],
            },
        )

    def test_pinned_spec_conflict_detail_ratio_none_without_current_price(self):
        # 현재가가 없거나 0이면 비율은 계산하지 않는다(None) — 후보 가격·충돌 항목은 그대로 기록.
        p = make_product(code="171", name="락앤락 음식물 쓰레기통, 브라운, 2개", brand="락앤락", price=0)
        cands = [cand(111, "락앤락 음식물 쓰레기통", 12000)]
        m = sp.match_product(p, cands, pinned_product_id="111")
        self.assertIsNone(m.candidate)
        self.assertEqual(m.reason, "spec_conflict")
        self.assertEqual(m.conflict_detail["productId"], "111")
        self.assertEqual(m.conflict_detail["productPrice"], 12000)
        self.assertIsNone(m.conflict_detail["ratio"])
        self.assertEqual(m.conflict_detail["conflicts"], ["cnt"])

    def test_pinned_conflict_detail_does_not_change_successful_pin_match(self):
        # 충돌이 없는 핀 일치 후보는 종전처럼 후보를 그대로 채택하고 conflict_detail은 비어 있다.
        p = make_product(code="087", name="퐁퐁 베이킹소다 주방세제 깔끔한 민트향 리필형, 1.2L × 2개", brand="퐁퐁", price=5490)
        cands = [cand(111, "퐁퐁 베이킹소다 주방세제 깔끔한 민트향 리필형, 1.2L x 2개", 5490, rocket=True)]
        m = sp.match_product(p, cands, pinned_product_id="111")
        self.assertIsNotNone(m.candidate)
        self.assertEqual(str(m.candidate["productId"]), "111")
        self.assertEqual(m.method, "product_id")
        self.assertIsNone(m.reason)
        self.assertIsNone(m.conflict_detail)

    def test_missing_option_on_candidate_is_not_a_conflict(self):
        # 2026-12-31 P0: >1 다팩 수량 토큰이 후보에 없으면 '개수 누락'으로 차단한다.
        self.assertIn("cnt", sp.spec_conflicts("락앤락 음식물 쓰레기통, 브라운, 2개", "락앤락 음식물 쓰레기통"))
        self.assertIn("cnt", sp.spec_conflicts("코코도르 디퓨저, 프렌치라벤더, 200ml, 5개", "코코도르 디퓨저 프렌치라벤더 200ml"))
        # 단품(1개) 표기는 후보에 없어도 충돌이 아니다(단품/최저 옵션 가격과 같을 수 있음).
        self.assertEqual(sp.spec_conflicts("락앤락 음식물 쓰레기통, 브라운, 1개", "락앤락 음식물 쓰레기통"), [])

    def test_multipack_missing_quantity_on_candidate_is_blocked(self):
        # 회귀: #338 다슈 컬크림 2개 18,500→11,340 (단품 가격으로 덮어쓰기 차단)
        p = make_product(code="338", name="다슈 데일리 볼륨 업 컬크림, 150ml, 2개", brand="다슈", price=18500)
        cands = [cand(111, "다슈 데일리 볼륨 업 컬크림", 11340, rocket=True)]
        self.assertIn("cnt", sp.spec_conflicts(p["name"], cands[0]["productName"]))
        m = sp.match_product(p, cands)
        self.assertIsNone(m.candidate)
        self.assertEqual(m.reason, "spec_conflict")
        # 고정 productId가 있어도 수량 누락 후보는 차단
        mp = sp.match_product(p, cands, pinned_product_id="111")
        self.assertIsNone(mp.candidate)
        self.assertEqual(mp.reason, "spec_conflict")

    def test_partial_quantity_overlap_is_still_a_conflict(self):
        # 회귀: #430 '10개입, 5개' vs '10개입, 3개' — 10개입이 겹쳐도 개수 집합이 다르면 충돌
        a = "미마 보건용 마스크 성인용 KF94, 10개입, 5개, 흰색"
        b = "미마 보건용 마스크 성인용 KF94, 10개입, 3개, 흰색"
        self.assertIn("cnt", sp.spec_conflicts(a, b))
        self.assertEqual(sp.spec_conflicts(a, a), [])
        p = make_product(code="430", name=a, brand="미마", price=31450)
        m = sp.match_product(p, [cand(111, b, 21090, rocket=True)])
        self.assertIsNone(m.candidate)
        self.assertEqual(m.reason, "spec_conflict")

    def test_length_meter_conflict_blocks(self):
        # 회귀: #509 멀티탭 7m→5m (길이 단위 'm' 누락 버그)
        a = "아이정 4000W 고용량 멀티탭 누전차단 3구 과부하포함, 7m, 그레이, 1개"
        b = "아이정 4000W 고용량 멀티탭 누전차단 3구 과부하포함, 5m, 그레이, 1개"
        self.assertEqual(sp.extract_spec_attributes("멀티탭 7m")["len"], {7000})
        self.assertIn("len", sp.spec_conflicts(a, b))
        p = make_product(code="509", name=a, brand="아이정", price=57320)
        m = sp.match_product(p, [cand(111, b, 48240, rocket=True)])
        self.assertIsNone(m.candidate)
        self.assertEqual(m.reason, "spec_conflict")

    def test_extract_spec_attributes_normalizes_units(self):
        a = sp.extract_spec_attributes("퐁퐁 주방세제, 1.2L × 2개")
        self.assertEqual(a["vol"], {1200.0})
        self.assertEqual(a["cnt"], {2})
        b = sp.extract_spec_attributes("매트 90 x 150 cm, 두께 12mm")
        self.assertEqual(b["dims"], {(900, 1500)})
        self.assertEqual(b["len"], {12})
        c = sp.extract_spec_attributes("수건 180g 40수 코마사")
        self.assertEqual(c["wt"], {180.0})
        self.assertEqual(c["tier"], {40})

    def test_duplicate_product_id_is_deduplicated_not_ambiguous(self):
        # 2026-12-30 실측: 같은 productId가 검색 응답에 2~3번 중복으로 와서 '모호'로 오판됐다
        p = make_product(code="172", name="코멧 3단 책장, 화이트", brand="코멧")
        dup = cand(2160094975, "코멧 3단 책장", 29900, rocket=True)
        cands = [dup, dict(dup), dict(dup), cand(999, "코멧 앵글 선반 3단", 25900, rocket=True)]
        m = sp.match_product(p, cands)
        self.assertEqual(m.method, "name_fuzzy")
        self.assertEqual(str(m.candidate["productId"]), "2160094975")
        self.assertIsNone(m.reason)

    def test_two_distinct_product_ids_with_same_name_are_still_ambiguous(self):
        p = make_product(code="172", name="코멧 3단 책장, 화이트", brand="코멧")
        cands = [cand(1, "코멧 3단 책장", 29900, rocket=True), cand(2, "코멧 3단 책장", 31000, rocket=True)]
        m = sp.match_product(p, cands)
        self.assertIsNone(m.candidate)
        self.assertEqual(m.reason, "ambiguous_match")
        self.assertEqual(len(m.alternatives), 2)

    def test_core_name_strips_option_clause_brackets_and_promo(self):
        self.assertEqual(sp.core_name("락앤락 음식물 쓰레기통, 브라운, 2개"), "락앤락 음식물 쓰레기통")
        self.assertEqual(
            sp.core_name("삼성전자 블루스카이 3100 공기청정기 33.1㎡ AP70F03102RTD (그레이지+어스브라운)"),
            "삼성전자 블루스카이 3100 공기청정기 33.1㎡ AP70F03102RTD",
        )
        self.assertEqual(sp.core_name("코코도르 디퓨저 무료배송, 프렌치라벤더"), "코코도르 디퓨저")


# ===========================================================================
# 5-1. 검색어 50자 자동 축약 — 쿠팡 API 400 "keyword maximum length is 50"
# ===========================================================================
class TestKeywordLimit(unittest.TestCase):
    # 실제 실호출(Actions 52681791601)에서 400이 났던 #151 · #152 · #159 원문
    LONG_CASES = {
        "151": ("쾌청 책상 유리대용 테이블 매트 데스크 패드 모서리 라운딩, 투명, 60cm x 60cm x 2mm, 1개", "쾌청"),
        "152": ("야스트 가죽 데스크 매트 책상 패드 테이블 논슬립 와이드 대형 마우스 장패드, 라이트 그레이", "야스트"),
        "159": ("아이리스 국내생산 시스템 수납함 슬라이딩 서랍장 BC-370, 1단, 클리어 + 화이트, 3개", "아이리스"),
    }

    def test_normalize_short_keyword_unchanged(self):
        self.assertEqual(sp.normalize_search_keyword("퐁퐁 주방세제 1.2L"), "퐁퐁 주방세제 1.2L")
        self.assertEqual(sp.normalize_search_keyword("  퐁퐁   주방세제 "), "퐁퐁 주방세제")
        self.assertEqual(sp.normalize_search_keyword(""), "")

    def test_normalize_enforces_limit_for_any_input(self):
        inputs = [
            "가" * 80,
            "가" * 200,
            "a b " * 40,
            "쿠팡 " * 60,
            "A-1 " * 30,
            "(" * 5 + "테스트" * 30,
            "쉼표, 많음, " * 15,
            "  공백   많은   상품명 " * 10,
        ]
        for raw in inputs:
            kw = sp.normalize_search_keyword(raw)
            self.assertGreater(len(kw), 0, f"빈 키워드: {raw[:20]!r}")
            self.assertLessEqual(len(kw), 50, f"{len(kw)}자: {kw!r}")
            self.assertEqual(kw, sp.normalize_search_keyword(kw))  # 멱등

    def test_normalize_single_long_word_hard_cut(self):
        kw = sp.normalize_search_keyword("가" * 120)
        self.assertEqual(len(kw), 50)
        self.assertEqual(sp.normalize_search_keyword("A" * 51), "A" * 50)

    def test_normalize_max_len_parameter(self):
        raw = "가나다라마바사 아자차카타파하"
        self.assertLessEqual(len(sp.normalize_search_keyword(raw, max_len=10)), 10)
        self.assertEqual(sp.normalize_search_keyword(raw, max_len=100), raw)

    def test_normalize_trims_on_word_boundary_without_dangling_connector(self):
        name, brand = self.LONG_CASES["151"]
        kw = sp.normalize_search_keyword(name, brand)
        self.assertLessEqual(len(kw), 50)
        self.assertTrue(kw.startswith("쾌청 "))
        self.assertFalse(kw.endswith((" x", " ×", " /", " +", ",", "-")))
        # 단어 중간 절단 금지 — 원문에 없는 토막("2m" 등)이 끝에 남지 않는다
        self.assertNotIn("2m", kw)
        # 단어 경계 절단이므로 원문 단어들로만 구성된다
        for token in kw.split():
            self.assertIn(token, name)

    def test_normalize_preserves_brand_and_model(self):
        kw = sp.normalize_search_keyword(*self.LONG_CASES["159"])
        self.assertLessEqual(len(kw), 50)
        self.assertIn("아이리스", kw)
        self.assertIn("BC-370", kw)
        self.assertNotIn(",", kw)

    def test_normalize_removes_bracket_commentary_when_over_limit(self):
        name = "삼성전자 블루스카이 3100 공기청정기 33.1㎡ AP70F03102RTD (그레이지+어스브라운)"
        kw = sp.normalize_search_keyword(name, "삼성전자")
        self.assertLessEqual(len(kw), 50)
        self.assertIn("AP70F03102RTD", kw)
        self.assertNotIn("그레이지", kw)

    def test_normalize_strips_quantity_tail(self):
        name = "야스트 가죽 데스크 매트 책상 패드 테이블 논슬립 와이드 대형 마우스 장패드, 라이트 그레이"
        kw = sp.normalize_search_keyword(name, "야스트")
        self.assertLessEqual(len(kw), 50)
        self.assertTrue(kw.endswith("라이트 그레이"))

    def test_normalize_keeps_inline_model_slash(self):
        name = "필립스 소닉케어 3100 시리즈 더블핸들 전동칫솔 2종 세트, HX4039/23, 블랙, 화이트, 1세트"
        kw = sp.normalize_search_keyword(name, "필립스")
        self.assertLessEqual(len(kw), 50)
        self.assertIn("HX4039/23", kw)

    def test_normalize_reinserts_model_dropped_by_trim(self):
        name = "스피디 슬림핏 PD 20W 고속 보조배터리 10000mAh + C타입 케이블, SPE-B2PA10DPQ, 블랙"
        kw = sp.normalize_search_keyword(name, "스피디")
        self.assertLessEqual(len(kw), 50)
        self.assertIn("스피디", kw)
        self.assertIn("SPE-B2PA10DPQ", kw)

    def test_real_151_152_159_names_are_clamped(self):
        for code, (name, brand) in self.LONG_CASES.items():
            prod = make_product(code=code, name=name, brand=brand)
            kw = sp.build_search_keyword(prod)
            self.assertGreater(len(kw), 0, f"#{code} keyword 비어 있음")
            self.assertLessEqual(len(kw), 50, f"#{code} keyword {len(kw)}자")
            self.assertIn(brand, kw, f"#{code} 브랜드 누락")
            self.assertEqual(kw, sp.normalize_search_keyword(kw))  # 멱등
            self.assertEqual(sp.build_keyword(prod), kw)           # 하위호환 별칭

    def test_core_query_drops_option_clause(self):
        p = make_product(code="175", name="코코도르 디퓨저, 프렌치라벤더, 200ml, 5개", brand="코코도르")
        self.assertEqual(sp.build_search_keyword(p), "코코도르 디퓨저")
        p151 = make_product(code="151", name=self.LONG_CASES["151"][0], brand="쾌청")
        kw = sp.build_search_keyword(p151)
        self.assertEqual(kw, "쾌청 책상 유리대용 테이블 매트 데스크 패드 모서리 라운딩")
        self.assertNotIn("60cm", kw)
        self.assertNotIn("투명", kw)

    def test_core_query_keeps_model_code_from_option_clause(self):
        p = make_product(
            code="147",
            name="PLEIGO 무선 저소음 휴대용 파스텔 슬림 블루투스 키보드, 블랙, KB10, 제조사축",
            brand="PLEIGO",
        )
        kw = sp.build_search_keyword(p)
        self.assertIn("PLEIGO", kw)
        self.assertIn("KB10", kw)
        self.assertNotIn("블랙", kw)
        self.assertLessEqual(len(kw), 50)

    def test_alt_keyword_prefers_model_code_then_first_tokens(self):
        p159 = make_product(code="159", name=self.LONG_CASES["159"][0], brand="아이리스")
        self.assertEqual(sp.build_alt_search_keyword(p159, sp.build_search_keyword(p159)), "아이리스 BC-370")
        p208 = make_product(
            code="208",
            name="아머렉스 UV자외선차단 3단자동우산 접이식 암막 우양산 자동 3단 우산",
            brand="아머렉스",
        )
        self.assertEqual(
            sp.build_alt_search_keyword(p208, sp.build_search_keyword(p208)),
            "아머렉스 UV자외선차단 3단자동우산 접이식",
        )
        # 보조 검색어가 핵심 검색어와 같아지면 빈 문자열(중복 호출 방지)
        p = make_product(name="락앤락 음식물 쓰레기통", brand="락앤락")
        kw = sp.build_search_keyword(p)
        self.assertEqual(sp.build_alt_search_keyword(p, kw), "")

    def test_live_sync_retries_with_alt_keyword_after_no_confident_match(self):
        tmpdir = Path(tempfile.mkdtemp())
        product = make_product()
        data_path = write_data(tmpdir, [product])
        report_dir = tmpdir / "reports"
        good = cand(111, "퐁퐁 베이킹소다 주방세제 깔끔한 민트향 리필형 1.2L x 2개", 4990, rocket=True)
        wrong = cand(999, "전혀 다른 상품", 1000, rocket=False)
        transport = FakeTransport([json_resp(search_ok([wrong])), json_resp(search_ok([good]))])
        code, out, _clock = run_main(
            [
                "--data", str(data_path),
                "--report-dir", str(report_dir),
                "--min-interval", "0",
                "--today", "2026-12-30",
                "--codes", "087",
            ],
            transport,
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(transport.calls), 2)
        primary = urllib.parse.parse_qs(transport.calls[0]["url"].split("?", 1)[1])["keyword"][0]
        alt = urllib.parse.parse_qs(transport.calls[1]["url"].split("?", 1)[1])["keyword"][0]
        self.assertEqual(primary, sp.build_search_keyword(product))
        self.assertEqual(alt, sp.build_alt_search_keyword(product, primary))
        self.assertNotEqual(primary, alt)
        self.assertIn("[재검색] #087", out)
        report = json.loads((report_dir / "diff_report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["records"][0]["status"], "pending_1of2")
        self.assertEqual(report["summary"]["alt_queries"], 1)

    def test_long_override_keyword_is_also_clamped(self):
        prod = make_product()
        kw = sp.build_search_keyword(prod, "커스텀 " * 30)
        self.assertGreater(len(kw), 0)
        self.assertLessEqual(len(kw), 50)
        self.assertEqual(sp.build_keyword(prod, "커스텀 검색어"), "커스텀 검색어")

    def test_all_1000_reference_products_keyword_within_limit(self):
        data, _ = sp.load_data_js(sp.REFERENCE_DATA_PATH)
        products = data["products"]
        self.assertEqual(len(products), 1037)
        kws = [sp.build_search_keyword(p) for p in products]
        self.assertEqual(len(kws), 1037)
        self.assertEqual(sum(1 for k in kws if not k.strip()), 0, "빈 키워드 존재")
        over = [(p["code"], len(k)) for p, k in zip(products, kws) if len(k) > 50]
        self.assertEqual(over, [], "50자 초과 상품 존재")
        self.assertLessEqual(max(len(k) for k in kws), 50)
        # 매핑 keyword(override) 경로도 동일하게 50자 이하
        kws_override = [sp.build_search_keyword(p, p.get("kw")) for p in products]
        self.assertTrue(all(0 < len(k) <= 50 for k in kws_override))
        # 실제 400이 났던 #151 · #152 · #159 재확인
        by_code = {p["code"]: p for p in products}
        for code, (name, brand) in self.LONG_CASES.items():
            self.assertEqual(by_code[code]["name"], name)
            kw = sp.build_search_keyword(by_code[code])
            self.assertTrue(0 < len(kw) <= 50)
            self.assertIn(brand, kw)

    def test_search_products_clamps_keyword_on_the_wire(self):
        transport = FakeTransport([json_resp(search_ok([cand(111, "테스트 상품", 1000)]))])
        client = cc.CoupangClient(
            "AKTEST1234", "SKTEST5678", transport=transport,
            utcnow=lambda: FIXED_NOW, sleep=lambda s: None, monotonic=lambda: 0.0, jitter_ratio=0.0,
        )
        long_kw = self.LONG_CASES["151"][0]
        client.search_products(long_kw)
        url = transport.calls[0]["url"]
        sent_query = url.split("?", 1)[1]
        sent = urllib.parse.parse_qs(sent_query)["keyword"][0]
        self.assertLessEqual(len(sent), 50)
        self.assertEqual(sent, sp.normalize_search_keyword(long_kw))
        # 서명도 실제 전송된(축약된) query 기준
        self.assertEqual(
            transport.calls[0]["headers"]["Authorization"],
            cc.generate_authorization("GET", cc.SEARCH_PATH, sent_query, "AKTEST1234", "SKTEST5678", now=FIXED_NOW),
        )

    def test_live_sync_sends_clamped_keyword_for_long_name(self):
        tmpdir = Path(tempfile.mkdtemp())
        name, brand = self.LONG_CASES["151"]
        product = make_product(code="151", name=name, brand=brand, pid="deskmat-kyecheong-glass-60x60")
        data_path = write_data(tmpdir, [product])
        report_dir = tmpdir / "reports"
        good = cand(111, name, 21990, rocket=True)
        transport = FakeTransport([json_resp(search_ok([good]))])
        code, _out, _clock = run_main(
            [
                "--data", str(data_path),
                "--report-dir", str(report_dir),
                "--min-interval", "0",
                "--today", "2026-12-30",
                "--codes", "151",
            ],
            transport,
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(transport.calls), 1)
        sent = urllib.parse.parse_qs(transport.calls[0]["url"].split("?", 1)[1])["keyword"][0]
        self.assertLessEqual(len(sent), 50)
        self.assertEqual(sent, sp.build_search_keyword(product))
        report = json.loads((report_dir / "diff_report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["records"][0]["status"], "pending_1of2")
        self.assertEqual(report["summary"]["failed"], 0)


# ===========================================================================
# 6. 문구(meta) 규칙 — 빠른배송 통일
# ===========================================================================
class TestMetaRules(unittest.TestCase):
    def test_sanitize_delivery_wording(self):
        self.assertEqual(sp.sanitize_delivery_wording("로켓배송"), "빠른배송")
        self.assertEqual(sp.sanitize_delivery_wording("로켓 배송 상품"), "빠른배송 상품")
        self.assertEqual(sp.sanitize_delivery_wording("로켓"), "빠른")
        self.assertNotIn("로켓", sp.sanitize_delivery_wording("로켓배송 · 로켓 배송 · 로켓"))

    def test_set_meta_delivery_inserts_before_price_note_or_date(self):
        base = "리뷰 10개 · 1.5L · 가격 변동 가능 · 12월 26일 기준"
        self.assertEqual(
            sp.set_meta_delivery(base, True),
            "리뷰 10개 · 1.5L · 빠른배송 · 가격 변동 가능 · 12월 26일 기준",
        )
        plain = "리뷰 10개 · 1.5L · 12월 26일 기준"
        self.assertEqual(sp.set_meta_delivery(plain, True), "리뷰 10개 · 1.5L · 빠른배송 · 12월 26일 기준")
        with_fast = "리뷰 10개 · 빠른배송 · 12월 26일 기준"
        self.assertEqual(sp.set_meta_delivery(with_fast, False), "리뷰 10개 · 12월 26일 기준")

    def test_legacy_wording_in_meta_is_replaced(self):
        out = sp.set_meta_delivery("리뷰 10개 · 로켓배송 · 12월 25일 기준", True)
        self.assertEqual(out, "리뷰 10개 · 빠른배송 · 12월 25일 기준")
        self.assertNotIn("로켓", out)

    def test_set_meta_date(self):
        self.assertEqual(sp.set_meta_date("리뷰 10개 · 12월 26일 기준", "2026-12-30"), "리뷰 10개 · 12월 30일 기준")
        self.assertEqual(sp.set_meta_date("리뷰 10개", "2027-01-05"), "리뷰 10개 · 1월 5일 기준")

    def test_set_meta_reviews_only_when_token_exists(self):
        self.assertEqual(
            sp.set_meta_reviews("리뷰 76,127개 · 1.2L · 12월 26일 기준", 77000),
            "리뷰 77,000개 · 1.2L · 12월 26일 기준",
        )
        self.assertEqual(sp.set_meta_reviews("1.2L · 12월 26일 기준", 77000), "1.2L · 12월 26일 기준")

    def test_set_meta_soldout_prefix(self):
        self.assertEqual(sp.set_meta_soldout("리뷰 10개 · 12월 26일 기준", 1), "일시품절 · 리뷰 10개 · 12월 26일 기준")
        self.assertEqual(sp.set_meta_soldout("일시품절 · 리뷰 10개 · 12월 26일 기준", 0), "리뷰 10개 · 12월 26일 기준")


# ===========================================================================
# 6b. 가격 변경 시 unit·meta·con·fit 문구 자동 동기화 (2026-12-30)
# ===========================================================================
class TestUnitPriceSync(unittest.TestCase):
    def test_one_each_price_applied_directly_when_amount_equals_price(self):
        p = make_product(
            price=7800,
            meta="리뷰 1,299개 · 1개당 7,800원 · 빠른배송 · 12월 25일 기준",
        )
        p["unit"] = "1개당 7,800원"
        rec = sp.apply_candidate(p, cand(111, p["name"], 9990, rocket=True), today="2026-12-30")
        self.assertEqual(rec["status"], "price_up")
        self.assertEqual(p["unit"], "1개당 9,990원")
        self.assertEqual(p["meta"], "리뷰 1,299개 · 1개당 9,990원 · 빠른배송 · 12월 30일 기준")
        self.assertEqual(rec["stale_price_warnings"], [])

    def test_100ml_ratio_rescale_and_meta_sync(self):
        p = make_product(price=5490)
        p["meta"] = "리뷰 76,127개 · 100ml당 약 229원 · 빠른배송 · 12월 26일 기준"
        rec = sp.apply_candidate(p, cand(111, p["name"], 4990, rocket=True), today="2026-12-30")
        self.assertEqual(rec["status"], "price_down")
        self.assertEqual(p["unit"], "100ml당 약 208원")  # 229 × 4990/5490 = 208.14 → 208
        self.assertEqual(p["meta"], "리뷰 76,127개 · 100ml당 약 208원 · 빠른배송 · 12월 30일 기준")

    def test_10_per_sheet_ratio_rescale(self):
        p = make_product(
            price=14210,
            meta="리뷰 31,098개 · 10매당 약 474원 · 빠른배송 · 12월 25일 기준",
        )
        p["unit"] = "10매당 약 474원"
        sp.apply_candidate(p, cand(111, p["name"], 15900, rocket=True), today="2026-12-30")
        self.assertEqual(p["unit"], "10매당 약 530원")  # 474 × 15900/14210 = 530.37 → 530
        self.assertIn("10매당 약 530원", p["meta"])

    def test_ratio_rescale_rounds_half_up(self):
        p = make_product(price=22200)
        p["unit"] = "100g당 약 222원"
        sp.apply_candidate(p, cand(111, p["name"], 15050, rocket=True), today="2026-12-30")
        self.assertEqual(p["unit"], "100g당 약 151원")  # 222 × 15050/22200 = 150.5 → 반올림 151

    def test_set_per_unit_scales_when_amount_differs_from_price(self):
        p = make_product(
            price=9920,
            meta="리뷰 47,058개 · 1세트당 약 4,960원 · 빠른배송 · 12월 25일 기준",
        )
        p["unit"] = "1세트당 약 4,960원"  # 2세트 9,920원 → 1세트당 4,960원
        sp.apply_candidate(p, cand(111, p["name"], 10570, rocket=True), today="2026-12-30")
        self.assertEqual(p["unit"], "1세트당 약 5,285원")
        self.assertIn("1세트당 약 5,285원", p["meta"])

    def test_meta_unit_token_with_different_scale_is_synced(self):
        # unit 은 100ml당, meta 는 10ml당 토큰(unitRaw 유래) — 둘 다 같은 비율로 환산
        p = make_product(price=27450)
        p["unit"] = "100ml당 약 920원"
        p["meta"] = "리뷰 85,070개 · 10ml당 약 92원 · 빠른배송 · 12월 25일 기준"
        sp.apply_candidate(p, cand(111, p["name"], 18900, rocket=True), today="2026-12-30")
        self.assertEqual(p["unit"], "100ml당 약 630원")  # 총 3,000ml → 18,900÷30 = 630
        self.assertEqual(p["meta"], "리뷰 85,070개 · 10ml당 약 63원 · 빠른배송 · 12월 30일 기준")

    def test_con_exact_old_price_string_is_replaced(self):
        p = make_product(price=77670)
        p["unit"] = "1개당 77,670원"
        p["meta"] = "리뷰 1,018개 · 1개당 77,670원 · 12월 25일 기준"
        p["con"] = "77,670원으로 부담이 있고 접었을 때도 부피가 큼"
        rec = sp.apply_candidate(p, cand(111, p["name"], 64900, rocket=True), today="2026-12-30")
        self.assertEqual(p["unit"], "1개당 64,900원")
        self.assertIn("1개당 64,900원", p["meta"])
        self.assertEqual(p["con"], "64,900원으로 부담이 있고 접었을 때도 부피가 큼")
        self.assertEqual(rec["stale_price_warnings"], [])

    def test_con_per_unit_amount_is_rescaled(self):
        p = make_product(price=26010)
        p["unit"] = "1개당 약 4,335원"
        p["meta"] = "리뷰 13,409개 · 1개당 약 4,335원 · 12월 25일 기준"
        p["con"] = "일회용이라 계속 사야 하고 1개당 약 4,335원이라 수건보다 단가가 높음"
        sp.apply_candidate(p, cand(111, p["name"], 19400, rocket=True), today="2026-12-30")
        self.assertEqual(p["con"], "일회용이라 계속 사야 하고 1개당 약 3,233원이라 수건보다 단가가 높음")

    def test_unit_parenthetical_old_price_is_replaced(self):
        p = make_product(price=30500)
        p["unit"] = "1개당 약 847원 (30,500원÷36)"
        p["meta"] = "리뷰 900,896개 · 1개당 약 847원 · 빠른배송 · 12월 25일 기준"
        sp.apply_candidate(p, cand(111, p["name"], 21810, rocket=True), today="2026-12-30")
        self.assertEqual(p["unit"], "1개당 약 606원 (21,810원÷36)")
        self.assertIn("1개당 약 606원", p["meta"])

    def test_unit_and_unitPrice_total_token_without_per_unit_word(self):
        p = make_product(price=9800)
        p["unit"] = "1세트 · 9,800원"
        p["unitPrice"] = "1세트 · 9,800원"
        p["meta"] = "리뷰 37,287개 · 1세트 · 9,800원 · 빠른배송 · 12월 26일 기준"
        sp.apply_candidate(p, cand(111, p["name"], 10800, rocket=True), today="2026-12-30")
        self.assertEqual(p["unit"], "1세트 · 10,800원")
        self.assertEqual(p["unitPrice"], "1세트 · 10,800원")
        self.assertEqual(p["meta"], "리뷰 37,287개 · 1세트 · 10,800원 · 빠른배송 · 12월 30일 기준")

    def test_unitPrice_field_is_synced_with_unit(self):
        p = make_product(price=5490)
        p["unitPrice"] = "100ml당 약 229원"
        sp.sync_price_texts(p, 5490, 4990)
        self.assertEqual(p["unit"], "100ml당 약 208원")
        self.assertEqual(p["unitPrice"], "100ml당 약 208원")

    def test_missing_approx_marker_is_added_when_rounded(self):
        p = make_product(price=13020)
        p["unit"] = "100ml당 130원"
        sp.sync_price_texts(p, 13020, 10570)
        # 130 × 10570/13020 = 105.54 → 106 (정수가 아니므로 '약' 추가)
        self.assertEqual(p["unit"], "100ml당 약 106원")

    def test_ambiguous_price_phrase_is_recorded_as_warning(self):
        p = make_product(price=110670)
        p["unit"] = "뉴 시그니처9"
        p["meta"] = "리뷰 2,940개 · 뉴 시그니처9 · 빠른배송 · 12월 25일 기준"
        p["con"] = "사이즈·두께를 침대에 맞춰 확인해야 하고 11만 원대 결제 부담이 있음"
        rec = sp.apply_candidate(p, cand(111, p["name"], 129000, rocket=True), today="2026-12-30")
        self.assertEqual(rec["status"], "price_up")
        self.assertEqual(p["con"], "사이즈·두께를 침대에 맞춰 확인해야 하고 11만 원대 결제 부담이 있음")
        self.assertTrue(any("11만 원대" in w for w in rec["stale_price_warnings"]))

    def test_unchanged_price_leaves_unit_and_meta_untouched(self):
        p = make_product(price=5490)
        before_unit = p["unit"]
        rec = sp.apply_candidate(p, cand(111, p["name"], 5490, rocket=True), today="2026-12-30")
        self.assertEqual(rec["status"], "unchanged")
        self.assertEqual(p["unit"], before_unit)
        self.assertEqual(rec["stale_price_warnings"], [])

    def test_invalid_old_price_does_not_touch_texts(self):
        p = make_product(price=5490)
        before = copy.deepcopy(p)
        self.assertEqual(sp.sync_price_texts(p, 0, 4990), [])
        self.assertEqual(sp.sync_price_texts(p, 5490, 0), [])
        self.assertEqual(sp.sync_price_texts(p, True, 4990), [])
        self.assertEqual(p, before)

    # ---- 2027-01-01: pros·bc 구 단가/구 가격 잔존 버그 근본 패치 ----
    def test_pros_and_bc_per_unit_amounts_are_rescaled_issue_101(self):
        # #101: 8,910원 → 9,900원 (20개). unit·meta는 495원으로 갱신됐지만 pros·bc에 446원이 남았던 사례
        p = make_product(
            code="101",
            name="네이쳐리빙 논슬립 코팅 1단 바지걸이, 그레이, 20개",
            brand="네이쳐리빙",
            price=8910,
            meta="리뷰 53,171개 · 1개당 약 446원 · 빠른배송 · 12월 26일 기준",
        )
        p["unit"] = "1개당 약 446원"
        p["pros"] = "개당 446원으로 집게 없이 바지를 걸어 옷장 공간을 아껴요"
        p["bc"] = [
            "1단 바지걸이 20개라 옷장 봉 길이와 옷장 높이를 확인하세요.",
            "논슬립 코팅이라 두꺼운 패딩·치마는 걸기 어려울 수 있어요.",
            "집게 없이 거는 방식이라 바지가 벗겨지거나 자국이 남는지 후기와 1개당 약 446원을 확인하세요.",
        ]
        rec = sp.apply_candidate(p, cand(111, p["name"], 9900, rocket=True), today="2027-01-01")
        self.assertEqual(rec["status"], "price_up")
        self.assertEqual(p["unit"], "1개당 약 495원")
        self.assertIn("1개당 약 495원", p["meta"])
        self.assertEqual(p["pros"], "개당 약 495원으로 집게 없이 바지를 걸어 옷장 공간을 아껴요")
        self.assertEqual(
            p["bc"][2],
            "집게 없이 거는 방식이라 바지가 벗겨지거나 자국이 남는지 후기와 1개당 약 495원을 확인하세요.",
        )
        self.assertEqual(p["bc"][0], "1단 바지걸이 20개라 옷장 봉 길이와 옷장 높이를 확인하세요.")
        self.assertEqual(rec["stale_price_warnings"], [])

    def test_pros_per_unit_amount_without_leading_one_is_rescaled_issue_105(self):
        # #105: 100g당 104원 → 100g당 약 195원 (10,390 → 19,490)
        p = make_product(price=10390)
        p["unit"] = "100g당 104원"
        p["meta"] = "리뷰 25,593개 · 100g당 104원 · 빠른배송 · 12월 26일 기준"
        p["pros"] = "참나무 장작 10kg, 100g당 104원이라 캠핑·난로용으로 넉넉해요"
        sp.sync_price_texts(p, 10390, 19490)
        self.assertEqual(p["unit"], "100g당 약 195원")
        self.assertEqual(p["pros"], "참나무 장작 10kg, 100g당 약 195원이라 캠핑·난로용으로 넉넉해요")

    def test_pros_per_unit_amount_with_mid_price_history_issue_111(self):
        # #111: 직전가 18,100원(40개 → 453원)에서 19,090원(477원)으로 오른 뒤 pros에 453원 잔존
        p = make_product(price=18100)
        p["unit"] = "1개당 약 453원"
        p["meta"] = "리뷰 18,033개 · 1개당 약 453원 · 12월 26일 기준"
        p["pros"] = "1개당 453원으로 40개를 넉넉히 써요"
        sp.sync_price_texts(p, 18100, 19090)
        self.assertEqual(p["unit"], "1개당 약 477원")
        self.assertEqual(p["pros"], "1개당 약 477원으로 40개를 넉넉히 써요")

    def test_pros_exact_old_price_string_is_replaced_issue_016(self):
        # #016: 7,110원 → 13,800원 — pros의 총가격 문자열
        p = make_product(price=7110)
        p["unit"] = ""
        p["meta"] = "리뷰 2,478개 · 디지털 · 건전지 포함 · 빠른배송 · 12월 26일 기준"
        p["pros"] = "7,110원에 건전지까지 포함, 숫자로 보고 가습·제습을 맞춰요"
        rec = sp.apply_candidate(p, cand(111, p["name"], 13800, rocket=True), today="2027-01-01")
        self.assertEqual(p["pros"], "13,800원에 건전지까지 포함, 숫자로 보고 가습·제습을 맞춰요")
        self.assertEqual(rec["stale_price_warnings"], [])

    def test_pros_exact_old_price_string_issue_882_per_set_wording(self):
        # #882: "1세트에 11,330원이에요" → 11,900원
        p = make_product(price=11330)
        p["unit"] = "1세트당 11,330원"
        p["meta"] = "리뷰 100개 · 1세트당 11,330원 · 12월 25일 기준"
        p["pros"] = "번호대로 색칠해 완성하는 명화, 1세트에 11,330원이에요"
        sp.sync_price_texts(p, 11330, 11900)
        self.assertEqual(p["pros"], "번호대로 색칠해 완성하는 명화, 1세트에 11,900원이에요")
        self.assertEqual(p["unit"], "1세트당 11,900원")

    def test_bc_every_element_is_rescaled_and_non_strings_preserved(self):
        p = make_product(price=17640)
        p["unit"] = "1개당 882원"
        p["meta"] = "리뷰 5,435개 · 1개당 882원 · 빠른배송 · 12월 25일 기준"
        p["bc"] = [
            "1매당 882원이라 낱개로 따로 사는 것과 비교해 보세요.",
            "가격 언급 없음 — 재질과 두께를 확인하세요.",
            {"note": "비문자열 요소는 그대로"},
            "20매 한 팩이 17,640원이고 낱개 포장 여부를 확인하세요.",
        ]
        bc_before = copy.deepcopy(p["bc"])
        sp.sync_price_texts(p, 17640, 23000)
        self.assertEqual(p["bc"][0], "1매당 1,150원이라 낱개로 따로 사는 것과 비교해 보세요.")
        self.assertEqual(p["bc"][1], bc_before[1])
        self.assertEqual(p["bc"][2], bc_before[2])
        self.assertEqual(p["bc"][3], "20매 한 팩이 23,000원이고 낱개 포장 여부를 확인하세요.")
        self.assertIsInstance(p["bc"], list)
        self.assertEqual(len(p["bc"]), 4)

    def test_pros_and_bc_approximate_phrase_left_untouched_with_warning(self):
        p = make_product(price=110670)
        p["unit"] = "뉴 시그니처9"
        p["meta"] = "리뷰 2,940개 · 뉴 시그니처9 · 빠른배송 · 12월 25일 기준"
        p["pros"] = "11만 원대 가격으로 살 수 있는 매트리스"
        p["bc"] = ["11만 원대 예산이면 배송·설치비까지 확인하세요."]
        rec = sp.apply_candidate(p, cand(111, p["name"], 129000, rocket=True), today="2027-01-01")
        self.assertEqual(p["pros"], "11만 원대 가격으로 살 수 있는 매트리스")
        self.assertEqual(p["bc"], ["11만 원대 예산이면 배송·설치비까지 확인하세요."])
        self.assertTrue(any("pros" in w and "11만 원대" in w for w in rec["stale_price_warnings"]))
        self.assertTrue(any("bc[0]" in w and "11만 원대" in w for w in rec["stale_price_warnings"]))

    def test_unchanged_price_leaves_pros_and_bc_untouched(self):
        p = make_product(price=8910)
        p["unit"] = "1개당 약 446원"
        p["pros"] = "개당 446원으로 가벼워요"
        p["bc"] = ["1개당 약 446원을 확인하세요."]
        before = copy.deepcopy(p)
        sp.sync_price_texts(p, 8910, 8910)
        self.assertEqual(p["pros"], before["pros"])
        self.assertEqual(p["bc"], before["bc"])

    def test_invalid_old_price_leaves_pros_and_bc_untouched(self):
        p = make_product(price=8910)
        p["pros"] = "개당 446원으로 가벼워요"
        p["bc"] = ["1개당 약 446원을 확인하세요."]
        before = copy.deepcopy(p)
        self.assertEqual(sp.sync_price_texts(p, 0, 9900), [])
        self.assertEqual(p["pros"], before["pros"])
        self.assertEqual(p["bc"], before["bc"])

    def test_pros_non_price_won_amount_is_not_rewritten(self):
        # 전기세·단가 기준 같은 가격 외 금액은 바꾸지 않고 경고만 남긴다
        p = make_product(price=21990)
        p["unit"] = "월 전기세 약 600원"
        p["pros"] = "배터리 충전 없이 13,000Pa에 월 전기세 600원 정도예요"
        sp.sync_price_texts(p, 19990, 21990)
        self.assertEqual(p["pros"], "배터리 충전 없이 13,000Pa에 월 전기세 600원 정도예요")


# ===========================================================================
# 7. apply_candidate 단위 — 보존 · 급변 가드 · 링크 · 빠른배송
# ===========================================================================
class TestApplyCandidate(unittest.TestCase):
    def test_invalid_price_preserves_everything(self):
        p = make_product()
        before = copy.deepcopy(p)
        rec = sp.apply_candidate(p, cand(111, p["name"], 0, rocket=True), today="2026-12-30")
        self.assertEqual(rec["status"], "failed_invalid_response")
        self.assertEqual(p, before)
        self.assertTrue(rec["link_preserved"])

    def test_price_jump_guard_ratio_boundary(self):
        self.assertFalse(sp.is_price_jump(10000, 19999, 2.0))
        self.assertTrue(sp.is_price_jump(10000, 20000, 2.0))   # 2.0배 → 보류
        self.assertTrue(sp.is_price_jump(10000, 5000, 2.0))    # 1/2 → 보류
        self.assertFalse(sp.is_price_jump(10000, 5001, 2.0))
        self.assertFalse(sp.is_price_jump(10000, 99999, 0))    # 0 = 비활성
        self.assertFalse(sp.is_price_jump(None, 99999, 2.0))

    def test_price_jump_is_held_and_preserved(self):
        p = make_product(price=10000)
        before = copy.deepcopy(p)
        rec = sp.apply_candidate(p, cand(111, p["name"], 20000, rocket=True), today="2026-12-30")
        self.assertEqual(rec["status"], "held_price_jump")
        self.assertEqual(rec["api_price"], 20000)
        self.assertEqual(p, before)

    def test_confirmed_update_keeps_link_and_unifies_fast_delivery(self):
        p = make_product()
        old_link = p["link"]
        c = cand(
            111, p["name"], 4990, rocket=True,
            productUrl="https://link.coupang.com/re/AFFSDP?different=yes&itemId=1",
        )
        rec = sp.apply_candidate(p, c, today="2026-12-30")
        self.assertEqual(rec["status"], "price_down")
        self.assertEqual(rec["from_price"], 5490)
        self.assertEqual(rec["to_price"], 4990)
        self.assertEqual(rec["price_diff"], -500)
        self.assertEqual(rec["from_date"], "2026-12-26")
        self.assertEqual(rec["to_date"], "2026-12-30")
        self.assertEqual(p["link"], old_link)                 # 링크 무손상 (API productUrl로 바꾸지 않음)
        self.assertTrue(p["link"].startswith("https://link.coupang.com/"))
        self.assertEqual(p["price"], 4990)
        self.assertEqual(p["date"], "2026-12-30")
        self.assertIn("빠른배송", p["meta"])
        self.assertIn("12월 30일 기준", p["meta"])
        self.assertNotIn("로켓", json.dumps(p, ensure_ascii=False))
        self.assertTrue(rec["link_preserved"])

    def test_rocket_false_soldout_true_reviews_update(self):
        p = make_product()
        c = cand(
            111, p["name"], 5490, rocket=False, isSoldOut=True, productReviewCount=77000,
        )
        rec = sp.apply_candidate(p, c, today="2026-12-30")
        self.assertEqual(rec["status"], "updated_other")
        self.assertEqual(p["rocket"], 0)
        self.assertEqual(p["soldout"], 1)
        self.assertEqual(p["reviews"], 77000)
        self.assertTrue(p["meta"].startswith("일시품절 · "))
        self.assertNotIn("빠른배송", p["meta"])
        self.assertIn("리뷰 77,000개", p["meta"])
        self.assertIn("12월 30일 기준", p["meta"])

    def test_soldout_cleared_and_rocket_restored(self):
        p = make_product(
            rocket=1, soldout=1, reviews=100,
            meta="일시품절 · 리뷰 100개 · 빠른배송 · 12월 26일 기준",
        )
        c = cand(111, p["name"], 5490, rocket=True, isSoldOut=False, productReviewCount=100)
        rec = sp.apply_candidate(p, c, today="2026-12-30")
        self.assertEqual(rec["status"], "updated_other")
        self.assertEqual(p["soldout"], 0)
        self.assertFalse(p["meta"].startswith("일시품절"))
        self.assertIn("빠른배송", p["meta"])
        self.assertIn("12월 30일 기준", p["meta"])

    def test_unchanged_price_refreshes_date_only(self):
        p = make_product()
        rec = sp.apply_candidate(p, cand(111, p["name"], 5490, rocket=True), today="2026-12-30")
        self.assertEqual(rec["status"], "unchanged")
        self.assertEqual(p["price"], 5490)
        self.assertEqual(p["date"], "2026-12-30")
        self.assertIn("12월 30일 기준", p["meta"])

    def test_legacy_rocket_word_in_meta_gets_sanitized(self):
        p = make_product(meta="리뷰 76,127개 · 로켓배송 · 12월 25일 기준")
        rec = sp.apply_candidate(p, cand(111, p["name"], 5490, rocket=True), today="2026-12-30")
        self.assertIn(rec["status"], sp.CHANGE_TYPES)
        self.assertEqual(p["meta"], "리뷰 76,127개 · 빠른배송 · 12월 30일 기준")
        self.assertNotIn("로켓", json.dumps(p, ensure_ascii=False))


# ===========================================================================
# 8. 기록 전 검증(validate_output)
# ===========================================================================
class TestValidateOutput(unittest.TestCase):
    def setUp(self):
        self.data = make_data([make_product(code="087"), make_product(code="089", pid="water", brand="석수", name="석수 무라벨 생수 2L × 24개", link="https://link.coupang.com/a/test089")])

    def test_unchanged_passes(self):
        self.assertEqual(sp.validate_output(self.data, copy.deepcopy(self.data), allowed_changed_codes=set()), [])

    def test_link_change_is_rejected(self):
        new = copy.deepcopy(self.data)
        new["products"][0]["link"] = "https://www.coupang.com/vp/products/1"
        errs = sp.validate_output(self.data, new, allowed_changed_codes={"087"})
        self.assertTrue(any("제휴 링크" in e for e in errs))

    def test_unallowed_product_change_is_rejected(self):
        new = copy.deepcopy(self.data)
        new["products"][1]["price"] = 1
        errs = sp.validate_output(self.data, new, allowed_changed_codes={"087"})
        self.assertTrue(any("#089" in e for e in errs))

    def test_forbidden_delivery_word_is_rejected(self):
        new = copy.deepcopy(self.data)
        new["products"][0]["meta"] = "리뷰 10개 · 로켓배송 · 12월 30일 기준"
        errs = sp.validate_output(self.data, new, allowed_changed_codes={"087"})
        self.assertTrue(any("금지 배송 표기" in e for e in errs))

    def test_bad_price_is_rejected(self):
        new = copy.deepcopy(self.data)
        new["products"][0]["price"] = 0
        errs = sp.validate_output(self.data, new, allowed_changed_codes={"087"})
        self.assertTrue(any("가격이 양의 정수" in e for e in errs))

    def test_top_level_meta_change_is_rejected(self):
        new = copy.deepcopy(self.data)
        new["meta"]["schema"] = "changed"
        errs = sp.validate_output(self.data, new, allowed_changed_codes=set())
        self.assertTrue(any("상품 외 항목" in e for e in errs))

    def test_recomputed_date_counts_pass_validation(self):
        new = copy.deepcopy(self.data)
        sp.recompute_meta_date_counts(new)
        self.assertEqual(sp.validate_output(self.data, new, allowed_changed_codes=set()), [])
        self.assertEqual(new["meta"]["dateCounts"], {"2026-12-26": 2})
        self.assertEqual(new["meta"]["latestDate"], "2026-12-26")
        self.assertEqual(new["meta"]["latestCount"], 2)

    def test_wrong_date_counts_are_rejected(self):
        new = copy.deepcopy(self.data)
        new["meta"]["dateCounts"] = {"2026-12-26": 1}
        errs = sp.validate_output(self.data, new, allowed_changed_codes=set())
        self.assertTrue(any("dateCounts" in e for e in errs))

    def test_recompute_date_counts_uses_actual_dates(self):
        data = make_data(
            [
                make_product(code="087", date="2026-12-26"),
                make_product(code="089", pid="x", date="2026-12-30"),
                make_product(code="091", pid="y", date="2026-12-30"),
            ]
        )
        data["meta"].update({"dateCounts": {"2026-12-26": 99}, "latestDate": "2026-12-26", "latestCount": 99})
        counts = sp.recompute_meta_date_counts(data)
        self.assertEqual(counts, {"2026-12-26": 1, "2026-12-30": 2})
        self.assertEqual(data["meta"]["dateCounts"], {"2026-12-26": 1, "2026-12-30": 2})
        self.assertEqual(data["meta"]["latestDate"], "2026-12-30")
        self.assertEqual(data["meta"]["latestCount"], 2)


# ===========================================================================
# 9. 동기화 플로우 — 2회 연속 일치 → 제안 → 반영
# ===========================================================================
class TestSyncFlow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.product = make_product()
        self.data_path = write_data(self.dir, [self.product])
        self.out_path = self.dir / "out" / "data.js"
        self.report_dir = self.dir / "reports"
        self.good_name = "퐁퐁 베이킹소다 주방세제 깔끔한 민트향 리필형 1.2L x 2개"

    def tearDown(self):
        self.tmp.cleanup()

    def _argv(self, today: str, *extra: str):
        args = [
            "--data", str(self.data_path),
            "--report-dir", str(self.report_dir),
            "--min-interval", "0",
            "--today", today,
        ]
        args.extend(extra)
        return args

    def _read_json(self, name: str) -> dict:
        return json.loads((self.report_dir / name).read_text(encoding="utf-8"))

    def _stdout_json(self, today: str, responses, *extra: str):
        transport = FakeTransport(responses)
        code, out, clock = run_main(self._argv(today, *extra), transport)
        return code, out, clock, transport

    def test_single_observation_never_changes_data_js(self):
        resp = search_ok([cand(111, self.good_name, 4990, rocket=True)])
        code, out, _clock, transport = self._stdout_json(
            "2026-12-30", [json_resp(resp)], "--apply", "--out", str(self.out_path), "--codes", "087"
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(transport.calls), 1)
        self.assertFalse(self.out_path.exists())  # 1회 관측으로는 data.js 미변경
        self.assertEqual(
            sp.load_data_js(self.data_path)[1],
            sp.dump_data_js(make_data([self.product])),
        )
        report = self._read_json("diff_report.json")
        self.assertEqual(report["summary"]["pending"], 1)
        self.assertEqual(report["summary"]["confirmed"], 0)
        self.assertEqual(report["summary"]["applied"], 0)
        self.assertFalse(report["data_written"])
        self.assertEqual(report["records"][0]["status"], "pending_1of2")
        pending = self._read_json("pending_observations.json")
        self.assertEqual(pending["count"], 1)
        self.assertEqual(pending["observations"]["087"]["price"], 4990)
        self.assertEqual(pending["observations"]["087"]["count"], 1)
        proposals = self._read_json("proposed_updates.json")
        self.assertEqual(proposals["count"], 0)
        self.assertIn("[대기 1/2] #087", out)

    def test_two_consecutive_matches_create_ready_proposal_without_apply(self):
        resp = search_ok([cand(111, self.good_name, 4990, rocket=True)])
        self._stdout_json("2026-12-30", [json_resp(resp)], "--codes", "087")
        code, out, _clock, _ = self._stdout_json("2026-12-31", [json_resp(resp)], "--codes", "087")
        self.assertEqual(code, 0)
        self.assertFalse(self.out_path.exists())  # --apply가 없으면 data.js 미기록
        report = self._read_json("diff_report.json")
        rec = report["records"][0]
        self.assertEqual(rec["status"], "proposal_ready")
        self.assertEqual(rec["change_type"], "price_down")
        self.assertEqual(rec["from_price"], 5490)
        self.assertEqual(rec["to_price"], 4990)
        self.assertEqual(rec["observation_count"], 2)
        self.assertEqual(report["summary"]["confirmed"], 1)
        self.assertEqual(report["summary"]["applied"], 0)
        self.assertEqual(report["summary"]["price_down"], 1)
        self.assertFalse(report["data_written"])
        proposals = self._read_json("proposed_updates.json")
        self.assertEqual(proposals["readyCount"], 1)
        prop = proposals["proposals"][0]
        self.assertEqual(prop["code"], "087")
        self.assertEqual(prop["status"], "ready")
        self.assertEqual(prop["verified"], 2)
        self.assertEqual(prop["proposed"]["price"], 4990)
        self.assertEqual(prop["current"]["price"], 5490)
        self.assertEqual(prop["product_id"], "111")
        self.assertEqual(self._read_json("pending_observations.json")["count"], 0)
        self.assertIn("[검증통과 2/2] #087", out)
        # 입력 data.js는 그대로
        self.assertEqual(self.data_path.read_text(encoding="utf-8"), sp.dump_data_js(make_data([self.product])))

    def test_two_consecutive_matches_then_apply_writes_out_data_js(self):
        resp = search_ok([cand(111, self.good_name, 4990, rocket=True)])
        self._stdout_json(
            "2026-12-30", [json_resp(resp)], "--apply", "--out", str(self.out_path), "--codes", "087"
        )
        self.assertFalse(self.out_path.exists())
        code, out, _clock, _ = self._stdout_json(
            "2026-12-31", [json_resp(resp)], "--apply", "--out", str(self.out_path), "--codes", "087"
        )
        self.assertEqual(code, 0)
        self.assertTrue(self.out_path.exists())
        self.assertIn("[반영] #087", out)

        out_data, out_text = sp.load_data_js(self.out_path)
        product = out_data["products"][0]
        self.assertEqual(product["price"], 4990)
        self.assertEqual(product["date"], "2026-12-31")
        self.assertEqual(product["link"], self.product["link"])
        self.assertIn("빠른배송", product["meta"])
        self.assertIn("12월 31일 기준", product["meta"])
        self.assertNotIn("로켓", out_text)

        report = self._read_json("diff_report.json")
        self.assertTrue(report["data_written"])
        self.assertEqual(report["summary"]["applied"], 1)
        self.assertEqual(report["summary"]["confirmed"], 1)
        self.assertEqual(report["summary"]["price_down"], 1)
        self.assertEqual(report["summary"]["links_changed"], 0)
        self.assertEqual(report["records"][0]["status"], "proposal_applied")
        self.assertTrue(report["records"][0]["applied"])
        self.assertEqual(report["applied_codes"], ["087"])

        proposals = self._read_json("proposed_updates.json")
        self.assertEqual(proposals["readyCount"], 0)
        self.assertEqual(proposals["appliedCount"], 1)
        self.assertEqual(proposals["proposals"][0]["status"], "applied")
        self.assertTrue(proposals["proposals"][0]["applied"])
        self.assertEqual(proposals["proposals"][0]["applied_date"], "2026-12-31")

        # 입력(읽기 전용 참조) 파일은 여전히 원본 그대로
        self.assertEqual(
            self.data_path.read_text(encoding="utf-8"),
            sp.dump_data_js(make_data([self.product])),
        )
        # 마크다운 요약 생성 확인
        md = (self.report_dir / "price_changes_summary.md").read_text(encoding="utf-8")
        self.assertIn("가격 인하", md)
        self.assertIn("2회 연속 일치", md.replace("2회 연속 같은 값", "2회 연속 일치"))
        self.assertIn("인하", md)
        # data.js를 기록할 때 meta.dateCounts가 실제 날짜 분포로 자동 재계산된다
        self.assertEqual(out_data["meta"]["dateCounts"], {"2026-12-31": 1})
        self.assertEqual(out_data["meta"]["latestDate"], "2026-12-31")
        self.assertEqual(out_data["meta"]["latestCount"], 1)

    def test_changed_value_resets_pending_and_needs_two_fresh_matches(self):
        r1 = search_ok([cand(111, self.good_name, 4990, rocket=True)])
        r2 = search_ok([cand(111, self.good_name, 4890, rocket=True)])
        self._stdout_json("2026-12-30", [json_resp(r1)], "--codes", "087")
        code, _out, _clock, _ = self._stdout_json("2026-12-31", [json_resp(r2)], "--codes", "087")
        report = self._read_json("diff_report.json")
        self.assertEqual(report["records"][0]["status"], "pending_changed_reset")
        pending = self._read_json("pending_observations.json")
        self.assertEqual(pending["observations"]["087"]["price"], 4890)
        self.assertEqual(pending["observations"]["087"]["count"], 1)
        self.assertEqual(self._read_json("proposed_updates.json")["count"], 0)

        self._stdout_json("2027-01-01", [json_resp(r2)], "--codes", "087")
        report = self._read_json("diff_report.json")
        self.assertEqual(report["records"][0]["status"], "proposal_ready")
        self.assertEqual(report["records"][0]["to_price"], 4890)
        self.assertEqual(self._read_json("proposed_updates.json")["readyCount"], 1)

    def test_price_double_jump_is_held_not_auto_applied(self):
        resp = search_ok([cand(111, self.good_name, 12000, rocket=True)])  # 5490 → 12000 (2.18배)
        self._stdout_json(
            "2026-12-30", [json_resp(resp)], "--apply", "--out", str(self.out_path), "--codes", "087"
        )
        code, out, _clock, _ = self._stdout_json(
            "2026-12-31", [json_resp(resp)], "--apply", "--out", str(self.out_path), "--codes", "087"
        )
        self.assertEqual(code, 0)
        self.assertFalse(self.out_path.exists())  # 급변 → 반영 안 함
        report = self._read_json("diff_report.json")
        self.assertEqual(report["records"][0]["status"], "held_price_jump")
        self.assertEqual(report["summary"]["held"], 1)
        self.assertEqual(report["summary"]["confirmed"], 0)
        self.assertEqual(report["summary"]["applied"], 0)
        proposals = self._read_json("proposed_updates.json")
        self.assertEqual(proposals["readyCount"], 0)
        self.assertEqual(proposals["heldCount"], 1)
        self.assertEqual(proposals["proposals"][0]["status"], "held_review_required")
        self.assertIn("급변", proposals["proposals"][0]["reason"])
        self.assertIn("보류", out)

    def test_ambiguous_response_preserves_and_clears_pending(self):
        cands = [
            cand(111, self.good_name, 4990, rocket=True),
            cand(222, self.good_name, 5290, rocket=True),
        ]
        code, out, _clock, _ = self._stdout_json(
            "2026-12-30", [json_resp(search_ok(cands))], "--apply", "--out", str(self.out_path), "--codes", "087"
        )
        self.assertEqual(code, 0)
        self.assertFalse(self.out_path.exists())
        report = self._read_json("diff_report.json")
        self.assertEqual(report["records"][0]["status"], "held_ambiguous")
        self.assertEqual(report["summary"]["held"], 1)
        self.assertEqual(report["summary"]["confirmed"], 0)
        self.assertEqual(self._read_json("pending_observations.json")["count"], 0)
        self.assertEqual(self._read_json("proposed_updates.json")["count"], 0)

    def test_pinned_product_id_missing_preserves(self):
        good = search_ok([cand(111, self.good_name, 4990, rocket=True)])
        other = search_ok([cand(999, self.good_name, 4990, rocket=True)])
        self._stdout_json("2026-12-30", [json_resp(good)], "--codes", "087")
        self.assertEqual(self._read_json("coupang_product_map.json")["products"]["087"]["productId"], "111")
        code, _out, _clock, _ = self._stdout_json("2026-12-31", [json_resp(other)], "--codes", "087")
        self.assertEqual(code, 0)
        report = self._read_json("diff_report.json")
        rec = report["records"][0]
        self.assertEqual(rec["status"], "unmatched")
        self.assertEqual(rec["reason_code"], "pinned_product_id_not_found")
        self.assertEqual(report["summary"]["failed"], 1)
        self.assertEqual(self._read_json("pending_observations.json")["count"], 0)
        self.assertEqual(self._read_json("proposed_updates.json")["count"], 0)

    def test_zero_price_response_preserves(self):
        resp = search_ok([cand(111, self.good_name, 0, rocket=True)])
        code, _out, _clock, _ = self._stdout_json(
            "2026-12-30", [json_resp(resp)], "--apply", "--out", str(self.out_path), "--codes", "087"
        )
        self.assertEqual(code, 0)
        self.assertFalse(self.out_path.exists())
        report = self._read_json("diff_report.json")
        self.assertEqual(report["records"][0]["status"], "failed_invalid_response")
        self.assertEqual(report["summary"]["failed"], 1)

    def test_rcode_error_and_5xx_preserve_and_backoff(self):
        code, _out, clock, transport = self._stdout_json(
            "2026-12-30", [json_resp({"rCode": "400", "rMessage": "bad request"})], "--codes", "087"
        )
        self.assertEqual(code, 0)
        report = self._read_json("diff_report.json")
        self.assertEqual(report["records"][0]["status"], "failed_api_error")
        self.assertEqual(len(transport.calls), 1)  # rCode 오류는 재시도 안 함

        code, _out, clock, transport = self._stdout_json(
            "2026-12-30",
            [json_resp({"message": "oops"}, status=500) for _ in range(4)],
            "--codes", "087",
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(transport.calls), 4)  # 최초 1 + 재시도 3
        self.assertEqual(clock.sleeps, [2.0, 4.0, 8.0])
        report = self._read_json("diff_report.json")
        self.assertEqual(report["records"][0]["status"], "failed_api_error")
        self.assertEqual(report["summary"]["failed"], 1)
        self.assertFalse(self.out_path.exists())

    def test_rate_limit_stops_remaining_targets(self):
        self.data_path = write_data(
            self.dir,
            [
                make_product(),
                make_product(
                    code="089", pid="water-suksu", brand="석수",
                    name="석수 무라벨 생수 2L × 24개", price=13520,
                    meta="리뷰 89,753개 · 2L×24개 · 빠른배송 · 12월 26일 기준",
                ),
                make_product(
                    code="091", pid="test-091", brand="테스트",
                    name="테스트 상품 091", price=1000,
                    meta="리뷰 1개 · 12월 26일 기준",
                ),
            ],
            name="data3.js",
        )
        self._stdout_json  # noqa: B018 — 아래에서 직접 호출
        transport = FakeTransport(
            [
                json_resp(search_ok([cand(111, self.good_name, 4990, rocket=True)])),
                json_resp({"rCode": "429", "rMessage": "Too many requests"}, status=429),
            ]
        )
        code, out, _clock = run_main(
            [
                "--data", str(self.data_path),
                "--report-dir", str(self.report_dir),
                "--min-interval", "0",
                "--today", "2026-12-30",
                "--apply", "--out", str(self.out_path),
                "--codes", "087,089,091",
            ],
            transport,
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(transport.calls), 2)  # 3번째 상품은 호출하지 않음
        report = self._read_json("diff_report.json")
        statuses = [r["status"] for r in report["records"]]
        self.assertEqual(statuses, ["pending_1of2", "failed_rate_limited"])
        self.assertEqual(report["skipped_codes"], ["091"])
        self.assertIn("rate_limited", report["stop_reason"])
        self.assertEqual(report["summary"]["pending"], 1)
        self.assertEqual(report["summary"]["failed"], 1)
        self.assertEqual(report["summary"]["skipped"], 1)
        self.assertEqual(list(self._read_json("pending_observations.json")["observations"]), ["087"])
        self.assertIn("호출 차단", out)

    def test_401_auth_error_stops_remaining_targets(self):
        self.data_path = write_data(
            self.dir,
            [
                make_product(),
                make_product(
                    code="089", pid="water-suksu", brand="석수",
                    name="석수 무라벨 생수 2L × 24개", price=13520,
                    meta="리뷰 89,753개 · 2L×24개 · 빠른배송 · 12월 26일 기준",
                ),
                make_product(
                    code="091", pid="test-091", brand="테스트",
                    name="테스트 상품 091", price=1000,
                    meta="리뷰 1개 · 12월 26일 기준",
                ),
            ],
            name="data3.js",
        )
        transport = FakeTransport(
            [
                json_resp(search_ok([cand(111, self.good_name, 4990, rocket=True)])),
                json_resp({"rCode": "401", "rMessage": "expired key"}, status=401),
            ]
        )
        code, out, _clock = run_main(
            [
                "--data", str(self.data_path),
                "--report-dir", str(self.report_dir),
                "--min-interval", "0",
                "--today", "2026-12-30",
                "--apply", "--out", str(self.out_path),
                "--codes", "087,089,091",
            ],
            transport,
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(transport.calls), 2)  # 401 이후 3번째 상품은 호출하지 않음
        report = self._read_json("diff_report.json")
        statuses = [r["status"] for r in report["records"]]
        self.assertEqual(statuses, ["pending_1of2", "failed_rate_limited"])
        self.assertEqual(report["skipped_codes"], ["091"])
        self.assertIn("rate_limited", report["stop_reason"])
        self.assertIn("401", report["stop_reason"])
        self.assertIn("호출 차단", out)
        self.assertNotIn(ACCESS_KEY, out)
        self.assertNotIn(SECRET_KEY, out)

    def test_stdout_and_files_never_contain_raw_keys(self):
        resp = search_ok([cand(111, self.good_name, 4990, rocket=True)])
        argv1 = self._argv("2026-12-30", "--apply", "--out", str(self.out_path), "--codes", "087")
        argv2 = self._argv("2026-12-31", "--apply", "--out", str(self.out_path), "--codes", "087")
        c1 = FakeClock()
        c2 = FakeClock()
        buf1, buf2 = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(buf1):
            sp.main(argv1, env=CREDS_ENV, transport=FakeTransport([json_resp(resp)], c1),
                    sleep=c1.sleep, monotonic=c1.monotonic, jitter_ratio=0.0)
        with contextlib.redirect_stdout(buf2):
            sp.main(argv2, env=CREDS_ENV, transport=FakeTransport([json_resp(resp)], c2),
                    sleep=c2.sleep, monotonic=c2.monotonic, jitter_ratio=0.0)
        stdout_all = buf1.getvalue() + buf2.getvalue()
        self.assertNotIn(ACCESS_KEY, stdout_all)
        self.assertNotIn(SECRET_KEY, stdout_all)
        self.assertNotIn("signature=", stdout_all)
        self.assertIn("****1234", stdout_all)
        self.assertIn("****5678", stdout_all)
        self.assertTrue(self.out_path.exists())

        blobs = [stdout_all, self.out_path.read_text(encoding="utf-8")]
        for path in self.report_dir.iterdir():
            if path.is_file():
                blobs.append(path.read_text(encoding="utf-8"))
        for blob in blobs:
            self.assertNotIn(ACCESS_KEY, blob)
            self.assertNotIn(SECRET_KEY, blob)
            self.assertNotIn("Authorization", blob)


# ===========================================================================
# 10. dry-run · 환경변수 없음 · 실제 data.js 검증
# ===========================================================================
class TestDryRunEnvAndReferenceData(unittest.TestCase):
    def test_reference_data_roundtrip_and_safety_baseline(self):
        self.assertTrue(sp.REFERENCE_DATA_PATH.exists())
        data, text = sp.load_data_js(sp.REFERENCE_DATA_PATH)
        self.assertEqual(sp.dump_data_js(data), text)  # 재직렬화해도 바이트 동일
        self.assertEqual(len(data["products"]), 1037)
        self.assertTrue(all(p["link"].startswith("https://link.coupang.com/") for p in data["products"]))
        self.assertNotIn("로켓", text)
        self.assertEqual(sp.resolve_data_path(None), sp.REFERENCE_DATA_PATH.resolve())

    def test_dry_run_zero_network_no_writes_and_codes_filter(self):
        tmpdir = Path(tempfile.mkdtemp())
        report_dir = tmpdir / "never_created"
        transport = FakeTransport([])  # 호출되면 AssertionError
        argv = [
            "--data", str(sp.REFERENCE_DATA_PATH),
            "--report-dir", str(report_dir),
            "--codes", "087,089",
            "--dry-run",
        ]
        code, out, clock = run_main(argv, transport, env={})
        self.assertEqual(code, 0)
        self.assertEqual(transport.calls, [])
        self.assertEqual(clock.sleeps, [])
        self.assertIn("#087", out)
        self.assertIn("#089", out)
        self.assertNotIn("#001", out)
        self.assertFalse(report_dir.exists())

    def test_dry_run_limit_five(self):
        transport = FakeTransport([])
        code, out, _ = run_main(
            ["--data", str(sp.REFERENCE_DATA_PATH), "--limit", "5", "--dry-run"], transport, env={}
        )
        self.assertEqual(code, 0)
        rows = [ln for ln in out.splitlines() if re.match(r"^\s+\d+\. #\d+", ln)]
        self.assertEqual(len(rows), 5)
        # 가장 오래된 기준일(2026-12-25)부터
        self.assertTrue(all("(2026-12-25)" in r for r in rows))

    def test_missing_env_exits_safely_with_guidance(self):
        tmpdir = Path(tempfile.mkdtemp())
        report_dir = tmpdir / "never_created"
        transport = FakeTransport([])
        code, out, _ = run_main(
            [
                "--data", str(sp.REFERENCE_DATA_PATH),
                "--limit", "1",
                "--report-dir", str(report_dir),
            ],
            transport,
            env={},
        )
        self.assertEqual(code, 0)
        self.assertIn("--dry-run", out)
        self.assertIn("COUPANG_ACCESS_KEY", out)
        self.assertEqual(transport.calls, [])
        self.assertFalse(report_dir.exists())

    def test_unknown_code_returns_error(self):
        transport = FakeTransport([])
        code, _out, _ = run_main(
            ["--data", str(sp.REFERENCE_DATA_PATH), "--codes", "99999", "--dry-run"], transport, env={}
        )
        self.assertEqual(code, 2)

    def test_in_place_requires_explicit_flag_for_same_path(self):
        code, _out, _ = run_main(
            ["--data", str(sp.REFERENCE_DATA_PATH), "--out", str(sp.REFERENCE_DATA_PATH), "--dry-run"],
            FakeTransport([]),
            env={},
        )
        self.assertEqual(code, 2)

    def test_real_reference_data_two_run_apply_keeps_links_and_wording(self):
        tmpdir = Path(tempfile.mkdtemp())
        report_dir = tmpdir / "reports"
        out_path = tmpdir / "out_data.js"
        before_sha = hashlib.sha256(sp.REFERENCE_DATA_PATH.read_bytes()).hexdigest()
        real_data, _ = sp.load_data_js(sp.REFERENCE_DATA_PATH)
        target = next(p for p in real_data["products"] if p["code"] == "087")
        candidate = cand(6123456789, "퐁퐁 베이킹소다 주방세제 깔끔한 민트향 리필형 1.2L x 2개", 4990, rocket=True)
        base = [
            "--data", str(sp.REFERENCE_DATA_PATH),
            "--report-dir", str(report_dir),
            "--min-interval", "0",
            "--codes", "087",
            "--apply", "--out", str(out_path),
        ]
        code1, _o1, _c1 = run_main(base + ["--today", "2026-12-30"], FakeTransport([json_resp(search_ok([candidate]))]))
        self.assertEqual(code1, 0)
        self.assertFalse(out_path.exists())
        code2, out2, _c2 = run_main(base + ["--today", "2026-12-31"], FakeTransport([json_resp(search_ok([candidate]))]))
        self.assertEqual(code2, 0)
        self.assertTrue(out_path.exists())
        self.assertIn("[반영] #087", out2)

        out_data, out_text = sp.load_data_js(out_path)
        self.assertEqual(len(out_data["products"]), 1037)
        newp = next(p for p in out_data["products"] if p["code"] == "087")
        self.assertEqual(newp["price"], 4990)
        self.assertEqual(newp["date"], "2026-12-31")
        self.assertEqual(newp["link"], target["link"])
        self.assertIn("빠른배송", newp["meta"])
        self.assertIn("12월 31일 기준", newp["meta"])
        self.assertNotIn("로켓", out_text)
        # 모든 상품 링크가 원본과 완전히 동일
        self.assertEqual(
            [p["link"] for p in out_data["products"]],
            [p["link"] for p in real_data["products"]],
        )
        # 087 외 다른 상품은 완전히 동일
        changed = [a["code"] for a, b in zip(real_data["products"], out_data["products"]) if a != b]
        self.assertEqual(changed, ["087"])
        # 참조 data.js는 무수정
        after_sha = hashlib.sha256(sp.REFERENCE_DATA_PATH.read_bytes()).hexdigest()
        self.assertEqual(before_sha, after_sha)


# ===========================================================================
# 10b. price-history.json 자동 누적 + build.py(/drops/) 재생성 연동
# ===========================================================================
class TestPriceHistoryAutoRecord(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.hist_path = self.dir / "data" / "price-history.json"
        self.hist_path.parent.mkdir(parents=True)
        self.base_hist = {
            "schema": "harupick.price-history",
            "version": 1,
            "currency": "KRW",
            "site": "https://altteulmarket.github.io",
            "source": "index.html",
            "updatedAt": "2026-12-25T09:00:00+09:00",
            "dates": ["2026-12-24", "2026-12-25"],
            "history": {
                "2026-12-24": {"other-prod": {"price": 10000, "reviews": 10}},
                "2026-12-25": {"other-prod": {"price": 9000, "reviews": 11}},
            },
            "note": "기존 메모 유지",
        }
        self._write_hist(self.base_hist)

    def tearDown(self):
        self.tmp.cleanup()

    def _write_hist(self, hist):
        self.hist_path.write_text(
            json.dumps(hist, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    def _hist(self):
        return json.loads(self.hist_path.read_text(encoding="utf-8"))

    def _argv(self, today: str, data_path: Path, report_dir: Path, *extra: str):
        args = [
            "--data", str(data_path),
            "--report-dir", str(report_dir),
            "--min-interval", "0",
            "--today", today,
        ]
        args.extend(extra)
        return args

    # ---- 단위: record_price_history ----------------------------------------
    def test_new_date_entry_is_created_with_only_applied_product(self):
        p = make_product(code="087", pid="dishsoap-pongpong", price=4990, reviews=77000)
        res = sp.record_price_history(
            self.hist_path, make_data([p]), ["087"], "2026-12-31",
            updated_at="2026-12-31T06:05:00+09:00",
        )
        self.assertTrue(res["updated"])
        self.assertTrue(res["created_date"])
        self.assertEqual(res["codes"], ["dishsoap-pongpong"])
        self.assertEqual(res["skipped"], [])
        hist = self._hist()
        # 스키마·키 순서 그대로 유지
        self.assertEqual(list(hist.keys()), list(self.base_hist.keys()))
        self.assertEqual(hist["schema"], "harupick.price-history")
        self.assertEqual(hist["version"], 1)
        self.assertEqual(hist["currency"], "KRW")
        self.assertEqual(hist["source"], "index.html")
        self.assertEqual(hist["note"], "기존 메모 유지")
        # 새 날짜 엔트리 생성 · dates 정렬 추가
        self.assertEqual(hist["dates"], ["2026-12-24", "2026-12-25", "2026-12-31"])
        self.assertEqual(
            hist["history"]["2026-12-31"],
            {"dishsoap-pongpong": {"price": 4990, "reviews": 77000}},
        )
        # 과거 스냅샷은 바이트 수준으로 그대로
        self.assertEqual(hist["history"]["2026-12-24"], self.base_hist["history"]["2026-12-24"])
        self.assertEqual(hist["history"]["2026-12-25"], self.base_hist["history"]["2026-12-25"])
        self.assertEqual(hist["updatedAt"], "2026-12-31T06:05:00+09:00")
        self.assertTrue(self.hist_path.read_text(encoding="utf-8").endswith("}\n"))

    def test_existing_date_is_merged_keeping_other_products(self):
        self.base_hist["dates"].append("2026-12-30")
        self.base_hist["history"]["2026-12-30"] = {
            "keep-prod": {"price": 12000, "reviews": 5},
            "dishsoap-pongpong": {"price": 5490, "reviews": 76127},
        }
        self._write_hist(self.base_hist)
        p = make_product(code="087", pid="dishsoap-pongpong", price=4990, reviews=76200)
        res = sp.record_price_history(
            self.hist_path, make_data([p]), ["087"], "2026-12-30",
            updated_at="2026-12-30T06:05:00+09:00",
        )
        self.assertTrue(res["updated"])
        self.assertFalse(res["created_date"])
        hist = self._hist()
        self.assertEqual(hist["dates"], ["2026-12-24", "2026-12-25", "2026-12-30"])  # 중복 없음
        day = hist["history"]["2026-12-30"]
        self.assertEqual(day["keep-prod"], {"price": 12000, "reviews": 5})  # 다른 상품 유지
        self.assertEqual(day["dishsoap-pongpong"], {"price": 4990, "reviews": 76200})  # 해당 코드만 덮어쓰기
        self.assertEqual(hist["history"]["2026-12-25"], self.base_hist["history"]["2026-12-25"])

    def test_only_applied_codes_are_recorded(self):
        p1 = make_product(code="087", pid="applied-prod", price=4990)
        p2 = make_product(code="089", pid="pending-prod", price=12345)
        res = sp.record_price_history(
            self.hist_path, make_data([p1, p2]), ["087"], "2026-12-31"
        )
        self.assertTrue(res["updated"])
        self.assertEqual(res["codes"], ["applied-prod"])
        day = self._hist()["history"]["2026-12-31"]
        self.assertEqual(set(day.keys()), {"applied-prod"})
        self.assertNotIn("pending-prod", day)

    def test_invalid_price_and_missing_history_are_not_written(self):
        bad = make_product(code="087", pid="bad-prod", price=0)
        res = sp.record_price_history(self.hist_path, make_data([bad]), ["087"], "2026-12-31")
        self.assertFalse(res["updated"])
        self.assertEqual(res["reason"], "no_applied_records")
        self.assertEqual(res["skipped"], ["087"])
        self.assertEqual(self._hist()["dates"], ["2026-12-24", "2026-12-25"])

        missing = self.dir / "nope" / "price-history.json"
        res2 = sp.record_price_history(
            missing, make_data([make_product()]), ["087"], "2026-12-31"
        )
        self.assertFalse(res2["updated"])
        self.assertEqual(res2["reason"], "price_history_missing")
        self.assertFalse(missing.exists())

    def test_unknown_code_is_listed_as_skipped(self):
        res = sp.record_price_history(
            self.hist_path, make_data([make_product(code="087")]), ["087", "999"], "2026-12-31"
        )
        self.assertEqual(res["codes"], ["dishsoap-pongpong"])
        self.assertEqual(res["skipped"], ["999"])

    # ---- 흐름: --apply --in-place 2회 실행 --------------------------------
    def test_in_place_apply_records_only_2of2_applied_prices(self):
        good_name = "퐁퐁 베이킹소다 주방세제 깔끔한 민트향 리필형 1.2L x 2개"
        p_apply = make_product(code="087", pid="dishsoap-pongpong", price=5490, reviews=76127)
        p_hold = make_product(code="089", pid="hold-prod", name=good_name, price=10000, reviews=1234)
        data_path = write_data(self.dir, [p_apply, p_hold])
        report_dir = self.dir / "reports"
        hist_before = self.hist_path.read_bytes()

        def responses():
            return [
                json_resp(search_ok([cand(111, good_name, 4990, rocket=True)])),
                json_resp(search_ok([cand(222, good_name, 25000, rocket=True)])),  # 2.5배 급변 → 보류
            ]

        # 1회차: 둘 다 1/2 대기 → data.js·price-history 무변경
        code1, out1, _ = run_main(
            self._argv("2026-12-30", data_path, report_dir, "--apply", "--in-place", "--codes", "087,089"),
            FakeTransport(responses()),
        )
        self.assertEqual(code1, 0)
        self.assertEqual(self.hist_path.read_bytes(), hist_before)
        self.assertIn("[대기 1/2] #087", out1)
        report1 = json.loads((report_dir / "diff_report.json").read_text(encoding="utf-8"))
        self.assertEqual(report1["summary"]["applied"], 0)
        self.assertNotIn("price_history", report1)

        # 2회차: 087만 2/2 통과·반영, 089는 급변 보류 → 087만 기록
        code2, out2, _ = run_main(
            self._argv("2026-12-31", data_path, report_dir, "--apply", "--in-place", "--codes", "087,089"),
            FakeTransport(responses()),
        )
        self.assertEqual(code2, 0)
        self.assertIn("[반영] #087", out2)
        self.assertIn("[보류] #089", out2)
        self.assertIn("price-history 2026-12-31 스냅샷 신규 생성: 1종", out2)
        report2 = json.loads((report_dir / "diff_report.json").read_text(encoding="utf-8"))
        self.assertEqual(report2["applied_codes"], ["087"])
        self.assertTrue(report2["price_history"]["updated"])
        self.assertTrue(report2["price_history"]["created_date"])
        self.assertEqual(report2["price_history"]["codes"], ["dishsoap-pongpong"])
        self.assertEqual(report2["site_build"], {"ran": False, "reason": "build_script_missing"})

        hist = self._hist()
        self.assertEqual(hist["dates"], ["2026-12-24", "2026-12-25", "2026-12-31"])
        day = hist["history"]["2026-12-31"]
        self.assertEqual(set(day.keys()), {"dishsoap-pongpong"})  # 089(보류) 미기록
        self.assertEqual(day["dishsoap-pongpong"], {"price": 4990, "reviews": 76127})
        self.assertEqual(hist["history"]["2026-12-25"], self.base_hist["history"]["2026-12-25"])
        md = (report_dir / "price_changes_summary.md").read_text(encoding="utf-8")
        self.assertIn("price-history `2026-12-31` 스냅샷 갱신: 1종 (신규 날짜 생성)", md)

    def test_in_place_apply_runs_build_py_and_regenerates_drops(self):
        scripts_dir = self.dir / "scripts"
        scripts_dir.mkdir()
        (scripts_dir / "build.py").write_text(
            "from pathlib import Path\n"
            "Path('drops').mkdir(exist_ok=True)\n"
            "Path('drops/index.html').write_text('rebuilt', encoding='utf-8')\n"
            "print('built(incremental): ok')\n"
            "print('  updated drops/index.html')\n",
            encoding="utf-8",
        )
        good_name = "퐁퐁 베이킹소다 주방세제 깔끔한 민트향 리필형 1.2L x 2개"
        p = make_product(code="087", pid="dishsoap-pongpong", price=5490)
        data_path = write_data(self.dir, [p])
        report_dir = self.dir / "reports"
        for today in ("2026-12-30", "2026-12-31"):
            code, out, _ = run_main(
                self._argv(today, data_path, report_dir, "--apply", "--in-place", "--codes", "087"),
                FakeTransport([json_resp(search_ok([cand(111, good_name, 4990, rocket=True)]))]),
            )
            self.assertEqual(code, 0)
        self.assertIn("build.py 재생성 완료 (exit 0)", out)
        self.assertEqual((self.dir / "drops" / "index.html").read_text(encoding="utf-8"), "rebuilt")
        report = json.loads((report_dir / "diff_report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["site_build"]["ran"], True)
        self.assertEqual(report["site_build"]["returncode"], 0)
        self.assertEqual(report["site_build"]["changed"], ["drops/index.html"])

    def test_no_build_flag_skips_build_py(self):
        scripts_dir = self.dir / "scripts"
        scripts_dir.mkdir()
        marker = self.dir / "build_called.txt"
        (scripts_dir / "build.py").write_text(
            f"from pathlib import Path\nPath({str(marker)!r}).write_text('called', encoding='utf-8')\n",
            encoding="utf-8",
        )
        good_name = "퐁퐁 베이킹소다 주방세제 깔끔한 민트향 리필형 1.2L x 2개"
        p = make_product(code="087", pid="dishsoap-pongpong", price=5490)
        data_path = write_data(self.dir, [p])
        report_dir = self.dir / "reports"
        for today in ("2026-12-30", "2026-12-31"):
            code, _out, _ = run_main(
                self._argv(
                    today, data_path, report_dir, "--apply", "--in-place", "--no-build", "--codes", "087"
                ),
                FakeTransport([json_resp(search_ok([cand(111, good_name, 4990, rocket=True)]))]),
            )
            self.assertEqual(code, 0)
        self.assertFalse(marker.exists())
        report = json.loads((report_dir / "diff_report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["site_build"], {"ran": False, "reason": "no_build_flag"})
        self.assertTrue(report["price_history"]["updated"])  # price-history 자체는 기록
        self.assertTrue(sp.parse_args(["--no-build"]).no_build)

    def test_out_mode_apply_does_not_touch_price_history(self):
        good_name = "퐁퐁 베이킹소다 주방세제 깔끔한 민트향 리필형 1.2L x 2개"
        data_path = write_data(self.dir, [make_product(code="087", pid="dishsoap-pongpong")])
        out_path = self.dir / "out" / "data.js"
        report_dir = self.dir / "reports"
        hist_before = self.hist_path.read_bytes()
        for today in ("2026-12-30", "2026-12-31"):
            code, out, _ = run_main(
                self._argv(today, data_path, report_dir, "--apply", "--out", str(out_path), "--codes", "087"),
                FakeTransport([json_resp(search_ok([cand(111, good_name, 4990, rocket=True)]))]),
            )
            self.assertEqual(code, 0)
        self.assertIn("[반영] #087", out)
        self.assertTrue(out_path.exists())
        self.assertEqual(self.hist_path.read_bytes(), hist_before)
        report = json.loads((report_dir / "diff_report.json").read_text(encoding="utf-8"))
        self.assertNotIn("price_history", report)
        self.assertNotIn("site_build", report)

    def test_merge_into_existing_today_snapshot_in_place(self):
        # 오늘 스냅샷(2026-12-30)에 이미 다른 상품이 있는 상태에서 2/2 반영 → 병합·유지
        self.base_hist["dates"].append("2026-12-30")
        self.base_hist["history"]["2026-12-30"] = {"keep-prod": {"price": 12000, "reviews": 5}}
        self._write_hist(self.base_hist)
        good_name = "퐁퐁 베이킹소다 주방세제 깔끔한 민트향 리필형 1.2L x 2개"
        p = make_product(code="087", pid="dishsoap-pongpong", price=5490, reviews=76127)
        data_path = write_data(self.dir, [p])
        report_dir = self.dir / "reports"
        for today in ("2026-12-29", "2026-12-30"):
            code, out, _ = run_main(
                self._argv(today, data_path, report_dir, "--apply", "--in-place", "--codes", "087"),
                FakeTransport([json_resp(search_ok([cand(111, good_name, 4990, rocket=True)]))]),
            )
            self.assertEqual(code, 0)
        self.assertIn("스냅샷 병합", out)
        hist = self._hist()
        day = hist["history"]["2026-12-30"]
        self.assertEqual(day["keep-prod"], {"price": 12000, "reviews": 5})
        self.assertEqual(day["dishsoap-pongpong"], {"price": 4990, "reviews": 76127})
        self.assertNotIn("2026-12-29", hist["history"])
        self.assertEqual(hist["dates"], ["2026-12-24", "2026-12-25", "2026-12-30"])


# ===========================================================================
# 10c. 순환 선택(P1-1) — last_attempted_at 기반 select_targets
# ===========================================================================
class TestRotationSelection(unittest.TestCase):
    @staticmethod
    def _pool(n: int = 6, date: str = "2026-12-25") -> list[dict]:
        return [make_product(code=f"{i:03d}", pid=f"prod-{i}", date=date) for i in range(1, n + 1)]

    def test_no_state_keeps_oldest_date_then_code_order(self):
        products = [
            make_product(code="003", pid="c", date="2026-12-25"),
            make_product(code="001", pid="a", date="2026-12-31"),
            make_product(code="002", pid="b", date="2026-12-25"),
        ]
        got = sp.select_targets(products, 3)
        self.assertEqual([p["code"] for p in got], ["002", "003", "001"])

    def test_never_attempted_beats_older_date_items_that_failed(self):
        # 001·002는 시도됐지만 실패로 기준일이 12-25 그대로. 003~006은 미시도(기준일이 더 최신이어도 먼저).
        products = [
            make_product(code="001", pid="a", date="2026-12-25"),
            make_product(code="002", pid="b", date="2026-12-25"),
            make_product(code="003", pid="c", date="2026-12-26"),
            make_product(code="004", pid="d", date="2026-12-27"),
            make_product(code="005", pid="e", date="2026-12-30"),
            make_product(code="006", pid="f", date="2026-12-31"),
        ]
        attempts = {
            "001": "2026-12-31T10:00:00+09:00",
            "002": "2026-12-31T10:00:00+09:00",
        }
        got = sp.select_targets(products, 4, None, attempts)
        self.assertEqual([p["code"] for p in got], ["003", "004", "005", "006"])

    def test_least_recently_attempted_comes_first(self):
        products = self._pool(6)
        attempts = {
            "001": "2026-12-31T03:00:00+09:00",
            "002": "2026-12-31T01:00:00+09:00",
            "003": "2026-12-31T05:00:00+09:00",
            "004": "2026-12-31T00:00:00+09:00",
            "005": "2026-12-31T02:00:00+09:00",
            "006": "2026-12-31T04:00:00+09:00",
        }
        got = sp.select_targets(products, 3, None, attempts)
        self.assertEqual([p["code"] for p in got], ["004", "002", "005"])

    def test_codes_filter_ignores_rotation_state(self):
        products = self._pool(6)
        attempts = {p["code"]: "2026-12-31T10:00:00+09:00" for p in products}
        got = sp.select_targets(products, None, ["005", "001"], attempts)
        self.assertEqual([p["code"] for p in got], ["005", "001"])

    def test_four_runs_cover_all_1040_and_a_day_gives_everyone_three_laps(self):
        # 실제 날짜 분포(12-25 648 · 12-26 182 · 12-27 72 · 12-30 51 · 12-31 87)를 흉내 낸 1,040종
        products: list[dict] = []
        for i in range(1, 1041):
            if i <= 648:
                date = "2026-12-25"
            elif i <= 830:
                date = "2026-12-26"
            elif i <= 902:
                date = "2026-12-27"
            elif i <= 953:
                date = "2026-12-30"
            else:
                date = "2026-12-31"
            products.append(make_product(code=f"{i:04d}", pid=f"prod-{i}", date=date))

        # 실패·보류로 date가 절대 안 바뀐다고 가정해도(=products의 date 고정) 순환은 모든 종목을 돈다.
        attempts: dict[str, str] = {}
        seen: dict[str, int] = {}
        for run in range(4):
            targets = sp.select_targets(products, 300, None, attempts)
            self.assertEqual(len(targets), 300)  # 같은 종목 중복 없음
            self.assertEqual(len({t["code"] for t in targets}), 300)
            ts = f"2026-12-31T{run * 2:02d}:00:00+09:00"
            for t in targets:
                attempts[t["code"]] = ts
                seen[t["code"]] = seen.get(t["code"], 0) + 1
        self.assertEqual(len(seen), 1040)  # 4회(8시간)면 1,040종 전체를 한 바퀴 이상

        for run in range(4, 12):
            targets = sp.select_targets(products, 300, None, attempts)
            ts = f"2026-12-31T{run * 2:02d}:00:00+09:00"
            for t in targets:
                attempts[t["code"]] = ts
                seen[t["code"]] = seen.get(t["code"], 0) + 1
        self.assertEqual(len(seen), 1040)
        self.assertGreaterEqual(min(seen.values()), 3)  # 하루 12회 × 300 = 3,600회 → 모두 3바퀴 이상

    def test_rotation_state_roundtrip_and_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sync_rotation.json"
            self.assertEqual(sp.load_rotation_state(path), {})
            sp.save_rotation_state(
                path,
                {"002": "2026-12-31T01:00:00+09:00", "001": "2026-12-31T00:00:00+09:00"},
                "2026-12-31",
            )
            self.assertEqual(
                sp.load_rotation_state(path),
                {"001": "2026-12-31T00:00:00+09:00", "002": "2026-12-31T01:00:00+09:00"},
            )
            obj = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(obj["version"], 1)
            self.assertEqual(obj["count"], 2)
            self.assertEqual(list(obj["attempts"].keys()), ["001", "002"])
            # 깨진 파일은 빈 사전
            path.write_text("{not json", encoding="utf-8")
            self.assertEqual(sp.load_rotation_state(path), {})

    def test_main_records_attempts_and_next_run_picks_unattempted(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = Path(tmp)
            products = [
                make_product(code="001", pid="prod-1", name="상품 하나 미니 1kg"),
                make_product(code="002", pid="prod-2", name="상품 둘 미니 2kg"),
                make_product(code="003", pid="prod-3", name="상품 셋 미니 3kg"),
            ]
            data_path = write_data(tmpdir, products)
            report_dir = tmpdir / "reports"
            # productId를 고정해 두면 보조 검색어 없이 1종당 1콜이다(빈 결과 → unmatched).
            sp.save_product_map(
                report_dir / sp.MAP_NAME,
                {p["code"]: {"productId": f"pin-{p['code']}", "productName": p["name"], "matchedAt": "2026-12-30"} for p in products},
                "2026-12-30",
            )
            base = ["--data", str(data_path), "--report-dir", str(report_dir), "--min-interval", "0", "--limit", "2"]
            code1, _out1, _c1 = run_main(base + ["--today", "2026-12-31"], FakeTransport([json_resp(search_ok([])), json_resp(search_ok([]))]))
            self.assertEqual(code1, 0)
            rep1 = json.loads((report_dir / sp.REPORT_JSON_NAME).read_text(encoding="utf-8"))
            self.assertEqual(rep1["attempted_codes"], ["001", "002"])
            self.assertEqual(rep1["rotation"]["attempted"], 2)
            state_path = report_dir / sp.ROTATION_NAME
            self.assertTrue(state_path.is_file())
            state = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(sorted(state["attempts"]), ["001", "002"])

            code2, _out2, _c2 = run_main(base + ["--today", "2026-12-31"], FakeTransport([json_resp(search_ok([])), json_resp(search_ok([]))]))
            self.assertEqual(code2, 0)
            rep2 = json.loads((report_dir / sp.REPORT_JSON_NAME).read_text(encoding="utf-8"))
            self.assertEqual(rep2["attempted_codes"], ["003", "001"])  # 미시도 003 → 가장 오래 전 001
            state2 = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(sorted(state2["attempts"]), ["001", "002", "003"])


# ===========================================================================
# 10f. 동일가 1회 확인 → 기준일 즉시 갱신 (2027-01-02)
#   · 핀 productId가 정확히 일치(product_id)하고 가격·빠른배송·품절·리뷰가 지금과 같으면
#     2회 연속 대기 없이 기준일(date·meta 날짜)만 오늘로 갱신한다.
#   · 가격 인하/인상·빠른배송·품절·리뷰 변동과 이름 유사도(name_fuzzy) 매칭은 기존 2회 규칙 유지.
#   · 다팩(수량 누락) 차단 같은 스펙 충돌 가드는 그대로다.
# ===========================================================================
class TestSamePriceInstantDateRefresh(unittest.TestCase):
    GOOD_NAME = "퐁퐁 베이킹소다 주방세제 깔끔한 민트향 리필형 1.2L x 2개"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        # price 5490 · rocket 1 · soldout 0 · reviews 76127 · date 2026-12-26
        self.product = make_product(date="2026-12-26")
        self.data_path = write_data(self.dir, [self.product])
        self.out_path = self.dir / "out" / "data.js"
        self.report_dir = self.dir / "reports"
        # 리다이렉트로 확인한 productId를 핀으로 고정해 둔 상태(신뢰 매칭)
        sp.save_product_map(
            self.report_dir / sp.MAP_NAME,
            {"087": {"productId": "111", "productName": self.GOOD_NAME, "matchedAt": "2027-01-01"}},
            "2027-01-01",
        )

    def tearDown(self):
        self.tmp.cleanup()

    def _argv(self, today: str, *extra: str, report_dir: Path | None = None):
        return [
            "--data", str(self.data_path),
            "--report-dir", str(report_dir or self.report_dir),
            "--min-interval", "0",
            "--today", today,
            *extra,
        ]

    def _read_json(self, name: str, report_dir: Path | None = None) -> dict:
        return json.loads((report_dir or self.report_dir).joinpath(name).read_text(encoding="utf-8"))

    def _run(self, today: str, responses, *extra: str, report_dir: Path | None = None):
        transport = FakeTransport(responses)
        code, out, _clock = run_main(self._argv(today, *extra, report_dir=report_dir), transport)
        return code, out, transport

    def _same_price_resp(self, **cand_extra):
        return json_resp(search_ok([cand(111, self.GOOD_NAME, 5490, rocket=True, **cand_extra)]))

    # ---- 단위: is_same_price_state -------------------------------------------
    def test_is_same_price_state_compares_only_observed_fields(self):
        p = self.product
        base = {"price": 5490, "rocket": True, "soldout": None, "reviews": None, "productId": "111"}
        self.assertTrue(sp.is_same_price_state(p, base))
        self.assertTrue(sp.is_same_price_state(p, {**base, "rocket": None}))  # 응답에 없으면 변경 없음
        self.assertFalse(sp.is_same_price_state(p, {**base, "price": 4990}))  # 가격 변동
        self.assertFalse(sp.is_same_price_state(p, {**base, "rocket": False}))  # 빠른배송 변동
        self.assertFalse(sp.is_same_price_state(p, {**base, "soldout": 1}))  # 품절 변동
        self.assertFalse(sp.is_same_price_state(p, {**base, "reviews": 76000}))  # 리뷰 변동
        self.assertTrue(sp.is_same_price_state(p, {**base, "soldout": 0, "reviews": 76127}))
        self.assertFalse(sp.is_same_price_state({**p, "price": 0}, base))  # 현재가 비정상

    # ---- 핵심: 핀 일치 + 동일가 1회 → 기준일 즉시 갱신 -------------------------
    def test_pinned_same_price_single_observation_refreshes_date_immediately(self):
        code, out, transport = self._run(
            "2027-01-02", [self._same_price_resp()],
            "--apply", "--out", str(self.out_path), "--codes", "087",
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(transport.calls), 1)
        self.assertIn("[동일가 확인] #087", out)
        self.assertIn("[반영] #087", out)
        self.assertTrue(self.out_path.exists())
        out_data, out_text = sp.load_data_js(self.out_path)
        product = out_data["products"][0]
        self.assertEqual(product["price"], 5490)  # 가격은 그대로
        self.assertEqual(product["date"], "2027-01-02")  # 기준일만 오늘로
        self.assertIn("1월 2일 기준", product["meta"])
        self.assertNotIn("12월 26일 기준", product["meta"])
        self.assertEqual(product["link"], self.product["link"])
        self.assertNotIn("로켓", out_text)

        report = self._read_json("diff_report.json")
        rec = report["records"][0]
        self.assertEqual(rec["status"], "proposal_applied")
        self.assertEqual(rec["change_type"], "unchanged")
        self.assertEqual(rec["observation_count"], 1)
        self.assertEqual(rec["reason_code"], "same_price_confirmed_once")
        self.assertTrue(rec["applied"])
        self.assertEqual(rec["from_date"], "2026-12-26")
        self.assertEqual(rec["to_date"], "2027-01-02")
        self.assertEqual(report["summary"]["confirmed"], 1)
        self.assertEqual(report["summary"]["applied"], 1)
        self.assertEqual(report["summary"]["price_same"], 1)
        self.assertEqual(report["summary"]["price_down"], 0)
        self.assertEqual(report["summary"]["pending"], 0)
        self.assertEqual(report["applied_codes"], ["087"])
        self.assertEqual(report["summary"]["links_changed"], 0)
        # 대기·제안 파일: 2회 대기 없음 · verified=1 · 즉시 경로 표시
        self.assertEqual(self._read_json("pending_observations.json")["count"], 0)
        proposals = self._read_json("proposed_updates.json")
        self.assertEqual(proposals["appliedCount"], 1)
        prop = proposals["proposals"][0]
        self.assertEqual(prop["status"], "applied")
        self.assertEqual(prop["verified"], 1)
        self.assertTrue(prop["same_price_instant"])
        self.assertEqual(prop["current"]["date"], "2026-12-26")
        self.assertEqual(prop["proposed"]["date"], "2027-01-02")
        self.assertEqual(out_data["meta"]["dateCounts"], {"2027-01-02": 1})

    def test_pinned_same_price_without_apply_only_creates_ready_proposal(self):
        code, out, _transport = self._run("2027-01-02", [self._same_price_resp()], "--codes", "087")
        self.assertEqual(code, 0)
        self.assertFalse(self.out_path.exists())
        self.assertEqual(self.data_path.read_text(encoding="utf-8"), sp.dump_data_js(make_data([self.product])))
        report = self._read_json("diff_report.json")
        rec = report["records"][0]
        self.assertEqual(rec["status"], "proposal_ready")
        self.assertEqual(rec["change_type"], "unchanged")
        self.assertEqual(rec["observation_count"], 1)
        self.assertFalse(rec["applied"])
        self.assertEqual(report["summary"]["confirmed"], 1)
        self.assertEqual(report["summary"]["applied"], 0)
        self.assertFalse(report["data_written"])
        proposals = self._read_json("proposed_updates.json")
        self.assertEqual(proposals["readyCount"], 1)
        self.assertEqual(proposals["proposals"][0]["verified"], 1)
        self.assertTrue(proposals["proposals"][0]["same_price_instant"])
        self.assertEqual(self._read_json("pending_observations.json")["count"], 0)
        self.assertIn("[동일가 확인] #087", out)

    # ---- 가격 변경은 1회 관측으로 절대 반영하지 않는다(2회 규칙 유지) --------------
    def test_pinned_price_drop_single_observation_still_waits_1of2(self):
        resp = json_resp(search_ok([cand(111, self.GOOD_NAME, 4990, rocket=True)]))
        code, out, _transport = self._run(
            "2027-01-02", [resp], "--apply", "--out", str(self.out_path), "--codes", "087"
        )
        self.assertEqual(code, 0)
        self.assertFalse(self.out_path.exists())  # 1회 관측으로는 미반영
        self.assertIn("[대기 1/2] #087", out)
        self.assertNotIn("[동일가 확인]", out)
        report = self._read_json("diff_report.json")
        rec = report["records"][0]
        self.assertEqual(rec["status"], "pending_1of2")
        self.assertEqual(rec["observation_count"], 1)
        self.assertEqual(report["summary"]["applied"], 0)
        self.assertEqual(report["summary"]["confirmed"], 0)
        pending = self._read_json("pending_observations.json")
        self.assertEqual(pending["observations"]["087"]["price"], 4990)
        self.assertEqual(pending["observations"]["087"]["count"], 1)
        self.assertEqual(self._read_json("proposed_updates.json")["count"], 0)

    def test_pinned_price_rise_single_observation_still_waits_1of2(self):
        resp = json_resp(search_ok([cand(111, self.GOOD_NAME, 5990, rocket=True)]))
        code, out, _transport = self._run(
            "2027-01-02", [resp], "--apply", "--out", str(self.out_path), "--codes", "087"
        )
        self.assertEqual(code, 0)
        self.assertFalse(self.out_path.exists())
        self.assertIn("[대기 1/2] #087", out)
        report = self._read_json("diff_report.json")
        self.assertEqual(report["records"][0]["status"], "pending_1of2")
        self.assertEqual(report["summary"]["applied"], 0)

    # ---- 같은 가격이어도 빠른배송·품절·리뷰가 바뀌면 2회 연속 일치 규칙 --------------
    def test_same_price_but_rocket_change_still_needs_two_observations(self):
        resp = json_resp(search_ok([cand(111, self.GOOD_NAME, 5490, rocket=False)]))
        code, out, _t = self._run(
            "2027-01-02", [resp], "--apply", "--out", str(self.out_path), "--codes", "087"
        )
        self.assertEqual(code, 0)
        self.assertFalse(self.out_path.exists())
        self.assertNotIn("[동일가 확인]", out)
        self.assertEqual(self._read_json("diff_report.json")["records"][0]["status"], "pending_1of2")
        pending = self._read_json("pending_observations.json")
        self.assertEqual(pending["observations"]["087"]["rocket"], False)
        # 두 번째 관측에서야 검증 통과 → 반영
        code, out, _t = self._run(
            "2027-01-02", [resp], "--apply", "--out", str(self.out_path), "--codes", "087"
        )
        self.assertEqual(code, 0)
        self.assertIn("[검증통과 2/2] #087", out)
        report = self._read_json("diff_report.json")
        rec = report["records"][0]
        self.assertEqual(rec["status"], "proposal_applied")
        self.assertEqual(rec["change_type"], "updated_other")
        self.assertEqual(rec["observation_count"], 2)
        out_data, _ = sp.load_data_js(self.out_path)
        self.assertEqual(out_data["products"][0]["rocket"], 0)
        self.assertEqual(out_data["products"][0]["price"], 5490)

    def test_same_price_but_soldout_change_still_needs_two_observations(self):
        resp = json_resp(search_ok([cand(111, self.GOOD_NAME, 5490, rocket=True, isSoldOut=True)]))
        code, out, _t = self._run(
            "2027-01-02", [resp], "--apply", "--out", str(self.out_path), "--codes", "087"
        )
        self.assertEqual(code, 0)
        self.assertFalse(self.out_path.exists())
        self.assertNotIn("[동일가 확인]", out)
        rec = self._read_json("diff_report.json")["records"][0]
        self.assertEqual(rec["status"], "pending_1of2")
        self.assertEqual(self._read_json("pending_observations.json")["observations"]["087"]["soldout"], 1)

    def test_same_price_but_reviews_change_still_needs_two_observations(self):
        resp = json_resp(search_ok([cand(111, self.GOOD_NAME, 5490, rocket=True, productReviewCount=80000)]))
        code, out, _t = self._run(
            "2027-01-02", [resp], "--apply", "--out", str(self.out_path), "--codes", "087"
        )
        self.assertEqual(code, 0)
        self.assertFalse(self.out_path.exists())
        self.assertNotIn("[동일가 확인]", out)
        rec = self._read_json("diff_report.json")["records"][0]
        self.assertEqual(rec["status"], "pending_1of2")
        self.assertEqual(self._read_json("pending_observations.json")["observations"]["087"]["reviews"], 80000)

    # ---- 핀이 없을 때(이름 유사도 매칭)는 같은 가격이어도 2회 규칙 → 다음 실행부터 즉시 ----------
    def test_fuzzy_same_price_first_observation_waits_then_pinned_second_run_is_instant(self):
        report_dir = self.dir / "reports_fuzzy"
        code, out, _t = self._run(
            "2027-01-02", [self._same_price_resp()], "--apply", "--out", str(self.out_path), "--codes", "087",
            report_dir=report_dir,
        )
        self.assertEqual(code, 0)
        self.assertFalse(self.out_path.exists())  # 이름 유사도 매칭 1회는 아직 반영 안 함
        self.assertIn("[대기 1/2] #087", out)
        self.assertEqual(self._read_json("diff_report.json", report_dir)["records"][0]["status"], "pending_1of2")
        # 첫 관측으로 productId를 학습해 핀 고정
        self.assertEqual(self._read_json("coupang_product_map.json", report_dir)["products"]["087"]["productId"], "111")
        # 두 번째 실행: 이제 핀 일치(product_id) → 1회 확인으로 기준일 즉시 갱신
        code, out, _t = self._run(
            "2027-01-02", [self._same_price_resp()], "--apply", "--out", str(self.out_path), "--codes", "087",
            report_dir=report_dir,
        )
        self.assertEqual(code, 0)
        self.assertIn("[동일가 확인] #087", out)
        report = self._read_json("diff_report.json", report_dir)
        rec = report["records"][0]
        self.assertEqual(rec["status"], "proposal_applied")
        self.assertEqual(rec["change_type"], "unchanged")
        self.assertEqual(rec["observation_count"], 1)
        out_data, _ = sp.load_data_js(self.out_path)
        self.assertEqual(out_data["products"][0]["date"], "2027-01-02")
        self.assertEqual(self._read_json("pending_observations.json", report_dir)["count"], 0)

    # ---- 다팩 차단(스펙 충돌)은 핀이 있어도 유지 ----------------------------------
    def test_pinned_multipack_missing_quantity_is_still_blocked(self):
        # 사이트 상품명은 '1.2L × 2개'(2개 다팩)인데 후보 API 상품명에는 수량이 없는 단품 → 차단
        unit_name = "퐁퐁 베이킹소다 주방세제 깔끔한 민트향 리필형 1.2L"
        resp = json_resp(search_ok([cand(111, unit_name, 5490, rocket=True)]))
        code, out, _t = self._run(
            "2027-01-02", [resp], "--apply", "--out", str(self.out_path), "--codes", "087"
        )
        self.assertEqual(code, 0)
        self.assertFalse(self.out_path.exists())
        self.assertNotIn("[동일가 확인]", out)
        report = self._read_json("diff_report.json")
        rec = report["records"][0]
        self.assertEqual(rec["status"], "unmatched")
        self.assertEqual(rec["reason_code"], "spec_conflict")
        self.assertEqual(report["summary"]["applied"], 0)
        self.assertEqual(report["summary"]["price_same"], 0)
        self.assertEqual(self._read_json("pending_observations.json")["count"], 0)
        self.assertEqual(self._read_json("proposed_updates.json")["count"], 0)
        self.assertEqual(self.data_path.read_text(encoding="utf-8"), sp.dump_data_js(make_data([self.product])))

    def test_pinned_spec_conflict_writes_conflict_detail_to_report_and_log(self):
        # 2027-01-02 1단계: 핀 spec_conflict 레코드에만 진단 정보(conflict_detail)가 붙는다.
        #  기존 레코드 필드(status·reason_code·api_price·product_id)와 data.js는 전혀 바뀌지 않는다.
        unit_name = "퐁퐁 베이킹소다 주방세제 깔끔한 민트향 리필형 1.2L"
        resp = json_resp(search_ok([cand(111, unit_name, 5490, rocket=True)]))
        code, out, _t = self._run(
            "2027-01-02", [resp], "--apply", "--out", str(self.out_path), "--codes", "087"
        )
        self.assertEqual(code, 0)
        self.assertFalse(self.out_path.exists())
        rec = self._read_json("diff_report.json")["records"][0]
        self.assertEqual(rec["status"], "unmatched")
        self.assertEqual(rec["reason_code"], "spec_conflict")
        self.assertIsNone(rec["api_price"])
        self.assertIsNone(rec["product_id"])
        self.assertEqual(rec["from_price"], 5490)
        self.assertEqual(
            rec["conflict_detail"],
            {
                "productId": "111",
                "productName": unit_name,
                "productPrice": 5490,
                "ratio": 1.0,
                "conflicts": ["cnt"],
            },
        )
        self.assertIn("[충돌] #087 productId 111", out)
        self.assertIn("비율 1.0", out)
        self.assertIn("충돌 cnt", out)
        self.assertEqual(self._read_json("pending_observations.json")["count"], 0)
        self.assertEqual(self._read_json("proposed_updates.json")["count"], 0)
        self.assertEqual(self.data_path.read_text(encoding="utf-8"), sp.dump_data_js(make_data([self.product])))

    # ---- 이미 동일가 1/2로 대기 중이던 건 → 다음 관측에서 자연스럽게 즉시 갱신 ----------
    def test_pending_same_price_1of2_is_refreshed_immediately_on_next_observation(self):
        sp.save_pending(
            self.report_dir / sp.PENDING_NAME,
            {
                "087": {
                    "price": 5490, "rocket": True, "soldout": None, "reviews": None,
                    "productId": "111", "productName": self.GOOD_NAME,
                    "observedAt": "2027-01-01", "firstSeenAt": "2027-01-01", "count": 1,
                    "matchMethod": "product_id",
                }
            },
            "2027-01-01",
        )
        code, out, _t = self._run(
            "2027-01-02", [self._same_price_resp()],
            "--apply", "--out", str(self.out_path), "--codes", "087",
        )
        self.assertEqual(code, 0)
        self.assertIn("[동일가 확인] #087", out)
        out_data, _ = sp.load_data_js(self.out_path)
        self.assertEqual(out_data["products"][0]["date"], "2027-01-02")
        self.assertEqual(out_data["products"][0]["price"], 5490)
        self.assertEqual(self._read_json("pending_observations.json")["count"], 0)
        rec = self._read_json("diff_report.json")["records"][0]
        self.assertEqual(rec["status"], "proposal_applied")
        self.assertEqual(rec["observation_count"], 1)

    def test_pending_changed_price_is_discarded_when_same_price_state_reconfirmed(self):
        # 직전에 4990원 하락 관측이 1회 대기 중이었는데, 오늘 5490원(현재가 그대로)이 다시 확인됨
        sp.save_pending(
            self.report_dir / sp.PENDING_NAME,
            {
                "087": {
                    "price": 4990, "rocket": True, "soldout": None, "reviews": None,
                    "productId": "111", "productName": self.GOOD_NAME,
                    "observedAt": "2027-01-01", "firstSeenAt": "2027-01-01", "count": 1,
                    "matchMethod": "product_id",
                }
            },
            "2027-01-01",
        )
        code, out, _t = self._run(
            "2027-01-02", [self._same_price_resp()],
            "--apply", "--out", str(self.out_path), "--codes", "087",
        )
        self.assertEqual(code, 0)
        self.assertEqual(self._read_json("pending_observations.json")["count"], 0)
        out_data, _ = sp.load_data_js(self.out_path)
        self.assertEqual(out_data["products"][0]["price"], 5490)
        self.assertEqual(out_data["products"][0]["date"], "2027-01-02")
        proposals = self._read_json("proposed_updates.json")
        self.assertEqual(proposals["appliedCount"], 1)
        self.assertEqual(proposals["proposals"][0]["proposed"]["price"], 5490)  # 4990 제안은 폐기


# ===========================================================================
# 10d. data.js → data/products.json 미러링(P0-3)
# ===========================================================================
class TestProductsJsonMirror(unittest.TestCase):
    @staticmethod
    def _pjson_item(dj: dict, **over) -> dict:
        q = {
            "id": dj["id"],
            "cat": dj["cat"],
            "catLabel": "주방·조리·식기",
            "kind": "ad",
            "name": dj["name"],
            "brand": dj["brand"],
            "price": 11111,
            "priceText": "11,111원",
            "unitPrice": "옛 단위",
            "reviews": 1,
            "fit": "옛 장점 문장",
            "pros": "옛 장점 한 줄",
            "con": "단점: 옛 단점 · 패스: 옛 패스",
            "link": dj["link"],
            "img": dj["img"],
            "updatedAt": "2026-12-25",
            "tags": ["빠른배송", "태그"],
            "meta": "리뷰 1개 · 옛스펙 · 12/25 기준",
            "buttons": [{"class": "btn primary", "text": "쿠팡에서 현재가 확인", "url": dj["link"]}],
            "badges": [{"class": "ad-tag", "text": "광고"}],
            "code": dj["code"],
        }
        q.update(over)
        return q

    def _write_pjson(self, dirpath: Path, items: list[dict]) -> Path:
        p = dirpath / "data" / "products.json"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            json.dumps({"schema": "harupick.products", "version": 2, "products": items}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return p

    def test_mirror_syncs_price_unit_meta_con_fit_and_keeps_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = Path(tmp)
            dj = make_product(code="087", pid="dishsoap-pongpong", price=4990, reviews=76200, date="2026-12-31", meta="리뷰 76,200개 · 빠른배송 · 12월 31일 기준")
            dj["unit"] = "100ml당 약 208원"
            dj["fit"] = "기름기 적은 설거지용"
            dj["con"] = "리필형(용기 별도)"
            dj["pass"] = "무향 세제 원할 시"
            pj = self._write_pjson(tmpdir, [self._pjson_item(dj)])
            before = json.loads(pj.read_text(encoding="utf-8"))["products"][0]

            res = sp.mirror_data_to_products_json(make_data([dj]), pj)
            self.assertTrue(res["written"])
            self.assertEqual(res["changed_codes"], ["087"])
            for f in ("price", "priceText", "reviews", "updatedAt", "unitPrice", "meta", "con", "fit"):
                self.assertIn(f, res["field_counts"])
            after = json.loads(pj.read_text(encoding="utf-8"))["products"][0]
            self.assertEqual(after["price"], 4990)
            self.assertEqual(after["priceText"], "4,990원")
            self.assertEqual(after["reviews"], 76200)
            self.assertEqual(after["updatedAt"], "2026-12-31")
            self.assertEqual(after["unitPrice"], "100ml당 약 208원")
            self.assertEqual(after["meta"], "리뷰 76,200개 · 빠른배송 · 12/31 기준")  # data.js 표기 → products 표기
            self.assertEqual(after["con"], "단점: 리필형(용기 별도) · 패스: 무향 세제 원할 시")
            self.assertEqual(after["fit"], "기름기 적은 설거지용")
            # 링크·이미지·버튼·배지·태그는 그대로
            self.assertEqual(after["link"], before["link"])
            self.assertEqual(after["buttons"], before["buttons"])
            self.assertEqual(after["badges"], before["badges"])
            self.assertEqual(after["tags"], before["tags"])
            self.assertEqual(after["img"], before["img"])

            # 두 번째 호출은 멱등(변경 0 · 파일 미기록)
            res2 = sp.mirror_data_to_products_json(make_data([dj]), pj)
            self.assertFalse(res2["written"])
            self.assertEqual(res2["changed_codes"], [])
            self.assertEqual(sp.count_data_products_mismatches(make_data([dj]), pj), {f: 0 for f in ("price", "reviews", "updatedAt", "unitPrice", "meta", "con", "fit", "pros")})

    def test_mirror_syncs_pros_field(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = Path(tmp)
            dj = make_product(code="101", pid="pantshanger-natureliving", price=9900, date="2027-01-01")
            dj["unit"] = "1개당 약 495원"
            dj["pros"] = "개당 약 495원으로 집게 없이 바지를 걸어 옷장 공간을 아껴요"
            item = self._pjson_item(dj, pros="개당 446원으로 집게 없이 바지를 걸어 옷장 공간을 아껴요")
            pj = self._write_pjson(tmpdir, [item])
            self.assertEqual(sp.count_data_products_mismatches(make_data([dj]), pj)["pros"], 1)
            res = sp.mirror_data_to_products_json(make_data([dj]), pj)
            self.assertTrue(res["written"])
            self.assertIn("pros", res["field_counts"])
            after = json.loads(pj.read_text(encoding="utf-8"))["products"][0]
            self.assertEqual(after["pros"], dj["pros"])
            self.assertEqual(sp.count_data_products_mismatches(make_data([dj]), pj)["pros"], 0)

    def test_count_mismatches_before_and_after(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = Path(tmp)
            dj = make_product(code="149", pid="monitorarm-camel-ca1", price=29000, reviews=4855, date="2026-12-30")
            dj["unit"] = "CA1 · 1세트"
            pj = self._write_pjson(tmpdir, [self._pjson_item(dj, price=28710, priceText="28,710원", updatedAt="2026-12-25")])
            before = sp.count_data_products_mismatches(make_data([dj]), pj)
            self.assertGreater(before["price"], 0)
            self.assertGreater(before["updatedAt"], 0)
            sp.mirror_data_to_products_json(make_data([dj]), pj)
            after = sp.count_data_products_mismatches(make_data([dj]), pj)
            self.assertEqual(sum(after.values()), 0)

    def test_empty_unit_mirrors_to_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = Path(tmp)
            dj = make_product(code="017", pid="airfryer-oyeah")
            dj["unit"] = ""
            pj = self._write_pjson(tmpdir, [self._pjson_item(dj, unitPrice="옛 단위")])
            sp.mirror_data_to_products_json(make_data([dj]), pj)
            after = json.loads(pj.read_text(encoding="utf-8"))["products"][0]
            self.assertIsNone(after["unitPrice"])

    def test_mirror_products_cli_flag_no_network_and_no_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = Path(tmp)
            dj = make_product(code="087", price=4990, date="2026-12-31")
            data_path = write_data(tmpdir, [dj])
            pj = self._write_pjson(tmpdir, [self._pjson_item(dj)])
            report_dir = tmpdir / "reports"
            transport = FakeTransport([])  # 호출되면 AssertionError
            code, out, _clock = run_main(
                ["--data", str(data_path), "--report-dir", str(report_dir), "--mirror-products"],
                transport,
                env={},
            )
            self.assertEqual(code, 0)
            self.assertEqual(transport.calls, [])
            self.assertFalse(report_dir.exists())
            self.assertIn("미러링", out)
            after = json.loads(pj.read_text(encoding="utf-8"))["products"][0]
            self.assertEqual(after["price"], 4990)
            self.assertEqual(after["updatedAt"], "2026-12-31")
            self.assertTrue(sp.parse_args(["--mirror-products"]).mirror_products)

    def test_in_place_apply_mirrors_into_products_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmpdir = Path(tmp)
            good_name = "퐁퐁 베이킹소다 주방세제 깔끔한 민트향 리필형 1.2L x 2개"
            dj = make_product(code="087", pid="dishsoap-pongpong", name=good_name, price=5490, reviews=76127)
            data_path = write_data(tmpdir, [dj])
            pj = self._write_pjson(tmpdir, [self._pjson_item(dj)])
            report_dir = tmpdir / "reports"
            # price-history 파일(레포 레이아웃)도 준비 — 2회차 반영 시 함께 기록된다
            (tmpdir / "data" / "price-history.json").write_text(
                json.dumps({"schema": "harupick.price-history", "version": 1, "dates": [], "history": {}}, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            for today in ("2026-12-30", "2026-12-31"):
                code, out, _c = run_main(
                    ["--data", str(data_path), "--report-dir", str(report_dir), "--min-interval", "0", "--today", today, "--apply", "--in-place", "--codes", "087"],
                    FakeTransport([json_resp(search_ok([cand(111, good_name, 4990, rocket=True)]))]),
                )
                self.assertEqual(code, 0)
            self.assertIn("data/products.json 미러링", out)
            after = json.loads(pj.read_text(encoding="utf-8"))["products"][0]
            self.assertEqual(after["price"], 4990)
            self.assertEqual(after["priceText"], "4,990원")
            self.assertEqual(after["updatedAt"], "2026-12-31")
            self.assertIn("12/31 기준", after["meta"])
            self.assertEqual(after["reviews"], 76127)
            self.assertEqual(after["link"], dj["link"])
            report = json.loads((report_dir / sp.REPORT_JSON_NAME).read_text(encoding="utf-8"))
            self.assertTrue(report["products_mirror"]["written"])
            self.assertEqual(report["products_mirror"]["changed_codes"], ["087"])
            self.assertEqual(report["site_build"]["reason"], "build_script_missing")


# ===========================================================================
# 11. 부속 문서 · 워크플로 파일 점검
# ===========================================================================
class TestDocsAndWorkflow(unittest.TestCase):
    @staticmethod
    def _workflow_yml_path() -> Path:
        """워크플로 파일 탐색: 작업 폴더(work/coupang_api_sync) → CI 레이아웃(.github/workflows)."""
        candidates = [
            HERE / "coupang-api-sync.yml",
            HERE.parent.parent / ".github" / "workflows" / "coupang-api-sync.yml",
        ]
        for candidate in candidates:
            if candidate.exists():
                return candidate
        return candidates[0]

    def test_workflow_yaml_content(self):
        yml_path = self._workflow_yml_path()
        self.assertTrue(yml_path.exists(), f"워크플로 파일을 찾지 못함: {yml_path}")
        text = yml_path.read_text(encoding="utf-8")
        # 스케줄: 목표는 매 2시간(UTC 0분) = 하루 12회. 다만 워크플로 파일 변경은 GitHub App
        # `workflows` 권한이 있어야 푸시할 수 있어, 그 권한이 생기기 전까지는 레거시 1일 1회
        # (0 21 * * *)도 허용한다. (배포 후에는 0 */2 * * * 이어야 통과)
        self.assertTrue(
            ("0 */2 * * *" in text) or ("0 21 * * *" in text),
            "워크플로에 cron 스케줄이 없습니다",
        )
        self.assertIn("workflow_dispatch", text)
        self.assertIn("secrets.COUPANG_ACCESS_KEY", text)
        self.assertIn("secrets.COUPANG_SECRET_KEY", text)
        self.assertIn("steps.secrets_check.outputs.present == 'true'", text)
        self.assertIn("sync_prices.py", text)
        self.assertIn("test_sync.py", text)
        self.assertIn("proposed_updates.json", text)
        self.assertIn("--apply", text)
        self.assertIn("git pull --rebase origin main", text)  # 커밋 후 푸시 전 원격 rebase
        self.assertIn("50~100", text)  # 초기 운영 권장 limit 안내
        self.assertNotIn(ACCESS_KEY, text)
        try:
            import yaml  # type: ignore
        except ImportError:
            return
        doc = yaml.safe_load(text)
        self.assertIsInstance(doc, dict)
        steps = doc["jobs"]["sync"]["steps"]
        names = [s.get("name") for s in steps]
        self.assertIn("Check Coupang Secrets", names)
        self.assertIn("Sync prices from Coupang Open API", names)
        sync_step = next(s for s in steps if s.get("name") == "Sync prices from Coupang Open API")
        self.assertIn("--apply", sync_step["run"])
        self.assertIn("steps.secrets_check.outputs.present == 'true'", str(sync_step.get("if")))

    def test_readme_has_three_step_guide_and_constraints(self):
        text = (HERE / "README_SETUP.md").read_text(encoding="utf-8")
        for needle in [
            "COUPANG_ACCESS_KEY",
            "COUPANG_SECRET_KEY",
            "COUPANG_PARTNER_ID",
            "--limit 5 --dry-run",
            "2회 연속",
            "proposed_updates.json",
            "pending_observations.json",
            "빠른배송",
            "link.coupang.com",
            "06:00 KST",
            "재고",
            "2배 이상",
        ]:
            self.assertIn(needle, text, f"README에 '{needle}' 누락")

    def test_client_cli_missing_and_present_env(self):
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"COUPANG_ACCESS_KEY": "", "COUPANG_SECRET_KEY": ""}, clear=False):
            with contextlib.redirect_stdout(buf):
                self.assertEqual(cc._cli(["--dry-run"]), 0)  # noqa: SLF001
        self.assertIn("dry-run", buf.getvalue())

        buf2 = io.StringIO()
        with mock.patch.dict(os.environ, CREDS_ENV, clear=False):
            with contextlib.redirect_stdout(buf2):
                self.assertEqual(cc._cli(["--dry-run"]), 0)  # noqa: SLF001
        out = buf2.getvalue()
        self.assertIn("****1234", out)
        self.assertNotIn(ACCESS_KEY, out)
        self.assertNotIn(SECRET_KEY, out)


class TestStageWorktreeChanges(unittest.TestCase):
    """2026-12-31 cron 52917979807: 커밋 단계의 unstaged changes 실패 방지용 스테이징."""

    def test_non_git_dir_is_skipped_quietly(self):
        with tempfile.TemporaryDirectory() as td:
            res = sp.stage_worktree_changes(Path(td))
            self.assertFalse(res["staged"])
            self.assertEqual(res["reason"], "not_a_git_repo")

    def test_git_repo_stages_all_changes(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            subprocess.run(["git", "init", "-q"], cwd=td, check=True)
            subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=td, check=True)
            subprocess.run(["git", "config", "user.name", "t"], cwd=td, check=True)
            (root / "tracked.txt").write_text("a", encoding="utf-8")
            subprocess.run(["git", "add", "tracked.txt"], cwd=td, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=td, check=True)
            # 워크플로 git add 경로 밖에서 생기는 변경(미러링·build 산출물)을 흉내낸다
            (root / "tracked.txt").write_text("b", encoding="utf-8")
            (root / "data").mkdir()
            (root / "data" / "products.json").write_text("{}", encoding="utf-8")
            res = sp.stage_worktree_changes(root)
            self.assertTrue(res["staged"])
            status = subprocess.run(
                ["git", "status", "--porcelain"], cwd=td, capture_output=True, text=True, check=True
            ).stdout
            self.assertNotIn(" M ", status)  # unstaged 없음
            self.assertNotIn("?? ", status)  # untracked 없음
            self.assertIn("M  tracked.txt", status)
            self.assertIn("A  data/products.json", status)


class TestProductMapIntegrity(unittest.TestCase):
    """reports/coupang_product_map.json —— 시드(2027-01-02) 이후 항상 지켜야 하는 불변식."""

    def test_repo_map_pins_are_numeric_unique_and_known_codes(self):
        path = HERE / "reports" / sp.MAP_NAME
        self.assertTrue(path.exists(), f"{path} 없음")
        obj = json.loads(path.read_text(encoding="utf-8"))
        products = obj["products"]
        self.assertEqual(obj["productCount"], len(products))
        pids = [str(e["productId"]) for e in products.values()]
        self.assertTrue(all(pid.isdigit() for pid in pids), "productId는 숫자형만")
        self.assertEqual(len(pids), len(set(pids)), "productId 중복 금지")
        for code, e in products.items():
            self.assertTrue(str(code) == code and code.isdigit(), f"code 형식: {code!r}")
            self.assertTrue(str(e.get("productName") or "").strip(), f"#{code} productName 비어 있음")
            self.assertRegex(str(e.get("matchedAt") or ""), r"^\d{4}-\d{2}-\d{2}$", f"#{code} matchedAt 형식")
        # data.js 에 있는 상품 코드만 핀으로 등록된다
        data, _ = sp.load_data_js(HERE.parent.parent / "data.js")
        known = {str(p["code"]) for p in data["products"]}
        self.assertEqual(set(products) - known, set())
        # 2027-01-02 시드 후 1,037종 전부 핀 등록(커버리지 100%)
        self.assertEqual(set(known) - set(products), set())


if __name__ == "__main__":
    unittest.main(verbosity=2)
