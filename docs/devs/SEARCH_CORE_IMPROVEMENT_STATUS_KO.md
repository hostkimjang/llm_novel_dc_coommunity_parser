# 검색 코어 기능 개선 현황

2026-12-13에는 파서 Git `05e72dd`의 브라우저 연동과 독립 search-core `db215e1`의 MCP 브리지 개선을 한 작업 트리에 합쳤다. 두 서비스가 `src/solverkit`을 공유한다. 게이트를 켜면 엔진과 주소별 대기 시간을 전송 전에 확인하고, 브라우저가 새로 보고한 차단만 집계한다. 기존 검색 진단, CSE 예산과 본문 수집을 유지한다. Python 3.10과 3.12의 검색 회귀, 네트워크를 차단한 Docker 확인까지 마쳤다. 기본 설정은 꺼짐이며 실행 중인 서비스와 샤드 설정은 변경하지 않았다. [설정과 진단](BROWSER_SEARCH_SOLVER_KO.md) · [검증 범위와 남은 실패](VERIFICATION_RESULTS.md#2026-12-13-search-core-브리지와-브라우저-통합)

2026-11-27에 WARP shard에 반영했다. bridge 16개는 00:08 Docker 재시작 때 작업 트리 코드로 다시 떠서 응답마다 `search_request_id`를 붙이고, 결과가 빈 검색은 `search_diagnostic` 줄을 남긴다. 실제 질의로 두 경우를 확인했다. browser-search 16개는 내장 Chromium 146과 `init: true`, 근거 디렉터리(`out/browser_search_evidence/browser-search-N`)로 다시 만들었다. shard 15 확인 검색에서 Google은 `parse_zero` 근거 파일을 남겼고, 네이버는 노벨피아 상세를 포함한 5건을 돌려줬다. 단일 PC bridge(3354)는 10-13 스냅샷이다. 같은 날 사용자 결정(A안)에 따라 다음 배치부터 WARP shard를 쓴다. 8건 검증 배치에서 검색 100회가 모두 shard로 나갔고, 결과가 빈 검색 26건의 작업자 로그 줄이 모두 `id=`와 `cause=`를 남겼으며, 26건 모두 bridge 기록과 ID·필터 사유가 일치했다. 글별 `failure_causes`는 3건에 남았고 원인은 모두 shard SearXNG의 Bing 무응답(`구문 분석 오류`)이었다. [반영 기록](../../out/search_diagnostics_rollout_20261127/ROLLOUT.json) · [검증 기록](../../out/search_diag_shard_batch_20261127/VERIFY.json)

2026-11-26에 검색 실패 원인 기록을 추가하고 브라우저 검색의 Google 차단 판정을 고쳤다. WARP shard 15에서 받은 정상 Google 결과 4건이 모두 차단으로 판정되고 있었다. 이제 bridge와 browser-search는 실패·차단·0건 판정마다 근거를 남긴다. 파이프라인도 저하·빈 결과·호출 오류 로그와 글별 `search_health.failure_causes`에 원인을 남기고, bridge 기록과는 `search_request_id`로 잇는다. 직전 500건 실행에서는 저하 경고 90줄과 글별 저하 기록 115건 중 원인이 남은 것이 하나도 없었다. 저장한 실제 화면 4건은 모두 정상으로 판정됐다. 검색 경로를 쓰는 테스트 246개 중 245개, 파이프라인 대형 회귀 752개 중 749개가 통과했다. 실패한 4개 중 3개는 이번 변경을 되돌린 코드에서도 실패했고, 1개는 `expert_main.py`의 `_publication_config_hash` 이름 오류로 검색 코드와 관계없다. 같은 shard의 스모크 시험에서는 Google 결과 링크를 0건으로 읽은 근거(`parse_zero`)와 네이버 Chromium의 SIGTRAP 실행 실패가 근거 파일로 남았다. 운영 반영은 11-27에 했다. [판정 오류와 남은 과제](../search_stack.md#6-알려진-약점과-개선-과제) · [관측 지점](../search_stack.md#36-관측-지점) · [실행 기록](../../out/google_block_page_20261126/PROCESS.json)

2026-11-24에 브리지 준비 상태 오판정을 수정했다. 브라우저의 HTTP 200 응답에 `blocked`가 들어 있으면 해당 경로를 준비 상태에서 제외한다. 수정 전과 후를 같은 API 회귀 테스트로 확인했다. [준비 상태 회귀 검증](#준비-상태-회귀-검증)

2026-11-23 기준으로 MCP bridge의 요청 예산과 실패 기록을 고쳤다. OpenSERP 0.8.19를 선택형 Google 수집기로 연결했다. 운영 WARP shard 1에서 raw 모드는 API 403, 브라우저 모드는 504를 반환했다. 두 모드에서 유효한 검색 결과를 얻지 못해 **운영 도입을 보류한다.** [실검색 진단](#openserp-실검색-진단과-운영-판단) · [운영 WARP shard 1 단건 시험](#운영-warp-shard-1-단건-시험) · [추가 개발 계획](SEARCH_CORE_DEVELOPMENT_PLAN_KO.md)

## 이번에 반영한 기능

| 개선 항목 | 동작과 확인 범위 |
| --- | --- |
| 보조 엔진 전송 예산 | 페이지와 재시도별로 요청 직전에 차감한다. 보조 엔진만 남은 요청이 예산 또는 쿨다운으로 전부 빠지면 전송을 생략하고 미완료로 기록한다. |
| 페이지별 오류와 부분 결과 | 추가 페이지 오류와 보조 엔진 쿨다운을 응답에 반영한다. 앞 페이지의 결과는 보존한다. 필수 엔진 오류와 보존한 결과가 함께 있으면 `partial=true`를 반환하고 기존 파이프라인의 검색 완료 판정을 유지한다. |
| 요청 진단 | `search_dispatches`에 수집기, 시도, 페이지, 요청 엔진, 실제 전송 엔진, 보류 사유, 응답 건수와 오류를 남긴다. SearXNG가 엔진의 결과를 반환하지 않고 오류도 주지 않은 경우에는 이 기록만으로 정상 0건을 확정할 수 없다. |
| OpenSERP 파일럿 | `MCP_OPENSERP_GOOGLE_URL`을 설정한 bridge는 SearXNG의 `google`·`google cse` 요청을 OpenSERP Google로 바꾼다. 네이버와 Bing은 SearXNG에서 검색한다. 실패는 보조 엔진 오류로 기록한다. 프로세스당 동시 요청은 한 건이고, 예산·쿨다운·남은 응답 시간을 확인한다. |
| 네이버 상세 URL 회귀 | 제목 링크 우선 선택, Keep 링크 제외, 링크가 없는 카드 제외를 각각 검증했다. 지식 패널과 명시적 0건 판별은 실제 응답 HTML이 필요하다. |
| 브라우저 준비 상태 | `/readyz`와 `/healthz/deep`는 HTTP 200과 JSON 객체의 `status=ok`를 함께 확인한다. 브라우저가 차단돼도 SearXNG 또는 허용된 직접 검색 경로가 준비돼 있으면 전체 상태는 `ok`다. |

[브리지 구현](../../src/llm_batch/mcp_bridge/server.py) · [OpenSERP 어댑터](../../src/llm_batch/mcp_bridge/openserp.py) · [운영 설정](../search_stack.md#56-openserp-파일럿)

## 검증 결과

### 준비 상태 회귀 검증

수정 전에는 새 API 테스트 5개를 실행해 하위 사례 8개의 실패를 재현했다. 수정 후 같은 5개와 기존 검색·공개 계약 테스트 83개 등 총 88개가 통과했다. 두 준비 상태 API에서 브라우저만 차단된 경우 HTTP 200과 본문의 `status=degraded`, `headless_search=false`를 확인했다. 정상 브라우저 단독, 정상 SearXNG 또는 직접 검색과 차단된 브라우저의 조합, 잘못된 응답 본문, 비정상 HTTP 응답, 접속 실패, 브라우저 비활성도 검증했다.

독립 `search-core`의 `main`에도 같은 변경을 올렸다. 전체 73개 중 70개가 통과했고, 고정 SearXNG 이미지가 필요한 네이버 파서 3개는 로컬 테스트에서 건너뛰었다. 두 저장소의 확인 범위는 로컬 회귀 테스트다. 운영 배포는 미적용이다. [독립 저장소 커밋](https://github.com/hostkimjang/search-core/commit/142b76e9d79a5a4542971228071b062822a77395) · [브리지 회귀 테스트](../../tests/test_mcp_bridge_readiness.py) · [아키텍처의 상태 응답 설명](../search_engine_architecture.md#증상에-맞는-확인-지점)

### 2026-11-23 검색·OpenSERP 검증

| 검증 | 결과 |
| --- | --- |
| 검색 관련 단위·회귀 80개 | 통과. 페이지 예산, HTTP 503 재시도, 전송할 엔진이 없는 요청, 두 번째 페이지 오류, OpenSERP의 429와 `Retry-After`, 정상 0건, 동시 요청 및 남은 시간 제한을 포함한다. |
| `POST /mcp/search` 모의 HTTP 통합 | 통과. OpenSERP가 403을 반환해도 네이버 결과가 남았으며, 다음 검색에서 OpenSERP 호출을 쿨다운으로 건너뛰었다. |
| 네이버 파서 3개 | 운영과 같은 고정 SearXNG 이미지에서 네트워크 없이 통과. 배포와 같은 `PYTHONPYCACHEPREFIX`로 마운트한 파서를 불러왔다. |
| Compose 설정·격리 기동 | 통과. OpenSERP의 첫 실검색에서 공개 CA가 없어 TLS 인증서 검증이 실패했다. Dockerfile에 공개 CA를 설치한 뒤 빌드와 기동, 비루트 실행, `127.0.0.1:19090/health` HTTP 200을 확인했다. |
| 실제 Google 조회 | **차단.** 수정 이미지에서 들어간 요청 한 건이 HTTP 403 `blocked`를 반환했다. OpenSERP 로그에도 요청을 다시 보내지 않았다고 기록됐다. 공식 상세 URL 적중과 지속 처리량은 미측정이다. |

회귀 테스트는 저장소 루트에서 재현할 수 있다.

```powershell
$env:PYTHONDONTWRITEBYTECODE = '1'
$env:PYTHONPATH = (Resolve-Path -LiteralPath 'src').Path
$env:HEADLESS_SEARCH_ENABLED = '1'
.\.venv312\Scripts\python.exe -m unittest -q tests.test_mcp_bridge_optional_engines tests.test_openserp_adapter tests.test_search_core tests.test_search_budget_contract tests.test_headless_search_fallback tests.test_search_degraded_zero_suppression tests.test_search_client_health tests.test_search_recovery_contract tests.test_search_tracking_query tests.test_mcp_bridge_direct_search
```

Docker 시험은 `desktop-linux`의 별도 Compose 프로젝트에서 실행했다. 최초 시험은 포트 `19090`, 호스트 리스너 PID `3904`, Docker VM의 컨테이너 PID `64114`였다. 최종 시험은 같은 포트와 호스트 PID, 컨테이너 PID `72246`을 사용했다. 실행 기록에 `/health` HTTP 200과 `/google/search` HTTP 403 로그가 있다. 두 시험의 컨테이너, 네트워크, 작업 전용 이미지, 볼륨, 포트 리스너가 남아 있지 않음을 확인했다. [첫 시험 기록](../../out/openserp_pilot_20261123_0c77be8d/PROCESS.json) · [최종 시험 기록](../../out/openserp_pilot_20261123_6022b7c3/PROCESS.json)

## OpenSERP 실검색 진단과 운영 판단

Docker Desktop에서 시험마다 일반 브리지 네트워크를 만들어 격리했다. OpenSERP 0.8.19와 질의 `SearXNG`, bridge 어댑터의 언어·지역 설정(`lang=ko`, `region=KR`)을 공통으로 사용했다. 결과 링크 재해석, 본문 추출, 재시도를 끈 상태로 모드당 한 건만 요청했다. 이전 403 기록은 같은 질의에 언어·지역 옵션을 생략한 시험이며, 그 기록에 Google 원본 HTTP 상태는 없다.

| 경로 | Google 측 응답 또는 OpenSERP 내부 분류 | 로컬 API 결과 |
| --- | --- | --- |
| raw HTTP, 디버그 로그 사용 | 같은 요청 ID의 `Google Raw response: code=200` 직후 `Blocked response detected, skipping retries` | HTTP 403 `blocked`, 사용 가능한 결과 0건, 344ms |
| 기본 브라우저 렌더링 | Google 엔진 로그의 오류가 `rate_limited` | HTTP 429 `blocked`, `meta.error_detail=rate_limited`, 사용 가능한 결과 0건, 1,391ms |

raw 모드의 분류는 고정 버전 소스와 로그를 대조해 확인했다. Google 원본이 HTTP 200인 상태에서 이 경로가 `ErrBlocked`를 반환하는 조건은 알려진 검색 결과 영역이 없고 자바스크립트 재시도 안내 표식이 있는 경우다. OpenSERP는 이 오류를 API 403으로 매핑한다. 응답 HTML 원문은 보존하지 않았으며 Google이 해당 페이지를 보낸 정책상 이유와 출구 IP의 영향은 확인되지 않았다. [raw 응답 분류](https://github.com/karust/openserp/blob/v0.8.19/google/search_raw.go#L98-L130) · [원본 HTTP 상태 로그](https://github.com/karust/openserp/blob/v0.8.19/google/search_raw.go#L160-L185) · [API 오류 매핑](https://github.com/karust/openserp/blob/v0.8.19/core/server.go#L457-L497)

두 진단의 `/health`는 포트 `19090`에서 HTTP 200을 반환했다. 호스트 리스너 PID는 `3904`였고 Docker VM의 컨테이너 PID는 raw `64617`, 브라우저 `68723`이었다. 각 시험 기록의 요청 로그로 해당 컨테이너에서 검색을 처리했음을 확인했다. 정리 후 시험용 컨테이너·네트워크·이미지·볼륨과 포트 리스너의 잔여 수는 모두 0이다. [raw 진단 기록](../../out/openserp_403_diagnosis_20261123_b0f2e1a3/PROCESS.json) · [브라우저 진단 기록](../../out/openserp_browser_diagnosis_20261123_f3c02cc3/PROCESS.json)

CSE는 `cse.google.com`의 검색창 응답을 읽고 OpenSERP는 Google 일반 검색 페이지를 수집한다. 11월 18일 WARP 환경에서 기록한 CSE 공식 상세 적중 19/20은 기존 경로의 참고 수치다. 이 수치에는 OpenSERP 대조 결과가 없다. [기존 CSE 카나리아](../search_stack.md#4-엔진-상태) · [SearXNG CSE 엔진](https://github.com/searxng/searxng/blob/cf3c20177/searx/engines/google_cse.py#L95-L134)

### 운영 WARP shard 1 단건 시험

운영 중인 shard 1에서 SearXNG와 임시 OpenSERP가 같은 `warp-shards-warp-1-1`의 네트워크를 공유함을 Docker 설정에서 확인했다. 같은 네트워크에서 측정한 Cloudflare 진단은 HTTP 200과 `warp=on`을 반환했다. SearXNG `127.0.0.1:8080/healthz`와 OpenSERP `127.0.0.1:19092/health`도 모두 HTTP 200이었다. OpenSERP 포트는 shard 내부 루프백에 열었으며 호스트에 게시하지 않았다.

OpenSERP 0.8.19에서 질의 `SearXNG`와 같은 언어·지역 옵션으로 모드당 한 번씩 요청했다.

| 모드 | shard 내부 OpenSERP API 결과 | 사용 가능한 결과 | API 호출 시간 |
| --- | --- | --- | --- |
| raw | Google 원본 HTTP 200 직후 OpenSERP가 API 403 `blocked`로 분류 | 0건 | 329ms |
| 기본 브라우저 | API 504 `search_timeout`. OpenSERP가 검색 결과를 구성하지 못함 | 0건 | 1,576ms |

브라우저 시험에서도 `warp=on`과 두 서비스의 HTTP 200 상태 점검을 확인했다. 요청 로그에 시도 1회가 남았다. [raw 실행 기록](../../out/openserp_warp_shard1_20261123_0aaf6338/PROCESS.json) · [브라우저 실행 기록](../../out/openserp_warp_shard1_browser_20261123_12c00670/PROCESS.json)

**브라우저 504 원인 분석.** OpenSERP 0.8.19는 검색 결과 요소 대기가 실패한 경우와, 결과 후보 요소는 잡혔지만 제목과 URL을 추출해 남은 결과가 0건인 경우에 같은 `ErrSearchTimeout`을 반환한다. 이 오류가 API에서 504로 매핑된다. 요소 대기 기본값은 5초이고 시험의 검색 시도 제한은 10초였지만, 실패 응답은 서버 로그 기준 1.556초에 끝났다. 이 시간은 결과 후보를 잡은 뒤 추출에 실패하는 쪽과 더 잘 맞는다. 당시 기록에는 선택자 매칭 여부, 최종 페이지 URL·본문, Google 원본 상태가 없어 정확히 어느 분기였는지와 Google이 보여 준 페이지의 유형은 확정할 수 없다. [요소 대기 기본값](https://github.com/karust/openserp/blob/v0.8.19/core/common.go#L564-L578) · [요소 대기 실패](https://github.com/karust/openserp/blob/v0.8.19/google/search.go#L241-L258) · [결과 추출 실패](https://github.com/karust/openserp/blob/v0.8.19/google/search.go#L449-L463) · [504 매핑](https://github.com/karust/openserp/blob/v0.8.19/core/server.go#L457-L466)

**동일 shard CSE 비교 미실행, 운영 도입 보류.** OpenSERP에서 유효 결과가 있을 때만 같은 네트워크의 SearXNG에 `engines=google cse`로 같은 질의를 보내도록 했다. 두 시험 모두 이 조건을 충족하지 못했다. 판단 범위는 shard 1에서 모드별로 실행한 단건에 한정한다.

raw 시험의 초기 기동에서 임시 컨테이너 내부의 HTTP 확인 명령이 실패해 검색 전에 정리했다. 이후 두 모드의 단건 시험은 WARP 컨테이너의 HTTP 클라이언트로 같은 네트워크의 OpenSERP에 접속했다. 내부 포트는 `19092`였고 Docker VM PID는 초기 기동 `730`, raw `5657`, 브라우저 `55273`이었다. 검색 로그와 PID를 실행 기록에 남겼다. 정리 후 작업 전용 컨테이너·이미지·내부 리스너의 잔여 수는 0이다. 운영 WARP·SearXNG 컨테이너의 ID와 시작 시각은 전후에 일치했다. [초기 기동 기록](../../out/openserp_warp_shard1_20261123_c638064e/PROCESS.json)

## 다음 검증

적대적 검증에서 확인한 코드 개선은 공식 URL 상위 50건 경계, SearXNG 주소 우선순위, OpenSERP 실패 출처와 반환 건수 관측 순으로 진행한다. 다른 shard 시도와 HTTP 200 부분 결과는 기존 응답 계약에 따라 해석한다. [반례 기반 우선순위](SEARCH_CORE_DEVELOPMENT_PLAN_KO.md#반례-기반-개선-우선순위)

OpenSERP 추가 연구에서 0.8.20의 Google 수정은 이미 추출한 링크의 주소 복구에 해당함을 확인했다. 오프라인 모의 시험 5건에서는 네이버 결과가 유지됐고, OpenSERP API 504와 브리지 읽기 타임아웃이 같은 `timeout`으로 기록됐다. 먼저 요청 기록에 실패 출처와 관측한 HTTP 상태를 남겨 두 경우를 구분하는 방안을 검증한다. [HTML 연구 보고서](../../out/openserp_diagnosis_research_20261123/REPORT_KO.html) · [오프라인 시험 기록](../../out/openserp_diagnosis_research_20261123/OFFLINE_DIAGNOSTICS.json)

OpenSERP 단건 결과가 확인되면 `죽깨수`, `망겜의 성기사`, `마좋좋좋`부터 `google cse`와 대조한다. 프로세스 간 예산과 쿨다운 공유, 실패 엔진만 재개하는 영속 큐는 추가 개발 계획에 있다. 현재 개발 결과의 운영 배포 상태는 미적용이다. [추가 개발 계획](SEARCH_CORE_DEVELOPMENT_PLAN_KO.md)
