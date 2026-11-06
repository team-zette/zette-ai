# 입출력 계약 v0.1

- 상태: 결과 계약 확정; 최초 연동 합의는 별도 기준 문서 참조
- 계약 버전: `0.1.1`
- 결과 스키마 버전: `1.0.0`
- 확정일: 2026-10-31

## 1. 계약 구성

| 산출물 | 역할 |
|---|---|
| [`ai_backend_integration_contract.md`](ai_backend_integration_contract.md) | 최초 AI↔백엔드 연동의 합의·백엔드 결정·확인 필요·미결 사항 |
| [`ai_module_contract.md`](ai_module_contract.md) | AI·백엔드 책임 경계와 논리적 입출력 |
| [`success_result_contract.md`](success_result_contract.md) | 성공 결과, 근거, 검토 신호와 실행 메타데이터 |
| [`failure_result_contract.md`](failure_result_contract.md) | 실패 오류군, 재시도·재업로드 신호와 부분 실행 메타데이터 |
| [`analysis_success.schema.json`](schemas/analysis_success.schema.json) | 성공 결과 JSON Schema |
| [`analysis_failure.schema.json`](schemas/analysis_failure.schema.json) | 실패 결과 JSON Schema |
| [`analysis_success.json`](examples/analysis_success.json) | 공개 합성 성공·근거 부재·날짜 모호성 예시 |
| [`failures/`](examples/failures/) | 파싱, OCR, 구조 오류, 근거 없는 값, 시간초과 예시 |

## 2. 사례 검증 결과

| 검증 사례 | 계약 표현 | 검증 자료 |
|---|---|---|
| 정상 성공 | `status=success`와 여섯 핵심 필드 | `analysis_success.json` |
| 문서 내 정보 부재 | `item_status=not_found`, 값·근거 `null`, `document_scope` | 성공 예시의 신청 자격 |
| 날짜 모호성 | `date_type=ambiguous`, 원문 보존, 검토 사유 | 성공 예시의 후속 프로그램 기간 |
| 마감 시각 부재 | `date_type=time_unspecified`, `date_incomplete` | 성공 예시의 최종 마감 |
| 파싱 실패 | `parsing/PARSING_FAILED` | `parsing_failure.json` |
| OCR 실패 | `ocr/OCR_FAILED` | `ocr_failure.json` |
| 잘못된 구조화 출력 | `output_validation/OUTPUT_VALIDATION_FAILED` | `invalid_output_failure.json` |
| 근거 없는 추출값 | `output_validation/OUTPUT_VALIDATION_FAILED` | `ungrounded_output_failure.json` |
| 실행 시간초과 | `timeout/EXECUTION_TIMEOUT` | `timeout_failure.json` |

공개 예시는 실제 기관 문서나 비공개 라벨의 내용을 복제하지 않는 합성 데이터다.

## 3. 실제 정답 12건 검증

작업 2의 비공개 실제 정답 12건, 총 309개 항목을 다음 두 단계로 검증했다.

1. 정답표 스키마, ID·참조·상태·날짜 의미 규칙, 원본 해시와 등록표 정합성
2. 각 정답표의 여섯 필드를 성공 계약의 동기·비동기 봉투로 메모리에서 감싸
   성공 JSON Schema와 의미 규칙 검증

검증 결과는 실제 정답 12건과 동기·비동기 성공 봉투 24건 모두 통과했다.
비공개 원문, 정답 항목과 근거 인용문은 `docs/`에 복제하지 않았다.

이 검증은 기존 정답이 v0.1 계약으로 손실 없이 표현되는지 확인하는 구조적
표현 가능성 검증이다. 원문에서 값을 새로 추출해 정답과 비교하는 정확도 평가는
아니며, 성공 봉투의 실행 메타데이터는 검증용 고정값이므로 실제 실행값의 정확성을
검증하지 않는다.

검증 명령:

```bash
.venv/bin/python evaluation/validators/validate_dataset.py
.venv/bin/python docs/validators/validate_contract_dataset.py
```

## 4. 동기·비동기 일관성

성공·실패의 업무 본문은 두 연동 방식에서 동일하다.
최초 연동은 백엔드의 비동기 작업 관리와 AI 동기 호출을 결합하며,
AI 자체 비동기 API는 초기 범위에 포함되지 않는다. 이 절의 비동기 검증은
스키마의 표현 가능성 검증이다.

- 동기 호출: `request_context.ai_execution_id=null`
- 비동기 호출: 제출 시 발급한 `ai_execution_id` 사용
- 그 외 요청·파일·결과 또는 오류·실행 메타데이터 구조는 동일

검증기는 실제 정답 성공 봉투 24건과 공개 실패 봉투 10건을 동기·비동기 형태로
검증하고, `ai_execution_id`를 제외한 본문이 동일한지 비교한다.

## 5. v0.1 확정 시 조정 사항

- 실제 정답에서 “접수기간은 없음, 다른 목적 기간은 있음” 사례를 확인했다.
  `not_applicable`은 배열의 유일한 항목으로 유지하되, 범위를 명시한
  `not_found`는 다른 독립 항목과 공존하도록 정답표 의미 규칙을 조정했다.
- 실제 모호한 날짜가 `date_incomplete`를 사용하는 사례를 확인했다.
  `ambiguous`는 원인에 따라 모호성·날짜 불완전·문맥 부족·정규화 불확실 사유
  중 하나를 요구하도록 조정했다.
- 성공·실패 파일 메타데이터를 선언 MIME, 감지 MIME, 감지 파일 유형으로 맞췄다.
- 성공·실패 모두 공급자 usage가 없거나 일부만 있는 상태를 표현하도록 했다.
- 확정된 입력·삭제·초안 정책을 기능명세와 일치시키고, 처리시간 합계 강제를
  독립 계측 의미에 맞게 완화했다.

## 6. 자동 검증

```bash
.venv/bin/python docs/validators/validate_contract_examples.py
.venv/bin/python docs/validators/validate_failure_examples.py
.venv/bin/python evaluation/validators/validate_examples.py
.venv/bin/python evaluation/validators/validate_dataset.py
.venv/bin/python docs/validators/validate_contract_dataset.py
```

현재 검증 범위:

- 공개 성공 예시 1건과 음성 테스트 10건
- 공개 실패 예시 5건, 동기·비동기 실패 봉투 10건
- 오류군·상위 코드 매핑 49건과 실패 음성 테스트 14건
- 공개 정답표 예시·근거·음성 테스트
- 비공개 실제 정답 12건, 309개 항목
- 실제 정답 기반 동기·비동기 성공 봉투 24건

## 7. AI·백엔드 연동 협의 미결 항목

최신 결정과 미결 항목은 [AI↔백엔드 최소 연동 계약](ai_backend_integration_contract.md)을
기준으로 한다. 최초 호출의 HTTP 경로·multipart 전달, 3분 측정 범위와
`deadline_at`, 삭제 책임 및 초기 내부 접근 제한은 결정됐다. 상세 상태코드와
하위 오류 코드, 메타데이터 세부 규칙, 미지원 버전 거부 방식, 재시도 횟수·간격,
취소 전달과 삭제 확인 방식 등은 미결이다. AI 비동기 API는 최초 연동 범위가 아니다.
