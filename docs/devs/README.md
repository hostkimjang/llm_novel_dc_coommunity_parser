# 개발 문서 안내

설치와 기본 사용법은 [루트 README](../../README.md), 전문가 역할과 실행 옵션은 [전문가 실행 안내](../../expert_readme.md)를 참고하세요. 이 문서는 구조·설정·기능별 기술 문서의 색인입니다.

## 구조와 실행

| 주제 | 문서 |
| --- | --- |
| 시스템 구조 | [아키텍처](../ARCHITECTURE.md) |
| 소스 패키지 경계 | [소스 구조](SOURCE_LAYOUT_KO.md) |
| 전문가 실행 | [전문가 실행 안내](../../expert_readme.md) |
| 검색·fetch 서비스 | [검색·WARP 운영 안내](../warp_sharding.md) |
| 검색 경로·엔진 상태·검색 코어 업그레이드 | [검색 스택 구조와 운영](../search_stack.md) |
| 대시보드 테마·서버·자산 | [대시보드 디자인과 운영](EXPERT_DASHBOARD_DESIGN_KO.md) |

## 기능별 문서

| 주제 | 문서 |
| --- | --- |
| 실행 설정·호출 계측 | [저부하 비교 계측](PAIRED_LOW_LOAD_MEASUREMENT_20261010_KO.md) |
| 자동 복구 | [native 복구 연결](NATIVE_RECOVERY_AUTOMATION_20261010_KO.md) · [복구 실행](BOUNDED_RECOVERY_EXECUTION_20261010_KO.md) |
| 후보 회수 | [후보 회수 기록](CANDIDATE_RETRIEVAL_SHADOW_20261010_KO.md) |
| 후보 재정렬·교정 | [재정렬과 교정](CANDIDATE_RERANKER_SHADOW_20261010_KO.md) · [inference 연결](R4_ACTUAL_BRIDGE_20261010_KO.md) |
| 커뮤니티 지식 | [읽기 전용 지식 연결](COMMUNITY_KNOWLEDGE_READ_ONLY_20261010_KO.md) |
| 분석 결과 검토 방법 | [스캔 결과 리뷰 안내](SCAN_RESULT_REVIEW_GUIDE.md) |
| 검색 경로 선택과 브라우저 차단 처리 | [공용 solverkit 설정과 진단](BROWSER_SEARCH_SOLVER_KO.md) |

## 문서 작성

기능·입출력·옵션이 바뀌면 해당 기술 문서를 함께 갱신합니다. README에는 프로젝트 소개와 사용법, 설정과 기술 문서 안내를 담습니다. 문서와 코드의 한국어 용어는 [한국어 표기 기준](SOURCE_LAYOUT_KO.md#한국어-표기-기준)을 따릅니다.
