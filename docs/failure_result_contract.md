# AI 분석 실패·오류·예외 계약

- 문서 상태: `v0.2` 배포 게이트 대기
- 계약 스키마: `0.2.0`
- 결과 스키마: `1.1.0`
- 상위 문서: [`ai_module_contract.md`](ai_module_contract.md)
- JSON Schema: [`schemas/analysis_failure.schema.json`](schemas/analysis_failure.schema.json)
- 예시 디렉터리: [`examples/failures/`](examples/failures/)

## 1. 실패의 의미

`status=failure`는 한 번의 AI 실행이 소비 가능한 성공 결과를 만들지 못하고
종료되었다는 뜻이다. 이는 백엔드 분석 작업의 최종 실패를 확정하라는 명령이
아니다. 백엔드는 현재 작업 상태, 실행 시도 횟수, 남은 시간 예산과 운영 정책을
함께 보고 재시도, 사용자 재업로드 요청 또는 최종 실패를 결정한다.

AI 모듈은 동일 실행에서 성공 결과와 실패 결과를 함께 반환하지 않는다. 부분
추출값은 이번 실패 계약에 포함하지 않으며 저장·노출 정책은 AI·백엔드 연동 협의의 미결
항목으로 유지한다.

`coverage`와 `unverified`를 소비하는 새 성공 계약이 외부 합의를 통과하기 전에는,
부분 OCR 실패를 성공 결과의 `not_found`로 바꾸지 않는다. 해당 실행은 `OCR_FAILED`로
fail-closed 처리하며 실패 봉투에 부분 fields를 섞지 않는다.

## 2. 공통 실패 구조

| 속성 | 필수 | 의미 |
|---|---|---|
| `contract_schema_version` | 예 | 성공·실패 봉투 계약의 구조 버전 |
| `result_schema_version` | 예 | 생성하려 했던 결과 구조의 버전 |
| `status` | 예 | 실패 결과에서는 항상 `failure` |
| `request_context` | 예 | 분석 작업·실행 시도·비동기 AI 실행 식별 정보 |
| `file` | 예 | 실패 시점까지 확인된 입력 파일 정보 |
| `error` | 예 | 상위 오류군, 코드, 진단 메시지와 후속 판단 신호 |
| `execution_metadata` | 예 | 실패 시점까지의 버전·호출·단계별 실행 정보 |

`analysis_job_id`와 `attempt_id`는 백엔드가 전달한 값을 그대로 반환한다.
동기 호출의 `ai_execution_id`는 `null`이고 비동기 실행은 발급된 식별자를
반환한다. `result_schema_version`은 결과를 만들지 못했더라도 어떤 결과 계약을
목표로 실행했는지 나타낸다.
한 분석 작업의 재시도는 같은 `analysis_job_id`와 서로 다른 `attempt_id`를
사용한다. 따라서 작업 식별자 자체는 여러 실패 결과에 반복될 수 있다.

입력 검증이 일찍 실패하면 실제 파일 유형·MIME이나 해시를 확인하지 못할 수
있으므로 `detected_file_type`, `detected_media_type`, `sha256`은 `null`일 수
있다. `original_filename`은 요청 상관관계를 위해 항상 보존한다.

분석 작업·시도 식별자와 원본 파일명은 AI 모듈 호출을 구성하기 위한 최소
사전조건이다. 이 값이 없으면 실패 봉투 자체를 원래 작업과 안전하게 연결할 수
없으므로 AI 오류군이 아니라 전송 계층의 잘못된 요청으로 거부한다. 최초 연동에서
거부 응답은 `{ code, message }` 구조이며 원본 파일명 누락은 HTTP 400이다.
다른 거부 사유의 상세 상태코드와 하위 코드는 미결이다. `input_validation`은 이 최소 봉투를 접수한 뒤 파일 접근,
정책, 무결성과 실제 콘텐츠를 검사하는 단계의 실패를 뜻한다.

## 3. 상위 오류군

| `category` | 상위 `code` | 분류 기준 | 일반적인 재업로드 판단 |
|---|---|---|---|
| `input_validation` | `INPUT_VALIDATION_FAILED` | 최소 요청 봉투 접수 후 파일 접근, 허용 정책, 암호화 여부 또는 기본 무결성 검증 실패 | 입력 파일 자체 문제면 필요할 수 있음 |
| `parsing` | `PARSING_FAILED` | 지원 형식의 비암호화 파일이지만 컨테이너·문서 구조나 분석 가능한 페이지를 읽지 못함 | 손상 파일이면 필요 |
| `ocr` | `OCR_FAILED` | 이미지 또는 스캔 페이지의 OCR 단계가 텍스트를 만들지 못함 | 저화질 원본이면 필요, 일시 장애면 불필요 |
| `inference` | `INFERENCE_FAILED` | Gemini 호출·응답 생성 단계에서 결과를 얻지 못함 | 일반적으로 불필요 |
| `output_validation` | `OUTPUT_VALIDATION_FAILED` | Gemini 응답의 구조, 값·근거·참조 무결성이 결과 계약을 만족하지 못함 | 일반적으로 불필요 |
| `timeout` | `EXECUTION_TIMEOUT` | AI 실행 또는 단계가 전달받은 실행 제한시간을 초과함 | 일반적으로 불필요 |
| `internal` | `INTERNAL_ERROR` | 위 오류군으로 안전하게 분류할 수 없는 예기치 않은 모듈 내부 실패 | 일반적으로 불필요 |

상위 코드 일곱 개는 백엔드가 안정적으로 분기하기 위한 계약이다. 세부 원인별
하위 코드는 이 실패 계약에서 확정하지 않는다.

## 4. 분류 우선순위와 경계

오류가 겹쳐 보일 때는 다음 기준으로 한 개의 상위 오류군만 반환한다.

1. 제한시간 도달로 실행을 중단했다면 실패 단계와 무관하게 `timeout`이다.
2. 제한시간 전에 명시적인 단계 오류를 확인했다면 해당 단계 오류군을 사용한다.
3. 파일 접근·정책·무결성·암호화 사전검사 실패는 `input_validation`이다.
4. 사전검사를 통과한 파일의 컨테이너·문서 구조를 여는 실패는 `parsing`이다.
5. 이미지에서 글자를 추출하는 실패는 `ocr`이다.
6. Gemini 호출 자체의 실패는 `inference`다.
7. Gemini 응답을 받은 뒤 JSON 구조, 정규화값, 근거 또는 참조를 거부하면
   `output_validation`이다.
8. 위 기준으로 분류할 수 없는 예상 밖 코드 결함만 `internal`로 둔다.

예를 들어 근거 인용문이 원문에 존재하지 않는 값은 OCR 실패가 아니라
`output_validation`이다. OCR이 빈 문자열을 반환한 원인이 명확하다면 `ocr`,
정상 추출 텍스트를 Gemini가 처리하지 못했다면 `inference`를 사용한다.
PDF에 텍스트 계층이 없어도 이미지 페이지가 있으면 실패가 아니라 OCR로
정상 분기한다. 컨테이너를 열 수 없거나 텍스트·이미지 페이지가 모두 없어
분석 대상을 구성할 수 없을 때만 `parsing` 실패다.

전처리는 별도 상위 오류군이 아니다. 정상 파싱·OCR 결과를 정제·분할하는
내부 변환에서 예상하지 못한 실패가 나면 `internal`, 제한시간에 도달하면
`timeout`으로 분류하고 `failed_stage=preprocessing`을 사용한다.

## 5. 오류 객체

| 속성 | 규칙 |
|---|---|
| `category` | 일곱 상위 오류군 중 하나 |
| `code` | 오류군과 일대일 대응하는 상위 코드 |
| `message` | 운영자·개발자용 안전한 진단 요약, 1~500자 |
| `retryable` | 동일 입력으로 새 실행을 시도하면 성공할 가능성이 있는지에 대한 AI 진단 |
| `requires_reupload` | 현재 파일 대신 사용자에게 새 파일 제공을 요청할 필요가 있는지에 대한 AI 진단 |
| `failed_stage` | 실패가 관측된 실행 단계 |

`message`는 사용자에게 직접 표시하는 문구가 아니다. 원문, 개인정보, Gemini
응답 전문, 스택 추적 또는 자격 증명을 포함하지 않는다. 사용자 노출 문구와
다국어 정책은 백엔드가 AI·백엔드 연동 협의 후 관리한다.

### 5.1 재시도와 재업로드 신호

두 불리언은 서로 독립적이며 명령이 아니다.

| `retryable` | `requires_reupload` | 해석 |
|---|---|---|
| `true` | `false` | 같은 입력의 새 실행이 성공할 수 있음 |
| `false` | `true` | 같은 입력 재시도보다 사용자 파일 교체가 필요함 |
| `true` | `true` | 일시 장애 재시도가 가능하지만 반복 실패 시 새 파일도 필요할 수 있음 |
| `false` | `false` | 자동 재시도·재업로드로 해결된다고 판단할 근거가 없음; 운영 정책으로 처리 |

백엔드만 작업 단위 재시도를 시작한다. AI 모듈은 `retryable=true`여도 스스로
새 작업이나 실행 시도를 제출하지 않는다. `requires_reupload=true`도 사용자
문구를 확정하지 않으며 백엔드가 적절한 안내로 변환한다.

동일 입력 재시도는 백엔드가 실패·시간초과를 최종 확정하기 전 현재 분석 작업에
필요한 입력이 백엔드에 남아 있는 동안에만 가능하다. 백엔드는 재시도 시 입력을
다시 제공한다. AI가 생성한 복사본·변환본·중간 산출물·임시 파일은 각 실행 종료 시
정리하고 재사용하지 않는다. 백엔드는 정상 완료 또는 최종 실패·시간초과 시 원본과
자신의 임시 파일을 삭제한다. 이후 사용자가 다시 시도하려면 파일을 다시 업로드한다.

## 6. 실패 실행 메타데이터

실패에서도 가능한 범위까지 성공 계약과 같은 관측 정보를 반환한다.

| 속성 | 실패 시 규칙 |
|---|---|
| `analysis_version` | 실행한 분석 파이프라인 버전, 항상 기록 |
| `preprocessing_version` | 구성된 전처리 버전, 실행 전 실패해도 기록 |
| `gemini_model_id` | Gemini를 한 번 이상 호출했으면 실제 모델 ID, 아니면 `null` |
| `inference_call_count` | Gemini 호출 시도 수, 호출 전 실패면 `0` |
| `usage_status` | usage 미제공 `not_available`, 일부 호출만 제공 `partial`, 전부 제공 `complete` |
| `input_tokens` | usage가 있으면 제공된 호출의 입력 토큰 합계, 없으면 `null` |
| `started_at` | AI 실행 시작 벽시계 시각 |
| `failed_at` | 실패 결과 확정 벽시계 시각 |
| `total_duration_ms` | 단조 시계로 측정한 실행 경과시간 |
| `stage_durations` | 모든 단계의 상태와 측정 시간 |

단계 상태는 `not_started`, `completed`, `skipped`, `failed` 중 하나다.
`not_started`와 `skipped`의 시간은 `0`이다. `failed_stage`와 같은 단계 하나가
`failed`여야 하며 다른 단계가 동시에 `failed`여서는 안 된다.
`total_duration_ms`는 실행 시작부터 실패 확정까지 단조 시계로 독립 측정한 전체
벽시계 경과시간이고, 각 단계 시간은 해당 단계의 계측 구간에서 누적한 값이다.
비계측 구간과 병렬·중첩 계측이 있을 수 있어 합계 일치를 강제하지 않지만 개별
단계 시간은 전체 실행시간보다 클 수 없다.
실패 이전 단계는 `completed` 또는 분기상 `skipped`, 실패 이후 단계는
`not_started`여야 한다. 추론 단계가 `completed`·`failed`이면 호출 시도 수가
1 이상이어야 하고, `not_started`·`skipped`이면 호출 시도 수는 `0`이어야 한다.

PDF·이미지 OCR은 파서 호출 내부에서 수행되므로 OCR 실패에서는 파서 호출의
확인 가능한 중첩 구간을 `parsing=completed`, `ocr=failed`로 투영할 수 있다.
부분 OCR 경고로 fail-closed를 결정하면 `ocr=failed`에서 실행을 끝내고
`preprocessing` 이후 단계는 `not_started`로 둔다.

호출 요청이 공급자에 거부되거나 네트워크·공급자 시간초과가 발생하면 호출
시도 수는 1 이상이어도 usage가 없을 수 있다. 이때 `usage_status=not_available`,
`input_tokens=null`로 기록한다. 일부 호출만 usage를 반환한 다중 호출 실패는
`partial`과 확인 가능한 합계로 표현한다.

## 7. 시간초과의 의미

`EXECUTION_TIMEOUT`은 AI 모듈이 전달받은 실행 마감시각 또는 내부 단계 제한을
넘었다고 진단한 실패다. 백엔드 분석 작업의 최종 `timed_out` 상태와는 다르다.

- 백엔드는 AI 실패 응답이 없어도 자체 시계로 3분 제한을 확정할 수 있다.
- AI 시간초과 응답이 3분 전에 도착해도 백엔드는 남은 예산과 정책에 따라
  재시도할 수 있다.
- 백엔드가 이미 종료한 작업에 늦게 도착한 시간초과 응답은 최종 상태를
  변경하지 않는다.

3분은 백엔드가 업로드·기본 검증 후 작업을 수락한 시점부터 대기·전송·AI 분석과
재시도·결과 검증과 저장까지 적용한다. 백엔드는 시간대가 포함된 절대 `deadline_at`을
전달하고 재시도에도 유지하며, AI는 수신 시 남은 시간을 계산한다. 구체적인 반환
여유 시간과 단계 제한 값은 미결이다.

## 8. 예시

| 사례 | 파일 | 핵심 판단 |
|---|---|---|
| 손상된 문서 파싱 실패 | [`parsing_failure.json`](examples/failures/parsing_failure.json) | 재시도 불가, 재업로드 필요 |
| 일시적 OCR 실패 | [`ocr_failure.json`](examples/failures/ocr_failure.json) | 같은 입력 재시도 가능 |
| 잘못된 구조화 출력 | [`invalid_output_failure.json`](examples/failures/invalid_output_failure.json) | 출력 검증 실패, 재시도 가능 |
| 근거 없는 추출값 | [`ungrounded_output_failure.json`](examples/failures/ungrounded_output_failure.json) | 출력 검증 실패, 재시도 가능 |
| AI 실행 시간초과 | [`timeout_failure.json`](examples/failures/timeout_failure.json) | 실행 진단이며 백엔드 최종 판정과 구분 |

입력 검증, Gemini 추론, 내부 오류도 같은 스키마와 상위 코드로 표현할 수 있다.

## 9. 이번 계약에서 확정하지 않는 하위 코드

다음 세부 원인은 필요성이 확인된 후보일 뿐 코드명, 재시도 기본값과 HTTP
상태코드를 이번 계약에서 확정하지 않는다.

- 입력 검증: 파일 접근 URL 만료, 권한 거부, 저장소 일시 장애, 크기 초과, 형식 불일치, 암호화·비밀번호 보호
- 파싱: 손상된 컨테이너, 지원하지 않는 문서 버전, 분석 가능한 텍스트·이미지 페이지 없음
- OCR: 저화질, 지원하지 않는 언어, OCR 서비스 일시 장애, 페이지별 부분 실패
- Gemini 추론: 요청 거부, 할당량, 공급자 제한, 안전 필터, 응답 중단
- 출력 검증: JSON 파싱, 스키마 위반, 근거 불일치, 참조 무결성, 값 환각
- 시간초과: 전체 실행 제한, 단계 제한, 공급자 호출 제한
- 내부 오류: 전처리 실패, 구성 누락, 직렬화 오류, 메모리·리소스 고갈, 예상하지 못한 예외
- 실행 제어: 사용자·백엔드 취소, 의존 서비스 중단, 업스트림 usage 미제공

취소는 현재 비동기 AI 실행 상태 `cancelled`와의 관계가 미결이므로 실패 상위
오류군으로 확정하지 않는다. 의존 서비스 장애와 usage 미제공도 기존 상위군에
귀속할지 별도 하위 코드로 둘지 AI·백엔드 연동 협의에서 결정한다.

기존 실패 계약은 지원하지 않는 요청 결과 스키마 버전을 `input_validation`으로
만들지 않고 계약 선택 전 전송 계층에서 거부하도록 정했다. 반면 [최신 연동 계약](ai_backend_integration_contract.md#62-요청-필드)은
요청 거부와 실패 응답 중 처리 방식을 확인 필요로 둔다. 이는 버전 선택 시점,
HTTP 응답과 실패 봉투 생성에 영향을 미치므로 확인 전 어느 방식을 최종 확정하지
않는다. 요청 버전의 별도 에코 여부도 미결이다. 기존 결과 스키마는 변경하지 않는다.

하위 코드를 확정할 때는 상위 코드와 별도 속성으로 추가하고 기존 `message`를
기계 분기용으로 사용하지 않는다.

## 10. 검증

프로젝트 루트에서 다음 명령으로 실패 예시와 의미 불변조건을 검증한다.

```bash
.venv/bin/python docs/validators/validate_failure_examples.py
```
