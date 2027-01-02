# 🔌 쿠팡 Open API 자동 가격 갱신 — 설치 3단계 가이드

셀렉트마켓 `data.js`의 **가격 · 빠른배송 · 품절 · 리뷰**를 **매 2시간마다(하루 12회 × 100종 = 최대 1,200종/일 · UTC `0 */2 * * *` → KST 01:00·03:00·05:00 … 23:00, 기존 06:00 KST 1회에서 확대)** 자동으로 확인합니다.
→ 1,020종 전체가 **매일 한 바퀴** 돕니다(UTC `0 */2 * * *`). 회당 100종·약 2분 45초라 쿠팡 API·GitHub Actions 무료 한도 모두 여유롭습니다.
핵심 원칙은 하나입니다 — **한 번 관측했다고 바로 바꾸지 않습니다.**
같은 값이 **2회 연속** 관측돼야 `proposed_updates.json`에 제안이 생기고, `--apply`일 때만 `data.js`에 반영합니다.

> 설치 위치: `repos/altteulmarket.github.io/scripts/coupang_api_sync/` · 워크플로 `.github/workflows/coupang-api-sync.yml`

---

## 30초 요약 — 3단계

### 1단계. GitHub Secrets 3개 넣기
리포지토리 → **Settings → Secrets and variables → Actions → New repository secret**

| Secret 이름 | 필수 | 값 |
|---|---|---|
| `COUPANG_ACCESS_KEY` | ✅ 필수 | 쿠팡 파트너스 → 도구(Tools) → 파트너스 API 에서 발급한 Access Key |
| `COUPANG_SECRET_KEY` | ✅ 필수 | 같은 화면의 Secret Key |
| `COUPANG_PARTNER_ID` | ⬜ 선택 | 파트너스 ID(예: `AF…`). 있으면 검색 요청에 `subId`로 붙습니다 |

> 키 값은 채팅·파일·커밋에 절대 붙여넣지 마세요. Secrets 입력칸에만 넣으면 됩니다.
> 스크립트는 로그·예외·리포트에 키 원문을 절대 출력하지 않고 `****마지막4자리`로만 마스킹합니다.

### 2단계. 파일 설치 (아직 안 함)
리브랜드 빌드가 준비되면 아래 두 개만 복사합니다.

| 여기(초안) | 리포지토리 설치 위치 |
|---|---|
| `work/coupang_api_sync/` 폴더 전체 | `scripts/coupang_api_sync/` |
| `work/coupang_api_sync/coupang-api-sync.yml` | `.github/workflows/coupang-api-sync.yml` |

`data.js`는 리포지토리 루트(`data.js`)에 있다고 가정합니다. 경로가 다르면 워크플로의 `DATA_JS_PATH`만 바꾸면 됩니다.

### 3단계. 테스트 → 실행 (초간단 4줄)
```bash
# ① 네트워크 0회 · 파일 쓰기 0 — 대상만 확인
python3 scripts/coupang_api_sync/sync_prices.py --limit 5 --dry-run

# ② 단위 테스트 (가짜 응답 mock, 네트워크 0회 — 141개 테스트 전부 PASS)
python3 scripts/coupang_api_sync/test_sync.py

# ③ 키 넣고 첫 관측 (data.js는 아직 안 바뀜 → pending 1/2 저장)
COUPANG_ACCESS_KEY=... COUPANG_SECRET_KEY=... \
  python3 scripts/coupang_api_sync/sync_prices.py --limit 5

# ④ 같은 값이 다시 관측되면 2/2 통과 → 제안 ready → 이제 반영
COUPANG_ACCESS_KEY=... COUPANG_SECRET_KEY=... \
  python3 scripts/coupang_api_sync/sync_prices.py --apply --limit 5
```
GitHub에서는 **Actions → Coupang API Price Sync → Run workflow** 를 누르면 매일 자동 실행과 같은 일이 일어납니다.
(Secrets가 없으면 그냥 초록색으로 "건너뜀"만 표시하고 끝납니다.)
수동 실행의 `limit`은 **초기 운영 권장 50~100종**입니다(기본값 100). API 한도·차단 신호를 보며 안전하게 늘린 뒤 `0`(전체 1,000종)으로 올리세요.

---

## 왜 2회 연속 일치인가요? — 실측으로 확인된 제약

`@juns2`의 실호출 검증(HTTP 200 46/46, 매칭 20/30, 단위 테스트 25/25 PASS)에서 아래 두 가지가 확인됐습니다.

1. **`products/search` 응답에는 재고(품절) 필드가 없습니다.**
   → 품절은 응답에 명시적 필드(`isSoldOut`·`stockStatus` 등)가 있을 때만 반영하고, 없으면 **추정하지 않고 기존 값을 보존**합니다.
   → 리뷰 수도 마찬가지로 응답에 필드가 있을 때만 반영합니다.
2. **호출 시점·옵션에 따라 가격이 달라질 수 있습니다.**
   → 1회 관측값은 `pending_observations.json`에만 저장(대기 1/2)하고,
   → 다음 실행에서 **가격·빠른배송·품절·리뷰·productId가 모두 같은 값**으로 다시 관측돼야 `proposed_updates.json`에 `ready` 제안이 생깁니다.
   → 기존 `data.js` 가격 대비 **2배 이상(또는 1/2 이하)** 변동은 **자동 반영 보류**(`status: held_review_required`)로만 기록합니다.
3. **동일가 1회 확인 예외 (2027-01-02)** — 핀으로 고정한 `productId`가 검색 결과에서 정확히 일치(`product_id`)했고, 가격·빠른배송·품절·리뷰가 지금 `data.js` 값과 하나도 다르지 않으면(바뀐 값 없음) 2회를 기다리지 않고 **기준일(`date`·`meta` 날짜)만 오늘로** 갱신합니다. 가격 인하·인상과 빠른배송·품절·리뷰 변동, 이름 유사도(`name_fuzzy`) 매칭은 기존 2회 연속 일치 규칙 그대로입니다.

### 상태 흐름 한눈에
```
1회차 관측  →  pending_observations.json  (검증 대기 1/2)        → data.js 그대로
2회차 관측  →  값이 같으면  proposed_updates.json "ready" (2/2)   → data.js 그대로 (미리보기)
              값이 다르면  pending 리셋(새 값으로 1/2)
--apply     →  ready 제안만 data.js에 원자적 반영 → 제안 상태 "applied"
              (급변 2배 이상이면 ready 대신 held_review_required — 자동 반영 안 함)
```

---

## 무엇을 바꾸고, 무엇을 절대 안 바꾸나

| 항목 | 처리 |
|---|---|
| `price` | 2회 연속 일치 + 급변 가드 통과 시에만 갱신 |
| `date` | 확정된 상품만 오늘(KST) 날짜로 갱신, `meta`의 `M월 D일 기준`도 함께 |
| `rocket` / `meta` 배송 토큰 | 응답 `isRocket` 기준으로 갱신. 표기는 **`빠른배송`**으로 통일(옛 표기는 자동 치환) |
| `soldout` / `reviews` | 응답에 명시적 필드가 있을 때만. 없으면 기존 값 유지(추정 금지) |
| `link` (`link.coupang.com/...`) | **절대 수정하지 않음.** 기록 전 검증에서 링크가 1개라도 달라지면 쓰기를 중단 |
| 상품명·이미지·설명·카테고리 등 | 건드리지 않음 |
| 매칭이 모호할 때 | 브랜드 불일치 · 유사도 미달 · 후보 2개 이상 · 저장된 `productId`가 검색 결과에 없음 → **전부 보존** |

---

## 명령어 한눈에

| 명령 | 네트워크 | 파일 쓰기 | 설명 |
|---|---|---|---|
| `sync_prices.py --limit 5 --dry-run` | 0회 | 없음 | 대상 5종만 출력 (가장 오래된 기준일 순) |
| `sync_prices.py --dry-run --codes 087,089` | 0회 | 없음 | 특정 상품 코드만 확인 |
| `sync_prices.py --limit 5` | 호출 | 상태·리포트만 | 관측 → 대기/제안 파일 갱신, **data.js 미기록** |
| `sync_prices.py --apply --limit 5` | 호출 | `out/data.js` + 상태·리포트 | ready 제안을 `out/data.js`에 반영 |
| `sync_prices.py --apply --in-place` | 호출 | 입력 `data.js` 원자적 교체 | 워크플로용 |
| `test_sync.py` | 0회 | 없음 | mock 단위 테스트 |

주요 옵션: `--data`(기본: 저장소 루트 `data.js` 또는 `work/altteulmarket-v39-prod/data.js`, 읽기 전용 참조) · `--out`(기본 `work/coupang_api_sync/out/data.js`) · `--report-dir` · `--min-interval`(기본 1.5초) · `--max-change-ratio`(기본 2.0, 0이면 끔) · `--match-threshold`(기본 0.85) · `--max-calls`

---

## 산출 파일

| 파일 | 내용 |
|---|---|
| `diff_report.json` | 이번 실행의 모든 레코드(상태·사유·기존/제안 값) + `summary` (인하·인상·품절·대기·보류·실패·반영 건수) |
| `price_changes_summary.md` | 사람이 읽는 요약 표 (Actions 요약에도 그대로 올라감) |
| `proposed_updates.json` | **검증 통과 제안(ready)·보류(held_review_required)·반영됨(applied)** 목록 |
| `pending_observations.json` | 직전 관측 스냅샷(검증 1/2). 다음 실행과 비교하는 기준값 |
| `coupang_product_map.json` | code → `productId` 매칭표. 한 번 맞춘 상품은 이후 `productId`로만 대조 |
| `out/data.js` | `--apply` 결과물 (기본 출력 경로, 입력 파일은 안 건드림) |

`--report-dir`을 바꾸면 위 상태 파일들이 그 폴더에 함께 저장됩니다. 워크플로는 이 폴더를 리포트와 함께 커밋하므로 다음 날 실행이 어제 관측을 기억합니다.

`--apply --in-place` 로 2회 연속 일치(2/2) 검증을 통과한 가격이 `data.js`에 실제 반영되면, `data/price-history.json`의 오늘(KST) 스냅샷에도 그 상품들만 append/update하고 `scripts/build.py`를 실행해 `/drops/` 등을 다시 그립니다(`--no-build`로 끄기 · 과거 스냅샷·기존 스키마 무수정 · 보류·미달·대기 상품은 미기록). 이때 워크플로 커밋 단계가 `data/price-history.json`과 `drops/index.html`도 `git add` 해야 변경이 실서비스에 올라갑니다.

---

## 안전장치 요약

- **레이트 리밋**: 기본 1.5초 간격(분당 40회 이하 — 문서상 검색 상한 50회/분보다 보수적) · `--min-interval`로 조절
- **5xx·네트워크 오류**: 지수 백오프 2s → 4s → 8s(±10% 지터), 최대 3회 재시도
- **HTTP 429 / 403**: 재시도 없이 **즉시 회로 차단**, 남은 대상은 건너뜀(24시간 뒤 재시도 권장)
- **HTTP 401**: 키 오류/만료/서명 불일치 — 429/403과 동일하게 재시도 없이 **즉시 회로 차단**, 남은 대상은 건너뜀(Secrets·서버 시계 확인)
- **응답 모호**: 가격 없음·0 이하, 후보 2개 이상, 유사도 미달 → 기존 값 보존
- **급변 가드**: 기존가 대비 2배 이상 또는 1/2 이하 → `held_review_required` (수동 확인 전까지 반영 안 함)
- **기록 전 검증**: 상품 수·순서·링크 동일, 양의 정수 가격, 금지 배송 표기 0건, 반영 대상 외 상품 무변경 → 하나라도 실패하면 쓰기 중단
- **키 마스킹**: 로그·예외·리포트에 키 원문 없음. Authorization 헤더/서명도 로그에 남기지 않음
- **원자적 쓰기**: 같은 폴더 임시 파일 → `os.replace` (중간에 끊겨도 원본 유지)
- **입력 보호**: 기본 출력은 `out/data.js`. 입력 `data.js` 제자리 갱신은 `--in-place` 없이는 거부

---

## 자주 겪는 상황

| 증상 | 원인 / 대처 |
|---|---|
| Secrets를 안 넣었는데 워크플로가 성공으로 끝남 | 의도된 동작. "Check Coupang Secrets" 단계가 `present=false`를 내고 나머지는 건너뜁니다. |
| 첫 실행 후 `data.js`가 그대로다 | 정상입니다. 1회차는 대기(1/2)만 저장합니다. 같은 값이 다음 실행에서 다시 관측돼야 제안이 됩니다. |
| `HTTP 401` | Access/Secret 키 오류 또는 서버 시계 불일치. 429/403처럼 즉시 멈추고 이후 상품은 호출하지 않습니다. Secrets 값을 다시 확인하세요. |
| `HTTP 429` / `403` | 과다 호출(정지) 신호. 자동으로 멈춥니다. 24시간 쉬고 `--min-interval`을 늘려 재시도하세요. |
| 가격이 2배가 됐는데 반영이 안 됨 | 급변 가드에 걸린 것입니다. `proposed_updates.json`에서 `held_review_required` 항목을 확인하세요. |
| 잘못 반영됐다 | `git revert`로 되돌리고 `proposed_updates.json`의 해당 항목을 지우세요. |
| 상품 검색이 자꾸 엉뚱한 걸 고른다 | `coupang_product_map.json`의 해당 코드에 `keyword`(검색어)를 직접 넣으면 다음 실행부터 그 검색어를 씁니다. |

---

## 보안 메모

- 키는 오직 환경변수 / GitHub Secrets로만 전달됩니다. 코드·리포트·로그 어디에도 저장하지 않습니다.
- 리포트와 상태 파일에는 상품 코드·이름·가격만 있고 키·토큰·서명은 없습니다.
- 쿠팡 파트너스 규정상 사이트 문구에 `로켓` 등 오인 표현을 쓰지 않습니다 — 스크립트가 만드는 모든 배송 표기는 `빠른배송`으로 통일하며, 출력 검증에서 금지 표기가 0건인지 확인합니다.
