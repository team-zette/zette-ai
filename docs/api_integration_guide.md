# Zette AI 분석 API 연동 가이드

## 1. 개요

백엔드에서 전달받은 문서를 AI 분석 모듈에서 처리하고, 구조화된 분석 결과를 JSON 형태로 반환한다.

- API Framework: FastAPI
- Contract Version: 0.1.1
- Result Schema Version: 1.0.0
- 처리 방식: 동기 HTTP 요청·응답
- 지원 파일: PDF, HWP, DOCX, PNG, JPG, JPEG
- 최대 파일 크기: 25MB

## 2. 실행 방법

```bash
pip install -r requirements.txt
```

환경 변수에 `GEMINI_API_KEY`를 설정한다. OCR 실행에 필요한 Tesseract 및 한국어 언어 데이터도 설치되어 있어야 한다.

```bash
python -m uvicorn api.app:app --host 127.0.0.1 --port 8001
```

- Swagger UI: http://127.0.0.1:8001/docs
- Health Check: GET /health

## 3. 분석 요청

- Method: POST
- Endpoint: /api/v1/analyze
- Content-Type: multipart/form-data

| 필드 | 타입 | 설명 |
|---|---|---|
| file | File | 분석 대상 원본 문서 |
| metadata | JSON String | 분석 요청 메타데이터 |

### Metadata 예시

```json
{
  "analysis_job_id": "job_001",
  "attempt_id": "attempt_001",
  "requested_at": "2026-12-07T02:00:00+09:00",
  "result_schema_version": "1.0.0",
  "language": "ko",
  "timezone": "Asia/Seoul",
  "deadline_at": "2026-12-07T02:03:00+09:00"
}
```

실제 요청 시 requested_at과 deadline_at은 요청 시점에 맞게 설정한다.

## 4. 응답 처리

| HTTP 상태 | 구분 | 처리 방법 |
|---|---|---|
| 200 | success | 분석 결과 저장 및 후속 처리 |
| 200 | failure | 실패 코드 및 재시도 가능 여부 확인 |
| 400 | REQUEST_REJECTED | 요청 정보 및 파일 확인 |
| 500 | INTERNAL_ERROR | AI 서비스 내부 오류 확인 |

일부 추출 항목이 누락되거나 사용자 검토가 필요한 경우에도 정상 분석 결과로 반환될 수 있다.

## 5. 결과 스키마

성공 응답 검증에는 외부 참조가 통합된 다음 JSON Schema를 사용한다.

- 성공: `docs/schemas/legacy/analysis_success-0.1.1.bundle.schema.json`
- 실패: `docs/schemas/legacy/analysis_failure-0.1.1.schema.json`

## 6. 처리 책임

### AI 모듈

- 문서 파싱 및 OCR
- 전처리 및 Gemini 기반 정보 추출
- 원문 근거 복원 및 결과 검증
- 분석 성공·실패 응답 반환
- AI 모듈에서 생성한 임시 파일 정리
- deadline_at 기반 실행 시간 제한 확인

### 백엔드

- 사용자 요청 및 분석 작업 상태 관리
- 원본 문서 저장 및 관리
- 분석 요청 및 재시도 관리
- 응답 스키마 검증 및 결과 저장
- 전체 분석 제한 시간 관리
- 만료된 요청의 응답 및 이전 시도의 응답 처리

재시도 시 analysis_job_id와 deadline_at은 유지하고 attempt_id는 변경한다.

## 7. 테스트 방법

```bash
python -m pytest tests/test_analysis_api.py tests/test_contract_bundle.py -q
```

실제 AI API 호출 검증:

```bash
python scripts/check_live_analysis_api.py samples/test_notice.pdf
```

실제 호출에는 Gemini API 사용량이 발생한다.

## 8. 검증 현황 및 후속 작업

- 실제 문서 7건에 대한 API 응답 계약 검증 완료
- 회귀 테스트 432건 및 하위 테스트 63건 통과
- 최종 일관성 검증 복구 후 관련 테스트 113건 통과
- Windows 심볼릭 링크 권한 문제로 보안 테스트 2건 추가 검증 필요
- 일부 PDF의 원문 근거 추출 실패 및 이미지 OCR 품질 개선 필요
- 동일 근거가 여러 문단에 존재하는 경우의 내부 위치 추적 정책 검토 필요
- 실제 백엔드 서버와의 통합 테스트 및 배포 환경 설정 필요

## 파일 형식 검증 및 HTTP Timeout 처리 정책

### 파일 형식 검증

파일 확장자뿐만 아니라 실제 파일 시그니처와 주요 내부 구조를 검증한다.

- PDF: PDF 헤더 확인
- PNG/JPEG: 파일 시그니처 확인
- DOCX: ZIP 컨테이너 및 주요 Word 내부 구성 파일 확인
- HWP: OLE 컨테이너 및 HWP 전용 FileHeader 확인

파일 형식이 일치하지 않는 경우 AI 분석을 시작하지 않고 HTTP 400 및 `REQUEST_REJECTED`를 반환한다.

해당 검증은 파일 형식 위조를 조기에 차단하기 위한 것으로, 파일 전체의 무결성이나 악성 파일 여부를 보장하지 않는다. 세부적인 문서 손상 및 암호화 여부는 기존 파서에서 처리한다.

### HTTP Timeout 및 작업 종료 정책

백엔드의 HTTP 요청 Timeout 또는 연결 종료가 이미 실행 중인 AI 분석 스레드의 즉시 종료를 보장하지는 않는다.

AI 모듈은 요청에 포함된 `deadline_at`을 기준으로 다음과 같이 실행 시간을 제어한다.

- 분석 단계 전환 시 잔여 시간 확인
- OCR 호출 시 잔여 시간 기반 Timeout 적용
- Gemini API 호출 시 잔여 시간 기반 SDK Timeout 적용
- 시간 초과 감지 시 `EXECUTION_TIMEOUT` 반환

단, 실행 중인 일부 동기 처리 작업의 즉각적인 강제 종료는 보장하지 않는다.

AI 모듈이 생성한 임시 파일은 분석 작업이 실행되는 동안 유지되며, 작업 종료 후 정리된다.

백엔드는 전체 작업의 마감 시각과 요청 상태를 관리하고, 마감 이후 도착한 분석 결과가 반영되지 않도록 처리해야 한다.

### 검증 결과

- 기존 API 및 파일 형식 위조 검증 테스트 23건 통과
- 샘플 파일 23건 검사: 21건 허용, 손상 파일 2건 거절
- API 및 분석 실행·오류 처리 관련 테스트 47건 통과
- 실제 로컬 HTTP 연결 기반 Timeout 재현 테스트 통과
- HTTP Timeout 이후 실행 중인 작업의 임시 파일 유지 및 작업 종료 후 삭제 확인

HTTP Timeout 재현 테스트는 실제 HTTP 서버를 사용하되 AI 분석 함수는 Mock으로 대체하여 검증하였다.