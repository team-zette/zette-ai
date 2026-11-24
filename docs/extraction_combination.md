# 규칙 후보와 Gemini 결과 결합

이 문서는 원문 위치가 연결된 규칙 날짜 후보와 Gemini 중간 결과를 결합하는 현재
구현 경계를 설명한다. 프롬프트 문구는
[Gemini 추출 프롬프트](extraction_prompt.md)가 관리하고, 성공·실패 봉투는
[성공 계약](success_result_contract.md)과 [실패 계약](failure_result_contract.md)이
관리한다.

현재 분석 구현 버전은 `0.2.0-dev.1`이다. 프롬프트 `v1`, 전처리 버전과 계약
`0.1.1`, 결과 스키마 `1.0.0`은 변경하지 않는다.

## 처리 경계

```text
파서/OCR 공통 문서
  → 전처리 ON/OFF 입력 어댑터
  → 원문 위치가 연결된 날짜 후보 + Gemini용 문단
  → Gemini 중간 JSON
  → review-first 결합
  → 스키마·의미·원문·날짜 후보·필드 일관성 검증
  → 기존 여섯 필드 결과
```

| 책임 | 구현 |
|---|---|
| 문서 완전성, 전처리 전환, 원문 위치와 후보 연결 | `extraction/input_adapter.py` |
| 날짜 후보 탐색·정규화 | `extraction/date_rules.py` |
| Gemini 호출과 중간 JSON 파싱 | `ai/gemini_extractor.py` |
| strict 정규화와 review-first 결합 | `ai/extraction_normalizer.py`, `ai/extraction_merger.py` |
| 원문·후보·필드 일관성 검증 | `ai/extraction_validator.py` |
| A/B/C 재생과 live provider 경계 | `evaluation/pipeline_runner.py` |

입력 어댑터는 모델 입력 배열의 `input_index`와 원문의 `source_location`을 분리한다.
같은 후보가 여러 청크에 나타나면 원본 참조·원문 범위·정규화값이 모두 같은 경우에만
합치고 `input_indices`와 내부 발생 기록을 보존한다. 다른 원문 위치의 같은 날짜는
별도 후보다.

`document_complete=false`, deferred 범위, 복원 불가능한 인용이나 위치는 전체 문서의
`not_found`로 바꾸지 않는다. 실제 원인에 따라 파싱·OCR·전처리·시간초과 실패로
전달한다. 연속 원문 인용과 유효한 위치를 복원한 결과만 성공 검증으로 넘긴다.

## 결합 정책

기존 `normalize_extraction()`과 grounding 검증의 기본 정책은 `STRICT`다.
`merge_extraction()`만 `REVIEW_FIRST`를 사용한다. 따라서 기존 호출자가 열린 날짜
경계나 후보 불일치를 새로 허용하지 않는다.

| 입력 상황 | 결합 결과 |
|---|---|
| 규칙 후보와 Gemini 값·근거가 일치 | 규칙의 날짜 구성요소와 Gemini의 업무 문맥을 결합한다. |
| 규칙 후보가 없지만 Gemini 값이 원문에 직접 존재 | 값을 유지하고 `normalization_uncertain`으로 독립 정규화 부재를 표시한다. |
| 같은 원문 표현의 규칙/Gemini 정규화가 다름 | 어느 값도 선택하지 않고 `ambiguous`와 `normalization_uncertain`으로 남긴다. |
| 관련 원문은 있지만 Gemini 날짜값을 확인할 수 없음 | 날짜 필드는 `insufficient_evidence/null`, 실행사항 기한은 `due_date=null`로 남긴다. |
| 같은 의무의 서로 다른 원문 근거에 의미상 다른 날짜가 있음 | canonical ISO 기준으로 고유한 값만 `conflict_values`에 두고 `conflict`로 표시한다. |
| 다른 차수·목적·행동의 날짜 | 같은 충돌로 합치지 않는다. |
| Gemini 값이나 인용이 원문에 없음 | 검토 표시를 붙인 성공값으로 복구하지 않고 출력 검증 실패로 처리한다. |
| 필드가 비어 있음 | 완전한 문서에서만 `not_found`를 생성한다. |

최종 마감과 실행사항 기한에서는 규칙의 `open_ended` 종료 경계를 Gemini의 정확한
마감 문맥과 review-first로 대응할 수 있다. 이 변환은 `periods`와 STRICT 경로에는
적용하지 않는다. 시간대 이름은 원문에 동일 이름 또는 명시 alias가 있을 때만
인정하고, 숫자 오프셋만으로 EST·PST·Asia/Seoul을 추론하지 않는다. 상대기한은
사건·수량·단위·경계를 모두 대조하며 실제 날짜나 영업일을 계산하지 않는다.

## 결과와 내부 추적의 분리

`merge_extraction()`은 `HybridMergeResult`를 반환한다.

- `result`: 기존 `analysis_result.fields`와 같은 사용자 결과다.
- `merge_trace`: 후보 ID, Gemini 전 값, 규칙 값, 최종 값·상태, 근거 위치와 결정
  코드를 담는 평가용 내부 기록이다.

결정 코드는 다음과 같다.

| 코드 | 의미 |
|---|---|
| `RULE_GEMINI_AGREEMENT` | 규칙 후보와 Gemini 값이 일치함 |
| `GEMINI_CONTEXT_SELECTION` | 날짜 규칙 대상이 아닌 필드의 Gemini 문맥 분류를 유지함 |
| `GEMINI_ONLY_DIRECT_EVIDENCE` | 규칙 후보 없이 직접 원문 근거로 값을 유지함 |
| `NO_EXTRACTED_VALUE` | 완전한 문서에서 해당 값을 찾지 못함 |
| `NORMALIZATION_UNRESOLVED` | 값이나 정규화를 확정하지 않음 |
| `SOURCE_CONFLICT` | 같은 의무의 서로 다른 원문 근거가 실제로 충돌함 |

`merge_trace`, 전체 후보와 Gemini 응답 전문은 성공 결과 스키마에 넣지 않는다.
운영 로그나 공개 평가 파일에도 사용자 원문과 함께 저장하지 않는다. 영속 fixture와
대표 출력은 공개 합성 데이터만 사용한다.

## A/B/C 기능 재생

세 모드는 같은 합성 문서와 버전을 사용하지만 payload 책임이 다르다.

| 모드 | 확인 대상 | 성공 봉투 여부 |
|---|---|---|
| A `RULE_ONLY` | 실제 규칙 함수가 만든 날짜 후보와 원문 위치 | 아님 |
| B `GEMINI_ONLY` | 합성 Gemini 응답의 구조·근거·필드 일관성 | 아님 |
| C `HYBRID` | 실제 결합 함수의 결과와 내부 결정 기록 | C만 별도 어댑터로 성공 계약 검증 |

프로젝트 루트에서 외부 호출 없이 재생한다.

```bash
.venv/bin/python -m ai.evaluate_extraction replay all --preprocessing on --output /tmp/zette-replay-on.json
.venv/bin/python -m ai.evaluate_extraction replay all --preprocessing off --output /tmp/zette-replay-off.json
.venv/bin/python -m ai.evaluate_extraction replay all --preprocessing both --output /tmp/zette-replay-both.json
```

`both`의 전처리 경계 비교는 설정, 선택 텍스트, 문서 완전성, 원문 위치, 후보 값·근거·
중복 정보만 비교한다. 결합 결과의 품질이나 속도는 비교하지 않는다. fixture 결과는
항상 `FIXTURE_REPLAY`, `synthetic=true`, `not_measured`,
`performance_evaluation=false`이며 API 키나 네트워크를 사용하지 않는다.

`evaluation/examples/pipeline_comparison_examples.json`은 공통 비교 스키마와 C 성공
계약을 검증하는 영속 합성 fixture다. 위 CLI 출력은 실제 기능 함수를 재생하는 별도
결과이며 둘 다 모델 성능 측정값이 아니다.

## 실제 Gemini provider 경계

실호출은 `LiveGeminiProvider.run()`으로 분리돼 있으며 `LIVE_GEMINI + HYBRID`,
전처리 ON, 운영 토큰 예산과 계측기, 명시적 모델 ID, 전체 실행 deadline을 모두
요구한다. 하나라도 없으면 호출 전에 실패한다. fixture provider는 네트워크 기능을
가진 provider를 데이터를 읽기 전에 거부한다.

이 provider는 실제 Gemini 클라이언트와 공급자 usage를 사용하는 코드 경계다.
반환 타입 `LivePipelineResult`는 최종 여섯 필드와 공개 설정만 허용한다. 공급자
메타데이터도 모델 ID, 시도 횟수, 시간·토큰·비용 계측값의 중첩 allowlist로 다시
구성하며 내부 `merge_trace`, 선택 원문과 후보를 담은 입력 요약은 반환하지 않는다.
하위 `extract_information_with_metadata(..., hybrid=True)`가 반환하는 trace는 내부
평가용이므로 향후 백엔드는 이 하위 함수를 직접 응답 직렬화에 사용하지 않아야 한다.
현재 완료 범위에는 실제 API 호출 검증, 공급자별 운영 토큰 계측기 확정, 백엔드
성공·실패 봉투 연동, 3분 실행 제어가 포함되지 않는다. 따라서 운영 준비 완료나
정확도·토큰·지연·비용 개선으로 해석하지 않는다.

## 버전과 계약

`ai/versions.py`의 `ANALYSIS_VERSION`이 결합·정규화·검증 구현 버전의 단일 소스다.
파이프라인 설정과 생성 스크립트는 이 값을 사용하며 영속 비교 fixture와 성공·실패
계약 예시는 테스트로 일치 여부를 확인한다.

| 항목 | 현재 값 | 변경 여부 |
|---|---|---|
| 분석 구현 | `0.2.0-dev.1` | 결합·정규화·검증 변경으로 갱신 |
| 프롬프트 | `v1` | 전문 의미 변경 없음 |
| 전처리 | 기존 값 유지 | 전처리 구현 변경 없음 |
| 성공·실패 계약 | `0.1.1` | 변경 없음 |
| 결과 스키마 | `1.0.0` | 변경 없음 |

## 검증 범위

공개 합성 3건에서 전처리 ON/OFF 각각의 A/B/C, 공통 비교 스키마, C 성공 계약,
후보 일치·미검출·단일 표현 불일치, 같은 의무의 실제 충돌, 다른 의무의 비충돌,
deferred, 복수 source part, OCR 경고 연결, 괄호형 외국 시간대와 원문 복원을
회귀 테스트로 확인한다.

이 검증은 합성 기능 경로와 계약 호환성 검증이다. 실제 문서 정확도, Gemini 응답
품질, 문서 내 지시문 저항성, 운영 성능과 백엔드 통합은 별도 검증이 필요하다.
