# 검색 스택 구조와 운영

이 문서는 검색 서비스 설정, 검색 코어(SearXNG) 변경 절차, 엔진별 검증 결과를 정리한다. 요청 흐름과 구성도는 [검색 엔진 코어 아키텍처](search_engine_architecture.md)에 있다. 여러 shard를 WARP로 나누는 표준 구성은 [검색·WARP 운영 안내](warp_sharding.md)를 참고한다. 엔진별 실검색 결과는 각 절의 검증 시점 기준이다.

## 1. 한눈에 보기

[검색 경로 도식](diagrams/search_engine_topology.html)에서 SearXNG 검색, Crawl4AI 상세 조회, 조건부 폴백의 네트워크 경계를 볼 수 있다.

| 계층 | 구성 요소 | 위치 | 역할 |
| --- | --- | --- | --- |
| 검색 계획 | `Orchestrator` | `src/llm_batch/experts/orchestrator.py` | 언제, 어떤 질의로, 몇 번 검색할지 정하고 결과를 전문가에게 넘긴다. |
| 복구 검색 | `AgenticPipeline` | `src/llm_batch/agentic_pipeline.py` | 공개 직전에 제목과 맞는 공식 상세 URL을 찾는 소규모 검색을 직접 보낸다. |
| 클라이언트 | `MCPClient` | `src/llm_batch/search/client.py` | bridge 호출, endpoint 선택·동시성·타임아웃·failover |
| bridge | FastAPI 앱 | `src/llm_batch/mcp_bridge/server.py` | SearXNG 호출, 결과 정규화, 한국어 잡음 필터, 폴백, fetch |
| 검색 코어 | SearXNG | `docker/search-core/` | 여러 검색엔진에 질의를 보내고 결과를 합친다. |
| fetch | Crawl4AI | 기존 런타임 정의 | 상세 페이지 본문을 가져온다. |

## 2. 실제 런타임 구성

검증 실행은 단일 PC 구성(2.1)이나 WARP shard 구성(2.2) 가운데 하나를 쓴다. 2026-11-17까지의 검증 실행은 단일 PC 구성을 썼고, 11-18 재실행은 WARP shard를 썼다. 11-25·11-26 대량 실행(500건·1,000건)과 그 복구 실행은 다시 단일 PC bridge(3354)를 썼다. 2026-11-27 사용자 결정에 따라 다음 배치부터 WARP shard(3333~3344)를 쓴다. 실행 방법은 [검색·WARP 운영 안내](warp_sharding.md#배치를-warp-shard로-보내기)에 있다.

### 2.1 단일 PC 구성

아래 세 컨테이너는 집 회선 IP로 나간다. 모두 `restart: "no"`이고, 실행하는 세션이 `docker start`로 켜고 끝나면 끈다.

| 서비스 | 컨테이너 | 호스트 포트 | 정의 |
| --- | --- | --- | --- |
| SearXNG | `novel-research-233b-20260906-searchxng-1` | 127.0.0.1:19000 | 저장소의 [docker/search-core/compose.yml](../docker/search-core/compose.yml) |
| Crawl4AI | `novel-research-233b-20260906-crawl4ai-1` | 127.0.0.1:21235 | 233b worktree의 `out/actual_expert_main_20260906/runtime/compose.yml` |
| MCP bridge | `novel-current-followup-20261013-bridge-1` | 127.0.0.1:3354 | `out/p4_quality_followup_20261013/current_followup_mcp_deployment_v1/compose.json` |

```powershell
docker start novel-research-233b-20260906-searchxng-1 novel-research-233b-20260906-crawl4ai-1 novel-current-followup-20261013-bridge-1
Invoke-RestMethod http://127.0.0.1:3354/readyz
```

복구 뒤에는 `/readyz`에 이어 `/mcp/search`에 작품 질의를 보내 공식 상세 URL이 오는지 확인한다. 2026-11-22에는 `죽깨수 노벨피아`가 노벨피아 작품 233173을 반환했고, 그 URL을 `/mcp/fetch`에 넣어 Crawl4AI가 제목과 본문을 가져오는 것을 확인했다. 당시 Docker API 500과 `containerd.sock` 연결 거부는 Docker Desktop 재시작 후 해소됐다. [복구와 실검색 검증 기록](devs/VERIFICATION_RESULTS.md#2026-11-22-기존-docker-검색-경로-복구)

세 컨테이너는 Docker 네트워크 `novel-research-233b-20260906_default`에 있다. bridge는 이 네트워크 안에서 `http://searchxng:8080`과 `http://crawl4ai:11235`로 두 서비스를 찾는다. 그래서 검색 코어 compose는 예전 프로젝트 이름과 서비스 이름을 그대로 쓰고, 네트워크는 external로 선언한다. compose `down`으로 이 네트워크를 지우지 않도록, 운영 프로젝트에는 `up`과 `stop`만 쓴다.

bridge는 10-13 소스 스냅샷을 읽기 전용으로 마운트해 실행한다. 보조 엔진 예산과 OpenSERP 연동을 포함한 현재 작업 트리의 bridge 동작은 [검색 엔진 코어 아키텍처](search_engine_architecture.md)를 따른다. 단일 PC bridge 환경 변수는 다음과 같다.

| 변수 | 현재 값 | 코드 기본값 | 의미 |
| --- | --- | --- | --- |
| `MCP_SEARCH_ENGINES`, `MCP_SEARCH_FALLBACK_ENGINES` | `google,bing,naver` | `google,bing,webcrawler,naver` | SearXNG에 보낼 엔진 |
| `MCP_SEARCH_MAX_PAGES` | 1 | 2 | 결과가 부족할 때 더 볼 페이지 수 |
| `MCP_SEARCH_MAX_RETRIES`, `MCP_SEARCH_RETRY_ON_EMPTY` | 0, 0 | 1, 1 | SearXNG 재시도 |
| `MCP_SEARCH_SOFT_FAIL` | 0 | 1 | 0이면 마지막 실패가 HTTP 502가 된다. |
| `MCP_SEARCH_TIMEOUT_SEC` | 15 | 20 | SearXNG 요청 타임아웃 |
| `HEADLESS_SEARCH_ENABLED` | 0 | 1 | browser-search 폴백 |
| `MCP_DIRECT_SEARCH_FALLBACK`, `MCP_DIRECT_SEARCH_EXACT_TITLE_ONLY` | 1, 1 | 기본값이 함수마다 다름 | 네이버·Bing HTML 직접 검색. 지금은 고정된 run과 글(`MCP_DIRECT_SEARCH_RUN_ID`, `MCP_DIRECT_SEARCH_POST_ID`)에만 열린다. |
| `MCP_DISCOVER_PUBLIC_INSTANCES` | 0 | 0 | 공개 SearXNG 인스턴스 사용 |

저장소 루트의 `docker-compose.yml`(bridge 3333, 이미지 latest)은 이 런타임과 별개이며 검증 실행에 쓰지 않는다.

### 2.2 WARP shard 구성

`tools/warp_shards.py`가 만드는 `warp-shards` 프로젝트다. 2026-11-17부터 16개 shard가 떠 있다. bridge는 3333~3348, SearXNG UI는 19001~19016 포트를 쓰고, IPv6 출구는 대부분 shard마다 다르지만 공용 풀에서 나온다(`logs/warp_status_20261117_check.json`). IPv4 출구는 16개 shard 모두 `104.28.211.29` 하나다(11-18 확인). 그래서 IPv4만 있는 네이버·노벨피아·문피아에는 모든 shard가 한 IP로 보인다. Google·나무위키·Bing에는 IPv6로 접속한다. 11-18 18:00에는 shard 5·9가 같은 IPv6 주소, shard 7·10·11·15가 같은 /64였고, WARP를 다시 연결하면 주소가 바뀌었다. 구성 파일과 다시 만드는 방법은 [검색·WARP 운영 안내](warp_sharding.md#검색-코어와-맞추기)에 있다.

**11-18 이전 상태.** shard SearXNG는 `searxng:latest`를 썼다. 이 태그는 로컬에서 2026.4.22 이미지를 가리켰고, 예전 `docker/searchxng/settings.yml`(brave·duckduckgo·presearch 사용)과 패치하지 않은 naver 엔진을 썼다. 이 naver 파서는 지금 네이버 화면에서 0건을 냈다. bridge 이미지도 07-08 빌드라 예전 코드가 들어 있었고, 직접 검색 폴백이 켜져 있었다.

- **증상:** shard 1 UI(19001)에서 "죽깨수"를 검색하면 bing의 무관한 결과(YouTube 고객센터)만 나왔다. brave는 429·403, duckduckgo는 CAPTCHA였다.
- **카나리아:** 질의 6개 중 1개만 적중했다.
- **bridge 결과 출처:** bridge 3333·3340 probe의 결과는 모두 bridge가 호스트 IP로 직접 받은 네이버 결과였다. probe 한 번에 9.6~11.8초가 걸렸다.

**11-18 조치.** `warp_shards.py`가 검색 코어의 고정 이미지·설정·naver 패치를 shard에 쓰게 했다. bridge는 저장소 `src/llm_batch`를 마운트하고, 직접 검색 폴백 기본값을 껐다. `searchxng-1..16`과 `mcp-bridge-1..16`을 다시 만들었다. 첫 재실행은 bridge를 2.1의 "현재 값"(직접 검색 폴백만 0)으로 돌렸다. google cse A/B(4.1절) 뒤 16개 bridge의 엔진은 `google,bing,naver,google cse`이고, `MCP_SEARCH_OPTIONAL_ENGINES=google cse`다.

확인 결과(`out/search_stack_rerun_20261118/verify/`)는 다음과 같다.

- **16개 shard 전체:** SearXNG 2026.11.17, `/healthz` 정상, 불러온 운영 엔진 bing·naver. bridge `/readyz` 정상이다.
- **bridge probe:** "죽깨수 노벨피아" 검색이 shard마다 8~9건을 냈다. 결과는 모두 WARP 경유 naver였고, `degraded=false`였다. 노벨피아 상세 URL(`novelpia.com/novel/233173`)을 찾았고, 0.5~1.2초 걸렸다.
- **카나리아(shard 1·8·16):** naver 19/20 적중(모두 공식 상세, 사이트 첫 페이지 URL 0), bing 2/20, 요청 실패 0이다.

실행에서 shard를 쓰려면 `MCP_ENDPOINT`를 비우고 `MCP_ENDPOINTS=http://127.0.0.1:3333,...,http://127.0.0.1:3344`(12개)와 `--reuse-shards-only`를 준다. worker마다 기본 shard를 하나 배정하며, 클라이언트의 failover 설정과 응답 상태에 따라 다른 shard를 시도할 수 있다.

WARP로 나가는 요청과 호스트 IP로 나가는 요청은 다음과 같다.

- **WARP:** SearXNG, Crawl4AI, browser-search의 요청
- **호스트 IP:** bridge가 직접 보내는 요청(직접 HTML 검색 폴백, `/mcp/fetch`의 httpx 폴백)
- **나무위키:** WARP IP에는 VPN·IDC 접속 안내를 본문에 넣는다. 11-18 시험에서 본문은 59,807자로 함께 왔다.

### 2.3 Docker 검색 장애 시 Windows 복구 경로

Docker API가 500을 반환하고 `3354`와 shard 포트가 응답하지 않으면, Windows에서 기존 `llm_batch.mcp_bridge.server`를 루프백 주소에 띄우고 네이버 직접 검색과 `httpx` 상세 페이지 가져오기를 사용할 수 있다. 2026-11-21 검증에서는 브리지 포트 `3356`을 사용했다. Docker 엔진과 컨테이너 DNS 장애는 별도로 진단한다. [브리지 실행 설정](../out/debate_evidence_pair_20261121/search_recovery/PROCESS_search_bridge.json)

`/healthz`나 `/readyz` 성공 여부에 더해 `/mcp/search`가 작품 질의에서 상세 URL을 반환하는지 확인한다. 검색으로 찾은 URL은 `/mcp/fetch`에서 공식 제목이 읽히는지 확인한다. 작업 실행에는 `MCP_HEALTH_INCLUDE_SEARCH=1`, `MCP_HEALTH_LIGHT_MODE=0`, `MCP_HEALTH_SEARCH_MIN_RESULTS=1`을 적용한다. 시작 점검은 검색 연결을 검증하고, 검증 끝에는 채택된 근거 수와 저하·복구 수를 따로 확인한다. [실제 작품 질의와 상세 조회](../out/debate_evidence_pair_20261121/search_recovery/SEARCH_PREFLIGHT.json)

## 3. 검색 요청 흐름

### 3.1 검색이 일어나는 곳

검색은 `Orchestrator.process`의 여러 단계에서 `Orchestrator._execute_searches`로 실행된다.

1. **Phase 2 초기 검색:** Gatekeeper LLM의 `search_requests`에 휴리스틱 질의를 더한다. 이어서 약칭 확장, 상세 페이지 fetch(`_deep_search_enrich`), 커뮤니티 2단계 검색이 따라온다.
2. **Phase 2.5 보충 검색:** `_adaptive_query_chain`이 근거의 빈칸(공식 URL, 위키, 약칭, 작가)을 보고 질의를 더한다.
3. **Phase 3 협력 루프:** Decoder·Verifier의 `verification_search`, Decoder 리콜, 공식 URL 보충, 미해결어 검색, 저신뢰 자동 검증, `next_action=search`가 검색을 부른다.

`AgenticPipeline`도 공개 직전에 `_search_with_meta`를 직접 불러 공식 URL을 복구한다. `title_alias_platform_recall`과 `_recover_corrected_title_official_url`이 그 경로다.

### 3.2 질의 생성

질의 대부분은 LLM이 아니라 Orchestrator의 템플릿이 만든다. LLM 질의는 Gatekeeper `search_requests`, Discourse 제안, Decoder·Verifier `verification_search`, `next_action` 정도다. 템플릿 질의는 다음 재료를 조합한다.

- **접미사:** `소설`, `웹소설`, `작가`, `정식 제목`, `뜻`, 플랫폼명 등. 제목 후보 하나에 최대 8개가 붙는다.
- **site: 연산자:** 경로 지정(`site:novelpia.com/novel "X"`), 괄호 OR(`(site:novelpia.com OR site:munpia.com OR ...) X`), 괄호 없는 꼬리 OR, 위키·커뮤니티 범위 등 형태가 여러 가지다.
- **따옴표:** `_should_use_exact_quoted_query_token`이 짧은 약칭이나 영숫자가 섞인 토큰에만 붙인다.
- **원문 조각:** 게시글 제목 선두 토큰, 본문 정제 질의, OCR 표면이 질의가 된다. `_sanitize_query_poison_text`와 저정보 질의 건너뛰기가 일부를 걸러 낸다.

purpose(검색 목적)는 40개가 넘는다. 이름은 bridge 필터, Orchestrator 정렬 점수, Decoder 가중치가 각자 다른 표로 해석한다(6절 3번).

### 3.3 예산과 중단

- `_derive_search_budget_profile`이 글마다 프로필을 고른다. 예를 들어 `core_fast_resolve`는 실행 한 번에 질의 4~6개, `deep_research`는 12개, `quarantine_candidate`는 1개다.
- 상한은 세 겹이다. 실행 한 번의 `max_q`, purpose별 상한(`LLM_CAP_*`, 예: `official_title_verify` 6, `alias_raw_probe` 3, `title_anchor_*` 2), 늦은 반복에서만 적용하는 글 단위 누적 상한이다.
- 연속 무결과, 공식 상세 결과 발견, 프로필별 결과 수 조건에서 일찍 멈춘다. 멈춘 이유는 `search_stop_reason`에 남는다.
- `AgenticPipeline`의 메모리 캐시는 `purpose||query`를 키로 쓴다. 같은 질의라도 purpose가 다르면 다시 보낸다.

### 3.4 bridge 처리

`mcp_search`는 SearXNG에 `format=json`, `language=ko-KR`, `safesearch=0`, `engines=...`로 요청한다. 결과는 질의에 한글이 있을 때 `_filter_korean_noise`를 거친다.

- 차단 호스트(`blacklisted_host`), 한글 없음(`no_hangul`), 한자·가나 우세(`cjk_dominant`) 결과를 뺀다.
- 질의에서 일반어(`_QUERY_GENERIC_HANGUL_TOKENS`: 웹소설, 노벨피아, 시리즈 등)를 뺀 핵심 토큰이 결과 제목·본문에 없으면 `token_mismatch`로 뺀다.
- 결과 호스트는 official(웹소설 플랫폼), community, reference(나무위키·위키백과 등), korean(`.kr`), other로 나뉜다. `_PURPOSE_RELAXED_TITLE_RESOLUTION`에 든 purpose는 공식·참고 호스트에서 소설 단서만 있어도 통과시킨다.

bridge 응답의 `degraded`는 SearXNG `unresponsive_engines`가 하나라도 있으면 참이다. `AgenticPipeline._search_with_meta_legacy`는 이런 응답을 `error_status=ERROR`, `enumeration_finished=False`로 닫는다. 요청한 엔진 하나가 막히면 다른 엔진이 결과를 내도 그 검색 전체가 실패로 기록된다.

`MCP_SEARCH_OPTIONAL_ENGINES`(기본 빈 값)에 넣은 엔진은 보조 엔진으로 다룬다. bridge는 이 엔진의 정지·오류를 `unresponsive_engines`에서 빼서 `optional_unresponsive_engines`에 남기고, `degraded`는 나머지 엔진만으로 계산한다. 요청이 몰리면 429로 180초씩 정지되는 google cse처럼, 결과가 있을 때만 보태는 엔진에 쓴다. 2026-11-18에 추가했고, 저장소 `src`를 마운트하는 shard bridge는 다시 만들면 적용된다. 단일 PC bridge(3354)는 10-13 소스 스냅샷이라 이 설정이 없다.

보조 엔진은 shard별 예산과 쿨다운으로 아껴 쓴다. bridge는 shard마다 프로세스 하나라서 이 상태가 곧 shard별 예산이다. 11-23 개발 코드에서는 첫 페이지, 추가 페이지, 재시도 모두 전송 직전에 예산을 확인한다. 예산이나 쿨다운으로 뺀 엔진은 `optional_engines_skipped`에, 한 번이라도 전송한 엔진은 `optional_engines_used`에 남는다. 보낼 엔진이 모두 빠졌으면 기본 엔진을 호출하지 않고 해당 전송을 생략한다.

`search_dispatches`는 페이지·시도마다 요청 엔진, 실제 전송 엔진, 소요 시간, 실패·생략 사유와 확인된 엔진별 결과 건수를 담는다. 추가 페이지에서 필수 엔진 오류가 있어도 앞 페이지 결과는 반환하고 `partial=true`를 기록한다. 결과가 없고 엔진 오류도 없는 경우는 SearXNG 응답만으로 정상 0건과 파서 이상을 판별하기 어렵다. [검색 코어 개선 현황](devs/SEARCH_CORE_IMPROVEMENT_STATUS_KO.md)

- **예산:** `MCP_SEARCH_OPTIONAL_BUCKET`(기본 8)회까지 바로 쓰고, `MCP_SEARCH_OPTIONAL_REFILL_SEC`(기본 240초)마다 1회씩 다시 채운다(시간당 약 15회). 0이면 예산 제한을 끈다.
- **CSE 예산 예약:** `MCP_SEARCH_CSE_PRIORITY_RESERVE`(기본 0)는 기존 CSE 버킷 안에서 작품 식별과 공식 링크 확인에 남겨 둘 토큰 수다. 작성자 원문에서 얻은 인물·나이 조합, 제목 단서, 약칭 검증, 공식 제목·링크 검증의 첫 시도 첫 페이지는 예약분을 사용할 수 있다. 일반 검색, 헬스체크, 추가 페이지와 재시도는 예약분을 남기고, CSE 단독 진단에도 같은 전체 예산과 쿨다운을 적용한다. 예약분 때문에 CSE를 생략하면 `optional_skipped`에 `priority_reserve`를 남긴다. 이 생략만으로 별도 검색을 실행하지 않는다.
- **CSE 호출 간격:** `MCP_SEARCH_CSE_MIN_INTERVAL_SEC`(기본 0)는 브리지가 직전 CSE 요청을 마친 뒤 다음 CSE 요청을 허용하기까지의 최소 시간이다. 적용 중에는 일반 검색과 다음 페이지·재시도도 같은 간격을 따르며, 헬스체크는 기본 엔진만 확인한다. 간격 때문에 CSE를 빼면 `optional_skipped`에 `min_interval`과 남은 시간을 기록한다. 이 경우에도 브리지는 나머지 엔진으로 바로 진행한다. `cse_only` 진단은 허용 시각까지 결과 없이 간격 상태를 반환한다.
- **CSE 슬롯 우선 배정.** 해당 브리지에 `MCP_SEARCH_CSE_PRIORITY_ONLY=1`을 설정하면, 작품 제목·약칭·공식 근거를 확인하는 우선 목적의 첫 시도 첫 페이지에 CSE 슬롯을 배정한다. 시작 직후와 토큰 버킷이 가득 찬 경우에도 이 조건을 적용한다. `title_anchor_official_probe` 중 노벨피아 작품 상세 사이트에 인용어 한 단어만 넣은 탐침은 일반 검색으로 처리한다. 일반 검색은 `priority_only`를 기록하고 다른 설정 엔진으로 바로 진행한다. 명시적인 `cse_only` 진단은 현재 예산·간격·쿨다운을 기준으로 실행한다. 활성 쿨다운이나 진행 중 호출이 있으면 그 사유가 먼저 기록된다. 기본값은 비활성이며, 3333에만 적용했다. [3333 적용 기록](../out/expanded1000_optimized_20261126/recovery_20261127/cse_parallel_20261128/EXACT_TITLE_PRIORITY_DEPLOYMENT.json)
- **쿨다운:** 보조 엔진이 429·정지로 실패하면 `MCP_SEARCH_OPTIONAL_COOLDOWN_SEC`(기본 900초) 동안 쓰지 않는다. 연속 실패마다 두 배로 늘려 `MCP_SEARCH_OPTIONAL_COOLDOWN_MAX_SEC`(기본 7200초)까지 가고, 성공하면 초기화한다. 엔진마다 진행 중인 요청은 한 건으로 제한하며, 쿨다운에서 복귀하는 첫 호출이 토큰 버킷의 누적 예산을 소진한다. 이후에는 설정된 충전 간격에 따라 다시 요청할 수 있다.
- **11-18 실측(`verify/bridge_optional_budget_live.json`):** 막혀 있던 shard 16은 첫 검색 뒤 900초 쿨다운에 들어가 이어진 9회에서 google cse를 빼고 보냈다. 정상인 shard 12는 연달아 보낸 10회 중 8회만 google cse를 썼다.
- **검색별 로그:** 보조 엔진을 넣었거나 뺀 검색마다 bridge stderr에 `[mcp-bridge] optional engines: {"used": [...], "failed": [...], "skipped": [...], "attempt": 1}` 한 줄을 남긴다. 예산으로 뺀 검색은 이 줄로만 셀 수 있다. 쿨다운을 시작할 때는 `[mcp-bridge] optional engine cooldown: ...` 줄이 따로 남는다. 실행이 끝난 뒤 `docker logs warp-shards-mcp-bridge-N-1`로 센다.
- **11-18 80건 실행:** 검색 352회 중 google cse를 119회 넣었고(429 31회), 쿨다운으로 202회, 예산으로 31회 뺐다. Google에 막힌 shard 7개는 쿨다운이 3600초까지 늘며 shard마다 3~5회만 시도했다(4.1절).
- **재배포 중 쿨다운 보존.** 브리지가 메모리에 보관하는 활성 쿨다운을 이어받으려면 최신 로그를 기준으로 엔진별 `cooldown_until_unix`와 `failures`를 계산해 `MCP_SEARCH_OPTIONAL_BOOTSTRAP_STATE`에 JSON으로 전달한다. 브리지는 시작 시점에 유효했던 기록을 읽는다. 쿨다운이 끝난 뒤 첫 검색이 들어와도 연속 실패 횟수를 유지하므로, 그 검색이 실패하면 다음 대기 시간이 늘어난다. 시작 전에 만료된 기록은 무시한다. 이 설정은 계획된 재배포에 쓰는 스냅샷이며, 재배포 뒤의 실패 횟수는 해당 프로세스에서 갱신한다. [3333 적용 기록](../out/expanded1000_optimized_20261126/recovery_20261127/cse_parallel_20261128/BOOTSTRAP_DEPLOYMENT.json)
- **Google CSE 단독 검증:** `/mcp/search` 요청에 `cse_only: true`를 넣으면 브리지가 기본 `SEARCHXNG_URL`의 CSE만 첫 페이지 한 번 조회한다. 보조 엔진 예산과 활성 쿨다운을 적용하며, 다른 검색 엔진이나 보강 검색은 실행하지 않는다. `search_dispatches`의 `sent_engines`, `engine_result_counts`, `optional_unresponsive_engines`, `optional_skipped`로 실제 호출과 응답을 확인한다. 설정의 기본 검색 경로에 CSE가 없으면 HTTP 503으로 응답한다.
- **실제 쿨다운 확인.** 브리지는 경과 시간에 `time.monotonic()`을 쓴다. 로그 시각에 대기 초를 더한 값은 손쉽게 확인할 수 있는 추정치다. 11-28의 3333에서는 그 시각을 지나도 `optional_skipped`의 `retry_after_sec`가 92.8초였다. `sent_engines`가 비어 있으면 아직 Google로 전송되지 않은 요청이다. 전송 여부와 Google 응답은 각각 `sent_engines`와 엔진 오류·결과 수에서 확인한다. [실제 대기와 CSE 응답](../out/expanded1000_optimized_20261126/recovery_20261127/cse_parallel_20261128/CSE_ONLY_OFFICIAL_TITLE_20261128_AFTER_GATE.json) 11-28 17:41~19:00 KST에는 Docker VM의 monotonic 시계가 호스트 시계보다 약 7% 느리게 흘렀다. 그래서 7,200초 쿨다운이 로그 시각 기준(18:54:48)보다 약 9분 늦은 19:03:57에 풀렸다. 정확한 해제 시점은 쿨다운 중 `cse_only` 요청이 돌려주는 `retry_after_sec`와 컨테이너 안 `time.monotonic()`을 함께 재서 정한다. 이 확인 요청은 Google로 전송되지 않는다. [19:03 해제와 CSE 응답](../out/expanded1000_optimized_20261126/recovery_20261127/cse_parallel_20261128/CSE_SAME_QUERY_EGRESS_20261128_1903.json)

#### 엔진별 대기와 차단 기록

`SOLVERKIT_SOLVER_ENABLED=1`이면 브리지가 전송할 핵심 엔진과 주소를 고를 때 이전 차단을 반영한다. `search_dispatches[].solver_dropped`에 제외 사유와 남은 초가 남는다. 보조 엔진 예산은 `optional_skipped`로 따로 확인한다. 브라우저가 이미 대기 중이거나 캐시를 반환한 경우 같은 차단을 다시 세지 않는다. 기본값은 꺼짐이다. [설정과 진단](devs/BROWSER_SEARCH_SOLVER_KO.md)

### 3.5 결과 소비

- 검색 결과 URL의 추적용 쿼리는 파이프라인에 들어올 때 지운다(`domain/rules.strip_tracking_query`). MCP 응답을 결과 행으로 줄이는 `_search_with_meta_legacy`와 ctx에 넣는 `ConversationContext.add_search_results` 두 곳에서 지우므로, 이후 근거·fetch·공식 URL은 지운 URL을 쓴다. `utm_*`·`fbclid`·`gclid`는 모든 사이트에서, `sid`는 노벨피아에서만 지운다(다른 사이트에서는 식별자일 수 있다). bridge 응답과 로그의 원결과 미리보기에는 원래 URL이 남는다.
- `_prioritize_search_results`가 제목 일치와 출처를 보고 결과를 정렬한다. 앞 50건에 공식 플랫폼 URL이 3건 미만이면 뒤쪽의 공식 플랫폼 URL을 최대 부족한 건수만큼 앞 50건 바로 뒤에 붙인다.
- Decoder는 검색 결과를 잘라 프롬프트에 넣는다. 약칭 매핑 근거의 무게는 purpose별 가중치를 따른다.
- 공개 계약은 검색 결과에서 정식 제목과 맞는 공식 상세 URL만 고른다(`_safe_official_detail_url_for_title`). 맞는 URL이 없으면 `_recover_corrected_title_official_url`로 다시 찾는다.
- 위키 근거만 있는 단일 작품 후보는 원문 약칭·독립 단서가 이미 연결된 경우, 제목을 보류하기 전에 공식 작품 상세를 다시 찾는다. 기존 사이트 제한 질의에서 상세 URL을 못 찾으면 `[연재본]`을 검색어에 붙여 찾는다. URL을 바꾸려면 후보 제목과 실제 상세 제목이 정확히 일치해야 한다. 노벨피아 `/viewer/` 회차 URL은 공식 작품 상세의 근거로 쓰지 않는다.
- `grounding/reviewed_work_details.py`에 검토를 마친 작품의 약칭과 원문 단서를 둔다. 등록된 약칭과 구체 단서가 함께 나오면 공개 계약을 적용하기 직전에 공식 상세를 조회한다. 리디렉션 없는 같은 URL에서 활성 웹소설의 정식 제목과 작가가 모두 일치해야 근거를 추가한다. 카카오페이지에서 구조화된 상세를 읽지 못한 경우에도 렌더링 본문에 제목·작가·웹소설 분류·회차 목록이 함께 있어야 한다. 비교·동명 매체와 다른 공식 링크가 있는 글에는 이 경로를 적용하지 않는다. 조회 판정은 `[reviewed_work_detail]` 로그에 남는다.
- 검색 결과가 원문 게시글 제목을 그대로 복제하거나, 원문에 적힌 제목에 근거 없는 판본 표기가 붙어 있어도 이 경로로 정식 작품 상세를 검증할 수 있다. 새로 검증한 근거가 같은 제목·URL의 이전 근거 부족을 해소하면 공개 계약을 다시 판단한다. 실제 충돌은 보류 사유로 남는다.
- 상세 페이지 본문은 `/mcp/fetch`로 가져온다. bridge는 Crawl4AI, httpx, SearXNG `site:` 검색 순서로 시도한다.

### 3.6 관측 지점

- 로그의 `[mcp_search_admission]` 줄에 질의별 대기 시간과 HTTP 시간이 남는다. 11-16 80건 실행에서 검색 395회 중 6.6%만 슬롯을 기다렸다. 대기 시간 합은 33초로, HTTP 시간 합 808초의 4%였다. 클라이언트 동시성 2는 병목이 아니다. 11-26부터 같은 줄에 bridge의 `search_request_id`가 남고, 실패한 요청이면 예외 메시지(`error`)와 오류 응답 본문 앞 200자(`response_head`)도 남는다.
- `search results [...]` 줄에 bridge 원결과 수, 필터 사유, 결과 미리보기가 남는다.
- 결과 행의 `analysis_result.identity.search_health`에 `queries_issued`, `upstream_zero`, `degraded` 등이 남는다. 실패·저하로 끝난 검색이 있으면 글마다 최대 5건의 원인 요약이 `failure_causes`에 남는다. 한 항목은 질의, purpose, `search_request_id`, 원인(호출 예외, 엔진 오류, 무응답 엔진, 헤드리스 오류와 근거 ID, 필터 사유)으로 이뤄진다. 캐시 응답과 재시도 억제로 건너뛴 호출은 넣지 않는다.
- **검색 실패 원인 기록(2026-11-26):** bridge는 검색 응답마다 `search_request_id`를 붙인다. 결과가 비었거나, `degraded`이거나, SearXNG 전송이 HTTP·연결 오류를 냈거나, 헤드리스·직접 검색이 실패한 검색은 stderr에 `[mcp-bridge] search_diagnostic {JSON}` 한 줄을 남긴다. 이 줄에는 사유, 질의와 purpose, 엔진별 무응답 사유, 필터 사유와 미리보기, 전송별 상태·HTTP 코드·오류, 헤드리스 판정 근거가 들어간다. SearXNG가 HTTP 오류나 형식이 틀린 응답을 주면 `search_dispatches`에 본문 앞 300자(`response_head`)를 남긴다. `MCP_SEARCH_SOFT_FAIL=0`이라 HTTP 502를 돌려주는 경우에도 먼저 이 줄을 남긴다. `MCP_SEARCH_DIAGNOSTIC_LOG`에 파일 경로를 주면 같은 줄을 JSONL로도 덧붙인다.
- **브라우저 검색 판정 근거:** browser-search는 차단(`blocked`), 동의 화면(`consent`), JavaScript 요구(`js_required`), 결과 링크가 있는데 0건으로 읽은 경우(`parse_zero`), 결과 링크가 없는 경우(`no_result_links`), 단계별 예외(`error`, 단계는 launch·page·goto·read·parse)를 판정할 때마다 stderr에 `[browser-search] diagnostic {JSON}`을 남긴다. WARP shard는 11-27부터 저장소 `out/browser_search_evidence/browser-search-N`에 JSON, HTML(gzip), 화면을 shard마다 최대 200건 저장한다. 다른 환경의 기본 위치는 컨테이너 안 `/tmp/browser-search-evidence`이다. 응답의 `diagnostics`에 근거 ID가 들어가고, bridge는 이것을 `headless_diagnostics`로 전달한다. `/healthz`의 `diagnostic_counts`와 `last_diagnostic`에서 판정별 횟수를 본다.
- **파이프라인 쪽 원인 기록(2026-11-26):** 작업자 로그의 `[WARN] 검색 품질 저하 감지`, `빈결과 캐시 생략`, `검색 오류` 줄 끝에 `id=`(bridge의 `search_request_id`)와 `cause=`(원인 요약)가 붙는다. 이 ID로 bridge의 `search_diagnostic` 줄을 찾고, 원인 요약의 `evidence=`로 browser-search 근거 파일을 찾는다. bridge 호출 자체가 실패하면 예외 종류, HTTP 상태, 응답 본문 앞부분, 호출 주소를 남긴다. 메시지가 빈 시간 초과도 `error=ReadTimeout`처럼 종류가 남는다. bridge는 502 응답의 `X-Search-Request-Id` 헤더로도 ID를 돌려준다.
- **반영 상태(2026-11-27):** WARP shard bridge 16개는 11-27 00:08 Docker 재시작 때 작업 트리 코드로 다시 떠서 검색 ID와 `search_diagnostic` 줄을 남긴다. shard browser-search 16개는 같은 날 새 이미지(내장 Chromium 146, `init: true`, 근거 디렉터리)로 다시 만들었다. 단일 PC bridge(3354)는 10-13 스냅샷이라 검색 ID가 없다. 11-27부터 배치는 WARP shard로 보낸다(2절). 파이프라인 쪽 기록은 새로 시작하는 실행부터 적용되며, `id=`는 새 코드 bridge를 쓸 때만 채워진다. [반영 기록](../out/search_diagnostics_rollout_20261127/ROLLOUT.json)

## 4. 엔진 상태

2026-11-17에 카나리아 질의 20개(약칭, 약칭+플랫폼, 정식 제목, `site:`)로 두 버전을 번갈아 비교했다. 적중은 정식 제목이나 기대 URL이 결과에 나온 질의 수다.

| 엔진 | 2026.4.22 이미지 | 2026.11.17 이미지 | 판단 |
| --- | --- | --- | --- |
| google | 20개 모두 오류 없이 0건 | 20개 모두 CAPTCHA로 정지 | 이 IP에서는 쓸 수 없다. 운영 설정에서 비활성(`inactive: true`)이다. |
| bing | 질의마다 10건, 적중 1개 | 질의마다 10건, 적중 2개 | 결과 200건 중 33건이 사이트 첫 페이지다. "죽었다 깨어도 수선"에는 윈도우 포럼 글이 나온다. Bing에 직접 보낸 "죽깨수"도 무관한 결과였고, 11-18 WARP 경유에서도 같았다. 그래서 SearXNG나 특정 IP의 문제보다는 자동 요청에 Bing이 주는 응답 문제로 본다. |
| naver | 적중 19개 | 적중 19개 | 관련 결과의 거의 전부를 낸다. 유일한 실패는 "망겜의 성기사"로, 네이버가 웹 문서 대신 웹소설 지식 패널만 보여 준다. |

2026-11-18에는 WARP shard 15·16에서 같은 질의 20개를 엔진 다섯 개에 보냈다. 요청 사이 간격은 3초였다(`out/search_stack_rerun_20261118/verify/canary_engines_shard15_16.txt`). 두 shard의 결과는 다음과 같다.

| 엔진 | 적중 | 공식 상세 적중 | 오류 | 사이트 첫 페이지 URL | 판단 |
| --- | --- | --- | --- | --- | --- |
| google cse | 20/20 | 19/20 | 0 | 2~3 | naver가 놓친 "망겜의 성기사"까지 잡는다. 아카라이브·디시 글도 낸다. 11-18부터 bridge 보조 엔진이다(4.1절). |
| naver | 19/20 | 19/20 | 0 | 0 | 단일 PC 결과와 같다. |
| brave | 6~7 | 3~4 | 13~14 | 0 | 처음 몇 개만 결과를 내고 이후 요청 제한으로 정지된다. |
| bing | 2 | 2 | 0 | 12~28 | 무관한 결과 |
| duckduckgo | 0 | 0 | 19~20 | 0 | CAPTCHA |

google cse는 업스트림 기본 엔진(`google_cse`)이다. 웹사이트에 넣는 Programmable Search 무료 검색창(Standard Search Element)의 응답을 공개 cx(blackle.com)로 읽으므로 API 키도 과금도 없다. Google 공식 문서 기준으로 이 검색창은 무료이고 하루 한도가 없다. 유료인 Custom Search JSON API는 쓰지 않는다. JSON API는 하루 100건까지 무료이고, 그 뒤로는 1,000건당 5달러이며 하루 1만 건이 상한이다. 지금은 신규 가입이 막혔고, 기존 고객도 2027-01-01까지 다른 방식으로 옮겨야 한다. 다만 공식 API가 아니어서 Google이나 cx 소유자가 바꾸면 멈출 수 있다. Google 도움말은 Element V1을 더는 지원하지 않는다고 밝힌다. 내부 API(`v1element`)를 직접 부르면 "Unauthorized access to internal API" 오류가 날 수 있으며, 프로그램 접근에는 공개 JSON API를 쓰라고 안내한다([도움말](https://support.google.com/programmable-search/answer/4542055?hl=en)). 이 엔진은 `cse.google.com/cse/element/v1`을 직접 호출한다. 11-28 3333이 받은 거부는 이 오류가 아니라 "unusual traffic"이었다.

요청이 몰리면 Google이 "unusual traffic from your network"(429)로 막고, SearXNG는 그 엔진을 180초 정지한다. 11-18 시험에서 제한은 WARP 전체가 아니라 출구 주소 단위로 걸렸다(`verify/gcse_burst_shard16.json`).

- **shard 16:** 연달아 보내자 36번째에서 막혔다.
- **shard 8·10:** 같은 /48인 shard 8과 다른 블록인 shard 10은 그 직후에도 정상이었다.
- **shard 2·6:** 같은 /64를 쓰는 두 shard는 A/B 뒤 40분 넘게 함께 막혀 있었다. 막히기까지의 요청 수는 13~36회로 일정하지 않았다. 같은 주소나 /64를 다른 WARP 사용자와 나눠 쓰기 때문으로 본다.
- **shard 1(3333, 11-27·28):** 11-27 19:43:35 KST 시작 헬스체크가 같은 검색어를 1초 안에 12개 shard로 보냈을 때 Google 거부는 shard 1에서만 나왔고, 나머지 11개는 같은 cx로 실패 없이 응답받았다. 11-26 이후 거부 15건이 모두 shard 1에서 나왔고, 16개 shard의 엔진 코드·설정·cx는 같다. 11-28 16:54와 19:03의 실제 CSE 연결은 모두 WARP IPv6로 나갔고, 요청 앞뒤 공인 IPv6는 두 번 다 `2a09:bac1:3f20::22:134`였다. 19:03 요청은 토큰을 새로 받은 뒤에도 거부됐다. 19:36 KST에 사용자 요청으로 warp-1의 WARP를 다시 연결하자 공인 IPv6가 `2a09:bac5:4736:155::22:134`로 바뀌었고, 19:40에 같은 인스턴스·cx·캐시된 토큰·검색어로 보낸 CSE가 4건을 429 없이 돌려줬다. 출구만 바꾼 이 대조로 차단이 cx가 아니라 출구 주소 단위임을 확인했다. 예전 /64(`2a09:bac1:3f20::`)는 warp-16이 함께 쓴다. 다만 막힌 범위가 주소 하나인지 /64 같은 대역인지는 모른다. [shard 간 대조](../out/expanded1000_optimized_20261126/recovery_20261127/cse_parallel_20261128/CSE_EGRESS_CROSS_SHARD_20261128.json) · [16:54 실제 연결](../out/expanded1000_optimized_20261126/recovery_20261127/cse_parallel_20261128/CSE_SAME_QUERY_EGRESS_20261128.json) · [19:03 실제 연결](../out/expanded1000_optimized_20261126/recovery_20261127/cse_parallel_20261128/CSE_SAME_QUERY_EGRESS_20261128_1903.json) · [재연결 전후](../out/expanded1000_optimized_20261126/recovery_20261127/cse_parallel_20261128/CSE_SAME_QUERY_AFTER_WARP_RECONNECT_20261128.json) 같은 날 21:31 8건 배치에서도 새 출구의 CSE 1회가 4건을 받았고 429와 새 쿨다운은 없었다([동일 8건 대조](../out/expanded1000_optimized_20261126/recovery_20261127/cse_parallel_20261128/BATCH_WARP_RECONNECT_COMPARISON.json)).

A/B에서 여러 shard가 같은 분에 막힌 것은 worker들이 같은 단계에서 검색을 동시에 몰아 보냈기 때문이다. 사람이 WARP를 켜고 브라우저로 쓰는 Google 검색은 쿠키·브라우저 동작·요청 속도가 달라 정상이다(사용자 확인). 요청이 몰리면 막히므로 google cse는 bridge 보조 엔진으로만 쓴다(3.4절).

브라우저에서 SearXNG를 직접 쓰는 기본 검색(일반 탭)에는 bing, google cse, naver, brave와 번역·환율 엔진이 들어간다. 사용자가 11-18에 UI에서 본 brave·duckduckgo 오류는 이 기본 검색에서 나온 것이다. duckduckgo는 매번 CAPTCHA라 11-18부터 기본 검색에서 뺐다(`!ddg`로는 쓸 수 있다). brave와 google cse는 요청이 몰리면 잠시 요청 제한 메시지를 보일 수 있다. bridge 검색은 엔진을 직접 고르므로 이 설정의 영향을 받지 않는다.

새 이미지의 업스트림 naver 엔진에는 결과 URL 결함이 있다. 카드에서 처음 나오는 http 링크를 결과 URL로 쓰는데, 그 링크가 사이트 프로필(예: `https://novelpia.com/`)이다. 저장한 네이버 응답으로 확인한 결과는 다음과 같다.

- **`site:novelpia.com 죽었다 깨어도 수선`:** 카드 20개가 URL 2개로 합쳐졌다.
- **`죽깨수`:** 결과 14개 중 9개가 사이트 첫 페이지로 바뀌었다.

[docker/search-core/searxng/engines/naver.py](../docker/search-core/searxng/engines/naver.py)는 제목 span을 감싼 링크를 URL로 쓰도록 이 부분만 고친 파일이다. 같은 응답에서 20개, 14개 결과가 모두 상세 URL을 유지한다.

### 4.1 파이프라인 A/B (2026-11-18)

같은 80건 입력과 옵션으로 일곱 실행을 비교했다. 11-16·11-17 실행은 단일 PC 구성(2026.4.22 이미지, 집 회선 IP)이고, 11-18 네 실행은 WARP shard 12개(2026.11.17 이미지)다. A/B는 bridge 엔진 목록에 google cse만 더해 일반 엔진으로 썼다. 그래서 google cse 정지도 검색 실패로 기록됐다. 최종 구성 실행은 google cse를 보조 엔진으로 두고 shard별 예산·쿨다운을 적용했다(3.4절). 마지막 실행은 최종 구성에 Decoder·AdaptiveChain 수정(6절 12번)을 더한 것이다.

| 실행 | 관련 | 공개 | 검색 수 | 새 결과 0건 | 필터 후 0건 | degraded 검색 |
| --- | --- | --- | --- | --- | --- | --- |
| 11-16 | 28 | 8 | 431 | 86 | 65 | 0 |
| 11-17 BEFORE | 26 | 7 | 420 | 81 | 58 | 0 |
| 11-17 AFTER | 27 | 9 | 458 | 87 | 64 | 0 |
| 11-18 WARP(google·bing·naver) | 25 | 10 | 472 | 97 | 72 | 0 |
| 11-18 WARP + google cse | 32 | 10 | 403 | 47 | 44 | 64(17행, 미회복 4행) |
| 11-18 WARP + google cse 보조 엔진(예산·쿨다운) | 24 | 12 | 381 | 59 | 47 | 0 |
| 위 + Decoder·AdaptiveChain 수정(IPv6 재분배 뒤) | 28 | 13 | 391 | 49 | 45 | 0 |

- **검색 수·새 결과 0건:** 결과 행 `search_health`의 `queries_issued`·`upstream_zero` 합이다.
- **필터 후 0건:** 로그에서 bridge 필터 뒤 결과가 0건이 된 검색 수다.
- **degraded 검색:** `search_health.degraded` 합이다.

google cse는 근거를 크게 늘렸다.

- **좀비수선전(8933008):** 11-16부터 상세 URL이 없어 보류되던 글인데, 문피아 상세를 찾아 처음 공개됐다.
- **망겜의 힐러(11718097):** 첫 11-18 실행에서는 약칭 검색이 무관한 결과만 받아 비관련이 됐다. A/B에서는 문피아·리디 상세를 찾아 공개됐다.
- **망겜의 성기사(11718101):** 어느 실행도 찾지 못한 문피아·리디 상세가 처음 근거에 들어왔다. 공개는 LLM이 글 범위를 맥락용으로 판단해 보류됐다.

공개 수는 같았다. 즉사무림(11718064)은 같은 공식 상세를 갖고도 범위 판단이 달라 빠졌다. 빌환(11718099)은 Decoder 프롬프트가 모델 한도를 넘어 HTTP 400으로 실패한 행이다(6절 12번). 두 행 모두 degraded 검색은 0이었다. degraded 검색이 있던 17행 중 공개를 잃은 행은 없었다.

결론적으로 google cse는 무료로 근거를 늘리지만, 요청이 몰리면 정지되므로 보조 엔진으로 채택했다. 정지된 동안의 검색은 naver·bing 결과만 쓰고 실패로 치지 않는다. 11-18 16:00에 shard 1이 정지된 상태에서 bridge 검색이 `degraded=false`로 naver 결과를 유지하는 것을 확인했다(`verify/bridge_optional_live.json`).

최종 구성 실행(11-18 18:17)은 degraded 검색 없이 공개 12건으로 여섯 실행 중 가장 많았다.

- **공개 증가:** 망겜의 성기사가 처음 공개됐고 좀비수선전도 다시 공개됐다. 두 행의 문피아 상세는 google cse 결과로 들어왔다. 즉사무림·빌환의 회복은 LLM 판단 변동과 Decoder 실패 위치가 바뀐 결과로 본다.
- **검색 지표:** 새 결과 0건 검색은 59회로 A/B(47회)보다 많았다. google cse를 넣은 검색이 352회 중 119회뿐이었기 때문이다.
- **막힌 shard:** Google에 막힌 shard 7개(2·3·4·5·7·8·9)는 런 내내 풀리지 않아 쿨다운으로 대부분 건너뛰었다. 정상 shard 5개가 google cse 결과 88회를 냈다.
- **빠진 행:** 망겜의 힐러는 상세가 있었지만 LLM이 글 범위를 맥락용으로 판단해 빠졌다. 관련 수(24)가 줄어든 것은 공개된 적 없는 8행의 LLM 판단 변동이다.
- **LLM 호출 실패:** 1건은 Decoder 프롬프트가 모델 한도를 넘은 것이다(6절 12번, 11-18에 고침).

Decoder·AdaptiveChain 수정 뒤 실행(11-18 21:26)은 공개 13건으로 일곱 실행 중 가장 많았고, LLM 호출 701회가 모두 성공했다. Decoder 프롬프트는 최대 13만 자였다.

- **검색 조건:** 이때는 WARP 채팅이 IPv6 /64 재분배를 마친 뒤라 Google에 막힌 shard가 1~2개뿐이었다. 그래서 google cse가 검색의 62%에 쓰였다(최종 구성 실행 34%).
- **행 변화:** 괴담 동아리가 처음 공개됐고 망겜의 힐러가 다시 공개됐다. 좀비수선전은 그 글의 검색이 1회뿐이라 빠졌다. 검색 조건과 LLM 판단이 함께 바뀌었으므로, 공개 수 차이를 코드 수정의 효과로 나누지 않는다.

근거 파일은 다음과 같다(모두 `out/search_stack_rerun_20261118/` 아래).

- **실행 기록:** `PROCESS.json`, `ab_googlecse/PROCESS.json`, `final_optional_budget/PROCESS.json`, `decoder_fix_check/PROCESS.json`, `final_adaptive_summary/PROCESS.json`
- **비교 결과:** `compare/compare_search.json`, `compare/compare_final.json`(여섯 실행), `compare/compare_adaptive.json`(일곱 실행, Decoder 프롬프트 크기·LLM 실패 포함)
- **보고서:** `REPORT_KO.md`

실행마다 LLM 판단이 흔들리므로, 공개 수 차이 1~2건은 검색 효과로 단정하지 않는다.

## 5. 검색 코어 업그레이드

### 5.1 구성 파일

| 파일 | 내용 |
| --- | --- |
| [compose.yml](../docker/search-core/compose.yml) | 운영 SearXNG 정의. 태그와 digest를 함께 고정하고 직전 버전을 `# previous-image:` 줄에 둔다. |
| [searxng/settings.yml](../docker/search-core/searxng/settings.yml) | 업스트림 기본값 위에 덮어쓰는 설정. limiter 끔, JSON 허용, google 비활성, 브라우저 기본 검색에 bing·naver 포함, duckduckgo는 기본 검색에서 제외 |
| [searxng/engines/naver.py](../docker/search-core/searxng/engines/naver.py) | 결과 URL 선택을 고친 naver 엔진. 머리말에 업스트림 원본의 SHA256이 있다. |
| [canary_queries.json](../docker/search-core/canary_queries.json) | 버전 비교 질의 20개와 기대 제목·URL |
| `.env` | `SEARXNG_SECRET`. Git에서 제외되며 `python tools/search_core.py env`가 만든다. |

### 5.2 명령

```powershell
python tools/search_core.py status                       # 고정 버전, 운영 컨테이너, 최신 태그, 실행 중인 파이프라인
python tools/search_core.py upgrade                      # 게시 후 24시간 지난 최신 태그를 비교하고 통과하면 승격
python tools/search_core.py upgrade --min-age-hours 0    # 방금 나온 태그도 후보로 쓴다
python tools/search_core.py upgrade --no-promote         # 비교까지만 한다
python tools/search_core.py canary --url http://127.0.0.1:19000
python tools/search_core.py canary --url http://127.0.0.1:19016 --engines "naver,bing,google cse"   # 엔진을 골라 비교
python tools/search_core.py rollback                     # compose에 기록된 직전 버전으로 되돌린다
python tools/search_core.py sync-shards                  # 실행 중인 WARP shard SearXNG를 고정 버전으로 다시 만든다
```

`upgrade`는 다음 순서로 진행한다.

1. `expert_main.py` 프로세스가 있으면 아무것도 바꾸지 않고 `DEFER`로 끝낸다. 승격 직전에도 한 번 더 확인한다. 프로세스 목록을 읽지 못해도 실행 중으로 본다.
2. Docker Hub에서 날짜형 태그(예: `2026.11.17-cf3c20177`) 중 최신 것을 고른다. 운영 버전과 같으면 `SKIP`이다.
3. 후보 이미지를 받고, 업스트림 `naver.py`가 패치 기준과 달라졌는지 보고서에 남긴다.
4. 운영 SearXNG(19000)를 기준으로 쓴다. 꺼져 있으면 켠다. 후보는 19090 포트에 `--rm` 컨테이너로 띄운다. 후보에서는 google만 다시 켜서 회복 여부를 관찰한다.
5. 카나리아 질의를 기준과 후보에 번갈아 보낸다. 요청 사이에는 1.5초를 쉰다.
6. 아래 기준으로 판정한다. `PROMOTE`면 compose 고정값을 바꾸고 운영 컨테이너를 다시 만든다.
7. 승격 뒤 `/healthz`, 이미지 digest, 빠른 카나리아 6개, bridge 검색 2개를 확인한다. bridge가 꺼져 있었으면 확인할 때만 켠다. 하나라도 실패하면 원래 정의로 되돌리고 `ROLLED_BACK`으로 끝낸다.
8. 승격하면 실행 중인 WARP shard SearXNG도 `sync-shards`로 같은 버전으로 다시 만든다. 동기화가 실패하면 보고서 사유에 남기고 종료 코드 2로 끝낸다. `rollback`도 끝에 같은 동기화를 한다.
9. 처음에 꺼져 있던 컨테이너는 다시 끈다.

보고서는 `out/search_core_upgrades/<시각>/`의 `report.md`와 `report.json`에 남는다. 같은 폴더의 `PROCESS.json`에는 포트·컨테이너·도구 PID가, `trial-settings.yml`에는 후보 설정이 남는다.

### 5.3 판정 기준

판정에는 운영에서 결과를 내는 엔진(bing, naver)만 쓴다. google은 후보 시험에서만 켜서 관찰하고, google cse는 bridge 보조 엔진이라 적중·오류만 보고서에 남긴다. 아래 중 하나라도 해당하면 `HOLD`로 운영 버전을 유지한다.

| 항목 | 보류 조건 |
| --- | --- |
| 요청 실패 | 후보의 실패 요청이 질의 수의 5분의 1을 넘음(20개면 5건 이상) |
| 적중 | 운영 엔진 합산, bing, naver 중 하나라도 기준보다 2개 이상 적음 |
| 공식 상세 적중 | bing이나 naver가 기준보다 2개 이상 적음 |
| 엔진 오류 | bing이나 naver가 기준보다 2건 이상 많음. 엔진 하나의 오류가 파이프라인에서는 검색 전체의 실패가 되기 때문이다. |
| 사이트 첫 페이지 URL | 기준보다 4건 이상 많음. 파서가 상세 URL을 놓쳤다는 신호다. |
| 적중 엔진 없음 | 후보에서 적중을 낸 운영 엔진이 없음 |

### 5.4 정기 점검

Codex 자동화가 매주 월요일 오전 9시에 이 절의 `upgrade`를 실행하고, 결과를 이 작업을 설정한 채팅에 남긴다. 파이프라인이 돌고 있으면 바꾸지 않고 미루며(`DEFER`), 새 태그가 없으면 짧게 끝낸다. 보류가 나오면 보고서의 사유를 보고 손으로 판단한다. 주로 확인할 것은 다음 세 가지다.

- **naver 패치 기준:** 업스트림 `naver.py`가 바뀌었다면, 새 원본에 같은 수정(제목 링크를 URL로 사용)을 다시 적용하고 머리말의 SHA256을 고친다.
- **엔진 오류 증가:** 새 버전에서 엔진이 막히는지, 일시적인지 본다.
- **google 회복:** 관찰 결과가 오류 없이 적중을 내면, 운영 설정에서 google을 다시 켤지 검토한다.

### 5.5 예전 정의로 되돌리기

`rollback`은 compose에 기록된 직전 이미지로 돌아간다. 2026.4.22 이미지는 예전에 233b worktree의 naver 패치와 함께 쓰였다. 그 구성 그대로 되돌리려면 보존 중인 예전 compose 파일과 overlay 파일이 있는 경로(`$LegacyRoot`)를 지정해 서비스를 다시 만든다. 이 명령은 예전 이미지(`sha256:37c616a7…`)가 로컬에 남아 있어야 한다.

```powershell
$LegacyRoot = "<보존된 233b worktree 경로>"
docker compose -p novel-research-233b-20260906 `
  -f "$LegacyRoot\out\actual_expert_main_20260906\runtime\compose.yml" `
  -f "$LegacyRoot\out\autonomous_improvement_20260906\search\runtime_overlay.json" `
  up -d --no-deps searchxng
```

### 5.6 OpenSERP 파일럿

OpenSERP 0.8.19 Google raw 모드를 로컬 비교에 쓸 수 있다. [별도 Compose](../docker/search-core/openserp.compose.yml)는 기본 `127.0.0.1:19090`에만 포트를 연다. 외부 요청은 파일럿 컨테이너의 네트워크에서 나간다. 기존 WARP shard와 출구가 다르면 A/B 결과에 출구 차이를 기록한다.

```powershell
docker --context desktop-linux compose -f docker/search-core/openserp.compose.yml up -d --build --wait
Invoke-RestMethod http://127.0.0.1:19090/health
```

호스트 bridge에서 비교하려면 bridge 시작 전에 `MCP_OPENSERP_GOOGLE_URL=http://127.0.0.1:19090`을 지정한다. 컨테이너 bridge의 경우에는 해당 컨테이너에서 연결할 수 있는 신뢰된 HTTP(S) 주소가 필요하다. URL에는 경로, 사용자 정보, 질의 문자열을 넣지 않는다. 빈 값이면 기존 SearXNG 설정으로 동작한다. 파일럿은 bridge 하나로 운용하며, 여러 bridge를 함께 쓰는 구성은 프로세스 간 예산 공유를 추가한 뒤 검증한다.

파일럿 bridge에서는 SearXNG 엔진으로 네이버·Bing을 두고, 검색을 한 페이지와 bridge 재시도 0회로 제한한다. Google·Google CSE 요청은 OpenSERP의 Google 요청 한 번으로 대체한다. 이 요청에는 검색 결과 링크 재해석과 본문 추출을 끈다. 요청 제한에 걸리면 `Retry-After`와 보조 엔진 쿨다운에 따라 해당 수집기를 쉰다. `MCP_OPENSERP_GOOGLE_TIMEOUT_SEC` 기본값은 5초다. SearXNG 처리 후 남은 검색 시간이 더 짧으면 그 범위에서 요청하거나 생략한다.

호스트 bridge로 확인할 때 사용할 설정은 다음과 같다. 실행 예시는 기존 SearXNG가 `19000`에서 응답하는 구성 기준이다.

```powershell
$env:PYTHONPATH = (Resolve-Path -LiteralPath 'src').Path
$env:SEARCHXNG_URL = 'http://127.0.0.1:19000'
$env:SEARCHXNG_URLS = 'http://127.0.0.1:19000'
$env:MCP_SEARCH_ENGINES = $env:MCP_SEARCH_FALLBACK_ENGINES = 'naver,bing'
$env:MCP_SEARCH_MAX_PAGES = '1'
$env:MCP_SEARCH_MAX_RETRIES = '0'
$env:HEADLESS_SEARCH_ENABLED = '0'
$env:MCP_DIRECT_SEARCH_FALLBACK = '0'
$env:MCP_OPENSERP_GOOGLE_URL = 'http://127.0.0.1:19090'
$env:MCP_SEARCH_OPTIONAL_BUCKET = '1'
.\.venv312\Scripts\python.exe -m uvicorn llm_batch.mcp_bridge.server:app --host 127.0.0.1 --port 19091
```

다른 터미널에서 `127.0.0.1:19091/mcp/search`의 `search_dispatches`를 확인한다. `/health`에서 Google이 `ready`여도 실제 검색 성공 여부는 검색 응답으로 확인한다. 시험 뒤 bridge를 종료하고 `docker --context desktop-linux compose -f docker/search-core/openserp.compose.yml down`으로 파일럿을 내린다. [검증 결과](devs/SEARCH_CORE_IMPROVEMENT_STATUS_KO.md#검증-결과)

## 6. 알려진 약점과 개선 과제

중요도 순서다. 1~3번은 검색 결과의 품질을, 4~6번은 판단 근거의 신뢰도를, 7~11번은 운영과 실험 재현성을 다룬다. 12번은 가져온 페이지를 LLM에 넘기는 단계의 문제이고, 13번은 공개하는 URL 형태의 문제다. 14번은 브라우저 검색 경로의 판정과 실행 문제다.

**무료 구성 원칙(2026-11-18 사용자 조건).** 검색 스택은 비용 없이 구축한다. SearXNG·Crawl4AI는 자체 호스팅 오픈소스이고, WARP는 16개 shard 모두 Cloudflare Free 계정(`warp=on`, 라이선스 키 없음)이다. google cse 엔진도 API 키나 과금 없이 공개 검색창 응답을 읽는다. 유료 API(Brave Search API, Google Custom Search JSON API의 무료 한도 초과분 등)와 유료 라이선스는 후보에서 뺀다.

1. **관련 결과를 내는 엔진이 naver 하나다.** google은 CAPTCHA, bing은 무관한 결과다(4절). naver 차단이나 페이지 구조 변경이 생기면 검색 전체가 무너진다.
   - **google cse:** 11-18 A/B 뒤 bridge 보조 엔진으로 채택했다(4.1절). 결과 0건 검색이 절반으로 줄었다. 같은 날 shard별 예산과 실패 뒤 쿨다운을 넣었다(3.4절). 같은 IPv6 주소나 /64를 나눠 쓰는 shard 사이의 합산 제한은 없으므로, 그런 shard는 쿨다운에 의지한다.
     - **최종 구성 80건 실행:** Google에 막힌 shard 7개가 런 내내 풀리지 않아, google cse는 정상 shard 5개에서만 결과를 냈다. 막힌 shard의 IPv6를 바꾸거나, 막힌 shard의 google cse 요청을 정상 shard로 넘기는 방안이 남았다. 11-28 3333에서는 WARP 재연결로 IPv6를 바꾸자 바로 CSE 결과가 돌아왔다. 주소를 바꿔 Google 차단을 비켜 간 것이므로 새 주소도 요청이 몰리면 다시 막힐 수 있다.
   - **카카오 Daum 검색 API:** 웹·블로그·카페·책 검색을 공식 쿼터 안에서 쓸 수 있다.
   - **NAVER 검색 API(API HUB):** 결과 저장과 AI 입력·평가 용도에 제한이 있어 현재 웹소설 판정 파이프라인의 대체 경로로 쓰기 어렵다. [NAVER API HUB 이용약관 개정 공지](https://www.ncloud.com/support/notice/all/2243)
   - **Brave Search API:** 유료라 쓰지 않는다(아래 무료 구성 원칙).
   - **bing:** 요청 엔진에서 뺄지는 A/B로 확인한다. 적중은 20개 중 1~2개뿐이고 결과 대부분은 필터 부하와 잡음이다.
   - **로컬 작품 카탈로그:** 웹 검색 의존을 근본적으로 줄인다(9번).
2. **엔진 하나의 오류가 검색 전체를 실패로 만든다.** `_search_with_meta_legacy`는 `unresponsive_engines`가 하나라도 있으면 그 검색을 `ERROR`로 닫는다. google을 운영 설정에서 빼야 했던 이유다. 다른 엔진이 결과를 냈다면 부분 성공으로 기록하고, 엔진별 상태를 따로 남기는 편이 맞다. bridge의 `engine_errors`는 SearXNG 응답에 없는 `errors` 키를 읽어 늘 빈 목록이다.
   - **11-18 일부 조치:** bridge에 보조 엔진 설정(`MCP_SEARCH_OPTIONAL_ENGINES`)을 넣었다. 보조 엔진이 멈춘 검색은 나머지 엔진 기준으로 판단하고, 기본 엔진(naver·bing)의 오류는 여전히 실패로 닫는다. 파이프라인 쪽 부분 성공 기록은 그대로 남은 과제다.
3. **bridge 필터가 약칭 probe의 정답 공식 상세를 버린다.** `title_anchor_exact_probe`, `title_anchor_official_probe`, `alias_raw_probe`, 복구 계열 purpose는 `_PURPOSE_RELAXED_TITLE_RESOLUTION`에 없다. "죽깨수 노벨피아"에서는 노벨피아가 일반어라 빠지므로 핵심 토큰이 "죽깨수"만 남는다. 그래서 `죽었다 깨어도 수선` 상세 페이지가 `token_mismatch:official`로 빠졌다.
   - **사례(11-16 80건 실행):** 망겜성→망겜의 성기사, 마좋좋좋→마법 좋아좋아좋아, 나혼렙→나 혼자만 레벨업.
   - **현재 구조:** Orchestrator는 `KNOWN_ABBREVIATIONS`에 든 약칭만 다시 회수한다.
   - **제안:** 공식 상세 결과의 제목 어절 첫 글자나 초성이 약칭과 맞으면 약한 일치 표시와 함께 남긴다. `_is_word_initial_title_abbreviation`을 재사용하고, 공개 판단은 뒤의 fail-closed 게이트에 맡긴다. purpose 이름표도 bridge·Orchestrator·Decoder가 한 곳을 보게 맞춘다.
4. **검색 건강 지표가 실제 상태를 드러내지 못한다.**
   - **놓친 장애:** google은 오류 없이 0건을 냈고 `degraded`는 0이었다(11-16 실행 로그 확인). 그래서 엔진 하나가 빠진 사실이 드러나지 않았다.
   - **이름과 다른 의미:** `upstream_zero`는 새로 추가된 결과가 0건인 경우를 세므로 중복만 돌아온 검색도 포함한다. `queries_issued`에는 캐시 히트도 들어간다.
   - **제안:** 엔진별 결과 수와 0건 비율을 `search_health`에 남긴다. 정기 카나리아(5.4절)로 조용한 실패를 잡는다.
5. **질의가 엔진 특성을 반영하지 않는다.**
   - **site: 형태:** 실행마다 경로 지정, 괄호 OR, 꼬리 OR이 섞인다. Phase34.5가 만드는 괄호 OR 형태에는 재정렬이 감점을 준다.
   - **엔진별 처리:** naver는 `site:novelpia.com` 질의에 해당 사이트 결과 20건을 냈다. bing은 무관한 결과를 냈다.
   - **원문 조각:** "어떻게 노벨피아" 같은 조각이 질의가 된다.
   - **길이 제한 불일치:** Gatekeeper 프롬프트는 50자 이하를 요구하지만 코드는 180~260자까지 허용한다.
   - **제안:** 엔진별 질의 규칙을 두고 카나리아의 질의 종류별 적중으로 검증한다.
6. **복구 검색이 예산 밖에서 돈다.** `title_alias_platform_recall`과 `_recover_corrected_title_official_url`은 `_search_with_meta`를 직접 불러 purpose 상한, 조기 중단, 재정렬을 거치지 않는다. 같은 예산 장부에 넣거나 bounded 실행기로 보낸다.
7. **실행 정의가 흩어져 있다.**
   - **단일 PC 구성:** bridge와 Crawl4AI는 `out/` 아래와 다른 worktree의 파일로 정의돼 있다. bridge의 직접 HTML 폴백은 특정 run과 글에 묶여 있다.
   - **저장소 기본값:** 저장소 `docker-compose.yml`과 shard 템플릿의 bridge 기본값(재시도 1, 2페이지, soft fail, 헤드리스 폴백)은 검증 실행 값과 다르다. shard는 11-18부터 검색 코어 이미지와 저장소 `src/`를 쓰지만, bridge 검색 설정(엔진 목록과 보조 엔진 포함)은 다시 만들 때마다 환경 변수로 넣어야 한다([검색·WARP 운영 안내](warp_sharding.md#검색-코어와-맞추기)의 명령).
   - **고정하지 않은 이미지:** shard의 `crawl4ai`는 `latest`를 쓴다. `browser-search` 이미지는 07-08 빌드 그대로이며, 검증 실행에서는 헤드리스 폴백을 끈다.
   - **제안:** 검증 실행 값을 shard 템플릿 기본값으로 올릴지 결정한다. 단일 PC의 두 서비스도 `docker/search-core/`로 옮긴다.
8. **naver 웹소설 지식 패널을 해석하지 않는다.** "망겜의 성기사"처럼 작품명을 정확히 넣으면 네이버가 웹 문서 대신 웹소설 지식 패널(`_kgs_webnovel`)을 보여 준다. 그래서 결과가 0건이 된다. naver 엔진 패치에서 이 패널의 정식 제목과 플랫폼 링크를 읽으면 정확한 제목 확인 질의를 살릴 수 있다.
9. **검색 응답을 기록하고 다시 쓸 수 없다.** bridge와 클라이언트에 응답 캐시가 없어서, A/B 실행마다 실시간 검색 변동이 섞인다. 같은 입력의 좀비수선전은 10-13에는 공개됐지만, 11-16에는 공식 URL 근거를 얻지 못해 빠졌다. (질의, 엔진, 언어, 날짜) 단위로 응답을 기록하고 재생하면 코드 효과와 검색 변동을 나눠 볼 수 있다. 장기적으로는 로컬 작품 카탈로그(문피아·카카오페이지·리디 사이트맵, Pickvel 수집 데이터, slang_db)를 1차 후보 회수에 쓴다. 이미 있는 BM25 SHADOW 인터페이스(`runtime/candidate_retrieval.py`)에 연결하면 웹 검색은 확인과 새 약칭 발견을 맡게 된다.
10. **bridge가 직접 보내는 요청은 WARP를 거치지 않는다.** bridge는 shard의 WARP namespace 밖에 있다. 그래서 `/mcp/fetch`가 Crawl4AI 다음에 쓰는 httpx 폴백과 직접 HTML 검색 폴백이 호스트 IP로 나간다. bridge도 WARP namespace에 넣거나, 폴백을 Crawl4AI로만 보내는 방안을 검토한다.
11. **WARP shard의 IPv4 출구가 하나다.** 16개 shard 모두 IPv4로는 `104.28.211.29`로 나간다. 네이버·노벨피아·문피아처럼 IPv4만 있는 사이트에는 shard를 나눈 효과가 없다. 지금까지 네이버 쪽 제한은 보지 못했지만, 큰 실행에서는 부하가 한 IP로 모인다. 무료 WARP 등록 16개가 모두 같은 IPv4를 받았으므로 등록을 늘려도 나아지지 않는다. IPv6도 공용 풀에서 나와 shard끼리 같은 주소를 받을 때가 있다. 네이버 공식 검색 API(무료, 하루 25,000회)를 함께 쓰는 방안을 검토한다.
12. **가져온 문피아 상세가 Decoder 프롬프트를 넘치게 했다(11-18 고침).** bridge `/mcp/fetch`는 문피아 상세의 저자 근거를 `structured_info.author_byline`에 담는다. 이 값의 `source_text`는 페이지 HTML 전체(19만~26만 자)다. 오케스트레이터의 주 fetch 경로는 모델에 넘기기 전에 이 값을 요약하지만, AdaptiveChain 경로는 가져온 결과를 그대로 `ctx.fetched_page_info`에 넣는다. Decoder는 FETCHED PAGE INFO를 만들 때 `structured_info` 값을 자르지 않았다. 그래서 이런 상세 2개면 프롬프트가 모델 한도(256k 토큰)를 넘고 vLLM이 HTTP 400을 돌려줬다.
   - **사례:** 11-18 A/B의 빌환과 최종 실행의 좀비수선전 Decoder 호출이 이렇게 실패했다. 공용 fetch 캐시에 이런 항목이 50개 있고, google cse가 문피아 상세를 더 자주 찾을수록 잦아진다.
   - **수정:** Decoder가 `structured_info`를 `model_facing_author_metadata`로 요약해 저자 근거는 위치·지문·상태만 넣고, 값마다 1,500자에서 자른다(`tests/test_decoder_fetched_page_prompt.py`). `ctx`의 원문은 그대로 남는다.
   - **확인:** 실패했던 두 글만 다시 돌렸다. 같은 문피아 상세(484481, 487630)를 가져온 Decoder 프롬프트가 554,675자에서 79,636자로 줄었고, LLM 호출 33회가 모두 성공했다(`out/search_stack_rerun_20261118/decoder_fix_check/PROCESS.json`).
   - **AdaptiveChain(11-18 고침):** `adaptive_chain_fetch`로 가져온 결과를 넣는 세 곳도 주 경로처럼 저자 근거를 다시 확인·요약한 복사본을 넣는다(`Orchestrator._model_facing_fetch_result`, `tests/test_orchestrator_adaptive_fetch_entry.py`). `text`·전송 메타 같은 최상위 값과 캐시의 원본 응답은 그대로다. 저자 관찰 기록은 지금처럼 주 경로 fetch만 남긴다.
   - **source-bound 직접 상세(11-19 고침):** `_resolve_source_bound_direct_details`도 채택 판정은 지금처럼 원본 응답으로 하고, `ctx.fetched_page_info`에는 같은 `_model_facing_fetch_result` 복사본을 넣는다. 그래서 `fetched_page_info`로 들어가는 fetch 결과는 모두 저자 근거가 요약된 상태다. 다시 만들 수 없는 저자 근거는 주 경로처럼 복사본에서 저자를 지운다.
13. **공식 URL에 추적용 쿼리가 남았다(11-19 고침).** 11-18 Decoder·AdaptiveChain 수정 뒤 80건 실행에서 google cse가 `https://novelpia.com/novel/233173?sid=bnr_novel_233173`(노벨피아 배너 유입값)을 돌려줬다. 이 URL이 검색 근거·fetch·`heretic_url`을 거쳐 죽었다 깨어도 수선의 공식 URL과 최종 판정 문구에 그대로 공개됐다. `promotion_gate.TRACKING_QUERY_KEYS`는 URL을 비교할 때만 쓰여 공개 URL 자체는 바꾸지 않았다.
   - **수정:** 3.5절처럼 검색 결과가 들어올 때 추적용 쿼리를 지운다(`tests/test_search_tracking_query.py`). 공개 계약은 후보 URL을 그대로 내보내는 지금 구조를 유지한다.
   - **확인:** 그 실행의 실제 URL과 제목으로 테스트했다. 검색 응답은 실행마다 달라 다시 돌려도 같은 URL이 나온다는 보장이 없어 80건은 다시 돌리지 않았다.
14. **브라우저 검색이 정상 Google 결과를 차단으로 판정했다(11-26 판정 수정, 나머지 과제).** WARP shard 15에서 CloakBrowser로 받은 Google 화면 4건은 모두 HTTP 200 정상 결과였다. 예전 판정은 HTML 전체에서 `/sorry/`·`captcha` 같은 글자를 찾았는데, 정상 화면의 인라인 스크립트에 `/sorry/index`와 `hasCaptchaSupport`가 있어 4건 모두 차단이 됐다. 차단 판정은 Google 경로를 2시간 멈추고 근거를 남기지 않았다. 화면과 HTML은 `out/google_block_page_20261126/`에 있다. [실행 기록](../out/google_block_page_20261126/PROCESS.json)
   - **수정:** 판정을 최종 URL(`/sorry`), 상태 429, CAPTCHA 폼·reCAPTCHA 요소로 바꾸고, 화면 문구는 결과 링크가 없을 때만 본다. 판정마다 근거를 남긴다(3.6절, `tests/test_search_core_diagnostics.py`). 저장한 실제 화면 4건은 모두 정상으로 판정된다.
   - **남은 과제 1. 결과 링크 형식:** Google 결과 링크가 `/goto?url=CAES...` 형식이라 실제 주소가 HTML에 없다. 지금 파서는 `/url?q=`만 풀기 때문에 결과를 0건으로 읽는다(`parse_zero`). 공식 플랫폼·위키 결과만 골라 리디렉트를 따라가는 방안을 검토한다.
   - **남은 과제 2. 검색 모드:** 지금은 웹 탭(`udm=14`)으로 검색한다. 전체 탭은 같은 질의에서 노벨피아 상세를 1위로 보여 주고 AI 개요에 작가·플랫폼을 요약했다. 카나리아로 두 모드를 비교한 뒤 정한다.
   - **해결(11-27). shard 이미지:** 07-08 이미지의 `/usr/bin/chromium`은 실행 직후 SIGTRAP으로 종료돼 네이버 브라우저 검색이 동작하지 않았다. 11-27에 cloakbrowser 0.4.8의 내장 Chromium 146을 쓰는 이미지로 16개를 다시 만들고 compose에 `init: true`를 넣었다. shard 15 확인 검색에서 네이버가 노벨피아 상세를 1위로 포함한 5건을 10초 만에 돌려줬고, 검색 뒤 좀비 프로세스는 0개였다.
15. **shard SearXNG의 Bing 무응답(11-27 관측, 원인 미확인).** WARP shard 검증 배치에서 검색 6회가 `unresponsive=bing: 구문 분석 오류`로 저하 판정을 받았다. 다른 엔진 결과가 있어 결과는 비지 않았지만 글별 `search_health`에는 저하로 집계된다. Bing 응답 형식이 바뀐 것인지 WARP 출구에서만 생기는지 확인하고, 보조 엔진으로 돌릴지 정한다. [검증 기록](../out/search_diag_shard_batch_20261127/VERIFY.json)

