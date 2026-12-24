# 검색 경로 선택과 브라우저 차단 처리

[파서의 브라우저 연동 `05e72dd`](https://github.com/hostkimjang/llm_novel_dc_coommunity_parser/commit/05e72dd59687a174e4bf2a8f5366c4a04942ec65)과 [search-core의 브리지 개선 `db215e1`](https://github.com/hostkimjang/search-core/commit/db215e1ea4966c0f2a920e52c719574e0bd5708c)을 함께 사용한다. 두 저장소에 들어 있던 키트의 Python 파일 18개가 같아 [`src/solverkit`](../../src/solverkit) 한 벌을 공유한다. 파서에서는 SQLite 초기화가 실패할 때 연결이 남지 않도록 [저장 코드](../../src/solverkit/persist.py)를 보완했다. 출처와 라이선스는 [외부 코드 고지](../../src/solverkit/NOTICE.md)에 있다.

**기본값은 꺼짐이다.** 기본 구성에서는 기존 엔진 순서, 보조 엔진 예산, 브라우저 제공자별 쿨다운과 검색 응답을 유지한다. 브라우저의 `/healthz`에는 활성화 여부를 포함한 설정 요약이 항상 있다.

## 요청을 처리하는 순서

1. [MCP 브리지](../../src/llm_batch/mcp_bridge/server.py)가 기존 백오프를 적용한 뒤 [게이트](../../src/llm_batch/mcp_bridge/solver_gate.py)에서 대기 중인 SearXNG 주소와 핵심 엔진을 확인한다. 후보가 모두 대기 중이면 원래 목록을 유지한다. 재시도와 추가 페이지에도 엔진 선택 규칙을 적용한다.
2. SearXNG가 보고한 핵심 엔진의 무응답은 엔진별로, HTTP 403·429는 주소별로 기록한다. 첫 신호부터 쿨다운을 적용하고 반복되면 최대값까지 대기 시간을 늘린다. 제한 정황이 있었던 같은 주소에서 원시 결과가 비면 별도 횟수를 센다. 필터를 거친 뒤에만 0건이 되거나 다른 주소가 실패한 경우는 여기에 넣지 않는다. 실제 결과가 돌아오면 해당 경로의 실패 횟수와 대기 상태를 초기화한다.
3. Google CSE 등 보조 엔진은 기존 예산과 쿨다운을 사용한다. `cse_only`는 지정한 기본 인스턴스에만 요청한다. OpenSERP와 `/mcp/fetch` 경로는 유지한다.
4. 브라우저 폴백이 필요하고 `HEADLESS_SEARCH_ENABLED`가 켜져 있으면 브리지가 `/search`에 남은 시간(`budget_sec`)을 전달한다. 브리지의 기본 전체 예산은 17.5초이고 브라우저 호출 한도는 45초다. 둘 중 남은 시간이 짧은 쪽을 쓴다. [브라우저 연결 코드](../../src/llm_batch/browser_search/solver_bridge.py)는 응답 처리에 3초를 남기고 키트 예산 안에서만 시도를 시작한다. 직접 요청에서 `budget_sec`를 생략하면 키트 예산을 쓴다.
5. 브라우저는 기존 화면 진단과 근거를 남긴다. Playwright 기반 `cloak`·`playwright`·`naver`에서만 키트를 호출한다. 로그인 화면과 HTTP 429는 기존 쿨다운을 따르고 동의 화면과 자바스크립트 요구 화면은 별도로 분류한다. Selenium 기반 `ucd`는 기존 경로를 쓴다. 기본 구성에서 페이지는 브라우저 서비스가 소유한다.
6. 브리지는 새로 관측된 미해결 차단만 엔진별로 집계한다. 다음 제공자가 성공해도 앞선 다른 엔진의 차단은 남는다. 캐시 적중과 기존 쿨다운 응답은 새 실패에 포함하지 않는다.

## 설정

표의 값은 [기본 Compose](../../docker-compose.yml)와 [WARP 생성기](../../tools/warp_shards.py)에서 공통으로 전달한다. 직접 실행할 때는 `SOLVERKIT_SOLVER_ENABLED`가 비어 있으면 `BROWSER_SOLVER_ENABLED`를 확인한다. Compose는 기본값 `0`을 명시하므로 정식 변수로 설정한다.

| 변수 | 기본값 | 용도 |
| --- | --- | --- |
| `SOLVERKIT_SOLVER_ENABLED` | `0` | 브리지의 경로 선택과 브라우저의 선택적 차단 처리를 함께 켠다. |
| `MCP_SOLVER_GATE_STATE` | 비어 있음 | 브리지 상태를 저장할 SQLite 파일. 생략하면 메모리만 쓴다. |
| `MCP_SOLVER_GATE_FLUSH_SEC` | `5` | 요청 종료 시 변경분 저장 간격(초). 서킷이 열리면 다음 저장 시 즉시 반영하고 정상 종료 때도 저장한다. |
| `MCP_SOLVER_COOLDOWN_SEC` / `MCP_SOLVER_COOLDOWN_MAX_SEC` | `900` / `7200` | 경로별 첫 대기 시간과 최대 대기 시간(초) |
| `MCP_SOLVER_STRIKE_THRESHOLD` / `MCP_SOLVER_CIRCUIT_FAILS` | `2` / `3` | 제한이 의심되는 빈 응답의 대기 기준과 반복 차단으로 서킷이 열리는 횟수 |
| `MCP_SOLVER_BLOCK_SIGNALS` | 비어 있음 | 엔진별 판정 규칙 JSON. 예를 들어 `{"bing":{"unresponsive_reasons":["timeout"]}}`은 해당 엔진의 무응답 중 지정한 문구만 센다. |
| `MCP_SOLVER_LEDGER_DIR` / `SOLVERKIT_LEDGER_DIR` | 비어 있음 | 각각 브리지와 브라우저의 JSONL 디렉터리. 생략하면 파일을 쓰지 않는다. |
| `BROWSER_SEARCH_SOLVER_ENGINES` / `BROWSER_SEARCH_SOLVER_CAPTCHA_SELECTOR` | `google,naver` / 키트 기본값 | 브라우저에서 처리할 엔진과 화면 요소 선택자 |
| `SOLVERKIT_SOLVER_BUDGET_S` | `20` | 브라우저 시도 한 건의 최대 예산(초) |
| `SOLVERKIT_LLM_BASE_URL` / `SOLVERKIT_LLM_MODEL` / `SOLVERKIT_LLM_API_KEY` | 비어 있음 | 선택적 OpenAI 호환 분류 모델의 주소, 모델명과 인증 정보 |
| `SOLVERKIT_VISION` / `SOLVERKIT_ACTIONS` | `1` / 키트 기본값 | 이미지 입력 여부와 허용 동작. 기본값에서 클릭·입력 동작은 꺼져 있다. |

직접 실행에서는 키트가 일부 `LLM_*` 환경 변수도 참조한다. [키트 설정표](../../src/solverkit/UPSTREAM_KIT_README.md)와 [환경 변수 처리 코드](../../src/solverkit/envutil.py)를 확인한다. 분류 모델을 사용할 경우 화면 정보가 해당 서버에 전달될 수 있다. 인증 정보는 저장소에 기록하지 않는다.

### 저장과 재시작

Compose에서 상태와 시도 기록을 보존하는 설정 예다. 파일 저장과 모델 설정은 독립적이다.

```dotenv
SOLVERKIT_SOLVER_ENABLED=1
MCP_SOLVER_GATE_STATE=/app/out/solver/gate.sqlite
MCP_SOLVER_LEDGER_DIR=/app/out/solver/ledger
SOLVERKIT_LEDGER_DIR=/app/out/solver/ledger
```

- 컨테이너의 `/app/out/solver`는 호스트의 `out/solver/<서비스 이름>`에 연결된다. WARP에서는 `mcp-bridge-N`과 `browser-search-N`이 모두 다른 디렉터리를 쓴다. 브라우저 진단 근거는 별도 `BROWSER_SEARCH_EVIDENCE_DIR`에 남는다.
- 재시작하면 저장한 종료 시각으로 남은 시간을 계산하고 만료된 제한은 버린다. 저장소를 읽지 못하면 메모리로 동작하며 기존 파일을 덮어쓰지 않는다. `solver.persist.degraded`가 참이면 경로와 권한, SQLite 파일 상태를 확인한다.
- 기본 Compose는 두 이미지에 소스를 복사하므로 변경된 이미지로 다시 빌드해야 한다. WARP는 실제 풀 크기와 포트 설정을 유지해 정의를 다시 생성하고 해당 서비스에 반영한다. 예를 들어 기본 포트의 16개 샤드 정의는 `python tools/warp_shards.py render --count 16`으로 생성한다. 기존 컨테이너의 환경 변수와 마운트는 정의 파일만 바꿔도 갱신되지 않는다.
- 기능을 끄려면 `SOLVERKIT_SOLVER_ENABLED=0`으로 두 서비스에 다시 반영한다. 비활성 상태에서는 기존 SQLite 파일을 읽거나 덮어쓰지 않는다.

## 상태와 진단

| 확인 위치 | 읽는 법 |
| --- | --- |
| 브리지 `/readyz`, `/healthz/deep` | 활성화한 경우에만 `solver`에 경로별 상태, 저장 오류, 원장 사용 여부, 모델 설정 여부를 표시한다. 이 필드는 전체 `ok/degraded` 판정을 바꾸지 않는다. |
| 브리지 `/mcp/search` | `search_request_id`로 요청을 찾고 `search_dispatches`의 `requested_engines`, `sent_engines`, `solver_dropped`를 비교한다. 제외 항목에는 사유와 남은 초가 있다. `optional_skipped`는 보조 엔진 예산으로 제외한 항목이다. |
| 브라우저 `/healthz`, `/search` | 설정은 `healthz.solver`에서 확인한다. 새 시도가 있었을 때만 검색 응답에 마지막 시도 요약 `solver`가 붙는다. 최초 판정은 `diagnostics`에 남고 `solver_cleared`로 처리 결과를 구분한다. |
| JSONL 원장 | `attempts.jsonl`에 관측과 시도 결과를, `vlm_calls.jsonl`에 실제 분류 호출 정보를 남긴다. 작품 공개 결정을 보관하는 원장과 분리한다. |

## 오프라인 회귀 검사

```powershell
python -m pytest -q tests/test_solver_gate.py tests/test_bridge_solver_graft.py tests/test_browser_search_solver_bridge.py tests/solverkit tests/test_search_core.py tests/test_search_core_diagnostics.py
```

모의 HTTP와 브라우저 페이지, 임시 SQLite를 사용한다. 이 검사로 실검색 품질이나 외부 모델의 성공률을 판단할 수 없다.
