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

### 평가용 동일 응답 비교와 별도 운영 계측

`evaluation/execution.py`는 위 운영 provider와 별도로 평가 자산·실행 상세를
관리합니다. `pipeline_runner.run_evaluation_comparison()`은 한 문서를 한 번
파싱/OCR·공통 구조화·입력 구성하고 A/B/C를 비교합니다.
`run_evaluation_operation(mode=...)`은 지정 모드만 입력부터 새로 실행하므로
지연·호출 수·비용은 이 별도 실행 ID에서 비교합니다. 두 실행의 결과를 합쳐
응답 재사용의 지연을 운영 지연이라고 보고하지 않습니다.

- 동일 원본 해시·파서 출력 해시·공통 구조 해시·모델 입력 해시·규칙 후보 해시,
  프롬프트 해시·버전·예산·전처리 설정·생성 설정을 기록합니다.
  분석·프롬프트·전처리·규칙·파서·OCR·코드·결과 스키마의 필수 버전 키를 검사하며
  실제 실행에는 파서/OCR/코드의 미측정 기본 표시를 사용할 수 없습니다.
- 모델 입력에는 규칙 후보를 비워 두고 B/C에 같은 원시 응답을 한 번만 공급합니다.
  B는 `DateCandidatePolicy.MODEL_ONLY`로 규칙의 값 보완·충돌 재분류를 하지 않고
  정규화하며, C는 A와 동일한 후보에 기존 결합 정책을 적용합니다. 기존 운영
  `STRICT`/`REVIEW_FIRST` 기본값은 바꾸지 않습니다.
- 평가 경로는 원시 JSON을 엄격하게 파싱하고 자동 JSON/인용 복구를 하지 않습니다.
  NaN/Infinity·중복 객체 키도 거부합니다. 두 모델 경로에 같은 기준을 적용하며
  이 차이도 response_policy에 기록합니다.
- 정규화 뒤 스키마·인용·날짜 후보·대체 서류·제출 의무·필드 일관성과 원문 복원은
  B/C에 같은 후처리를 적용합니다. C 결합 내부의 추가 판정은 별도 trace에 남습니다.
  따라서 B에서 원시 날짜를 그대로 보존했더라도 공통 날짜 검증에 실패할 수 있으며
  이 실패를 숨기거나 C와 다른 기준으로 통과시키지 않습니다.
- A는 날짜/기간 후보와 원문 위치를 반환하며 다른 네 필드를 미지원으로 명시합니다.
  A의 후보 목적을 6필드 평가 단위·scope에 연결하는 최종 입력 어댑터는 아직
  필요합니다. 후보를 전체 성공 응답이나 확정 마감일로 임의 변환하지 않습니다.
- `GeminiEvaluationProvider`는 기존 SDK·모델 지정 방식을 쓰고 JSON 응답·temperature=0,
  최대 3회 서버 재시도 범위를 고정합니다. 설정한 모델 ID를 명시적으로 전달해야
  하므로 환경변수 재정의가 실행 메타데이터와 달라지는 것을 막습니다. API 키는
  호출 시 환경에서만 읽고 원시 응답과 함께 로그에 출력하지 않습니다.
- 모든 시도에 제공된 input/cache/output/thinking/total usage만 기록하고 미제공
  값은 null로 남깁니다. 실패·재시도·시간초과도 시도 수와 usage를 유지하며,
  재시도 대기와 실제 시도 경과시간을 구분합니다. 모델 재호출 없는 품질 비교는
  비용/운영 지연 비교에 사용하지 않습니다.
  usage 계약 위반이 있어도 관측한 원시 응답·시도는 보존하고 invalid로 표시합니다.
  실패 원인은 원문을 포함하지 않는 고정 error_code로 구분합니다.
- 입력 검증부터 파싱/OCR·공통 구조·전처리·규칙·모델·각 후처리까지 측정합니다.
  OCR 시간은 파싱 시간에 포함된 중첩 계측으로 구분하며, 어댑터 잔여 작업은
  input_adapter_overhead입니다. 전처리/규칙은 어댑터의 선택적 timing_observer로
  계측하므로 기존 호출의 결과 형식은 유지됩니다.
  청크 예산을 통과한 뒤에도 내용·지침·생성 설정을 직렬화한 최종 단일 요청을 같은
  계측기로 다시 검사해 상한 초과 시 전송하지 않습니다. 이 요청 크기는 예산 확인값이며
  공급자의 실제 input token usage를 대신하지 않습니다.
- 전체 deadline은 최대 180초이며 같은 시각을 파서·모델에 전달합니다. 새 단계
  전후에는 시각과 monotonic 경과시간을 함께 확인하고 넘긴 문서는 timeout으로
  남깁니다. 이는 협력적 deadline 검사이며 로컬 Python 연산을 강제 중단하는
  별도 프로세스 격리까지 구현한 것은 아닙니다.

실제 실행은 비공개 원본/라벨/검수 JSON의 경로·원본 해시·라벨 해시·검수 해시를
확인합니다. `human_label_review` 기록의 전체 확정 상태와 최종 검수자/날짜,
누락·중복 없는 모든 항목의 승인/수정·항목 검수자/날짜·scope가 필요합니다.
수정 판정은 corrected_item이 현재 라벨에 반영된 경우에만 인정합니다.
unverified 상태는 사람이 승인 플래그를 붙였더라도 확정 정답으로 허용하지 않습니다.
보류/제외 항목이 남은 문서는 현재 실행 게이트에서 거부합니다. confirmed라는
문서 플래그 하나나 자동/subagent 검증으로 실제 호출을 허용하지 않습니다.
실제 입력은 고정 개발/검증 분할·데이터 버전과 운영 토큰 계측 기준도 요구합니다.

`CallBudget`은 배치 전체가 공유하며 전송 시도 전에 호출 수를 차감합니다.
파일럿은 최대 3시도이고 전체 실행에는 사용자 승인 여부·승인 금액·호출 수 상한을
명시해야 합니다. 호출 수 상한은 실행 중 강제하지만 승인 금액은 기록이며 실시간
금액 차감 한도는 아닙니다. 요금/usage가 불완전한 상태에서 이 기록을 비용 보장으로
사용하지 않습니다. `estimate_usage_cost()`는 같은 모델의 확인일·출처·단가와
모든 시도의 실제 usage로만 비용을 계산하고 결측이면 null을 반환합니다.
기록된 API 호출 수와 시도 수가 달라도 비용을 확정하지 않습니다.
캐시 토큰이 있으면 해당 단가도 필요합니다. 호출이 없는 A의 추론 비용은 0이며,
`project_evaluation_cost()`의 문서 평균 확대는 사용자 승인 전 계획치일 뿐입니다.

원시 응답·검증 전 중간 결과·규칙 후보·복원/결합 trace를 담는 반환값은 비공개
상세 자료입니다. `write_private_report()`는 기존 `evaluation/validation_reports/`
내부의 새 JSON만 허용하고 심볼릭 링크·외부 경로·덮어쓰기를 거부합니다.
합성/모의 provider 결과는 항상 실제 성능 측정 false로 구분합니다.
현재 기존 실제 12건은 사람 검수 대기이며 이 실행기로 실제 호출하지 않았습니다.
실제 파이프라인의 API 권한·운영 토큰 계측기·모델 재정의·요금 근거·지연/비용과
A/B/C 첫 실측은 아직 검증하지 않았습니다.

```bash
python -m pytest -q tests/test_evaluation_execution.py tests/test_pipeline_runner.py
```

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
