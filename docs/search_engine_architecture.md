# 검색 엔진 코어 아키텍처

검색 요청의 목적과 범위는 `expert_main`의 파이프라인에서 정한다. MCP bridge는 검색 요청을 SearXNG에 전달하고, 반환된 후보를 필터링한다. SearXNG는 엔진별 요청과 결과 병합을 맡는다. 검색 결과는 작품 식별의 후보 근거다. 제목과 공식 상세 URL의 공개 여부는 확보한 근거에 따라 공개 계약이 판단한다.

이 문서는 현재 작업 트리의 코드에서 확인한 검색 요청, 상세 조회, 실패 처리의 흐름을 설명한다. 운영 설정은 2026-11-24 Docker 조회에서 확인한 값이다. 명령과 배포 절차는 [검색 스택 운영 안내](search_stack.md)와 [WARP shard 운영 안내](warp_sharding.md)에 있다.

## 구성과 네트워크

![운영 WARP shard의 검색·상세 조회 경로와 선택형 OpenSERP 파일럿](diagrams/search_engine_topology.png)

[아키텍처 도식 HTML](diagrams/search_engine_topology.html)

| 구성 | 연결과 적용 범위 |
| --- | --- |
| 운영 WARP shard | 조회 시점에 16개 shard가 실행 중이었다. shard마다 `mcp-bridge-N`은 공용 Docker 네트워크에 있고, SearXNG·Crawl4AI·browser-search는 각 shard의 WARP 네트워크 네임스페이스를 공유한다. bridge는 WARP 서비스의 주소로 검색과 fetch를 위임한다. |
| 호스트 공개 포트 | WARP bridge는 `3333–3348`, SearXNG UI는 `19001–19016`이다. Compose가 `0.0.0.0`에 게시한다. Windows에서 `127.0.0.1`로 접속하는 예시는 접속 주소이며, 외부 접근 가능 여부는 방화벽을 포함한 별도 확인이 필요하다. |
| bridge의 직접 요청 | 조건부 직접 HTML 검색은 네이버·Bing으로 요청한다. `/mcp/fetch`의 httpx 폴백도 bridge에서 요청한다. 둘 다 bridge 네트워크로 나가므로 WARP 서비스를 경유하는 경로와 출구가 다를 수 있다. |
| 단일 PC 검증 환경 | bridge `127.0.0.1:3354`, SearXNG `127.0.0.1:19000`, Crawl4AI `127.0.0.1:21235`가 기존 Docker 네트워크를 공유한다. bridge는 10-13 소스 스냅샷을 마운트한다. 저장소 루트 `docker-compose.yml`은 또 다른 실행 정의다. |
| OpenSERP 파일럿 | `docker/search-core/openserp.compose.yml`이 별도 프로젝트의 Google 수집기를 정의한다. 연결 주소가 설정된 bridge만 OpenSERP를 호출한다. 조회한 운영 bridge 16개에는 주소가 설정되지 않았다. |

운영 WARP bridge 16개의 요청 목록에는 `google,bing,naver,google cse`가 들어 있다. 고정된 SearXNG `2026.11.17-cf3c20177` 설정에서 일반 `google`은 `inactive: true`다. `google cse`는 bridge의 보조 엔진이다. 운영 설정은 한 페이지, bridge 재시도 0회, 빈 결과 재시도 0, soft fail 0, SearXNG 호출 타임아웃 15초였다. 헤드리스·직접 검색 폴백과 공개 인스턴스 자동 발견은 모두 꺼져 있었다.

저장소 템플릿에는 두 페이지·재시도 1회 등 별도의 기본값이 있다. 적용값은 컨테이너 환경 설정에서 확인한다. WARP 네임스페이스 수만으로 공인 출구 IP 수를 추정할 수 없다. 11월 24일 조회는 컨테이너와 연결 설정을 대상으로 했고, 출구 IP와 실검색은 이전의 날짜별 검증 기록을 따른다.

근거 [shard 생성 코드](../tools/warp_shards.py) · [단일 PC Compose](../docker/search-core/compose.yml) · [엔진 설정](../docker/search-core/searxng/settings.yml) · [OpenSERP 파일럿](../docker/search-core/openserp.compose.yml)

## 질의가 만들어져 bridge에 도착하기까지

1. **검색할 범위 정하기.** `Orchestrator`가 Gatekeeper의 `search_requests`를 읽고 원문 단서, 제목과 약칭, 플랫폼 등을 보고 필요한 질의를 더한다. 보충 검색과 전문가 간 검증에도 검색이 들어간다. 호출별·목적별 상한과 후기 반복의 누적 상한을 적용하며, 공식 상세 확보 같은 조건에서 일찍 멈출 수 있다. 공개 직전의 일부 공식 URL 복구는 `AgenticPipeline`이 검색 함수를 직접 호출하므로 이 상한을 거치지 않는다.
2. **이전 응답 확인하기.** 워커별 `AgenticPipeline`이 메모리 검색 캐시를 조회한다. 기본 키는 정규화한 `purpose||query`다. 출처를 묶는 직접 검색에는 run·post와 영수증 지문을 포함한다. 비어 있지 않은 저하 응답은 저하 정보와 함께 캐시에 들어갈 수 있다. 저하된 빈 응답은 일반 결과 캐시 대신 별도의 짧은 중복 억제를 사용할 수 있다. 캐시에서 응답을 읽고 저장하는 잠금은 같은 질의의 동시 미스까지 한 요청으로 묶지 않는다.
3. **bridge로 보내기.** `expert_main`은 실행 시 `MCP_ENDPOINTS`, `MCP_ENDPOINT`, 자동 생성 주소 순으로 후보를 구성한다. 워커에 기본 endpoint를 배정하면 `MCPClient`가 `POST /mcp/search`로 질의, 결과 수, 목적을 보낸다. 출처를 묶는 직접 검색에는 run ID, post ID와 source receipt도 보낸다. 이 경우 한 endpoint만 시도하고 응답의 지문을 대조한다.

검색 동시성은 같은 파이썬 프로세스의 정규화된 bridge endpoint마다 기본 2회다. 슬롯 대기는 HTTP 호출 전에 발생한다. 클라이언트의 같은 endpoint 재시도 기본값은 0회다. HTTP 오류나 저하된 빈 결과가 발생하면 다른 후보를 시도할 수 있다. `MCP_CLIENT_MAX_ENDPOINTS_PER_SEARCH`의 기본 상한은 4개이며 1–64개로 조정한다. 유효한 응답을 준 endpoint가 이후 우선 후보가 될 수 있다.

근거 [워커 구성](../expert_main.py) · [검색 계획과 예산](../src/llm_batch/experts/orchestrator.py#L27983) · [검색 캐시](../src/llm_batch/agentic_pipeline.py#L1132) · [MCPClient](../src/llm_batch/search/client.py#L239)

## bridge와 검색 엔진이 결과를 만드는 순서

1. **SearXNG 호출.** bridge가 질의에 JSON, 언어, 페이지, 검색 엔진 옵션을 붙인다. 엔진 목록은 로컬 기본 설정과 재시도용 설정에서 고른다. 별도 원격 endpoint를 쓰는 경로에서 bridge가 엔진을 제어할 필요가 없으면 원격 인스턴스의 기본 엔진을 사용할 수 있다. SearXNG는 활성 엔진을 실행하고 결과를 병합한다. 요청 목록에 이름이 있어도 SearXNG 설정에 따라 실제 실행이 빠질 수 있다.
2. **전송 직전 보조 엔진 예산 확인.** 보조 엔진은 bridge 프로세스의 메모리에서 관리한다. WARP 운영 bridge의 `google cse` 설정은 초기 8회, 240초당 1회 충전, 연속 실패 시 기본 900초에서 최대 7,200초까지 대기다. 현재 소스는 추가 페이지와 재시도에도 전송 전에 예산을 확인한다. 선택된 엔진이 전부 제외되면 요청을 생략한다. 여러 bridge와 공유하는 엔진·출구별 영속 예산은 개발 계획에 있다.
3. **결과를 정리하고 오류를 보존.** bridge는 한글 질의에서 도메인·문자·검색 목적에 따른 잡음을 필터링한다. 설정이 허용하고 결과가 부족하면 페이지를 더 가져온다. 추가 페이지에서 난 엔진 오류도 앞 페이지의 결과와 함께 응답에 남긴다. 보조 엔진의 오류는 `optional_unresponsive_engines`에 기록하고, 필수 엔진 오류와 별도로 판단한다.
4. **조건에 맞는 폴백 실행.** 헤드리스 또는 직접 HTML 폴백이 켜져 있고 결과의 수와 질의 목적 등 코드 조건이 맞을 때만 실행한다. 직접 검색은 실행·게시글에 묶인 출처 확인 경로로 제한할 수 있다. 운영 WARP bridge의 조회 시점 설정에서는 두 검색 폴백이 꺼져 있었다.

bridge는 질의 목적에 따라 필터를 달리한다. SearXNG가 반환한 HTTP 200에도 `unresponsive_engines`가 들어갈 수 있다. SearXNG의 필수 엔진 오류나 응답 오류로 `degraded=true`이고 결과도 남았으면 응답에 `partial=true`가 들어간다. 첫 페이지 요청이 최종 실패하고 soft fail이 0이면 bridge는 HTTP 502를 반환한다.

코드의 빈 결과 재시도에는 독립 조건이 있다. 재시도가 허용된 설정에서는 한글 질의의 첫 결과가 비었고 기본 엔진 목록과 폴백 목록이 다르면 `MCP_SEARCH_RETRY_ON_EMPTY=0`이어도 폴백을 시도할 수 있다. 운영 WARP 구성의 bridge 재시도 상한은 0이다. 이 설정에서도 MCPClient의 다른 bridge 시도와 Orchestrator의 별도 검색은 가능하다. 예를 들어 정확한 작품명 질의에서 엔진의 일시 오류와 원시 결과의 전량 필터 탈락 조건이 맞으면 Orchestrator가 최대 181초를 기다린 뒤 같은 질의를 한 번 더 확인할 수 있다.

근거 [보조 엔진 제한과 SearXNG 전송](../src/llm_batch/mcp_bridge/server.py#L353) · [검색 API](../src/llm_batch/mcp_bridge/server.py#L1689) · [필터 후 0건 재확인](../src/llm_batch/experts/orchestrator.py#L29225) · [보조 엔진 회귀 시험](../tests/test_mcp_bridge_optional_engines.py)

### 차단된 검색 경로를 잠시 제외할 때

기본값은 꺼짐이다. `SOLVERKIT_SOLVER_ENABLED=1`이면 [브리지 게이트](../src/llm_batch/mcp_bridge/solver_gate.py)는 SearXNG와 브라우저의 차단 기록을 함께 읽고, 대안이 있는 경우에만 대기 중인 엔진이나 주소를 제외한다. 보조 엔진은 기존 예산을 따르고 `/mcp/fetch`는 파서의 본문 수집 경로를 유지한다. 브라우저에는 남은 요청 시간을 전달한다. [공용 키트 설정과 재시작 복원](devs/BROWSER_SEARCH_SOLVER_KO.md)

### OpenSERP를 따로 켰을 때

`MCP_OPENSERP_GOOGLE_URL`이 있으면 `/mcp/search`에서 SearXNG 목록의 `google`과 `google cse`를 제외한다. SearXNG 응답을 처리한 뒤, `MCP_SEARCH_TIMEOUT_SEC`에서 경과 시간을 뺀 범위와 보조 엔진 예산에 여유가 있을 때 OpenSERP에 Google 질의를 한 번 보낸다. 같은 bridge 프로세스에서는 OpenSERP 호출을 동시에 한 건만 허용한다. SearXNG 1페이지 호출이 최종 실패하고 soft fail이 0이면 bridge가 HTTP 502를 반환하므로 OpenSERP는 호출하지 않는다.

OpenSERP 주소가 설정되면 `/mcp/search`의 헤드리스 폴백이 억제된다. 직접 HTML 폴백의 자체 설정은 계속 적용된다. 별도 `/mcp/fetch`의 SearXNG 폴백도 OpenSERP 경로에 포함되지 않는다. OpenSERP 어댑터는 HTTPS 주소에서 인증서를 검증하고 첫 페이지의 유효한 일반 검색 링크만 받는다. API 504와 브리지 읽기 타임아웃이 현재 기록에서 모두 `timeout`으로 보이는 문제는 후속 계측 항목이다.

bridge는 SearXNG와 OpenSERP 결과를 교차 배치하고 요청 건수만큼 반환한다. `num_results=1`이면 유효한 SearXNG 결과가 앞에 있어 OpenSERP가 성공해도 최종 목록에는 SearXNG 결과 한 건만 보일 수 있다. 이 경우 `search_dispatches`의 OpenSERP 응답 상태와 원시 건수를 확인한다.

근거 [OpenSERP 호출 조건](../src/llm_batch/mcp_bridge/server.py#L1943) · [OpenSERP 어댑터](../src/llm_batch/mcp_bridge/openserp.py) · [실검색 검증과 도입 판단](devs/SEARCH_CORE_IMPROVEMENT_STATUS_KO.md)

## 검색 후보에서 상세 확인과 공개까지

검색으로 찾은 URL은 후보로 다룬다. 파이프라인은 결과를 정리하면서 일부 추적 쿼리를 지우고, 작품·커뮤니티·참고 근거를 검색 목적에 맞춰 정렬한다. 검색에 성공해도 최종 공개에는 별도의 판단이 필요하다. 작품과 직접 연결되는 단서, 제목과 상세 URL의 일치, 근거의 출처와 충돌 여부를 공개 계약이 확인한다. 제목의 근거가 충분하고 URL의 일치 근거가 부족하면 제목만 공개할 수 있다.

`POST /mcp/fetch`는 검색과 다른 경로다. bridge는 허용 조건을 확인한 URL을 Crawl4AI로 가져오고, 필요하면 직접 HTTP, 마지막으로 SearXNG의 `site:` 결과 요약을 사용한다. 도메인에 따라 본문 직접 조회를 건너뛰고 검색 요약만 시도할 수 있다. 이 요약은 `fallback=true`이며, 검색 결과의 상위 다섯 URL에 요청 URL이 없으면 첫 결과를 사용할 수 있다. `site:` 내부 요청은 import 시점의 `SEARCHXNG_URL`과 해당 인스턴스의 기본 엔진을 쓰고 `/mcp/search`의 엔진 예산과 전송 기록을 거치지 않는다. 파이프라인의 URL fetch 캐시와 클라이언트의 fetch 타임아웃은 검색과 별도로 관리한다.

정상처럼 보이는 0건에는 실제 0건, 원시 결과의 필터 탈락, 구조 변경을 감지하지 못한 경우 등이 섞일 수 있다. 질의별 실행 영수증은 질의·목적과 결과 수, 오류, 검색 계획 지문을 묶는다. 캐시 응답이나 저하 응답의 범위는 `UNKNOWN`으로 기록한다. 정상 완료 응답에서 수락 결과보다 원시 결과가 많으면 `TRUNCATED`로 기록한다. 조기 종료나 예산 소진으로 계획에 남은 질의가 있으면 전체 범위는 미완료다. 완료 판정과 작품 공개 판정은 각각 확인한다.

근거 [상세 페이지 조회](../src/llm_batch/mcp_bridge/server.py#L3154) · [검색 메타와 완료 판정](../src/llm_batch/agentic_pipeline.py#L1413) · [검색 범위 영수증](../src/llm_batch/grounding/candidate_generation.py#L1237) · [공개 계약](../src/llm_batch/promotion_gate.py)

## 증상에 맞는 확인 지점

| 확인 대상 | 관찰할 곳 | 판별할 수 있는 범위 |
| --- | --- | --- |
| bridge 프로세스와 도달 경로 | `/healthz`, `/readyz`, `/healthz/deep` | `/healthz`는 프로세스가 응답한다는 신호다. `/readyz`와 `/healthz/deep`는 SearXNG, 헤드리스 또는 허용된 직접 검색 경로가 준비되면 본문에 `status=ok`를 표시한다. 현재 작업 트리에서 헤드리스는 HTTP 200과 JSON `status=ok`를 함께 확인한다. 실검색과 상세 페이지 fetch는 별도의 요청으로 확인한다. |
| bridge 호출 지연과 실패 | `[mcp_search_admission]` | 슬롯 대기와 HTTP 시간을 볼 수 있다. 엔진이나 출구별 전송 제한을 측정하는 지표와 구분한다. 실패한 요청은 예외 종류와 메시지, 오류 응답 본문 앞부분, `search_request_id`도 남긴다. |
| SearXNG·OpenSERP 전송 | `/mcp/search`의 `search_dispatches` | 페이지·시도별 요청 목록과 전송·생략 사유를 확인한다. SearXNG가 HTTP 오류나 형식이 틀린 응답을 주면 본문 앞부분(`response_head`)이 남는다. SearXNG가 보내 준 엔진 귀속의 집계는 여러 엔진에 속한 행을 각 엔진에서 셀 수 있다. 업체 원본 HTTP 상태나 브라우저·직접 검색 전체를 담는 기록은 아니다. |
| 실패·0건·저하 검색의 원인 | bridge stderr의 `[mcp-bridge] search_diagnostic`, 응답의 `search_request_id`, 파이프라인 작업자 로그의 `id=`·`cause=` | 결과가 비었거나 `degraded`이거나 전송·헤드리스·직접 검색이 실패한 검색마다 사유, 엔진별 무응답 사유, 필터 사유, 전송 기록, 헤드리스 판정을 한 줄로 남긴다. `MCP_SEARCH_DIAGNOSTIC_LOG`를 주면 JSONL 파일에도 쓴다. 파이프라인의 저하·빈 결과·오류 줄은 같은 ID와 원인 요약을 남긴다. |
| 브라우저 검색의 차단·0건 판정 | 응답의 `headless_diagnostics`, browser-search stderr의 `[browser-search] diagnostic`, 근거 디렉터리, `/healthz`의 `diagnostic_counts` | 판정(차단·동의·JS 요구·파싱 0건·결과 없음·단계별 예외)과 신호, 결과 링크 수, 근거 ID를 본다. 근거 디렉터리에는 같은 ID로 JSON, HTML(gzip), 화면이 있다. |
| 파이프라인에 남은 검색 근거 | 결과 행의 `search_health`, 완료 기록 | `queries_issued`에는 캐시 응답이 포함될 수 있다. `upstream_zero`는 새로 추가한 결과가 0건인 경우를 포함한다. 실패·저하 검색이 있으면 `failure_causes`에 글마다 최대 5건의 원인 요약과 `search_request_id`가 남는다. 전송별 전체 기록은 bridge 기록에 있으므로 이 ID로 찾는다. |
| 실제 검색 품질과 본문 확인 | 고정 카나리아 질의, 공식 상세 URL의 `/mcp/fetch` | 알려진 작품의 상세 주소를 찾고 제목·본문을 확인한다. 검색 건수나 상태 확인 성공만으로는 판별할 수 없다. |

근거 [bridge 상태 확인](../src/llm_batch/mcp_bridge/server.py#L1636) · [클라이언트 상태 점검](../src/llm_batch/search/client.py#L374) · [전송 메타](../src/llm_batch/mcp_bridge/server.py#L533) · [파이프라인 검색 메타](../src/llm_batch/agentic_pipeline.py#L1413)

## 검색 코어 이미지 변경

`docker/search-core/compose.yml`의 SearXNG 태그와 digest를 단일 PC와 shard 생성 도구가 읽는다. 검색 코어 설정과 로컬 네이버 파서를 마운트한다. `tools/search_core.py upgrade`는 실행 중인 파이프라인을 확인하고 후보 이미지를 격리해 기준 이미지와 카나리아를 비교한다. 승격 뒤 단일 PC 확인을 마친 다음 실행 중인 shard의 SearXNG를 동기화한다. `sync-shards`의 재생성 대상은 `searchxng-N` 서비스다. bridge의 OpenSERP 주소나 엔진 예산 설정은 bridge 재생성 시 적용된다.

단일 PC 승격 후 shard 동기화가 실패하면 보고서에 원인을 남기고 종료 코드 2를 반환한다. 이때 보고서의 `PROMOTED` 판정과 단일 PC 고정값은 남는다. 전체 shard의 버전은 동기화 결과에서 확인한다. 후보 시험의 기본 포트 `19090`은 OpenSERP 파일럿의 기본 게시 포트와 같다. 동시에 실행할 때는 실제 포트 점유를 확인하고 다른 포트를 지정한다.

근거 [업그레이드와 동기화](../tools/search_core.py#L1255) · [버전 확인과 되돌리기](search_stack.md#5-검색-코어-업그레이드) · [기능 개선 현황](devs/SEARCH_CORE_IMPROVEMENT_STATUS_KO.md)

## 문서 검증

2026-11-24 운영 환경 설정과 현재 소스를 대조했다. WARP bridge와 SearXNG 16개 쌍의 상태 확인이 각각 HTTP 200이었다. 검색과 공개 계약 관련 오프라인 테스트 83개가 통과했다. 모의 시험에서는 호스트 주소 선택, 재시도 0회에서의 다른 shard 시도, 헤드리스의 `blocked` 상태가 포함된 준비 응답, HTTP 200 부분 결과, 공식 플랫폼 URL이 상위 50건 밖에 남는 경우, OpenSERP가 성공해도 1건 제한에 가려지는 경우를 재현했다. 운영에서 확인한 범위는 설정과 상태 응답이다. 검색 동작은 모의 응답으로 검증했다.

모의 재현의 입출력은 로컬 `out/search_engine_architecture_20261124/ADVERSARIAL_CHECKS.json`에 남겼다. [개발 체크리스트](devs/CHECKLIST.md)

이후 브라우저의 HTTP 200 `blocked` 응답을 준비 상태에서 제외하도록 고쳤다. 다른 경로가 준비된 상황과 비정상 응답까지 API 회귀 테스트로 확인했다. [수정 후 검증](devs/SEARCH_CORE_IMPROVEMENT_STATUS_KO.md#준비-상태-회귀-검증)
