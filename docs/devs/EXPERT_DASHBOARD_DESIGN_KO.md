# Expert 대시보드 사용과 운영

`expert_main` 실행의 진행률, 전문가 단계, 처리 결과, 로그와 과거 실행 이력을 웹 화면에서 확인하는 방법을 설명한다. 대시보드 표시는 저장된 결과와 이벤트를 보여 줄 뿐이며, 분석 품질이나 전체 스캔 승인의 근거가 아니다.

## 실행 방식

대시보드는 두 방식으로 뜬다. 어느 쪽이든 기본 주소는 `http://127.0.0.1:8080`이다.

| 방식 | 시작 | 수명 | 포트 |
| --- | --- | --- | --- |
| 내장(embedded) | `expert_main`이 외부 서버를 찾지 못하면 스스로 띄운다. | 실행이 끝나면 함께 종료 | `DASHBOARD_PORT`(기본 8080). 사용 중이면 다음 빈 포트를 찾아 옮기고 시작 로그에 실제 주소를 남긴다. |
| standalone | `python tools/dashboard_server.py --port 8080`을 먼저 실행한다. | 실행이 끝나도 유지 | 지정 포트가 사용 중이면 바로 실패한다. |

실행이 끝난 뒤에도 화면과 이력을 계속 보려면 standalone 서버를 먼저 띄운다.

```powershell
python tools/dashboard_server.py --port 8080
python expert_main.py tests/inputs/sample.jsonl --parallel 12 --output out/example/result.json
```

`expert_main`은 시작할 때 `DASHBOARD_URL`(없으면 `http://127.0.0.1:<DASHBOARD_PORT>`)의 `/api/health`를 호출한다. 응답의 service 표식이 맞고 `standalone=true`이면 내장 서버를 띄우지 않고 forwarder로 이벤트를 `POST /api/ingest`에 전달한다. 다른 `expert_main`의 내장 대시보드는 `standalone=false`라서 전달 대상이 되지 않는다. 다음 실행이 시작되면 standalone 서버는 `batch_start` 이벤트로 실시간 상태를 새로 시작한다.

| 환경 변수 | 의미 |
| --- | --- |
| `DASHBOARD_PORT` | 내장 서버 포트이자 외부 서버 감지 기본 포트. standalone 서버의 `--port` 기본값도 이 값이다. |
| `DASHBOARD_URL` | 외부 서버 감지 주소. 다른 호스트나 포트의 standalone 서버를 쓸 때 지정한다. |
| `EXPERT_DASHBOARD_FORWARD` | `0`이면 외부 서버 감지를 끄고 항상 내장 서버를 쓴다. |
| `DASHBOARD_INGEST_TOKEN` | 설정하면 standalone 서버가 `/api/ingest`에 `X-Ingest-Token` 헤더를 요구한다. `expert_main`도 같은 값을 읽어 붙이므로 두 프로세스에 같은 값을 준다. |

standalone 서버를 `127.0.0.1` 밖(`--host 0.0.0.0`)에 열 때는 `DASHBOARD_INGEST_TOKEN`을 함께 쓴다. 토큰 없이 비루프백 주소에 바인드하면 서버가 경고를 출력한다.

테스트런·검증런에는 `--no-dashboard`를 쓰지 않는다. 이미 대시보드 없이 시작한 실행은 manifest로 진행률을 붙인다. 토큰을 설정한 서버라면 `--token`으로 같은 값을 넘긴다.

```powershell
python tools/attach_manifest_dashboard.py --manifest out/example/result_manifest.json
```

독립 대시보드와 배치의 결과·로그 디렉터리가 서로 다를 때는 실행 시 두 경로를 지정한다. 현재 실행의 매니페스트와 워커 로그를 연결해 새로고침이나 서버 재시작 뒤 파일에서 다시 읽을 수 있다.

```powershell
python tools/dashboard_server.py --port 18874 --output-root path/to/run --log-root path/to/worker/logs
```

## 화면

왼쪽 메뉴에서 실시간 모니터, 과거 실행 이력, Slang DB를 고른다.

- **실시간 모니터:** 진행률, KPI와 LLM 처리 속도, 파이프라인 단계, 병렬 worker, 처리 결과, 로그를 보여 준다. 로그 보는 방식은 [실시간 로그](#실시간-로그), 처리 속도 계산은 [LLM 처리 속도](#llm-처리-속도)에 정리했다.
- **과거 실행 이력:** `out/` 아래 결과와 manifest를 골라 상세, 로그, 실행 설정, 종료 계측을 본다. 중첩 manifest 실행은 실행 키로 선택한다.
- **Slang DB:** 중앙 slang DB의 항목·요약을 페이지 단위로 본다. 파일이 없거나 읽을 수 없으면 빈 목록을 보여 준다. 서버는 `<저장소>/slang_db/slang_db.json`을 읽으며, `expert_main`의 `--slang-db-path`와 자동으로 연동하지 않는다.

### 게시글 상세와 원글 주소

실시간과 이력의 상세 화면은 같은 순서로 읽는다.

1. 상단 배너에 작품명과 판정 상태를 표시한다. `작품 URL`과 `원글 URL`은 2열 카드로 나란히 놓고 좁은 화면에서는 한 열로 쌓는다. 각 링크는 새 탭으로 열리며 옆의 `복사` 버튼으로 한 번에 복사할 수 있다.
2. `LLM 작품 식별 판정 · 근거`에서 식별 사유, 원문 인용, 공식 정보 대조, 작품·상품 등급과 첫 화 배지를 본다. `Pickvel 벡터 증강 분석 · 캡처 OCR`에서 담화 역할과 주제, 독자 평판, 인물, 검색 질의, 캡처 발췌와 이미지 근거를 본다. 담화 역할과 주제는 여기에서만 표시한다.
3. `원본 게시글과 댓글`과 이미지·OCR 근거는 펼쳐 둔다. `기술 진단 · 판정 결과와 상세 기록`, 판정 사유 원문, 분석 메모, 원본 JSON과 벡터 문서는 기본으로 접어 둔다. 이력의 `이 실행의 설정과 종료 계측`도 제목을 눌러 펼친다. 판정 사유 원문, 게시글 본문, 댓글, 분석 메모, 원본 JSON은 길어도 높이를 자르지 않는다.

작품 주소는 확정작의 유효한 HTTP(S) URL만 쓴다. 원글은 저장된 `url`을 우선하고, 유효한 주소가 없으면 `gallery_id`를 인코딩해 양의 정수 `post_id`와 함께 `https://gall.dcinside.com/mgallery/board/view/?id=<갤러리>&no=<글번호>`를 만든다. 글 번호는 안전한 정수나 ASCII 숫자열만 허용한다. 주소가 없으면 링크와 복사 버튼 대신 상태를 표시한다. URL은 HTML 이스케이프를 거쳐 복사 버튼의 `data-url` 속성에 넣는다.

[이벤트 처리](../../src/llm_batch/monitor/event_bus.py)와 [이력 조회](../../src/llm_batch/monitor/run_index.py)는 `url`, `gallery_id`, `comment_count`, `image_count`를 공유한다. 댓글은 실시간 미리보기를 30건으로 자르기 전에 총수를 센다. 구형 미리보기의 30건으로 이미 아는 총수를 줄이지 않는다. 0건이면 `이 실행 입력에는 댓글이 포함되지 않았습니다 (0건)`, 개수와 목록이 모두 없으면 `댓글 수 미확인`으로 표시한다. `image_count`는 원글 이미지 수이며 OCR 발췌 수와 구분한다.

이력을 선택하면 상세 상단으로 스크롤하고 초점을 옮긴다. 표에서 Tab으로 행을 선택하고 Enter로 연다. 상세와 처리 로그 창은 닫기 버튼에서 시작해 Tab·Shift+Tab으로 창 안을 순환한다. Esc로 닫으면 로그는 호출 버튼으로, 상세는 해당 행으로 초점이 돌아간다. 처리 로그는 입력, 이미지·OCR, 전문가 단계, 검색, 완료 결과로 묶고 종류 필터와 내용 검색을 함께 쓸 수 있다.

화이트·다크 테마는 상단 해·달 버튼으로 바꾼다. 선택하지 않았으면 OS의 `prefers-color-scheme`을 따르고, 선택값은 브라우저 `localStorage`의 `lndc_theme` 키에 저장해 같은 출처의 다른 탭과 동기화한다.

### 실시간 로그

병렬 실행에서는 실시간 로그를 `작업자별`과 `전체 흐름` 가운데 하나로 본다. 기본은 `작업자별`이고, 고른 방식은 브라우저 `localStorage`의 `dashboard.logView` 키에 저장한다. worker가 하나뿐인 실행은 전환 버튼 없이 전체 흐름만 보여 준다.

`작업자별` 보기는 worker마다 카드를 하나씩 두고 처리 중인 게시글, 전문가 단계, 현재 작업, 최근 기록 40개를 보여 준다. LLM 호출 중에는 슬롯 대기 또는 생성 상태를 표시하고, 호출이 끝나면 직전 호출 통계를 함께 보여 준다. 자동 스크롤은 카드마다 따로 움직여서, 한 카드를 위로 올려 읽는 동안에도 다른 카드는 새 기록을 따라간다. `크게 보기`를 누르면 그 worker 탭이 선택된 `전체 흐름` 보기로 바뀐다.

병렬 처리 현황의 카드 오른쪽 위 `전체`는 게시글 작업을 시작한 뒤의 시간이다. 카드 오른쪽 아래에는 현재 작업이 모델 HTTP 슬롯을 기다리면 `대기`, 모델 요청·이미지·OCR·검색·결과 정리나 전문가 단계가 진행 중이면 `처리` 시간이 나온다. 모델 요청의 `처리`에는 첫 토큰을 기다리는 시간이 포함된다. 시간 숫자는 카드의 상태나 처리 속도가 바뀌어도 같은 화면 요소에서 갱신된다. 새로고침과 재연결 시 `/api/status`에서 진행 중인 작업과 시각을 복원하고, 시작 시각이 기록된 작업의 시간을 표시한다.

상단 파이프라인의 화살표는 기본 진행 순서를 보여 준다. 워커 카드의 `흐름 보기`를 누르면 그 게시글에서 관측한 단계와 슬롯 대기·재호출·완료를 그래프에서 확인할 수 있다. 조건부 심의는 Jury와 Debate 두 갈래로 표시하고, Debate는 Advocate → Skeptic → Judge 순서로 이어진다. 현재 탭에서 받은 호출 이벤트로 역할별 상태를 갱신한다. 새로고침 이전에 관측하지 못한 상태는 `미확인`으로 보인다.

배치 진행률 아래의 `파일 저장`은 입력 순서대로 저장을 끝낸 게시글 수다. `저장 순서 대기`는 처리를 마쳤지만 앞선 게시글의 저장을 기다리는 수다. 이 수치는 실행 매니페스트에 반영된 뒤 표시되며, 현재 실행에서 저장 이벤트가 들어오면 나타난다.

| LLM 상태 | 뜻 |
| --- | --- |
| `LLM 슬롯 대기` | 요청이 같은 endpoint의 동시 호출 상한(`LLM_HTTP_CONCURRENCY`, 기본 4)에 걸려 차례를 기다린다. 서버 과부하 뒤 쉬는 시간이나 사용자 일시정지로 기다리는 경우도 여기에 든다. |
| `생성 중` | 응답 토큰을 받고 있다. 생성 속도, 지금까지 받은 토큰 수, 첫 토큰까지 걸린 시간을 함께 보여 준다. |
| `직전 호출` | 마지막으로 끝난 호출의 입력·출력 토큰, 걸린 시간, 생성 속도다. |
| `응답 없음` | 생성 중인데 30초 넘게 새 소식이 없다. |
| `호출 오류` | 마지막 호출이 오류로 끝났다. |

새로고침 직후 카드에 기록이 거의 없으면 서버가 보관한 그 worker의 최근 로그 120줄을 한 번 불러와 채운다. 그사이 SSE로 받은 줄과 겹치는 부분은 한 번만 남긴다. 불러온 기록은 `전체 흐름`의 worker 탭에도 보인다. `전체 흐름`만 보고 있으면 worker 탭은 새로고침한 뒤 들어온 이벤트부터 쌓인다.

로그 기록은 접지 않는다. 여러 줄 JSON 응답, 긴 기록, 완료 로그의 판정 사유도 처음부터 펼쳐서 보여 준다. 작업자 카드, `전체 흐름`, `처리 로그` 창, 과거 실행 이력의 로그가 모두 같은 규칙을 따른다. 긴 기록은 카드나 로그 영역을 스크롤해서 읽는다. 작업자 카드는 폭이 좁아서 판정 사유의 구역 카드를 한 열로 쌓는다.

`처리 로그` 창에서 `JSON 보기`, `JSON 복사`, `JSON 다운로드`를 사용할 수 있다. 화면 검색이나 종류 필터에 관계없이 불러온 원문 줄의 순서를 보존한다. JSON에는 로그 범위, 게시글·실행 ID, 출처, 캐시 및 잘림 여부가 함께 담긴다. 실시간 게시글 로그가 메모리에서 왔다면 `파일 로그 불러오기`를 누른 뒤 파일에서 찾은 범위를 내보낼 수 있다.

이력 상세의 `이 게시글 처리 로그 보기`는 `/api/runs/{실행 키}/post_log/{글 번호}`에서 해당 실행·워커의 게시글 구간을 먼저 찾는다. 이 요청이 404일 때나 실행 단위 로그를 열 때는 `/api/runs/{실행 키}/log?tail=500`을 조회해 `선택 실행 로그 · 최근 500줄`로 구분한다. 내보내기도 실제로 불러온 범위를 따른다.

## 표시 규칙

- 새 결과의 `identification_rationale`을 우선한다. 이전 판정 사유에 `c1`이 남으면 확정작과 후보 하나가 대응할 때 `「작품명」(c1)`, 그 밖에는 `1번 후보(c1)`처럼 풀어 쓴다. 원문 블록에는 저장값을 그대로 둔다.
- v1은 저장된 필드만 표시한다. 증강 객체 없이 판정 단계의 요약만 있으면 그 출처를 알린다. 표시할 분석이 없으면 `증강 내용 분석 미기록`과 함께 비공개·비활성화·구버전 등 확인 가능한 사유를 표시한다. `failed_fallback`은 실패 안내와 저장된 대체 정보를 함께 보여 준다.
- 평판과 반응의 내용이 같으면 한 번만 표시한다. 인물 메모에 이미 나온 이름은 별도 목록에서 뺀다. `search_index_text`와 `vector_document`가 공백을 정리한 뒤 같으면 문서 하나만 보여 준다.
- 저장하지 않은 값은 `미기록`으로 둔다. 새 코드의 해석으로 과거 결과의 빈 값을 채우지 않는다.
- NSFW는 true, false, 미기록, 형식 오류를 구분한다. 값이 `false`나 `0`이어도 숨기지 않는다.
- 결과와 sidecar manifest가 서로 연결되는지는 행 단위로 확인한다. `BOUND`는 저장 자료가 서로 맞는다는 뜻이고 품질 승인이 아니다. 일부 필드가 빠지면 `PARTIAL`, manifest가 없거나 결과와 맞지 않으면 `MISSING`·`MISMATCH`를 그대로 보여 준다.
- 행 저장 당시 호출 원장과 실행 종료 manifest의 계측은 따로 보여 준다. 실시간 이벤트로 합산한 토큰과 manifest 사용량은 집계 범위가 다르다. 기록된 토큰 수를 정식 KPI로 바꾸지 않으며 `NOT_ESTIMABLE`, null, `UNBOUND_PARTIAL`을 그대로 둔다.
- 후보 회수·재정렬·의미 역할·교정·inference와 커뮤니티 지식 기록은 결과의 `run_meta`에 저장된 경우에만 상세에 표시한다. 큰 기록 자료는 목록과 SSE에 넣지 않는다. 빈 후보를 NIL 판정으로, 미교정 점수를 확률로 표시하지 않는다.
- 복구 결과는 `run_meta`가 아니라 서버의 별도 reader가 읽어 `recovery_execution`, `recovery_provider_execution`, `recovery_native_execution`으로 붙인다. native 복구 reader는 aggregate가 원래 결과·manifest, 선택한 행과 SHA로 연결되는지 검사하고 맞지 않으면 `MISSING`·`INVALID`로 표시한다. 복구는 원래 결과·manifest·WAL을 덮어쓰지 않는다.

## LLM 처리 속도

통계 카드의 `전체 생성 속도`·`전체 처리 속도`와 worker 카드의 tok/s는 LLM 클라이언트가 호출마다 보내는 `llm_stream` 이벤트로 계산한다. 이벤트는 대기(`queued`), 시작(`start`), 1초 간격 진행(`progress`), 종료(`end`), 오류(`error`) 다섯 단계다. 이벤트에 worker 번호가 없으면 같은 스레드가 마지막으로 남긴 로그의 worker로 정한다.

같은 게시글에서 Jury와 Debate가 겹치면 각 역할의 모델 호출을 별도로 집계한다. 역할 로그는 원래 게시글의 worker에 남고, worker 카드는 생성 중인 호출을 우선 표시한다. 다른 역할이 먼저 끝나더라도 진행 중인 호출을 계속 볼 수 있다.

| 표시 | 계산 |
| --- | --- |
| 전체 생성 속도 | 최근 60초 동안 받은 출력 토큰 ÷ 구간 길이 |
| 전체 처리 속도 | 같은 구간의 입력 토큰과 출력 토큰 합 ÷ 구간 길이 |
| worker 카드 속도 | 출력 토큰 ÷ (걸린 시간 − 첫 토큰까지 걸린 시간). 병렬 처리 현황에는 현재 생성 속도, 작업자별 로그에는 직전 호출 속도도 표시한다. |

- 실행을 시작하고 1분이 지나기 전에는 첫 표본 이후 흐른 시간(최소 10초)을 구간 길이로 쓴다. 그래서 시작 직후에도 값이 낮게 눌리지 않는다.
- 생성 중인 출력 토큰은 받은 글자 수에, 앞서 끝난 호출에서 구한 토큰/글자 비율을 곱해 어림한다. speculative decoding을 켠 서버는 스트림 조각 하나에 토큰 여러 개를 실어 보내므로 조각 수로 세면 적게 잡힌다(2026-11-17 vLLM 실측: 조각 194개, 실제 출력 440토큰). 실행 초반처럼 비율을 아직 모를 때만 조각 수를 쓴다.
- 호출이 끝나면 provider usage(없으면 추정치)와의 차이를 맞춘다. 입력 토큰은 호출이 끝날 때 한꺼번에 더하므로 전체 처리 속도는 계단처럼 움직인다.
- `LLM 생성`·`대기` 수는 30초 안에 소식이 온 호출만 센다.
- 스트림 이벤트를 보내지 않는 호출(VLM 이미지 요약 등)은 세지 않으므로, 호출 수와 토큰이 호출 원장보다 조금 적게 나올 수 있다(6건 실측: 화면 35회, 원장 39회).
- worker 카드 속도는 첫 토큰 대기를 뺀 생성 속도다. 프롬프트 처리와 슬롯 대기 시간이 빠지므로 worker 속도를 모두 더해도 전체 생성 속도와 같아지지 않는다.
- `llm_stream` 이벤트를 보내지 않는 이전 버전 실행은 게시글 완료 이벤트의 토큰 합계로 근사하고, 카드에 `게시글 완료 기준 근사`라고 표시한다.
- 모두 화면에서 진행을 살피기 위한 값이다. manifest 사용량이나 정식 KPI를 대신하지 않는다.

SSE로 내보내는 로그에는 폭주를 막는 간격이 있다. 시각이나 진행 기호로 시작하는 진행 줄은 worker마다 0.1초, LLM 응답 조각 같은 나머지 줄은 전체에서 0.05초 간격이다. 간격 때문에 화면에 보내지 않은 줄도 서버 로그 저장소와 `/api/logs`에는 남는다.

## 이력 탐색의 상한

아래 128 MiB는 결과 JSON을 직접 읽는 상한이다. 일반 실행이 이 크기를 넘으면 [체크포인트 연결 검사](../../src/llm_batch/monitor/run_index.py#L458-L478)를 거쳐 같은 이름의 `*_checkpoint.jsonl`에서 목록·상세와 워커 로그 위치를 찾는다. 결과 옆 manifest가 `BOUND`이고 실행 ID와 공개 범위가 확인돼야 한다. 다른 실행의 체크포인트로 대체하지 않는다. 공식 단회 실행 결과에는 128 MiB 상한을 그대로 적용한다.

| 항목 | 상한 |
| --- | --- |
| 목록 탐색 | 항목 50,000개, manifest 2,000개, 디렉터리 깊이 12, 결과 캐시 30초 |
| 선택한 결과 파일 | 128MiB |
| manifest 파일 | 2MiB |
| 최근 current 실행 위치 | 24개 |

탐색이 상한에 걸리면 `/api/runs` 응답의 `X-Run-Index-Truncated` 헤더가 `true`가 되고 화면에 일부 이력 생략 안내가 나온다. 상한을 넘거나 손상된 결과를 다른 최신 결과로 바꿔 보여 주지 않으며, 허용된 `out/` 경로 밖의 파일은 열지 않는다.

서버는 현재 실행(current)의 출력으로 확인한 위치를 최근 24개까지 따로 보존한다. 그래서 탐색 상한 밖에 있는 직전 실행도 이력 목록에 남는다. 이 보존 목록은 서버 메모리에만 있으므로 서버를 재시작하면 사라진다.

## 정적 자산

브라우저는 저장소의 정적 자산만 사용한다. 실행 중에는 Node.js나 CDN 접속이 필요하지 않다.

| 파일 | 역할 |
| --- | --- |
| [`index.html`](../../src/llm_batch/monitor/static/index.html) | 화면 구조와 대시보드 동작 |
| [`dashboard.css`](../../src/llm_batch/monitor/static/dashboard.css) | 배치, 컴포넌트, 두 테마의 색상 변수 |
| [`theme.js`](../../src/llm_batch/monitor/static/theme.js) | 초기 테마, 선택 저장, OS 변경과 탭 동기화 |
| [`presentation.js`](../../src/llm_batch/monitor/static/presentation.js) | 판정 사유·진단 필드·단계별 로그·LLM 처리 속도와 JSON 표시 |
| [`utilities.css`](../../src/llm_batch/monitor/static/utilities.css) | 로컬 생성 Tailwind CSS. 직접 편집하지 않는다. |
| [`tailwind.config.cjs`](../../tools/dashboard/tailwind.config.cjs) · [`input.css`](../../tools/dashboard/input.css) | Tailwind 생성 입력, HTML 스캔 경로, 동적 worker 클래스 safelist |
| [`server.py`](../../src/llm_batch/monitor/server.py) | HTML, `/static` 자산, API, SSE 제공 |
| [`slang_view.py`](../../src/llm_batch/monitor/slang_view.py) | Slang DB 파일 내용을 화면용 행·요약으로 변환 |
| [`run_index.py`](../../src/llm_batch/monitor/run_index.py) | 실행 이력 탐색, 결과와 manifest 연결, 최근 current 실행 보존 |

`index.html`은 각 자산을 `/static/presentation.js?v=<토큰>`처럼 버전 토큰을 붙여 불러온다. JS나 CSS를 바꾸면 해당 토큰도 바꿔 이전 브라우저 캐시와 구분한다. 회귀시험이 `presentation.js`와 `dashboard.css` 토큰을 확인하므로 토큰을 바꾸면 `tests/test_dashboard_standalone.py`의 기대값도 같이 갱신한다.

유틸리티 클래스를 바꿨다면 개발 환경에서 Tailwind 3.4.17 결과를 다시 만든다. 처음 `npx`를 실행할 때는 패키지 다운로드가 필요할 수 있다.

```powershell
npx.cmd --yes --package tailwindcss@3.4.17 tailwindcss --config tools/dashboard/tailwind.config.cjs --input tools/dashboard/input.css --output src/llm_batch/monitor/static/utilities.css --minify
```

기본 색상 팔레트는 `--color-COLOR-SHADE` RGB 변수로 연결되고, 실행 중 만들어지는 worker 필터도 `dashboard.css`의 테마 값을 쓴다. 문자열로 조합하는 새 유틸리티는 Tailwind 정적 스캔에 잡히지 않을 수 있으니 config의 safelist도 확인한다.

아이콘은 공식 `lucide-static@0.468.0` 패키지의 SVG 원본을 [`static/icons`](../../src/llm_batch/monitor/static/icons)에 두고 CSS mask로 쓴다. 배포할 때 동봉한 [Lucide 라이선스](../../src/llm_batch/monitor/static/icons/LICENSE)를 유지한다.

서버 코드나 `/static` 경로가 바뀌면 대시보드 서버를 재시작한다. CSS·JS만 바뀌었다면 페이지를 새로고침하고, 이전 스타일이 남으면 강력 새로고침으로 캐시를 비운다. 실행 중인 분석을 멈출 필요는 없다.

## 점검

대시보드 관련 변경 뒤에는 서버·이벤트·이력 시험과 화면 표시 시험을 함께 실행한다.

```powershell
.venv312/Scripts/python.exe -m pytest -q tests/test_dashboard_standalone.py tests/test_dashboard_run_index.py tests/test_dashboard_cache_scan_budget.py tests/test_dashboard_current_run_resolution.py tests/test_history_current_retention.py tests/test_dashboard_slang_db_view.py tests/test_llm_client_stream_timeout.py
.venv312/Scripts/python.exe -m unittest tests.test_dashboard_standalone tests.test_monitor_event_bus
node --test tests/dashboard_presentation.test.cjs tests/dashboard_theme.test.cjs tests/dashboard_prepare_frontend.test.cjs tests/dashboard_failed_run.test.cjs tests/dashboard_context_event_state.test.cjs
```

화면 배치나 테마를 바꿨다면 실제 브라우저에서 화이트·다크 두 테마와 좁은 화면의 가로 넘침, 콘솔 오류를 확인한다. 개발 체크리스트는 [CHECKLIST](CHECKLIST.md)에 있다.

상세와 로그를 바꿨다면 [대용량 이력·워커 로그 시험](../../tests/test_dashboard_current_run_resolution.py), [URL·댓글 수 시험](../../tests/test_dashboard_standalone.py)과 [화면 표시 시험](../../tests/dashboard_presentation.test.cjs)을 확인한다. 브라우저에서는 실제 주소와 복사값, 접힘 상태, 이력 자동 이동, 모달을 닫은 뒤의 초점과 `/favicon.ico` 오류도 점검한다. [2026-12-26 검증 결과](VERIFICATION_RESULTS.md#대시보드-화면과-목록-성능)에 확인한 범위를 남겼다.
