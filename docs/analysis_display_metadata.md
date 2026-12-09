# AI 분석 결과 표시 정보 연동 가이드

## 1. 변경 개요

문서 목록 및 분석 결과 화면에서 활용할 문서 제목과 분석 통계를 AI 응답에 추가한다. 기존 6개 분석 필드 및 실패 처리 구조는 유지한다.

- 계약 버전: 0.1.1 → 0.1.2
- 분석 결과 스키마 버전: 1.0.0 유지
- API 경로: POST /api/v1/analyze 유지
- 요청 메타데이터 구조: 변경 없음

## 2. 신규 응답 필드

### 2.1 문서 제목

- 필드명: document_title
- 위치: 성공 응답 최상위
- 타입: string 또는 null
- 최대 길이: 255자
- 추출 방식: 파싱된 원문 구조 기반 규칙 추출
- 제목이 불명확하거나 추출에 실패한 경우 null 반환
- null인 경우 백엔드 또는 프론트엔드에서 원본 파일명 표시

### 2.2 문서 분석 통계

위치: execution_metadata.document_statistics

| 필드명 | 타입 | 설명 |
|---|---|---|
| page_count | integer / null | 확인 가능한 페이지 수 |
| table_count | integer / null | 확인 가능한 표 개수 |
| paragraph_count | integer / null | AI 분석 입력에 포함된 문단 단위 수 |
| ocr_page_count | integer / null | OCR 처리를 시도한 페이지 또는 이미지 수 |

모든 필드는 필수로 포함하며, 정수는 0 이상이어야 한다.

0은 해당 항목이 없음을 확인한 경우이고, null은 정확한 집계가 불가능하거나 정보가 확인되지 않은 경우이다.

paragraph_count는 전처리된 분석 단위의 개수이며, 원본 문서의 실제 문단 수와 다를 수 있다.

ocr_page_count는 OCR 성공 페이지 수가 아닌 OCR 시도 페이지 수이다.

## 3. 파일 형식별 통계 지원 범위

| 형식 | 페이지 | 표 | 분석 문단 | OCR |
|---|---|---|---|---|
| PDF | 지원 | null | 지원 | 지원 |
| DOCX | null | 지원 | 지원 | 0 |
| HWP | null | null | 지원 | 0 |
| 이미지 | 1 | null | 지원 | 1 |

## 4. 기존 분석 결과 활용

기존 analysis_result.fields 구조는 변경하지 않는다.

- 원문 근거: evidence_quote
- 원문 위치: source_location
- 원문 추출값: source_value
- 정규화 결과: normalized_value
- 검토 필요 여부: review_required
- 검토 사유 코드: review_reasons
- 검토 사유 설명: review_note

원문 강조 표시는 source_value가 evidence_quote에 실제로 포함되는 경우에 적용하는 것을 권장한다.

대표 마감일은 기존 백엔드 산정 로직을 유지하며, AI에서 별도 대표 마감일을 반환하지 않는다.

## 5. 예외 처리

문서 제목 추출 또는 통계 집계 과정에서 예외가 발생하더라도 핵심 분석 결과는 유지한다.

유효하지 않은 부가 정보는 null로 대체한다.

실패 응답에는 document_title 및 document_statistics를 포함하지 않는다. 기존 실패 응답 구조를 유지하고 계약 버전만 0.1.2로 변경한다.

## 6. 검증 결과

- 전체 회귀 테스트: 478개 통과
- 세부 테스트: 63개 통과
- 실제 API 계약 검증: 4회 중 4회 통과
- 실제 문서 분석: 4회 중 3회 성공
- 실제 텍스트 PDF 제목 및 통계 반환 확인
- 부가 정보 추출 예외 및 잘못된 반환값 복구 테스트 통과

## 7. 계약 스키마

- docs/schemas/legacy/analysis_success-0.1.2.schema.json
- docs/schemas/legacy/analysis_success-0.1.2.bundle.schema.json
- docs/schemas/legacy/analysis_failure-0.1.2.schema.json

백엔드 독립 검증에는 외부 참조가 통합된 성공 응답 번들 스키마 사용을 권장한다.

## 8. 알려진 한계

- OCR 인식 품질 및 블록 분리에 따라 제목이 일부만 추출되거나 null로 반환될 수 있다.
- PDF 및 HWP의 정확한 표 개수는 현재 제공하지 않는다.
- 실제 HWP 테스트에서 추론 실패 1건이 발생했으며, 정확한 원인은 추가 확인이 필요하다. 실패 응답 계약 검증은 통과하였다.
- 백엔드 저장 및 프론트엔드 표시까지 포함한 전체 연동 검증은 별도로 진행해야 한다.
- 현재 검증 결과는 추출 정확도 자체를 입증하는 평가 결과와 구분한다.