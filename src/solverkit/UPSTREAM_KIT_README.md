# solver-kit — 검색 챌린지 솔버 스택 이식 키트

vulnforge의 검색 브라우저 솔버 스택(감지 -> 캡처 -> 분류 -> 재시도 -> 기록 -> 에스컬레이션)을
**다른 저장소·프로젝트에 그대로 접목**하기 위한 자기완결 키트다. 표준 라이브러리만으로 돌아가고
호스트 저장소 코드를 import하지 않는다 — `solverkit/` 디렉터리 통째로 들고가면 된다.

- 조성일: 2026-12-11. 출처 매핑 상세: `works/2026-12-11/report-solver-kit.md`
- 검증 근거(실험 실측·시험 수치): 아래 「검증 근거」 절
- 설계 원칙: 엔드포인트·모델·임계값 하드코딩 0개, 클릭 권한 기본 off, 무한 재시도 불가

## 모듈 지도

| 모듈 | 책임 | 원본 출처(읽기 전용) |
|---|---|---|
| `host` | 호스트 계약(스크린샷/DOM/페이지 동작/예산/설정) + 스텁 | 원본이 Duck-typing으로 요구하는 표면의 명문화 |
| `detect` | 차단 감지 규칙(URL·위젯·문구) | `services/search_browser/app.py`(block_reason 계열) |
| `classify` | 설정 주입형 모델 프로바이더(기본 OpenAI 호환) | `services/search_browser/solver.py` + 랩 `vlm_client.py` |
| `profiles` | 행동 프로파일·웜업 티어·환경 오버라이드 | `services/search_browser/solver_profiles.py` + 랩 `profiles.py` |
| `motion` | 속도 곡선 모션·가변 대기·휴먼 클릭·웜업 모션 | `services/search_browser/actor.py` 모션 계열 |
| `pixels` | 체크박스 픽셀 폴백(PNG 디코딩+평탄 각형 탐색) | `actor.py` 픽셀 블록(CaptchaKraken 파생) |
| `actions` | 유형별 행동(체크박스 체인·격자 제출·문구 입력)+벤더 판정 | `actor.py` 행동/판정 계열 |
| `tiles` | 격자 타일 선택(배너 가드·교차검증·임계·신선도·폴백) | `services/search_browser/tile_select.py` |
| `policy` | 예산 페이서·에스컬레이션 상태·액션 화이트리스트·헬스 게이트 | `solver_profiles.py` + `solver.py` 정책 계층 |
| `chain` | 해결 루프 전체 | `services/search_browser/solver.py`(solve_challenge) |
| `persist` | 게이트 상태 영속화(SQLite WAL)+세션 인덱스(JSON) | `services/search_bridge/gate_store.py` + `solver_sessions.py` |
| `normalize` | 분류 정규화 매핑 표 | 포렌식 3사본(`forensics.py` 공통 매핑) |
| `ledger` | 장부 기록 형식(attempts/vlm_calls JSONL)+집계 | 랩 `records/` 규약(`ledger_stats.py` 호환) |
| `queue` | 배치 큐/오프라인 모드(동시 워커·멱등 기록) | 요구 확장(2026-12-11) + 랩 장부 규율 |

## 5분 설치

1. `solverkit/` 디렉터리를 대상 저장소 어디든 복사한다(예: `src/solverkit/` 또는 최상위).
   패키징 설치를 원하면 이 디렉터리에서 `pip install -e .~BT ~(`pyproject.toml` 포함, 필수 의존성 0).
2. 선택 의존성은 필요할 때만: 행동기를 실브라우저에 붙이려면 `pip install playwright`,
   자체 HTTP 전송을 쓰려면 `pip install httpx`(전송은 주입 지점이 이미 열려 있다).
3. 최소 연결(브라우저 없는 체인 호출 — 호스트 페이지 객체만 준비되면 됩니다):

```python
from solverkit.chain import SolverSettings, solve_challenge
from solverkit.detect import probe_page
from solverkit.classify import OpenAICompatProvider, ProviderConfig

settings = SolverSettings.from_env()            # 환경 변수 표 참조 — 기본은 전부 off
provider = OpenAICompatProvider(settings.provider)
outcome = solve_challenge(
    page,                                       # 호스트 페이지(host.PageHost 표)
    probe=lambda status: probe_page(page, "google", http_status=status),
    captcha_selector="form#captcha-form, #recaptcha",
    settings=settings, provider=provider,
    deadline=None,                              # 호스트 시간 계약이 있으면 주입
)
if outcome.cleared:
    ...  # 결과 재추출
else:
    ...  # outcome.category로 인시던트 기록(captcha_solved/failed/pending/audio_unsupported)
```

4. 시험(브라우저 없음, 모의 스크린샷·스텁 응답): 이 디렉터리에서 `python -m pytest`.
   현재 114건 통과 + 선택적 e2e 2건(기본 skip, `-m e2e`로만 실행).

## 호스트 연동 체크리스트

- [ ] **페이지 표면**: `host.PageHost` 표(스크린샷·DOM 조회·goto/reload·키보드·마우스·프레임)를
      만족하는 객체를 제공한다. 플레이라이트 페이지는 그대로 통과하고, 다른 드라이버는
      `adapters/playwright_page.py` 예제처럼 래핑한다. 없는 표면은 해당 경로가 저하된다
      (`on/off` 없으면 벤더 판정 관찰 생략, 컨텍스트 탭 없으면 웜업 스킵).
- [ ] **예산 계약**: 호스트의 시간 계약(남은 초)을 `BudgetContract`/`deadline`으로 주입한다.
      미주입 시 프로바이더 타임아웃만 적용된다 — 내부 기본값은 예시일 뿐이다.
- [ ] **행동기(클릭) 권한**: 기본 off. `SOLVERKIT_ACTIONS`에 `actor_checkbox`/`actor_grid`/
      `actor_text`를 명시해야 클릭·입력이 실행된다. 구조 단계만 켜면 포인터도 움직이지 않는다.
- [ ] **프로바이더**: 베이스 URL·모델명·(선택) API 키·타임아웃·출력 예산·동시성·재시도/백오프·
      **비전 가능 여부 플래그**(`SOLVERKIT_VISION`)를 결정한다. 비전 미지원 백엔드는 아래
      「비전 미지원 저하」 참고 — 크래시·예산 소진 없이 DOM 휴리스틱 또는 즉시 PENDING으로 간다.
- [ ] **장부(선택)**: `SOLVERKIT_LEDGER_DIR` 지정 시 시도·VLM 호출이 랩 규약 JSONL로 남는다.
- [ ] **영속화(선택)**: 게이트 상태(`persist.GateStore`)와 세션 인덱스(`SessionLedger`,
      `SOLVERKIT_PERSIST_SESSION=1`)는 호스트가 켤 때만 요청 경로에서 호출된다.
- [ ] **무한 재시도 방지 계약 확인**: 예산 페이서 + `max_rounds` + 헬스체크 게이트 + 벤더 제한
      (429) 에스컬레이션 + 큐 상태 파일의 완료 표시. 네 겹 중 하나라도 꺼지면 안 된다.

## 환경별 설정표

키트 접두(`SOLVERKIT_`)가 우선이고, 없으면 레거시 별칭(열 번호)을 쓴다. 비어 있는 문자열은
"미설정"으로 취급한다. 기본값은 안전측(전부 off·관대한 타임아웃)이다.

| 키트 변수 | 레거시 별칭 | 기본값 | 의미 |
|---|---|---|---|
| `SOLVERKIT_SOLVER_ENABLED` | `BROWSER_SOLVER_ENABLED` | `false` | 솔버 전체 스위치 |
| `SOLVERKIT_SOLVER_BUDGET_S` | `BROWSER_SOLVER_BUDGET_S` | `20` | 해결 루프 예산(초) — 데드라인과 min으로 결합 |
| `SOLVERKIT_SOLVER_RETRY_JITTER_S` | `BROWSER_SOLVER_RETRY_JITTER_S` | `1.5` | 자동 재시도 1회 전 지터 최대(초) |
| `SOLVERKIT_ACTIONS` | `VULNFORGE_SOLVER_ACTIONS` | 구조 5종 | 액션 화이트리스트(쉼표 구분). `actor_*`는 명시 시에만 실행 |
| `SOLVERKIT_LLM_BASE_URL` | `LLM_BASE_URL` | (빈 값) | OpenAI 호환 엔드포인트 — 하드코딩 없음 |
| `SOLVERKIT_LLM_MODEL` | `LLM_MODEL` | (빈 값) | 모델명 |
| `SOLVERKIT_LLM_API_KEY` | `LLM_API_KEY` | (없음) | 선택 Bearer 키 |
| `SOLVERKIT_VLM_TIMEOUT_S` | `BROWSER_SOLVER_VLM_TIMEOUT_S` | `30` | 호출당 시간초과(예산 계약이 더 강함) |
| `SOLVERKIT_MAX_TOKENS` | `BROWSER_SOLVER_MAX_TOKENS` | `8192` | 출력 예산 — 넉넉게(reasoning 소진 함정) |
| `SOLVERKIT_TEMPERATURE` | — | `0.1` | 샘플링 온도 |
| `SOLVERKIT_CONCURRENCY` | — | `4` | 배치 판정 동시 워커 수 |
| `SOLVERKIT_RETRY_ATTEMPTS` | — | `0` | 전송 실패 시 추가 시도 수 |
| `SOLVERKIT_RETRY_BACKOFF_S` | — | `1.0` | 지수 백오프 밑변(초) |
| `SOLVERKIT_VISION` | — | `true` | 비전 가능 여부 — false면 DOM 휴리스틱/PENDING 저하 |
| `SOLVERKIT_PROVIDER_EXTRA` | — | (없음) | 벤더별 추가 파라미터(JSON dict) |
| `SOLVERKIT_HEALTH_TIMEOUT_S` | `BROWSER_SOLVER_HEALTH_TIMEOUT_S` | `2` | 헬스 프로브 시간초과(VLM 타임아웃 하한 클램프) |
| `SOLVERKIT_PROFILE` | `BROWSER_SOLVER_PROFILE` | `b` | 행동 프로파일 프리셋(a=기준선, b=검증됨) |
| `SOLVERKIT_WARMUP` 외 5종 | `BROWSER_SOLVER_WARMUP` 등 | 모두 on | 요소별 on/off(WARMUP/VELOCITY/OVERSHOOT/DWELL/SCROLL/POINTER) |
| `SOLVERKIT_DWELL_MIN`/`MAX` | `BPROFILE_DWELL_MIN`/`MAX` | `0.8/2.0` | 클릭 전 가변 대기 범위(초) |
| `SOLVERKIT_MAX_ROUNDS` | `BROWSER_SOLVER_MAX_ROUNDS` | `3` | 격자 시도 상한 |
| `SOLVERKIT_TILE_THRESHOLD` | `BROWSER_SOLVER_TILE_THRESHOLD` | `0.75` | 셀 확신 임계 |
| `SOLVERKIT_TILE_FALLBACK` | `BROWSER_SOLVER_TILE_FALLBACK` | `0.75` | 최상 후보 단일 제출 임계 |
| `SOLVERKIT_TILE_VARIANTS` | `BROWSER_SOLVER_TILE_VARIANTS` | `3` | 교차검증 프롬프트 변형 수(최대 3) |
| `SOLVERKIT_SELECTOR` | `BROWSER_SOLVER_SELECTOR` | `builtin` | 타일 셀렉터 공장 이름(교체 지점) |
| `SOLVERKIT_WARMUP_QUERIES` | — | 랩 2건 | 쉼표 구분 웜업 질의 |
| `SOLVERKIT_PERSIST_SESSION` | `BROWSER_SOLVER_PERSIST_SESSION` | `false` | 세션 영속화 저장 |
| `SOLVERKIT_SESSION_DIR` | `BROWSER_SOLVER_SESSION_DIR` | (데이터디렉터리/solver-sessions) | 세션 인덱스 위치 |
| `SOLVERKIT_LEDGER_DIR` | — | (없음=끔) | 장부 JSONL 디렉터리 |
| `SOLVERKIT_QUEUE_STATE` | — | (없음) | 큐 멱등 상태 파일 |

## 보안 노트

- **행동기 기본 off**: `actor_checkbox`/`actor_grid`/`actor_text` 토큰을 액션
  화이트리스트에 넣기 전에는 어떤 클릭·입력도 일어나지 않는다(구조 단계만 수행). 체인 시험이
  이 경계를 고정한다(토큰 off면 재시도 1회로만 가고 포인터 이동 0회).
- **무한 재시도 방지 계약(5중)**: (1) 해결 루프 전체가 예산 안에서만 돈다 — 소진 시
  `BudgetExceeded`/PENDING으로 정상 복귀, (2) 행동 라운드는 `max_rounds`로 상한,
  (3) 헬스체크 게이트 실패는 예산 미소진 즉시 PENDING, (4) 벤더 제한(429) 관측 시
  `VendorLimitedError`가 같은 에스컬레이션 계약에 합류, (5) 오디오 유형은 즉시 미지원
  처리(로컬 ASR 미배치 전제). 큐 모드는 성공만 완료 표시 — 실패 재시도는 실행 주기 제한을 받는다.
- **비전 미지원 저하**: `SOLVERKIT_VISION=0`이면 이미지를 싣지 않고 DOM 휴리스틱으로 1차
  판정한다. 휴리스틱이 행동 유형을 확정하지 못하거나 행동이 필요한 유형이면 예산을 태우지 않고
  즉시 PENDING 에스컬레이션 — 크래시도 예산 소진도 없는 경로다.
- **비밀 보존**: 세션 인덱스는 쿠키 본문을 저장하지 않는다(지문 sha256·만료·상태만). 게이트
  상태에는 쿼리 원문이 섞이지 않는 것을 전제로 한다(길별 상태만). 장부·로그는 호스트 마스킹
  규약(예: 포렌식 mask 계열)을 따르는 것이 권장 사항이다.
- **위협 모델**: 이 키트는 "차단 화면 처리" 자동화다. 클릭 권한을 여는 순간 대상 사이트의
  상호작용 자동화가 된다 — 화이트리스트를-site별로 최소 권한으로 운영하라.

## 검증 근거 (2026-12-11 실측)

- **실험실 통과 실행**(`works/2026-12-11/lab-google-solver/`): 시도 47건 중 유효 43건.
  프로파일 비교 실험 v3에서 b 프로파일 통과 7/실패 5, ablation v4에서 통과 3(+미검증 1)/실패 6.
  VLM 호출 장부 2,570건(총 프롬프트 토큰 59만 수준 — `ledger_stats.py` 출력 기준).
- **통과 기록 고정값**: `expv3_b05_065008` — 통과, 2라운드, 119.31초, 셀 최소신뢰도 0.95,
  선택 방식 `v2_tile_xval`, 임계 0.75, 웜업 2건. 이 기록의 선택 로직이 `tiles.py`의
  교차검증+임계+폴백 그대로이고, 타이밍은 구 대기 범위(2.5~8.0초) 기준이며 현 기본값(0.8~2.0초)
 과의 차이는 의도된 조정이다(통보 반영).
- **원본 무영향**: 키트 조립 전후 `tests/search` 재실행 모두 `276 passed, 1 deselected`
  (저장소 루트 pytest는 `testpaths=["tests"]`라 키트를 수집하지 않음 — 수집 점검 결과 0건).
- **키트 단위 시험**: 114건 통과(브라우저 없음 — 모의 스크린샷·스텁 전송·스텁 페이지),
  선택적 e2e 2건은 마커로 분리(기본 skip). 체인 시험이 감지→분류→재시도→에스컬레이션·
  게이트·저하·행동기 권한 경계를 각각 고정한다.

## LLM 배치 프로젝트 호스트 연동

다른쪽 LLM 배치 프로젝트(잡 저장소·재개 스케줄러·집계 도구가 있는 쪽)가 자기 도구를 그대로
연결하는 방법이다.

### 환경 변수 매핑(우리 현재 `.env` 관행 -> 키트 설정)

| 우리 관행(vulnforge `.env`) | 키트 설정 | 비고 |
|---|---|---|
| `LLM_BASE_URL=http://<호스트>:<포트>/v1` | `SOLVERKIT_LLM_BASE_URL`(또는 레거시 그대로) | 키트가 레거시 이름을 기본 폴백으로 인정 — 그대로 두어도 동작 |
| `LLM_MODEL=<모델명>` | `SOLVERKIT_LLM_MODEL`(또는 레거시) | 모델명 하드코딩 없음 |
| `LLM_API_KEY`(선택) | `SOLVERKIT_LLM_API_KEY`(또는 레거시) | 로컬 vLLM은 보통 생략 |
| (신규) | `SOLVERKIT_VISION=0` | 텍스트 전용 백엔드 연결 시 |
| (신규) | `SOLVERKIT_CONCURRENCY`/`SOLVERKIT_RETRY_ATTEMPTS`/`SOLVERKIT_RETRY_BACKOFF_S` | 배치 스루풋·안정성 튜닝 |

### 큐 모드 사용법

```python
from solverkit.classify import OpenAICompatProvider, ProviderConfig
from solverkit.ledger import JsonlLedger
from solverkit.queue import BatchRunner, QueueItem, items_from_jsonl

provider = OpenAICompatProvider(ProviderConfig.from_env(),
                                ledger=JsonlLedger("out/records"))   # 장부: 랩 규약 JSONL
runner = BatchRunner(provider, workers=8, state_path="out/state.json")  # 멱등 상태 파일

# 잡 소스는 호스트 것이 Whatever — JSONL exemplo나 DB 조회 결과로 QueueItem만 만들면 된다.
items = items_from_jsonl("jobs.jsonl")            # 각 줄: {"id":..., "messages":[...], "purpose":...}
results = runner.run_offline(items)               # 실행 주기마다 다시 불러도 완료분은 건너뜀
failed = [r for r in results if not r.ok and not r.skipped]
```

- 멱등: 성공한 항목만 상태 파일에 완료 표시. 재실행(오프라인 재개)에서 완료분은 전송 0회로
  건너뛰고, 실패분만 재시도한다 — 새 프로세스여도 상태 파일을 로드해 같은 규율을 따른다.
- 장부 정합: `purpose`는 `"<용도>:<항목 id>"`로 붙고, 필드는 랩 규약 그대로다
  (`ts_utc·purpose·model·prompt_tokens·completion_tokens·reasoning_tokens·latency_s·
  finish_reason·content_chars·content_source`, 실패는 `error` 필드). 기존 랩 집계
  스크립트(`ledger_stats.py`/`final_stats.py` 계열)와 호환된다.
- 동시성: 워커 수는 `BatchRunner(workers=...)` 인자 또는 프로바이더 `concurrency` 설정으로 정하고,
  로컬 vLLM 배치 서빙 특성에 맞춰 조정한다(호스트 간격 규율은 브라우저 요청 쪽 책임).

### 비전 미지원 백엔드 연결

`SOLVERKIT_VISION=0` + DOM 서브트리 품질에 따라 두 경로 중 하나로 동작한다: 위젯 마커가
보이면 휴리스틱 유형으로 1차 판단(확실하면 진행), 불확실하면 즉시 PENDING 에스컬레이션.
배치 잡에서는 이 PENDING을 "나중 재시도" 잡으로 재투입하면 된다(예산 소진 없이 실패 처리).

## 한계·확장 지점

- 벤더 판정 표(`actions.read_verdict`)는 실제로 만나는 reCAPTCHA 행(userverify/reload)+
  일반 JSON 형태만 남긴 축약본이다(벤더 원작은 20개 벤더 엔드포인트 표). 새 위젯은 매핑 사본 확장.
- 픽셀 체크박스 탐색 임계값은 벤더 실측치 그대로다. 다른 위젯(turnstile 등)에 붙이면 임계 튜닝
  또는 DOM 셀렉터 표(`actions.TILE_SEL` 등) 확장이 필요하다.
- 세션 **재사용**(웜 세션 로드)은 후속이다 — 인덱스 기록(`record`)과 조회(`find_warm`)까지만
  제공하고 교차 프로세스 로드는 호스트 스케줄러가 결정한다.
- 게이트 영속화는 단일 작성자 전제다(다중 레리카는 인스턴스별 경로로 분리).
- 웜업 티어 비용 상수(36초/4초)는 2026-12-11 관측값이다 — 예산 정책이 바뀌면 함께 튜닝.
- 순수 파이썬 픽셀 디코딩은 전 화면 예산 초과 방지로 상한이 있다(`MAX_DECODE_PIXELS`) —
  큰 이미지는 클립으로 잘게 끊어 전달해야 한다.
