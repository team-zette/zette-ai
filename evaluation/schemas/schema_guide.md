# 평가 정답표 스키마 입력 지침

## 목적과 파일

지원사업 문서에서 추출한 정답을 재현 가능하게 저장하기 위한 JSON 구조다.

- `answer_key.schema.json`: JSON Schema Draft 2020-12 검증 규칙
- `../examples/synthetic_example.json`: 공개 가능한 합성 문서 적용 예시
- `../examples/edge_case_examples.json`: 정보 없음·근거 부족·날짜 특수유형 표현 예시
- `../validators/validate_examples.py`: 스키마 검증, ID 중복·접두어·참조 무결성 검사와 음성 테스트
- `../PUBLIC_SAFETY_REVIEW.md`: 공개 안전성 검토와 파일별 분류

## 공통 원칙

1. 6개 핵심 필드는 모두 배열이며 빈 배열을 허용하지 않는다.
2. 원문에 정보가 없더라도 항목을 생략하지 않고 `item_status`로 상태를 명시한다.
3. 하나의 항목에는 하나의 독립된 조건·기간·서류·방법·행동만 기록한다.
4. `evidence_quote`는 값을 뒷받침하는 최소한의 연속 원문으로 작성하며, 설명을 섞지 않는다.
5. 정규화값은 원문의 의미를 넓히지 않는다. 추론이 필요한 경우 `review_required=true`로 표시한다.
6. 문서 밖 웹페이지의 정보가 필요하면 별도 항목으로 만들고 `locator_type=web_context` 및 `cross_document_dependency`를 기록한다.
7. `not_applicable`은 필드 전체에 대한 결론이므로 해당 배열의 유일한 항목으로만 사용한다. `not_found`는 원칙적으로 유일한 항목이지만, 접수기간은 없고 사업기간은 있는 경우처럼 서로 다른 하위 범위를 가리키면 `present`·`insufficient_evidence`와 공존할 수 있다. 이때 `location_note`에 찾지 못한 범위를 명시한다.

## 6개 핵심 필드

| JSON 키 | 의미 | 분리 기준 |
|---|---|---|
| `eligibility_conditions` | 신청자가 충족하거나 피해야 하는 자격·제한 조건 | 주소, 연령, 소득, 재산 등 판정 단위별 |
| `periods` | 신청·사업·지출·활동 등 시작과 종료가 있는 기간 | 기간의 목적별 |
| `final_deadlines` | 제출 또는 행동의 최종 마감 시점 | 마감 대상별 |
| `required_documents` | 필수·조건부·선택 제출서류 | 서류명별 |
| `application_methods` | 신청 채널과 접수처 | 채널·접수처별 |
| `required_actions` | 신청자가 해야 하는 제출·동의·참석·후속 조치 | 행동과 시점별 |

## 공통 속성

| 속성 | 입력 규칙 |
|---|---|
| `item_id` | 문서 내 고유 ID. 필드 접두어와 3자리 번호 사용: `EL-001`, `PER-001`, `DL-001`, `DOC-001`, `MET-001`, `ACT-001` |
| `item_status` | `present`, `not_found`, `insufficient_evidence`, `not_applicable` 중 하나 |
| `source_value` | 원문값. `present`이면 필수. 확정적으로 정보가 없으면 `null` |
| `normalized_value` | 필드별 구조화 값. 정보 없음·적용 불가이면 `null` |
| `evidence_quote` | 최소 근거 인용문. `present`이면 필수. `not_found`이면 `null` |
| `source_location` | 페이지·절·문단·표·셀·이미지 영역 등 재현 가능한 위치. 찾지 못한 경우 문서 전체를 검토했다는 `document_scope` 사용 |
| `review_required` | 사람의 판단이나 다른 문맥 확인이 필요하면 `true` |
| `review_reasons` | 검토 사유 코드 배열. 검토 불필요이면 반드시 빈 배열 |
| `review_note` | 검토가 필요한 구체적 이유. 검토 불필요이면 `null` |

## 상태값 규칙

- `present`: 원문값과 직접 근거가 있고 정규화 가능한 상태다.
- `not_found`: 문서 전체를 확인했으나 해당 정보가 없다. 원문값·정규화값·근거는 `null`, 위치는 `document_scope`로 기록한다.
- `insufficient_evidence`: 관련 원문 표현과 최소 근거는 있으나 값 확정에 필요한 근거가 부족하다. 정규화값은 `null`로 두고 반드시 검토 필요로 표시한다.
- `not_applicable`: 문서 성격상 해당 필드가 적용되지 않는다. 원문값·근거·정규화값은 `null`, 위치는 `document_scope`로 기록하고 `location_note`에 적용 불가 판단 근거를 남긴다. 단순 미발견에는 쓰지 않는다.

## 날짜 정규화

원문 표현은 `source_value`에 그대로 보존하고, 정규화 가능한 값만 `start_iso`·`end_iso`에 ISO 8601로 기록한다. 시각이 있으면 UTC 오프셋을 포함한다. 한국 표준시는 `+09:00`이다.

| `date_type` | 사용 기준 |
|---|---|
| `exact_date` | 한 날짜가 확정됨 |
| `exact_datetime` | 날짜와 시각이 확정됨 |
| `date_range` | 시작과 종료가 확정됨 |
| `open_ended` | 시작 또는 종료 한쪽이 열려 있음 |
| `ongoing` | 원문이 ‘상시’라고 명시함 |
| `first_come_first_served` | 선착순·예산 소진 시까지처럼 종료일보다 소진 조건이 우선함 |
| `time_unspecified` | 날짜는 확정되지만 마감 시각이 없음 |
| `ambiguous` | 원문만으로 날짜를 하나로 확정할 수 없음 |
| `conflict` | 같은 문서나 동등한 근거에서 서로 다른 날짜가 제시됨. 후보는 `conflict_values`에 기록 |
| `relative_deadline` | 기준 사건으로부터 N일 이내처럼 실제 날짜가 기준 사건에 따라 정해짐 |

월·연도만 있는 경우 `precision`을 `month`·`year`로 기록하고 모르는 일자를 임의로 채우지 않는다. `ambiguous`와 `conflict`는 원칙적으로 검토 대상으로 지정한다.

`open_ended`의 알려진 경계가 연·월까지만 주어졌다면 `start_iso` 또는
`end_iso`에 각각 `YYYY`, `YYYY-MM`을 기록하고 `precision`을 `year`, `month`로
맞춘다. 완결된 단일 날짜가 연·월까지만 주어진 경우 현재 1.0.0에서는 원문을
`source_value`에 보존하고 `ambiguous`와 검토 사유로 표현한다. 이를 별도
정규화 유형으로 추가하는 변경은 다음 결과 스키마 마이너 버전에서 검토한다.

검토 사유는 최소한 다음처럼 상태·날짜 유형과 맞아야 한다.

| 상태·날짜 유형 | 필수 검토 사유 |
|---|---|
| `insufficient_evidence` | `evidence_insufficient` |
| `time_unspecified` | `date_incomplete` |
| `ambiguous` | 원인에 따라 `ambiguous_source`, `date_incomplete`, `missing_context`, `normalization_uncertain` 중 하나 |
| `conflict` | `conflicting_source` |

상대기한은 `relative_to_event`, `offset_value`, `offset_unit`, `boundary`를 모두 기록한다. 예를 들어 “결과 통보일로부터 10일 이내”는 기준 사건 `결과 통보`, 오프셋 `10`, 단위 `day`, 경계 `within`으로 기록한다.

JSON Schema는 날짜 유형별 필수값, ISO `date`·`date-time` 형식과 고정
`precision`을 우선 검사한다. 의미 검증은 Schema를 통과한 값에 대해 시작·종료
순서와 두 경계의 정밀도 일치를 검사한다. `date_range`는 시작일만 명시되고 종료
시각이 명시된 원문처럼 날짜와 오프셋 포함 날짜·시간의 혼합을 허용한다. 이때
달력 날짜 기준으로 순서를 비교하고 `precision=minute`을 사용한다. 두 경계가
모두 날짜면 `precision=date`, 하나 이상 날짜·시간이면 `precision=minute`이다.

## 제출서류 정규화

- 원문이 명시한 허용 파일 형식만 `accepted_formats`에 기록한다.
- “가급적 PDF”와 같은 권고는 `preferred_format`에 기록한다.
- 종이 통장·모바일 통장처럼 파일 형식이 아닌 매체 구분은 `document_medium`에 기록한다.
- 대체서류 논리는 `alternative_group_id`(대안 세트) → `alternative_bundle_id`(번들) → `alternative_clause_id`(절)의 3단계로 기록한다. 각 단계의 연산자는 `alternative_set_operator`, `bundle_operator`, `clause_operator`에 `any_of` 또는 `all_of`로 명시한다.
- 예를 들어 `임대차계약서 또는 (입실·실거주 확인서 그리고 임대사업자등록증)`은 세트에서 두 번들을 `any_of`로 연결하고, 두 번째 번들 안의 증명 절과 등록증 절을 `all_of`로 연결하며, 입실확인서와 실거주확인서는 같은 절 안에서 `any_of`로 연결한다.

## 위치 기록

- PDF·문서 페이지는 1부터 시작한다.
- `paragraph_index`와 `table_index`는 추출기 기준 0부터 시작하며, 사용했다면 `location_note`에 기준을 적는다.
- 표는 가능한 경우 `table_index`와 `cell`을 함께 기록한다.
- 이미지는 `image_region`에 좌상단 `x`, `y`, 너비, 높이와 단위를 기록한다.
- 페이지가 없는 웹 문맥은 `web_context`, 정보 없음은 `document_scope`를 사용한다.

## 라벨링 품질 점검

- 6개 배열이 모두 존재하고 각각 1개 이상의 항목을 갖는가
- `present` 항목에 원문값·정규화값·근거·위치가 있는가
- 정보 없음과 근거 부족이 구분되어 있는가
- 날짜 원문과 ISO 값이 동시에 보존되는가
- 상시·선착순·시각 없음·모호함·충돌을 일반 날짜로 억지 정규화하지 않았는가
- 검토 필요 항목에 사유 코드와 설명이 있는가
- 필드별 ID 접두어가 맞고 문서 내 ID가 중복되지 않는가
- 행동의 `dependency_item_ids`가 실제 항목을 가리키는가
- 대체서류 세트·번들·절의 AND/OR 연산자가 그룹 안에서 일관되는가

## 검증 실행

프로젝트 루트에서 `requirements.txt`의 의존성을 설치한 뒤
`python evaluation/validators/validate_examples.py`를 실행한다. 표준 JSON
Schema 검증에 더해 필드별 ID 접두어, 문서 내 ID 중복, 행동 참조 무결성,
잘못된 상태·날짜 조합의 거부 여부를 확인한다.

## 버전 변경 원칙

- 설명 보완이나 예시 추가는 패치 버전을 올린다.
- 선택 속성 추가는 마이너 버전을 올린다.
- 상태값 제거, 의미 변경, 필수 속성 변경은 메이저 버전을 올린다.
