# Gemini 정보 추출 실행 안내

문서 조각과 프롬프트 v1을 Gemini에 전달하여 필요한 정보를 추출하고, 결과를 입출력 계약에 정의된 최종 JSON 스키마로 변환·검증하는 모듈(`ai/gemini_extractor.py`)의 실행 방법을 안내한다.

본 문서는 개발 환경 설정, 실행 및 테스트 방법, 오류 분류, API 호출 측정 결과, 알려진 한계와 보안 주의사항을 설명한다.

## 1. 준비

Python 3.12 기준으로 개발했으며, 모든 명령어는 프로젝트 루트 디렉터리에서 실행한다.

Windows PowerShell 기준:

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
```

`.env` 파일을 열어 필요한 환경변수를 설정한다.

| 항목 | 필수 여부 | 설명 |
|---|---|---|
| `GEMINI_API_KEY` | 필수 | Gemini API 호출에 사용하는 개발용 API 키 |
| `GEMINI_MODEL` | 선택 | 기본값 `gemini-3.5-flash-lite` |
| `GEMINI_DEBUG_DIR` | 선택 | 승인된 합성 개발 또는 내부 평가 실행의 진단 저장소. 이 값만으로는 저장하지 않음 |
| `GEMINI_RETURN_MARGIN_SEC` | 선택 | 작업 마감시각 전에 백엔드 검증 및 저장을 위해 확보하는 시간(초). 기본값 10 |
| `GEMINI_PRICE_INPUT_PER_M` | 선택 | 입력 토큰 100만 개당 가격(USD) |
| `GEMINI_PRICE_OUTPUT_PER_M` | 선택 | 출력 토큰 100만 개당 가격(USD) |

**주의사항**

- API 키는 소스코드에 직접 작성하지 않는다.
- `.env` 파일은 Git 저장소에 커밋하지 않는다.
- API 키를 로그, 채팅, 이슈 또는 PR 본문에 포함하지 않는다.
- 일반 서비스 실행은 `GEMINI_DEBUG_DIR`이 있어도 원시 모델 응답이나 추출 결과를 저장하지 않는다. 저장은 호출자가 `synthetic_development` 또는 `internal_evaluation` 범위를 명시한 비운영 실행에만 허용된다.
- 기본 모델명은 실제 실행 코드의 환경변수 처리와 일치하는지 확인해야 한다.

## 2. 실행 방법

### 2.1 Gemini 정보 추출 실행

프로젝트 루트에서 다음 명령어를 실행한다.

```powershell
python -m ai.gemini_extractor multiple_schedules
python -m ai.gemini_extractor missing_information
python -m ai.gemini_extractor conflicting_deadlines
```

각 명령어는 합성 테스트 문서를 입력으로 사용하여 Gemini API를 호출한다.

정상적으로 실행되면 다음 정보가 출력된다.

- `PASS: Gemini 응답 검증 완료!`
- 사용한 Gemini 모델
- API 호출 시간
- 입력 및 출력 토큰 수
- 설정된 토큰 단가에 따른 예상 비용
- 최종 추출 JSON

최종 결과는 중간 추출 JSON을 정규화한 후 스키마, 원문 근거 및 필드 간 일관성 검증을 거친 데이터다.

단, 검증 통과는 추출된 항목의 형식과 근거가 유효하다는 의미이며, 문서에 존재하는 모든 항목을 빠짐없이 추출했다는 것을 보장하지는 않는다.

### 2.2 마감시각 처리 확인

마감시각 처리를 확인하려면 마감까지 남은 시간을 초 단위로 두 번째 인자에 전달한다.

```powershell
python -m ai.gemini_extractor multiple_schedules 1
```

반환 여유 시간이 기본값인 10초로 설정되어 있다면, 남은 시간이 1초인 경우 Gemini API를 호출하지 않고 시간초과 오류로 종료하는 것이 정상이다.

이 기능은 제한된 처리 시간 안에서 API 호출뿐 아니라 후속 검증과 결과 저장을 위한 시간을 확보하기 위해 사용한다.

### 2.3 자동 테스트 실행

API를 호출하지 않는 기존 자동 테스트는 다음 명령어로 실행한다.

```powershell
python -m ai.test_extraction_normalizer
python -m ai.test_grounding
python -m ai.test_api_errors
```

각 테스트의 주요 확인 대상은 다음과 같다.

| 테스트 모듈 | 주요 확인 내용 |
|---|---|
| `ai.test_extraction_normalizer` | 중간 JSON의 정규화 및 최종 필드 구조 |
| `ai.test_grounding` | 원문 인용, 문단 위치, 날짜 후보 등 근거 검증 |
| `ai.test_api_errors` | API 호출 실패, 사용량 초과, 서버 오류 등 예외 처리 |

Python 문법 검사는 다음 명령어로 수행할 수 있다.

```powershell
python -m py_compile ai/gemini_extractor.py ai/extraction_normalizer.py ai/extraction_validator.py ai/extraction_errors.py ai/evaluate_extraction.py
```

위 테스트들은 실제 Gemini API 호출을 대체하거나 모의 응답을 사용하는 부분이 있으므로, 자동 테스트 통과만으로 실제 API 연동이 모두 정상이라고 단정할 수는 없다.

### 2.4 저장된 결과 평가

저장된 성공 결과가 있는 경우 다음 명령어로 정답 JSON과 비교할 수 있다.

```powershell
python -m ai.evaluate_extraction missing_information
```

이 명령어는 저장된 결과를 평가하며 Gemini API를 새로 호출하지 않는다.

평가는 각 필드의 상태, 핵심 의미 속성, 세부 속성 및 중복 가능성을 확인한다. 단순히 스키마를 통과했는지 확인하는 것과 달리, 기대 결과와 실제 추출 결과의 차이를 파악하는 데 사용한다.

## 3. 오류 분류

Gemini 정보 추출 단계에서 발생하는 오류는 연동 계약에 정의된 오류 코드로 분류한다.

| 오류 코드 | 의미 | 발생 예시 |
|---|---|---|
| `INFERENCE_FAILED` | Gemini 추론 또는 API 호출 실패 | 서버 오류, 사용량 초과(429), 잘못된 요청, 빈 응답 |
| `EXECUTION_TIMEOUT` | 실행 시간초과 | API 호출 제한시간 초과, 작업 마감시각 경과 |
| `OUTPUT_VALIDATION_FAILED` | 모델 출력 검증 실패 | 잘못된 JSON, 스키마 불일치, 원문에 없는 인용 |
| `INPUT_VALIDATION_FAILED` | 입력 조건 불충족 | 전체 문서가 아닌 입력, 잘못된 `deadline_at` |
| `INTERNAL_ERROR` | 서비스 설정 또는 내부 처리 문제 | API 키 누락, 인증 오류 |

오류 객체는 다음 정보를 제공한다.

- `code`: 연동 계약에서 정의한 오류 코드
- `reason`: 구체적인 오류 발생 사유
- `retryable`: 해당 오류의 재시도 가능 여부

`retryable=True`는 재시도할 수 있는 유형의 오류라는 의미이며, 자동 재시도가 반드시 수행된다는 뜻은 아니다.

실제 재시도 횟수와 정책은 Gemini 호출 로직 및 백엔드 연동 정책에 따라 결정된다.

또한 최종 실패 응답의 `category`, `failed_stage` 등 추가 필드는 `failure_result_contract.md`에 정의된 기준에 따라 연동 계층에서 구성한다.

## 4. Gemini API 호출 측정 결과

모델: `gemini-3.5-flash-lite`

합성 테스트 문서 3개를 대상으로 실제 Gemini API를 호출하여 응답 시간, 토큰 사용량 및 예상 비용을 측정했다.

| 테스트 문서 | 호출 시간 | 입력 토큰 | 출력 토큰 | 예상 비용 |
|---|---:|---:|---:|---:|
| `multiple_schedules` | 3.80초 | 5,078 | 1,671 | $0.005701 |
| `conflicting_deadlines` | 3.72초 | 4,348 | 1,219 | $0.004352 |
| `missing_information` | 2.44초 | 3,539 | 638 | $0.002657 |
| **합계** | **9.96초** | **12,965** | **3,528** | **$0.012710** |

예상 비용은 실행 환경에 설정된 입력·출력 토큰 단가를 기준으로 계산한 값이다. 실제 청구 금액과 차이가 있을 수 있다.

API 응답 시간과 토큰 사용량은 호출 시점, 입력 문서, 모델 응답 등에 따라 달라질 수 있다.

### 4.1 테스트별 검증 결과

**① `multiple_schedules`**

최초 Gemini API 호출에서는 실행사항의 `source_value`와 원문 근거가 일치하지 않아 검증에 실패했다.

이후 원문 인용 복구 로직을 수정하고 저장된 중간 응답을 재검증하여 통과했다.

**② `conflicting_deadlines`**

최초 Gemini API 호출에서는 검토 사유 값 `conflict`가 최종 스키마의 허용값과 일치하지 않아 검증에 실패했다.

이후 정규화 단계에서 `conflict`를 `conflicting_source`로 변환하도록 수정하고, 저장된 중간 응답을 재검증하여 통과했다.

**③ `missing_information`**

실제 Gemini API 호출 후 정규화, 스키마 검증, 원문 근거 검증 및 필드 간 일관성 검증을 통과했다.

### 4.2 검증 범위 및 주의사항

위 측정값은 실제 Gemini API 호출 결과를 기반으로 한다.

다만 `multiple_schedules`와 `conflicting_deadlines`는 최초 호출 후 발견된 오류를 수정하고 저장된 응답을 재검증한 결과다. 수정된 전체 코드를 사용해 두 문서를 다시 API 호출한 결과는 아니다.

또한 테스트에 사용한 문서는 합성 예시이며, 실제 공공기관 공고문에 대한 추출 정확도와 안정성은 별도로 검증해야 한다.

따라서 현재 결과는 API 호출 및 정규화·검증 기능의 개발 단계 테스트 결과로 해석해야 한다.

## 5. 알려진 한계

### 5.1 추출 누락 검출의 한계

현재 검증 로직은 다음 항목을 중심으로 결과의 유효성을 확인한다.

- JSON 스키마 및 필수 속성
- 원문 인용과 문단 위치
- 날짜 후보와 추출 날짜의 일치 여부
- 필드 간 참조 및 일관성

그러나 Gemini가 문서에 존재하는 실행사항이나 제출 서류를 아예 추출하지 않은 경우, 형식 검증만으로는 이를 모두 발견하기 어렵다.

따라서 정답 JSON과의 비교 평가(`ai/evaluate_extraction.py`)를 함께 수행해야 한다.

### 5.2 전체 문서 입력 조건

현재 추출 기능은 `document_complete: true`인 전체 문서 입력을 전제로 한다.

전체 문서가 제공되지 않으면 누락 항목을 확정할 수 없으므로 입력 검증 오류가 발생한다.

긴 문서를 여러 번 나누어 처리하고 결과를 병합하는 기능은 후속 개발 과제다.

### 5.3 시간 관계 판단

실행사항의 `timing_relation`은 원문 인용문에 근거 표현이 있는지 확인하여 정규화한다.

명확한 근거가 없는 경우 `unknown`으로 변경한다.

관련 표현은 `ai/extraction_normalizer.py`의 `TIMING_EVIDENCE`에서 관리한다.

이 방식은 정규식 기반이므로 모든 자연어 표현을 완벽하게 처리하지 못할 수 있다. 실제 문서에서 발견되는 표현을 바탕으로 지속적인 보완이 필요하다.

### 5.4 날짜 후보 검증 정책

날짜 후보가 제공되는 경우 추출 날짜와 후보의 일치 여부를 검증한다.

날짜 후보가 없는 경우의 처리 방식은 `ai/extraction_validator.py`의 구현과 데이터 계약에 따라 결정된다.

날짜 후보가 존재하지 않는다는 이유만으로 날짜 정보가 올바르거나 잘못되었다고 단정할 수는 없다. 따라서 스키마 검증과 원문 근거 검증을 함께 수행해야 한다.

### 5.5 실제 공고문 검증

현재 기록된 API 호출 측정은 합성 문서 3개를 기준으로 한다.

실제 공고문은 표, 이미지, 여러 페이지에 걸친 일정, 상대적 마감일 등 복잡한 구조를 포함할 수 있으므로 추가 검증이 필요하다.

## 6. 보안 및 로그 관리

### 6.1 API 키 관리

- API 키는 `.env` 파일에 저장한다.
- API 키를 Python 소스코드에 직접 작성하지 않는다.
- `.env` 파일을 Git 저장소에 포함하지 않는다.
- API 키를 로그, 디버그 출력, 채팅, 이슈 또는 PR에 공개하지 않는다.

### 6.2 디버그 출력 관리

`GEMINI_DEBUG_DIR`은 단독으로 진단 파일을 생성하지 않는다. 합성 개발 또는 승인된 내부 평가 실행이 해당 범위를 명시할 때만 원시 응답과 결과를 저장할 수 있다.

이 저장소에는 원문 인용이나 민감한 값이 포함될 수 있으므로 일반 사용자 문서 처리에 사용하지 않는다. 분석 실행은 백엔드 소유 원본을 복사·수정하지 않고, 별도 AI 임시 산출물을 남기지 않는다. 운영 진단 저장소의 접근 권한, 암호화, 보존 기간 및 삭제 방식은 운영·백엔드 협의 사항으로 남긴다.

### 6.3 로그 관리

일반 실행 로그에는 API 호출 시간, 토큰 사용량, 예상 비용, 오류 코드 등 운영에 필요한 정보를 기록한다.

원문 전체, 모델 응답 전체, API 키 등 민감한 데이터는 일반 로그에 기록하지 않는 것을 원칙으로 한다.

다만 실제 오류 메시지와 예외 처리 경로에서 원문 일부가 노출되지 않는지는 최종 코드 검토 및 테스트를 통해 확인해야 한다.

### 6.4 Git 커밋 전 확인

PR을 생성하기 전에 다음 명령어로 변경 파일을 확인한다.

```powershell
git status --short
git diff --cached --stat
git diff --cached --check
```

API 키, `.env`, 디버그 출력 파일 및 개발용 백업 파일이 커밋 대상에 포함되지 않았는지 확인한다.


본 문서는 Gemini API 연동 모듈의 개발 및 테스트를 위한 실행 안내서이며, 실제 서비스 연동 전에는 백엔드와의 입출력 계약 및 실패 응답 계약을 최종 확인해야 한다.
