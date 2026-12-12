# AI 분석 성공 결과 계약

- 문서 상태: `v0.2` 배포 게이트 대기
- 계약 스키마: `0.2.0`
- 결과 스키마: `1.1.0`
- 상위 문서: [`ai_module_contract.md`](ai_module_contract.md)
- JSON Schema: [`schemas/analysis_success.schema.json`](schemas/analysis_success.schema.json)
- 예시: [`examples/analysis_success.json`](examples/analysis_success.json)

## 1. 성공의 의미

`status`가 `success`라는 것은 AI 모듈이 입력 문서를 처리하고 계약 스키마에
맞는 결과를 생성했다는 뜻이다. 모든 핵심 정보를 찾았거나 사람이 검토할 필요가
없다는 뜻은 아니다.

- 분석 범위가 완전하고 원문에 정보가 없으면 해당 배열에 `not_found` 항목을 반환한다.
- 관련 표현은 있지만 확정 근거가 부족하면 `insufficient_evidence`와
  `review_required=true`를 반환한다.
- 부분 OCR로 문서 전체 존재 여부를 확인할 수 없으면 `unverified`를 반환한다.
  이 상태는 확인되지 않은 값이나 인용을 만들지 않고 누락 범위만 보존한다.
- 모호한 날짜, 충돌하는 날짜, 마감 시각 부재도 성공 결과 안에서 표현한다.
- 파일 전체를 분석할 수 없거나 결과가 스키마를 만족하지 못하면 성공이 아니라
  [실패 결과 계약](failure_result_contract.md)에 따른 실패 결과를 반환한다.

## 2. 최상위 구조

| 속성 | 필수 | 의미 |
|---|---|---|
| `contract_schema_version` | 예 | 성공 응답 봉투의 구조 버전 |
| `result_schema_version` | 예 | `analysis_result.fields`가 따르는 평가·결과 구조 버전 |
| `status` | 예 | 성공 결과에서는 항상 `success` |
| `request_context` | 예 | 분석 작업, 실행 시도, 비동기 AI 실행의 식별 정보 |
| `file` | 예 | 실제 감지 파일 유형과 입력 파일 식별 정보 |
| `analysis_result` | 예 | 여섯 핵심 필드 배열, 분석 범위와 검토 근거 |
| `execution_metadata` | 예 | 분석 재현과 성능 관측에 필요한 실행 정보 |

계약 스키마와 결과 스키마 버전을 분리한다. 응답 봉투에 선택 속성을 추가해도
정답표와 직접 비교되는 여섯 필드의 의미가 바뀌지 않을 수 있기 때문이다.

## 3. 요청과 파일 식별

### 3.1 `request_context`

| 속성 | 규칙 |
|---|---|
| `analysis_job_id` | 백엔드가 발급한 분석 작업 식별자를 그대로 반환한다. |
| `attempt_id` | 백엔드가 시도마다 발급한 실행 시도 식별자를 그대로 반환한다. |
| `ai_execution_id` | 비동기 AI 실행 식별자다. 동기 호출에서는 `null`이다. |

`analysis_job_id`와 `attempt_id`는 성공 결과를 원래 요청 및 올바른 재시도에
결합하는 필수 키다. `ai_execution_id`의 비동기 카디널리티와 에코 규칙은
AI·백엔드 연동 협의의 미결 항목을 따른다.

### 3.2 `file`

| 속성 | 규칙 |
|---|---|
| `original_filename` | 백엔드가 제공한 원본 파일명 |
| `declared_media_type` | 백엔드 요청에 포함된 선언 MIME 유형 |
| `detected_file_type` | 내용 검사 결과인 `pdf`, `docx`, `hwp`, `image` 중 하나 |
| `detected_media_type` | 내용 검사로 확인한 실제 MIME 유형 |
| `sha256` | 분석한 바이트의 소문자 SHA-256 |

파일 유형은 사용자 선언값이 아니라 AI 모듈이 실제 처리한 유형을 기록한다.
선언값과 실제 유형의 불일치 처리 정책은 AI·백엔드 연동 협의에서 결정한다.

## 4. 정답표와 결과 구조의 직접 대응

`analysis_result.fields`는
[`answer_key_v1.1.schema.json`](../evaluation/schemas/answer_key_v1.1.schema.json)의
`fields`와 같은 구조를 사용한다. 별도 축약이나 이름 변환을 하지 않는다.

| 정답표 경로 | 성공 결과 경로 | 손실 없는 전달 내용 |
|---|---|---|
| `fields.eligibility_conditions` | `analysis_result.fields.eligibility_conditions` | 신청 자격·제한 조건 |
| `fields.periods` | `analysis_result.fields.periods` | 신청·사업·활동 기간 |
| `fields.final_deadlines` | `analysis_result.fields.final_deadlines` | 제출·행동의 최종 마감 |
| `fields.required_documents` | `analysis_result.fields.required_documents` | 필수·조건부·선택 서류와 대안 묶음 |
| `fields.application_methods` | `analysis_result.fields.application_methods` | 신청 채널과 접수처 |
| `fields.required_actions` | `analysis_result.fields.required_actions` | 제출·동의·후속 행동과 의존 항목 |

문서 제목, 수집 URL, 로컬 평가 파일 경로 등 정답표의 `document` 객체는 AI
추출 결과가 아니다. 요청 상관관계와 실제 분석 바이트는 `request_context`와
`file`에서 식별한다. 평가 시에는 백엔드 또는 평가기가 동일 문서의 정답표와
성공 결과를 `analysis_job_id` 및 SHA-256으로 연결한다.

`periods`와 `final_deadlines`의 각 항목은 선택 속성 `title`(비어 있지 않은
문자열)을 가질 수 있다. 이 값은 해당 일정의 목적을 나타내는 간결한 한국어
제목이며 날짜값이나 문서 전체의 제목이 아니다. 원문 인용 및 해당 문단의
일정 문맥에서 목적을 확인한 경우에만 생성한다. 확인할 수 없는 일정,
`not_found` 및 `unverified` 항목에서는 생략한다. 기존 title 없는 응답도
유효하며, 소비자는 누락 시 `source_value`와 `normalized_value`를 표시하거나
사용자에게 제목 입력을 요청할 수 있다. 날짜만으로 제목을 만들지 않는다.

```json
{
  "analysis_result": {
    "fields": {
      "periods": [{"item_id": "PER-001", "title": "월세 지원 신청 기간", "source_value": "월세 지원 신청 기간: 2026년 1월 1일~2026년 1월 31일", "normalized_value": {"date_type": "date_range"}}],
      "final_deadlines": [{"item_id": "DL-001", "title": "월세 지원 보완 서류 마감", "source_value": "월세 지원 보완 서류 마감: 2026년 2월 5일", "normalized_value": {"date_type": "exact_date"}}]
    }
  }
}
```

위 조각은 title 위치를 보여주는 축약 예시다. 전체 응답에는 다른 필수 속성과
나머지 네 필드 배열이 함께 포함된다. title은 기존 추출 정확성 평가에 추가하지 않는다.

## 5. 항목 공통 계약

여섯 배열은 모두 존재해야 하며 각각 하나 이상의 항목을 가진다. 여러 조건,
서류, 방법 또는 행동은 독립된 항목으로 나눠 같은 배열에 여러 개를 반환한다.
`not_applicable`는 필드 전체에 대한 결론이므로 해당 배열의 유일한 항목이어야
한다. `not_found`는 원칙적으로 유일하지만, 접수기간은 없고 사업기간은 있는
경우처럼 서로 다른 하위 범위를 가리키면 다른 상태와 공존할 수 있다. 이때
`location_note`에 찾지 못한 범위를 명시한다. 서로 다른 항목을 가리키는
`present`와 `insufficient_evidence`도 같은 배열에 함께 존재할 수 있다.

| 속성 | 의미 |
|---|---|
| `item_id` | 필드 접두어를 가진 문서 내 고유 식별자 |
| `item_status` | `present`, `not_found`, `insufficient_evidence`, `unverified`, `not_applicable` |
| `source_value` | 의미를 넓히지 않은 원문값 |
| `normalized_value` | 필드별 구조화값; 확정할 수 없으면 `null` |
| `evidence_quote` | 값을 직접 뒷받침하는 최소 연속 원문 |
| `source_location` | 페이지·절·문단·표·셀·이미지 영역 등 재현 가능한 위치 |
| `review_required` | 사람의 판단 또는 추가 문맥 확인 필요 여부 |
| `review_reasons` | 검토 사유 코드 배열 |
| `review_note` | 소비자가 이해할 수 있는 구체적 검토 사유 |

### 5.1 근거가 없는 경우

- `not_found`: `coverage.status=complete`인 문서 전체를 확인했지만 정보가 없다.
  `source_value`, `normalized_value`, `evidence_quote`는 `null`, 위치는
  `document_scope`, 검토 표시는 `false`·빈 배열·`null`이다.
- `not_applicable`: 문서 성격상 적용되지 않는다. 값과 근거는 `null`이고
  `location_note`에 적용 불가 판단을 기록한다.
- `insufficient_evidence`: 관련 원문과 인용은 있지만 값을 확정할 수 없다.
  `normalized_value`는 `null`이며 반드시 검토 대상으로 표시한다.
- `unverified`: 부분 분석 범위 때문에 존재 여부를 판단할 수 없다.
  `source_value`, `normalized_value`, `evidence_quote`는 `null`, 위치는
  `document_scope`, `review_required=true`, `incomplete_coverage` 사유를 사용한다.

따라서 “근거 부재”를 빈 문자열, 빈 배열 또는 임의 추정값으로 대신하지 않는다.

### 5.2 분석 범위와 검토 근거

`analysis_result.coverage`는 `complete` 또는 `partial`과 누락 범위를 기록한다.
`partial`에서는 `not_found`를 사용하지 않으며, 이미 확인된 `present` 또는
`insufficient_evidence` 항목은 유지한다. `review_evidence`는 검토 대상 항목마다
정확히 하나여야 한다. 대표 근거는 항목의 인용·위치와 같아야 하고, 확인된 숫자·날짜
충돌 근거는 모두 보존한다. `unverified`만 빈 `sources`와 비어 있지 않은
`unavailable_ranges`를 사용한다.

부분 OCR 성공 경로는 소비자 계약 합의 전에는 활성화하지 않는다. 게이트가 닫힌 경우
부분 OCR은 성공 응답으로 억지 표현하지 않고 기존 `OCR_FAILED` 실패 계약으로 끝난다.

### 5.3 검토 필요

`review_required=true`이면 `review_reasons`에 하나 이상의 표준 사유를 넣고
`review_note`를 작성한다. `false`이면 사유 배열은 비우고 설명은 `null`로 둔다.
검토 필요 항목이 포함되어도 응답 전체는 성공일 수 있다.

`insufficient_evidence`, `time_unspecified`, `conflict`는 각각 최소
`evidence_insufficient`, `date_incomplete`, `conflicting_source` 사유를 포함해야
한다. `ambiguous`는 원인에 따라 `ambiguous_source`, `date_incomplete`,
`missing_context`, `normalization_uncertain` 중 하나를 포함한다.

### 5.4 날짜 특수유형

날짜는 일반 날짜 외에 `ongoing`, `first_come_first_served`, `time_unspecified`,
`ambiguous`, `conflict`, `relative_deadline`, `open_ended`를 표현할 수 있다.
모르는 날짜나 시각을 임의로 채우지 않는다. `ambiguous`와 `conflict`는 검토가
필요하며 상대기한은 기준 사건, 오프셋, 단위와 경계를 함께 반환한다.
이 규칙은 `periods`, `final_deadlines`뿐 아니라
`required_actions[].normalized_value.due_date`에도 동일하게 적용한다.

열린 기간의 알려진 경계가 연·월 정밀도라면 `YYYY` 또는 `YYYY-MM`과
`precision=year|month`로 표현한다. 완결된 단일 날짜가 연·월까지만 주어진 경우
결과 스키마 1.1.0도 별도 부분 날짜 유형이 없으므로 원문을 보존하고
`ambiguous`로 표시한다. 별도 유형은 다음 마이너 버전 후보로 관리한다.

필드별 정규화 속성과 상태 조합의 상세 규칙은
[`schema_guide.md`](../evaluation/schemas/schema_guide.md)를 따른다.

## 6. 실행 메타데이터

`execution_metadata`는 결과 재현, 모델 변경 영향 분석과 병목 관측을 위한
정보다. 사용자 문서에서 추출한 업무 정보와 섞지 않는다.

| 속성 | 규칙 |
|---|---|
| `analysis_version` | 파싱부터 결과 검증까지 묶은 분석 파이프라인 버전 |
| `gemini_model_id` | 실제 호출한 Gemini 모델의 완전한 식별자 |
| `preprocessing_version` | OCR 전후 정제·분할·변환 파이프라인 버전 |
| `inference_call_count` | 해당 실행에서 수행한 Gemini 추론 호출 수 |
| `usage_status` | usage 미제공 `not_available`, 일부 호출만 제공 `partial`, 전부 제공 `complete` |
| `input_tokens` | 제공된 Gemini 호출의 입력·프롬프트 토큰 수 합계; usage가 없으면 `null` |
| `started_at` | 해당 AI 실행 시작 시각, 오프셋을 포함한 ISO 8601 |
| `completed_at` | 성공 결과 확정 시각, 오프셋을 포함한 ISO 8601 |
| `total_duration_ms` | 실행 전체를 단조 시계로 측정한 경과시간 |
| `stage_durations` | 입력 검증, 파싱, OCR, 전처리, 추론, 출력 검증별 상태와 시간 |

단계 상태는 `completed` 또는 `skipped`다. 실행하지 않은 단계는
`status=skipped`, `duration_ms=0`으로 명시한다. `total_duration_ms`는 실행 시작부터
결과 확정까지 단조 시계로 독립 측정한 전체 벽시계 경과시간이다. 각
`stage_durations.duration_ms`는 해당 단계의 계측 구간에서 누적한 시간이다.
단계 전환, 대기, 직렬화 등 비계측 구간과 병렬·중첩 계측이 있을 수 있으므로
단계 합계와 전체 시간의 일치를 강제하지 않는다. 다만 개별 단계 시간은 전체
실행시간보다 클 수 없다.

현재 PDF·이미지 OCR은 파서 호출 내부에서 실행된다. 따라서 `parsing`은 파서 호출
전체 구간, `ocr`은 그 안에서 실제 OCR을 호출한 중첩 구간을 기록한다. OCR을 실제
수행한 양의 구간은 정수 밀리초로 올림해 0ms로 소실하지 않으며, OCR을 수행하지
않은 경우에만 `skipped`와 0ms를 사용한다.

성공은 추론까지 완료된 결과이므로 분석·모델·전처리 버전과 호출 수를 항상
기록한다. 공급자가 usage를 반환하지 않아도 소비 가능한 결과 자체는 성공으로
유지하며 `usage_status=not_available`, `input_tokens=null`로 표현한다.

`input_tokens`는 애플리케이션이 문자열 길이로 재계산하지 않고 usage가 제공된
각 호출의 입력·프롬프트 토큰을 합산한다. 일부 호출만 제공되면 `partial`, 전부
제공되면 `complete`다. 캐시 토큰이 제공자의 입력 토큰 합계에 포함되면 그대로
포함하고 별도로 차감하지 않는다. 예시의
`models/gemini-example`은 공개 합성값이며 운영에서는 실제 응답의 모델 식별자를
기록한다.

`started_at`과 `completed_at`은 분산 시스템의 벽시계 시각이고,
`total_duration_ms`와 단계 시간은 한 실행 프로세스의 단조 시계 측정값이다.
시각의 순서는 검증하지만 시계 정밀도와 조정 가능성 때문에 두 타임스탬프의
차이가 밀리초 합계와 정확히 같다고 강제하지 않는다.

## 7. 동기·비동기 적용

성공 결과의 본문 구조는 동기와 비동기에서 동일하다. 최초 연동은 AI 동기
호출이며 AI 자체 비동기 API는 초기 범위에 포함되지 않는다. 아래 비동기 표현은
스키마의 향후 적용 가능성을 설명하며 API 구현 합의를 뜻하지 않는다.

- 동기: 호출 반환값으로 성공 결과 전체를 전달하고 `ai_execution_id`는 `null`이다.
- 비동기: 종료 상태 `succeeded`와 함께 같은 성공 결과를 조회·통지하며,
  `ai_execution_id`에 제출 시 발급한 식별자를 넣는다.

최초 연동의 정상 성공 JSON은 HTTP 200으로 반환한다. 상세 전송 규칙은
[최신 연동 계약](ai_backend_integration_contract.md)을 따른다.

## 8. 버전 관리

- `contract_schema_version`: 성공 봉투의 필수 속성이나 의미가 바뀔 때 변경한다.
- `result_schema_version`: 여섯 핵심 필드의 정답표 대응 구조가 바뀔 때 변경한다.
- `analysis_version`: 모델 프롬프트, 추출·정규화·검증 로직의 배포 버전이다.
- `preprocessing_version`: 파싱 이후 입력 변환·OCR 정제 로직의 배포 버전이다.
- `gemini_model_id`: 배포 별칭이 아니라 실행에 사용한 모델 식별자를 기록한다.

설명 보완은 패치, 선택 속성 추가는 마이너, 필수 속성·상태 의미 변경은 메이저
변경을 원칙으로 한다. `0.1.1`/`1.0.0`은 동결 평가 자산과 기존 소비자를 위한
레거시 경로로 남긴다.

`0.2.0`/`1.1.0`은 `coverage`, `review_evidence`, `unverified`의 의미를 추가한
새 계약이다. 외부 배포는 백엔드·프론트엔드 소비자와의 합의 뒤에만 가능하다.
동결된 `1.0.0` 평가 라벨과 V1 재생 자산은 전용 레거시 검증 경로로 유지하며,
새 운영 의미 규칙을 소급 적용하지 않는다.

결과 스키마를 변경할 때는 정답표 스키마의 `schema_version`과 `$id`, 성공
스키마의 외부 `$ref`, `result_schema_version` 상수와 예시 값을 함께 변경한다.
검증기는 이 값들의 일치를 확인해 일부 파일만 갱신되는 드리프트를 거부한다.

## 9. 검증

프로젝트 루트에서 다음 명령으로 JSON Schema, 정답표 의미 규칙, 식별자 참조,
처리시간 범위와 시각 순서를 검증한다.

```bash
.venv/bin/python docs/validators/validate_contract_examples.py
```
