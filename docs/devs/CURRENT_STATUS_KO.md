# 현재 상태와 남은 작업

## 2027-01-01 KST · 1안 신뢰성·가드 패치 푸시 및 1만 건 v3 실전 실행 완료

**1안 패치(`5ac22a7d8`) 적용 후 댓글 포함 1만 건 v3 실전 실행(`run_id=20270101_034756_023363`)을 `10,000/10,000` 완료·실패 `0`건(`65,147.23초` ≈ 18시간 6분, `725.6 MiB`)으로 완주했다. 실행·안정성·Stage 2.5 신뢰성 GO, 의미 품질은 기존과 동일하게 `semantic_approval=NOT_EVALUATED`(W09 `G3` GO 미주장)다.** 이번 1만 건 v3 결과는 Pickvel 하이브리드 검색(원문·댓글·OCR + Stage 2/2.5 `vector_document` + `stage25_status`)을 위한 실험적 증강 데이터이며, [Gate 5 승인](../../out/m4_frozen200_final_20261224/GATE5_FINAL_GRADUATION_RECORD_KO.md)은 텍스트 전용 Wave 50 기준선에 한정된다.

- **[1안 신뢰성·가드 패치(`5ac22a7d8`)](VERIFICATION_RESULTS.md#2027-01-01-kst--1안-신뢰성가드-패치-및-1만-건-v3-실전-완료)** · [`content_enrichment.py`](../../src/llm_batch/hybrid_m3/content_enrichment.py)에서 ① `VERIFIER_MAX_TOKENS` `3072→5120` 상향·thinking 실패 시 비사고 폴백(`1024`) 재시도·보정본 1회 비사고 재검사·`analysis.notes`의 `stage25_status=...` 명시 기록, ② `[단행본]` 제목 카드(`#9428124`)·표지 장르 부제(`#11504273`) 발췌 차단, ③ `_fix_rationale_channels` 중복 채널(`#10026524`) 축약, ④ `_guard_unverified_op_attribution` 동일닉 미확인 오귀속 교정(`#11504273`)을 반영했다. 회귀 검증(Python **2,701 passed**·하위 85건, Node **152 passed**, 공식 8회 재생 **0/7,900행**)을 통과했다.
- **[1만 건 v3 완주 및 v2 대비 핵심 성과](VERIFICATION_RESULTS.md#2027-01-01-kst--1안-신뢰성가드-패치-및-1만-건-v3-실전-완료)** · 원글 **10,000건**·댓글 **35,050건**(7,525글)·이미지 글 **5,277건**을 병렬 **12/12**, `VLM/OCR=ON`, `M3_STAGE2_CLAIM_VERIFIER=1`로 완주해 발행 **1,758건**(v1 1,535 → v2 1,714 → v3 **1,758**, W03 P3 `#9145666` `tier2_review` 회수 포함), Work `tier1_auto` **1,287건**, Product `tier1_auto` **1,130건**, 1화 배지 **1,017건**(`lastVolumeUpdateDate=0`), `classify_row` 등급 차이 **0/10,000**, OCR 단독 `tier2_review` 격리 **201/201(100%)**, 비공개 증강 **0/8,242**를 달성했다.
  - **Stage 2 / 2.5 신뢰성**: `llm_stage2:ok` **1,747/1,758(99.37%)**, 평균 `vector_document` **479.9자**(중앙값 456자). **`stage25_status`에서 `unverified_error=0`(0.00%, Fresh24 v4 21.1% → 0%)**을 달성했고(`ok` 1,002 · `repaired_rechecked_ok` 485 · `repaired_recheck_warn` 136 · `skipped_low_risk` 89 · 비사고 폴백 복구 **33건** [`fallback_nonthinking_ok` 29 + `fallback_repaired_rechecked_ok` 4] · 명시 잔여 2건), `c1`–`c5`·내부 말투·문자 깨짐·중복 채널 누출은 **전부 0건**, `queries < 3`은 v2 **39.72%(676건) → v3 5.78%(101건, -85.1%)**로 급감했다.
  - **VLM 절감 및 대시보드 18899 이력 검증**: `dccon.php` **677건**(`emoticon_image_url`)과 로딩 아이콘 **242건**(`placeholder_image_url`)을 선제 차단해 VLM 카탈로그 내 `dccon.php` **0건**을 기록했다(VLM 성공 4,907건 / 청크 4,969건). 상시 대시보드 `127.0.0.1:18899`(PID `136604`, `wrapper_pid=146780`, `expert_pid=55820`, `resources.pid=141976`) 포워딩 근거([`PROCESS_test10000_v3.json`](../../out/test_run_10000_v3_20270101/PROCESS_test10000_v3.json), [`expert_stderr.log:9`](../../out/test_run_10000_v3_20270101/expert_stderr.log#L9), `/api/runs` 1순위 `run_9028ff42b55106e04977d2f1fec296b4`)와 725.6 MiB 이력 API(목록 50.9ms, `'드래곤'` 검색 73.8ms, 상세 60.3–62.1ms, 로그 176.0ms), 보호 DB 5종 SHA-256 불변·사이드카 0개, `README.md` 불변(`bffe1a23…`)을 확인했다.
  - **솔직한 한계 확인**: `#10855962`(「괴담 호텔 탈출기」)는 무음 잘림 없이 `stage25_status=repaired_rechecked_ok`까지 완주했으나, 26B 모델의 한국어 반어/화용 한계로 커뮤니티 "인생픽" 농담을 작중 인물 서사로 읽는 성향이 남아 있어 Pickvel 색인 시 원문·댓글·OCR과 하이브리드 병행(및 `stage25_status` 필터링)이 필요하다.

[남은 과제](CHECKLIST.md#2027-01-01-kst--1안-신뢰성-패치-및-1만-건-v3-실전-실행)로 1만 건 v3 결과의 Pickvel 하이브리드 색인 연계(`stage25_status` 활용) 및 엄격한 W09 `G3`(지지율 ≥95%·A급 0건)가 필요할 경우 Stage 2·2.5 상위 추론 모델 분리(2안) 검토를 남긴다.

## 2026-12-31 KST · Fresh24 v4 미노출 24건 Claude·GPT 동시 재검증 및 1만 건 보류

**v3 4대 보강(`edd1ebd78`)은 `origin/main`에 푸시 완료했고, 상류 메모·시각 요약·표적 UI 차단은 검증 통과했으나 Claude Opus 5.6과 GPT-6.3-Astra 모두 `G3` NO-GO(지지율 ~81%, A급 4~5글)로 1만 건 즉시 재실행 보류(HOLD)를 권고했다.** [Gate 5 승인](../../out/m4_frozen200_final_20261224/GATE5_FINAL_GRADUATION_RECORD_KO.md)은 텍스트 전용 Wave 50 기준선에 한정된다.

- **[Fresh24 v4 미노출 24건 실전 실행](VERIFICATION_RESULTS.md#2026-12-31-kst--fresh24-v4-미노출-24건-claude-opus-56--gpt-63-astra-이중-재검증)** · 기존 7개 풀(7,998건)과 **0건 중복**인 [신규 24건 표본](../../out/fresh24_v4_20261231/FRESH24_V4_SAMPLE_META.json)(원글 24건·댓글 86건, 음성 대조군 4건 포함)을 `edd1ebd78`로 완주했다(`run_id=20261231_165055_592125`, 491.91초, 병렬 12/12, 실패 0건). 상시 대시보드 `127.0.0.1:18899`(PID `136604`) 포워딩 근거([`PROCESS_fresh24_v4.json`](../../out/fresh24_v4_20261231/PROCESS_fresh24_v4.json), [로그 9행](../../out/fresh24_v4_20261231/expert_stderr.log#L9), `/api/runs` 1순위 `run_d3c32050baeef9d3384baa2d1546c853`)와 보호 DB 5종 SHA-256 불변·사이드카 0개, 회귀 시험(Python **2,104 passed**, Node **152 passed**, 공식 8회 저장 재생 **0/7,900행**)을 확인했다.
- **v3 4대 보강 검증 결과** · ① 상류 `uev_compare`/`uev_topic` Stage 2 유입 **0/19(통과)**, ② 전 이미지 `visual_summary` 유입 **0/19(통과)**, ③ 표적 UI 배지 4종(`UP`/`PLUS 독점`/`[NOVEL]`/`작가명 …`)·`dccon.php` **7/7(100%) 차단**, ④ `queries < 3` **0/19(0%)**, 음성 오발행 **0/4**, `G1` 비공개 호출 **0회**, `G2` `classify_row` 차이 **0건**. 단 비표적 발췌 2건(`[단행본]` 제목 줄 `#9428124`, 표지 장르 `#11504273`)과 미확인 동일닉 단정 1건(`#11504273`, 검증기 지적을 보정본이 미반영)이 남았다.
- **이종 두 모델 독립 G3 재채점 수렴 (NO-GO, 지지율 ~81%)** ·
  - **감사자 A (Claude Opus 5.6)** ([보고서](../../out/fresh24_v4_20261231/audit/FRESH24_V4_G3_AUDIT_OPUS56_KO.md)): 공식 **71.6점** / 비례 **83.8점**, 지지율 **81.3%**, A급 **15개/5글**, B급 18개, BM25 Hit@10 0.9684.
  - **감사자 B (GPT-6.3-Astra)** ([보고서](../../out/fresh24_v4_20261231/audit/FRESH24_V4_G3_AUDIT_ASTRA_KO.md)): 공식 환산 **62.09점** / 비례 환산 **76.21점**, 지지율 **80.95%**, A급 **5개/4글**, B급 32개.
  - **양 감사자 수렴 A급 3글**: `#10855962`(인생픽 농담→작중 인물 연애사), `#11002531`(사과 주체 전도), `#9474429`(`후회하고`→`후회하는 전개 대신`).
- **신규 중대 결함 및 모델 한계 확인** · Opus 5.6이 원장 전수 대조로 **Stage 2.5 thinking 검증기가 공개 19건 중 4건(21.1%: `#10855962`, `#11002531`, `#9384948`, `#11665115`)에서 `completion=3,072` 상한에 잘려(`InvalidProviderResponse`) 검증 없이 1차 초안이 그대로 발행**된 결함(위 수렴 A급 3글 중 2글 포함)을 밝혀냈다. 동시에 4회 연속 독립 표본(총 96건)에서 단일 26B 모델(`Gemma-4-26B-NVFP4`)의 한국어 생략 주어·화용 추론 한계(~81% 지지율 정체)도 확인됐다.

[남은 과제](CHECKLIST.md#2026-12-31-kst--fresh24-v4-이중-재검증과-다음-전략-결정)로 Stage 2.5 3,072토큰 무음 잘림·보정본 재검증·비표적 UI 2종 보강, 그리고 **① 무음 잘림 패치 후 재검증 / ② Stage 2·2.5만 상위 모델 분리 / ③ 하이브리드 색인(원문+증강) 조건부 1만 건 투입** 중 방향을 사용자와 결정한다.

## 2026-12-30 KST · Fresh24 v3 미노출 24건 이중 G3 재검증 및 1만 건 투입 보류

**`9df7b7d98` 표적 보강 3종은 100% 통과했으나, 이종 두 모델 모두 `G3` NO-GO로 1만 건 즉시 재실행 보류(HOLD)를 권고한다.** [Gate 5 승인](../../out/m4_frozen200_final_20261224/GATE5_FINAL_GRADUATION_RECORD_KO.md)은 텍스트 전용 Wave 50 기준선에 한정된다.

- **[Fresh24 v3 미노출 24건 실전 실행](VERIFICATION_RESULTS.md#2026-12-30-kst--fresh24-v3-미노출-24건-공식-g3-이중-재검증)** · 기존 8회 원장·카나리·Fresh24 v1/v2·Verify15와 **0건 중복**인 [신규 24건 표본](../../out/fresh24_v3_20261230/FRESH24_V3_SAMPLE_META.json)(원글 24건·댓글 91건, 음성 대조군 4건 포함)을 최신 코드(`47f9fc6eb`)로 완주했다(`run_id=20261230_035416_221842`, 506.85초, 병렬 12/12, 실패 0건, 116회 LLM 호출 잘림 0건, Stage 2.5 18회: `ok` 11 / `needs_fix` 7). 상시 대시보드 `127.0.0.1:18899`(PID `136604`) 포워딩 근거([`PROCESS_fresh24_v3.json`](../../out/fresh24_v3_20261230/PROCESS_fresh24_v3.json), [로그 9행](../../out/fresh24_v3_20261230/expert_stderr.log#L9), `/api/runs` 1순위 `run_cda85012a5199006a6d4c4d7b2f74b72`)와 보호 DB 5종 SHA-256 불변·사이드카 0개를 확인했다.
- **표적 보강(`9df7b7d98`)·안전성 검증 완료** · 양성 **20/20건 공개**(`work_title`·`authors` 20/20 완비, `llm_stage2:ok` 20/20), 음성 대조군 오발행 **0/4건**, `G1` 비공개 Stage 2 호출 **0/46회**, `G2` `classify_row` 차이 **0/24건**, `G4` 내부 기호 누출 **0건**, `dccon.php` **4/4장 100% 차단**, `generic_illustration` 장면 날조 **0/8장**, `"작가명 ..."`·장르/연재 UI 발췌 **0건**, 타작품 약칭 확장 **0건**.
- **이종 두 모델 독립 G3 재채점 (NO-GO — 1만 건 보류 권고)** ·
  - **감사자 A (Gemini)** ([보고서](../../out/fresh24_v3_20261230/audit/FRESH24_V3_G3_AUDIT_GEMINI_KO.md)): 공식 **77.7점** / 비례 **90.3점**, 지지율 **84.3%**, A급 **10개/4글**(고유 4건), B급 20개, BM25 Hit@10 **1.0000**(MRR **0.9900** vs 원문 0.9342).
  - **감사자 B (GPT-6.3-Astra)** ([보고서](../../out/fresh24_v3_20261230/audit/FRESH24_V3_G3_AUDIT_ASTRA_KO.md)): 공식 환산 **63.38점**(v1 57.76→v2 60.55→v3 **63.38**) / 비례 환산 **77.14점**, 지지율 **78.90%**, A급 **7개/6글**, B급 36개, UI 배지 발췌 3건으로 G5 실패 판정.
- **새로 특정된 핵심 구조 원인 4건** · ① 상류 `uev_topic` 요약문이 `_identification_hint`를 거쳐 Stage 2 **7/20건(35%)을 연쇄 오염**(`#10386806` A급 4개, `#11665124` 시스템 요약문 직접 인용, `#11174155` 외형 오귀속 등), ② `dialogue_capture`의 `visual_summary` 유입(`#11496276` Astra A / Gemini B), ③ `"UP ..."`, `"PLUS 독점 ashbeck"`, `"[NOVEL] ... [독점] ..."` 목록 카드 UI 발췌 3건 우회(`#9273462`, `#11665124`), ④ `role=author_match_unverified`(`글쓴이(동일닉)`)을 확정 OP로 취급하도록 한 Stage 2 프롬프트 충돌(`#9863580`, `#11201921`) 및 `queries < 3` 2/20건 회귀.

[남은 과제](CHECKLIST.md#2026-12-30-kst--fresh24-v3-이중-재검증과-1만-건-전-필수-보강)로 위 4건의 결정적 원인(`uev_topic`·`visual_summary` 전면 격리, 목록 카드 UI 배지 필터, `author_match_unverified` OP 단정 해제, 질의 3건 미만 복구)을 수정한 뒤 Fresh24 v4 또는 1만 건 재실행 여부를 결정한다.

## 2026-12-29 KST (야간) · Fresh24 v2 미노출 24건 공식 G3 이중 재감사 및 즉시 보강

**`origin/main` 푸시 완료(`fc2ef1493` + 후속 보강 커밋 예정). Fresh24 v2 실전 실행·안전 관문(`G1·G2·G4·G5`) GO, 의미 품질 `G3`는 큰 폭 개선됐으나 NO-GO(잔여 A급 3~4글).** [Gate 5 승인](../../out/m4_frozen200_final_20261224/GATE5_FINAL_GRADUATION_RECORD_KO.md)은 텍스트 전용 Wave 50 기준선에 한정된다.

- **[Fresh24 v2 미노출 24건 실전 실행](VERIFICATION_RESULTS.md#2026-12-29-kst-야간--fresh24-v2-미노출-24건-공식-g3-이중-재감사)** · 기존 원장 7,900건·카나리 24건·Fresh24 v1 24건·Verify15 15건과 **0건 중복**인 [신규 24건 표본](../../out/fresh24_v2_20261229/FRESH24_V2_SAMPLE_META.json)(원글 24건·댓글 88건, 음성 대조군 4건 포함)을 `run_id=20261229_202356_499151`로 완주했다(471.53초, 병렬 12/12, 실패 0건, 110회 LLM 호출 잘림 0건, Stage 2.5 17회: `ok` 10 / `needs_fix` 7). 상시 대시보드 `127.0.0.1:18899`(PID `136604`) 연결 근거([`PROCESS_fresh24_v2.json`](../../out/fresh24_v2_20261229/PROCESS_fresh24_v2.json), [로그 9행](../../out/fresh24_v2_20261229/expert_stderr.log#L9), `/api/runs` 1순위 `run_412e0821206114c851d81cb01d6817e7`) 및 보호 DB 5종 SHA-256 불변·사이드카 0개를 확인했다.
- **자동 관문·구조 지표 100% 통과** · 공개 18/18건 `llm_stage2:ok`, 음성 대조군 오발행 **0/4건**, `G1`(비공개 6건 Stage 2 호출 **0회**), `G2`(`classify_row` 차이 **0/24건**), `G4`(내부 기호 누출 **0건**), `G5`(발췌 단일 이미지 문자 일치 **16/16건**), `dccon.php` **5/5장 사전 차단**(디시콘 발췌 0건), `queries < 3` **0/18건(0%)**.
- **이종 두 모델 독립 G3 재채점 결과 (NO-GO, 큰 폭 개선)** ·
  - **감사자 A (Gemini)** ([보고서](../../out/fresh24_v2_20261229/audit/FRESH24_V2_G3_AUDIT_GEMINI_KO.md)): 공식 **77.3점**(v1 68.4, **+8.9**), 비례 **90.6점**(v1 80.3, **+10.3**), 주장 지지율 **89.2%**(v1 79.4%, **+9.8%p**), A급 **5개/4글**(v1 19개/8글, **-73.7%**), B급 **13개**(v1 42개, **-69.0%**).
  - **감사자 B (GPT-6.3-Astra)** ([보고서](../../out/fresh24_v2_20261229/audit/FRESH24_V2_G3_AUDIT_ASTRA_KO.md)): A급 **3개/3글**(v1 13개/10글, **-76.9%**), 가중 지지율 73.27%(번들 추출기의 `work_title`/`authors` 누락으로 분리된 서지 B 22개 제외 시 **80.49%** / 지지 가정 시 **82.24%**), 공식 환산 60.55점·비례 환산 73.33점.
  - **양 감사자 공통 수렴 A급**: `#11069507`(`generic_illustration` `visual_summary`가 작중 장면으로 유입), `#8731665`(불륜 주체 전도). 단독 지적: `#11616838`(극성 반전), `#9682957`('검머대' 임의 풀네임 확장), `#9585872`(질의 주어/목적어 전도).
- **감사 직후 결정적 보강 적용** · [`content_enrichment.py`](../../src/llm_batch/hybrid_m3/content_enrichment.py)에서 `_captures()`가 `_NON_TEXT_IMAGE_KINDS`(`generic_illustration` 등)의 `visual_summary`까지 원천 제외하도록 수정(`#11069507` 제거), `_AUTHOR_LABEL_EXCERPT_RE`·`_UI_ONLY_EXCERPT_RE` 확장으로 `"작가명 ..."`·`"웹소설 · 판타지 · 매일 연재"` UI 발췌 3/16건 제거, 타작품 약칭 임의 확장 금지 규칙을 추가해 Python **2,103 passed**, Node **152 passed**, 공식 8회 저장 재생 **0/7,900행**을 확인했다.

[남은 과제](CHECKLIST.md#2026-12-29-kst-야간--fresh24-v2-공식-g3-이중-재감사와-후속-보강)로 복합 대화 주체/극성 반전(`#8731665`·`#11616838`) 고도화, 상류 오판 자기모순(`#9316857`) 검토 큐 신호 연계, 감사 번들 `work_title`/`authors` 직렬화 정정 후 필요 시 Fresh24 v3 재검증을 남긴다.

## 2026-12-29 KST · 원격 푸시, Fresh24 이중 감사·근본 개선(Stage 2.5) 및 W03 P3 안전 적용

**기존 8커밋(`6c30f377c..69bfe3fdd`)을 `origin/main`에 푸시 완료했고, 후속 개선 코드·테스트·문서는 로컬 `main`에 반영(신규 푸시 대기).** [Gate 5 승인](../../out/m4_frozen200_final_20261224/GATE5_FINAL_GRADUATION_RECORD_KO.md)은 텍스트 전용 Wave 50 기준선에 한정된다. 신규 독립 표본(Fresh24)에서 G3가 **NO-GO**로 확인돼 결정적 가드 + 선택적 Stage 2.5 검증기 + W03 P3 안전 경계를 구현했고, 15건 실전 재검증에서 A급 오류 8/9건 해소와 `#9145666` 회수(`tier2_review`)를 확인했다(신규 미노출 24건 공식 G3 재채점은 남은 과제).

- **[Fresh24 이중 독립 G3 감사](VERIFICATION_RESULTS.md#2026-12-29-kst--fresh24-이중-감사-stage-25-개선-및-w03-p3-검증)** · 1만 건 v2 결과에서 기존 카나리와 중복 0건인 [신규 24건 표본](../../out/test_run_10000_v2_20261227/audit_fresh24_20261229/fresh24_audit_bundle.json)을 이종 두 모델([Gemini 감사](../../out/test_run_10000_v2_20261227/audit_fresh24_20261229/FRESH24_G3_AUDIT_GEMINI_KO.md) 68.4점·지지율 79.4%·A급 19개/8글, [GPT-6.3-Astra 감사](../../out/test_run_10000_v2_20261227/audit_fresh24_20261229/FRESH24_G3_AUDIT_ASTRA_KO.md) 45.05/78점·지지율 80.22%·A급 13개/10글)로 독립 감사해 모두 **G3 NO-GO**를 확인했다. 1만 건 전체에서 `dccon.php` 이모티콘이 VLM 4,186장 중 701장(16.7%)을 소모하고, `queries < 3`이 676/1,702건(39.7%)인 구조 결함도 특정했다.
- **결정적 가드·Stage 2.5 검증기·W03 P3 안전 경계 구현** · [`vlm_ocr_assist.py`](../../src/llm_batch/hybrid_m3/vlm_ocr_assist.py) `dccon.php` 선제 차단(`emoticon_image_url`), [`content_enrichment.py`](../../src/llm_batch/hybrid_m3/content_enrichment.py) 비텍스트/UI 발췌 제거·`_captures` 디시콘 fallback 차단·작품 약칭/공식 제목 단어 격리·채널 오기 자동 교정·한글 내 일본어 가나 깨짐(`반ロ환지폐`) 재시도·선택적 **Stage 2.5 thinking Claim Verifier & 1회 보정**(`M3_STAGE2_CLAIM_VERIFIER=1`), [`pipeline.py`](../../src/llm_batch/hybrid_m3/pipeline.py) `_identification_hint` 공식 태그·자유 서술 오염 차단, 그리고 104,502건 전수 조사(13건 적중: 12 양성, 1 교차 IP 오탐 `#10752228`)를 거쳐 [`catalog.py`](../../src/llm_batch/hybrid_m3/catalog.py)·[`official_catalog.py`](../../src/llm_batch/hybrid_m3/official_catalog.py)·[`pipeline.py`](../../src/llm_batch/hybrid_m3/pipeline.py)에 `answered_bracket_subtitle_no_tag` 필수 UEV 트리거 기반 **W03 P3(`tier2_review` 격리)**를 반영했다.
- **15건 실전 엔드투엔드 검증·대시보드 18899 연결** · `run_id=20261229_175403_929252`([`PROCESS_verify15.json`](../../out/verify_followup_15_20261229/PROCESS_verify15.json), [`expert_stderr.log`](../../out/verify_followup_15_20261229/expert_stderr.log#L9), `127.0.0.1:18899`, PID `136604`, 병렬 12/12, 295.55초, 실패 0건, 69회 LLM 호출 잘림 0건)에서 **W03 P3**: `#9145666`(「[히로아카] 핏빛 연가와 패배자의 커튼콜」) `tier2_review` 정상 회수 및 600자 평판·인물 증강 생성, 적대적 교차 IP `#10752228` 보류 유지(오발행 0건). **Fresh24 A급 10건** 중 발행 9건에서 **8/9건 A급 완전 해소**(`#9529961` 은어 `'찌쮸'` 인물 오인 1건 잔여), `dccon.php` 4장 전부 0 VLM 호출, `queries >= 3` 10/10건(100%), `c1`–`c5` 누출 0건, 비공개 Stage 2 호출 0건.
- **회귀·재생·무결성** · Python **2,102 passed / 1 skipped / 85 subtests passed / 0 failed**, Node **152 passed / 3 skipped / 0 failed**, 공식 8회 저장 재생 **0/7,900행(0/345,100필드)**, 보호 DB 5종 SHA-256 불변·사이드카 0개, `README.md` 불변.

[남은 과제](CHECKLIST.md#2026-12-29-kst--fresh24-이중-감사-stage-25-개선-및-w03-p3-안전-적용)로 신규 미노출 24건(Fresh24 v2) 공식 G3 독립 재채점, `#9529961` 유형 비인물 은어 보강 검토, 및 신규 로컬 커밋의 `origin/main` 푸시 결정을 남긴다.

## 2026-12-28 KST · 댓글 포함 1만 건 v2 실전 재실행 완료

**실행·안정성 GO, 의미·증강 품질은 별도 감사 대기(`semantic_approval=NOT_EVALUATED`).** [Gate 5 승인](../../out/m4_frozen200_final_20261224/GATE5_FINAL_GRADUATION_RECORD_KO.md)은 기존과 같이 텍스트 전용 Wave 50(`b4deb320…`) 기준선에 한정된다. 12월 26일 이후 v2·대시보드·사전 패치(`35429ec19`)는 모두 로컬 `main`에 커밋돼 있으며 `origin/main`에는 아직 푸시하지 않았다.

- **[댓글 복원 1만 건 v2 재실행](VERIFICATION_RESULTS.md#2026-12-28-kst--댓글-포함-1만-건-v2-실전-재실행)** · `run_id=20261227_180733_765605`에서 원글 10,000건과 원본 댓글 35,050건(7,525개 글), 이미지 글 5,277건을 인라인 VLM/OCR 기본 ON과 Pickvel Stage 2 v2로 처리해 **10,000/10,000건 완료, 실패 0건**(35,254.3초, 요청·실효 병렬도 12/12)을 달성했다.
- **v1(12월 24일, 댓글 0건) 대비 변화** · 발행은 1,535건(9,991건 중) → **1,714건(10,000건 중, +179건)**으로 늘었고 Work `tier1_auto` 1,287건, Product `tier1_auto` 1,135건, 1화 배지 1,024건(`lastVolumeUpdateDate=0`)을 유지했다. VLM은 3,520개 글에서 4,186장 성공(실패 16건, 99.62%)했고 로딩 아이콘 242건을 선제 차단했다. OCR 단독 근거 145/145건(100%)은 양쪽 `tier2_review`에 격리됐다.
- **Pickvel Stage 2 v2 & 사전 패치 실전 확인** · 공개 1,714건 중 `llm_stage2:ok` 1,702건(99.30%, 비공개 호출 0건), 평균 `vector_document` 469.8자(중앙값 455.0자), `c1`–`c5` 누출 0건(기존 209건), 내부 말투·키릴 문자 깨짐 각 0건이었다. [`metadata_gate.py`](../../src/llm_batch/hybrid_m3/metadata_gate.py#L72) 날짜 오탐 수정(`35429ec19`)으로 R2에서 잘못 보류됐던 `#9526467`(「갓 오브 블랙필드」)이 정상 발행됐다.
- **대시보드 18899 실전 연결·720.8 MiB 이력 확인** · [실행 기록](../../out/test_run_10000_v2_20261227/PROCESS_test10000_v2.json)과 [로그 9행](../../out/test_run_10000_v2_20261227/expert_stderr.log#L9)에 `127.0.0.1:18899`(PID `136604`, `wrapper_pid=25428`, `expert_pid=45836`, `resources.pid=73508`) 포워딩이 기록됐다. 결과 JSON 755,806,883바이트(720.8 MiB)를 이력 API로 첫 색인 6.57초, 이후 목록 53.8ms, 한글 검색 112.2ms, 단건 상세 64.5–78.5ms, 원문 로그 172.1ms(84줄)로 조회했다. 보호 DB 5종 SHA-256과 `README.md`는 모두 불변이며 SQLite 사이드카는 0개다.

[남은 과제](CHECKLIST.md#2026-12-28-kst--댓글-포함-1만-건-v2-실전-재실행)로 1만 건 v2 또는 신규 독립 표본의 증강 품질(G3 A급 0건 여부) 사후 감사, 괄호 접두어 생략 댓글 단독 회수(W03 P3) 별도 검토, 로컬 `main` 커밋 푸시 여부 결정을 남긴다.

## 2026-12-26 KST · Pickvel 벡터 검색 증강 v2와 대시보드

**증강 품질은 NO-GO다.** [Opus 5.6 독립 감사](../../out/canary_pickvel_aug_20261226/CANARY24_R2_QUALITY_AUDIT_OPUS56_KO.md)에서 R2는 72.7점(R1 70.2점)을 받았다. G1·G2·G4·G5는 통과했지만 공개 16건 중 5건에 A급 오류 6개가 남아 G3에 실패했다. [Gate 5 승인](../../out/m4_frozen200_final_20261224/GATE5_FINAL_GRADUATION_RECORD_KO.md)은 텍스트 전용 Wave 50(`b4deb320…`)에 한정된다. 검증 당시 v2 변경분은 `main` 작업 트리에만 있었고 커밋·푸시하지 않았다.

- [증강 v2와 인라인 VLM/OCR](VERIFICATION_RESULTS.md#24건-카나리와-대시보드-연결)을 같은 24건으로 두 번 검증했다. VLM thinking을 끄고 출력 상한을 4,096토큰으로 늘린 뒤 R2에서 13/13회 성공했다. OCR로 `#10315546` 「죽었다 깨어도 수선」을 회수했다(`tier2_review`). [공식 8회 재생](VERIFICATION_RESULTS.md#증강-v2-호환성과-판정-재생)의 저장 판정 차이는 0/7,900행이었다.
- [대시보드 상세](EXPERT_DASHBOARD_DESIGN_KO.md#게시글-상세와-원글-주소) 상단에 작품·원글 URL과 복사 버튼, LLM 식별 근거와 Pickvel 증강·OCR을 배치했다. [R2 실행 기록](../../out/canary_pickvel_aug_20261226/PROCESS_canary24_r2.json)의 대시보드는 `127.0.0.1:18899`, PID `136604`다. [실브라우저 재검증](VERIFICATION_RESULTS.md#대시보드-화면과-목록-성능)에서 지적 7건을 모두 해소했다.
- **[1만 건 안정성 시험 정정](VERIFICATION_RESULTS.md#댓글-누락-정정과-입력-경고)** · `20261224_180524_454217` 입력에서 7,518개 글의 원본 댓글 35,019건이 빠졌다. 연결된 댓글이 0건인 상태에서 원글 9,991건을 처리했다.

[남은 과제](CHECKLIST.md#남은-품질-검증)로 Stage 2의 근거 검증을 보강하거나 모델·thinking을 조정한 뒤 새 표본에서 품질을 다시 평가한다. `#9526467`처럼 작성 연도를 회차로 읽는 오류도 수정해야 한다. 괄호 접두어가 생략된 댓글 단독 답변 회수(W03 P3)는 별도 검토한다.

## 2026-12-25 KST · Gate 5 최종 졸업

**[Gate 5 APPROVED](../../out/m4_frozen200_final_20261224/GATE5_FINAL_GRADUATION_RECORD_KO.md)** · 사용자가 22:28 KST에 텍스트 전용 `hybrid-m3` Wave 50 기준선의 졸업을 승인했다. M4 Frozen 200에서 자동 확정 7/7, 발행 11/11, 음성 오발행 0/171이었다. 양성 29건 중 7건을 자동 확정한 재현율(24.14%)과 사전 수치 합격선 부재를 수용하고 W47–W50과 M4 누적 5,000건의 정밀도를 함께 고려했다.

**최근 완료** · `origin/main`에 코드 정리·한글 주석·이모지 제거 등 6개 커밋(`3ec22e890`부터 `35c2ab00e`까지, 저장 판정 차이 0/7,900)과 대시보드 로그 잘림·128 MiB 초과 시 404·모달 배치·실시간 복구 수정(`6c30f377c`)을 푸시했다.

[1만 건 안정성 시험](VERIFICATION_RESULTS.md#1만-건-실전-안정성-시험)에서 실제 입력 9,991/9,991건을 18,529.2초(5시간 8분 49초)에 처리했고 실패는 0건이었다. 발행 1,535건 중 Work S는 1,295건, Product는 1,138건, 1화 배지는 1,027건이었다. [실행 기록](../../out/test_run_10000_20261224/PROCESS_test10000.json)에 따르면 `20261224_180524_454217` 실행 중 `127.0.0.1:18899`에서 대시보드를 교체했고(PID 115920 → 49900) 체크포인트 3,995/3,995건이 복구됐다.

**다음 단계** · 인라인 VLM/OCR 기본 ON과 Pickvel Stage 2 커뮤니티 내용 증강 추출은 별도 회귀 검증 후 적용한다. OCR 단독 후보는 `tier2_review`에 격리한다. 대시보드 상세 정보는 화면 상단으로 옮긴다.

아래 기록의 승인 대기 문구와 대시보드 PID는 각 기록 시점의 상태다.

## 2026-12-24 KST · Gate 4 기준선 승인과 Gate 5 졸업 판정

**Gate 4 · 공식 기준선 승인(APPROVED)** 사용자는 11:04 KST에 [Wave 50 기준선 승격과 M4 Frozen 200 단회 개봉](../../out/m4_frozen200_final_20261224/GATE4_BASELINE_PROMOTION_RECORD_KO.md)을 승인했다. 코드 변경 없이 278개 파일의 릴리스 핀 `b4deb320…`을 공식 기준선으로 확정했다.

**Gate 5 · 조건부 통과(Conditional GO)** [독립 감사](VERIFICATION_RESULTS.md#m4-단독-결과와-판정-근거)에서 정확성과 운영 검증을 통과했다. Work S와 상품 의미 판정은 각각 7/7이었고 음성 171건에서 오발행은 없었다. 다만 작품을 특정할 수 있는 29건 중 자동으로 찾은 글은 7건(24.14%)으로, Gate 3의 참고 기준(Work S 35%, 상품 30%)에 미달했다.

개봉 전에 Gate 5 수치 합격선을 정하지 않았다. 이 조건과 재현율을 수용해 최종 졸업과 운영 발행을 승인할지는 사용자가 결정한다. 그때까지 `production_enable_allowed=false`를 유지하며 Gate 4 승인은 유효하다. 아래의 Wave 50과 이전 기록은 각 실행 당시의 판정을 담고 있다.

[실행 전용 대시보드](VERIFICATION_RESULTS.md#m4-단회-실행과-대시보드)는 18899 포트에서 래퍼 PID 116336과 서비스 PID 88328로 ACK 109/109건을 받은 뒤 종료했다. 현재 같은 포트의 리스너는 사용자 대시보드 PID 115920이다.

## 2026-12-24 KST · Wave 50 공식 7회차 Shadow 1,200 최종 판정

**현행 완전 자동 헌장에서 처음으로 한 번의 공식 실행으로 Gate 1–3을 모두 통과했다.** [최종 감사](../../out/m3_wave50_20261224/s4_official_shadow1200/final_audit/WAVE50_S4_FINAL_AUDIT_AND_VERDICT_OPUS56_KO.md)에서 면제는 0건이었다. 기준선 승격과 운영 발행은 사용자 승인을 기다린다.

| 게이트 | 판정 | 근거와 남은 조건 |
|---|---|---|
| 1 원장·단회 노출 | GO | 공식 7회·7,700글·사전 검사 7건. 새 표본 재분류 차이 0/1,200 |
| 2 운영 | GO | Search 305/305, 내부 Crawl4AI 347/347. 각각과 합산 모두 11/11, 사이드카 82/82 통과 |
| 3 완전 자동 품질 | GO | 네 계층 모두 정밀도 ≥ 95%, 양측 95% Wilson 하한 ≥ 90%. 자동 재현율은 Work S 39.84%, 상품 35.68%. 수정일 유입 0건 |
| 4 기준선 승격·운영 발행 | **ELIGIBLE (PENDING EXPLICIT USER SIGN-OFF)** | 명시적 승인 전까지 `production_enable_allowed=false` 유지 |
| 5 M4 Frozen 200 | **SEALED / NO-GO** | Gate 4 승인 후에도 개봉에는 별도 사용자 승인이 필요하다. |

**승인 전 고려할 점**은 [품질 검산과 민감도](VERIFICATION_RESULTS.md#wave-50-품질-검산)에 정리했다. 선택 건수가 같을 때 Work S+A와 1화 배지는 정답이 한 건만 줄어도 미달한다. 문피아 두 건을 오답으로 처리하면 상품과 배지가 모두 미달한다. [남은 작업](CHECKLIST.md#wave-50-승인과-후속-검증)에서 승인과 후속 검증을 구분했다.

[상시 대시보드](http://127.0.0.1:18899)는 Wave 50 코드로 실행 중이다. 확인 당시 PID는 `110544`이고 `/api/health`는 HTTP 200이었다. 색인 373건 중 첫 항목은 Wave 50 공식 실행이다. [검증용 서버 연결·종료 기록](VERIFICATION_RESULTS.md#wave-50-대시보드)은 별도로 남겼다.

## 2026-12-24 KST · Wave 49 공식 6회차 Shadow 1,200 최종 판정

**완전 자동 품질(Gate 3)은 현행 헌장에서 처음으로 네 계층을 모두 통과했다. 외부 검색 시간 초과 8건으로 운영(Gate 2)이 미달해 기준선 승격과 운영 발행은 보류한다.** [최종 감사](../../out/m3_wave49_20261223/s4_official_shadow1200/final_audit/WAVE49_S4_FINAL_AUDIT_AND_VERDICT_OPUS56_KO.md)에서 예외는 인정하지 않았다.

| 게이트 | 판정 | 근거 |
|---|---|---|
| 1 원장·단회 노출 | GO | 공식 원장 6회·6,500글·사전 검사 6건, 재분류 차이 0/1,200 |
| 2 운영 | NO-GO | Search와 Cumulative 모두 10/11 WARN. 내부 Crawl4AI는 325/325, 11/11 |
| 3 완전 자동 품질 | GO | 네 계층 모두 정밀도 ≥ 95%, 양측 95% Wilson 하한 ≥ 90%. Work S 재현율 41.94%, 상품 37.10%, 수정일 유입 0건 |
| 4 기준선 승격·운영 발행 | NO-GO | Gate 2 미달로 `production_enable_allowed=false` 유지 |
| 5 M4 Frozen 200 | SEALED / NO-GO | Gate 1–4 통과 후 별도 사용자 승인 필요 |

노벨피아에서 이미 수집한 회차 목록의 EP.1 날짜를 확인해 1화 배지 56건을 추가했다. 같은 표본에서 이 근거를 빼면 의미 기준 배지 하한은 89.31%, 포함하면 91.93%다. 현재 선택 수에서 통과에 필요한 정답보다 한 건 많다. [계층별 성적과 원인 분석](VERIFICATION_RESULTS.md#wave-49-품질-검산)에서 단독 판정과 회차별 합산치를 구분했다.

**Wave 50의 우선 과제**는 9·13번 샤드의 네이버 검색 경로 복구다. 선점 직전 16개 샤드에서 실제 검색 결과 페이지를 확인하고, 미노출 글 1,200건과 새 블라인드 골드로 공식 단회 실행을 한 번 진행한다. 같은 실행에서 Gate 1–3을 모두 통과해야 한다. [후속 체크리스트](CHECKLIST.md#wave-50-검증-조건)에 코드 변경 시 필요한 재심사도 정리했다.

[사용자 대시보드](http://127.0.0.1:18899)는 PID `82212`로 실행 중이다. [실행별 연결·종료 기록](VERIFICATION_RESULTS.md#wave-49-대시보드)에서 검증용 서버와 구분했다.

## 2026-12-23 KST · Wave 48 공식 5회차 Shadow 1,200 최종 판정

**Gate 1 원장과 Gate 2 운영은 GO, Gate 3 완전 자동 품질과 Gate 4 기준선 승격·운영 발행은 NO-GO다.** `production_enable_allowed=false`를 유지한다. Gate 5의 **M4 Frozen 200은 SEALED / NO-GO**다. Gate 1–4를 통과한 뒤에도 개봉에는 별도 사용자 승인이 필요하다.

[완전 자동 전용 헌장](../../out/m3_wave47_20261222/WAVE47_CHARTER_FULL_AUTO_ONLY_KO.md)에 따라 동결 골드의 특정 작품 373건을 재현율 분모로 썼다. [최종 감사](../../out/m3_wave48_20261222/s4_official_shadow1200/final_audit/WAVE48_S4_FINAL_AUDIT_AND_VERDICT_GPT63ASTRA_KO.md)에서 미달한 조건은 두 가지다.

- **Work S 재현율**은 129/373(34.58%)로 35%까지 0.42%p, 정답 2건이 부족했다. 정밀도와 하한은 통과했다.
- **1화 배지의 양측 95% Wilson 하한**은 87.12%로 90%에 2.88%p 못 미쳤다. 의미 기준으로 40건 중 판매처가 다른 #462 한 건이 오탐이었다. 정밀도는 97.50%로 통과했다.

Work S+A와 의미 기준 Product D+S+A는 모두 통과했다. 상품 재현율은 119/373(31.90%)로 30%를 넘었다. W47·48을 합치면 네 계층 모두 정밀도와 하한을 충족하지만 승격은 W48 단독 결과로 판정했다.

[Stage 1 구현 검토](../../out/m3_wave48_20261222/s1_review/WAVE48_S1_REVIEW_ASTRA63_KO.md)와 [Stage 3 확인 심사](../../out/m3_wave48_20261222/s3_pregate_confirm/WAVE48_S3_CONFIRM_AUDIT_ASTRA63_KO.md)는 GO다. [공식 실행](../../out/m3_wave48_20261222/s4_official_shadow1200/WAVE48_S4_OFFICIAL_RUN_REPORT_KO.md) 후 선점 원장은 실행 5회·게시글 5,300건·사전 검사 5건이다. 검색과 내부 Crawl4AI는 W46부터 3회 연속 각각 11/11을 통과했다. [사용자 대시보드](http://127.0.0.1:18899)는 PID 72556으로 유지 중이다.

다음 실험은 검색 없이 미발행된 110건에서 회수 후보를 찾거나, #462처럼 판매처 요구와 입점 희망이 갈리는 사례를 검증하는 방향이 있다. [후속 검증 항목](CHECKLIST.md)과 [단독·누적 지표 및 대시보드 수신 기록](VERIFICATION_RESULTS.md)을 참고한다.

> 아래는 헌장 확정 당시의 계획과 회차별 기록이다. Wave 48 우선순위의 실행 결과는 위 판정과 검증 문서에 반영했다.

## 2026-12-22 16:17 KST 정책 전환 · 완전 자동 전용

**사용자 확정에 따라 [Tier 1 Auto 전용 헌장](../../out/m3_wave47_20261222/WAVE47_CHARTER_FULL_AUTO_ONLY_KO.md)을 적용한다.** 사람 D-2 검토 게이트를 폐지했다. `PENDING_HUMAN_TIMING`, 1,200글당 ≤ 7.2인시, 2인 오승인율 ≤ 1%, 자동·검토 합산 재현율은 승격 조건에서 제외한다. D-2 내보내기는 선택적 오프라인 진단에만 쓴다.

**W47 원장·운영 GO, Full-Auto 품질과 승격 NO-GO.** 남은 승격 조건은 Gate 3이다. 자동 4계층 모두 정밀도 또는 Wilson 하한이 미달했다. 자동 재현율은 Work S 32.48%(기준 35%), 의미 기준 Product D+S+A 29.44%(기준 30%)다. Gate 1–3 통과 시 기준선 승격과 운영 발행을 승인한다. **M4 Frozen 200은 Gate 1–4 충족 후 별도 승인까지 SEALED / NO-GO**다.

### Wave 48 우선순위

1. **Work S 오귀속을 줄인다.** 마지막 1~2% 개선을 위해 `#191·#415·#422·#564·#589·#825·#868·#879` 8건의 반증, 후보 누락, 단서 부족과 표제 정책을 점검한다.
2. **공개일 근거를 확보한다.** 작품과 URL이 일치하고 `D`만 미확인인 12건에서 게시일 이전 공개를 입증한다. 전부 자동 회수하면 상품 재현율은 최대 +2.8%p다. 1화 공개 근거까지 확인한 건으로 배지 표본을 늘린다.
3. **오탐 없이 자동 회수를 늘린다.** UEV의 과도한 담화 차단을 줄이고 VLM OCR 결과를 카탈로그·U1과 대조해 자동 회수 효과를 검증한다.

> 아래는 정책 전환 전의 회차별 감사 기록이다. P1 합산 수치와 사람 검토 상태는 당시 기준으로 보존한다.

## 2026-12-22 KST · Wave 47 공식 4회차 Shadow 1,200 완료 (P1 헌장 확정 · 운영 2연속 전면 11/11 GO · Track A 실충돌 0누수 · 담화 16/16 · 승격/M4 NO-GO)

**원장·운영 GO, 품질·승격 NO-GO.** W46에 이어 검색과 내부 Crawl4AI가 모두 11/11을 통과했다. W47 자동 상품 133건에서 판매처·판형 충돌은 0건이었지만, 작품을 잘못 연결한 7건이 그대로 상품 오류가 됐다. 자동 4계층 모두 승격 기준에 미달했다. [최종 감사 4-E](../../out/m3_wave47_20261222/s4_official_shadow1200/final_audit/WAVE47_S4_FINAL_AUDIT_AND_VERDICT_GPT63ASTRA_KO.md)

### 판정 기준과 실행 근거

[P1 2-Tier 목표 헌장과 Wave 47 의미 기반 상품 적합성 평가 기준](../../out/m3_wave47_20261222/WAVE47_CHARTER_P1_AND_SEMANTIC_RUBRIC_KO.md)을 공식 채택했다. 자동 계층별 정밀도(P) ≥95%와 양측 95% Wilson 하한 ≥90%를 함께 요구한다. 합산 재현율(R)은 자동 정답과 글별 D-2 승인 정답의 합집합으로 계산한다.

- `M3_PRODUCT_ALIGNMENT_MODE=llm`에서는 Gemma-4가 글·댓글과 동일 작품의 상품 목록을 보고 실제 이용·입점과 희망·비교를 구분한다. 별도 공식 상품을 지칭할 때만 다른 판형을 충돌로 본다. `_post_conflict` 정규식은 `legacy`에만 남겼다. 코드·DB·U1은 URL, 표제·저자, 게시일 선행, 원장 무결성을 검증한다.
- [S1-H 재심 GO](../../out/m3_wave47_20261222/s1_review/WAVE47_S1_REVIEW_ASTRA63_KO.md)로 278개 파일의 `release_sha256 = c970adb736d1f2e93402b40c1c294a70fe93e48d8461a7b98b00bd3904f2b876`을 승인했다. 지정 pytest 2,825건과 하위 시험 49건 통과, 저장 분류 차이 0/2,900건이다.
- [Stage 3 확인 실행 GO](../../out/m3_wave47_20261222/s3_pregate_confirm/WAVE47_S3_CONFIRM_AUDIT_ASTRA63_KO.md). `v1_smoke12` 11/11, 보존 DB 재판독 `EXACT`. Stress 200×3은 PASS 4/4, HARD 12/12×3, TP 91/92/90, FP 3/3/3, P 중앙값 96.81%, Track A 유효 34/34였다.
- [Stage 4 블라인드 표본 GO](../../out/m3_wave47_20261222/s4_shadow1200_prep/WAVE47_S4_SAMPLE_AUDIT_ASTRA63_KO.md). `seed=2026124701`, 입력 `53eda3fe…`, 선점 직전 게시글 ID·기본 지문·보조 지문 중복 0/0/0건이다. [4-B 공식 실행](../../out/m3_wave47_20261222/s4_official_shadow1200/WAVE47_S4_OFFICIAL_RUN_REPORT_KO.md) `run_id=34cf3a8428d146c9a085b614d167acf8`은 병렬 12/12, `BOUND / fresh / SINGLE_EXPOSURE_EXACT / EXACT`였다. 독립 판독 8/11에 저장 증빙을 더해 검색 11/11, 내부 Crawl4AI 포함 11/11, 앱 추적 100%를 확인했다.
- 대시보드 `18899`의 래퍼/서비스 PID는 `120704/68296`이다. `expert.log`에 `START 0 → END 1,200`과 ACK 723건이 남았다. 서비스 강제 종료 후 [정리 기록](../../out/m3_wave47_20261222/s4_official_shadow1200/VERIFY_CLEANUP_s4.json)에서 `residual_pids=[]`, `listener_pids=[]`를 확인했다. 공식 원장 `437c2024…`의 실행/글/사전 검사 수는 **4/4,100/4**다.
- [GPT-6.3-Astra와 Claude Opus 5.6의 독립 블라인드 판정](../../out/m3_wave47_20261222/s4_blind_consensus/BLIND_ADJUDICATION_REPORT_KO.md)은 5분류 1,067/1,200(κ=0.8132), 이진 1,135/1,200(κ=0.8801)이 일치했다. 공통 양성 381건 중 제목 370/381, 필수 판매처 378/381, 별도 판형 374/381이 일치했다. 결과 개봉 전 동결한 합의본 `6faf5e5d…`의 `specific_work`는 428건이다.

### 회차별 정밀도와 하한

각 칸은 정답/선택, P [Wilson 하한] 순이다. W45·46과 3회 합산의 상품·배지는 Strict 기준이다. 이전 골드에는 의미 필드가 없어 Semantic 합산은 산출하지 않았다. 작품 기준은 두 채점에서 같다.

| 계층 | W45 | W46 | W47 Strict | W47 Semantic | 합산 N=3,600 |
|---|---|---|---|---|---|
| 발행 작품 | 167/181 92.27% [87.44%] | 180/192 93.75% [89.39%] | 164/178 92.13% [87.23%] | 164/178 92.13% [87.23%] | 511/551 92.74% [90.27%] |
| 발행 상품 | 143/181 79.01% [72.50%] | 157/192 81.77% [75.70%] | 144/178 80.90% [74.50%] | 150/178 84.27% [78.20%] | 444/551 80.58% [77.07%] |
| Work S | 147/155 94.84% [90.15%] | 159/164 96.95% [93.06%] | 139/147 94.56% [89.63%] | 139/147 94.56% [89.63%] | 445/466 95.49% [93.21%] |
| Work S+G | 147/155 94.84% [90.15%] | 158/163 96.93% [93.02%] | 139/147 94.56% [89.63%] | 139/147 94.56% [89.63%] | 444/465 95.48% [93.19%] |
| Work S+A | 139/146 95.21% [90.43%] | 156/161 96.89% [92.94%] | 133/141 94.33% [89.20%] | 133/141 94.33% [89.20%] | 428/448 95.54% [93.21%] |
| Product D+S+A | 124/134 92.54% [86.81%] | 137/151 90.73% [85.04%] | 121/133 90.98% [84.89%] | 126/133 94.74% [89.53%] | 382/418 91.39% [88.31%] |
| Product D+S | 124/135 91.85% [86.00%] | 137/151 90.73% [85.04%] | 121/133 90.98% [84.89%] | 126/133 94.74% [89.53%] | 382/419 91.17% [88.07%] |
| 1화 배지 E+S+A | 36/41 87.80% [74.46%] | 52/55 94.55% [85.15%] | 46/50 92.00% [81.16%] | 49/50 98.00% [89.50%] | 134/146 91.78% [86.18%] |

**3회 합산 Work S와 Work S+A는 모두 PASS**다. 회차마다 릴리스와 표본이 달라 W47 단독 미달 판정은 유지한다. 의미 기준 자동 상품 오답 7건은 전부 Work S 오답과 겹쳤다. 1화 배지 오답 1건도 작품 귀속 오류였고 `lastVolumeUpdateDate` 유입은 0건이다.

### 검토로 회수할 수 있는 범위

- **Track A** 실호출은 17/17 유효(100%), 31,046토큰(전체의 0.67%)이었다. 호출 내 충돌 판정은 TP 1(`#948`), FP 0, FN 0, TN 16이며 정상 자동 상품 오보류는 0건이다. `#948`은 D·A에서 이미 탈락해 추가 차단은 0건이다. 전체 발행 178건에서는 호출되지 않은 `#7`이 FN 1건이었고 S 미달로 검토 큐에 남았다.
- **[Track B-2](../../out/m3_wave47_20261222/track_b2_recall_levers/TRACK_B2_RECALL_LEVERS_AUDIT_KO.md)** `discourse_review` 후보 16/16(100%)이 정답이었다. 기존 작품 검토에 담화를 더하면 합산 R 상한은 164/428(38.32%) → 180/428(42.06%, +3.74%p)이다. 상품은 150/428(35.05%)이다. 정답만 모두 승인하면 M1(작품 ≥40%, 상품 ≥33%)을 넘고 M2(작품 ≥45%)까지 13건이 더 필요하다. `initial_t1_t2_branch` 10개 필드가 1,200/1,200건에 남아 모든 FN의 초기 분기를 추적할 수 있다.
- **[Track B-1 선택적 VLM OCR](../../out/m3_wave47_20261222/track_b_vlm_ocr/TRACK_B1_VLM_OCR_PILOT_REPORT_KO.md)** 파일럿에서 코호트 A의 카탈로그 결속 P는 12/12, R은 12/33이었다. 평균 행 지연은 62.72초에서 15.67초로 줄었고(약 4배 속도), 밈 오탐률은 40%에서 8%로 낮아졌다. [vlm_ocr_assist.py](../../src/llm_batch/hybrid_m3/vlm_ocr_assist.py)와 [tools/run_vlm_ocr_d2_assist.py](../../tools/run_vlm_ocr_d2_assist.py)는 미발행 이미지 글의 D-2 검토 보조용이다.
- [W46 41글 D-2 타이머 워크벤치](../../out/m3_wave47_20261222/d2_w46_workbench/human_timed_review_workbench_w46_41.html)를 준비했다. `human_sla_status = PENDING_HUMAN_TIMING`, `production_enable_allowed=false`, **M4 Frozen 200 SEALED / NO-GO**를 유지한다.

## 2026-12-21 KST · Wave 46 전 트랙(1·2·3·4) 및 공식 3회차 Shadow 1,200 완료 (원장·운영 전면 11/11 GO · Work S/S+A 96.9% 동시 통과 · 승격/M4 NO-GO)

**Wave 46 전체 4개 트랙(① 판매처·판형 충돌 보류 + Crawl4AI `run_id/post_id/request_id` 추적 로깅, ② D-2 51글 2인 블라인드 검증·사람 타이머 워크벤치, ③ Gemma-4 125행 페어드 VLM 파일럿, ④ FN 252건 심층 분해·P1 2-Tier 정책안)과 확정 통합 핀 `32ef4b2e…` 기준 Stage 3(`mcp-bridge` 16샤드 교체 · 라이브 사전 게이트 PASS 4/4) 및 Stage 4 공식 3회차 미노출 Shadow 1,200 실행(`3/2,900/3`, `gpt-6.3-astra` 최종 개봉 감사 [WAVE46_S4_FINAL_AUDIT_AND_VERDICT_GPT63ASTRA_KO.md](../../out/m3_wave46_20261221/s4_official_shadow1200/final_audit/WAVE46_S4_FINAL_AUDIT_AND_VERDICT_GPT63ASTRA_KO.md), `cde7c67d…`)을 완료했다. 사상 최초로 검색 `11/11`·내부 Crawl4AI `11/11`(HTTP 500 `0건`, 앱 추적 `996/996`) 전면 통과와 **`Work S` `159/164 (96.95%, 하한 93.06%)` · `Work S+A` `156/161 (96.89%, 하한 92.94%)` 동시 통과**를 달성했으나, `Product D+S+A`(`137/151`, `90.73%`, 하한 `85.04%` — 외전 판형 6건·`#11` 이동 표현 누락 포함)·`1화 배지`(`52/55`, `94.55%`, 하한 `85.15%`, 판매처 무관 `55/55=100%`) 미달 및 사람 D-2 실측 시간 `PENDING_HUMAN_TIMING`으로 기준선 승격(`production_enable_allowed=false`)과 M4 Frozen 200 개봉은 계속 `NO-GO`(봉인 유지)다.**

- **확정 통합 핀·Stage 3·Stage 4 운영 전면 `11/11`**: `release_sha256 = 32ef4b2efc58207ec6a8117c5c0299b732b3b034b5b642894329e9af714bb304`(`276`파일, [Stage 1 §8 GO](../../out/m3_wave46_20261221/s1_review/WAVE46_S1_REVIEW_ASTRA63_KO.md), 보호 18파일·`metadata_gate.py`·`official_catalog.py` 무변경). `mcp-bridge-1..16` 단일 이미지(`dc02a33d…`, 비브리지 64/64 보존) 교체 후 [Stage 3 사전 게이트 GO](../../out/m3_wave46_20261221/s3_rollout_and_pregate/WAVE46_S3_FINAL_AUDIT_ASTRA63_KO.md)(`v1` 12행 `11/11`, Stress 200×3 `PASS 4/4` TP `91/92/91`·FP `1/3/3`·P 중앙 `96.84%`, 실운영 `fetch-85f96ef199bd` 500→우회 재시도 추적 실증). 이어 0-교집합 블라인드 `N=1,200`([표본 감사 GO](../../out/m3_wave46_20261221/s4_shadow1200_prep/WAVE46_S4_SAMPLE_AUDIT_ASTRA63_KO.md), `62684cc8…`, 적격 `60,224`)에 `browser-search-1..16` 콜드 스타트 후 공식 3회차 단 1회 실행(`run_id 39ede756…`, `35분 2.4초`, 대시보드 `18899` 래퍼 `90204`/서비스 `111536` `START 0→END 1,200`·`residual=[]`, `listener=[]`, 선점 DB `448aca70…` **`3/2,900/3`**)으로 **검색 `323/323`·내부 Crawl4AI `332/332`·앱 추적 `996/996`·HTTP 500/fallback/degraded/timeout/고아 각 `0`**을 달성했다.
- **이종 2인 블라인드 합의 골드(`50d4113e…`) 및 두 회차·누적 `N=2,400` 비교**: GPT-6.3-Astra vs Gemini Neon 원시 5분류 `1,085/1,200 (90.42%, κ=0.8396)`, 이진 `1,136/1,200 (94.67%, κ=0.8780)`, 공통 표제 `351/355 (98.87%)`, 119건 조정 → `specific_work 393`(소설 근사 `385`)·`no_specific_work 653`·`image_dependent 67`·`ambiguous 56`·`multi_work 31`.

| 계층 | W45 · 1,200 (`P / Wilson 하한`) | **W46 · 1,200 (`P / Wilson 하한`)** | 누적 `N=2,400` (`W45+W46`) | W46 전체 R (`393`) / P1 잠재 합산 |
|---|---:|---:|---:|---:|
| **`Work S`** | `147/155` · `94.84% / 90.15%` | **`159/164` · `96.95% / 93.06%` (통과)** | **`306/319` · `95.92% / 93.15%` (통과)** | `40.46%` (소설 `41.30%`) / **P1 `45.80%`** |
| **`Work S+A`** | `139/146` · `95.21% / 90.43%` (통과) | **`156/161` · `96.89% / 92.94%` (통과)** | **`295/307` · `96.09% / 93.29%` (통과)** | `39.69%` (소설 `40.52%`) |
| **`Product D+S+A` (엄격)** | `124/134` · `92.54% / 86.81%` | `137/151` · `90.73% / 85.04%` (미달) | `261/285` · `91.58% / 87.78%` | `34.86%` (소설 `35.58%`) / **P1 `39.95%`** |
| **`1화 배지 E+S+A` (엄격)** | `36/41` · `87.80% / 74.46%` | `52/55` · `94.55% / 85.15%` (판매처 무관 **`55/55=100%`**) | `88/96` · `91.67% / 84.41%` | `13.23%` (`lastVolumeUpdateDate` 유입 `0`) |

- **병행 트랙 핵심 결론**:
  - **트랙 2 (D-2 51글 2인 블라인드·워크벤치)**: [d2_timed_review_workbench.py](../../tools/d2_timed_review_workbench.py) (`pytest 7/7`) 및 오프라인 HTML 타이머 워크벤치 생성, Astra vs Neon 51글 일치 `90.20% (κ=0.8477)` · W46 4건 `100%` · 2인 만장일치 상품 `14/14`·작품 `36/36` **오승인 `0건`** · 혼합 URL 일괄오승인 `0건` ([D-2 채점 보고](../../out/m3_wave46_20261221/d2_timed_review/D2_DUAL_BLIND_SCORE_REPORT_KO.md)). `human_sla_status = PENDING_HUMAN_TIMING`.
  - **트랙 3 (Gemma-4 페어드 VLM 파일럿 · 125적격행 × 2암)**: DCInside 만료 로고 GIF(`9806f00d…`, `31/194`) 포렌식 발견 및 89행 이중 프런티어 이미지 골드(`0593c262…`, 양성 `33`) 동결. `text_plus_image`는 Cohort A 정확 표제 `0/33 → 18/33 (+18, DB 16/27)` 회수했으나 원시 정밀도 `39.1%`, 무관 짤 대조군 FP `28.0% → 40.0% (+12.0%p)`, 평균 지연 `5.24×`로 **본선 직도입 `NO-GO`, 선택적 카탈로그·U1 결속 OCR 추출기(Wave 47) `조건부 GO`**([VLM 보고](../../out/m3_wave46_20261221/vlm_paired_pilot/WAVE46_VLM_PAIRED_PILOT_REPORT_KO.md), 대시보드 `18899` PID `105096` 정리).
  - **트랙 4 (재현율 진단·정책안)**: 고정 Top-5 상한 `62.53% (262/419)` 입증, **P1(2-Tier 고정밀 자동 + 글별 D-2 합산 R 1차 Work ≥40% / Product ≥33% + 7.2인시/1,200)** 채택 안건 상정([재현율·정책 보고](../../out/m3_wave46_20261221/recall_track/WAVE46_RECALL_DIAG_AND_POLICY_ASTRA63_KO.md)).
- **차기 최우선 과제 (Wave 47)**: ① `#11`(`시리즈 넘어왔던데`) 명시적 이동 표현 보강(미입점·비교 분리) ② **외전(`side_story`) 판형 채점·상품 결속 정책 사전 확정**(W46 상품 오답 14건 중 6건이 외전 판형 충돌) ③ P1 2-Tier 정책 공식 채택 및 실제 사람 2인 D-2 타이머 실측(`PENDING_HUMAN_TIMING` 해소) ④ 선택적 VLM OCR(만료 GIF 차단 + 미발행 보류 행 한정 카탈로그·U1 결속) 및 `surface` D-2 라우팅/`probe` 재검색 분리 검증.

[S1 구현](../../out/m3_wave46_20261221/s1_impl/WAVE46_S1_IMPL_REPORT_KO.md) · [S1 심사 GO](../../out/m3_wave46_20261221/s1_review/WAVE46_S1_REVIEW_ASTRA63_KO.md) · [S3 감사 GO](../../out/m3_wave46_20261221/s3_rollout_and_pregate/WAVE46_S3_FINAL_AUDIT_ASTRA63_KO.md) · [S4 표본 감사 GO](../../out/m3_wave46_20261221/s4_shadow1200_prep/WAVE46_S4_SAMPLE_AUDIT_ASTRA63_KO.md) · [S4 공식 실행](../../out/m3_wave46_20261221/s4_official_shadow1200/WAVE46_S4_OFFICIAL_RUN_REPORT_KO.md) · [S4 최종 개봉 감사](../../out/m3_wave46_20261221/s4_official_shadow1200/final_audit/WAVE46_S4_FINAL_AUDIT_AND_VERDICT_GPT63ASTRA_KO.md) · [검증 결과](VERIFICATION_RESULTS.md) · [체크리스트](CHECKLIST.md)

## 2026-12-20~21 KST · Wave 45 Stage 3 공식 2회차 Shadow 1,200 완료 및 GPT-6.3-Astra 최종 서명 (원장·검색 무저하 GO · Work S/S+A 하한 90% 돌파 · 승격/M4 NO-GO)

**확정 통합 핀 `119ecf56…`으로 공식 2회차 미노출 Shadow 1,200 단 1회 실행(`2/1,700/2`), 이종 2인(GPT-6.3-Astra · Gemini Neon) 1,200행 블라인드 전수 판독, 합의 골드 동결(`106204b6…`), 그리고 정식 `gpt-6.3-astra`(`effort=high`) 최종 독립 개봉 감사([최종 감사서](../../out/m3_wave45_20261218/s3_official_shadow1200/final_audit/WAVE45_S3_FINAL_AUDIT_AND_VERDICT_GPT63ASTRA_KO.md), `eb1f1599…`)를 완료했다. 검색 `degraded 0/298`(W44 `19/140` 완전 해소)과 사상 첫 공식 미노출 `Work S` 하한 `90.15%` · `Work S+A` `95.21% [90.43%, 97.66%]`(무이미지 `Work S 97.67%`)를 달성했으나, `Product D+S+A` 하한 `86.81%`·`1화 배지` 하한 `74.46%`·자동 R `70%` 미달·D-2 실측 인시 미측정으로 기준선 승격(`production_enable_allowed=false`)과 M4 Frozen 200 개봉은 계속 `NO-GO`(봉인 유지)다.**

- **표본·공식 실행·운영 청결성**: `out/` `552,764`파일 재스캔(봉인 `874`건 미열람) 3중 0-교집합 적격 풀 `61,462`에서 시드 `2026124501` 추출(`shadow1200_wave45_unseen.jsonl` `8d941950…`, [표본 감사 GO](../../out/m3_wave45_20261218/s3_shadow1200_prep/WAVE45_S3_SAMPLE_AUDIT_ASTRA63_KO.md)). `browser-search-1..16` 콜드 스타트(`cache_size=0` `16/16`) 후 단일 `Gemma-4`(`--parallel 12`, `HTTP=2`, 대시보드 `18899` PID `29080` `1200/1200` 수신·`residual=[]`, `listener=[]`)로 `35분 14.5초` 완주(`BOUND / fresh / SINGLE_EXPOSURE_EXACT / EXACT`, `1,532`호출, `seal/link 1,200/1,200`, 공식 선점 DB `c0ff97cf…` `2/1,700/2`). 16/16 샤드 실트래픽에서 **검색 `298/298` HTTP 200·오류 `0`·`degraded 0`·고아 `0`·종료 후 유휴 `0`**(검색 `operating_11 = 11/11`; 내부 Crawl4AI HTTP 500 `1/308`건은 샤드·URL 유일 일치상 `#315` 추정, Work S 영향 `0`·상품 반사실 미확인으로 보수 기준 `10/11`).
- **이종 2인 블라인드 골드(`106204b6…`)**: Astra vs Neon 원시 일치 5분류 `1,088/1,200 (90.67%, κ=0.8414)`, 이진 `1,121/1,200 (93.42%, κ=0.8534)`, 공통 제목 `361/369 (97.83%)`. 불일치 `120`행 블라인드 조정(A `83`·B `35`·절충 `2`) → `specific_work 419`(`240`작품, 소설 `373`)·`no_specific_work 637`·`image_dependent 89`·`ambiguous 42`·`multi_work 13`.

| 계층 / 판독 기준 | 엄격 정밀도 (양측 95% Wilson) | 전체 자동 R (`419`) | 소설 한정 R (`373`, 분자 일치) | 비고 (군집 부트스트랩 95% CI) |
|---|---:|---:|---:|---|
| `Published` (`181`) / Work | `167/181` `92.27%` `[87.44%, 95.34%]` | `39.86%` | `43.70%` (`163/373`) | `94` 고유작, `[87.70%, 95.91%]` |
| **`Work S` (`155`) / Work** | **`147/155` `94.84%` `[90.15%, 97.36%]`** | `35.08%` | `38.34%` (`143/373`) | **사상 첫 하한 `90%` 돌파**, `86`작, `[90.62%, 98.15%]` (무이미지 `97.67%`) |
| **`Work S+A` (`146`) / Work** | **`139/146` `95.21%` `[90.43%, 97.66%]`** | `33.17%` | `36.19%` (`135/373`) | **`P ≥ 95%` & 하한 `≥ 90%` 동시 충족**, `[91.06%, 98.41%]` |
| **`Product D+S+A` (`134`) / 엄격** | `124/134` `92.54%` `[86.81%, 95.90%]` | `29.59%` | `33.24%` (`124/373`) | 라이브 U1 5건 TP 인정·`#770` 엄격 제외 (`#770`/판매처 무관 각 `125/134` `93.28%`) |
| `1화 배지 E+S+A` (`41`) / 엄격 | `36/41` `87.80%` `[74.46%, 94.68%]` | `8.59%` | `9.65%` (`36/373`) | 판매처 무관 `37/41` `90.24%`, 수정일 유입 `0` |

- **공동 차기 전략 (GPT-6.3-Astra + Neon)**: ① **1순위 — Wave 46 판매처·판형 충돌 4건(`#446` 탑툰·`#676·#1101·#1109` 시리즈 업로드/노피아 해지) 보류 제한 검증(`GO`)**: 6,300행(`5,900` 고유 글) 반사실에서 기존 정답 오보류 `0`건·이번 1,200행 `Product 124/130 (95.38%, 하한 90.30%)`(단, 사후 규칙·과거 발행 적중 `0`이므로 양성 대조 및 새 미노출 재검증 필수) ② **2순위 — D-2 글별 2인 시간 실측(`GO`)·운영 발행 `NO-GO`**: `product_default` `47글/31 URL`(골드 혼합 URL `3`건, 변경 후 `51글/35 URL`, `≤ 4.24분/글·인`) 실측 ③ **3순위 — 소규모 짝비교 VLM 검증만 조건부 `GO`**: 이미지 포함 `Work S` 오답 6건 전부 `image_dependent=false`(시각 실패 확정 `0`건)이므로 본선 직도입 `NO-GO`.

[표본 감사](../../out/m3_wave45_20261218/s3_shadow1200_prep/WAVE45_S3_SAMPLE_AUDIT_ASTRA63_KO.md) · [공식 실행 보고](../../out/m3_wave45_20261218/s3_official_shadow1200/WAVE45_S3_OFFICIAL_RUN_REPORT_KO.md) · [블라인드 합의](../../out/m3_wave45_20261218/s3_blind_consensus/BLIND_ADJUDICATION_REPORT_KO.md) · [GPT-6.3-Astra 최종 감사](../../out/m3_wave45_20261218/s3_official_shadow1200/final_audit/WAVE45_S3_FINAL_AUDIT_AND_VERDICT_GPT63ASTRA_KO.md) · [검증 결과](VERIFICATION_RESULTS.md) · [체크리스트](CHECKLIST.md)

## 2026-12-18 KST · Wave 45 Stage 0–2 완료 (`Stage 2 GO` · `Stage 3 N=1,200 조건부 GO` · 승격/M4 NO-GO)

**Wave 45 Stage 1(이용처 보류·단축 표기 위험 표식·`v1` 325행 수선·사이드카 단조 시계/기한/캐시 수선)과 Stage 2(16샤드 균일화 롤아웃 `BC-1~BC-4` 및 확정 핀 `119ecf56…` 순차 라이브 사전 게이트)가 독립 감사를 모두 통과해 `Stage 2 GO`를 획득했다. 다음 공식 미노출 평가(Wave 45 Stage 3)는 사용자 승인·전수 재스캔 0-교집합·사이드카 콜드 스타트 재점검을 조건으로 `N=1,200` 1회 실행을 공동 권고(`CONDITIONAL GO`)하며, 운영 승격(`production_enable_allowed=false`)과 M4 Frozen 200 개봉은 계속 `NO-GO`(봉인 유지)다.**

- **확정 통합 핀 및 Stage 1 삼중 `GO`**: `release_sha256 = 119ecf56cd6a0f63a059d5bdc3b21b793a716e31914ffc915ce8c7e9a52cd3a0` (`276`파일; `pipeline.py` `b2f9e78d…`, `output_tiers.py` `ce0c823e…`, `single_exposure_measurement.py` `405d2187…`, `browser_search/server.py` `34cbe289…`, 보호 19파일·DB 4종·공식 선점 DB `36d94440…` 무변경). [Stage 1 Part E 재심사](../../out/m3_wave45_20261218/s1_review/WAVE45_S1_UNIFIED_REVIEW_ASTRA63_KO.md)(`34b6c083…`)에서 격리 회귀 `1,608/1,608`(+하위 `100`, 실 TCP 4건 포함), 5,100행 킬 스위치 `24/24`(Stage 3 재생 `Work S 55/57`·`Product 45/47`·`1화 13/13`·`#60·#157` 보류·`#200·#410·W41-138` 표식·오보류 `0`), 35회 타임라인 재생(예산 초과·고아·간격 위반 각 `0`, 최대 `12.871초`)으로 Stage 1-A·1-B·2 전원 `GO`.
- **Stage 2 16샤드 균일화 롤아웃 (`BC-1~BC-4` 전원 통과)**: [docker-compose.warp-shards.generated.yml](../../docker-compose.warp-shards.generated.yml) 재렌더(`705d5325…`, `tools/warp_shards.py` `2e4d165d…` 무변경), 사이드카·브리지 각 단일 이미지 1종(`6c6f2c41…`, `361dedb1…`), `warp·searchxng·crawl4ai` `48/48` 보존(ID·`StartedAt` 불변), `16/16` 단일 프로필(`HEADLESS_SEARCH_ENABLED=1`, `BROWSER_SEARCH_PROVIDER_ORDER=naver`, `request_max_sec=14.0`, `google_direct_max_slot_wait_sec=2.0`, `solver=false`, 개별 override `0/16`).
- **Stage 2 순차 라이브 사전 게이트 (`Gemma-4` 단일, `--parallel 12`, `HTTP=2`, 대시보드 `18899` 4세션 정리)**:
  - **격리 `v1` 12행 스모크**: `BOUND / fresh / SINGLE_EXPOSURE_EXACT / EXACT`, `operating_11` **`11/11`**(자체 8 + 외부 3), `HTTP limit=2 / peak=2`, 공식 선점 DB(`36d94440…`, `1/500/1`) 무접촉.
  - **공개 Stress 200 × 3**: **PASS `4/4`** — TP `91/93/91`(최소 `91`·중앙 `91`), FP `1/3/2`(최대 `3`·중앙 `2`), 정밀도 중앙 **`97.85%`**, `HARD 12/12 × 3`, `2-Tier` 재분류 차이 `0/600`, `#90` `3/3` 보류, 문피아 `9/9`, D-2 CLI 4회 종료 `0`. (W44 대비 `#62·#160` 반복 누락은 검색 `0`건 동일 UEV 요청의 담화 응답 변동으로 확인, Naver 단독/W45 회귀 근거 없음.)
  - **BC-4 실운영 검색·사이드카 4회 합계(`166`검색 / `54`헤드리스)**: **`degraded=0` · `browser_transport_timeout=0` · 고아 `0` · 창 종료 뒤 30초 유휴 발신 `0` · Google 간격 위반 `0` · 예산 초과 `0` · `deadline_exceeded=0`** (`cached 19` + 실 `naver 35`, 최대 검색 소요 `8.09–9.83초`).
- **다음 게이트 (사용자 승인 대기)**: `out/` 전수 재스캔 0-교집합 표본 추출 + `browser-search-1..16` 콜드 스타트(`cache_size=0`) 재점검 후 공식 2회차 선점(**`N=1,200` 권고** vs `N=1,000`), 개봉 전 이종 2인 블라인드 골드 동결 및 D-2 실측 인시 측정.

[Stage 0 진단 A](../../out/m3_wave45_20261218/diag_recall_store/WAVE45_RECALL_AND_STORE_DIAG_ASTRA63_KO.md) · [Stage 0 진단 B](../../out/m3_wave45_20261218/diag_bridge/WAVE45_BRIDGE_DEGRADED_ROOTCAUSE_MYTHOS52_KO.md) · [Stage 1 Part E 심사](../../out/m3_wave45_20261218/s1_review/WAVE45_S1_UNIFIED_REVIEW_ASTRA63_KO.md) · [Stage 2 실행 보고](../../out/m3_wave45_20261218/s2_rollout_and_pregate/WAVE45_S2_ROLLOUT_AND_PREGATE_REPORT_KO.md) · [Stage 2 독립 감사 및 S3안](../../out/m3_wave45_20261218/s2_rollout_and_pregate/WAVE45_S2_FINAL_AUDIT_AND_S3_PLAN_ASTRA63_KO.md) · [검증 결과](VERIFICATION_RESULTS.md) · [체크리스트](CHECKLIST.md)

## 2026-12-17 KST · Wave 44 공식 최초 노출 Shadow 500 완료 (측정 GO · 승격/운영/M4 NO-GO)

**정식 최초 노출 측정은 `GO`(`BOUND / fresh / SINGLE_EXPOSURE_EXACT / EXACT`, `actual_kpi_eligible=true`)로 `MEASUREMENT_NOT_BOUND_FRESH`·`NOT_ESTIMABLE`를 처음 해소했다. 다만 기준선 승격, 운영 발행(`production_enable_allowed=false`), M4 Frozen 200 개봉은 모두 `NO-GO`이며 Frozen 200 봉인을 유지한다.**

- **확정 릴리스·선점 실행**: 고정 핀 `release_sha256 = 98985c6f0a7985c494ee8bb10a7b2b524f0f38add647309b1370f3d9072f2570` (`single_exposure_measurement.py` HTTP 동시성 상한 `2`·점유 하한·승인 16샤드 순서 고정·단일 스냅샷 수선 후 [Stage 2-D §F GO](../../out/m3_wave44_20261216/s2d_v1_http_cap/WAVE44_S2D_AND_S3SAMPLE_REVIEW_ASTRA63_KO.md), [Stage 2-E 사전 게이트 GO](../../out/m3_wave44_20261216/s2e_pregate_live/WAVE44_S2E_AND_S3V2_FINAL_GATE_ASTRA63_KO.md)). `out/` 과거 전수(`34,031`파일 + 프레임/캐시) 무교집합 적격 풀 `67,244`에서 시드 `2026124402`로 재추출한 미노출 `v2` 500글(`a16a93bc…`)을 공식 선점 DB(`out/single_exposure_claims.sqlite`)에 단 1회 실행(`run_id 253d9df4…`, `plan_pin 2ddb561e…`).
- **운영·원장 KPI**: `615`호출(T1 `549` + UEV `66`) + 단독 UEV `probe` 1회 HTTP `200`, `1,847,029`토큰(글당 `3,694`), WAL `872.7초`(`2,062.5글/시`), 병렬 `12/12`, HTTP `limit=2 / peak=2`, `seal/link 500/500`, 대시보드 `18899`(PID `94236`) `500/500` 수신·정리 완료. `operating_11`은 요청 단위 기준 **`11/11` GO**(검색 `140/140`·수집 `137/137` HTTP `200`, 오류·재시도 `0`), 단 검색 `19/140`건(`10`행, 전부 미발행)에 브리지 `degraded`(`browser_transport_timeout`) 표시가 남아 무저하 엄격 기준은 `10/11`(저하 행 중 골드 양성 `4/138` = 최대 `+2.90%p` 재현율 영향).
- **이종 프론티어 2인 블라인드 감사 및 개봉 성적**: 모델 결과·큐·상대 판정 전면 차단 상태로 GPT-6.3-Astra와 Gemini 4 Carbon이 500행 전수 판독(5분류 일치 `456/500 = 91.20%`, $\kappa=0.8471$; 이진 `476/500 = 95.20%`, $\kappa=0.8796$; 공통 작품명 `123/125 = 98.40%`), 개봉 전 불일치 `46`행을 합의(A `23`·B `18`·절충 `5`)해 동결 골드(`14de3080…`, 단일 작품 **`138`**·비특정 `287`·다중 `12`·모호 `26`·이미지 의존 `37`)를 확정했다.

| 계층 / 판독 기준 | 엄격 정밀도 (양측 95% Wilson) | 전체 자동 R (`138` 기준) | 소설 자동 R (`133` 기준) | 비고 |
|---|---:|---:|---:|---|
| Published (`64`) / Work | **`59/64` `92.19%`** `[82.98%, 96.62%]` | `42.75%` | `44.36%` | Work FP `2`(#200·#410), 모호 `3`, 비특정/다중/이미지 `0` |
| **`Work S` (`57`) / Work** | **`55/57` `96.49%`** `[88.08%, 99.03%]` | `39.86%` | `41.35%` | **Work FP `0`**, 모호 `2`(#348·#359), W34–41 대비 `+3.84%p` |
| **`Product D+S+A` (`49`) / Product** | **`45/49` `91.84%`** `[80.81%, 96.78%]` | `32.61%` | `33.83%` | 판매처 무관 시 `47/49` (`95.92%` `[86.29%, 98.87%]`) |
| **`1화 배지 E+S+A` (`15`) / 1화** | **`13/15` `86.67%`** `[62.12%, 96.26%]` | `9.42%` | `9.77%` | 소유 1화·날짜 기준 `15/15` (`100.00%`), 수정일 유입 `0` |

- **NO-GO 사유와 다음 우선순위**: ① `Work S`·`Product D+S+A`·`1화 배지` 모두 95% Wilson 하한이 `90%` 미만(`88.08%`, `80.81%`, `62.12%`)이며 `#60·#157` 시리즈 이용 단서와 문피아 링크 불일치 발생 ② 단일 자동 재현율이 `39.86%`(`Work S`) / `32.61%`(`Product`)로 `70%` 목표에 대폭 미달(미발행 골드 `77`건 = 최종 Top-5 미회수 `40`건 + 회수 후 표면/U1/UEV/댓글 가드 누락 `37`건) ③ D-2 큐 규모(`기본 15글/13 URL ≤ 50`, `작품 S 7글/7 URL ≤ 15`)는 목표 이내이나 큐 내 원시 이중 일치율(`12/15 = 80.0%`, `4/7 = 57.1%`) 90% 미달·실측 인시 미측정. 현 2-Tier는 내부 관찰용으로 유지하고 후보 회수·회수 후 가드 분리 검증·이용처 기준 사전 고정·검색 저하 원인 추적 및 별도 VLM 이미지 검증을 후속 축으로 둔다.

[공식 실행 보고](../../out/m3_wave44_20261216/s3_official_shadow500/WAVE44_S3_OFFICIAL_RUN_REPORT_KO.md) · [블라인드 합의](../../out/m3_wave44_20261216/s3_blind_consensus/BLIND_ADJUDICATION_REPORT_KO.md) · [최종 개봉 감사](../../out/m3_wave44_20261216/s3_official_shadow500/final_audit/WAVE44_S3_FINAL_AUDIT_AND_VERDICT_ASTRA63_KO.md) · [검증 결과](VERIFICATION_RESULTS.md) · [체크리스트](CHECKLIST.md)

## 2026-12-16 KST · Wave 43 종료와 Wave 44 승인 범위

**정식 승격과 M4 개봉은 보류(NO-GO)다. 실제 운영 KPI는 `NOT_ESTIMABLE`이며 Frozen 200과 미노출 Shadow는 봉인한다.** 기노출 W34–41의 4,000글과 모의 검증 결과로 독립 평가를 대체할 수 없다.

- **확보한 GO는 두 건이다.** [42B §5](../../out/m3_wave42_store_recall_20261213/WAVE42B_STORE_RECALL_REVIEW_ASTRA63_KO.md#L133)는 Track 2 스토어·판형 결속 수선 후 무승인 교체 발행 0/21로 Wave 42C 진입을 승인했다. W36 #11은 보류로 바뀌어 원 리플레이가 종료 코드 1을 반환했다. [42C-1 §9](../../out/m3_wave42c_ledger_20261214/WAVE42C1_REVIEW_ASTRA63_KO.md#L274)는 단일 최초 노출 원장 v1(`single_exposure_measurement.py` SHA-256 앞 16자 `e50d51df26eaa52b`)의 191/191 통과와 v4 비간섭을 확인했다.
- **[Wave 43 경로 B](../../out/m3_wave43_20261216/WAVE43_FINAL_JOINT_DECISION_ASTRA63_KO.md)는 종료했다.** T1 시간 분리·독립 작품층 Top-5 개선 각 0%p, T2 신규 복구 0개, T3 양방향 승인 시 보호 11/20으로 모두 NO-GO다. Gemma-4 실험 누계는 실패 포함, 재사용 제외 7,046콜이다.
- **[Wave 44 승인 계획](../../out/m3_wave44_20261216/WAVE44_ACD_BLUEPRINT_ASTRA63_KO.md)** 은 A 작품 귀속·상품 검증별 자동/검토 2-Tier와 시리즈 수정일 분리, C-1 선택 T2 관찰, D-2 Gemma-4 단독 유지와 사람의 증거 묶음 검토다. 기존 승인·거절을 유지하고 신규 후보는 발행하지 않는다. 구현 심사, 실조회, 인시 측정과 독립 평가는 [체크리스트](CHECKLIST.md)에 남겨 뒀다.
- **실행 차단 사유**는 Stage 1-B 점검 당시 Docker Desktop 미기동과 로컬 브리지 `3333–3348` 수신 대기 0/16이다. 기동 뒤 16개 모두의 상태와 적재 버전을 확인해야 한다. [검증 근거와 분모](VERIFICATION_RESULTS.md)

## 2026-12-13 Wave 41C 독립 감사 결과

**기준선 승격과 M4 개봉은 NO-GO다.** [Wave 41A 독립 재심사 §7](../../out/m3_wave41_20261212/WAVE41A_PRELIVE_REVIEW_ASTRA63_KO.md)에서 v14 실행이 승인돼 아래 §6 시점의 Wave 41B 보류는 해소됐다. Stress 200 세 차례의 진입 조건 4/4와 Shadow 500 운영 11/11은 통과했다. 문피아 Stress #3·135·187의 같은 연재 첫 회차 날짜도 9/9 회복했다.

- 발행 74건을 전수 판독해 TP 61, FP 7, 경계 5, 근거 부족 1건으로 판단했다. 엄격 정밀도 82.43%, 경계 포함 89.19%, 주대상 제목 정확도 87.84%다. 스토어 이탈 #252, 경쟁 작품 오인 #275, 배경 언급과 파생작 연결을 수선해야 한다.
- 비발행 426건 중 명시 차단 30건과 무작위 30건의 중복은 없었다. 누락 12건을 반영한 엄격 재현율 상한은 83.56%다. 무작위 4/30만 확장한 재현율 추정치는 51.78%로 불확실성이 크다.
- 네 실행 원장은 모두 `NO-GO`이고 실제 KPI는 `MEASUREMENT_NOT_BOUND_FRESH`로 `NOT_ESTIMABLE`이다. Wave 40C #214의 실제 날짜, 삽화 재회부·승인 누락 시 보류, 승인 주소 추적과 이미지 검증 준비가 남았다. 수선 후 새 독립 표본의 엄격 정밀도 90% 이상과 실행 전 측정 결합을 다시 검증한다.

[독립 감사](../../out/m3_wave41_20261212/WAVE41C_INDEPENDENT_AUDIT_KO.md) · [행별 근거와 추출 순서](../../out/m3_wave41_20261212/WAVE41C_ROWS_KO.md) · [실행 기록](../../out/m3_wave41_20261212/WAVE41B_LIVE_REPORT_KO.md)

## 2026-12-13 Wave 41A 순번 판독 일반화 v14

[구현 보고서 §10](../../out/m3_wave41_20261212/WAVE41A_IMPL_REPORT_KO.md#10-wave-41a-영문-회차와-한국어-붙여-쓰기-검증-v14) · [독립 재심사 §6](../../out/m3_wave41_20261212/WAVE41A_PRELIVE_REVIEW_ASTRA63_KO.md) · [브리지별 HTTP·PID 기록](../../out/m3_wave41_20261212/BRIDGE_RESTART_wave41a_v14.json)

`metadata_gate.py`에서 영문 회차명과 약어, 인라인 공백·구분자, 한국어 회차 단위 뒤에 붙인 조사·동작·배지를 공통으로 판독한다. `Episode 2`·`제2편바로보기`·`2회차바로보기` 등 6종은 모의 전송 두 종류와 세 모드에서 36/36 보류됐고 대응 1편은 36/36 원주소로 발행됐다. v4–v13 날짜 영수증은 새 근거가 필요하다.

25파일 6,406건과 하위 46건이 통과했다. v13과 1,845행 판정이 일치했고 브리지 16개에서 v14 재기동과 격리 복구를 확인했다. **Wave 41B는 v14 독립 검토 전까지 보류한다.** 40C #214와 Stress 매회 #3·#135·#187의 실제 날짜 재확인과 신규 정밀도 측정은 남아 있다. 승격·M4 개봉은 NO-GO다.

## 2026-12-13 Wave 41A 순번 판독 수선 v13

[구현 보고서 §9](../../out/m3_wave41_20261212/WAVE41A_IMPL_REPORT_KO.md#9-wave-41a-순번-판독-수선과-v13-검증) · [독립 재심사 §5](../../out/m3_wave41_20261212/WAVE41A_PRELIVE_REVIEW_ASTRA63_KO.md) · [브리지별 HTTP·PID 기록](../../out/m3_wave41_20261212/BRIDGE_RESTART_wave41a_v13.json)

회차 단위에 조사가 붙거나 인라인 태그가 `EP`와 구분자를 나눠도 표시명과 접근성 문구의 순번을 대조한다. 명시적 2편을 1화로 오인했던 5개 입력은 두 전송과 세 모드에서 모두 보류됐다. v4–v12 날짜 영수증은 만료된다. 운영 코드 변경은 `metadata_gate.py`에 한정했다.

25파일 6,156건과 하위 46건 통과, v12 대비 1,845행 판정 변화 0건, 브리지 16/16 v13 재기동을 확인했다. **Wave 41B는 v13 독립 검토 전까지 보류한다.** 40C #214와 Stress 3회 각 #3·#135·#187은 모의 재파싱에서만 UEV까지 도달했다. 실제 문피아 날짜와 새 정밀도는 미측정이며 승격·M4 개봉은 NO-GO다.

## 2026-12-12 Wave 41A 적대적 심사 후 파서 v12

[수선·검증 결과 §8](../../out/m3_wave41_20261212/WAVE41A_IMPL_REPORT_KO.md#8-wave-41a-심사-후-v12-수선과-검산) · [독립 심사 원문](../../out/m3_wave41_20261212/WAVE41A_PRELIVE_REVIEW_ASTRA63_KO.md)

공식 상세의 표시명·접근성·구조 순번을 대조하고, 중복 HTML 속성·비활성 목록·카카오 head 충돌에서 날짜나 제목의 재사용을 차단한다. v4–v11 날짜 영수증은 만료된다. 삽화 담당자 구제는 활성 두 모드에서 원상품 URL에 대한 명시적 UEV 승인이 필요하다. 구매·입점의 현실성은 해당 절에서 판단한다.

오프라인 25파일 5,930건과 하위 46건, 1,845행 비교, 16개 브리지 v12 재기동을 확인했다. **Wave 41B는 독립 재심 전까지 보류한다.** 40C #214와 Stress 3회 각 #3·#135·#187은 저장 날짜 만료로 보류되고 모의 재파싱에서만 복구된다. 새 라이브 정밀도와 실제 문피아 재검증은 미측정이며 승격·M4 개봉은 NO-GO다.

## 2026-12-12 Wave 41A 파서 v11과 발행 전 검증

[구현·검증 보고서](../../out/m3_wave41_20261212/WAVE41A_IMPL_REPORT_KO.md) · [오프라인 비교](../../out/m3_wave41_20261212/wave41a_replay.json)

**승격·M4 개봉은 NO-GO를 유지한다.** 새 LLM 호출 없이 카카오 상세 제목과 회차 날짜를 분리하고, 판매처·저자·작품 단서가 충돌할 때 보류하도록 했다. v4–v10 날짜는 새 근거를 요구한다. 40C의 FP 5건 중 4건과 경계·근거 부족 각 1건이 보류됐고, 누락 3건이 동일 상품으로 UEV 대기에 도달했다. 37개 제외군을 적용할 새 Shadow 500의 엄격 정밀도 90% 목표는 미측정이다.

저장 영수증만으로는 문피아 TP 10행이 추가 보류됐다. 동일 날짜 모의 페이지 대조는 10행 모두 복구됐으며 실제 재조회 검증이 남는다. Wave 41B에서는 새 원본 실행의 WAL과 v4 사전 측정 명세가 필요하다. 현재 저부하 실행 계획의 기본 엔진이 `agentic`이라 Hybrid M3 설정과 검증기를 먼저 맞춰야 한다.

## 2026-12-12 Wave 40C 기준선 승격·M4 개봉 NO-GO

**Wave 40R v10 라이브 검증은 완료됐다. 기준선 승격과 M4 Frozen 200 단회 개봉은 모두 NO-GO다.** 아래 수선 당시의 라이브 보류는 [v10 재심사 §6](../../out/m3_wave40_20261212/WAVE40R_V8_REVIEW_ASTRA63_KO.md) 이후 해소됐다. Stress 3회 진입 조건 4/4와 미노출 Shadow 500 운영 11/11을 통과했다. 발행 71건, 보류 396건, 거절 33건이다.

| 오프라인 독립 판독 | 분자 / 분모 | 비율과 95% Wilson 구간 |
| --- | ---: | ---: |
| 엄격 상품 정밀도 | 53/71 | 74.65% (63.45–83.32%) |
| 경계 포함 상품 정밀도 | 65/71 | 91.55% (82.76–96.07%) |
| 주대상 제목 정확도 | 63/71 | 88.73% (79.31–94.18%) |

발행 전수에서 TP 53, FP 5, 경계 12, 근거 부족 1건이다. 엄격 90%에 11건이 모자란다. 작가·비교·비유를 한 작품에 붙인 4건과 요청 판매처가 다른 1건을 확인했다. 같은 상품 1화가 게시일보다 앞선 발행은 22건이고 목록 날짜만 앞선 경우 38건, 날짜 미확인 11건이다.

명시 차단 38건과 무작위 30건 중 2건이 겹친 66건에서 누락 13건을 확인했다. 선행 역할·상품 확인 실패까지 살핀 고유 비발행 115건의 누락 18건으로 재현율 상한은 74.65%다. 무작위 표본만으로 추정한 누락은 3/30, 재현율은 55.27%다. 네 실행의 원장 판정은 모두 `NO-GO`, 실제 KPI는 `NOT_ESTIMABLE`이다.

다음 미노출 표본에서 엄격 정밀도와 신규 표식의 실제 발동을 검증하고, 새 실행 전에 측정을 연결해 `MEASUREMENT_NOT_BOUND_FRESH` 해소를 별도로 확인한다. 이후 단회 개봉 승인을 받기 전까지 M4 봉인을 유지한다. [40R 라이브 결과](../../out/m3_wave40_20261212/WAVE40R_LIVE_REPORT_KO.md) · [40C 독립 감사](../../out/m3_wave40_20261212/WAVE40_SHADOW500_AUDIT_KO.md) · [행별 근거와 추출 순서](../../out/m3_wave40_20261212/shadow500_wave40_audit_rows.json)

## 2026-12-12 Wave 40R 파서 v10 수선, 라이브 보류

문피아·카카오의 마침표와 구분 공백이 있는 날짜를 인식하고 해석할 수 없는 공개일 라벨이 있으면 해당 행을 배제한다. 시리즈 첫 회차의 명시 공개일이 더 늦으면 출처와 함께 반영한다. 두 모의 전송과 세 모드의 전후 비교 168건에서 잘못 발행되던 120건이 보류로 바뀌었다. v9 대비 리플레이 판정 차이는 0건이다. 외부 웹과 모델은 호출하지 않았고 독립 재심사와 라이브 승인이 남았다. [Wave 40R v10 수선 및 검증](../../out/m3_wave40_20261212/WAVE40R_LIVEDATE_ROOTCAUSE_AND_FIX_KO.md#파서-v10-날짜-충돌-수선)

## 2026-12-12 Wave 40R 파서 v9 수선, 라이브 보류

v8 독립 심사에서 상충하는 1화 날짜나 회차명으로 보류를 해제하는 결함이 확인됐다. v9는 두 모의 전송에서 19종 모두 보류했고, v8 대비 오프라인 리플레이 1,341행의 판정은 같았다. 브리지 16개를 갱신했다. 신규 외부 웹·모델 호출은 없으며 v8의 실페이지 수치를 v9에 적용하지 않는다. 독립 재심사와 라이브 진입은 미승인이다. [Wave 40R 수선 및 검증](../../out/m3_wave40_20261212/WAVE40R_LIVEDATE_ROOTCAUSE_AND_FIX_KO.md#파서-v9-독립-심사-반례-수선)

## 2026-12-12 Wave 40R 1화 날짜 복구, Wave 40B 진입 중단 유지

Wave 40B의 Stress r1·r2가 모두 TP 90이어서 중앙값 91 조건을 충족할 수 없었다. Wave 40R은 공식 날짜 파서만 v8로 올리고 브리지 16개를 갱신했다. 기존 응답에서 0/9였던 공개 URL을 다시 조회해 문피아 3/3, 시리즈 1/3, 카카오 2/3에서 1화 공개일을 확인했다. 지정 문피아 세 행의 날짜 보류는 두 회차 입력 모두 해소됐다. 시리즈 부제 보완은 저장 응답을 변형해 검증했고 카카오 괄호형 1건은 미확인이다. 새 모델 호출과 Stress 재실행이 없어 TP 증가량은 미측정이다. Wave 40 Shadow 500과 Frozen 200은 봉인을 유지한다. [Wave 40R 진단과 검증](../../out/m3_wave40_20261212/WAVE40R_LIVEDATE_ROOTCAUSE_AND_FIX_KO.md)

## 2026-12-12 Wave 39C 기준선 승격·M4 개봉 NO-GO

**차기 기준선 승격 NO-GO, M4 Frozen 200 단회 개봉 NO-GO.** 35-way 미노출 Shadow 500에서 발행한 73건을 전수 판독했다. 상품 TP 59·경계 8·FP 6건으로 Strict 90.0%에 필요한 66건까지 7건 부족하다. 카카오·시리즈에서 날짜만 미확인인 경계 6건을 모두 인정해도 65/73(89.04%)이다.

| 지표 | 분자 / 분모 | 비율 · 95% 구간 |
|---|---:|---:|
| 상품 Strict | 59/73 | 80.82% · 70.34–88.22% |
| 상품 Non-FP | 67/73 | 91.78% · 83.21–96.18% |
| 원글 주대상 제목 | 67/73 | 91.78% · 83.21–96.18% |
| 추정 상품 재현율 | 59/(59 + 427 × 1/30) | 80.56% · 45.32–95.90% |

오발행은 일반론·복수 작품을 한 작품에 붙인 4건, 원글의 명시 저자와 다른 상품 1건, 당시 미입점 스토어 발행 1건이다. 명시 차단 29건과 선행 역할 60건에서는 정차단 69·과차단 14·경계 6건이었다. 댓글의 직접 URL·제목 답변과 저자·본문 인용이 있는데도 정답을 놓친 사례가 있다. 무작위 30건은 양성 1·경계 0·음성 29건이다. 참고층까지 판독한 고유 비발행 120건에서 이미 누락 17건을 확인해, 현재 판정에서 실제 코호트 재현율의 상한은 77.63%다.

39A는 선택지 2로 번호순 날짜를 제외하고 파서 v3·0일 시간 인과·L1 직접 밈 UEV·스토어와 담화 가드를 수선했다. 39A-Review는 최종 재검에서 39B GO를 냈다. 39B는 MCP 브리지 16개를 재시작해 `server.py 2d85b7b2…39a7fc3`을 확인했다. Stress는 매회 HARD 12/12, 중앙값 TP 92(91–94)·FP 2(1–2)·정밀도 97.92%(97.85–98.92%), 3회 완전 일치 191/200(95.5%)였다. Shadow 운영 11/11, 발행 73·보류 398·거절 29다.

| 실행 | 러너 / 대시보드 / expert_main PID | 18899 포워딩 stderr 행 | dispatch = terminal | seal = link = WAL | 잔여 PID / 리스너 |
|---|---|---:|---:|---:|---|
| [Stress r1](../../out/m3_wave39_20261211/PROCESS_m39_wave39_stress200_r1_004104.json) | 61064 / 42356 / 15984 | [9](../../out/m3_wave39_20261211/m39_wave39_stress200_r1_004104_stderr.log) | [333](../../out/m3_wave39_20261211/m39_wave39_stress200_r1_004104_LEDGER_READBACK.json) | 200 | [`[] / []`](../../out/m3_wave39_20261211/VERIFY_CLEANUP_m39_wave39_stress200_r1_004104.json) |
| [Stress r2](../../out/m3_wave39_20261211/PROCESS_m39_wave39_stress200_r2_004801.json) | 51984 / 54852 / 74144 | [9](../../out/m3_wave39_20261211/m39_wave39_stress200_r2_004801_stderr.log) | [335](../../out/m3_wave39_20261211/m39_wave39_stress200_r2_004801_LEDGER_READBACK.json) | 200 | [`[] / []`](../../out/m3_wave39_20261211/VERIFY_CLEANUP_m39_wave39_stress200_r2_004801.json) |
| [Stress r3](../../out/m3_wave39_20261211/PROCESS_m39_wave39_stress200_r3_005448.json) | 84860 / 7084 / 63048 | [9](../../out/m3_wave39_20261211/m39_wave39_stress200_r3_005448_stderr.log) | [342](../../out/m3_wave39_20261211/m39_wave39_stress200_r3_005448_LEDGER_READBACK.json) | 200 | [`[] / []`](../../out/m3_wave39_20261211/VERIFY_CLEANUP_m39_wave39_stress200_r3_005448.json) |
| [Shadow 500](../../out/m3_wave39_20261211/PROCESS_m3_wave39_shadow500_010144.json) | 32948 / 91848 / 10844 | [10](../../out/m3_wave39_20261211/m3_wave39_shadow500_010144_stderr.log) | [634](../../out/m3_wave39_20261211/m3_wave39_shadow500_010144_LEDGER_READBACK.json) | 500 | [`[] / []`](../../out/m3_wave39_20261211/VERIFY_CLEANUP_m3_wave39_shadow500_010144.json) |

39C에서 파일 6,009개·프롬프트 4종·DB 4종, 교집합 카운터 186개 모두 0과 500행 순서를 검산했다. 네 실행의 종료 코드와 열린 호출은 모두 0이다. 문피아 날짜 적중률은 92.9–100%였고 지정 Stress 3상품은 매회 `작품등록일`만 반환해 1화 날짜 0/9였다. 카카오·시리즈는 0.0%, Shadow 최종 날짜 조회는 0/16이었다. 후속 미노출 품질 통과와 `MEASUREMENT_NOT_BOUND_FRESH` 사전 해소를 각각 확인한 뒤 M4를 재검토한다. 39C의 신규 LLM·외부 HTTP 호출은 0회이며 Frozen 200은 봉인 상태다.

[39A 구현](../../out/m3_wave39_20261211/WAVE39A_IMPL_REPORT_KO.md) · [39A 최종 재검](../../out/m3_wave39_20261211/WAVE39A_PRELIVE_REVIEW_ASTRA_KO.md) · [39B 실행](../../out/m3_wave39_20261211/WAVE39B_LIVE_REPORT_KO.md) · [39C 독립 감사](../../out/m3_wave39_20261211/WAVE39_SHADOW500_AUDIT_KO.md) · [행별 판독·검산 원장](../../out/m3_wave39_20261211/shadow500_wave39_audit_rows.json)

## 2026-12-11 Wave 38C 기준선 승격·M4 개봉 NO-GO

**차기 기준선 승격 NO-GO, M4 Frozen 200 단회 개봉 NO-GO.** 미노출 34-way Shadow 500에서 발행한 72건 중 상품 TP는 56건, 경계 8건, 오발행 8건이었다. Strict 90.0%에 필요한 65건까지 9건 부족하다. 경계를 모두 인정해도 64/72다.

| Shadow 지표 | 분자 / 분모 | 비율 · 95% 구간 |
|---|---|---|
| 상품 Strict | 56/72 | 77.78% · 66.91–85.83% |
| 상품 Non-FP | 64/72 | 88.89% · 79.58–94.26% |
| 원글 주대상 제목 | 66/72 | 91.67% · 82.99–96.12% |
| 추정 상품 재현율 | 56/(56 + 428 × 3/30) | 56.68% · 33.80–79.09% |

38A에서 원글 URL·저자·짧은 상품·0화 대안 처리를 수선했다. 38A-Review 최종 재검은 891행 중 기존 TP 735/735 보존으로 38B 진입 GO였다. 38B는 MCP 브리지 16개를 재시작해 동일 서버 해시 `a51aee5e…11c4c6`을 읽은 뒤 Stress를 세 번 실행했다. 매회 HARD 12/12, 중앙값 TP 93(92–93)·FP 2(1–4)·정밀도 97.895%(95.833–98.936%), 3회 완전 일치 194/200(97.00%)이었다. Shadow 운영은 11/11, 발행 72·보류 400·거절 28이었다.

| 실행 | 러너 / 대시보드 / expert_main PID | 18899 포워딩 stderr 행 | dispatch = terminal | seal = link = WAL | 잔여 PID / 리스너 |
|---|---|---:|---:|---:|---|
| [Stress r1](../../out/m3_wave38_20261211/PROCESS_m38_wave38_stress200_r1_200633.json) | 72684 / 39300 / 47480 | [9](../../out/m3_wave38_20261211/m38_wave38_stress200_r1_200633_stderr.log) | [339](../../out/m3_wave38_20261211/m38_wave38_stress200_r1_200633_LEDGER_READBACK.json) | 200 | [`[] / []`](../../out/m3_wave38_20261211/VERIFY_CLEANUP_m38_wave38_stress200_r1_200633.json) |
| [Stress r2](../../out/m3_wave38_20261211/PROCESS_m38_wave38_stress200_r2_201327.json) | 68640 / 18092 / 38264 | [9](../../out/m3_wave38_20261211/m38_wave38_stress200_r2_201327_stderr.log) | [338](../../out/m3_wave38_20261211/m38_wave38_stress200_r2_201327_LEDGER_READBACK.json) | 200 | [`[] / []`](../../out/m3_wave38_20261211/VERIFY_CLEANUP_m38_wave38_stress200_r2_201327.json) |
| [Stress r3](../../out/m3_wave38_20261211/PROCESS_m38_wave38_stress200_r3_202001.json) | 93092 / 80248 / 32516 | [9](../../out/m3_wave38_20261211/m38_wave38_stress200_r3_202001_stderr.log) | [341](../../out/m3_wave38_20261211/m38_wave38_stress200_r3_202001_LEDGER_READBACK.json) | 200 | [`[] / []`](../../out/m3_wave38_20261211/VERIFY_CLEANUP_m38_wave38_stress200_r3_202001.json) |
| [Shadow 500](../../out/m3_wave38_20261211/PROCESS_m3_wave38_shadow500_202704.json) | 57232 / 74848 / 41096 | [10](../../out/m3_wave38_20261211/m3_wave38_shadow500_202704_stderr.log) | [618](../../out/m3_wave38_20261211/m3_wave38_shadow500_202704_LEDGER_READBACK.json) | 500 | [`[] / []`](../../out/m3_wave38_20261211/VERIFY_CLEANUP_m3_wave38_shadow500_202704.json) |

각 stderr의 표시 행에서 127.0.0.1:18899로의 포워딩을 확인했다. 네 readback 모두 open 0과 `MEASUREMENT_NOT_BOUND_FRESH`를 기록했다. 오발행은 작품을 예시·병렬작·밈으로 언급한 3건, 다른 작품 1건, 이용 스토어 1건, 게시 뒤 등록 상품 3건이다. 명시 차단과 선행 역할 71건 중 정차단 47·과차단 10·경계 14건이었다. 카카오·시리즈 등록일 NULL만으로 경계인 5건을 포함해도 Strict 61/72(84.72%)다. M4 재검토에는 새 미노출 품질 통과와 fresh run spec·pair ID·arm·실행 모드의 사전 결속이 필요하다. 38C의 신규 LLM·외부 HTTP는 0회이며 Frozen 200은 미개봉이다.

[38A 구현](../../out/m3_wave38_20261211/WAVE38A_IMPL_REPORT_KO.md) · [38A 최종 재검](../../out/m3_wave38_20261211/WAVE38A_PRELIVE_REVIEW_ASTRA_KO.md) · [38B 실행](../../out/m3_wave38_20261211/WAVE38B_LIVE_REPORT_KO.md) · [38C 감사](../../out/m3_wave38_20261211/WAVE38_SHADOW500_AUDIT_KO.md) · [행별 원장](../../out/m3_wave38_20261211/shadow500_wave38_audit_rows.json)

## 2026-12-11 Wave 37C 기준선 승격·M4 개봉 NO-GO

**기준선 승격 NO-GO, M4 Frozen 200 단회 개봉 NO-GO.** Strict 90.0%에 필요한 67/74까지 8건 부족하다. M4는 미노출 품질 통과와 fresh run spec·pair ID·arm·실행 모드 사전 결속 및 별도 단회 승인이 필요하다. 네 readback은 모두 `MEASUREMENT_NOT_BOUND_FRESH`이며 이번 감사에서 Frozen 200은 미개봉, 신규 LLM·외부 HTTP는 0회다.

37A 최초 리뷰에서 시간 가드와 경쟁작 처리의 반례가 나왔다. 수선 후 Astra가 `pipeline.py a7047494…cba07`를 재검해 37B 진입 GO를 냈다. 기존 TP 676/676은 결정 경계에서 보존됐고 정차단 16/16은 유지됐다. 37B는 L1 v9·L2 v3·U6 SQL·UEV v2.1·`hybrid_routed`로 Stress를 세 번 실행했다. 세 회차 모두 HARD 12/12였다. 중앙값(범위)은 TP 92(92–94), FP 2(1–3), 정밀도 97.87%(96.91–98.92%), F1 75.72%(75.41–76.11%)다. 상태·제목·URL 3회 일치는 193/200(96.50%)이다.

33-way Shadow는 발행 74·보류 396·거절 30이었다. TP 59·BL 10·FP 5로 상품 Strict 59/74(79.73%), Non-FP 69/74(93.24%), 제목 정답 67/74(90.54%)다. 비발행 426건 중 무작위 30건은 양성 3·경계 1·음성 26이었고 추정 상품 재현율은 58.07%(95% Wilson 환산 35.09–80.01%)다. 오발행은 동명 1화 상품(#57), 명시 카카오 링크를 시리즈로 발행(#157), 게시 17일 뒤 등록 상품(#215), 히로인 이름의 제목 오인(#391), 일반어 농담의 상품화(#414)다. 명시 차단 33건은 정차단 11·과차단 14·경계 8, 선행 역할까지 합한 82건은 54·17·11이었다. 과차단에는 동명 대안 상품, 작중 갤러리, 약칭 질문에 대한 정답 댓글, 한 작품 내부의 에피소드 비교가 있었다.

네 실행은 포트 18899로 포워딩했다. 러너/대시보드/expert_main PID는 r1 82560/62216/29448, r2 72784/14780/63420, r3 20076/20656/73228, Shadow 57368/83384/99516이다. stderr 9·9·9·10행과 독립 종료 기록에서 잔여 PID·리스너가 각각 0개임을 대조했다. [37A 수선 재검](../../out/m3_wave37_20261211/WAVE37A_PRELIVE_REVIEW_ASTRA_KO.md) · [37B 라이브](../../out/m3_wave37_20261211/WAVE37B_LIVE_REPORT_KO.md) · [37C 독립 감사](../../out/m3_wave37_20261211/WAVE37_SHADOW500_AUDIT_KO.md) · [판독 원장](../../out/m3_wave37_20261211/shadow500_wave37_audit_rows.json)

## 2026-12-11 Wave 36C 기준선 승격·M4 개봉 NO-GO

**현재 권고는 기준선 승격과 Frozen 200 개봉 모두 NO-GO다.** 32-way 미노출 Shadow의 상품 정답은 45/59로 승격선 54/59에 미달했다. 경계 8건을 모두 정답으로 넣어도 53/59다. Frozen 200은 봉인을 유지했다. [36C 감사 보고서](../../out/m3_wave36_20261210/WAVE36_SHADOW500_AUDIT_KO.md) · [행별 원장](../../out/m3_wave36_20261210/shadow500_wave36_audit_rows.json)

36A는 L2 v3 등록일과 구조·스토어·시간 가드로 기존 정답 631/631을 보존했다. 36B의 UEV v2.2는 Stress r1 TP 90·FP 3, r2 TP 88·FP 4로 중단했고, 36R은 가드를 유지한 채 UEV를 v2.1로 복원했다. 36R Stress는 매회 HARD 12/12였다. 3회 중앙값(최소–최대)은 TP 95(91–95), FP 1(1–2), 정밀도 98.91%(97.94–98.96%), F1 76.92%(75.21–77.24%)이고 상태·제목·URL이 모두 일치한 행은 194/200(97.00%)이다.

발행 59건은 TP 45·경계 8·오발행 6, Strict 76.27%, Non-FP 89.83%였다. 비발행 무작위 30건은 양성 5·경계 6·음성 19로 상품 재현율은 35.86%(95% Wilson 환산 22.50–53.35%)다. 오발행은 타작품 인물, 동명 일반어, 게시 후 등록 상품 2건, 수상 후보 비교, 곁가지 작품 언급이었다. 확대 차단 30건은 정차단 19·과차단 4·경계 7이다. 과차단은 인물·작품 근거를 놓친 U1 3건과 기존 스냅샷 검증 1건이었다.

네 실행은 포트 18899로 포워딩했다. PID 순서는 runner/dashboard/expert_main이며 r1 94108/48160/100596, r2 86904/49280/64780, r3 85412/39248/6284, Shadow 84116/83676/89136이다. stderr 9·9·9·10행과 독립 종료 기록의 잔여 PID·리스너 각 0개를 확인했다. 원장과 WAL 결속은 통과했다. M4 재검토에는 별도 미노출 Strict 90% 이상, 사용자 단회 승인, fresh run spec·pair ID·arm·실행 모드 사전 결속이 필요하다. 현 4회 원장 KPI 사유는 `MEASUREMENT_NOT_BOUND_FRESH`다.

## 2026-12-10 Wave 36A 오프라인 수선

L2 v3 등록일과 발행 직전 가드를 적용한 결과 기존 정답 631건의 URL이 유지됐고, W35 Shadow의 오발행 9건 중 8건이 보류됐다. 삽화 인물 단서가 선택 상품의 소개와 어긋나는 1건은 새 UEV의 심사가 필요하다. `uev-v2.2-wave36`과 L2 v3는 36B A/B 검증 대상으로 사용한다. 새 미노출 Strict 측정 전까지 최근 실측값은 35C의 84.62%다. [36A 구현·검증 보고서](../../out/m3_wave36_20261210/WAVE36A_IMPL_REPORT_KO.md)

## 2026-12-10 Wave 35C 기준선 승격·M4 개봉 보류

**두 권고 모두 NO-GO다.** `hybrid_routed`·`uev-v2.1-wave35`·U6 SQL은 동일 Stress 200에서 매회 HARD 12/12를 통과했지만, 31개 그룹을 제외한 미노출 Shadow 500의 정답은 발행 78건 중 66건이었다. 경계 3건, 오발행 9건으로 Strict **84.62%**(기준 90.0%), Non-FP **88.46%**다. 무작위 비발행 30건의 양성 3건을 환산한 상품 재현율은 **58.82%**(95% Wilson 환산 37.05–78.01%)다. Frozen 200은 미개봉이며 신선 측정 결속도 남았다. [35C 독립 감사](../../out/m3_wave35_20261210/WAVE35_SHADOW500_AUDIT_KO.md) · [500행 판정 원장](../../out/m3_wave35_20261210/shadow500_wave35_audit_rows.json)

Stress 3회 중앙값은 TP 93(93–96), FP 2(1–3), 정밀도 97.89%(96.97–98.94%), F1 76.23%(75.92–77.11%)였고 상태·제목·URL의 3회 일치율은 190/200(95.00%)이었다. Shadow의 발행/보류/거절은 78/381/41, 운영 게이트는 11/11이다. 포트 18899에서 runner/dashboard/expert_main PID는 r1 69864/43864/53164, r2 62192/37904/13128, r3 69092/95608/92264, Shadow 67936/14640/14892였다. 포워딩은 stderr 9·9·9·10행, 네 독립 정리는 모두 `residual_pids=[]`·`listener_pids=[]`였다. [35B 실행·정리 기록](../../out/m3_wave35_20261210/WAVE35B_LIVE_REPORT_KO.md)

오발행은 복수 작품 2, 굿즈·커뮤니티·작가/시리즈 3, 삽화 오귀속·게시 뒤 등록된 상품·동일 작가 전작·명시 스토어 불일치 각 1건이었다. 명시적 차단 24건은 정차단 11·과차단 7·경계 6이었다. 과차단은 U1의 식별 단서 3건, 선행 U2의 작품 질문·읽기 의사 2건, UEV의 에피소드·인물 근거 2건이다. 운영 원장 4개 모두 `MEASUREMENT_NOT_BOUND_FRESH`였다. 재검증에는 새 미노출 품질 결과가 필요하며, M4 단회 개봉에는 그 뒤 사용자 승인과 신선 측정 결속이 필요하다.

## 2026-12-10 Wave 35A 구조 수선

Wave 34 Shadow 500의 기존 발행 87건을 재생해 오발행 9건 중 5건을 차단하고 1건을 작성자가 이용하려던 스토어로 전환했다. W34 Shadow와 Stress, W26–30 과거 감사 정답 총 565건에서 선택 URL 손실은 0건이었다. 동일 URL의 U1 표제 영수증으로 과차단 1건이 UEV 심사에 도달했다. 이 구성을 Wave 35B 반복 실행과 35C 미노출 감사에서 검증했다. [범위·사례·실행 결과](../../out/m3_wave35_20261210/WAVE35A_IMPL_REPORT_KO.md)

## 2026-12-10 Wave 34C 미노출 Shadow 500 감사

**`hybrid_routed`의 차기 기준선 승격과 M4 Frozen 200 개봉을 모두 보류한다.** Wave 34의 첫 미노출 Shadow 500에서 발행 87건을 전수 판독했다. 정답 74·경계 4·오발행 9, Strict 85.06%(95% Wilson 76.10–91.05%), Non-FP 89.66%다. 비발행 413건 중 무작위 30건에서 단일 작품 글 6건을 확인해 추정 상품 재현율은 45.79%(31.75–62.58%)다. UEV 차단 12건 중 11건은 정차단이다. Policy B 선행 U2 두 건은 승인 뒤 오발행 1·과차단 1로, 이 표본에서 오발행 감소 효과를 입증하기 어렵다. U6는 시리즈 구매 의사에 문피아 URL을 발행한 1건을 놓쳤다. [독립 감사](../../out/m3_wave34_hybrid_routed_20261210/WAVE34_SHADOW500_AUDIT_KO.md) · [행별 판정](../../out/m3_wave34_hybrid_routed_20261210/shadow500_wave34_audit_rows.json)

Wave 32에서 UEV v1 계열과 v2.0을 과거 감사 사례로 비교했고, 브리지는 20초 클라이언트 제한 안에 1차 검색 결과와 진단을 돌려주도록 총 검색 예산 17.5초를 도입했다. Wave 33은 UEV v2.1의 5슬롯·3조건 발행 게이트와 U6 작품–판본–리스팅 그래프를 파이프라인에 연결했다. W33B Stress는 TP 94·FP 6으로 Shadow 진입이 중단됐다. 카탈로그는 L1 v9·L2 v2다. [W32 벤치](../../out/m3_wave32_uev_20261210/WAVE32_UEV_V2_BENCH_RESULTS_KO.md) · [브리지·T2](../../out/m3_wave32_uev_20261210/WAVE32_BRIDGE_T2_REPORT_KO.md) · [U6 그래프](../../out/m3_wave33_v21_u6_20261210/WAVE33_U6_RUNTIME_REPORT_KO.md) · [W33B 통합 실행](../../out/m3_wave33_v21_u6_20261210/WAVE33B_LIVE_REPORT_KO.md)

Wave 34는 T2 신호가 없는 OCR 단독·L2 FTS 후보에만 U2를 앞세우고 U6를 SQL 조회 모드로 실행했다. Stress 200은 HARD 12/12, TP 91·FP 4·P 95.79%, 341호출·350.0초였다. **사전 진입 조건 TP ≥ 93·P ≥ 96% 미달 후 코디네이터 예외 승인으로 Shadow를 실행했다.** Shadow 운영 11/11, 642호출·634.5초였고 원장 자동 판정은 `NO-GO / MEASUREMENT_NOT_BOUND_FRESH`다. Frozen 200은 미개봉이다. [W34 라이브 기록](../../out/m3_wave34_hybrid_routed_20261210/WAVE34_LIVE_REPORT_KO.md)

## 2026-12-09 Shadow 1,000 감사와 V1.5 U1 카탈로그

**M4 Frozen 200 즉시 개봉은 NO-GO다. Option A를 확정해 V2 인증까지 봉인한다.** Wave 30B의 미노출 Shadow 1,000은 발행 118건 중 정답 102·경계 4·오발행 12건이었다. Strict 86.44%(95% Wilson 79.11–91.48%), Non-FP 89.83%다. 같은 동결 버전으로 실행한 1,500건 합산 Strict는 88.60%이고, Shadow 1,000의 비발행 표본 기반 추정 재현율은 48.36%다. 처리량 2,961.9건/시간에서 후반 드리프트는 없었다. 포트 18899, 대시보드/expert PID 60176/68248, stderr 10행 포워딩과 `--verify-cleanup`의 `residual_pids=[]`, `listener_pids=[]`를 대조했다. [독립 감사](../../out/m3_wave30_shadow1000_20261209/SHADOW1000_AUDIT_KO.md) · [실행 기록](../../out/m3_wave30_shadow1000_20261209/SHADOW1000_LIVE_REPORT_KO.md)

V1.5 Phase 1 중 U1의 오프라인 빌드·검증을 완료했다. 5개 플랫폼 L2 v2의 643,112상품 중 소개 96.48%, 태그 83.06%, 조회수 99.99%, 분류 76.97%가 채워졌다. L1 v9는 23행을 검색 대상으로 복구하고 인물 근거 2행을 병합해 검색 가능 작품이 1,509 → 1,532행이 됐다. `괴담동`의 팬픽 경쟁작 4편을 제외하고 `악엔`의 경쟁작을 보존했다. 잘못 인물로 등록된 `괴라리` 2행을 격리했고 긴 별칭 `김괴라리`는 유지했다. 홀드아웃 400개와의 교집합 0건, 양쪽 DB 무결성 검사 통과, 지정 pytest 77개 통과다. L2 v2/L1 v9 SHA-256 앞 12자 `3e45191643d1` / `e77734950a90`. V1.5 통합 성능과 V2 인증은 후속 단계다. [U1 수치·전체 해시](../../out/m3_wave31_v15_20261209/WAVE31_U1_REPORT_KO.md) · [V2 로드맵](../../out/m3_wave30_shadow1000_20261209/RESEARCH_SYNTHESIS_ROADMAP_KO.md)

## 2026-12-08 Wave 30C 미노출 Shadow 500과 M4 단회 평가

**M4 단회 평가 조건부 GO를 권고한다. Frozen 200은 미개봉이다.** 미노출 500건(seed 20261227, 제외 그룹 28개) 중 75건 발행, 정답 69·경계 3·오발행 3. Strict 92.00%(95% Wilson 83.63–96.28%), Non-FP 96.00%(88.89–98.63%)다. 비발행 30건에서 미탐 5건, 추정 상품 재현율 48.65%(32.30–67.53%)다. W29 Strict 87.30%와 표본이 달라 개선의 인과효과는 미확정이다.

Wave 30A에서 26B 스팟체크로 SF v2.5(4,193자)를 채택했다. 라이브 전 A1 입점 주어·철수·의문, A2 동일 문장·단서 전체, A3 동사형 비교 제외, A4 연재 상태 문장 경계, B 기록 전용 전환을 반영했다. W30B는 Stress 12/12(TP 90·FP 3·F1 0.7407), Shadow 운영 11/11(2,938.9건/시간)이다. 새 규칙의 라이브 발화는 0건이고 A4는 고유 메모가 없다.

남은 위험은 제목 표면 없는 L1의 두 오귀속, L2 접두어 오귀속, Stress TP 하한 여유 0건이다. 정답 두 건이 빠지고 두 건이 들어왔다. 사용자·코디네이터가 단회 개봉을 별도 결정하고 측정 바인딩을 사전 고정해야 한다. SHADOW 원장 상태는 NO-GO(MEASUREMENT_NOT_BOUND_FRESH)다.

standalone 포트 18899. Stress 대시보드/expert/러너 PID 78108/14640/63180, stderr 9행 포워딩. Shadow PID 59564/101048/78172, stderr 10행 포워딩. 두 PROCESS의 --verify-cleanup에서 residual_pids=[] 및 listener_pids=[]를 확인했다.

[독립 감사 보고서](../../out/m3_wave30_20261208/WAVE30_SHADOW500_AUDIT_KO.md) · [행별 판정](../../out/m3_wave30_20261208/shadow500_wave30_audit_rows.json) · [라이브 실행·정리 기록](../../out/m3_wave30_20261208/WAVE30_LIVE_REPORT_KO.md)

## 2026-12-08 Wave 29 v2.4 신규 Shadow 500과 M4 결정

**M4 NO-GO · Frozen 200 미개봉.** 미노출 500건 중 63건을 발행해 정답 55·경계 4·오발행 4였다. Strict 87.30%(95% Wilson 76.89–93.42%)는 필수 90%에 정답 2건이 모자란다. Non-FP 93.65%(84.78–97.50%), 비발행 무작위 30건 중 미탐 5건, 추정 상품 재현율 42.04%(26.87–61.07%)다.

v8은 54행을 정화했고 SF v2.4에 비교·단일 인물 라우팅 신호와 X/G′ 가드를 붙였다. 스팟체크 후 리뷰 6건을 반영했고 Hybrid M3 1,307건 통과를 기록했다. Stress 12/12 HARD PASS(TP 90·FP 3, F1 0.7407), Shadow 운영 11/11 PASS다. 새 신호 6건은 5정답·1경계이며 기존 신호로도 SF를 거쳤을 행이다. 두 가드는 각각 0회 발화했다. SF 승인 55건은 48/4/3, T2 발행 5건은 3/0/2다(정답/경계/오발행).

포트 18899 단독 대시보드. Stress 022431은 runner 46712/84980, dashboard 76792/73976, expert 83196/78256, stderr 9행이다. Shadow 023125는 runner 94032/89796, dashboard 98984/94220, expert 93664/80488, stderr 10행이다(wrapper/actual, dashboard는 wrapper/service). 양쪽 모두 포트 18899 포워딩과 독립 정리 residual_pids=[], listener_pids=[]를 확인했다. [독립 감사](../../out/m3_wave29_20261208/WAVE29_SHADOW500_AUDIT_KO.md) · [행별 원장](../../out/m3_wave29_20261208/shadow500_wave29_audit_rows.json) · [라이브 검증](../../out/m3_wave29_20261208/WAVE29_LIVE_REPORT_KO.md)

## 2026-12-07 Wave 28 v2.3 신규 Shadow 500과 M4 결정

Stress 12/12 HARD PASS(TP 92·FP 3, P 96.84%, R 61.33%, F1 0.7510, 금지 0), Shadow 운영 11/11 PASS. v2.3 문구를 Stress 손실 글로 고쳐 Stress 점수에는 표본 내 보정이 포함된다. Strict가 필수선 90%에 미달해 M4 Frozen 200 단회 개봉은 **NO-GO**이며 봉인을 유지한다.

발행 78/500. 정답 67·경계 5·오발행 6, Strict 85.90% (76.49–91.94%), Non-FP 92.31% (84.22–96.43%), 표본 기반 상품 재현율 43.68% (29.59–61.41%). SF 승인 69건 중 정답 59·경계 5·오발행 5, 차단 4건 중 방어 1·과차단 3이었다. side_mention 오발행은 1/12였다. 뜻·정식 제목 질문 오발행 0건(해당 승인 0), 급완결 우려까지 포함한 탄식 0/1, 빈 경쟁 목록으로 재구성된 타작 오발행 1건이다.

단독 포트 18899. Stress runner 41864/47936·대시보드 75524/56204·expert 83320/54328, stderr L9 포워딩·L20 병렬도 12. Shadow runner 61416/95408·대시보드 61840/82392·expert 3884/91020, stderr L10 포워딩·L21 병렬도 12(래퍼/실제 PID). 두 실행의 종료 후 리스너는 0개, Shadow 독립 확인에서 residual_pids와 listener_pids는 모두 빈 배열이었다.

[독립 감사](../../out/m3_wave28_20261207/WAVE28_SHADOW500_AUDIT_KO.md) · [판정 원장](../../out/m3_wave28_20261207/shadow500_wave28_audit_rows.json) · [라이브 운영](../../out/m3_wave28_20261207/WAVE28_LIVE_REPORT_KO.md)

## 2026-12-07 Wave 27 신규 Shadow 500과 M4 결정

**M4 NO-GO, Frozen 200 미개봉.** 발행 62/500건 중 정답 52·경계 3·오발행 7. Strict **83.87% (72.79–91.00%)**, Non-FP **88.71% (78.48–94.42%)**. 비발행 30건 중 미탐 4건으로 추정 상품 재현율은 **46.26% (28.26–67.31%)**다. 필수 정답 56건에 4건 미달했다.

Stress m35_wave27_stress200_180023은 TP 90·FP 3, P 96.77%·R 60.00%·F1 0.7407, 금지 발행 0으로 12/12 HARD PASS다. Shadow m3_wave27_shadow500_180726은 운영 11/11, SHADOW 662/662·500/500 연결, WARP 16/16, 2,918.70건/시간이다.

U-A 3/4·U-B 2/4 정답, U-C 차단 방어 2·과차단 1·미확정 1, 재심 0, 최종 U2 차단 6·5·1, R-A 3/3 정답이다. 신규 규칙 7종은 각각 0회 발동했다. 굿즈 가격, 비주제 예시, 동명 이작품 오발행이 남았다.

단독 포트 18899. Stress runner 69944/85240·dashboard 44468/33320·expert 61668/7788, stderr 9행 포워딩. Shadow runner 80924/69008·dashboard 87836/78200·expert 20628/66376, stderr 10행 포워딩(래퍼/실제). 종료 후 두 리스너 0개, Shadow 독립 확인 18:18:16 KST 잔여 PID·리스너 0개.

[감사 보고서](../../out/m3_wave27_20261207/WAVE27_SHADOW500_AUDIT_KO.md) · [개별 원장](../../out/m3_wave27_20261207/shadow500_wave27_audit_rows.json) · [운영 증거](../../out/m3_wave27_20261207/WAVE27_LIVE_REPORT_KO.md)

## 2026-12-07 Wave 26 신규 Shadow 500과 M4 결정

**M4 Frozen 200 단회 개봉은 NO-GO다.** 발행 70건 중 정답 55건·경계 5건·오발행 10건으로 Strict는 78.57% (95% Wilson 67.61–86.56%), Non-FP는 85.71% (75.66–92.05%)였다. Stress 12/12와 운영 11/11을 통과했으나 Strict 필수선 90%에는 정답 8건이 부족하다. [Wave 26 독립 감사](../../out/m3_wave26_20261207/WAVE26_SHADOW500_AUDIT_KO.md)

U2 우회 발행은 U-A 7/8, U-B 4/4 정답이었다. U-C는 2건 중 1건을 방어하고 헌살법의 세계관을 응용한 1건을 과차단했다. 일반 U2 뒤 제목에 작품명·약어가 없는 L1 발행은 0/5 정답이었다. 비발행 표본은 미탐 8/30으로 추정 상품 재현율은 32.23% (22.26–47.01%)다. [개별 판정 원장](../../out/m3_wave26_20261207/shadow500_wave26_audit_rows.json)

Stress는 TP 92·FP 3·FN 58, P 96.84%, R 61.33%, F1 0.7510이었다. Shadow는 615.172초(2,926.00건/시간), SHADOW 660/660·500행 연결, HTTP limit=peak=2, WARP 16/16이었다. [라이브 보고서](../../out/m3_wave26_20261207/WAVE26_LIVE_REPORT_KO.md)

포트 18899 standalone 포워딩을 Stress stderr 9행, Shadow stderr 10행에서 확인했다. 래퍼/실제 PID는 Stress가 runner 42004/62488, dashboard 63908/73872, expert 89044/73940이고 Shadow가 runner 86328/73828, dashboard 44876/87888, expert 62356/82272다. 두 실행의 종료 코드는 0이며, 15:53:28 KST 독립 검사에서 잔여 PID와 리스너는 모두 0개였다. [Stress 프로세스 기록](../../out/m3_wave26_20261207/PROCESS_m35_wave26_stress200_153535.json) · [Shadow 프로세스 기록](../../out/m3_wave26_20261207/PROCESS_m3_wave26_shadow500_154228.json)

## 2026-12-07 Wave 25 신규 Shadow 500과 M4 결정

**M4 Frozen 200 단회 개봉을 GO로 권고하며 사용자 승인을 기다린다.** Stress 12/12, 운영 11/11과 Shadow Strict 점추정 90% 기준을 충족했다. 발행 52건은 정답 48건·경계 2건·오발행 2건이다. Strict는 **92.31% (95% Wilson 81.83–96.97%)**, Non-FP는 **96.15% (87.02–98.94%)**다. Strict 하한은 90% 아래이고 점추정은 선호선 95% 아래다. [Wave 25 독립 감사](../../out/m3_wave25_20261207/WAVE25_SHADOW500_AUDIT_KO.md)

비발행 표본은 미탐 6/30으로 추정 전체 양성률 27.52% (18.12–43.03%), 상품 재현율 34.88% (22.31–52.99%)였다. U2는 정답 16건을 막았다. 신규 P-D는 하차 후 재독을 묻는 글을 과차단했고 P-C1은 일반 접두어에서 시작된 오연결 한 건을 막았다. R-1·R-5 신규 구제는 각각 0건이다. [개별 판정 원장](../../out/m3_wave25_20261207/shadow500_wave25_audit_rows.json)

Stress 200은 TP 91·FP 3·FN 59, P 96.81%, R 60.67%, F1 0.7459였다. Shadow 500은 601.000초(2,995.01건/시간), SHADOW 653/653·500행 연결, HTTP limit=peak=2, WARP 16/16이다. [Shadow 운영 지표](../../out/m3_wave25_20261207/m3_wave25_shadow500_134739_METRICS.json)

단독 대시보드 포트 18899에서 Stress의 런처·대시보드·expert 래퍼/실제 PID는 82192/58892, 28580/32804, 79692/33040이었다. Shadow는 각각 87084/33172, 67924/62620, 28512/74848이었다. stderr 9행(Stress)과 10행(Shadow)에서 포워딩을 확인했다. 두 실행 모두 리스너 0으로 종료했고 Shadow 독립 정리(13:58:18 KST)에서 잔여 PID·리스너 0이었다. [Stress PROCESS](../../out/m3_wave25_20261207/PROCESS_m35_wave25_stress200_134046.json) · [Shadow PROCESS](../../out/m3_wave25_20261207/PROCESS_m3_wave25_shadow500_134739.json)

## 2026-12-07 Wave 24 신규 Shadow 500과 M4 결정

**M4 Frozen 200 단회 개봉은 NO-GO다.** Stress와 운영 게이트를 통과했으나 Shadow 필수선 90.0%에 정답 한 건이 부족하다(56/62 필요). Frozen 200은 미개봉 상태다. 발행 62건은 정답 55건, 경계 2건, 오발행 5건이다. Strict Precision은 **88.71% (78.48–94.42%)**, Non-FP Precision은 **91.94% (82.47–96.51%)**다. [Wave 24 독립 감사](../../out/m3_wave24_20261207/WAVE24_SHADOW500_AUDIT_KO.md)

오발행 5건의 원인은 타작 오연결 2건, 다작품 비교 1건, 독자 반응을 주제로 한 글 2건이었다. 비발행 438건 중 무작위 30건에서 미탐 3건, 정당 비발행 22건, 경계 5건을 확인했다. 추정 전체 양성률은 20.16% (14.43–33.84%), 추정 상품 재현율은 54.56% (32.50–76.23%)다. [개별 판정 원장](../../out/m3_wave24_20261207/shadow500_wave24_audit_rows.json)

Stress `m35_wave24_stress200_113614`는 200/200 종결, TP 93·FP 2·FN 57, P 97.89%, R 62.00%, F1 0.7592, 금지 발행 0건, 기준 URL 동시 일치 48건으로 12/12를 통과했다. Shadow `m3_wave24_shadow500_114322`은 62건 발행·396건 보류·42건 기각, 623.687초(2,886.06건/시간)로 운영 11/11을 통과했다. SHADOW 원장은 Stress 401/401·200행 연결, Shadow 673/673·500행 연결, open=0이고 두 실행 모두 HTTP limit=peak=2, WARP 16/16이었다. [라이브 보고서](../../out/m3_wave24_20261207/WAVE24_LIVE_REPORT_KO.md)

포트 18899에서 runner·dashboard·expert 래퍼/실제 PID는 Stress 87808/81828, 76988/82492, 89628/71088, Shadow 82192/13748, 78544/81260, 70508/59992였다. 두 stderr 9행·10행에서 각각 포워딩을 확인했다. 두 실행 종료 후 리스너 0개, Shadow 11:54:21 KST 독립 사후 점검에서 잔여 PID·리스너 0개였다. [Stress PROCESS](../../out/m3_wave24_20261207/PROCESS_m35_wave24_stress200_113614.json) · [Shadow PROCESS](../../out/m3_wave24_20261207/PROCESS_m3_wave24_shadow500_114322.json)

## 2026-12-06 Wave 23 신규 Shadow 500과 M4 결정

**M4 Frozen 200 단회 개봉을 GO로 권고한다.** Stress 12/12, 운영 11/11, Shadow Strict 54/59로 필수 세 조건을 충족했다. 선호 기준 95%에는 못 미치며 Wilson 하한은 81.65%다. Frozen 200은 미개봉이며 단회 실행은 사용자 승인 대상이다. 발행 59건은 정답 54건, 경계 2건, 오발행 3건이다. Strict Precision은 **91.53% (81.65–96.33%)**, Non-FP Precision은 **94.92% (86.08–98.26%)**다. [Wave 23 독립 감사](../../out/m3_wave23_20261206/WAVE23_SHADOW500_AUDIT_KO.md)

비교 작품, 캐릭터를 평한 일반 호칭, 갤러리 독자 집단을 주대상으로 읽은 사례가 오발행 각 1건이었다. 비발행 441건에서 뽑은 30건 중 미탐 11건, 정당 비발행 14건, 경계 보류 5건이다. 추정 전체 양성률은 43.54% (30.49–59.26%), 추정 상품 재현율은 24.80% (18.23–35.42%)다. [개별 판정 원장](../../out/m3_wave23_20261206/shadow500_wave23_audit_rows.json)

Stress `m35_wave23_stress200_185230`는 TP 91·FP 3·FN 59, P 96.81%, R 60.67%, F1 0.7459, 금지 발행 0건, 정답·기준 URL 동시 일치 45건이다. Shadow `m3_wave23_shadow500_185955`는 500건 중 59건 발행·398건 보류·43건 기각, 643.797초, 시간당 2,795.91건이다. SHADOW 원장은 Stress 401/401·200행 연결, Shadow 656/656·500행 연결이며 두 실행 모두 open=0, HTTP limit=peak=2, WARP 16/16이다. [라이브 보고서](../../out/m3_wave23_20261206/WAVE23_LIVE_REPORT_KO.md)

포트 18899의 runner·dashboard·expert 래퍼/실제 PID는 Stress 54536/73844, 20824/10644, 61336/70660이며 Shadow 75332/70484, 65980/36908, 65788/65428이다. stderr 9행·10행에 각각 독립 대시보드 포워딩이 기록됐다. 두 실행 종료 뒤 리스너 0개였고, Shadow 독립 점검(19:11:22 KST)에서도 잔여 PID와 리스너가 모두 0개였다. [Stress PROCESS](../../out/m3_wave23_20261206/PROCESS_m35_wave23_stress200_185230.json) · [Shadow PROCESS](../../out/m3_wave23_20261206/PROCESS_m3_wave23_shadow500_185955.json)

## 2026-12-06 Wave 22 신규 Shadow 500과 M4 결정

**M4 Frozen 200 단회 개봉은 NO-GO다.** 발행 71건 중 정답 59건, 경계 4건, 오발행 8건이다. Strict Precision은 **83.10% (72.74–90.06%)**, Non-FP Precision은 **88.73% (79.31–94.18%)**다. Stress 12/12와 운영 11/11은 통과했다. Shadow의 필수 정밀도 90%에 필요한 정답 64건까지 5건이 부족하다. [Wave 22 독립 감사](../../out/m3_wave22_20261206/WAVE22_SHADOW500_AUDIT_KO.md)

오발행 8건은 모두 U2와 SubjectFocus 승인을 받았고, L1 경로 7건과 T2 경로 1건에서 나왔다. 주대상 차단 4건은 방어 3·과차단 0·미확정 1건이다. 비발행 429건에서 시드 20261219로 추출한 30건은 미탐 9건, 정당 비발행 18건, 경계 보류 3건이다. 추정 전체 양성률은 37.94% (26.50–53.28%), 추정 상품 재현율은 31.10% (22.15–44.53%)다. [판정 원장](../../out/m3_wave22_20261206/shadow500_wave22_audit_rows.json)

Stress `m35_wave22_stress200_045826`와 Shadow `m3_wave22_shadow500_050554`의 실행 증거를 대조했다. Stress는 200/200건, TP 90·FP 2·FN 60, P 97.83%, R 60.00%, F1 0.7438, 금지 발행 0건, 정답·기준 URL 동시 일치 45건으로 하드 게이트 12/12를 통과했다. Shadow는 500/500건을 종결했다. 발행 71건·보류 390건·기각 39건, 647.703초, 시간당 2,779.05건이다. 운영 게이트 11/11을 통과했다. Stress와 Shadow의 SHADOW는 각각 403/403와 701/701, sealed=linked는 200과 500이었다. 두 실행 모두 open=0, HTTP limit=peak=2, WARP 16/16이다. [라이브 보고서](../../out/m3_wave22_20261206/WAVE22_LIVE_REPORT_KO.md)

포트 18899에서 runner·dashboard·expert의 래퍼/실제 PID는 Stress 99384/36992, 23260/47472, 98756/174780이며 Shadow 41812/141280, 32804/159708, 150784/136424다. 각 stderr 9행·10행에서 포워딩을 확인했다. 두 실행 종료 후 리스너 0개, Shadow 독립 점검(05:17:19 KST)에서 잔여 PID·리스너 0개였다. [Stress PROCESS](../../out/m3_wave22_20261206/PROCESS_m35_wave22_stress200_045826.json) · [Shadow PROCESS](../../out/m3_wave22_20261206/PROCESS_m3_wave22_shadow500_050554.json)

## 2026-12-05 Wave 21 신규 Shadow 500과 M4 결정

**M4 Frozen 200 단회 개봉은 NO-GO다.** 발행 63건 중 정답 53건, 경계 5건, 오발행 5건이다. Strict Precision은 **84.13% (73.19–91.14%)**, Non-FP Precision은 **92.06% (82.73–96.56%)**다. 필수 90%까지 정답 4건이 부족하다. 오발행 5건은 모두 U2와 주대상 검증을 통과했다. 3건은 개인 경험·추천 질문에 나온 작품을 주대상으로 잘못 잡았고, 2건은 인물·약어가 겹친 다른 작품이었다. 비발행 437건 중 시드 20261218로 뽑은 30건은 미탐 8건, 정당 비발행 19건, 경계 3건이었다. 추정 전체 양성률은 34.51% (23.60–50.05%), 추정 상품 재현율은 30.72% (21.18–44.92%)다. 괄호는 95% 구간이다. [독립 감사](../../out/m3_wave21_20261205/WAVE21_SHADOW500_AUDIT_KO.md) · [개별 판정 원장](../../out/m3_wave21_20261205/shadow500_wave21_audit_rows.json) · [라이브 보고서](../../out/m3_wave21_20261205/WAVE21_LIVE_REPORT_KO.md)

Stress `m35_wave21_stress200_141658`는 200/200건, TP 91·FP 2·FN 59, P 97.85%, R 60.67%, F1 0.7490, 정답·기준 URL 일치 45건, 금지 발행 0건으로 12/12 HARD PASS다. Shadow `m3_wave21_shadow500_142419`는 500/500건, 발행 63·보류 403·기각 34건으로 운영 11/11을 통과했다. 637.109초 동안 시간당 2,825.26건을 처리했다. Stress SHADOW 409/409, Shadow SHADOW 685/685·sealed=linked=500, 두 실행 모두 open=0, HTTP limit=peak=2, WARP 16/16이었다. 포트 18899에서 Stress의 runner·dashboard·expert PID(래퍼/실제)는 156344/18088, 45660/41416, 198772/31704였고 stderr 9행에 포워딩이 기록됐다. Shadow는 141740/113972, 172836/106100, 67160/120560으로 stderr 10행에서 포워딩을 확인했다. 두 실행 종료 후 리스너 0개, Shadow의 14:35:33 KST 독립 정리 점검에서도 잔여 PID·리스너 0개였다. [Stress 프로세스](../../out/m3_wave21_20261205/PROCESS_m35_wave21_stress200_141658.json) · [Shadow 프로세스](../../out/m3_wave21_20261205/PROCESS_m3_wave21_shadow500_142419.json)

## 2026-12-05 Wave 20 신규 Shadow 500과 M4 결정

**M4 Frozen 200 단회 개봉은 NO-GO다.** 발행 71건 전수는 정답 63·경계 4·오발행 4건이다. Strict Precision은 **88.73% (79.31–94.18%)**, Non-FP Precision은 **94.37% (86.39–97.79%)**다. 필수 기준 90%까지 한 건 부족하다. 오발행은 L1 직접 1건과 L1+U2 3건으로, 글에 등장하는 작품과 글쓴이가 실제로 묻는 대상을 혼동했다. 비발행 429건의 무작위 30건에서 확정 미탐 8건, 정당 비발행 20건, 경계 2건이었다. 추정 전체 양성률은 35.88% (25.17–51.14%), 추정 상품 재현율은 35.12% (24.64–50.06%)다. 괄호는 95% 구간이다. [라이브 보고서](../../out/m3_wave20_20261205/WAVE20_LIVE_REPORT_KO.md) · [독립 감사](../../out/m3_wave20_20261205/WAVE20_SHADOW500_AUDIT_KO.md) · [개별 판정 원장](../../out/m3_wave20_20261205/shadow500_wave20_audit_rows.json)

Stress `m35_wave20_stress200_114526`는 200/200건, TP 91 / FP 2 / FN 59, P 97.85%, R 60.67%, F1 0.7490, 정답·기준 URL 일치 45건, 금지 발행 0건으로 12/12를 통과했다. Shadow `m3_wave20_shadow500_115152`는 500/500건, 발행 71·보류 400·기각 29건, 612.391초(2,939.30건/시간)로 운영 11/11을 통과했다. Stress SHADOW 357/357, Shadow SHADOW 637/637·sealed=linked=500, 두 실행 모두 HTTP limit=peak=2, WARP 16/16이었다. 두 실행 모두 포트 18899를 사용했다. Stress의 runner·dashboard·expert PID(래퍼/실제)는 126752/174212, 185680/198280, 131924/148640이고 stderr 9행에서 포워딩을 확인했다. Shadow는 14004/94856, 56324/134244, 55928/113668이고 stderr 10행에서 확인했다. 두 실행의 종료 후 리스너와 Shadow 12:02:46 KST 독립 점검의 잔여 PID·리스너가 모두 0개였다. [Stress 프로세스](../../out/m3_wave20_20261205/PROCESS_m35_wave20_stress200_114526.json) · [Shadow 프로세스](../../out/m3_wave20_20261205/PROCESS_m3_wave20_shadow500_115152.json)

## 2026-12-05 Wave 19 신규 Shadow 500과 M4 결정

**M4 Frozen 200은 NO-GO로 미개봉을 유지한다.** 발행 78건 중 정답 67건, 경계 7건, 오발행 4건이다. Strict Precision은 **85.90% (76.49–91.94%)**, Non-FP Precision은 **94.87% (87.54–97.99%)**다. 필수 점추정 90%까지 정답 4건이 부족했다. 오발행 4건 모두 L1+U2 경로에서 나왔고, 그중 2건은 주대상 검증까지 통과했다. 공식 스냅샷에는 발행 78건의 URL과 표시 표제가 모두 일치했다. 비발행 422건 중 시드 20261216으로 뽑은 30건에서 미탐 5·정당 20·경계 5건을 확인했다. 추정 양성률은 28.07% (20.19–42.33%), 상품 재현율은 47.74% (31.66–66.36%)다. [19B 라이브 보고서](../../out/m3_wave19_20261205/WAVE19_LIVE_REPORT_KO.md) · [19C 독립 감사](../../out/m3_wave19_20261205/WAVE19_SHADOW500_AUDIT_KO.md) · [개별 판정 원장](../../out/m3_wave19_20261205/shadow500_wave19_audit_rows.json)

Stress `m35_wave19_stress200_030546`는 200/200건, TP 90 / FP 2 / FN 60, P 97.83%, R 60.00%, F1 0.7438, 정답·기준 URL 일치 46건, 금지 발행 0건으로 12/12 HARD PASS다. Shadow `m3_wave19_shadow500_031212`는 500/500건, 발행 78·보류 391·기각 31건, 606.89초(2,965.94건/시간), 운영 게이트 11/11 PASS다. Stress와 Shadow의 SHADOW 원장은 각각 360/360과 640/640, HTTP limit=peak=2, WARP 16/16이었다. 두 실행은 포트 18899로 포워딩했다. Stress의 runner·dashboard·expert PID(래퍼/실제)는 각각 45588/198432, 184164/65972, 192844/188312이고 stderr 9행에서 연결을 확인했다. Shadow는 201604/185500, 100260/49212, 182096/4632이고 stderr 10행에서 확인했다. 두 실행 모두 종료 후 리스너가 0개였다. Shadow의 03:22:54 KST 독립 점검에서도 잔여 PID와 리스너가 모두 0개였다. [Stress 프로세스](../../out/m3_wave19_20261205/PROCESS_m35_wave19_stress200_030546.json) · [Shadow 프로세스](../../out/m3_wave19_20261205/PROCESS_m3_wave19_shadow500_031212.json)

## 2026-12-05 Wave 18 신규 Shadow 500과 M4 결정

**M4 Frozen 200 단회 개봉은 NO-GO다.** Strict 점추정과 95% Wilson 상한이 모두 필수 90%에 미달해 미개봉을 유지한다. 발행 63건 전수는 정답 52·경계 6·오발행 5건이다. Strict 82.54%(양측 95% Wilson 71.38–89.96%), Non-FP 92.06%(82.73–96.56%)였다. 비발행 무작위 30건 중 확정 미탐 4건으로 추정 상품 재현율은 44.34%(95% 구간 27.56–63.26%)였다. [Wave 18C 독립 감사](../../out/m3_wave18_20261205/WAVE18_SHADOW500_AUDIT_KO.md) · [204개 글 판정 원장](../../out/m3_wave18_20261205/shadow500_wave18_audit_rows.json)

오발행은 L1 직행 2건과 L1+U2 경유 3건이었다. 웹 약칭 해독 2건은 정답 1·경계 1건이었다. 주대상 검증은 승인 15건 중 정답 9·경계 3·오발행 3건이었고 차단 1건은 방어였다. [Wave 18C 독립 감사](../../out/m3_wave18_20261205/WAVE18_SHADOW500_AUDIT_KO.md)

Stress `m35_wave18_stress200_010955`는 200/200 종결, TP 91 / FP 3 / FN 59, P 96.81%, R 60.67%, F1 0.7459, 정답·기준 URL 일치 45건, 금지 발행 0건, SHADOW 354/354로 12/12 HARD PASS였다. Shadow `m3_wave18_shadow500_011606`은 500/500 종결, 발행 63·보류 393·기각 44건, 590.781초(3,046.81건/시간), SHADOW 607/607·open=0·sealed=linked=500, HTTP limit=peak=2, WARP 16/16·검색 오류 0건, 운영 11/11 통과였다. [라이브 보고서](../../out/m3_wave18_20261205/WAVE18_LIVE_REPORT_KO.md)

포트 `18899`로 Stress stderr 9행, Shadow stderr 10행에서 포워딩을 확인했다. 래퍼/실제 PID는 Stress 러너 130412/150564·대시보드 128804/74404·expert 204020/38608, Shadow 러너 107972/104792·대시보드 87264/124692·expert 142080/158056이다. 종료 직후 리스너 0개, Shadow 독립 사후 검사(12월 5일 01:26:16 KST)의 잔여 PID·리스너도 0개였다. [Stress PROCESS](../../out/m3_wave18_20261205/PROCESS_m35_wave18_stress200_010955.json) · [Shadow PROCESS](../../out/m3_wave18_20261205/PROCESS_m3_wave18_shadow500_011606.json)

## 2026-12-05 Wave 17 신규 Shadow 500과 M4 결정

**M4 Frozen 200 단회 개봉은 NO-GO다.** Strict 점추정이 필수 90%(선호 95%)에 미달해 미개봉 상태를 유지한다. 발행 57건은 정답 48·경계 5·오발행 4건이다. Strict 84.21%(양측 95% Wilson 72.64–91.46%), Non-FP 92.98%(83.30–97.24%)였다. 비발행 무작위 30건 중 미탐 5건으로 추정 상품 재현율은 38.45%(95% 구간 24.04–57.48%)다. [Wave 17C 독립 감사](../../out/m3_wave17_20261204/WAVE17_SHADOW500_AUDIT_KO.md) · [214개 글의 판정 원장](../../out/m3_wave17_20261204/shadow500_wave17_audit_rows.json)

후보 표제 1,968개에서 빈 URL은 0건이었다. 발행 57건 중 56건의 상품 URL·표시 표제·저자를 공식 스냅샷에서 확인했다. 웹 약칭 해독 6건은 승인 정답 4·경계 1, U2 방어 1건이었다. 주대상 검증은 승인 14건 중 정답 12·경계 1·오발행 1건, 차단은 방어 1·과차단 1건이었다. [Wave 17C 독립 감사](../../out/m3_wave17_20261204/WAVE17_SHADOW500_AUDIT_KO.md)

Stress `m35_wave17_stress200_232244`는 200/200 종결, TP 91 / FP 2 / FN 59, P 97.85%, R 60.67%, F1 0.7490, 기준 URL 일치 47건, 금지 발행 0건, SHADOW 354/354로 12/12 HARD PASS였다. Shadow `m3_wave17_shadow500_232858`는 500/500 종결, 발행 57·보류 406·기각 37건, 586.187초(3,070.69건/시간), SHADOW 622/622·open=0·sealed=linked=500, HTTP limit=peak=2, WARP 16/16·검색 오류 0건, 운영 11/11 통과였다. [라이브 보고서](../../out/m3_wave17_20261204/WAVE17_LIVE_REPORT_KO.md)

포트 `18899`로 Stress stderr 9행, Shadow stderr 10행에서 포워딩을 확인했다. 래퍼/실제 PID는 Stress 러너 78460/42884·대시보드 160216/125436·expert 78744/202904, Shadow 러너 84872/154664·대시보드 53484/15040·expert 17460/58232였다. 두 실행 모두 종료 후 리스너 0개였고 Shadow 독립 사후 검사(12월 4일 23:39:04 KST)에서도 잔여 PID·리스너가 모두 0개였다. [Stress PROCESS](../../out/m3_wave17_20261204/PROCESS_m35_wave17_stress200_232244.json) · [Shadow PROCESS](../../out/m3_wave17_20261204/PROCESS_m3_wave17_shadow500_232858.json)

## 2026-12-04 Wave 16 신규 Shadow 500과 M4 결정

**M4 Frozen 200 단회 개봉은 NO-GO다.** 발행 58건 전수는 정답 49·경계 5·오발행 4건이었다. Strict **84.48%**(양측 95% Wilson 73.07–91.62%)로 필수 점추정 90%에 미달했고 Non-FP는 **93.10%**(83.57–97.29%)였다. 공식 URL과 표시 표제는 58건 모두 일치했다. 주대상 검증은 승인 12건 중 정답 7·경계 2·오발행 3건이었고 차단 3건은 모두 방어였다. 비발행 30건에서 미탐 5건, 추정 재현율은 38.68%(24.34–57.36%)다. [독립 감사 보고서](../../out/m3_wave16_20261204/WAVE16_SHADOW500_AUDIT_KO.md) · [177개 글 판정 원장](../../out/m3_wave16_20261204/shadow500_wave16_audit_rows.json)

Stress `m35_wave16_stress200_182403`은 TP 91 / FP 2 / FN 59, P 97.85%, R 60.67%, F1 0.7490, 정답+기준 URL 48건, 금지 발행 0건으로 12/12 HARD PASS다. 최종 `m3_wave16_shadow500_183802`는 500/500 종결, 604.938초(2,975.51건/시간), SHADOW 632/632, limit=peak=2, WARP 16/16을 기록했다. [Wave 16 라이브 보고서](../../out/m3_wave16_20261204/WAVE16_LIVE_REPORT_KO.md)

포트 `18899`로 Stress stderr L9, Shadow stderr L10에서 포워딩했다. PID는 래퍼/실제 순서로 Stress 러너 98284/128612·대시보드 139820/83796·expert 204740/52736, Shadow 러너 189700/173024·대시보드 124268/182812·expert 58456/151444였다. Stress 종료 후 리스너 0개, Shadow 독립 사후 검사(18:48:27 +0900)에서 잔여 PID·리스너 모두 0개였다. [Stress PROCESS](../../out/m3_wave16_20261204/PROCESS_m35_wave16_stress200_182403.json) · [Shadow PROCESS](../../out/m3_wave16_20261204/PROCESS_m3_wave16_shadow500_183802.json)

## 2026-12-04 Wave 15 신규 Shadow 500과 M4 결정

**M4 Frozen 200 단회 개봉은 NO-GO다.** 발행 65건 전수 판독 결과는 정답 53·경계 6·오발행 6건이다. Strict **81.54%**(95% Wilson 70.45–89.11%)로 필수 90%에 미달했고 Non-FP는 **90.77%**(81.29–95.70%)다. 비발행 무작위 30건에서 확정 미탐 10건, 추정 재현율 26.24%(18.94–37.68%)였다. 주대상 검증은 승인 9건 중 정답 6·경계 2·오발행 1건, 차단 1건은 방어였다. [Wave 15C 독립 감사](../../out/m3_wave15_20261204/WAVE15_SHADOW500_AUDIT_KO.md) · [189건 판정 원장](../../out/m3_wave15_20261204/shadow500_wave15_audit_rows.json)

Stress 3차 `m35_wave15_stress200_114351`은 TP 88 / FP 2 / FN 62, P 97.78%, R 58.67%, F1 0.7333, 금지 발행 0건이다. TP 문턱 90건에서 2건 모자라 사용자가 이번 Shadow 측정에 한해 예외를 승인했다. `m3_wave15_shadow500_154709`는 500/500 종결, 606.468초(2,968.00건/시간), SHADOW 630/630, limit=peak=2, WARP 16/16이었다. [라이브 보고서](../../out/m3_wave15_20261204/WAVE15_LIVE_REPORT_KO.md)

대시보드 포트는 두 실행 모두 `18899`였다. PID는 래퍼/실제 순서로 Stress 러너 189804/197828·대시보드 2724/186640·expert 138776/102736, Shadow 러너 130052/153108·대시보드 133012/132124·expert 47936/172832였다. Stress stderr L9·Shadow stderr L10에서 같은 포트로의 포워딩을 확인했다. Stress 종료 후 리스너 0개, Shadow 독립 사후 검사(15:58:01 +0900)에서 잔여 PID·리스너 모두 0개였다. [Stress PROCESS](../../out/m3_wave15_20261204/PROCESS_m35_wave15_stress200_114351.json) · [Shadow PROCESS](../../out/m3_wave15_20261204/PROCESS_m3_wave15_shadow500_154709.json)

## 2026-12-04 Wave 14 v2 신규 Shadow 500과 M4 결정

**M4 Frozen 200 단회 개봉은 NO-GO다.** 발행 63건 전수에서 정답 51·경계 7·오발행 5건, Strict **80.95%**(양측 95% Wilson 69.59–88.75%), Non-FP **92.06%**(82.73–96.56%)였다. Strict 상한도 필수 90%에 미달했다. 주대상 검증 11건 중 승인 10건은 정답 7·경계 1·오발행 2건이었고, 차단 1건은 장르 예시의 오발행을 막았다. [독립 감사](../../out/m3_wave14_20261204/WAVE14_SHADOW500_AUDIT_KO.md) · [184건 판정 원장](../../out/m3_wave14_20261204/shadow500_wave14_audit_rows.json) · [라이브 검증](../../out/m3_wave14_20261204/WAVE14_LIVE_REPORT_KO.md)

- `m35_wave14_stress200_094450`는 200/200 정상, TP 90·FP 2·FN 60, P 97.83%·R 60.00%·F1 0.7438, 금지 발행 0건, 기준 URL 일치 46건으로 HARD PASS였다. 회귀 8개 스위트 925개 테스트·34개 하위 테스트 통과, SHADOW 334/334.
- `m3_wave14_shadow500_095109`는 500/500 정상, 63건 발행(12.60%), 572.984초에 3,141.45건/시간, SHADOW 609/609였다. 두 실행 모두 limit=peak=2, WARP 16/16, 검색은 각각 58/58·71/71 HTTP 200이었다.
- 비발행 30건에서 미탐 6건을 확인했고 정답 상품 재현율은 35.32%(95% 구간 23.18–51.76%)로 추정했다.

포트 `18899` 포워딩은 Stress stderr 9행과 Shadow stderr 10행에서 확인했다. 래퍼/실제 PID는 런처·대시보드·엔진 순으로 Stress `149308/193124 · 72048/72584 · 111580/127676`, Shadow `24880/186120 · 83440/102224 · 128480/42496`였다. 두 실행 모두 종료 후 잔여 PID·리스너가 0개였다. [Stress PROCESS](../../out/m3_wave14_20261204/PROCESS_m35_wave14_stress200_094450.json) · [Shadow PROCESS](../../out/m3_wave14_20261204/PROCESS_m3_wave14_shadow500_095109.json)

## 2026-12-04 Wave 13 v2 신규 Shadow 500과 M4 결정

**M4 Frozen 200 단회 개봉은 NO-GO다.** 신규 발행 67건을 전수 판독해 정답 51·경계 7·오발행 9건을 확인했다. Strict **76.12%**(95% Wilson 64.67–84.73%), Non-FP **86.57%**(76.40–92.77%)로, Strict 상한도 필수 90%에 미달했다. Wave 12보다 오발행은 8건 줄었지만 이번 오발행 9건이 모두 L1이었다. 확인 근거가 약한 L1 재검사 12건은 9건을 승인해 8건 적중했고, 차단 3건은 방어·과차단·미확정이 각 1건이었다. [독립 감사](../../out/m3_wave13_20261203/WAVE13_SHADOW500_AUDIT_KO.md) · [201건 판정 원장](../../out/m3_wave13_20261203/shadow500_wave13_audit_rows.json) · [라이브 검증](../../out/m3_wave13_20261203/WAVE13_LIVE_REPORT_KO.md)

- Stress `m35_wave13_stress200_010324`는 200/200 정상, TP 90·FP 2·FN 60, P 97.83%·R 60.00%·F1 0.7438, 금지 발행 0·기준 URL 일치 49건으로 HARD PASS였다. 회귀 855 passed·34 subtests passed, SHADOW 312/312였다.
- Shadow `m3_wave13_shadow500_010859`는 500/500 정상, 589.562초(3,053.11건/시간), SHADOW 622/622였다. 두 실행 모두 limit=peak=2, WARP 16/16이며 검색은 각각 59/59·106/106 HTTP 200이었다.
- 비발행 무작위 30건에서 확정 미탐 5건으로 정답 상품 재현율은 39.48%(95% 구간 25.21–57.45%)였다. 공식 표시 표제 보존, 전작·장르 예시의 오발행, 댓글이 상품을 정확히 답한 글의 과차단이 남았다.

포트 `18899`로 포워딩한 기록은 Stress stderr 9행, Shadow stderr 10행이다. 래퍼/실제 PID는 런처·대시보드·expert 순으로 Stress `95560/156260 · 155128/62044 · 145188/91212`, Shadow `94700/153504 · 2612/68440 · 129856/69620`이며, 두 실행 모두 종료 후 잔여 PID·리스너가 0개였다. [Stress PROCESS](../../out/m3_wave13_20261203/PROCESS_m35_wave13_stress200_010324.json) · [Shadow PROCESS](../../out/m3_wave13_20261203/PROCESS_m3_wave13_shadow500_010859.json)

## 2026-12-03 Wave 12 신규 Shadow 500과 M4 결정

**M4 Frozen 200 단회 개봉은 NO-GO다.** 발행 80건 중 정답 54건·경계 9건·오발행 17건이었다. Strict Precision은 67.50% (95% Wilson 56.64–76.76%), Non-FP는 78.75% (68.58–86.29%)였다. Strict 상한도 필수 90%에 미달했다. Wave 11보다 발행이 16건 늘어난 가운데 정답은 5건, 오발행은 8건 늘었다. L1 직접 발행에서 9/33건, U2 승인에서 8/47건이 잘못 발행됐다. [Wave 12C 감사](../../out/m3_wave12_20261203/WAVE12_SHADOW500_AUDIT_KO.md) · [191건 판정 원장](../../out/m3_wave12_20261203/shadow500_wave12_audit_rows.json)

비발행 420건 중 무작위 30건을 판독해 미탐 5건을 확인했다. 정답 상품 재현율은 40.30% (26.35–56.95%)로 추정했다. U2 차단은 방어 7·과차단 6·미확정 4건, 댓글·추천·작가 규칙을 포함한 결정 차단은 16·6·7건이었다. 잘못 선택한 상품에는 같은 저자의 다른 책, 원작 대신 고른 팬픽, 구매 형태가 다른 판본이 있었다.

Stress 200 `m35_wave12_stress200_231430`은 200/200 정상, TP 90·FP 2·FN 60, P 97.83%, R 60.00%, F1 0.7438, 금지 발행 0으로 **HARD PASS**였다. Shadow `m3_wave12_shadow500_232201`은 500/500 정상, 722.625초에 2,490.92건/시간이었다. SHADOW는 각각 315/315·606/606, HTTP 한도/최대 2/2, WARP 16/16이었다. [라이브 보고서](../../out/m3_wave12_20261203/WAVE12_LIVE_REPORT_KO.md)

포트 18899에서 런처·대시보드·expert 래퍼/실제 PID는 Stress 72664/24600, 49896/112576, 35816/174720(stderr 9행 포워딩), Shadow 15796/25636, 168604/108772, 90780/168260(stderr 10행 포워딩)이었다. 독립 종료 확인에서 대상 PID와 리스너가 모두 0개였다. [Stress PROCESS](../../out/m3_wave12_20261203/PROCESS_m35_wave12_stress200_231430.json) · [Shadow PROCESS](../../out/m3_wave12_20261203/PROCESS_m3_wave12_shadow500_232201.json)

## 2026-12-03 Wave 11 v2 신규 Shadow 500과 M4 결정

**M4 Frozen 200 단회 개봉은 NO-GO다.** 신규 500건에서 발행한 64건을 전수 판독한 결과 정답 49건, 경계 6건, 오발행 9건이었다. Strict Precision 76.56%의 95% Wilson 구간은 64.87–85.25%로 상한도 필수 90%에 미달했다. 경계를 포함한 Non-FP는 85.94% (75.38–92.42%)였다. Wave 10과 정답은 같은 49건이었고 오발행은 4건에서 9건으로 늘었다. [Wave 11C 감사](../../out/m3_wave11_20261203/WAVE11_SHADOW500_AUDIT_KO.md) · [183건 판정 원장](../../out/m3_wave11_20261203/shadow500_wave11_audit_rows.json)

L1 직접 발행에서 3/24건, U2 승인에서 6/40건이 잘못 발행됐다. U2가 차단한 21건은 방어 9·과차단 5·미확정 7건, 댓글·추천 규칙을 포함한 U1 결정 규칙 24건은 17·4·3건이었다. 비발행 무작위 30건 중 7건이 확정 미탐이었고, 정답 상품 재현율 추정은 31.26% (20.99–46.05%)였다.

Stress 200 `m35_wave11_v2_stress200_214320`은 200/200 정상, TP 90·FP 2·FN 60, P 97.83%, R 60.00%, F1 0.7438, 금지 발행 0건으로 **HARD PASS**였다. Shadow `m3_wave11_shadow500_215050`은 500/500 정상, 598.219초, 3,008.93건/시간이었다. SHADOW 발송/종결은 각각 313/313·594/594, WARP 16/16, HTTP 한도와 최대 동시 요청 수는 모두 2였다. [라이브 보고서](../../out/m3_wave11_20261203/WAVE11_LIVE_REPORT_KO.md)

포트 18899에서 Stress의 런처·대시보드·expert 래퍼/실제 PID는 각각 55480/99892, 119492/96488, 125580/4228이었다(stderr 9행 포워딩). Shadow는 각각 80796/17608, 128780/102364, 87320/83136이었다(stderr 10행 포워딩). 두 실행 모두 종료 뒤 대상 PID와 리스너가 0개였다. [Stress PROCESS](../../out/m3_wave11_20261203/PROCESS_m35_wave11_v2_stress200_214320.json) · [Shadow PROCESS](../../out/m3_wave11_20261203/PROCESS_m3_wave11_shadow500_215050.json)

## 2026-12-03 Wave 10 v5 신규 Shadow 500과 M4 결정

**M4 Frozen 200 단회 개봉 NO-GO.** 발행 57건 전수에서 정답 49·경계 4·오발행 4건이었다. Strict 85.96% (95% Wilson 74.68–92.71%), Non-FP 92.98% (83.30–97.24%)다. Strict 점추정과 하한 모두 필수 90%와 선호 95%에 미달했다. L1/L2/T2 오발행은 3/0/1건이다. U2 승인 35건과 L1 신속 발행 22건에서 각각 2건이 잘못 발행됐다. [Wave 10C 감사](../../out/m3_wave10_20261203/WAVE10_SHADOW500_AUDIT_KO.md) · [137건 판정 원장](../../out/m3_wave10_20261203/shadow500_wave10_audit_rows.json)

공유 약어 차단 15건은 오발행 방어 4·정답 과차단 9·미확정 2건이었다. 댓글 단서 차단 20건은 15·3·2건, U2 차단 20건은 10·8·2건이다. 비발행 무작위 30건에서 확정 미탐 8건을 확인했다. 전체 양성률 추정은 34.23% (23.17–49.98%), 정답 상품 재현율 추정은 28.63% (19.61–42.30%)다.

Stress 200 `m35_wave10_v5_195345`는 TP 89·FP 2·FN 61, P 97.80%, R 59.33%, F1 0.7386, 금지 발행 0건으로 **NO-GO**다. 사용자는 필수 TP 90건에서 부족한 1건에 한해 동결 v5 Shadow 500 실측 1회를 조건부 승인했다. 회귀 648건·하위 테스트 34건 통과. Shadow `m3_wave10_shadow500_200609`는 500/500건, 576.593초, 3,121.79건/시간이며 100건 구간은 140.4 / 106.3 / 113.7 / 106.9 / 107.3초였다. [라이브 검증](../../out/m3_wave10_20261203/WAVE10_LIVE_REPORT_KO.md) · [회귀 결과](../../out/m3_wave10_20261203/WAVE10_V5_REGRESSION.txt)

포트 18899에서 Stress의 런처·대시보드·expert 래퍼/실제 PID는 각각 152268/188456, 112864/58352, 12020/37524였고 stderr 9행에서 포워딩을 확인했다. Shadow는 각각 58968/153696, 20364/56624, 43908/161980이며 stderr 10행에 기록됐다. SHADOW 발송/종결은 Stress 312/312, Shadow 600/600이며 봉인·연결은 각각 200/200·500/500이다. 둘 다 미종결 0, 오류 [], 한도=최대 2, WARP 16/16(HTTP 200 각각 55/55·82/82), 종료 후 잔여 PID와 리스너 0개였다. [Stress PROCESS](../../out/m3_stress200_20261202/PROCESS_m35_wave10_v5_195345.json) · [Stress PID·종료](../../out/m3_wave10_20261203/m35_wave10_v5_195345_CLEANUP.json) · [Shadow PROCESS](../../out/m3_wave10_20261203/PROCESS_m3_wave10_shadow500_200609.json) · [Shadow 원장·종료](../../out/m3_wave10_20261203/m3_wave10_shadow500_200609_HANDOFF.json)

## 2026-12-03 Wave 9 v2 신규 Shadow 500과 M4 결정

**M4 Frozen 200 단회 개봉 NO-GO.** Strict의 점추정과 95% Wilson 하한이 필수 90%·선호 95%에 못 미쳤다. 발행 85건 전수에서 정답 70·경계 6·오발행 9건이었다. Strict 82.35% (양측 95% Wilson 72.90–89.00%), Non-FP 89.41% (81.09–94.33%)다. L1/L2/T2 오발행은 7/1/1건, U2 승인 52건 중 4건, L1 신속 발행 33건 중 5건이었다. [Wave 9C 감사](../../out/m3_wave9_20261203/WAVE9_SHADOW500_AUDIT_KO.md) · [143건 판정 원장](../../out/m3_wave9_20261203/shadow500_wave9_audit_rows.json)

비발행 무작위 30건 중 미탐은 5건, 정답 상품 재현율 추정은 48.55% (32.67–66.38%)다. U2 차단에서 방어·과차단·미확정은 7/2/3건, 결정 규칙 차단에서는 17/2/3건이었다. 두 차단 집단은 1건 겹친다. 판매처 재연결 1건은 본문에서 소개한 작품과 다른 작가의 시리즈 상품으로 발행됐다. 이미지·짧은 본문 11건은 승인 6정답·2경계, 차단 1과차단·2미확정이었다.

Stress 200 `m35_wave9_v2_163302`는 TP 92·FP 2·FN 58, P 97.87%, R 61.33%, F1 0.7541, 금지 발행 0건으로 PASS다. 회귀 8개 스위트 571개와 하위 테스트 34개가 통과했다. 신규 Shadow `m3_wave9_shadow500_164049`는 500/500건을 624.0초에 처리했다(2,884.69건/시간). SHADOW 전송·종결은 각각 326/326·622/622, 봉인·연결은 200/200·500/500이었다. 두 실행 모두 open 0, errors [], limit=peak=2, 활성 샤드 16/16, WARP 검색 HTTP 200은 각각 55/55·95/95였다. [라이브 검증](../../out/m3_wave9_20261203/WAVE9_LIVE_REPORT_KO.md) · [v2 회귀](../../out/m3_wave9_20261203/WAVE9_V2_REGRESSION.txt) · [SHADOW 재판독](../../out/m3_wave9_20261203/m3_wave9_shadow500_164049_INDEPENDENT_READBACK.json)

포트 18899에서 런처·대시보드·expert_main 순으로 래퍼/실제 PID는 Stress 93028/125508 · 177836/58692 · 187876/174136, Shadow 182096/190832 · 69164/197500 · 184580/183956이었다. 포워딩은 각각 stderr 9행·10행이고 종료 기록에서 두 실행 모두 추적 PID·리스너가 0개였다. [Stress 실행](../../out/m3_stress200_20261202/PROCESS_m35_wave9_v2_163302.json) · [PID 계보](../../out/m3_wave9_20261203/m35_wave9_v2_163302_PROCESS_TREE.json) · [종료](../../out/m3_wave9_20261203/m35_wave9_v2_163302_CLEANUP.json) · [Stress stderr 9행](../../out/m3_stress200_20261202/m35_wave9_v2_163302_stderr.log#L9) · [Shadow 실행·종료](../../out/m3_wave9_20261203/PROCESS_m3_wave9_shadow500_164049.json) · [Shadow stderr 10행](../../out/m3_wave9_20261203/m3_wave9_shadow500_164049_stderr.log#L10)

## 2026-12-03 Wave 8 v3 신규 Shadow 500과 M4 결정

**M4 Frozen 200 단회 개봉 NO-GO.** Strict 점추정과 양측 95% Wilson 하한이 필수 90%와 선호 95%에 미달했다. 발행 72건 전수에서 확정 정답 57·경계 6·오발행 9건. Strict 79.17% (양측 95% Wilson 68.43–86.95%), Non-FP 87.50% (77.92–93.28%). Wave 7 대비 Strict는 9.47%p 올랐다. L1 신속 발행은 25정답·5경계·3FP(33건), U2 승인 발행은 32·1·6(39건)이었다. [Wave 8C 감사](../../out/m3_wave8_20261203/WAVE8_SHADOW500_AUDIT_KO.md) · [133건 판정 원장](../../out/m3_wave8_20261203/shadow500_wave8_audit_rows.json)

새 결정 규칙은 21건에서 오발행 12건을 막고 정답 5건을 과차단했다(미확정 4). U2 최종 차단은 15건 중 방어 9·과차단 2·미확정 4건이며, 이 중 1건은 U2 승인 뒤 상품 미검증 규칙이 보류한 글이다. 비발행 무작위 30건에서 확정 미탐 9건으로, 추정 재현율은 30.25% (21.52–43.40%)다. 다음 독립 검증에는 비교·곁가지 발행과 구체적 장면의 과차단을 함께 반영한다.

Stress 200 `m35_wave8_v3_145811`는 TP 90·FP 2·FN 60, P 97.83%, R 60.00%, F1 0.7438로 PASS다. 회귀 8개 스위트의 494개와 하위 테스트 34개가 통과했다. 신규 `m3_wave8_shadow500_150405`는 500/500건을 591.9초에 처리했다(3,040.86건/시간). SHADOW 전송·종결은 Stress 318/318, Shadow 614/614, 봉인·연결은 200/200·500/500이다. 각각 open 0, errors [], limit=peak=2, WARP 헬스 16/16, 실제 검색 HTTP 200은 55/55·127/127이었다. [Wave 8B 라이브 검증](../../out/m3_wave8_20261203/WAVE8_LIVE_REPORT_KO.md) · [Shadow 원장·전송 재조회](../../out/m3_wave8_20261203/m3_wave8_shadow500_150405_INDEPENDENT_READBACK.json)

대시보드 포트 18899. 실행기·대시보드·expert_main의 래퍼/실제 PID는 Stress 198040/133052 · 82520/90668 · 119064/182784, Shadow 177500/180116 · 124272/130920 · 101244/63892다. 포워딩은 각 stderr 9행·10행, 종료 후 추적 PID·리스너는 두 실행 모두 0개였다. [Stress 실행 기록](../../out/m3_stress200_20261202/PROCESS_m35_wave8_v3_145811.json) · [Stress PID 계보](../../out/m3_wave8_20261203/m35_wave8_v3_145811_PROCESS_TREE.json) · [Stress 종료 조회](../../out/m3_wave8_20261203/m35_wave8_v3_145811_CLEANUP.json) · [Shadow 실행·종료](../../out/m3_wave8_20261203/PROCESS_m3_wave8_shadow500_150405.json) · [Stress stderr 9행](../../out/m3_stress200_20261202/m35_wave8_v3_145811_stderr.log#L9) · [Shadow stderr 10행](../../out/m3_wave8_20261203/m3_wave8_shadow500_150405_stderr.log#L10)

## 2026-12-03 Wave 7 v3 신규 Shadow 500, 원장 지연 해소, M4 결정

**M4 Frozen 200 단회 개봉은 NO-GO다.** 신규 미노출 500건의 발행 66건을 전수 판독해 정답 46건, 경계 8건, 오발행 12건을 확인했다. Strict Precision은 **69.70%**(양측 95% Wilson 57.78–79.45%), Non-FP Precision은 **81.82%**(70.85–89.28%)다. L1/L2/T2에서 각각 9/2/1건이 오발행됐다. U2를 생략한 L1 24건에도 작가 소문과 글쓴이 자신의 경험이 1건씩 섞였다. U2 차단 21건은 방어 10건, 과차단 7건, 귀속 미확정 4건이었다. 비발행 무작위 30건에서 확정 미탐 5건을 확인해 추정한 상품 재현율은 37.30%(23.39–55.53%)다. [Wave 7C 전수 감사](../../out/m3_wave7_20261203/WAVE7_SHADOW500_AUDIT_KO.md) · [113건 판정 원장](../../out/m3_wave7_20261203/shadow500_wave7_audit_rows.json)

8개 회귀 스위트에서 테스트 369개·하위 테스트 34개가 통과했다. Stress 200 `m35_wave7_v3_130525`는 TP 93 / FP 4 / FN 57, P 95.88%, R 62.00%, F1 0.7530으로 PASS다. SHADOW 316/316, 봉인·연결 200/200이었다. 신규 `m3_wave7_shadow500_131232`는 500건을 전부 저장했고 SHADOW 612/612, 봉인·연결 500/500이었다. 두 실행 모두 open 0, errors [], limit=peak=2다. 신규 처리량은 3,092.78건/시간이며 마지막 100건의 원장 연결 시간은 Wave 6의 348.8초에서 113.4초로 줄었다. [Wave 7B 라이브 검증](../../out/m3_wave7_20261203/WAVE7_LIVE_REPORT_KO.md)

두 실행은 포트 18899로 포워딩했다. 실행기·대시보드·expert_main의 래퍼/실제 PID는 Stress가 153556/162952 · 134320/84044 · 171964/119612, Shadow가 101900/92960 · 93400/23324 · 65472/74904였다. 양쪽 모두 종료 검사에서 추적 PID와 리스너 잔여가 0이었다. [Stress 실행 기록](../../out/m3_stress200_20261202/PROCESS_m35_wave7_v3_130525.json) · [Shadow 실행·종료 검사](../../out/m3_wave7_20261203/PROCESS_m3_wave7_shadow500_131232.json) · [Stress stderr 9행](../../out/m3_stress200_20261202/m35_wave7_v3_130525_stderr.log#L9) · [Shadow stderr 10행](../../out/m3_wave7_20261203/m3_wave7_shadow500_131232_stderr.log#L10)

작가·커뮤니티 호칭, 댓글 추천, 다른 매체와 행사 상품을 구별하고 공유 약어의 경쟁작을 공식 상품과 대조한 후 새 미노출 표본에서 Strict 점추정과 하한을 다시 평가한다. 필수선은 90%, 선호선은 95%다.

## 2026-12-03 Wave 6 v3 신규 Shadow 500과 M4 결정

**M4 Frozen 200 개봉 NO-GO.** 신규 미노출 500건의 발행 71건을 전수 판독해 정답 50건, 경계 7건, 오발행 14건을 확인했다. Strict Precision은 **70.42%**(양측 95% Wilson 58.98–79.77%), Non-FP Precision은 **80.28%**(69.58–87.87%)였다. 이전 미노출 1,000건보다 각각 7.94%p, 6.27%p 낮았다. L1/L2/T2 오발행은 13/0/1건이다. 비발행 무작위 30건에서 미탐 7건을 확인해 추정한 상품 회수율은 31.23%(21.22–45.21%)다. U2 차단 14건은 오발행 방어 9건, 정답 과차단 1건, 귀속 미확정 4건이었다. [71건 전수 감사](../../out/m3_shadow500_wave6_20261203/WAVE6_SHADOW500_AUDIT_KO.md) · [판정 원장](../../out/m3_shadow500_wave6_20261203/shadow500_audit_rows.json)

6개 통합 회귀에서 274개 테스트·23개 하위 테스트가 통과했다. Stress 200 `m35_wave6_v3_105351`은 TP 91, FP 3, FN 59, P 96.81%, R 60.67%, F1 0.7459로 PASS였다. SHADOW 291/291, sealed=linked=200, limit=peak=2였다. 신규 `m3_shadow500_wave6_110001`은 500건을 모두 저장했고 SHADOW 606/606, sealed=linked=500, limit=peak=2였다. 두 실행 모두 open 0, errors []였다. 처리량은 1,656.84건/시간으로 이전 전체 평균의 2.08배였지만 신규 마지막 100건에는 348.763초가 걸렸다. [라이브 검증](../../out/m3_shadow500_wave6_20261203/WAVE6_LIVE_REPORT_KO.md)

두 실행 모두 포트 18899로 포워딩했다. 실행기·대시보드·expert_main의 래퍼/실제 PID는 Stress가 170652/139904·102828/44724·128440/7172, Shadow가 97920/200160·204684/115184·167380/179868이었다. 각 실행 종료 후 해당 PID와 리스너 잔여는 0개다. [Stress 포워딩 9행](../../out/m3_stress200_20261202/m35_wave6_v3_105351_stderr.log#L9) · [Shadow 포워딩 10행](../../out/m3_shadow500_wave6_20261203/m3_shadow500_wave6_110001_stderr.log#L10)

개봉 전에는 L1의 공유 약어를 저자와 인물로 교차 확인하고 비교작·팬아트·광고의 역할 및 플랫폼별 상품 귀속을 검증해야 한다. 새 독립 발행군에서 Strict 90% 필수선과 95% 선호선을 다시 평가한다. [71건 전수 감사](../../out/m3_shadow500_wave6_20261203/WAVE6_SHADOW500_AUDIT_KO.md)

## 2026-12-02 M3 독립 Shadow 1,000건

**성능·비용·무결성 GO, M4 Frozen 200 개봉 NO-GO.** `m3_shadow1000_192627`에서 1,000건을 종결했고 171건을 발행했다. 발행 전수의 독립 판독 결과는 확정 TP 134건, 경계 14건, 확정 FP 23건이다. Strict 134/171, **78.36%**(95% Wilson 71.60–83.87%), Non-FP 148/171, **86.55%**(80.63–90.87%)다. L1/L2/T2 오발행은 19/2/2건이었다. 비발행 50건 중 미탐 4건에서 추정한 올바른 상품 회수율은 64.02%(44.79–79.22%)다. [독립 감사](../../out/m3_shadow1000_20261202/M3_SHADOW1000_AUDIT_KO.md) · [감사 원장 221건](../../out/m3_shadow1000_20261202/shadow1000_audit_rows.json)

SHADOW 1,178/1,178, open 0, errors [], sealed=linked=1,000, limit=peak=2였다. 실패·우회는 0건이었다. 엔진 중앙값/p95 8.90초/27.01초, 처리량 796.04건/시간이다. 18899의 런처 래퍼/실제 PID 77608/75568, 대시보드 41320/98932, expert_main 152112/22988를 사용했다. 포워딩 기록과 종료 후 대상 PID·리스너 해제를 확인했다. [실행 보고서](../../out/m3_shadow1000_20261202/M3_SHADOW1000_REPORT_KO.md) · [PROCESS](../../out/m3_shadow1000_20261202/PROCESS_m3_shadow1000_192627.json) · [포워딩 stderr 10행](../../out/m3_shadow1000_20261202/m3_shadow1000_192627_stderr.log#L10)

작가의 전작, 추천 댓글, 공유 약어가 글의 주대상과 혼동되는 문제를 먼저 수정하고 새 미노출 표본에서 정밀도를 확인한다. 104,502건 전량 실행 전에는 누적 JSON 재기록 비용과 재시작 시 원장·결과 일치를 검증한다. [독립 감사](../../out/m3_shadow1000_20261202/M3_SHADOW1000_AUDIT_KO.md)

## 2026-12-02 Wave 5 Stress 200

**필수 게이트 PASS.** `m35_wave5_181935` 첫 런에서 99건을 발행해 Audited TP 94 / FP 5 / FN 56, 정밀도 94.95%, 재현율 62.67%, F1 0.7550을 기록했다. Wave 4 v2 대비 신규 TP 7건, 상실 TP 2건으로 정답이 5건 늘었다. 당시 새로 맞혔던 9건 중 7건을 보존했고, 당시 잃은 9건 중 7건을 회수했다. 팬픽 오연결과 댓글 단독 약어 FP는 해소됐으나 신규 FP 3건이 생겼다. 선호 목표 정밀도 95%, F1 0.76은 미달이다. [Wave 5 보고서](../../out/m3_stress200_20261202/WAVE5_STRESS200_REPORT_KO.md) · [채점](../../out/m3_stress200_20261202/m35_wave5_181935_EVAL.json)

5개 회귀 스위트 191건·하위 검사 23건이 통과했다. 게시물 병렬도 12/12, 실제 HTTP 290회 limit/peak 2/2, 금지발행·게시물 실패·계약 우회 0건, 독립 SHADOW 오류·open 0건, sealed=linked=200이다. 18899의 대시보드 래퍼/서비스 PID는 70680/176852, expert_main 래퍼/실제 PID는 99848/75044다. 포워딩과 종료 후 리스너·PID 해제를 확인했다. Wave 5 종료 당시 다음 단계였던 독립 운영 표본 1,000건 Shadow는 위 M3 감사에서 마감했다. M4 Frozen 200은 미개봉이다. [실행 기록](../../out/m3_stress200_20261202/PROCESS_m35_wave5_181935.json) · [포워딩 9행](../../out/m3_stress200_20261202/m35_wave5_181935_stderr.log#L9)

## 2026-12-02 Wave 4 통합 Stress 200

**운영 게이트 NO-GO.** 보강 후 `m35_wave4_v2_174352`가 200건 중 93건을 발행했다. Audited는 TP 89 / FP 4 / FN 61, 정밀도 95.70%, 재현율 59.33%, F1 0.7325다. 필수 재현율 60%까지 TP 1건이 부족하다. Track B v2에서 보류했던 9건을 맞혔지만 기존 정답 9건을 잃었다. 정답 제목과 참조 URL이 함께 일치한 글은 45건에서 44건이 됐다. [최종 보고서](../../out/m3_stress200_20261202/WAVE4_STRESS200_REPORT_KO.md) · [채점](../../out/m3_stress200_20261202/m35_wave4_v2_174352_EVAL.json)

5개 회귀 스위트에서 보강 후 181건과 하위 검사 23건이 통과했다. v2의 병렬도는 12/12, 전송기는 301회 모두 limit=2, peak=2였다. 글 실패·금지발행·계약 우회 0건, SHADOW 오류·미종결 0건, 봉인·연결 200/200이었다. 포트 18899 대시보드 래퍼/서비스 PID는 152540/84204, expert_main 래퍼/실제 PID는 51452/179080이었다. stderr 포워딩과 종료 후 PID·리스너 해제를 확인했다. [실행 기록](../../out/m3_stress200_20261202/PROCESS_m35_wave4_v2_174352.json) · [포워딩 9행](../../out/m3_stress200_20261202/m35_wave4_v2_174352_stderr.log#L9)

Wave 4 당시에는 독립 운영 표본 1,000건 준비와 상품 ID·원작·파생작의 혼동 검수를 다음 단계로 정했다. 이후 실행과 감사 결과는 위 M3 항목에 기록했다.

## 2026-12-02 Track A·B 공식 카탈로그 통합 검증

**Track B NO-GO.** 공식 상품 643,112개와 WARP 16샤드를 연결한 최종 실행은 Audited TP 89, FP 3, FN 61, 정밀도 96.74%, 재현율 59.33%, F1 0.7355였다. Track A 최종은 TP 83, FP 1, FN 67, 정밀도 98.81%, 재현율 55.33%, F1 0.7094였다. Track B는 정답 발행 1건이 더 필요해 승격을 보류한다. 회귀 5개 스위트는 147개 테스트와 23개 하위 검사를 통과했다. [Track B 통합 보고서](../../out/m3_stress200_20261202/TRACK_B_STRESS200_REPORT_KO.md) · [Track A 검증](../../out/m3_stress200_20261202/TRACK_A_STABLE_REPORT_KO.md)

Track A와 Track B v2는 모두 병렬도 12, 실제 LLM 전송 상한/최고 2/2, 게시물 실패·감사 금지발행·계약 우회 0건, SHADOW 오류 0·미종결 0·봉인/연결 200건이었다. 18899에서 확인한 대시보드 런처/서비스와 expert 런처/실제 PID는 Track A 140104/101748·64796/193984, Track B v2 23656/171908·17640/6668이다. 두 실행의 포워딩과 종료 후 포트 해제를 확인했다. [Track A stderr 9행](../../out/m3_stress200_20261202/m3_stable_v3_134856_stderr.log#L9) · [v2 stderr 9행](../../out/m3_stress200_20261202/m35_trackb_v2_144710_stderr.log#L9) · [v2 PROCESS](../../out/m3_stress200_20261202/PROCESS_m35_trackb_v2_144710.json)

다음 검증은 재현율 70%에 필요한 TP 105/150, 별도 운영 표본 1,000건 Shadow, 규칙 동결 후 Frozen 200 단회 개봉이다.

## 2026-12-02 M3.5 운영 엔진 Stress 200

**품질 게이트 NO-GO.** 최종 v2에서 200건 중 83건을 발행했다. Audited 기준 TP 73, FP 10, FN 77, 정밀도 87.95%, 재현율 48.67%, F1 0.6266이다. 재현율 60%까지 정답 발행 17건이 부족하다. 정답이 최종 후보에 없던 미탐 45건 중 35건은 카탈로그 원제에서도 찾지 못했다. M3 기존 운영 기준선은 TP 79, FP 6, 재현율 52.67%였다.

지정 금지발행·계약 우회·실행 실패는 모두 0건이었다. SHADOW 원장에서 200건의 봉인·연결을 확인했고 네 holdout 분할과 카탈로그 출처의 교집합도 0건이었다. `hybrid-m3`는 옵트인 상태로 두고 이 시점에는 재현율 목표를 미완료로 기록했다. [Stress 200 보고서](../../out/m3_stress200_20261202/M3_5_STRESS200_REPORT_KO.md) · [v2 실행 기록](../../out/m3_stress200_20261202/PROCESS_m35_recall_v2_121308.json)

## 기존 80건 검증 이력

아래 80건 검증의 기준일은 **2026-10-15**다. 날짜가 붙은 보고서는 그 시점의 실행·소스·근거를 남긴 기록이다.

기준일 이후에 2026-10-16 가독성 정리(CLI 선언·Slang DB 화면 변환 분리)와 2026-11-16 문서·한국어 문구 정리가 있었다. 두 작업 모두 판정 동작을 바꾸지 않는 정리라서 아래 판정과 수치는 그대로다. 2026-11-16에는 LLM 프롬프트와 전문가 요약에 남아 있던 인코딩 손상 문구도 복원했고, 모델 입력이 바뀌었으므로 같은 80건을 다시 실행했다(`20261116_225916_249813`). 80건 모두 실패 없이 끝났고, 공개 제목은 기준 실행보다 2건 적은 8건이었다. 두 건의 원인과 나머지 수치는 [검증 결과](VERIFICATION_RESULTS.md#2026-11-16-복원-프롬프트-80건-검증-실행)에 있다. 2026-11-17에는 그중 `11718075`(죽깨수)를 막은 J11 제목 드리프트 오판을 고쳤다. J11이 첫 음절 약칭과 띄어쓰기만 다른 제목 표기를 같은 작품으로 보게 했고, 관련 10건을 다시 실행해 이 글이 다시 공개되는 것을 확인했다([J11 수정 확인](VERIFICATION_RESULTS.md#2026-11-17-j11-제목-드리프트-판정-수정-확인)). 같은 날 confidence 라벨 해석을 `domain/confidence.py` 하나로 모으면서, Verifier의 대문자 라벨이 Arbiter에 늘 0.50으로 전달되던 문제와 Arbiter의 Max 누락을 고쳤다. 같은 80건을 수정 전후로 돌렸고, 결과 변화는 앞 단계 LLM 출력 변동과 구분되지 않았다([라벨 통일 전후 비교](VERIFICATION_RESULTS.md#2026-11-17-confidence-라벨-해석-통일-전후-80건-비교)). 11-19에는 라벨을 대소문자 그대로 비교하던 111곳도 공용 함수(`confidence_is`·`confidence_at_least`)로 바꿨다. 그 결과 Verifier가 High로 확인한 제목이 낮은 점수를 받던 문제와 Verifier가 Low일 때 불확실성 요인이 빠지던 문제가 고쳐졌다. 같은 80건을 수정 전후로 돌렸고, 결과 변화는 같은 코드를 두 번 돌렸을 때의 변동보다 크지 않았다([2단계 전후 비교](VERIFICATION_RESULTS.md#2026-11-19-confidence-라벨-직접-비교-교체-전후-80건-비교)). 아래 판정과 수치는 손상된 문구로 실행한 기준일 당시의 결과다.

11-19에 시작한 3단계에서는 작품 식별의 판단 등급, 근거 종류, 공개 상태를 별도 필드에 기록했다. 같은 80건의 전후 실행은 모두 완료 게이트 `GO`였고, 공개 제목은 10건에서 9건으로 바뀌었다. [3단계 전후 비교](VERIFICATION_RESULTS.md#2026-11-19-작품-식별의-판단-등급근거공개-상태-전후-80건-비교)

11-20의 4단계는 같은 80건의 원문과 기존 라벨을 대조했다. 사람 정답은 0건이다. 보완을 반영한 등급은 High 12·Medium 1·Low 0이고, 세 등급의 실제 정확도는 `NOT_ESTIMABLE`이다. [등급별 표본과 대조 결과](VERIFICATION_RESULTS.md#2026-11-20-기존-80건의-정답-라벨과-등급별-표본)

2026-12-01~02에는 `M2.5+` 외과적 업그레이드(Stress 200 Audited `P=96.20%, R=50.67%, F1=0.6638, audit_22=9/9`, 비용 `before` 대비 입력 토큰 `-98.08%`)를 완료한 뒤, 이를 **`M3` 옵트인 프로덕션 엔진(`src/llm_batch/hybrid_m3/`, `--pipeline-engine hybrid-m3|hybrid-m3-fast`)**으로 운영 코드에 이식했다. 기본 엔진은 기존 `agentic`으로 유지되며, 16건 경계·개명·충돌·T2 표본의 `expert_main.py --parallel 12 --decision-call-ledger SHADOW` 라이브 검증(`run_id=20261202_113609_534706`, 대시보드 포트 `18897`, `completed=16/16, failed=0, ledger errors=[], TP=6, FP=0`)을 통과했다. [M3 검증 결과](VERIFICATION_RESULTS.md#2026-12-02-m3-hybrid-파이프라인---pipeline-engine-hybrid-m3-운영-이식-및---parallel-12-라이브-검증)

## 완료 판정

사용자가 요청한 “R5 실패 원인을 해결하고 현재 80건으로 가능한 검증을 마무리”하는 범위는 **CURRENT80_SCOPED_VALIDATION_COMPLETE**로 판정했고 네이티브 Goal도 `complete`다. P0–P4의 기본 프로젝트 통합, 대시보드·실행 설정·문맥 진단 개선, 현재 자료로 할 수 있는 후속 개발 검증을 마쳤다.

| 범위 | 확인한 결과 | 결과를 읽는 범위 |
| --- | --- | --- |
| 저장된 80건 | result·checkpoint·review packet이 80/80건 있다. Opus와 Sol이 각각 80행을 검토했고 검토 결과를 각 행과 연결했다. | 전체 의미 품질은 `REVIEW` |
| 자료 준비·DEV | 원문·검색·후보·리뷰를 연결하고, 개발용 후보 회수 결과 48건을 독립적으로 다시 계산했다. | 학습이나 독립 성능 평가가 아니다. |
| R5 비교 | 혼합 매체·후보 관계·상태 경계를 수리하고, 같은 설정으로 두 번 실행(A/A)해 두 실행 모두 끝까지 마쳤다. | 실행 간 변동을 확인한 것이며 A/B 개선율이 아니다. |
| 최종 제품 회귀 | 398개 통과, 실패·오류 0개. 저장에 실패한 사례를 native→main→WAL 경로로 재생했다. | 지정한 시험 파일 10개의 범위이며 저장소 전체 통과가 아니다. |
| 64번 실측 | source475에서 작품·공식 URL 검토 결과가 `ACCEPT/Strong`이다. | 해당 원문·소스 1건의 판단 |
| 55번 최종 실측 | source483에서 작품과 관련 없는 글로 판정했다(`context_only/none/HOLD`). 공식 제목·URL 쌍은 null, 공개는 false이며 검토 결과는 `ACCEPT/Strong`이다. | 해당 원문 1건의 저장 상태 확인 |
| 대시보드 | 진행 완료·이력·실행 설정·호출 원장 표시를 확인했고, 이전 current 실행을 조회하지 못하던 문제를 고쳤다. | 최근 current 실행 24개의 보존은 서버 메모리 안에서만 유지된다. |

최종 55번 실행(`20261015_005606_489420`)은 요청 병렬도 12, 실제 병렬도 1이었고 대시보드와 저부하 프로필을 켠 상태에서 1/1건을 처리한 뒤 exit 0으로 끝났다. 호출 원장에는 호출 5회, 85,175토큰이 기록됐다. 이 실행에서는 검색·후보 기록이 0건이어서 **새 proposal/delta 분기가 실제로 낸 효과는 `NOT_OBSERVED`**다. 이 수리의 근거는 앞선 실패 자료로 제품 전체 경로를 재생한 결과와 회귀시험이다.

A/A 비교의 BEFORE·AFTER 실행은 각각 호출 39회·45회, 682,095토큰·737,254토큰을 썼다. 공개 결정과 공식 제목·URL 쌍은 차이가 없었지만 분류·제목 상태와 결과 SHA는 달랐다. 이 결과를 정답률이나 비용 개선율, 전체 결과가 같다는 근거로 읽지 않는다. 여러 소스 버전에서 일부 행만 실측한 결과를, 최신 소스 하나로 80건 전체를 다시 실행한 결과처럼 합치지도 않는다.

## 남은 작업과 조건

| 항목 | 현재 상태와 다음 조건 |
| --- | --- |
| 기존 확대시험 5개 실패 | 수리 전 helper로도 같은 실패가 나는 것을 확인했다. 14번은 판본 계약과 시험 기대값의 차이, 35번은 보조 helper의 전언 경계 누락, 외부 ID 3개는 계약 문제이며 모두 후속 과제로 남긴다. 전체 회귀 통과로 표시하지 않는다. |
| 35번 전언 경계 | 보조 helper의 누락은 아직 고치지 않았다. 원래 80건의 해당 행에서는 재현되지 않았고, 현재의 제목 가설 차단은 그대로 동작했다. |
| 새 분기 실측 | 저장 실패 재생은 통과했지만, 새 proposal/delta와 일부 fanfic guard가 실제 결과를 바꿨는지는 아직 관찰하지 못했다. |
| R2–R4 독립 평가 | 별도 corpus, 재사용할 근거, 학습에 쓰지 않은 holdout이 없다. 자료 권리는 `UNKNOWN`이고 학습 실행은 0회다. 정식 TRAIN/CAL/FROZEN 평가와 일반화 성능 확인은 자료가 갖춰질 때까지 보류한다. |
| R6 의미 품질 | 기술적 실행, 예산, 원본과의 연결은 확인했다. 원본 이미지 픽셀을 직접 확인하지 못해 `HOLD/Medium`을 유지한다. |
| 최신 Opus 검토 | 기존 Opus·Sol의 80행 평가와 Opus의 A/A 검토는 보존했다. 최종 55번 소스에 대한 최신 Opus 검토는 전달 오류로 하지 못했다. 문서 정리 때의 협업 검토는 이와 별개다. |
| 운영 전환 | R7 production 전환은 보류한다. 정식 KPI는 `NOT_ESTIMABLE`, 전체 의미 게이트는 `REVIEW`다. |

## 근거를 찾는 곳

Git에 포함된 요구사항과 절차는 [개발 계획](EXPERT_DASHBOARD_DEVELOPMENT_PLAN_20261010_KO.md), [구현 기록](EXPERT_DASHBOARD_IMPLEMENTATION_20261010_KO.md), [검증 이력](VERIFICATION_RESULTS.md), [체크리스트](CHECKLIST.md)에서 확인한다. 과거 기록에 남은 미시작·blocked 표기는 그때의 상태이며 이 문서의 완료 판정을 대신하지 않는다.

아래 실행 원본은 로컬에 보존한 자료다. Git checkout에는 `out/`·`logs/` 전체가 들어 있지 않다.

| 자료 | 로컬 경로 |
| --- | --- |
| 최종 보고서·종합 기록 | `out/r5_resolution_20261014_v2/REPORT_KO.md`, `FINAL_RECEIPT.json` |
| 최종 소스 고정 기록 | 같은 폴더의 `source_frozen_final55_v4.json` — 파일 483개, SHA `72061eda79cbe14827a3e0b5f0f3c32111705a0fe5843a1a8b8a33552b1045fa` |
| 최종 제품 시험·재생 | 같은 폴더의 `row55_state_fix/final55_v3_followup/` |
| 최종 실측·독립 Sol 검토 | 같은 폴더의 `final55_v4_readback.json`, `actual_review_sol/FINAL55_V4_KO.md` |
| UI·기존 5개 실패 | 같은 폴더의 `dashboard_final55_v4_UI_RECEIPT.json`, `finalization/broad5_triage_v1/TRIAGE_KO.md` |
| Goal 완료 응답 | 같은 폴더의 `finalization/goal_completion.json` |

정리 전 README·목표·전문가 설명은 로컬 `docs/devs/archive/20261015/`에 보존하며 Git에는 넣지 않는다. 문서·커밋 정리 내역은 [정리 기록](DOCS_GIT_CLEANUP_20261015_KO.md)에 있다.
