# 차단 화면 솔버 — solverkit 연결 안내

2026-12-11에 vulnforge의 검색 챌린지 솔버 스택 이식 키트(`solver-kit`)를 이 저장소에 반영하고,
headless 브라우저 검색 fallback 서비스(`src/llm_batch/browser_search/`)의 차단 지점에 기본 off로
연결했다. 키트 원본·출처 매핑은 `src/solverkit/NOTICE.md`와 `src/solverkit/UPSTREAM_KIT_README.md`
(키트 저장소의 README.md 사본), 실험실 검증 근거는 vulnforge `works/2026-12-11/report-solver-kit.md`에 있다.

## 접점 판정 (2026-12-11 조사)

- 파이프라인: 게시글 JSONL 입력 → `expert_main` → Orchestrator/전문가 협업 → 공개 판정·대시보드 기록.
  검색과 fetch는 MCP bridge를 거쳐 검색 shard(SearXNG·Crawl4AI·browser-search)로 나간다.
- 차단 관측 Evidence: `browser_search/server.py`에 이미 Google 차단 마커(`GOOGLE_BLOCK_MARKERS`:
  `/sorry/`, "detected unusual traffic", captcha/recaptcha 계열)와 Naver 차단 마커("자동입력 방지",
  "보안 확인", "비정상적인 접근", captcha.naver.com, nid 로그인 리다이렉트) 감지가 있고, 관측 시
  제공자 쿨다운(`BROWSER_SEARCH_BLOCK_COOLDOWN_SEC`, 기본 7200초)만큼 해당 경로를 멈춘다.
  즉 "차단을 발견하지만 처리 수단이 없는" 지점이 정확히 여기였다 — 솔버 체인이 이 슬롯에 들어간다.
- 구성 문서도 같은 고증을 남긴다: `docs/warp_sharding.md`의 MCP_SEARCH_ENGINES 주석("CAPTCHA가 심한
  startpage/duckduckgo/brave는 계속 제외한다").
- 기존 원장(`src/llm_batch/ledger/`)은 공개 결정 commit·복구 WAL·호출 원장 등 엄격한 스키마의 도메인
  원장이지 VLM 호출 비용 장부가 아니다 — 키트 장부 규약과 별도 영역으로 판단해 디렉터리를 분리했다(아래 「장부」).
- 배치 큐: 이 서비스는 요청·응답형이고, 분석 파이프라인은 이미 자체 병렬도·체크포인트·재개 규율을 갖는다.
  큐 모드의 멱등 재개가 맞물릴 파이프라인 단계가 없어 미연결이다(「향후 확장 지점」).

## 붙인 것

- `src/solverkit/` — 키트 통째로 vendoring(자기완결, 표준 라이브러리만, 호스트 코드 import 없음).
  키트 디렉터리 내부는 수정하지 않는다(업스트림 갱신 시 교체 대비).
- `src/llm_batch/browser_search/solver_bridge.py` — 키트와 이 서비스 사이의 유일한 연결 점:
  설정 읽기(`SOLVERKIT_*` + 호스트별 두 변수), 페이지 표면 사전 검사, 프로바이더·장부 조립,
  해결 루프 1회 호출, 결과 정규화(`normalized_block`/`block_path`), 예외 격리(절대 밖으로 던지지 않음).
- `browser_search/server.py` 배선 — 차단이 관측된 Playwright 계열 경로 3곳(cloak·playwright·naver)
  에서 차단 확정(쿨다운 marking) 전에 브리지를 한 번 호출한다. 통과하면 결과 재추출을 계속하고,
  통과하지 못하면 기존 차단 동작이 그대로 실행된다. 개입했을 때만 `/search` 응답에 `solver` 요약 키가
  추가되고, `healthz`에 `solver` 설정 요약이 상시 노출된다.
- purpose 전달: `/search` 요청의 `purpose`가 `_perform_search`→제공자 함수→브리지를 타고 이어져
  장부의 aid/purpose에 실린다(키트 규약 `<용도>:<항목 id>`의 용도 쪽).
- `docker-compose.yml`의 browser-search 서비스에 `SOLVERKIT_*`·`BROWSER_SEARCH_SOLVER_*` passthrough
  (기본값은 전부 off·키트 기본).

## 안 붙인 것과 이유

- ucd(셀레니움) 경로: 페이지 표면이 키트 `PageHost` 계약(스크린샷/DOM/프레임/마우스·키보드)과 달라
  래퍼 어댑터가 필요하다. 기본 제공자 순서(`cloak,naver`)에도 없고 Google 직접 경로라 우선순위가 낮다 —
  미배선 상태를 소스 검사 시험으로 고정해 두었다.
- 배치 큐 모드(`solverkit/queue.py`): 위 접점 판정 참조. 요청 중 인라인 1회 시도면 충분하고,
  멱등 큐가 필요해질 독립 배치 단계가 아직 없다.
- 행동기(클릭·입력): 키트 액션 화이트리스트(`SOLVERKIT_ACTIONS`)에 `actor_*` 토큰을 넣기 전에는
  구조 단계(capture/classify/retry/record/escalate)만 돈다 — 기본 off 유지. 대상 사이트 상호작용
  자동화라는 보안 성격 때문에 켤지는 운영 판단으로 남겼다.
- 세션 재사용·게이트 영속화(`solverkit/persist.py`): 키트가 제공하는 기능이나 이 서비스의 무상태
  제공자 순환 구조와 바로 맞물리지 않는다 — 향후 지점.

## 켜는 방법

마스터 스위치 외에는 다 선택이다. 기본값(전부 off)에서는 기존 동작·응답 모양이 바이트 단위로 그대로다.

```powershell
# 로컬 실행 예 — OpenAI 호환 엔드포인트(vLLM 등)를 분류 프로바이더로 쓰는 경우
$env:SOLVERKIT_SOLVER_ENABLED = "1"
$env:SOLVERKIT_LLM_BASE_URL   = "http://localhost:8000/v1"
$env:SOLVERKIT_LLM_MODEL      = "<서버가 제공하는 모델명>"
$env:SOLVERKIT_VISION         = "1"   # 텍스트 전용 백엔드는 0(DOM 휴리스틱/PENDING 저하 경로)
$env:SOLVERKIT_LEDGER_DIR     = "out/solver-ledger"   # 선택 — 장부 JSONL
python -m llm_batch.browser_search.server
```

| 변수 | 기본값 | 의미 |
| --- | --- | --- |
| `SOLVERKIT_SOLVER_ENABLED` | `false` | 솔버 전체 스위치(마스터). 레거시 별칭 `BROWSER_SOLVER_ENABLED` 인정 |
| `SOLVERKIT_LLM_BASE_URL` / `SOLVERKIT_LLM_MODEL` / `SOLVERKIT_LLM_API_KEY` | (빈 값) | 분류 프로바이더 — OpenAI 호환. 하드코딩 없음 |
| `SOLVERKIT_VISION` | `true` | 비전 가능 여부. false면 이미지 없이 DOM 휴리스틱→불확실 시 즉시 PENDING |
| `SOLVERKIT_SOLVER_BUDGET_S` | `20` | 차단 화면 1건당 해결 예산(초). **mcp-bridge 호출 시간초과(45초)보다 충분히 낮게** |
| `SOLVERKIT_ACTIONS` | 구조 5종 | 액션 화이트리스트. `actor_checkbox`/`actor_grid`/`actor_text`를 넣어야 클릭·입력 실행 |
| `SOLVERKIT_LEDGER_DIR` | (없음=끔) | 장부 JSONL 디렉터리(`attempts.jsonl`/`vlm_calls.jsonl`) |
| `BROWSER_SEARCH_SOLVER_ENGINES` | `google,naver` | 엔진별 개입 범위(쉼표 구분) — 호스트별 추가 변수 |
| `BROWSER_SEARCH_SOLVER_CAPTCHA_SELECTOR` | (빈 값=키트 기본) | 챌린지 위젯 CSS 셀렉터 재지정 — 호스트별 추가 변수 |

나머지 키트 변수(타임아웃·출력 예산·동시성·재시도·프로파일·웜업·타일 임계 등)는
`src/solverkit/UPSTREAM_KIT_README.md`의 환경별 설정표를 그대로 따른다. 키는 컨테이너에 넣을 때
compose passthrough 목록에 있으면 환경 파일·실행 셸에서 그냥 주면 된다.

동작 요점:

- 차단 관측 → 브리지 호출 → 체인이 감지·캡처·분류 후 유형에 따라 재시도 1회 또는 에스컬레이션.
  통과(`cleared`)하면 같은 페이지에서 결과 재추출, 아니면 기존 쿨다운·blocked 표시.
- 헬스체크 게이트: 프로바이더가 설정돼 있으면 해결 루프 진입 전 엔드포인트를 짧게 확인한다.
  실패하면 예산을 태우지 않고 즉시 PENDING(`vlm_unavailable`) — 기존 차단 동작으로 복귀.
- 무한 재시도 방지 5중 계약은 키트가 보장한다(예산 페이서·max_rounds·헬스게이트·벤더 제한 에스컬레이션·
  오디오 즉시 미지원). 이 연결은 시도당 루프 1회이며 재시도 루프를 따로 만들지 않는다.
- 응답 예(개입 시): `solver: {attempted, cleared, category, normalized_block, block_path, solver, gate, error}`.
  `category`는 인시던트 block_type(`captcha_solved`/`captcha_failed`/`captcha_pending`/…),
  `normalized_block`은 교차 길 공통 축(`google_captcha`/`other`…), `block_path`는 `browser`.

## 장부

`SOLVERKIT_LEDGER_DIR`를 지정하면 키트 장부 규약(JSONL)으로 남는다:

- `attempts.jsonl` — 시도 1건당 1행. 필수 필드 `ts_utc·aid·mode·outcome·rounds·timeline·duration_s`에
  이 연결의 확장으로 `initial·vlm_type·degraded·category`가 붙는다. `aid`는
  `browser-search-<purpose>-<engine>-<난수>` 형식이라 요청 purpose와 엔진을 역탐색할 수 있다.
- `vlm_calls.jsonl` — 분류 호출 1건당 1행. 랩 규약 그대로
  (`ts_utc·purpose·model·prompt_tokens·completion_tokens·reasoning_tokens·latency_s·finish_reason·
  content_chars·content_source`, 실패는 `error` 필드).

기존 `llm_batch/ledger/`(공개 결정·복구 원장)를 재사용하지 않은 이유: 그 원장은 커밋 권한·스키마 검증을
갖은 도메인 상태 기계이고, 여기 남기는 것은 VLM 호출 비용·시도 관찰 기록이라 소비 방식이 다르다.
콘테이너 안에서 쓰려면 디렉터리를 볼륨으로 마운트하는 것이 운영 절차다(현재 compose에 볼륨 없음 —
설정 시 컨테이너 재생성 시 유실).

## 롤백

1. 설정 롤백(기본): `SOLVERKIT_SOLVER_ENABLED=0`(또는 변수 제거) 후 재시작 — 코드 변경 없이
   접목 이전 동작·응답으로 돌아간다. 이미 켠 행동을 끄려면 `SOLVERKIT_ACTIONS`에서 `actor_*` 토큰만 제거하면 된다.
2. 코드 롤백: 연결 커밋들(solver_bridge·server 배선·compose·문서·시험)을 통째로 되돌리면 된다.
   `src/solverkit/`은 누구도 import하지 않는 상태로 남아도 무해하고, 완전 제거하려면 디렉터리 삭제 +
   `server.py`의 브리지 import·호출 3곳 + compose 환경 변수 행을 함께 치우면 된다(이 문서는 그 절차의 기록).

## 시험

- `tests/test_browser_search_solver_bridge.py` — 19건(브라우저·네트워크 없음, 키트 StubPage·스텁 전송):
  기본 off 무개입(페이지 reload 0회), 엔진 허용목록, 페이지 표면 저하, 통과(cleared)+정규화,
  실패(captcha_failed), 헬스게이트 PENDING(전송 0회), 체인 예외 격리, 셀렉터 재지정 배선,
  장부 행 검증(시도 행 필수 7필드+확장, VLM 호출 랩 규약 필드), 서버 배선 소스 검사(3경로 배선·ucd 미배선·
  응답 헬퍼 조건·purpose 전달·healthz 노출).
- 실행: 저장소 루트에서 `python -m pytest tests/test_browser_search_solver_bridge.py`(설치 환경 기준).
  기존 스위트 실행 결과는 워크스페이스 보고서 `works/2026-12-11/report-parser-graft.md`(vulnforge)에 기록했다.

## 향후 확장 지점

- ucd(셀레니움) 경로 연결: `host.PageHost` 표를 만족하는 Selenium 래퍼 작성(키트
  `adapters/playwright_page.py`가 예제). 필요 신호는 `PROVIDER_ORDER`에 ucd를 넣는 운영 결정과 함께 온다.
- 세션 재사용(웜 세션): 키트 `persist.SessionLedger`의 인덱스 기록·조회까지만 제공되고 교차 프로세스
  로드는 미배치 — 쿨다운과 세션 만료를 함께 보는 설계가 필요하다.
- 배치 큐 모드: shard 복구·대량 재시도 같은 독립 배치 단계가 생길 때 `solverkit/queue.py`(멱등 상태 파일)
  연결을 검토한다. 현재 인라인 1회 시도로는 재시도 규율이 이미 닫혀 있다.
- 게이트 영속화·차단 통계 대시보드화: `normalized_block`/`block_path` 축을 대시보드 이력에 합칠지 여부.
- 장부 볼륨 마운트와 집계 도구: `ledger_stats.py` 계열 스크립트는 vulnforge 측 자산이다 — 이 저장소에서
  쓰게 되면 장부 디렉터리 규약을 그대로 공유한다.

## 참고

- 연결 코드: `src/llm_batch/browser_search/solver_bridge.py`, `src/llm_batch/browser_search/server.py`
- 키트: `src/solverkit/`(원본 출처 `src/solverkit/NOTICE.md`, 설정표 `src/solverkit/UPSTREAM_KIT_README.md`)
- 운영 안내: [검색·WARP 운영 안내](../warp_sharding.md)의 브라우저 검색 설정
- 작업 보고서: vulnforge 워크스페이스 `works/2026-12-11/report-parser-graft.md`(접점 판정 근거·시험 수치·커밋 목록)
