#!/usr/bin/env python3
"""sync_prices.py — 쿠팡 파트너스 Open API로 셀렉트마켓 data.js의 가격·품절·리뷰·배송 정보를 안전하게 제안·반영

[안전 로직 — 2026-12-30 @juns2 실호출 검증 결과 반영]
  · products/search에는 재고(품절) 필드가 없고, 호출 시점·옵션에 따라 가격이 달라질 수 있다.
  · 그래서 **1회 관측값 즉시 반영 금지**. 관측을 pending_observations.json에 쌓고,
    **2회 연속 같은 값(가격·빠른배송·품절·리뷰·productId)이 관측**돼야만
    proposed_updates.json에 '검증 통과 제안(ready)'으로 올린다.
  · 예외 — **동일가 1회 확인(2027-01-02)**: 핀 productId가 정확히 일치하는 신뢰 매칭(product_id)이고
    가격·빠른배송·품절·리뷰가 지금 data.js 값과 하나도 다르지 않으면(바뀐 값 없음),
    2회 연속 대기 없이 **기준일(date·meta 날짜)만 오늘로** 갱신한다.
    (가격 인하/인상과 빠른배송·품절·리뷰 변동은 기존 2회 연속 일치 규칙을 그대로 거친다 — 날짜만 바꾸는 경우에만 허용)
  · 제안 가격이 기존 data.js 가격보다 **2배 이상(또는 1/2 이하) 급변**하면 자동 반영 보류
    (status=held_review_required — 사람이 확인).
  · `--apply`일 때만 proposed_updates.json의 ready 제안을 data.js에 반영한다(원자적 쓰기 + 기록 전 검증).
  · 가격이 실제 반영되면 unit·unitPrice·meta·con·fit·pros·bc의 금액 문구를 새 가격 비율로 자동 환산·동기화한다
    (2026-12-30 #211·#212 구 가격 잔존 버그 수정). 자동 치환이 모호한 가격 언급은 stale_price_warnings로 남긴다.
  · --apply --in-place 로 data.js에 실제 반영되면 data/price-history.json의 오늘(KST) 스냅샷에도
    그 상품들만 append/update 한다(2/2 검증을 통과해 반영된 가격만 · 과거 스냅샷 무수정 · 기존 스키마 유지).
    price-history.json이 바뀌면 scripts/build.py를 실행해 /drops/ 등 정적 페이지를 자동 재생성한다(--no-build로 끄기).

원칙 (하나라도 어기면 갱신하지 않고 기존 값을 보존)
  1. API가 2회 연속 확인해 준 제안만 data.js에 반영한다.
  2. 응답이 없거나, 실패했거나, 모호하면(가격 없음·후보 2개 이상·productId 불일치 등)
     기존 가격·기준일·링크를 절대 덮어쓰지 않는다.
  3. 제휴 링크(link.coupang.com)는 절대 수정하지 않는다.
  4. 배송 표기는 `빠른배송`으로 통일한다(로켓 표기는 자동 치환).
  5. 호출은 최소 간격(기본 1.5초)을 지키고, 429/403이 오면 즉시 모든 호출을 멈춘다.
  6. 로그·리포트에 키 원문을 절대 남기지 않는다(마스킹).
  7. 입력 data.js는 읽기 전용 참조다. 기본 출력은 out/data.js이며, 제자리 갱신은 --in-place 명시 시에만.

사용법
  python3 sync_prices.py --dry-run --limit 5          # 네트워크 0회 · 파일 쓰기 없음
  python3 sync_prices.py --dry-run --codes 087,089    # 특정 코드만 확인
  python3 sync_prices.py --limit 5                    # 관측 미리보기 (제안·대기 파일만 기록, data.js 미기록)
  python3 sync_prices.py --apply --limit 5            # 2회 검증 통과 제안을 out/data.js에 반영
  python3 sync_prices.py --apply --in-place           # 리포지토리 안에서 data.js 제자리 갱신 (워크플로용)

  ※ 2회 연속 일치 검증 때문에, 새 값이 data.js에 반영되려면 보통 서로 다른 두 번의 실행이 필요하다.
    (1회차: 대기 1/2 저장 → 2회차: 같은 값 재관측 → 검증 통과 제안 → --apply면 즉시 반영)
"""
from __future__ import annotations

import argparse
import copy
import difflib
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import coupang_client as cc  # noqa: E402

# ---------------------------------------------------------------------------
# 경로 / 상수
# ---------------------------------------------------------------------------
DATA_PREFIX = "window.SAENGPILPUM_DATA = "
DATA_SUFFIX = ";"
KST = timezone(timedelta(hours=9))

# 참조 data.js 탐색: 저장소 CI 레이아웃(scripts/coupang_api_sync → repo 루트 data.js) 우선,
# 없으면 작업 폴더(work/coupang_api_sync → work/altteulmarket-v39-prod/data.js).
REPO_ROOT_DATA_PATH = SCRIPT_DIR.parent.parent / "data.js"
WORK_REFERENCE_DATA_PATH = SCRIPT_DIR.parent / "altteulmarket-v39-prod" / "data.js"
REFERENCE_DATA_PATH = REPO_ROOT_DATA_PATH if REPO_ROOT_DATA_PATH.exists() else WORK_REFERENCE_DATA_PATH
DEFAULT_OUT_PATH = SCRIPT_DIR / "out" / "data.js"
DEFAULT_REPORT_DIR = SCRIPT_DIR
REPORT_JSON_NAME = "diff_report.json"
REPORT_MD_NAME = "price_changes_summary.md"
MAP_NAME = "coupang_product_map.json"
PENDING_NAME = "pending_observations.json"
PROPOSED_NAME = "proposed_updates.json"
ROTATION_NAME = "sync_rotation.json"     # code → 마지막 시도 시각(순환 선택용)
PRODUCTS_JSON_REL = Path("data") / "products.json"  # data.js 미러링 대상(사이트 단일 데이터)

DEFAULT_MATCH_THRESHOLD = 0.85
DEFAULT_MIN_MARGIN = 0.05
DEFAULT_MAX_CHANGE_RATIO = 2.0   # 직전(기존 data.js) 대비 2배 이상 급변 → 자동 반영 보류
REQUIRED_CONSECUTIVE_MATCHES = 2  # 2회 연속 일치해야 제안 생성
# 동일가(무변동) 1회 확인으로 기준일만 즉시 갱신할 수 있는 '신뢰 매칭' 방법.
# 핀 productId가 검색 결과에서 정확히 일치(product_id)한 경우만 — 이름 유사도(name_fuzzy)는 2회 연속 유지.
TRUSTED_SAME_PRICE_METHODS = ("product_id",)

# 최종 상태 분류 ---------------------------------------------------------------
# 검증 통과(2/2) — proposed_updates.json에 제안으로 올라간 상태
PROPOSAL_STATUSES = ("proposal_ready", "proposal_applied")
# 관측 대기(1/2)
PENDING_STATUSES = ("pending_1of2", "pending_changed_reset")
# 보류
HELD_STATUSES = ("held_price_jump", "held_ambiguous")
# 실패
FAILED_STATUSES = (
    "failed_api_error",
    "failed_invalid_response",
    "failed_rate_limited",
    "unmatched",
)
# 건너뜀
SKIPPED_STATUSES = ("skipped_rate_limit", "skipped_budget")

# apply_candidate가 돌려주는 변경 유형
CHANGE_TYPES = ("price_down", "price_up", "unchanged", "updated_other")

STATUS_LABELS = {
    "proposal_ready": "검증 통과 제안(2/2)",
    "proposal_applied": "검증 통과·반영 완료(2/2)",
    "pending_1of2": "검증 대기(1/2)",
    "pending_changed_reset": "검증 대기 리셋(1/2)",
    "held_price_jump": "보류·가격 급변",
    "held_ambiguous": "보류·후보 모호",
    "failed_api_error": "실패·API 오류",
    "failed_invalid_response": "실패·응답 모호",
    "failed_rate_limited": "실패·호출 차단",
    "unmatched": "실패·일치 상품 미확인",
    "skipped_rate_limit": "건너뜀·호출 차단",
    "skipped_budget": "건너뜀·호출 한도",
}
CHANGE_LABELS = {
    "price_down": "인하",
    "price_up": "인상",
    "updated_other": "가격 외 정보 갱신",
    "unchanged": "동일가 확인(기준일 갱신)",
}
REASON_KR = {
    "pinned_product_id_not_found": "매칭된 productId가 검색 결과에 없음 (품절·순위 이탈 가능 — 추정 금지, 기존 값 보존)",
    "no_confident_match": "이름 유사도 기준 미달 (일치 상품 미확인)",
    "ambiguous_match": "비슷한 후보가 2개 이상이라 어느 쪽인지 모호",
    "spec_conflict": "후보가 수량·용량·모델 등 스펙과 달라 차단 (오매칭 방지)",
    "invalid_price": "응답의 상품가격이 없거나 0 이하 (모호 응답)",
}

# 배송 표기 통일: 왼쪽 표기는 출력에 남기지 않는다.
DELIVERY_WORD_REPLACEMENTS = (
    ("로켓배송", "빠른배송"),
    ("로켓 배송", "빠른배송"),
    ("로켓", "빠른"),
)
FORBIDDEN_DELIVERY_MARK = "로켓"

DATE_TOKEN_RE = re.compile(r"\d{1,2}월 \d{1,2}일 기준")
REVIEW_TOKEN_RE = re.compile(r"^리뷰 ([\d,]+)개$")

LogFn = Callable[[str], None]


# ---------------------------------------------------------------------------
# data.js 입출력
# ---------------------------------------------------------------------------
def load_data_js(path: Path) -> tuple[dict[str, Any], str]:
    """`window.SAENGPILPUM_DATA = {...};` 형식의 data.js를 읽어 (객체, 원문) 반환."""
    text = Path(path).read_text(encoding="utf-8")
    stripped = text.strip()
    if not stripped.startswith(DATA_PREFIX):
        raise ValueError(f"data.js 형식이 아닙니다(접두어 없음): {path}")
    if not stripped.endswith(DATA_SUFFIX):
        raise ValueError(f"data.js 형식이 아닙니다(끝 ';' 없음): {path}")
    obj = json.loads(stripped[len(DATA_PREFIX): -len(DATA_SUFFIX)])
    if not isinstance(obj, dict) or not isinstance(obj.get("products"), list):
        raise ValueError(f"data.js에 products 배열이 없습니다: {path}")
    return obj, text


def dump_data_js(obj: Mapping[str, Any]) -> str:
    """data.js 원문 형식으로 직렬화 (원문과 같은 구분자 → 변경이 없으면 바이트까지 동일)."""
    return (
        DATA_PREFIX
        + json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
        + DATA_SUFFIX
        + "\n"
    )


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def write_text_atomic(path: Path, text: str) -> None:
    """같은 폴더 임시 파일에 쓰고 os.replace — 중간에 끊겨도 원본이 깨지지 않는다."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fp:
            fp.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def today_kst() -> str:
    return datetime.now(KST).strftime("%Y-%m-%d")


def now_kst_iso() -> str:
    return datetime.now(KST).isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# v4.x: price-history.json 자동 누적 + /drops/ 재빌드 연동
#   --apply --in-place 로 2/2 검증 통과 가격이 data.js에 실제 반영되면,
#   같은 날짜(KST) 스냅샷에 그 상품들의 price·reviews를 append/update 한다.
#   · 스키마(harupick.price-history)와 과거 스냅샷은 절대 건드리지 않는다.
#   · 오늘 스냅샷이 이미 있으면 해당 상품 코드만 덮어쓰고 다른 상품은 유지.
#   · 반영 조건: applied_codes(=2/2 검증 통과 후 data.js에 적용된 코드)만 기록.
#     추측·보류(급변)·유사도 미달·대기(1/2) 상품은 기록하지 않는다.
#   · price-history.json이 바뀌면 레포의 scripts/build.py를 실행해 /drops/ 등 정적 페이지를 재생성.
# ---------------------------------------------------------------------------
PRICE_HISTORY_REL = Path("data") / "price-history.json"
BUILD_SCRIPT_REL = Path("scripts") / "build.py"


def price_history_path_for(data_path: Path) -> Path:
    """data.js 옆의 data/price-history.json (레포 레이아웃: <root>/data.js + <root>/data/price-history.json)."""
    return Path(data_path).resolve().parent / PRICE_HISTORY_REL


def build_price_history_records(
    work_data: Mapping[str, Any],
    applied_codes: Sequence[str],
) -> tuple[dict[str, dict[str, int]], list[str]]:
    """applied_codes(2/2 검증 통과·data.js 반영 코드)만 price-history 레코드로 변환.

    반환: ({product_id: {"price": int, "reviews": int}}, 기록하지 못한 코드 목록).
    가격이 양의 정수가 아니거나 data.js에 없는 코드는 기록하지 않는다.
    """
    by_code = {str(p.get("code")): p for p in work_data.get("products", [])}
    records: dict[str, dict[str, int]] = {}
    skipped: list[str] = []
    for raw_code in applied_codes:
        code = str(raw_code)
        product = by_code.get(code)
        if not product:
            skipped.append(code)
            continue
        pid = product.get("id")
        price = product.get("price")
        if not isinstance(pid, str) or not pid or isinstance(price, bool) or not isinstance(price, int) or price <= 0:
            skipped.append(code)
            continue
        rec: dict[str, int] = {"price": price}
        reviews = product.get("reviews")
        if isinstance(reviews, int) and not isinstance(reviews, bool) and reviews >= 0:
            rec["reviews"] = reviews
        records[pid] = rec
    return records, skipped


def record_price_history(
    hist_path: Path,
    work_data: Mapping[str, Any],
    applied_codes: Sequence[str],
    today: str,
    *,
    updated_at: Optional[str] = None,
) -> dict[str, Any]:
    """오늘(KST) price-history 스냅샷에 2/2 검증·반영된 상품만 append/update 한다.

    - hist_path가 없거나 JSON 스키마가 깨져 있으면 아무것도 쓰지 않고 사유를 반환한다.
    - dates는 정렬·중복 제거, history[과거 날짜]는 절대 수정하지 않는다.
    - 오늘 엔트리가 있으면 해당 상품 코드만 덮어쓰고 다른 상품은 유지, 없으면 새로 만든다.
    """
    path = Path(hist_path)
    result: dict[str, Any] = {
        "updated": False,
        "path": str(path),
        "date": today,
        "codes": [],
        "created_date": False,
        "skipped": [],
    }
    records, skipped = build_price_history_records(work_data, applied_codes)
    result["skipped"] = skipped
    if not records:
        result["reason"] = "no_applied_records"
        return result
    if not path.exists():
        result["reason"] = "price_history_missing"
        return result
    try:
        hist = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        result["reason"] = "price_history_unreadable"
        return result
    if not isinstance(hist, dict) or not isinstance(hist.get("history"), dict):
        result["reason"] = "price_history_invalid_schema"
        return result

    history = hist["history"]
    day = history.get(today)
    if isinstance(day, dict):
        day.update(records)  # 오늘 스냅샷: 해당 상품 코드만 덮어쓰고 나머지 상품 유지
    else:
        history[today] = dict(records)
        result["created_date"] = True

    dates = hist.get("dates")
    if not isinstance(dates, list):
        dates = []
    hist["dates"] = sorted({str(d) for d in dates if isinstance(d, str)} | {today})
    hist["updatedAt"] = updated_at or now_kst_iso()
    write_text_atomic(path, json.dumps(hist, ensure_ascii=False, indent=2) + "\n")

    result["updated"] = True
    result["codes"] = sorted(records)
    return result


def stage_worktree_changes(repo_root: Path, *, timeout_sec: float = 120.0) -> dict[str, Any]:
    """CI(in-place) 실행이 만든 모든 변경을 git 인덱스에 올린다(워크플로 커밋 단계 보완).

    2026-12-31 cron 52917979807 실패: 워크플로 커밋 단계가 `git add` 하는 경로(data.js·reports·
    price-history·drops) 밖의 파일(data/products.json·/p/·/guide/·/vs/·catalog 등)이 build.py에서
    바뀌면 `git pull --rebase`가 "unstaged changes"로 실패해 갱신이 푸시되지 않는다.
    워크플로 파일은 수정할 수 없어(권한 403) 스크립트가 마지막에 `git add -A`로 남은 변경까지
    인덱스에 올려 이 실패를 막는다. git 저장소가 아니면 조용히 건너뛴다(단위 테스트·임시 폴더).
    """
    root = Path(repo_root)
    if not (root / ".git").exists():
        return {"staged": False, "reason": "not_a_git_repo"}
    try:
        proc = subprocess.run(
            ["git", "add", "-A"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"staged": False, "reason": f"git_error: {type(exc).__name__}: {exc}"}
    return {
        "staged": proc.returncode == 0,
        "returncode": proc.returncode,
        "stderr": (proc.stderr or "")[-200:],
    }


def run_site_build(repo_root: Path, *, timeout_sec: float = 600.0) -> dict[str, Any]:
    """price-history 변경 후 build.py를 실행해 /drops/ 등 정적 페이지를 재생성한다.

    scripts/build.py가 없는 레이아웃(작업 폴더·단위 테스트)에서는 조용히 건너뛴다.
    build 실패해도 예외를 던지지 않고 결과(returncode)만 보고한다 — data.js·price-history는 이미 기록됨.
    """
    root = Path(repo_root)
    build_py = root / BUILD_SCRIPT_REL
    if not build_py.is_file():
        return {"ran": False, "reason": "build_script_missing"}
    try:
        proc = subprocess.run(
            [sys.executable, str(build_py)],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ran": False, "reason": f"build_error: {type(exc).__name__}: {exc}"}
    changed = [
        ln.strip()[len("updated "):]
        for ln in proc.stdout.splitlines()
        if ln.strip().startswith("updated ")
    ]
    out: dict[str, Any] = {"ran": True, "returncode": proc.returncode, "changed": changed}
    if proc.returncode != 0:
        out["stderr"] = (proc.stderr or "")[-500:]
    return out


# ---------------------------------------------------------------------------
# v4.x(P0-3): data.js → data/products.json 미러링 (데이터 단일화)
#   · data.js가 사이트 홈 카드의 원본이고 쿠팡 Open API 동기화가 여기를 갱신한다.
#   · data/products.json(/all/이 직접 fetch하고 build.py가 /p/·/drops/·catalog의 원본으로 쓰는 파일)에는
#     같은 값이 반영되지 않아 가격·기준일이 어긋났다.
#   · 그래서 data.js를 기록할 때 가격·priceText·리뷰·확인일·단위가격·meta·con·fit을 그대로 미러링한다.
#     링크·이미지·버튼·배지 등 나머지 필드는 절대 건드리지 않는다.
# ---------------------------------------------------------------------------
def products_json_path_for(data_path: Path) -> Path:
    """data.js 옆의 data/products.json (레포 레이아웃: <root>/data.js + <root>/data/products.json)."""
    return Path(data_path).resolve().parent / PRODUCTS_JSON_REL


def products_meta_date_token(meta: Any) -> str:
    """data.js 표기('12월 31일 기준')를 products.json 표기('12/31 기준')로 맞춘다."""
    return re.sub(
        r"(\d{1,2})월 (\d{1,2})일 기준",
        lambda m: f"{int(m.group(1))}/{int(m.group(2))} 기준",
        str(meta or ""),
    )


def products_con_text(con: Any, pas: Any) -> str:
    """products.json con 형식: '단점: ... · 패스: ...' (data.js는 con/pass 분리)."""
    con_s = str(con or "").strip()
    pass_s = str(pas or "").strip()
    out = f"단점: {con_s}" if con_s else ""
    if pass_s:
        out = f"{out} · 패스: {pass_s}" if out else f"패스: {pass_s}"
    return out


def mirror_data_to_products_json(work_data: Mapping[str, Any], products_path: Path) -> dict[str, Any]:
    """data.js 확정값을 data/products.json에 미러링한다(멱등·링크 무수정).

    미러링 필드: price · priceText · reviews · updatedAt(확인일) · unitPrice(=unit) · meta · con · fit · pros
    반환: {"path", "found", "written", "changed_codes", "field_counts"}
    """
    path = Path(products_path)
    result: dict[str, Any] = {
        "path": str(path),
        "found": path.is_file(),
        "written": False,
        "changed_codes": [],
        "field_counts": {},
    }
    if not path.is_file():
        return result
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return result
    items = obj.get("products") if isinstance(obj, dict) else None
    if not isinstance(items, list):
        return result
    by_code: dict[str, dict[str, Any]] = {}
    for q in items:
        if isinstance(q, dict) and q.get("code") is not None:
            by_code.setdefault(str(q.get("code")), q)

    field_counts: dict[str, int] = {}
    changed_codes: list[str] = []
    for dp in work_data.get("products", []) or []:
        if not isinstance(dp, Mapping):
            continue
        code = str(dp.get("code"))
        q = by_code.get(code)
        if q is None:
            continue
        touched: list[str] = []
        price = dp.get("price")
        if isinstance(price, int) and not isinstance(price, bool) and price > 0:
            if q.get("price") != price:
                q["price"] = price
                touched.append("price")
            price_text = f"{price:,}원"
            if q.get("priceText") != price_text:
                q["priceText"] = price_text
                touched.append("priceText")
        reviews = dp.get("reviews")
        if (
            isinstance(reviews, int)
            and not isinstance(reviews, bool)
            and reviews >= 0
            and q.get("reviews") != reviews
        ):
            q["reviews"] = reviews
            touched.append("reviews")
        date = str(dp.get("date") or "").strip()
        if date and q.get("updatedAt") != date:
            q["updatedAt"] = date
            touched.append("updatedAt")
        unit = str(dp.get("unit") or "").strip()
        new_unit = unit or None
        if (q.get("unitPrice") or None) != new_unit:
            q["unitPrice"] = new_unit
            touched.append("unitPrice")
        meta = products_meta_date_token(dp.get("meta"))
        if meta and q.get("meta") != meta:
            q["meta"] = meta
            touched.append("meta")
        con = products_con_text(dp.get("con"), dp.get("pass"))
        if con and q.get("con") != con:
            q["con"] = con
            touched.append("con")
        fit = str(dp.get("fit") or "").strip()
        if fit and q.get("fit") != fit:
            q["fit"] = fit
            touched.append("fit")
        pros = str(dp.get("pros") or "").strip()
        if pros and q.get("pros") != pros:
            q["pros"] = pros
            touched.append("pros")
        if touched:
            changed_codes.append(code)
            for name in touched:
                field_counts[name] = field_counts.get(name, 0) + 1

    result["changed_codes"] = sorted(changed_codes)
    result["field_counts"] = field_counts
    if changed_codes:
        write_text_atomic(path, json.dumps(obj, ensure_ascii=False, indent=2) + "\n")
        result["written"] = True
    return result


def count_data_products_mismatches(work_data: Mapping[str, Any], products_path: Path) -> dict[str, int]:
    """data.js ↔ data/products.json 미러링 필드 불일치 건수(검증용 · 파일 무수정)."""
    counts = {f: 0 for f in ("price", "reviews", "updatedAt", "unitPrice", "meta", "con", "fit", "pros")}
    path = Path(products_path)
    if not path.is_file():
        return counts
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return counts
    items = obj.get("products") if isinstance(obj, dict) else None
    if not isinstance(items, list):
        return counts
    by_code = {str(q.get("code")): q for q in items if isinstance(q, dict) and q.get("code") is not None}
    for dp in work_data.get("products", []) or []:
        if not isinstance(dp, Mapping):
            continue
        q = by_code.get(str(dp.get("code")))
        if q is None:
            continue
        price = dp.get("price")
        if isinstance(price, int) and not isinstance(price, bool) and price > 0:
            if q.get("price") != price or q.get("priceText") != f"{price:,}원":
                counts["price"] += 1
        if isinstance(dp.get("reviews"), int) and q.get("reviews") != dp.get("reviews"):
            counts["reviews"] += 1
        if str(dp.get("date") or "").strip() and q.get("updatedAt") != dp.get("date"):
            counts["updatedAt"] += 1
        if (q.get("unitPrice") or None) != (str(dp.get("unit") or "").strip() or None):
            counts["unitPrice"] += 1
        if products_meta_date_token(dp.get("meta")) and q.get("meta") != products_meta_date_token(dp.get("meta")):
            counts["meta"] += 1
        con = products_con_text(dp.get("con"), dp.get("pass"))
        if con and q.get("con") != con:
            counts["con"] += 1
        fit = str(dp.get("fit") or "").strip()
        if fit and q.get("fit") != fit:
            counts["fit"] += 1
        pros = str(dp.get("pros") or "").strip()
        if pros and q.get("pros") != pros:
            counts["pros"] += 1
    return counts


# ---------------------------------------------------------------------------
# 문구(meta) 규칙
# ---------------------------------------------------------------------------
def sanitize_delivery_wording(text: str) -> str:
    """배송 표기를 `빠른배송`으로 통일한다."""
    out = str(text or "")
    for src, dst in DELIVERY_WORD_REPLACEMENTS:
        out = out.replace(src, dst)
    return out


def format_date_ko(date_iso: str) -> str:
    d = datetime.strptime(date_iso, "%Y-%m-%d")
    return f"{d.month}월 {d.day}일 기준"


def split_meta(meta: str) -> list[str]:
    return [tok.strip() for tok in str(meta or "").split(" · ") if tok.strip()]


def join_meta(tokens: Sequence[str]) -> str:
    return " · ".join(tokens)


def set_meta_date(meta: str, today_iso: str) -> str:
    ko = format_date_ko(today_iso)
    if DATE_TOKEN_RE.search(str(meta or "")):
        return DATE_TOKEN_RE.sub(ko, str(meta), count=1)
    tokens = split_meta(meta)
    tokens.append(ko)
    return join_meta(tokens)


def set_meta_delivery(meta: str, is_fast: bool) -> str:
    """meta의 배송 토큰을 API 응답(isRocket)에 맞춘다. 배송 표기는 항상 `빠른배송`."""
    tokens = [sanitize_delivery_wording(t) for t in split_meta(meta)]
    tokens = [t for t in tokens if t != "빠른배송"]
    if is_fast:
        date_idx = next((i for i, t in enumerate(tokens) if t.endswith("기준")), len(tokens))
        insert_at = date_idx
        if date_idx > 0 and "가격 변동 가능" in tokens[date_idx - 1]:
            insert_at = date_idx - 1
        tokens.insert(insert_at, "빠른배송")
    return join_meta(tokens)


def set_meta_reviews(meta: str, reviews: int) -> str:
    """meta에 '리뷰 N개' 토큰이 이미 있을 때만 숫자를 바꾼다(없으면 새로 만들지 않음)."""
    tokens = split_meta(meta)
    found = False
    out: list[str] = []
    for tok in tokens:
        if REVIEW_TOKEN_RE.match(tok):
            out.append(f"리뷰 {int(reviews):,}개")
            found = True
        else:
            out.append(tok)
    if not found:
        return str(meta or "")
    return join_meta(out)


def set_meta_soldout(meta: str, soldout: int) -> str:
    tokens = [t for t in split_meta(meta) if t != "일시품절"]
    if soldout:
        tokens.insert(0, "일시품절")
    return join_meta(tokens)


# ---------------------------------------------------------------------------
# 가격 변경 시 단위가격(unit)·meta·con·fit 문구 자동 동기화 (2026-12-30)
#   · 원인: API로 price만 바꾸고 unit·meta의 단위가격, con의 가격 문구를 그대로 둬서
#     "price 64,900원인데 1개당 77,670원" 같은 구 가격 잔존(#211·#212 등)이 생겼다.
#   · 규칙: '...당 [약] N원' 토큰의 금액 N을 새 가격 비율(new_price/old_price)로 환산해
#     반올림(0.5는 올림)한다. 1개당/1세트당처럼 N이 곧 총가격이던 값은 새 price가 된다.
#     · '100ml당·10매당'처럼 라벨 앞 숫자가 있으면 기존 금액에서 총수량을 역산해 깔끔한 수
#       (예: 1,798.7g → 1,800g)로 보정한 뒤 새 가격÷총수량으로 다시 계산한다(오차 누적 방지).
#   · '약' 관례 유지: 기존에 '약'이 있었으면 유지, 없었는데 환산 결과가 정수가 아니면 '약'을 붙인다.
#   · 구 가격 문자열(f"{old_price:,}원")은 숫자 경계를 지켜 새 가격 문자열로 치환한다.
#   · 자동 치환하기 모호한 가격 언급('11만 원대' 등)은 stale_price_warnings 로 남긴다.
# ---------------------------------------------------------------------------
_PER_UNIT_AMOUNT_RE = re.compile(
    r"(?P<label>[^\s·]+?당)(?P<gap>\s*)(?P<approx>약\s*)?(?P<amount>[\d,]+)\s*원"
)
_LABEL_QTY_RE = re.compile(r"^\(?(\d[\d,.]*)\s*[가-힣A-Za-z]+")
_APPROX_WON_RE = re.compile(r"(\d+(?:\.\d+)?)\s*만\s*원\s*(대|아래|미만|이하|이상|내외|넘게)")
_ANY_WON_RE = re.compile(r"(?<![\d,])([\d,]+)\s*원")
PRICE_TEXT_FIELDS = ("unit", "unitPrice", "unitRaw", "meta", "con", "fit", "pros")
PRICE_TEXT_LIST_FIELDS = ("bc",)  # 배열 필드 — 모든 문자열 요소를 같은 규칙으로 동기화


def _round_half_up(value: Decimal) -> int:
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _label_qty(label: str) -> Optional[Decimal]:
    """단위 라벨 앞 숫자(예: '100ml당'→100, '1개당'→1, '10매당'→10). 없으면 None."""
    m = _LABEL_QTY_RE.match(str(label or ""))
    if not m:
        return None
    try:
        qty = Decimal(m.group(1).replace(",", ""))
    except Exception:
        return None
    return qty if qty > 0 else None


def _snap_total(value: Decimal) -> Decimal:
    """반올림된 단위가격에서 역산한 총수량을 가까운 '깔끔한 수'로 보정(오차 0.6% 이내일 때만).

    예) '1개당 약 3,133원'·9,400원 → 총수량 3.0003 → 3개 → 새 가격 14,400원이면 4,800원(정확값)
        '100g당 약 611원'·10,990원 → 1,798.7g → 1,800g → 새 가격 20,810원이면 1,156원(정확값)
    """
    if value <= 0:
        return value
    for digits in (2, 3):
        step = Decimal(10) ** (value.adjusted() - digits + 1)
        cand = (value / step).quantize(Decimal("1"), rounding=ROUND_HALF_UP) * step
        if cand > 0 and abs(value - cand) / value <= Decimal("0.006"):
            return cand
    nearest = value.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    if nearest > 0 and abs(value - nearest) / value <= Decimal("0.005"):
        return nearest
    return value


def scale_unit_amount(
    old_amount: int,
    old_price: int,
    new_price: int,
    *,
    qty: Optional[Decimal] = None,
) -> Optional[int]:
    """단위가격 금액을 새 가격 비율로 환산(0.5 올림). 수치가 비합리적이면 None(변경 안 함).

    qty(단위 라벨 앞 숫자, 100ml당→100·1개당→1)가 있으면 기존 금액에서 총수량을 역산해
    깔끔한 수로 보정한 뒤 새 가격 기준으로 다시 계산한다(반올림 오차 누적 방지).
    """
    if old_price <= 0 or new_price <= 0 or old_amount <= 0:
        return None
    if old_amount > old_price * 1000:  # 단위가격이 총가격의 1,000배를 넘는 비정상 수치 → 건드리지 않음
        return None
    if qty is not None and qty > 0:
        total = _snap_total(Decimal(old_price) * qty / Decimal(old_amount))
        if total > 0:
            return _round_half_up(Decimal(new_price) * qty / total)
    return _round_half_up(Decimal(old_amount) * Decimal(new_price) / Decimal(old_price))


def rescale_per_unit_amounts(text: Any, old_price: int, new_price: int) -> str:
    """텍스트 안의 '...당 [약] N원' 단위금액을 새 가격 비율로 환산한다."""
    src = str(text or "")
    if not src:
        return src

    def repl(m: re.Match[str]) -> str:
        amount = int(m.group("amount").replace(",", ""))
        label = m.group("label")
        # '개당 446원'처럼 앞 숫자가 생략된 라벨은 1개당으로 본다(총수량 역산 보정 → 9,900÷20=495원).
        qty = _label_qty(label)
        if qty is None:
            qty = Decimal(1)
        scaled = scale_unit_amount(amount, old_price, new_price, qty=qty)
        if scaled is None or scaled <= 0:
            return m.group(0)
        exact = (Decimal(amount) * Decimal(new_price)) % Decimal(old_price) == 0
        approx = m.group("approx") or ""
        if not approx and not exact:
            approx = "약 "
        return f"{label}{m.group('gap')}{approx}{scaled:,}원"

    return _PER_UNIT_AMOUNT_RE.sub(repl, src)


def replace_exact_price_string(text: Any, old_price: int, new_price: int) -> str:
    """정확히 f"{old_price:,}원" 으로 포맷된 구 가격만 숫자 경계를 지켜 새 가격으로 치환."""
    src = str(text or "")
    if not src or old_price <= 0 or new_price <= 0 or old_price == new_price:
        return src
    old_tok = f"{old_price:,}원"
    new_tok = f"{new_price:,}원"
    pat = re.compile(r"(?<![\d,])" + re.escape(old_tok) + r"(?!\d)")
    return pat.sub(new_tok, src)


def detect_stale_price_mentions(text: Any, field: str, old_price: int, new_price: int) -> list[str]:
    """동기화 후에도 남아 있는 구 가격·현재가와 어긋나는 가격 언급을 경고 문자열로 수집."""
    src = str(text or "")
    warns: list[str] = []
    if not src:
        return warns
    # 1) '...당 ...원' 단위가격 토큰은 환산 완료로 보고 제외한 뒤, 남은 금액 문구를 점검
    masked = _PER_UNIT_AMOUNT_RE.sub(" ", src)
    for m in _ANY_WON_RE.finditer(masked):
        amt = int(m.group(1).replace(",", ""))
        if amt == new_price:
            continue
        if amt == old_price:
            warns.append(f"{field}: 구 가격 '{m.group(0)}' 문구가 남아 있음")
        else:
            warns.append(f"{field}: '{m.group(0)}' 금액 문구가 현재가 {new_price:,}원과 다름 — 확인 필요")
    # 2) '11만 원대' · '1만원 아래' 같은 근사 가격 표현이 현재가와 맞는지 확인
    for m in _APPROX_WON_RE.finditer(src):
        level = float(m.group(1))
        bound = level * 10000
        op = m.group(2)
        if op == "대":
            bad = int(new_price // 10000) != int(level)
        elif op in ("아래", "미만"):
            bad = new_price >= bound
        elif op == "이하":
            bad = new_price > bound
        elif op == "이상":
            bad = new_price < bound
        else:
            bad = abs(new_price - bound) / bound > 0.25
        if bad:
            warns.append(f"{field}: '{m.group(0)}' 표현이 현재가 {new_price:,}원과 어긋남")
    return warns


def _sync_one_price_text(text: str, old_price: int, new_price: int) -> str:
    """텍스트 1개: '...당 [약] N원' 단위금액 환산 → 정확한 구 총가격 문자열 치환."""
    out = rescale_per_unit_amounts(text, old_price, new_price)
    out = replace_exact_price_string(out, old_price, new_price)
    return out


def sync_price_texts(product: dict[str, Any], old_price: int, new_price: int) -> list[str]:
    """가격이 바뀐 상품의 unit·unitPrice·unitRaw·meta·con·fit·pros·bc 문구를 새 가격 기준으로 동기화한다.

    · 문자열 필드(PRICE_TEXT_FIELDS)와 배열 필드 bc(PRICE_TEXT_LIST_FIELDS)의 모든 문자열 요소에
      같은 규칙(단위금액 비율 환산 + 구 총가격 문자열 치환)을 적용한다.
    · 2027-01-01 패치: 이전에는 pros·bc를 건너뛰어 가격이 바뀌어도 "개당 446원" 같은
      구 단가·구 가격이 장점(pros)과 구매 체크포인트(bc)에 그대로 남았다(#101 등 14건+).
    반환값: 자동 치환하지 못한 가격 언급 경고 목록(stale_price_warnings).
    """
    warnings: list[str] = []
    if (
        isinstance(old_price, bool)
        or isinstance(new_price, bool)
        or not isinstance(old_price, int)
        or not isinstance(new_price, int)
        or old_price <= 0
        or new_price <= 0
        or old_price == new_price
    ):
        return warnings

    for field in PRICE_TEXT_FIELDS:
        val = product.get(field)
        if not isinstance(val, str) or not val.strip():
            continue
        new_val = _sync_one_price_text(val, old_price, new_price)
        if new_val != val:
            product[field] = new_val

    for field in PRICE_TEXT_LIST_FIELDS:
        val = product.get(field)
        if not isinstance(val, list):
            continue
        new_list = list(val)
        changed = False
        for i, item in enumerate(val):
            if not isinstance(item, str) or not item.strip():
                continue
            new_item = _sync_one_price_text(item, old_price, new_price)
            if new_item != item:
                new_list[i] = new_item
                changed = True
        if changed:
            product[field] = new_list

    for field in PRICE_TEXT_FIELDS:
        val = product.get(field)
        if isinstance(val, str) and val.strip():
            warnings.extend(detect_stale_price_mentions(val, field, old_price, new_price))
    for field in PRICE_TEXT_LIST_FIELDS:
        val = product.get(field)
        if isinstance(val, list):
            for i, item in enumerate(val):
                if isinstance(item, str) and item.strip():
                    warnings.extend(detect_stale_price_mentions(item, f"{field}[{i}]", old_price, new_price))
    return warnings


# ---------------------------------------------------------------------------
# 응답 값 파싱
# ---------------------------------------------------------------------------
def parse_int(value: Any) -> Optional[int]:
    """bool을 제외한 정수만 인정한다(가격·리뷰 검증용)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        text = value.strip().replace(",", "")
        if re.fullmatch(r"-?\d+", text):
            return int(text)
    return None


def parse_positive_int(value: Any) -> Optional[int]:
    n = parse_int(value)
    if n is None or n <= 0:
        return None
    return n


def extract_is_rocket(candidate: Mapping[str, Any]) -> Optional[bool]:
    """응답에 isRocket이 있으면 bool로. 없거나 형식이 이상하면 None(보존)."""
    if "isRocket" not in candidate:
        return None
    v = candidate.get("isRocket")
    if isinstance(v, bool):
        return v
    if isinstance(v, int) and v in (0, 1):
        return bool(v)
    if isinstance(v, str) and v.strip().lower() in ("true", "false"):
        return v.strip().lower() == "true"
    return None


REVIEW_COUNT_KEYS = ("productReviewCount", "reviewCount", "reviewCountTotal")


def extract_reviews(candidate: Mapping[str, Any]) -> Optional[int]:
    """응답에 리뷰 수 필드가 있을 때만 채택. (공식 Search 응답에는 보통 없음 → None=보존)"""
    for key in REVIEW_COUNT_KEYS:
        if key in candidate:
            n = parse_int(candidate.get(key))
            if n is not None and n >= 0:
                return n
    return None


SOLD_STATUS_KEYS = ("stockStatus", "soldOutStatus", "stockState")
SOLD_FLAG_KEYS = ("isSoldOut", "soldOut", "isSoldout", "outOfStock")
SOLD_STATUS_TEXT = {"OUT_OF_STOCK", "SOLDOUT", "SOLD_OUT", "OUTOFSTOCK", "SOLD OUT", "UNAVAILABLE"}
INSTOCK_STATUS_TEXT = {"IN_STOCK", "INSTOCK", "AVAILABLE", "SALE", "ON_SALE", "NORMAL"}


def extract_soldout(candidate: Mapping[str, Any]) -> Optional[int]:
    """응답에 명시적 품절 표시가 있을 때만 채택(1/0). 없으면 None(보존).

    NOTE: products/search 응답에는 재고·품절 필드가 없는 것이 확인됐다(@juns2 실호출).
    따라서 이 함수는 대부분 None을 돌려주고, 품절은 '추정하지 않는다'.
    """
    for key in SOLD_FLAG_KEYS:
        if key in candidate and isinstance(candidate[key], bool):
            return 1 if candidate[key] else 0
    for key in SOLD_STATUS_KEYS:
        v = candidate.get(key)
        if isinstance(v, str) and v.strip():
            s = v.strip().upper()
            if s in SOLD_STATUS_TEXT:
                return 1
            if s in INSTOCK_STATUS_TEXT:
                return 0
    return None


# ---------------------------------------------------------------------------
# 이름 매칭 (보수적: 확실할 때만 채택)
# ---------------------------------------------------------------------------
def normalize_name(text: Any) -> str:
    s = unicodedata.normalize("NFKC", str(text or "")).lower()
    s = s.replace("×", "x")
    s = re.sub(r"[^0-9a-z가-힣]+", "", s)
    return s


def _bigrams(s: str) -> set[str]:
    if len(s) < 2:
        return {s} if s else set()
    return {s[i:i + 2] for i in range(len(s) - 1)}


def name_similarity(a: Any, b: Any) -> float:
    """문자열 전체(기호 제거) 기준 유사도 — 하위호환·참고용 지표."""
    na, nb = normalize_name(a), normalize_name(b)
    if not na or not nb:
        return 0.0
    seq = difflib.SequenceMatcher(None, na, nb).ratio()
    ba, bb = _bigrams(na), _bigrams(nb)
    union = ba | bb
    jac = (len(ba & bb) / len(union)) if union else 0.0
    return max(seq, jac)


# ---------------------------------------------------------------------------
# 이름 매칭 v2 — 옵션 절(색상·수량·용량) 걷어 내고 '핵심 토큰' 양방향 커버리지로 판정
#   · 쿠팡 상품명은 옵션(색상/수량/용량)이 빠진 경우가 많아 전체 문자열 유사도(0.85)로는
#     멀쩡한 상품도 자주 떨어졌다(2026-12-30 Run 52698033366: 60/100 미달).
#   · 그래서 상품의 '핵심 절'(첫 쉼표 앞) 토큰이 후보에 얼마나 덮이는지(fa),
#     후보의 '핵심 절' 토큰이 우리 상품명 전체(옵션 포함)에 얼마나 덮이는지(fb)의
#     조화평균(F1)으로 점수를 낸다.
#   · 오매칭 방지: 브랜드 불일치·모델코드 충돌·수량/용량/중량/규격/단·존·수 충돌은
#     점수와 무관하게 후보에서 제외한다(spec_conflict).
# ---------------------------------------------------------------------------
_ATTR_DIM_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(mm|cm|m)?\s*[x×*]\s*(\d+(?:\.\d+)?)\s*(mm|cm|m)?"
    r"(?:\s*[x×*]\s*(\d+(?:\.\d+)?)\s*(mm|cm|m)?)?"
)
# 2026-12-31 P0: 길이 단위 'm' 누락으로 7m→5m(#509)를 놓치던 버그 수정
_ATTR_LEN_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(mm|cm|m)(?![0-9a-z])")
_ATTR_VOL_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(ml|l)(?![0-9a-z])")
_ATTR_WT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(kg|mg|g)(?![0-9a-z])")
_ATTR_CNT_RE = re.compile(r"(\d+)\s*(개입|개|입|세트|팩|박스|묶음|매입|매|정|캔|봉|롤|장|p)(?![0-9a-z])")
_ATTR_TIER_RE = re.compile(r"(\d+)\s*(단|존|수|겹)")
_ATTR_MM = {"mm": 1, "cm": 10, "m": 1000}
_MODEL_CODE_RE = re.compile(r"^(?=.*[A-Za-z])(?=.*\d)[A-Za-z0-9][A-Za-z0-9\-_/+.]{2,}$")
_MODEL_UNIT_RE = re.compile(
    r"^\d+(?:\.\d+)?(?:mah|w|v|a|cm|mm|m|kg|mg|g|ml|l|gb|tb|p|hz|인치|호|개|입|세트)$", re.IGNORECASE
)
_MODEL_SHAPE_RE = re.compile(r"^[a-z]자$")  # 변기커버 O자/D자 같은 모양 구분 토큰


def _ws_tokens(text: Any) -> list[str]:
    """영문·숫자·한글 덩어리 토큰(소문자). '1.2L×2개' → ['1.2l','2개']."""
    s = unicodedata.normalize("NFKC", str(text or "")).lower().replace("×", "x")
    return re.findall(r"[0-9a-z가-힣]+", s)


def core_name(text: Any) -> str:
    """상품명의 핵심 절(첫 쉼표 앞) — 괄호 부가설명·홍보 수식어 제거."""
    return cc.core_clause(text)


def extract_model_codes(text: Any) -> set[str]:
    """모델명(영문+숫자 코드, 예: BC-370 · HX4039/23 · c143 · O자)을 뽑는다. 단위 토큰은 제외(원문 대소문자 보존)."""
    codes: set[str] = set()
    for raw in unicodedata.normalize("NFKC", str(text or "")).split():
        tok = raw.strip("()[]{},/.")
        if not tok:
            continue
        low = tok.lower()
        if _MODEL_CODE_RE.match(tok) and not _MODEL_UNIT_RE.match(low):
            codes.add(tok)
        elif _MODEL_SHAPE_RE.match(low):
            codes.add(tok)
    return codes


def extract_spec_attributes(text: Any) -> dict[str, set]:
    """수량·용량·중량·규격·단/존/수 같은 '스펙 토큰'을 정규화해 집합으로 뽑는다."""
    s = unicodedata.normalize("NFKC", str(text or "")).lower().replace("×", "x")
    dims: set[tuple] = set()
    for m in _ATTR_DIM_RE.finditer(s):
        ua = m.group(2) or m.group(4) or "cm"
        ub = m.group(4) or ua
        if ua not in _ATTR_MM or ub not in _ATTR_MM:
            continue
        tup = [round(float(m.group(1)) * _ATTR_MM[ua]), round(float(m.group(3)) * _ATTR_MM[ub])]
        if m.group(5):
            uc = m.group(6) or ub
            if uc in _ATTR_MM:
                tup.append(round(float(m.group(5)) * _ATTR_MM[uc]))
        dims.add(tuple(tup))
    rest = _ATTR_DIM_RE.sub(" ", s)
    lens = {round(float(m.group(1)) * _ATTR_MM[m.group(2)]) for m in _ATTR_LEN_RE.finditer(rest)}
    vol: set = set()
    for m in _ATTR_VOL_RE.finditer(rest):
        v = float(m.group(1))
        vol.add(round(v * 1000) if m.group(2) == "l" else round(v, 1))
    wt: set = set()
    for m in _ATTR_WT_RE.finditer(rest):
        v = float(m.group(1))
        unit = m.group(2)
        wt.add(round(v * 1000) if unit == "kg" else (round(v / 1000, 3) if unit == "mg" else round(v, 1)))
    cnt = {int(m.group(1)) for m in _ATTR_CNT_RE.finditer(rest)}
    tier = {int(m.group(1)) for m in _ATTR_TIER_RE.finditer(rest)}
    return {"dims": dims, "len": lens, "vol": vol, "wt": wt, "cnt": cnt, "tier": tier}


SPEC_ATTR_LABELS = {
    "dims": "규격",
    "len": "길이",
    "vol": "용량",
    "wt": "중량",
    "cnt": "개수",
    "tier": "단/존/수",
}


def spec_conflicts(a: Any, b: Any) -> list[str]:
    """두 이름의 스펙 토큰이 서로 충돌하는 항목 목록.

    예: 25개 vs 6개 → ['cnt'], 200ml vs 500ml → ['vol'], 90 x 150 cm vs 120 x 150 cm → ['dims'],
        7m vs 5m → ['len'].
    개수(cnt)는 2026-12-31 P0 패치로 두 규칙을 모두 적용한다:
      1) 양쪽에 개수 토큰이 있으면 집합이 완전히 같아야 한다 —
         '10개입, 5개'({10,5}) vs '10개입, 3개'({10,3})처럼 일부만 겹쳐도 다른 규격이면 충돌.
      2) 사이트 상품명에 >1 인 다팩/세트 수량 토큰이 있는데 후보 API 상품명에 그 수량 토큰이
         없으면(단품/최저 옵션 가격일 가능성) 개수 누락으로 보고 충돌 처리한다.
         (예: '… 2개' vs '…' → 단품 가격으로 다팩 가격을 덮어쓰는 것을 차단)
    개수가 아닌 나머지 항목(용량·중량·규격 등)은 양쪽에 다 있을 때만 비교한다.
    """
    A = extract_spec_attributes(a)
    B = extract_spec_attributes(b)
    conflicts: list[str] = []
    for key in ("dims", "len", "vol", "wt", "tier"):
        if A[key] and B[key] and A[key].isdisjoint(B[key]):
            conflicts.append(key)
    cnt_a, cnt_b = set(A["cnt"]), set(B["cnt"])
    if cnt_a and cnt_b:
        if cnt_a != cnt_b:
            conflicts.append("cnt")
    elif cnt_a and any(c > 1 for c in cnt_a):
        conflicts.append("cnt")
    codes_a = {c.lower() for c in extract_model_codes(a)}
    codes_b = {c.lower() for c in extract_model_codes(b)}
    if codes_a and codes_b and codes_a.isdisjoint(codes_b):
        conflicts.append("model")
    return conflicts


def name_match_score(a: Any, b: Any) -> float:
    """매칭 점수(0~1) — 핵심 절 토큰의 양방향 커버리지 F1.

    fa: 우리 상품의 핵심 절 토큰이 후보 상품명 전체에 덮이는 비율(글자수 가중)
    fb: 후보의 핵심 절 토큰이 우리 상품명 전체(옵션 포함)에 덮이는 비율
    → 후보에 옵션(색상·수량)이 붙어 있어도, 우리 옵션이 후보명에 없어도 점수가 깨지지 않는다.
    짧은 토큰(1글자·숫자)은 부분문자열이 아니라 토큰 일치로만 인정한다.
    """
    ta = _ws_tokens(core_name(a))
    tb = _ws_tokens(core_name(b))
    if not ta or not tb:
        return 0.0
    full_a = _ws_tokens(a)
    full_b = _ws_tokens(b)
    join_a, join_b = "".join(full_a), "".join(full_b)
    set_a, set_b = set(full_a), set(full_b)

    def covered(tok: str, other_set: set[str], other_joined: str) -> bool:
        if len(tok) <= 1 or tok.isdigit():
            return tok in other_set
        if tok in other_joined or tok in other_set:
            return True
        # 철자 한 글자 차이의 동의어(타월↔타올 등)는 어근이 같으면 통과
        if len(tok) >= 3:
            for o in other_set:
                if len(o) >= 3 and abs(len(o) - len(tok)) <= 1:
                    if difflib.SequenceMatcher(None, tok, o).ratio() >= 0.72:
                        return True
        return False

    def coverage(tokens: list[str], other_set: set[str], other_joined: str) -> float:
        total = sum(len(t) for t in tokens) or 1
        got = sum(len(t) for t in tokens if covered(t, other_set, other_joined))
        return got / total

    fa = coverage(ta, set_b, join_b)
    fb = coverage(tb, set_a, join_a)
    if fa + fb == 0:
        return 0.0
    return round(2 * fa * fb / (fa + fb), 4)


@dataclass
class MatchResult:
    candidate: Optional[dict[str, Any]]
    method: str  # "product_id" | "name_fuzzy" | "none"
    reason: Optional[str] = None
    alternatives: Optional[list] = None  # 실패 시 상위 후보 [{'productId','productName','score'}] — 리포트용
    # 핀 productId 후보가 스펙 충돌로 차단될 때의 진단 메타데이터(리포트·로그 전용) — 매칭·가격 계산에 관여하지 않는다
    conflict_detail: Optional[dict[str, Any]] = None


def _conflict_detail(
    product: Mapping[str, Any], candidate: Mapping[str, Any], conflicts: Sequence[str]
) -> dict[str, Any]:
    """스펙 충돌 차단 후보의 진단 정보 — productId·상품명·후보가·사이트가 대비 비율·충돌 항목.

    2027-01-02: 핀 분기에서 spec_conflict가 나면 후보 가격·이름을 버리고 반환해
    "가드가 맞게 막았는지(단품가 덮어쓰기)" vs "이름만 수량 누락인 같은 가격"인지 구분할 수 없었다.
    이 함수는 그 진단 정보만 만든다 — 반환값(MatchResult)의 candidate/method/reason은 그대로다.
    """
    api_price = parse_positive_int(candidate.get("productPrice"))
    current_price = parse_positive_int(product.get("price"))
    ratio = round(api_price / current_price, 3) if (api_price is not None and current_price) else None
    return {
        "productId": str(candidate.get("productId") or ""),
        "productName": str(candidate.get("productName") or ""),
        "productPrice": api_price,
        "ratio": ratio,
        "conflicts": list(conflicts),
    }


def _top_alternatives(scored: Sequence[tuple], limit: int = 3) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in scored[:limit]:
        out.append(
            {
                "productId": str(row[2]),
                "productName": str(row[1].get("productName") or "")[:120],
                "score": round(float(row[0]), 3),
            }
        )
    return out


def match_product(
    product: Mapping[str, Any],
    candidates: Sequence[Mapping[str, Any]],
    *,
    pinned_product_id: Optional[str] = None,
    threshold: float = DEFAULT_MATCH_THRESHOLD,
    min_margin: float = DEFAULT_MIN_MARGIN,
) -> MatchResult:
    """검색 후보 중 이 상품이 확실히 맞는 하나만 고른다. 확실하지 않으면 candidate=None."""
    normalized: list[tuple[dict[str, Any], str, Optional[int]]] = []
    seen_pids: set[str] = set()
    for c in candidates:
        if not isinstance(c, Mapping):
            continue
        pid = str(c.get("productId") or "").strip()
        if not pid:
            continue
        # 같은 productId가 검색 결과에 중복으로 여러 번 들어오는 경우가 있어(2026-12-30 실측)
        # 1건만 남긴다 — 중복을 모호(ambiguous)로 오판하지 않도록.
        if pid in seen_pids:
            continue
        seen_pids.add(pid)
        normalized.append((dict(c), pid, parse_positive_int(c.get("productPrice"))))

    name = product.get("name", "")

    # 1) 이미 확인해 둔 productId가 있으면 그것만 믿는다.
    #    (단, 수량·용량 같은 스펙이 기존 상품과 정면 충돌하면 과거 오매칭으로 보고 차단)
    if pinned_product_id:
        want = str(pinned_product_id).strip()
        for cand, pid, price in normalized:
            if pid == want:
                conflicts = spec_conflicts(name, cand.get("productName") or "")
                if conflicts:
                    return MatchResult(
                        None,
                        "none",
                        "spec_conflict",
                        conflict_detail=_conflict_detail(product, cand, conflicts),
                    )
                if price is None:
                    return MatchResult(cand, "product_id", "invalid_price")
                return MatchResult(cand, "product_id", None)
        return MatchResult(None, "none", "pinned_product_id_not_found")

    # 2) 첫 매칭은 브랜드 + 스펙 충돌 차단 + 핵심 토큰 커버리지 점수 + 2등과의 차이(마진)까지 확인한다.
    brand = normalize_name(product.get("brand"))
    scored: list[tuple[float, dict[str, Any], str, Optional[int]]] = []
    conflict_rows: list[tuple[float, dict[str, Any], str, Optional[int]]] = []
    brand_miss_rows: list[tuple[float, dict[str, Any], str, Optional[int]]] = []
    for cand, pid, price in normalized:
        cname = str(cand.get("productName") or "")
        if brand and brand not in normalize_name(cname):
            brand_miss_rows.append((0.0, cand, pid, price))
            continue
        if spec_conflicts(name, cname):
            conflict_rows.append((0.0, cand, pid, price))
            continue
        scored.append((name_match_score(name, cname), cand, pid, price))
    scored.sort(key=lambda row: row[0], reverse=True)

    if not scored:
        if conflict_rows:
            return MatchResult(None, "none", "spec_conflict", _top_alternatives(conflict_rows))
        if brand_miss_rows:
            return MatchResult(None, "none", "no_confident_match", _top_alternatives(brand_miss_rows))
        return MatchResult(None, "none", "no_confident_match")
    if scored[0][0] < threshold:
        return MatchResult(
            None,
            "none",
            "spec_conflict" if conflict_rows else "no_confident_match",
            _top_alternatives(scored),
        )
    if len(scored) > 1 and scored[1][0] >= threshold and (scored[0][0] - scored[1][0]) < min_margin:
        return MatchResult(None, "none", "ambiguous_match", _top_alternatives(scored))
    _best_sim, best_cand, _pid, best_price = scored[0]
    if best_price is None:
        return MatchResult(best_cand, "name_fuzzy", "invalid_price")
    return MatchResult(best_cand, "name_fuzzy", None)


# 쿠팡 상품 검색 API 제한: keyword 최대 50자 (초과 시 400 "keyword maximum length is 50")
MAX_SEARCH_KEYWORD_LEN = cc.MAX_KEYWORD_LENGTH


def normalize_search_keyword(name: str, brand: str = "", max_len: int = MAX_SEARCH_KEYWORD_LEN) -> str:
    """검색어 정규화(쿠팡 API 50자 제한) — coupang_client 구현에 위임.

    쉼표/괄호 부가설명·수량/단위 꼬리를 정리하고, 그래도 길면 단어 경계로 절단해
    브랜드·핵심 상품명·모델명을 보존하면서 len(keyword) <= max_len을 보장한다.
    """
    return cc.normalize_search_keyword(name, brand=brand, max_len=max_len)


def build_search_keyword(
    product: Mapping[str, Any],
    override: Optional[str] = None,
    max_len: int = MAX_SEARCH_KEYWORD_LEN,
) -> str:
    """쿠팡 검색 API로 보낼 '핵심' 검색어 — 브랜드 + 핵심 상품명(옵션 절 제거) + 모델명, 50자 이하.

    우선순위: 매핑에 지정된 keyword(override) > 상품명의 핵심 절.
    옵션 절(색상·수량·용량)까지 붙은 긴 이름을 그대로 검색하면 결과가 흩어지므로,
    첫 절(핵심 상품명)만 남긴다. 반환값은 항상 1~50자(빈 이름이면 빈 문자열).
    """
    brand = str(product.get("brand") or "")
    if override and str(override).strip():
        return normalize_search_keyword(str(override).strip(), brand=brand, max_len=max_len)
    name = str(product.get("name") or "")
    kw = cc.build_core_search_keyword(name, brand=brand, max_len=max_len)
    return normalize_search_keyword(kw, brand=brand, max_len=max_len) if kw else ""


def build_alt_search_keyword(
    product: Mapping[str, Any],
    primary: str = "",
    max_len: int = MAX_SEARCH_KEYWORD_LEN,
) -> str:
    """보조 검색어 — 핵심 쿼리로 일치 상품을 못 찾았을 때 한 번 더 찾아보는 더 짧은 쿼리.

    모델명(영문+숫자 코드)이 있으면 '브랜드 + 모델코드', 없으면 '브랜드 + 핵심 낱말 앞 3개'.
    핵심 쿼리와 같아지면 빈 문자열을 돌려 불필요한 중복 호출을 막는다.
    """
    brand = str(product.get("brand") or "").strip()
    name = str(product.get("name") or "")
    if not name.strip():
        return ""
    clause = core_name(name)
    tokens = [t for t in clause.split() if t.strip(".,").lower() != brand.lower()]
    if not tokens:
        tokens = clause.split()
    codes = sorted(extract_model_codes(name))
    if codes:
        alt = cc._collapse_ws(f"{brand} {' '.join(c for c in codes[:2])}")
    else:
        alt = cc._collapse_ws(f"{brand} {' '.join(tokens[:3])}")
    alt = normalize_search_keyword(alt.strip(), brand=brand, max_len=max_len)
    if not alt or alt == primary:
        # 핵심 검색어가 너무 짧아 보조 쿼리가 같아지면, 옵션까지 붙은 전체 상품명으로 한 번 더 시도
        full = normalize_search_keyword(name, brand=brand, max_len=max_len)
        alt = full if full and full != primary else ""
    if alt == primary:
        return ""
    return alt


def build_keyword(product: Mapping[str, Any], override: Optional[str] = None) -> str:
    """검색어(하위호환 별칭): build_search_keyword와 동일 — 50자 제한 자동 적용."""
    return build_search_keyword(product, override)


# ---------------------------------------------------------------------------
# 관측값(observation) — 2회 연속 일치 검증의 단위
# ---------------------------------------------------------------------------
def make_observation(candidate: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """후보 1건을 관측 스냅샷으로 변환. 가격이 없거나 0 이하면 None(관측 불가)."""
    price = parse_positive_int(candidate.get("productPrice"))
    if price is None:
        return None
    return {
        "price": price,
        "rocket": extract_is_rocket(candidate),
        "soldout": extract_soldout(candidate),
        "reviews": extract_reviews(candidate),
        "productId": str(candidate.get("productId") or "").strip(),
        "productName": str(candidate.get("productName") or ""),
    }


def observations_equal(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    """두 관측이 '같은 값'인지: 가격·빠른배송·품절·리뷰·productId가 모두 일치."""
    if str(a.get("productId") or "") != str(b.get("productId") or ""):
        return False
    for key in ("price", "rocket", "soldout", "reviews"):
        if a.get(key) != b.get(key):
            return False
    return True


def observation_to_candidate(obs: Mapping[str, Any]) -> dict[str, Any]:
    """관측 스냅샷을 apply_candidate가 쓸 수 있는 후보 dict로 되돌린다."""
    cand: dict[str, Any] = {
        "productId": obs.get("productId") or "",
        "productName": obs.get("productName") or "",
        "productPrice": obs.get("price"),
    }
    if obs.get("rocket") is not None:
        cand["isRocket"] = bool(obs["rocket"])
    if obs.get("soldout") is not None:
        cand["isSoldOut"] = bool(obs["soldout"])
    if obs.get("reviews") is not None:
        cand["productReviewCount"] = obs["reviews"]
    return cand


def is_price_jump(old_price: Any, new_price: int, max_change_ratio: float) -> bool:
    """기존 data.js 가격 대비 max_change_ratio 배 이상 오르거나 내리면 True(보류)."""
    if not isinstance(old_price, int) or isinstance(old_price, bool) or old_price <= 0:
        return False
    if not max_change_ratio or max_change_ratio <= 1 or new_price <= 0:
        return False
    return (new_price / old_price) >= max_change_ratio or (old_price / new_price) >= max_change_ratio


def is_same_price_state(product: Mapping[str, Any], obs: Mapping[str, Any]) -> bool:
    """관측값이 지금 data.js의 가격·빠른배송·품절·리뷰와 '하나도 다르지 않은' 상태인지.

    apply_candidate가 실제로 바꾸는 값만 비교한다. 응답에 없는 필드(None)는
    apply_candidate와 마찬가지로 '변경 없음'으로 본다. 가격이 다르면(인하·인상) 즉시 False,
    가격이 같아도 빠른배송·품절·리뷰가 다르면 False → 기존 2회 연속 일치 규칙으로 간다.
    """
    cur_price = product.get("price")
    if isinstance(cur_price, bool) or not isinstance(cur_price, int) or cur_price <= 0:
        return False
    if parse_positive_int(obs.get("price")) != cur_price:
        return False
    obs_rocket = obs.get("rocket")
    if obs_rocket is not None and (1 if obs_rocket else 0) != product.get("rocket"):
        return False
    obs_soldout = obs.get("soldout")
    if obs_soldout is not None and int(obs_soldout) != product.get("soldout"):
        return False
    obs_reviews = obs.get("reviews")
    if obs_reviews is not None and int(obs_reviews) != product.get("reviews"):
        return False
    return True


# ---------------------------------------------------------------------------
# 대상 선택 / 상태 파일 (product map · pending · proposals)
# ---------------------------------------------------------------------------
def parse_codes(raw: Optional[str]) -> Optional[list[str]]:
    if raw is None:
        return None
    codes: list[str] = []
    for part in str(raw).split(","):
        c = part.strip()
        if not c:
            continue
        if c.isdigit():
            c = c.zfill(3)
        if c not in codes:
            codes.append(c)
    return codes or None


def select_targets(
    products: Sequence[Mapping[str, Any]],
    limit: Optional[int] = None,
    codes: Optional[Sequence[str]] = None,
    last_attempted: Optional[Mapping[str, str]] = None,
) -> list[dict[str, Any]]:
    """--codes면 그 순서대로, 아니면 '순환 우선순위'로 정렬해 앞에서 limit개.

    순환 우선순위(2026-12-31 P1-1):
      ① 아직 한 번도 시도 기록이 없는 종목 먼저 (기준일 오래된 순 → 코드순)
      ② 그다음 가장 오래 전에 시도한 종목 (마지막 시도 시각 오름차순 → 기준일 오래된 순 → 코드순)
    기준일(date)만으로 줄 세우면 실패·보류로 날짜가 안 바뀐 종목이 맨 앞을 영구히 막아
    나머지 종목이 검사되지 않는다. last_attempted(코드→마지막 시도 ISO 시각)를 우선 키로 써서
    대상 300종 × 2시간마다 실행이면 1,040종 전체가 하루 안에 여러 번 순환한다.
    기록이 없으면(첫 실행) 예전과 동일하게 기준일 오래된 순 → 코드순이다.
    """
    if codes:
        by_code = {str(p.get("code")): dict(p) for p in products}
        pool = [by_code[c] for c in codes if c in by_code]
        if limit is not None and limit > 0:
            pool = pool[:limit]
        return pool
    attempts = last_attempted or {}

    def _key(p: Mapping[str, Any]) -> tuple[int, str, str, str]:
        code = str(p.get("code") or "")
        tried_at = str(attempts.get(code) or "")
        return (0 if not tried_at else 1, tried_at, str(p.get("date") or ""), code)

    ordered = sorted((dict(p) for p in products), key=_key)
    if limit is not None and limit > 0:
        ordered = ordered[:limit]
    return ordered


def load_rotation_state(path: Path) -> dict[str, str]:
    """code → 마지막 시도 시각(ISO). 파일이 없거나 깨졌으면 빈 사전."""
    source = _load_json_dict(path).get("attempts")
    if not isinstance(source, dict):
        return {}
    out: dict[str, str] = {}
    for code, ts in source.items():
        if isinstance(ts, str) and ts.strip():
            out[str(code)] = ts.strip()
    return out


def save_rotation_state(path: Path, attempts: Mapping[str, str], today: str) -> None:
    obj = {
        "version": 1,
        "updatedAt": today,
        "count": len(attempts),
        "attempts": {code: attempts[code] for code in sorted(attempts)},
    }
    write_text_atomic(Path(path), json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


def _load_json_dict(path: Path) -> dict[str, Any]:
    path = Path(path)
    if not path.exists():
        return {}
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return obj if isinstance(obj, dict) else {}


def load_product_map(path: Path) -> dict[str, dict[str, Any]]:
    """code → {productId, productName, matchedAt, keyword?}. 없거나 깨졌으면 빈 매핑."""
    source = _load_json_dict(path).get("products")
    if not isinstance(source, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for code, entry in source.items():
        if isinstance(entry, dict) and str(entry.get("productId") or "").strip():
            out[str(code)] = dict(entry)
    return out


def save_product_map(path: Path, mapping: Mapping[str, Mapping[str, Any]], today: str) -> None:
    obj = {
        "version": 1,
        "updatedAt": today,
        "productCount": len(mapping),
        "products": {code: mapping[code] for code in sorted(mapping)},
    }
    write_text_atomic(Path(path), json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


def load_pending(path: Path) -> dict[str, dict[str, Any]]:
    """code → 직전 관측 스냅샷(count=1). 2회 연속 일치의 기준값."""
    source = _load_json_dict(path).get("observations")
    if not isinstance(source, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for code, entry in source.items():
        if isinstance(entry, dict) and parse_positive_int(entry.get("price")) is not None:
            out[str(code)] = dict(entry)
    return out


def save_pending(path: Path, pending: Mapping[str, Mapping[str, Any]], today: str) -> None:
    obj = {
        "version": 1,
        "updatedAt": today,
        "count": len(pending),
        "observations": {code: pending[code] for code in sorted(pending)},
    }
    write_text_atomic(Path(path), json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


def load_proposals(path: Path) -> dict[str, dict[str, Any]]:
    """code → 제안(검증 통과/보류/반영됨)."""
    source = _load_json_dict(path).get("proposals")
    out: dict[str, dict[str, Any]] = {}
    if isinstance(source, dict):
        for code, entry in source.items():
            if isinstance(entry, dict):
                out[str(code)] = dict(entry)
    elif isinstance(source, list):
        for entry in source:
            if isinstance(entry, dict) and entry.get("code") is not None:
                out[str(entry["code"])] = dict(entry)
    return out


def save_proposals(path: Path, proposals: Mapping[str, Mapping[str, Any]], today: str) -> None:
    ordered = [proposals[code] for code in sorted(proposals)]
    obj = {
        "version": 1,
        "updatedAt": today,
        "count": len(ordered),
        "readyCount": sum(1 for p in ordered if p.get("status") == "ready"),
        "heldCount": sum(1 for p in ordered if p.get("status") == "held_review_required"),
        "appliedCount": sum(1 for p in ordered if p.get("status") == "applied"),
        "proposals": ordered,
    }
    write_text_atomic(Path(path), json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


# ---------------------------------------------------------------------------
# 레코드 생성
# ---------------------------------------------------------------------------
def _record_skeleton(product: Mapping[str, Any]) -> dict[str, Any]:
    """기존 값 보존 레코드(from == to) 기본 틀."""
    return {
        "code": str(product.get("code")),
        "id": product.get("id"),
        "name": product.get("name", ""),
        "status": None,
        "change_type": None,
        "reason": None,
        "reason_code": None,
        "match_method": "none",
        "product_id": None,
        "from_price": product.get("price"),
        "to_price": product.get("price"),
        "api_price": None,
        "price_diff": 0,
        "from_date": product.get("date"),
        "to_date": product.get("date"),
        "from_rocket": product.get("rocket"),
        "to_rocket": product.get("rocket"),
        "from_soldout": product.get("soldout"),
        "to_soldout": product.get("soldout"),
        "from_reviews": product.get("reviews"),
        "to_reviews": product.get("reviews"),
        "link_preserved": True,
        "observation_count": None,
        "applied": False,
    }


def preserved_record(
    product: Mapping[str, Any],
    status: str,
    reason: str,
    *,
    reason_code: Optional[str] = None,
    match_method: str = "none",
    candidate: Optional[Mapping[str, Any]] = None,
    product_id: Optional[str] = None,
    api_price: Optional[int] = None,
) -> dict[str, Any]:
    rec = _record_skeleton(product)
    rec["status"] = status
    rec["reason"] = reason
    rec["reason_code"] = reason_code
    rec["match_method"] = match_method
    if product_id is not None:
        rec["product_id"] = str(product_id) or None
    elif candidate is not None:
        rec["product_id"] = str(candidate.get("productId") or "") or None
    if api_price is None and candidate is not None:
        api_price = parse_positive_int(candidate.get("productPrice"))
    rec["api_price"] = api_price if api_price is not None else rec["api_price"]
    return rec


def proposal_record(
    product: Mapping[str, Any],
    proposal: Mapping[str, Any],
    *,
    status: str = "proposal_ready",
    applied: bool = False,
) -> dict[str, Any]:
    cur = proposal.get("current") or {}
    prop = proposal.get("proposed") or {}
    obs = proposal.get("observation") or {}
    rec = _record_skeleton(product)
    rec.update(
        {
            "status": status,
            "change_type": proposal.get("change_type"),
            "reason": proposal.get("reason"),
            "reason_code": proposal.get("reason_code"),
            "match_method": proposal.get("match_method") or "name_fuzzy",
            "product_id": proposal.get("product_id"),
            "from_price": cur.get("price"),
            "to_price": prop.get("price"),
            "api_price": obs.get("price"),
            "price_diff": proposal.get("price_diff", 0),
            "from_date": cur.get("date"),
            "to_date": prop.get("date"),
            "from_rocket": cur.get("rocket"),
            "to_rocket": prop.get("rocket"),
            "from_soldout": cur.get("soldout"),
            "to_soldout": prop.get("soldout"),
            "from_reviews": cur.get("reviews"),
            "to_reviews": prop.get("reviews"),
            "link_preserved": True,
            "observation_count": proposal.get("verified", REQUIRED_CONSECUTIVE_MATCHES),
            "applied": applied,
        }
    )
    return rec


# ---------------------------------------------------------------------------
# 제안(proposal) 생성 / 반영
# ---------------------------------------------------------------------------
def build_proposal_entry(
    product: Mapping[str, Any],
    obs: Mapping[str, Any],
    today: str,
    match_method: str,
    first_seen: Optional[str] = None,
    verified: int = REQUIRED_CONSECUTIVE_MATCHES,
) -> dict[str, Any]:
    """2회 연속 일치한 관측으로 proposed_updates.json에 넣을 제안 항목을 만든다."""
    old_price = product.get("price")
    new_price = int(obs["price"])
    new_rocket = (1 if obs.get("rocket") else 0) if obs.get("rocket") is not None else product.get("rocket")
    new_soldout = obs.get("soldout") if obs.get("soldout") is not None else product.get("soldout")
    new_reviews = obs.get("reviews") if obs.get("reviews") is not None else product.get("reviews")

    if isinstance(old_price, int) and new_price < old_price:
        change_type = "price_down"
    elif isinstance(old_price, int) and new_price > old_price:
        change_type = "price_up"
    elif (
        new_rocket != product.get("rocket")
        or new_soldout != product.get("soldout")
        or new_reviews != product.get("reviews")
    ):
        change_type = "updated_other"
    else:
        change_type = "unchanged"

    return {
        "code": str(product.get("code")),
        "id": product.get("id"),
        "name": product.get("name", ""),
        "status": "ready",
        "change_type": change_type,
        "verified": int(verified),
        "first_observed_date": first_seen or today,
        "confirmed_date": today,
        "product_id": obs.get("productId") or None,
        "match_method": match_method,
        "current": {
            "price": old_price,
            "date": product.get("date"),
            "rocket": product.get("rocket"),
            "soldout": product.get("soldout"),
            "reviews": product.get("reviews"),
        },
        "proposed": {
            "price": new_price,
            "date": today,
            "rocket": new_rocket,
            "soldout": new_soldout,
            "reviews": new_reviews,
        },
        "observation": dict(obs),
        "price_diff": (new_price - old_price) if isinstance(old_price, int) else 0,
        "reason": None,
        "reason_code": None,
        "applied": False,
        "applied_at": None,
        "applied_date": None,
    }


def build_held_proposal(
    product: Mapping[str, Any],
    obs: Mapping[str, Any],
    today: str,
    match_method: str,
    first_seen: Optional[str],
    max_change_ratio: float,
    verified: int = REQUIRED_CONSECUTIVE_MATCHES,
) -> dict[str, Any]:
    """2회 일치했지만 급변 가드에 걸린 제안 → 자동 반영 금지(status=held_review_required)."""
    prop = build_proposal_entry(product, obs, today, match_method, first_seen, verified)
    old_price = product.get("price")
    prop["status"] = "held_review_required"
    prop["reason_code"] = "price_jump"
    prop["reason"] = (
        f"가격 급변 가드: {old_price:,}원 → {int(obs['price']):,}원 "
        f"(기준 {max_change_ratio:g}배 이상 — 자동 반영 보류, 사람 확인 필요)"
    )
    return prop


def apply_candidate(
    product: dict[str, Any],
    candidate: Mapping[str, Any],
    *,
    today: str,
    max_change_ratio: float = DEFAULT_MAX_CHANGE_RATIO,
    match_method: str = "name_fuzzy",
) -> dict[str, Any]:  # noqa: D401
    """'검증을 이미 통과한' 후보 하나를 product에 반영하고 레코드를 반환한다.

    - 가격이 없거나 0 이하 → 실패(보존)
    - 급변 가드 초과 → 보류(보존)
    - 통과 → price/date(+명시된 rocket·soldout·reviews·meta) 갱신, link는 절대 건드리지 않음
    반환 레코드의 status는 변경 유형(price_down/price_up/unchanged/updated_other) 또는 보류·실패 상태.
    """
    old_price = product.get("price")
    old_date = product.get("date")
    old_rocket = product.get("rocket")
    old_soldout = product.get("soldout")
    old_reviews = product.get("reviews")
    old_meta = str(product.get("meta") or "")
    old_link = product.get("link")
    pid = str(candidate.get("productId") or "").strip() or None

    api_price = parse_positive_int(candidate.get("productPrice"))
    if api_price is None:
        return preserved_record(
            product,
            "failed_invalid_response",
            "상품가격이 없거나 0 이하라 확인 불가 — 기존 값 보존",
            reason_code="invalid_price",
            match_method=match_method,
            candidate=candidate,
            product_id=pid,
        )

    if is_price_jump(old_price, api_price, max_change_ratio):
        return preserved_record(
            product,
            "held_price_jump",
            f"가격 급변 가드: {old_price:,}원 → {api_price:,}원 "
            f"(기준 {max_change_ratio:g}배 이상 변동은 보류)",
            reason_code="price_jump",
            match_method=match_method,
            candidate=candidate,
            product_id=pid,
            api_price=api_price,
        )

    is_rocket = extract_is_rocket(candidate)
    new_soldout = extract_soldout(candidate)
    new_reviews = extract_reviews(candidate)

    # ---- 여기서부터 확인된 갱신 ---------------------------------------------
    product["price"] = api_price
    product["date"] = today
    if is_rocket is not None:
        product["rocket"] = 1 if is_rocket else 0
    if new_soldout is not None:
        product["soldout"] = int(new_soldout)
    if new_reviews is not None:
        product["reviews"] = int(new_reviews)

    # 가격이 실제로 바뀌었으면 unit·unitPrice·meta·con·fit의 금액 문구도 새 가격으로 동기화한다.
    stale_price_warnings: list[str] = []
    if (
        isinstance(old_price, int)
        and not isinstance(old_price, bool)
        and old_price > 0
        and old_price != api_price
    ):
        stale_price_warnings = sync_price_texts(product, old_price, api_price)

    meta = sanitize_delivery_wording(str(product.get("meta") or old_meta))
    if is_rocket is not None:
        meta = set_meta_delivery(meta, is_rocket)
    if new_reviews is not None:
        meta = set_meta_reviews(meta, new_reviews)
    if new_soldout is not None:
        meta = set_meta_soldout(meta, new_soldout)
    meta = set_meta_date(meta, today)
    product["meta"] = meta

    # 제휴 링크는 절대 수정하지 않는다.
    if product.get("link") != old_link:
        raise RuntimeError("제휴 링크가 변경되었습니다 — 안전장치 발동")
    if old_link is not None and not str(old_link).startswith("https://link.coupang.com/"):
        raise RuntimeError(f"제휴 링크 형식이 아닙니다(#{product.get('code')}) — 안전장치 발동")

    other_changed = (
        (is_rocket is not None and (1 if is_rocket else 0) != old_rocket)
        or (new_soldout is not None and int(new_soldout) != old_soldout)
        or (new_reviews is not None and int(new_reviews) != old_reviews)
        or (sanitize_delivery_wording(old_meta) != old_meta)
    )

    if isinstance(old_price, int) and api_price < old_price:
        status = "price_down"
    elif isinstance(old_price, int) and api_price > old_price:
        status = "price_up"
    elif other_changed:
        status = "updated_other"
    else:
        status = "unchanged"

    rec = _record_skeleton(product)
    rec.update(
        {
            "status": status,
            "change_type": status,
            "reason": None,
            "reason_code": None,
            "match_method": match_method,
            "product_id": pid,
            "from_price": old_price,
            "to_price": api_price,
            "api_price": api_price,
            "price_diff": (api_price - old_price) if isinstance(old_price, int) else 0,
            "from_date": old_date,
            "to_date": today,
            "from_rocket": old_rocket,
            "to_rocket": product.get("rocket"),
            "from_soldout": old_soldout,
            "to_soldout": product.get("soldout"),
            "from_reviews": old_reviews,
            "to_reviews": product.get("reviews"),
            "link_preserved": product.get("link") == old_link,
            "applied": True,
            "stale_price_warnings": stale_price_warnings,
        }
    )
    return rec


# ---------------------------------------------------------------------------
# meta.dateCounts 자동 재계산 — data.js 실제 PRODUCTS[].date 분포와 항상 일치시키기
# ---------------------------------------------------------------------------
DERIVED_META_KEYS = ("dateCounts", "latestDate", "latestCount")


def compute_date_counts(products: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """PRODUCTS[].date 분포 계산 → {날짜: 개수} (날짜 오름차순)."""
    counts: dict[str, int] = {}
    for p in products:
        d = str(p.get("date") or "").strip()
        if not d:
            continue
        counts[d] = counts.get(d, 0) + 1
    return dict(sorted(counts.items()))


def recompute_meta_date_counts(data: Mapping[str, Any]) -> dict[str, int]:
    """data['meta']의 dateCounts·latestDate·latestCount를 실제 상품 날짜 분포에서 다시 계산한다."""
    meta = data.get("meta") if isinstance(data, Mapping) else None
    products = list(data.get("products") or []) if isinstance(data, Mapping) else []
    counts = compute_date_counts(products)
    if isinstance(meta, dict):
        meta["dateCounts"] = dict(counts)
        if counts:
            latest = max(counts)
            meta["latestDate"] = latest
            meta["latestCount"] = counts[latest]
    return counts


# ---------------------------------------------------------------------------
# 출력 검증 (기록 전 안전 점검)
# ---------------------------------------------------------------------------
def validate_output(
    original_data: Mapping[str, Any],
    new_data: Mapping[str, Any],
    *,
    allowed_changed_codes: Sequence[str] | set[str],
) -> list[str]:
    """갱신 결과가 데이터 원칙을 지켰는지 검사한다. 오류 목록을 반환(빈 목록 = 통과)."""
    errors: list[str] = []
    old_products = list(original_data.get("products") or [])
    new_products = list(new_data.get("products") or [])
    allowed = {str(c) for c in allowed_changed_codes}

    if len(old_products) != len(new_products):
        return [f"상품 수가 달라졌습니다: {len(old_products)} → {len(new_products)}"]

    expected_counts = compute_date_counts(new_products)
    for extra_key in set(original_data) | set(new_data):
        if extra_key == "products":
            continue
        if extra_key == "meta":
            old_meta = original_data.get("meta") or {}
            new_meta = new_data.get("meta") or {}
            for mk in set(old_meta) | set(new_meta):
                if old_meta.get(mk) == new_meta.get(mk):
                    continue
                if mk in DERIVED_META_KEYS:
                    continue  # 파생 값 — 아래에서 실제 상품 분포와 대조한다
                errors.append(f"상품 외 항목이 바뀌었습니다: meta.{mk}")
            if (
                new_meta.get("dateCounts") != old_meta.get("dateCounts")
                and new_meta.get("dateCounts") != expected_counts
            ):
                errors.append("meta.dateCounts가 실제 상품 날짜 분포와 다릅니다")
            if expected_counts:
                latest = max(expected_counts)
                if (
                    new_meta.get("latestDate") != old_meta.get("latestDate")
                    and new_meta.get("latestDate") != latest
                ):
                    errors.append("meta.latestDate가 실제 최신 날짜와 다릅니다")
                if (
                    new_meta.get("latestCount") != old_meta.get("latestCount")
                    and new_meta.get("latestCount") != expected_counts[latest]
                ):
                    errors.append("meta.latestCount가 실제 최신 날짜 개수와 다릅니다")
            continue
        if original_data.get(extra_key) != new_data.get(extra_key):
            errors.append(f"상품 외 항목이 바뀌었습니다: {extra_key}")

    for old, new in zip(old_products, new_products):
        code = str(old.get("code"))
        if str(new.get("code")) != code or new.get("id") != old.get("id"):
            errors.append(f"#{code}: 순서/식별자(code·id)가 바뀌었습니다")
            continue
        if old.get("link") != new.get("link"):
            errors.append(f"#{code}: 제휴 링크가 변경되었습니다")
        if str(old.get("link", "")).startswith("https://link.coupang.com/") and not str(
            new.get("link", "")
        ).startswith("https://link.coupang.com/"):
            errors.append(f"#{code}: 제휴 링크 형식이 깨졌습니다")
        price = new.get("price")
        if isinstance(price, bool) or not isinstance(price, int) or price <= 0:
            errors.append(f"#{code}: 가격이 양의 정수가 아닙니다({price!r})")
        if FORBIDDEN_DELIVERY_MARK in json.dumps(new, ensure_ascii=False):
            errors.append(f"#{code}: 금지 배송 표기가 남아 있습니다")
        if old != new and code not in allowed:
            errors.append(f"#{code}: 반영 대상이 아닌 상품이 변경되었습니다")
        if str(new.get("date") or "") != str(old.get("date") or ""):
            try:
                datetime.strptime(str(new.get("date")), "%Y-%m-%d")
            except ValueError:
                errors.append(f"#{code}: date 형식이 잘못되었습니다({new.get('date')!r})")
    return errors


# ---------------------------------------------------------------------------
# 요약 계산 / 마크다운
# ---------------------------------------------------------------------------
def build_summary(
    products_count: int,
    targets_selected: int,
    records: Sequence[Mapping[str, Any]],
    skipped_codes: Sequence[str],
    api_calls: int,
    pending_saved: int = 0,
) -> dict[str, Any]:
    def count_status(*statuses: str) -> int:
        return sum(1 for r in records if r.get("status") in statuses)

    confirmed = [r for r in records if r.get("status") in PROPOSAL_STATUSES]
    held = [r for r in records if r.get("status") in HELD_STATUSES]
    failed = [r for r in records if r.get("status") in FAILED_STATUSES]
    return {
        "total_products": products_count,
        "targets_selected": targets_selected,
        "processed": len(records),
        "api_calls": api_calls,
        # 2회 연속 일치 검증을 통과한 제안(반영 전/후 포함)
        "confirmed": len(confirmed),
        "applied": count_status("proposal_applied"),
        "price_down": sum(1 for r in confirmed if r.get("change_type") == "price_down"),
        "price_up": sum(1 for r in confirmed if r.get("change_type") == "price_up"),
        "price_same": sum(1 for r in confirmed if r.get("change_type") == "unchanged"),
        "other_updated": sum(1 for r in confirmed if r.get("change_type") == "updated_other"),
        "soldout_new": sum(
            1 for r in confirmed if r.get("from_soldout") == 0 and r.get("to_soldout") == 1
        ),
        "soldout_cleared": sum(
            1 for r in confirmed if r.get("from_soldout") == 1 and r.get("to_soldout") == 0
        ),
        "reviews_updated": sum(
            1
            for r in confirmed
            if r.get("from_reviews") is not None
            and r.get("to_reviews") is not None
            and r.get("from_reviews") != r.get("to_reviews")
        ),
        "rocket_changed": sum(
            1 for r in confirmed if r.get("from_rocket") != r.get("to_rocket")
        ),
        "pending": count_status(*PENDING_STATUSES),
        "pending_saved": pending_saved,
        "held": len(held),
        "failed": len(failed),
        "skipped": len(skipped_codes),
        "links_changed": 0,
    }


def _md_escape(text: Any) -> str:
    return str(text or "").replace("|", "\\|").replace("\n", " ").strip()


def _md_name(name: Any, width: int = 42) -> str:
    s = _md_escape(name)
    return s if len(s) <= width else s[: width - 1] + "…"


def _describe_other_changes(rec: Mapping[str, Any]) -> str:
    parts: list[str] = []
    if rec.get("from_rocket") != rec.get("to_rocket"):
        parts.append("배송: " + ("빠른배송" if rec.get("to_rocket") else "일반"))
    if rec.get("from_soldout") != rec.get("to_soldout"):
        parts.append("품절: " + ("예" if rec.get("to_soldout") else "아니오"))
    if rec.get("from_reviews") != rec.get("to_reviews"):
        parts.append(f"리뷰: {rec.get('from_reviews')} → {rec.get('to_reviews')}")
    return ", ".join(parts) if parts else "기준일 갱신"


def render_summary_md(report: Mapping[str, Any]) -> str:
    s = report.get("summary", {})
    recs = list(report.get("records", []))
    md: list[str] = []
    md.append(f"# 쿠팡 Open API 가격 갱신 요약 — {report.get('today_kst')} (KST)")
    md.append("")
    mode_label = "적용(--apply)" if report.get("mode") == "apply" else "관측·미리보기(data.js 미기록)"
    md.append(
        f"- 모드: **{mode_label}** · API 호출 **{s.get('api_calls', 0)}회** · "
        f"대상 **{s.get('targets_selected', 0)}종** / 전체 {s.get('total_products', 0):,}종"
    )
    md.append(
        f"- 검증 통과 **{s.get('confirmed', 0)}건**(동일가 1회 확인 {s.get('price_same', 0)}건 포함) 중 data.js 반영 **{s.get('applied', 0)}건** · "
        f"검증 대기(1/2) {s.get('pending', 0)}건 (누적 대기 {s.get('pending_saved', 0)}종)"
    )
    md.append(
        f"- **인하 {s.get('price_down', 0)}건** · **인상 {s.get('price_up', 0)}건** · "
        f"동일가 확인 {s.get('price_same', 0)}건 · 가격 외 정보 갱신 {s.get('other_updated', 0)}건"
    )
    md.append(
        f"- 품절 전환 **{s.get('soldout_new', 0)}건** · 품절 해제 {s.get('soldout_cleared', 0)}건 · "
        f"리뷰 갱신 {s.get('reviews_updated', 0)}건 · 배송 표기 변경 {s.get('rocket_changed', 0)}건"
    )
    md.append(
        f"- 보류(급변·모호) **{s.get('held', 0)}건** · 실패 **{s.get('failed', 0)}건** · "
        f"건너뜀 {s.get('skipped', 0)}건"
    )
    md.append(
        f"- 제휴 링크(link.coupang.com) 변경 **{s.get('links_changed', 0)}건** — 모든 상품 링크 무손상 유지"
    )
    md.append(f"- data.js 기록: {'예' if report.get('data_written') else '아니오'}")
    ph = report.get("price_history") or {}
    if ph.get("updated"):
        md.append(
            f"- price-history `{ph.get('date')}` 스냅샷 갱신: {len(ph.get('codes') or [])}종"
            + (" (신규 날짜 생성)" if ph.get("created_date") else " (기존 날짜에 병합)")
        )
    elif ph:
        md.append(f"- price-history 미기록: `{ph.get('reason') or 'no_applied_records'}`")
    sb = report.get("site_build") or {}
    if sb.get("ran"):
        md.append(f"- build.py 재생성: exit `{sb.get('returncode')}` · 갱신 파일 {len(sb.get('changed') or [])}개")
    stale_warns = list(report.get("stale_price_warnings") or [])
    if stale_warns:
        md.append(f"- ⚠ 가격 문구 점검 경고 **{len(stale_warns)}건** (stale_price_warnings — 아래 표에서 확인)")
    if report.get("stop_reason"):
        md.append(f"- ⚠ 중단 사유: `{report.get('stop_reason')}`")
    md.append("")

    confirmed = [r for r in recs if r.get("status") in PROPOSAL_STATUSES]

    def emit_table(title: str, rows: list[Mapping[str, Any]], header: str, fmt: Callable[[Mapping[str, Any]], str]) -> None:
        if not rows:
            return
        md.append(f"## {title} ({len(rows)}건)")
        md.append("")
        md.append(header)
        md.append("|---|" + "---|" * (header.count("|") - 2))
        for r in rows:
            md.append(fmt(r))
        md.append("")

    downs = [r for r in confirmed if r.get("change_type") == "price_down"]
    emit_table(
        "검증 통과 제안 — 가격 인하",
        downs,
        "| 코드 | 상품 | 기존가 | 제안가 | 변동 | 반영 |",
        lambda r: "| #{} | {} | {:,}원 | {:,}원 | {:+,}원 | {} |".format(
            r["code"], _md_name(r["name"]), r["from_price"], r["to_price"], r["price_diff"],
            "예" if r.get("applied") else "대기",
        ),
    )
    ups = [r for r in confirmed if r.get("change_type") == "price_up"]
    emit_table(
        "검증 통과 제안 — 가격 인상",
        ups,
        "| 코드 | 상품 | 기존가 | 제안가 | 변동 | 반영 |",
        lambda r: "| #{} | {} | {:,}원 | {:,}원 | {:+,}원 | {} |".format(
            r["code"], _md_name(r["name"]), r["from_price"], r["to_price"], r["price_diff"],
            "예" if r.get("applied") else "대기",
        ),
    )
    soldout_rows = [
        r for r in confirmed
        if r.get("from_soldout") != r.get("to_soldout")
    ]
    emit_table(
        "품절 상태 변경",
        soldout_rows,
        "| 코드 | 상품 | 이전 | 이후 |",
        lambda r: "| #{} | {} | {} | {} |".format(
            r["code"], _md_name(r["name"]),
            "품절" if r.get("from_soldout") else "판매중",
            "품절" if r.get("to_soldout") else "판매중",
        ),
    )
    other_rows = [r for r in confirmed if r.get("change_type") == "updated_other"]
    emit_table(
        "가격 외 정보 갱신",
        other_rows,
        "| 코드 | 상품 | 변경 내용 | 새 기준일 |",
        lambda r: "| #{} | {} | {} | {} |".format(
            r["code"], _md_name(r["name"]), _describe_other_changes(r), r.get("to_date") or "",
        ),
    )
    pending_rows = [r for r in recs if r.get("status") in PENDING_STATUSES]
    emit_table(
        "검증 대기 (1/2 — 다음 실행에서 같은 값이 다시 관측돼야 제안)",
        pending_rows[:60],
        "| 코드 | 상품 | 현재가 | 관측가 | 비고 |",
        lambda r: "| #{} | {} | {} | {} | {} |".format(
            r["code"], _md_name(r["name"]),
            f"{r['from_price']:,}원" if isinstance(r.get("from_price"), int) else "-",
            f"{r['api_price']:,}원" if isinstance(r.get("api_price"), int) else "-",
            _md_escape(r.get("reason")),
        ),
    )
    if len(pending_rows) > 60:
        md.append(f"- … 외 {len(pending_rows) - 60}건 (전체는 diff_report.json)")
        md.append("")
    preserve_rows = [
        r for r in recs if r.get("status") in HELD_STATUSES or r.get("status") in FAILED_STATUSES
    ]
    emit_table(
        "보류·실패 (기존 값 보존)",
        preserve_rows,
        "| 코드 | 상태 | 사유 | 기존가 | 응답가 |",
        lambda r: "| #{} | {} | {} | {} | {} |".format(
            r["code"], STATUS_LABELS.get(str(r.get("status")), str(r.get("status"))),
            _md_escape(r.get("reason")),
            f"{r['from_price']:,}원" if isinstance(r.get("from_price"), int) else "-",
            f"{r['api_price']:,}원" if isinstance(r.get("api_price"), int) else "-",
        ),
    )
    if stale_warns:
        md.append("## ⚠ 가격 문구 점검 경고 (stale_price_warnings)")
        md.append("")
        md.append("| 코드 | 내용 |")
        md.append("|---|---|")
        for w in stale_warns:
            md.append(f"| #{w.get('code')} | {_md_escape(w.get('message'))} |")
        md.append("")
    md.append("## 참고")
    md.append("")
    md.append("- 1회 관측값은 data.js에 반영하지 않습니다. **2회 연속 같은 값이 관측**돼야 `proposed_updates.json`에 제안(ready)이 생깁니다.")
    md.append("- 단, 핀 `productId`가 정확히 일치하는 신뢰 매칭에서 가격·빠른배송·품절·리뷰가 지금과 하나도 다르지 않으면(동일가) 1회 확인만으로 기준일만 오늘로 갱신합니다. 가격 변동·빠른배송·품절·리뷰 변동은 2회 연속 일치 규칙 그대로입니다.")
    md.append("- 가격이 바뀌면 unit·unitPrice·meta·con·fit·pros·bc의 금액 문구를 새 가격 비율로 자동 환산하고, 모호한 가격 언급은 stale_price_warnings에 기록합니다.")
    md.append("- 응답이 모호하거나 실패한 상품은 기존 가격·기준일·링크를 그대로 보존했습니다.")
    md.append("- `products/search`에는 재고(품절) 필드가 없어, 품절은 응답에 명시적 필드가 있을 때만 갱신합니다(추정 금지).")
    md.append("- 배송 표기는 `빠른배송`으로 통일해 표시합니다.")
    md.append("- 기존가 대비 2배 이상(또는 1/2 이하) 급변은 자동 반영 보류(`held_review_required`)로 기록됩니다.")
    md.append("")
    return "\n".join(md)


# ---------------------------------------------------------------------------
# 실행 설정
# ---------------------------------------------------------------------------
@dataclass
class SyncConfig:
    data_path: Path
    out_path: Path
    report_dir: Path
    map_path: Path
    pending_path: Path
    proposals_path: Path
    apply: bool = False
    in_place: bool = False
    limit: Optional[int] = None
    codes: Optional[list[str]] = None
    min_interval_sec: float = cc.DEFAULT_MIN_INTERVAL_SEC
    match_threshold: float = DEFAULT_MATCH_THRESHOLD
    min_margin: float = DEFAULT_MIN_MARGIN
    max_change_ratio: float = DEFAULT_MAX_CHANGE_RATIO
    timeout_sec: float = cc.DEFAULT_TIMEOUT_SEC
    max_retries: int = cc.DEFAULT_MAX_RETRIES
    max_calls: Optional[int] = None
    sub_id: Optional[str] = None
    today: Optional[str] = None
    jitter_ratio: float = cc.DEFAULT_JITTER_RATIO


# ---------------------------------------------------------------------------
# 핵심 동기화 루프 (data.js I/O 없음 — work_data/product_map/pending/proposals를 제자리에서 갱신)
# ---------------------------------------------------------------------------
def run_live_sync(
    cfg: SyncConfig,
    client: cc.CoupangClient,
    data: Mapping[str, Any],
    work_data: dict[str, Any],
    targets: Sequence[Mapping[str, Any]],
    product_map: dict[str, dict[str, Any]],
    pending: dict[str, dict[str, Any]],
    proposals: dict[str, dict[str, Any]],
    today: str,
    *,
    log: LogFn = print,
) -> dict[str, Any]:
    by_code = {str(p.get("code")): p for p in work_data.get("products", [])}
    api_calls_start = client.call_count
    records: list[dict[str, Any]] = []
    skipped_codes: list[str] = []
    attempted_codes: list[str] = []
    stop_reason: Optional[str] = None
    total = len(targets)
    alt_queries = 0

    for idx, orig in enumerate(targets, 1):
        code = str(orig.get("code"))
        if stop_reason:
            skipped_codes.append(code)
            continue
        # 이번 회차에 실제로 손댄 종목 — 결과(반영·보류·실패·미매칭)와 무관하게 '시도함'으로 기록해
        # 다음 회차 순환에서 뒤로 밀어 준다(기준일이 안 바뀐 종목이 앞을 막지 않게).
        attempted_codes.append(code)
        product = by_code.get(code)
        if product is None:
            records.append(preserved_record(orig, "unmatched", "data.js에서 상품을 찾지 못했습니다"))
            continue

        if total >= 200 and idx % 100 == 1:
            log(f"[coupang-sync] 진행 {idx}/{total} · 호출 {client.call_count - api_calls_start}회")

        entry = product_map.get(code) or {}
        keyword = build_search_keyword(product, entry.get("keyword"))
        # 전송 직전 최종 가드 — 어떤 경로로든 50자 초과 keyword는 나가지 않는다.
        keyword = normalize_search_keyword(keyword, max_len=MAX_SEARCH_KEYWORD_LEN)
        if not keyword:
            records.append(preserved_record(product, "failed_api_error", "검색어가 비어 있어 호출하지 않음"))
            log(f"  [실패] #{code} 검색어가 비어 있음 — 기존 값 보존")
            continue

        # 핵심 쿼리로 일치 상품을 못 찾으면(스펙 충돌 포함) 보조 쿼리로 한 번 더 찾는다.
        # 이미 productId를 고정해 둔 상품은 보조 쿼리를 쓰지 않는다(기존 동작 유지).
        alt_keyword = "" if entry.get("productId") else build_alt_search_keyword(product, keyword)
        queries = [keyword] + ([alt_keyword] if alt_keyword else [])
        match: Optional[MatchResult] = None
        search_failed = False
        for qi, kw in enumerate(queries):
            if qi > 0:
                alt_queries += 1
                log(f"  [재검색] #{code} 보조 검색어 '{kw}'")
            try:
                payload = client.search_products(kw, limit=cc.MAX_SEARCH_LIMIT)
                candidates = cc.extract_product_data(payload)
            except cc.RateLimitStop as exc:
                stop_reason = f"rate_limited: {exc}"
                pending.pop(code, None)  # 관측 실패 → 연속성 초기화
                records.append(preserved_record(product, "failed_rate_limited", str(exc)))
                log(f"  [중단] #{code} 호출 차단 감지 — 남은 대상 건너뜀 ({exc})")
                search_failed = True
                break
            except cc.BudgetExhausted as exc:
                stop_reason = f"budget_exhausted: {exc}"
                pending.pop(code, None)
                records.append(preserved_record(product, "skipped_budget", str(exc)))
                log(f"  [중단] {exc}")
                search_failed = True
                break
            except cc.CoupangError as exc:
                pending.pop(code, None)  # 관측 실패 → 연속성 초기화
                records.append(preserved_record(product, "failed_api_error", str(exc)))
                log(f"  [실패] #{code} {exc}")
                search_failed = True
                break

            match = match_product(
                orig,
                candidates,
                pinned_product_id=entry.get("productId"),
                threshold=cfg.match_threshold,
                min_margin=cfg.min_margin,
            )
            if match.candidate is not None:
                break
            if qi == 0 and len(queries) > 1 and match.reason in ("no_confident_match", "spec_conflict"):
                continue  # 보조 검색어로 한 번 더 시도
            break
        if search_failed:
            continue
        if match is None:  # 방어적 — 정상 흐름에서는 도달하지 않는다
            pending.pop(code, None)
            records.append(preserved_record(product, "failed_api_error", "검색 결과 처리 실패"))
            continue

        if match.candidate is None:
            reason_code = match.reason or "no_confident_match"
            status = "held_ambiguous" if reason_code == "ambiguous_match" else "unmatched"
            pending.pop(code, None)  # 일치 실패 → 연속 관측 초기화
            rec = preserved_record(
                product, status, REASON_KR.get(reason_code, reason_code), reason_code=reason_code
            )
            if match.alternatives:
                rec["alternatives"] = match.alternatives
                log(
                    f"  [후보] #{code} "
                    + " / ".join(
                        f"{a['score']:.2f}:{a['productName'][:30]}" for a in match.alternatives
                    )
                )
            if match.conflict_detail:
                # 핀 후보가 스펙 충돌로 차단된 진단 정보(기록 전용 — 아래 [보존] 동작·레코드 상태는 그대로)
                rec["conflict_detail"] = match.conflict_detail
                cd = match.conflict_detail
                log(
                    f"  [충돌] #{code} productId {cd.get('productId')} · 후보 {cd.get('productPrice')}원 · "
                    f"비율 {cd.get('ratio')} · 충돌 {'/'.join(cd.get('conflicts') or []) or '-'} · "
                    f"{str(cd.get('productName') or '')[:60]}"
                )
            records.append(rec)
            log(f"  [보존] #{code} {STATUS_LABELS[status]} — {REASON_KR.get(reason_code, reason_code)}")
            continue

        cand = match.candidate
        obs = make_observation(cand)
        if obs is None:
            pending.pop(code, None)
            records.append(
                preserved_record(
                    product,
                    "failed_invalid_response",
                    "상품가격이 없거나 0 이하라 확인 불가 — 기존 값 보존",
                    reason_code="invalid_price",
                    match_method=match.method,
                    candidate=cand,
                )
            )
            log(f"  [보존] #{code} 응답 가격 모호 — 기존 값 유지")
            continue

        # 매칭한 productId를 학습해 다음 실행부터는 productId로만 대조한다.
        pid = obs.get("productId")
        if pid:
            new_entry = dict(entry)
            new_entry["productId"] = pid
            new_entry["productName"] = obs.get("productName", "")
            new_entry["matchedAt"] = today
            product_map[code] = new_entry

        pending_entry = pending.get(code)
        existing_prop = proposals.get(code)

        # ---- (0) 동일가 1회 확인 → 기준일만 즉시 갱신 ------------------------------
        # 핀 productId가 정확히 일치하는 신뢰 매칭(product_id)이고, 가격·빠른배송·품절·리뷰가
        # 지금 data.js 값과 하나도 다르지 않으면(바뀐 값 없음) 2회 연속 대기를 기다리지 않고
        # 기준일(date·meta 날짜)만 오늘로 갱신하는 ready 제안을 바로 만든다.
        # 날짜 외에 바뀌는 값이 하나라도 있으면(가격 인하·인상, 빠른배송·품절·리뷰 변동) 여기로 오지 않고
        # 아래 (A)/(C)의 기존 2회 연속 일치 규칙을 그대로 거친다. 이름 유사도(name_fuzzy) 매칭도 2회 규칙 유지.
        if match.method in TRUSTED_SAME_PRICE_METHODS and is_same_price_state(product, obs):
            pending.pop(code, None)  # 무변동 확인 → 다른 값의 대기 관측은 폐기
            prop = build_proposal_entry(product, obs, today, match.method, today, 1)
            prop["same_price_instant"] = True
            prop["reason_code"] = "same_price_confirmed_once"
            prop["reason"] = (
                "동일가 1회 확인(핀 productId 일치) — 가격·배송·품절·리뷰 변동 없음, 기준일만 오늘로 갱신"
            )
            proposals[code] = prop
            rec = proposal_record(product, prop, status="proposal_ready", applied=False)
            records.append(rec)
            log(
                f"  [동일가 확인] #{code} {int(obs['price']):,}원 — 1회 확인으로 기준일 갱신 "
                f"(productId {pid})"
            )
            continue

        # ---- (A) 직전 관측과 비교 --------------------------------------------
        if pending_entry and observations_equal(pending_entry, obs):
            count = int(pending_entry.get("count") or 1) + 1
            first_seen = pending_entry.get("firstSeenAt") or pending_entry.get("observedAt") or today
            if is_price_jump(product.get("price"), int(obs["price"]), cfg.max_change_ratio):
                pending.pop(code, None)
                held = build_held_proposal(
                    product, obs, today, match.method, first_seen, cfg.max_change_ratio, count
                )
                proposals[code] = held
                rec = preserved_record(
                    product,
                    "held_price_jump",
                    held["reason"],
                    reason_code="price_jump",
                    match_method=match.method,
                    candidate=cand,
                    api_price=int(obs["price"]),
                )
                rec["observation_count"] = count
                records.append(rec)
                log(f"  [보류] #{code} {held['reason']}")
                continue

            prop = build_proposal_entry(product, obs, today, match.method, first_seen, count)
            pending.pop(code, None)
            proposals[code] = prop
            rec = proposal_record(product, prop, status="proposal_ready", applied=False)
            records.append(rec)
            log(
                f"  [검증통과 {count}/{count}] #{code} {CHANGE_LABELS.get(prop['change_type'], prop['change_type'])}: "
                f"{rec['from_price']:,} → {rec['to_price']:,}원"
            )
            continue

        # ---- (B) 이미 검증 통과한 ready 제안과 같은 값이 다시 관측된 경우 → 유지 ----
        if (
            existing_prop
            and existing_prop.get("status") == "ready"
            and observations_equal(existing_prop.get("observation") or {}, obs)
        ):
            rec = proposal_record(product, existing_prop, status="proposal_ready", applied=False)
            records.append(rec)
            log(f"  [제안 유지] #{code} 검증 통과 제안과 같은 값 재관측 — ready 유지")
            continue

        # ---- (C) 새 관측 → 대기(1/2)로 저장, 다른 값의 ready 제안은 폐기 ------------
        notes: list[str] = []
        status = "pending_1of2"
        if pending_entry is not None:
            status = "pending_changed_reset"
            notes.append("직전 관측과 달라 리셋")
        if existing_prop and existing_prop.get("status") == "ready":
            proposals.pop(code, None)
            notes.append("다른 값의 ready 제안 폐기")
        pending[code] = {
            **obs,
            "observedAt": today,
            "firstSeenAt": today,
            "count": 1,
            "matchMethod": match.method,
        }
        reason = (" · ".join(notes) + " — " if notes else "") + "1회 관측 저장(검증 1/2): 다음 실행에서 같은 값이 다시 관측돼야 제안됩니다"
        rec = preserved_record(
            product,
            status,
            reason,
            reason_code="awaiting_second_observation",
            match_method=match.method,
            candidate=cand,
            api_price=int(obs["price"]),
        )
        rec["observation_count"] = 1
        records.append(rec)
        log(f"  [대기 1/2] #{code} {int(obs['price']):,}원 — 다음 실행에서 재확인")

    # ------------------------------------------------------------------
    # --apply: proposed_updates.json의 ready 제안만 data.js에 반영
    # ------------------------------------------------------------------
    applied_codes: list[str] = []
    if cfg.apply:
        ready_codes = sorted(
            c for c, p in proposals.items() if p.get("status") == "ready"
        )
        rec_by_code = {
            r["code"]: i for i, r in enumerate(records) if r.get("status") == "proposal_ready"
        }
        for code in ready_codes:
            prop = proposals[code]
            product = by_code.get(code)
            if product is None:
                continue
            obs = prop.get("observation") or {}
            cand = observation_to_candidate(obs)
            res = apply_candidate(
                product,
                cand,
                today=today,
                max_change_ratio=cfg.max_change_ratio,
                match_method=str(prop.get("match_method") or "name_fuzzy"),
            )
            if res.get("status") in CHANGE_TYPES:
                res["change_type"] = res["status"]
                res["status"] = "proposal_applied"
                res["applied"] = True
                res["observation_count"] = prop.get("verified", REQUIRED_CONSECUTIVE_MATCHES)
                if prop.get("same_price_instant"):
                    # 동일가 1회 확인 경로 — 기록에도 근거를 남긴다
                    res["reason"] = prop.get("reason")
                    res["reason_code"] = "same_price_confirmed_once"
                    res["same_price_instant"] = True
                prop["status"] = "applied"
                prop["applied"] = True
                prop["applied_at"] = now_kst_iso()
                prop["applied_date"] = today
                applied_codes.append(code)
                if code in rec_by_code:
                    records[rec_by_code[code]] = res
                else:
                    records.append(res)
                log(
                    f"  [반영] #{code} {CHANGE_LABELS.get(res['change_type'], res['change_type'])}: "
                    f"{res['from_price']:,} → {res['to_price']:,}원 (data.js)"
                )
                for warn in res.get("stale_price_warnings") or []:
                    log(f"  [경고] #{code} {warn}")
            elif res.get("status") == "held_price_jump":
                res["observation_count"] = prop.get("verified", REQUIRED_CONSECUTIVE_MATCHES)
                prop["status"] = "held_review_required"
                prop["reason"] = res.get("reason")
                prop["reason_code"] = "price_jump"
                if code in rec_by_code:
                    records[rec_by_code[code]] = res
                else:
                    records.append(res)
                log(f"  [보류] #{code} {res.get('reason')}")
            else:
                log(f"  [경고] #{code} 제안 반영 건너뜀: {res.get('reason')}")

    links_changed = sum(
        1
        for a, b in zip(data.get("products", []), work_data.get("products", []))
        if a.get("link") != b.get("link")
    )
    summary = build_summary(
        products_count=len(work_data.get("products", [])),
        targets_selected=len(targets),
        records=records,
        skipped_codes=skipped_codes,
        api_calls=client.call_count - api_calls_start,
        pending_saved=len(pending),
    )
    summary["links_changed"] = links_changed
    summary["alt_queries"] = alt_queries
    stale_price_warnings = [
        {"code": str(r.get("code")), "message": str(w)}
        for r in records
        for w in (r.get("stale_price_warnings") or [])
    ]
    summary["stale_price_warnings"] = len(stale_price_warnings)

    return {
        "report_type": "coupang_api_sync",
        "generated_at": now_kst_iso(),
        "today_kst": today,
        "mode": "apply" if cfg.apply else "preview",
        "data_path": str(cfg.data_path),
        "out_path": str(cfg.out_path),
        "data_written": False,
        "original_sha256": None,
        "output_sha256": None,
        "summary": summary,
        "stop_reason": stop_reason,
        "skipped_codes": skipped_codes,
        "attempted_codes": attempted_codes,
        "applied_codes": applied_codes,
        "pending_codes": sorted(pending),
        "stale_price_warnings": stale_price_warnings,
        "records": records,
        "notes": [
            "1회 관측은 반영하지 않습니다. 2회 연속 같은 값이 관측돼야 proposed_updates.json에 ready 제안이 생깁니다.",
            "단, 핀 productId가 정확히 일치(product_id)하고 가격·빠른배송·품절·리뷰가 지금과 같으면(동일가·무변동) 1회 확인으로 기준일(date·meta 날짜)만 오늘로 갱신합니다. 가격 인하·인상과 빠른배송·품절·리뷰 변동은 2회 연속 일치 규칙을 그대로 거칩니다.",
            "응답이 모호하거나 실패한 상품은 기존 가격·기준일·링크를 보존합니다.",
            "제휴 링크(link.coupang.com)는 절대 수정하지 않습니다.",
            "배송 표기는 `빠른배송`으로 통일합니다.",
            "기존가 대비 2배 이상(또는 1/2 이하) 급변은 자동 반영 보류(held_review_required)입니다.",
            "핵심 검색어로 일치를 못 찾으면 보조 검색어로 1회 더 찾고, 수량·용량·모델 충돌 후보는 제외(spec_conflict)합니다.",
            "가격이 바뀌면 unit·unitPrice·meta·con·fit·pros·bc의 금액 문구를 새 가격 비율로 자동 환산하고, 모호한 가격 언급은 stale_price_warnings에 기록합니다.",
        ],
    }


# ---------------------------------------------------------------------------
# 경로 / CLI
# ---------------------------------------------------------------------------
def resolve_data_path(cli_value: Optional[str] = None) -> Path:
    if cli_value:
        p = Path(cli_value).expanduser().resolve()
        if not p.exists():
            raise FileNotFoundError(f"입력 data.js가 없습니다: {p}")
        return p
    candidates = [
        REFERENCE_DATA_PATH,                      # 존재하는 쪽(레포 루트 우선, 없으면 work 참조)
        SCRIPT_DIR.parent.parent / "data.js",    # scripts/coupang_api_sync → repo 루트 data.js (CI 레이아웃)
        SCRIPT_DIR.parent / "data.js",            # 스크립트 상위 폴더
        SCRIPT_DIR / "data.js",                   # 스크립트와 같은 폴더
    ]
    for cand in candidates:
        if cand.exists():
            return cand.resolve()
    raise FileNotFoundError(
        "data.js를 찾지 못했습니다. --data 로 경로를 지정하세요. (예: --data work/altteulmarket-v39-prod/data.js)"
    )


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        prog="sync_prices.py",
        description="쿠팡 파트너스 Open API로 셀렉트마켓 data.js의 가격·품절·리뷰·배송 정보를 안전하게 제안·반영 (2회 연속 일치 검증)",
    )
    ap.add_argument("--data", default=None, help="입력 data.js (기본: 저장소 루트 data.js 또는 work/altteulmarket-v39-prod/data.js — 읽기 전용 참조)")
    ap.add_argument("--out", default=None, help="출력 data.js (기본: work/coupang_api_sync/out/data.js)")
    ap.add_argument("--in-place", action="store_true", help="입력 data.js를 원자적으로 제자리 갱신 (워크플로 전용)")
    ap.add_argument("--report-dir", default=None, help="리포트·상태 파일 저장 폴더 (기본: 스크립트 폴더)")
    ap.add_argument("--map", default=None, help="productId 매핑 파일 (기본: <report-dir>/coupang_product_map.json)")
    ap.add_argument("--pending", default=None, help="관측 대기 파일 (기본: <report-dir>/pending_observations.json)")
    ap.add_argument("--proposed", default=None, help="검증 통과 제안 파일 (기본: <report-dir>/proposed_updates.json)")
    ap.add_argument("--dry-run", action="store_true", help="네트워크 0회 · 파일 쓰기 없이 대상만 출력")
    ap.add_argument("--apply", action="store_true", help="proposed_updates.json의 ready 제안을 data.js에 반영 (없으면 관측·제안만)")
    ap.add_argument("--limit", type=int, default=None, help="순환 우선순위(미시도 → 가장 오래 전 시도) 상위 N종만 처리 (0 = 전체)")
    ap.add_argument(
        "--mirror-products",
        action="store_true",
        help="API 호출 없이 data.js → data/products.json 미러링만 수행하고 종료(단일화 점검·복구용)",
    )
    ap.add_argument("--codes", default=None, help="특정 상품 코드만 처리 (쉼표 구분, 예: 087,089)")
    ap.add_argument(
        "--min-interval",
        type=float,
        default=float(os.environ.get("COUPANG_MIN_INTERVAL_SEC", str(cc.DEFAULT_MIN_INTERVAL_SEC))),
        help=f"API 호출 최소 간격(초), 기본 {cc.DEFAULT_MIN_INTERVAL_SEC}",
    )
    ap.add_argument("--match-threshold", type=float, default=DEFAULT_MATCH_THRESHOLD, help="이름 유사도 채택 기준(기본 0.85)")
    ap.add_argument("--min-margin", type=float, default=DEFAULT_MIN_MARGIN, help="1등·2등 후보 유사도 최소 차이(기본 0.05)")
    ap.add_argument("--max-change-ratio", type=float, default=DEFAULT_MAX_CHANGE_RATIO, help="기존가 대비 이 배수 이상 변동은 보류 (기본 2.0, 0 = 비활성)")
    ap.add_argument("--timeout", type=float, default=cc.DEFAULT_TIMEOUT_SEC, help="요청 타임아웃(초)")
    ap.add_argument("--max-retries", type=int, default=cc.DEFAULT_MAX_RETRIES, help="5xx·네트워크 오류 재시도 횟수(기본 3)")
    ap.add_argument("--max-calls", type=int, default=None, help="이번 실행 최대 API 호출 수 (기본 제한 없음)")
    ap.add_argument("--sub-id", default=None, help="서브 아이디(채널). 기본은 COUPANG_PARTNER_ID 환경변수 사용")
    ap.add_argument("--today", default=None, help="기준일 YYYY-MM-DD 강제 (테스트용)")
    ap.add_argument(
        "--no-build",
        action="store_true",
        help="price-history 갱신 후 scripts/build.py 자동 재생성(/drops/ 등)을 건너뜀",
    )
    return ap.parse_args(argv)


def _print_dry_run(targets: Sequence[Mapping[str, Any]], total_products: int, today: str, data_path: Path) -> None:
    print(f"[coupang-sync] --dry-run · 네트워크 0회 · 파일 쓰기 없음 · 오늘(KST) {today}")
    print(f"[coupang-sync] data={data_path} · 전체 {total_products}종 · 대상 {len(targets)}종")
    for i, p in enumerate(targets, 1):
        print(
            f"  {i:>4}. #{p.get('code')} ({p.get('date')}) {int(p.get('price') or 0):,}원 · "
            f"품절={p.get('soldout')} · 빠른배송={p.get('rocket')} · {str(p.get('name') or '')[:44]}"
        )
    print(
        "[coupang-sync] dry-run 완료 — 실제 호출은 키 등록 후 `--limit 5`(관측·제안) → "
        "다음 실행에서 같은 값 재확인(2회 연속 일치) → `--apply` 순서로 진행하세요."
    )


def _print_final_summary(report: Mapping[str, Any]) -> None:
    s = report["summary"]
    print("[coupang-sync] ── 결과 요약 ─────────────────────────────")
    print(
        f"  대상 {s['targets_selected']}종 · API 호출 {s['api_calls']}회 · 검증 통과 {s['confirmed']}건 · "
        f"data.js 반영 {s['applied']}건"
    )
    print(
        f"  인하 {s['price_down']}건 · 인상 {s['price_up']}건 · 동일가 {s['price_same']}건 · "
        f"가격 외 갱신 {s['other_updated']}건"
    )
    print(
        f"  품절 전환 {s['soldout_new']}건 · 품절 해제 {s['soldout_cleared']}건 · "
        f"리뷰 갱신 {s['reviews_updated']}건 · 배송 표기 변경 {s['rocket_changed']}건"
    )
    print(
        f"  검증 대기(1/2) {s['pending']}건 (누적 {s['pending_saved']}종) · 보류 {s['held']}건 · "
        f"실패 {s['failed']}건 · 건너뜀 {s['skipped']}건 · 제휴 링크 변경 {s['links_changed']}건"
    )
    print(f"  모드={report['mode']} · data.js 기록={report['data_written']}")
    if report.get("stop_reason"):
        print(f"  중단 사유: {report['stop_reason']}")


def _write_reports(report_dir: Path, report: Mapping[str, Any]) -> None:
    report_dir = Path(report_dir)
    public_report = {k: v for k, v in report.items() if not str(k).startswith("_")}
    write_text_atomic(
        report_dir / REPORT_JSON_NAME,
        json.dumps(public_report, ensure_ascii=False, indent=2) + "\n",
    )
    write_text_atomic(report_dir / REPORT_MD_NAME, render_summary_md(public_report))


def main(
    argv: Optional[Sequence[str]] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
    transport: Optional[cc.Transport] = None,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
    utcnow: Optional[Callable[[], datetime]] = None,
    jitter_ratio: Optional[float] = None,
) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

    try:
        data_path = resolve_data_path(args.data)
    except FileNotFoundError as exc:
        print(f"[coupang-sync] 오류: {exc}", file=sys.stderr)
        return 2

    if args.in_place and args.out:
        print("[coupang-sync] 오류: --in-place 와 --out 은 함께 쓸 수 없습니다.", file=sys.stderr)
        return 2
    if args.in_place:
        out_path = data_path
    elif args.out:
        out_path = Path(args.out).expanduser().resolve()
        if out_path == data_path:
            print(
                "[coupang-sync] 오류: --out 이 입력 data.js와 같습니다. 제자리 갱신은 --in-place 를 명시하세요.",
                file=sys.stderr,
            )
            return 2
    else:
        out_path = DEFAULT_OUT_PATH

    report_dir = Path(args.report_dir).expanduser().resolve() if args.report_dir else DEFAULT_REPORT_DIR
    map_path = Path(args.map).expanduser().resolve() if args.map else report_dir / MAP_NAME
    pending_path = Path(args.pending).expanduser().resolve() if args.pending else report_dir / PENDING_NAME
    proposals_path = Path(args.proposed).expanduser().resolve() if args.proposed else report_dir / PROPOSED_NAME
    codes = parse_codes(args.codes)

    today = args.today or today_kst()
    try:
        datetime.strptime(today, "%Y-%m-%d")
    except ValueError:
        print(f"[coupang-sync] 오류: --today 형식이 잘못되었습니다: {today!r}", file=sys.stderr)
        return 2

    try:
        data, original_text = load_data_js(data_path)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"[coupang-sync] 오류: data.js를 읽지 못했습니다 — {exc}", file=sys.stderr)
        return 2

    products = data.get("products", [])
    if codes:
        known = {str(p.get("code")) for p in products}
        unknown = [c for c in codes if c not in known]
        if unknown:
            print(
                f"[coupang-sync] 오류: 존재하지 않는 상품 코드: {', '.join(unknown)}",
                file=sys.stderr,
            )
            return 2

    if args.mirror_products:
        # API 0회 · data.js 확정값을 data/products.json에 미러링하고 바뀌면 build.py로 정적 페이지 갱신.
        mpath = products_json_path_for(data_path)
        before = count_data_products_mismatches(data, mpath)
        res = mirror_data_to_products_json(data, mpath)
        print(
            f"[coupang-sync] 미러링 data.js → {mpath} · 갱신 {len(res['changed_codes'])}종 · "
            f"필드 {res['field_counts'] or {}} · 기록={res['written']}"
        )
        print(f"[coupang-sync] 미러링 전 불일치: {before} · 합계 {sum(before.values())}건")
        if not res["found"]:
            print(f"[coupang-sync] 경고: {mpath} 가 없습니다", file=sys.stderr)
        after = count_data_products_mismatches(data, mpath)
        print(f"[coupang-sync] 미러링 후 불일치: {after} · 합계 {sum(after.values())}건")
        if res["written"] and not args.no_build:
            build_res = run_site_build(data_path.parent)
            print(
                f"[coupang-sync] build.py 실행 "
                f"({'ok' if build_res.get('returncode') == 0 else '실패'}) · 갱신 {len(build_res.get('changed') or [])}개 파일"
                if build_res.get("ran") else f"[coupang-sync] build.py 건너뜀 — {build_res.get('reason')}"
            )
        return 0 if sum(after.values()) == 0 else 1

    rotation_path = report_dir / ROTATION_NAME
    rotation = load_rotation_state(rotation_path)

    targets = select_targets(products, args.limit, codes, rotation)

    if args.dry_run:
        _print_dry_run(targets, len(products), today, data_path)
        return 0

    env_map: Mapping[str, str] = os.environ if env is None else env
    creds = cc.credentials_from_env(env_map)
    if creds is None:
        print(cc.missing_credentials_guidance())
        return 0
    access_key, secret_key = creds
    sub_id = args.sub_id or cc.partner_id_from_env(env_map)

    cfg = SyncConfig(
        data_path=data_path,
        out_path=out_path,
        report_dir=report_dir,
        map_path=map_path,
        pending_path=pending_path,
        proposals_path=proposals_path,
        apply=bool(args.apply),
        in_place=bool(args.in_place),
        limit=args.limit,
        codes=codes,
        min_interval_sec=float(args.min_interval),
        match_threshold=float(args.match_threshold),
        min_margin=float(args.min_margin),
        max_change_ratio=float(args.max_change_ratio),
        timeout_sec=float(args.timeout),
        max_retries=int(args.max_retries),
        max_calls=args.max_calls,
        sub_id=sub_id,
        today=today,
        jitter_ratio=cc.DEFAULT_JITTER_RATIO if jitter_ratio is None else float(jitter_ratio),
    )

    print(
        f"[coupang-sync] data={data_path} · 전체 {len(products)}종 · 대상 {len(targets)}종 · 오늘(KST) {today}"
    )
    print(
        f"[coupang-sync] 인증: access-key={cc.mask_key(access_key)} · "
        f"secret-key={cc.mask_key(secret_key)}" + (f" · subId={sub_id}" if sub_id else "")
    )
    print(
        f"[coupang-sync] 모드: {'적용(--apply)' if cfg.apply else '관측·미리보기(data.js 미기록)'} · "
        f"호출 간격 {cfg.min_interval_sec}초 · 급변 가드 {cfg.max_change_ratio:g}배 · 2회 연속 일치 검증"
    )

    client = cc.CoupangClient(
        access_key,
        secret_key,
        sub_id=sub_id,
        min_interval_sec=cfg.min_interval_sec,
        max_calls=cfg.max_calls,
        max_retries=cfg.max_retries,
        timeout_sec=cfg.timeout_sec,
        transport=transport,
        sleep=sleep,
        monotonic=monotonic,
        utcnow=utcnow,
        jitter_ratio=cfg.jitter_ratio,
    )

    work_data = copy.deepcopy(data)
    product_map = load_product_map(map_path)
    pending = load_pending(pending_path)
    proposals = load_proposals(proposals_path)

    report = run_live_sync(
        cfg,
        client,
        data,
        work_data,
        targets,
        product_map,
        pending,
        proposals,
        today,
        log=print,
    )
    report["original_sha256"] = sha256_text(original_text)
    report["pending_path"] = str(pending_path)
    report["proposals_path"] = str(proposals_path)
    report["map_path"] = str(map_path)

    applied_codes = set(report.get("applied_codes") or [])
    # data.js를 기록할 때는 meta.dateCounts(·latestDate·latestCount)를 실제 날짜 분포에서 다시 계산한다.
    if cfg.apply and report["summary"]["applied"] > 0:
        recompute_meta_date_counts(work_data)
    errors = validate_output(data, work_data, allowed_changed_codes=applied_codes)
    if report["summary"].get("links_changed", 0):
        errors.append("제휴 링크가 변경된 상품이 있습니다")
    if errors:
        print("[coupang-sync] 내부 검증 실패 — data.js와 리포트를 기록하지 않았습니다:", file=sys.stderr)
        for err in errors[:30]:
            print(f"   - {err}", file=sys.stderr)
        return 1

    if cfg.apply and report["summary"]["applied"] > 0:
        out_text = dump_data_js(work_data)
        # --in-place 여도 동일하게 원자적 교체
        write_text_atomic(out_path, out_text)
        report["data_written"] = True
        report["output_sha256"] = sha256_text(out_text)
    else:
        report["data_written"] = False

    # v4.x: 레포 레이아웃(--in-place)에서는 data.js 기록 여부와 무관하게
    #   ① price-history 오늘 스냅샷 누적(반영된 상품이 있을 때만)
    #   ② data/products.json 미러링(data.js 확정값 → 단일화)
    #   ③ 변경이 있었으면 build.py로 /p/·/drops/·/vs/·/guide/ 정적 페이지 재생성
    if cfg.in_place and cfg.apply:
        hist_updated = False
        if report["data_written"]:
            hist_path = price_history_path_for(data_path)
            hist_res = record_price_history(
                hist_path,
                work_data,
                sorted(str(c) for c in applied_codes),
                today,
                updated_at=report.get("generated_at"),
            )
            report["price_history"] = hist_res
            hist_updated = bool(hist_res.get("updated"))
            if hist_updated:
                print(
                    f"[coupang-sync] price-history {today} 스냅샷 "
                    f"{'신규 생성' if hist_res.get('created_date') else '병합'}: "
                    f"{len(hist_res['codes'])}종 → {hist_path}"
                )
            else:
                print(f"[coupang-sync] price-history 미기록: {hist_res.get('reason')}")

        mpath = products_json_path_for(data_path)
        mirror_res = mirror_data_to_products_json(work_data, mpath)
        report["products_mirror"] = mirror_res
        mirror_written = bool(mirror_res.get("written"))
        if mirror_written:
            print(
                f"[coupang-sync] data/products.json 미러링: {len(mirror_res['changed_codes'])}종 · "
                f"필드 {mirror_res['field_counts']} → {mpath}"
            )
        elif mirror_res.get("found"):
            print("[coupang-sync] data/products.json 미러링: 변경 없음(이미 일치)")

        if hist_updated or mirror_written:
            if args.no_build:
                report["site_build"] = {"ran": False, "reason": "no_build_flag"}
            else:
                build_res = run_site_build(data_path.parent)
                report["site_build"] = build_res
                if build_res.get("ran"):
                    print(
                        f"[coupang-sync] build.py 재생성 완료 (exit {build_res['returncode']}) — "
                        f"갱신 {len(build_res.get('changed') or [])}개 파일"
                    )
                    if build_res["returncode"] != 0:
                        print("[coupang-sync] 경고: build.py 실패 — data.js·price-history는 이미 기록되었습니다")
                elif build_res.get("reason") not in ("build_script_missing",):
                    print(f"[coupang-sync] 경고: build.py 실행 건너뜀 — {build_res.get('reason')}")

    # 순환 선택 상태: 이번 회차에 시도한 종목의 마지막 시도 시각을 기록한다(미리보기 포함).
    if utcnow is not None:
        try:
            attempt_ts = utcnow().astimezone(KST).isoformat(timespec="seconds")
        except Exception:  # noqa: BLE001 — 테스트용 utcnow가 순진한 datetime을 돌려줄 때
            attempt_ts = datetime.now(KST).isoformat(timespec="seconds")
    else:
        attempt_ts = datetime.now(KST).isoformat(timespec="seconds")
    attempted = [str(c) for c in (report.get("attempted_codes") or [])]
    for c in attempted:
        rotation[c] = attempt_ts
    save_rotation_state(rotation_path, rotation, today)
    report["rotation"] = {
        "state_path": str(rotation_path),
        "attempted": len(attempted),
        "tracked": len(rotation),
        "attempted_at": attempt_ts,
    }

    # 관측 대기·제안·매핑은 관측이 이뤄진 모든 실행에서 저장한다 (미리보기 포함).
    save_product_map(map_path, product_map, today)
    save_pending(pending_path, pending, today)
    save_proposals(proposals_path, proposals, today)
    report["summary"]["pending_saved"] = len(pending)
    report["proposals_ready_after"] = sum(
        1 for p in proposals.values() if p.get("status") == "ready"
    )
    report["proposals_held_after"] = sum(
        1 for p in proposals.values() if p.get("status") == "held_review_required"
    )
    _write_reports(report_dir, report)
    _print_final_summary(report)
    # CI(in-place): build.py·미러링이 만든 경로 밖 파일까지 스테이징해 워크플로의 git pull --rebase 실패를 막는다.
    if cfg.in_place:
        stage_res = stage_worktree_changes(data_path.parent)
        if not stage_res.get("staged") and stage_res.get("reason") != "not_a_git_repo":
            print(
                f"[coupang-sync] 경고: 변경 스테이징 실패 — {stage_res.get('reason')} "
                f"{stage_res.get('stderr', '')}".rstrip()
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
