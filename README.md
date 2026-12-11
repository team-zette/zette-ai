# zette-ai
제때(Zette) AI — 공공문서 실행사항 추출·일정 관리 서비스


## AI 개발 환경 설정

### 1. Python 버전
- Python 3.12.1

### 2. 가상환경 생성

```powershell
python -m venv .venv
```

### 3. 가상환경 활성화 (Windows PowerShell)

```powershell
.\.venv\Scripts\Activate.ps1
```

### 4. 패키지 설치

```powershell
python -m pip install -r requirements.txt
```

기본 테스트 코드는 Python 표준 라이브러리를 사용하며, 평가 검증에는
`requirements.txt`의 `jsonschema` 패키지가 필요합니다.

### 5. 환경변수 설정

`.env.example`을 복사하여 `.env` 파일을 생성합니다.

```powershell
Copy-Item .env.example .env
```

실제 API 키는 `.env`에만 입력합니다.

### 6. 테스트 실행

```powershell
python main.py
```

정상 실행 시 `status: success`가 포함된 JSON이 출력됩니다.

## macOS 환경 설정

기존 Windows PowerShell 절차와 동일한 프로젝트 루트에서 실행합니다.

```bash
python3 --version
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
python main.py
```

## 평가 기능

`evaluation/`은 JSON Schema v1.0.0, 공개 합성 예시, 공통 검증 코드와
비공개 실제 데이터셋용 검증기를 관리합니다. 데이터 배치와 공개·비공개
정책은 [`evaluation/README.md`](evaluation/README.md)를 참고하세요.

공개 합성 예시는 원본 문서 없이 검증할 수 있습니다.

```bash
python evaluation/validators/validate_examples.py
```

기존 13건·325기록을 보존하고 승인 정정·제외를 반영한 제한 파일럿의
품질 대상 318항목을 동결했습니다. 최초 실측과 감사 보고는 완료했으며,
문서 전체 확정과 평가 범위 승인은 구분합니다. 원본·라벨·상세 결과는 Git에서 제외합니다.
완료 범위는 [`task13_plan.md`](task13_plan.md), 후속 개선 계획은
[`task18_plan.md`](task18_plan.md)를 참고하세요.

```bash
python evaluation/validators/validate_dataset.py --allow-expansion
```

## AI 모듈 계약

백엔드와 AI 모듈의 책임 경계, 동기·비동기 연동안, 후속 협의 항목은
[`docs/ai_module_contract.md`](docs/ai_module_contract.md)에 정리되어 있습니다.
성공 결과의 상세 구조와 예시는
[`docs/success_result_contract.md`](docs/success_result_contract.md)를 참고하세요.
실패 오류군, 재시도·재업로드 신호와 예시는
[`docs/failure_result_contract.md`](docs/failure_result_contract.md)를 참고하세요.
확정된 계약 인덱스와 검증 결과는
[`docs/contract_v0.1.md`](docs/contract_v0.1.md)에 정리되어 있습니다.

Gemini 문맥 판단용 핵심 지침과 입력·출력 책임 경계는
[`docs/extraction_prompt.md`](docs/extraction_prompt.md)의 프롬프트 v1에
정리되어 있습니다. 합성 예상 응답 3건의 오프라인 정합성 점검 결과와 실제 호출
검증 항목도 포함합니다. 최초 제한 Gemini 실측·검토는 완료했으며, 개선 후 전체 회귀와 통합 검증은 태스크 19에서 수행합니다.
여섯 핵심 필드의 규칙 처리·Gemini 문맥 판단·공동 확인 책임과 근거·검토 신호는
같은 문서의 [필드별 처리 분기표](docs/extraction_prompt.md#필드별-규칙gemini-처리-분기표)에 정리되어 있습니다.
문단 문자열에서 날짜·기간 후보를 추출하는 [규칙 PoC와 합성 63사례 시험 결과](docs/extraction_prompt.md#날짜기간-규칙-추출-poc)도 확인할 수 있습니다.
후보 누락·원문 충돌·출력 검증 실패의 구분과 후속 미결 질문은
[충돌·누락 처리 및 결과 결합 전달 사항](docs/extraction_prompt.md#충돌누락-처리-기준과-결과-결합-전달-사항)에 정리했습니다.
실행 방법은 다음과 같습니다.

```bash
.venv/bin/python -m unittest discover -s tests -p 'test_date_rules.py' -v
```

### 규칙·Gemini 결합과 합성 재생

결정론적 결합 정책, 내부 추적, 전처리 경계와 버전은
[`docs/extraction_combination.md`](docs/extraction_combination.md)에 정리되어 있습니다.
외부 호출 없는 A/B/C 합성 기능 재생은 다음 명령을 사용합니다.

```bash
.venv/bin/python -m ai.evaluate_extraction replay all --preprocessing both --output /tmp/zette-replay-both.json
```

이 명령은 `FIXTURE_REPLAY`이며 실제 Gemini 호출이나 성능 측정이 아닙니다. 실제
결합 호출은 별도 `LiveGeminiProvider` 경로로 분리되어 운영 토큰 계측·예산,
모델 ID와 전체 deadline을 요구합니다. 실제 호출·백엔드 통합·운영 성능은 아직
검증하지 않았습니다.

### 7. 주요 파일
## 문서 구조·텍스트 정제·분할

파싱/OCR 결과를 원문 구조 → 정제 뷰·원문 매핑 → 청크로 연결하는 내부 설계입니다.
각 단계의 규칙과 합성 예시는 다음 문서에서 확인할 수 있습니다.

| 책임 | 기술 문서 | 합성 예시 |
|---|---|---|
| 원문 구조·페이지·문단·표·셀과 위치 보존 | [공통 문서 구조](docs/common_document_structure.md) | [형식별 입출력](docs/examples/common_documents/) |
| 텍스트 정제·정제본에서 원문 근거 복원 | [텍스트 정제·원문 매핑](docs/text_cleaning_and_source_mapping.md) | [정제·복원 예시](docs/examples/text_cleaning_examples.json) |
| 문장·문단·표 경계를 보존하는 청크와 문맥 참조 | [문서 분할 기준](docs/document_chunking_rules.md) | [분할 전후 예시](docs/examples/document_chunking_examples.json) |

파서 출력의 공통 구조 변환은 `preprocessing.build_common_document()`로 사용할 수 있습니다.
정제·매핑·원문 복원은 `preprocessing.preprocess_document()`로 연결합니다.
검수된 반복 머리말·꼬리말은 `preprocessing.select_model_input()`으로 입력에서 제외합니다.
분할·청크 원문 복원은 `preprocessing.chunk_document()`와 `recover_chunk()`로 제공합니다.
실제 대표 문서의 보존·복원 비교 결과와 재현 명령은
[평가 README](evaluation/README.md#전처리-전후-비교)에 있습니다. 모델 성능 검증은 후속 작업입니다. 청크 크기와 겹침 범위는
실제 파서/OCR 출력·모델 입력 예산을 확인한 뒤 결정합니다. 설계와 검증의 공통
범위·임시 데이터 수명은 [공통 정책](docs/common_document_structure.md#shared-policies)을 따릅니다.

아래 검증기는 책임별 합성 정상·오류 사례를 검사합니다. 구조 검증기의 fixture
로더를 정제·분할 검증기가 공유하고, 정제 검증기의 원문 복원 함수를 분할 검증기가
재사용합니다. 검증기를 import하면 파일 읽기나 CLI 실행 없이 이 함수들만 사용할 수 있습니다.

```bash
python docs/validators/validate_common_document_examples.py
python docs/validators/validate_text_cleaning_examples.py
python docs/validators/validate_document_chunking_examples.py
```

## 주요 파일

- `main.py`: 테스트 실행 코드
- `samples/sample.txt`: 가상 테스트 문서
- `requirements.txt`: Python 패키지 목록
- `.env.example`: 환경변수 예시
- `evaluation/`: 문서 정보 추출 평가 스키마와 검증 도구
- `docs/ai_module_contract.md`: AI 모듈 입출력 범위와 책임 경계 초안
- `docs/success_result_contract.md`: 성공 결과·근거·실행 메타데이터 계약
- `docs/failure_result_contract.md`: 실패·오류·예외와 후속 판단 신호 계약
- `docs/contract_v0.1.md`: 입출력 계약 `v0.1` 인덱스와 최종 검증 결과

## 문서 파싱 및 OCR 모듈

PDF, 이미지, DOCX, HWP 문서에서 텍스트와 원문 위치 정보를 추출하는 기본 모듈입니다.

### 지원 파일 형식

| 파일 형식 | 처리 방식 |
|---|---|
| PDF | PyMuPDF, 스캔 페이지는 Tesseract OCR |
| PNG/JPG/JPEG | Tesseract OCR |
| DOCX | python-docx |
| HWP 5.x | olefile 기반 본문 추출 |
| HWPX | 현재 미지원 |

### 설치 방법

Python 3.12 환경에서 다음 명령어를 실행합니다.

```powershell
python -m pip install -r requirements.txt
```

이미지 및 스캔 PDF 분석을 위해 Tesseract OCR 프로그램을 별도로 설치해야 합니다.

한국어(`kor`)와 영어(`eng`) 언어 데이터도 필요합니다.

Tesseract 실행 파일은 다음 순서로 탐색합니다.

1. `TESSERACT_CMD` 환경변수
2. 시스템 `PATH`
3. Windows 기본 설치 경로

Windows에서 별도 경로를 사용하는 경우 PowerShell에서 다음과 같이 지정할 수 있습니다.

```powershell
$env:TESSERACT_CMD = "C:\Program Files\Tesseract-OCR\tesseract.exe"
```

### 실행 예시

프로젝트 루트에서 실행합니다.

```powershell
python -c "from parser.document_parser import parse_document; print(parse_document('samples/test.pdf'))"
```

테스트 파일은 로컬에 별도로 준비해야 합니다.

### 현재 한계

- OCR 결과의 띄어쓰기 및 문장 정확도는 문서 품질에 따라 달라질 수 있습니다.
- HWP의 표·특수 구조 및 텍스트 누락 여부는 추가 검증이 필요합니다.
- 현재 파서 응답은 내부 테스트용이며, 최종 AI 성공·실패 JSON 계약과의 통합은 후속 작업입니다.

자세한 구현 현황과 테스트 결과는 `docs/document_parsing_ocr.md`를 참고합니다.

### 공통 문서 구조 변환

```python
from parser.document_parser import parse_document
from preprocessing import build_common_document

document = build_common_document(parse_document("samples/test.pdf"))
```

기존 파서 응답은 유지하며 PDF·이미지 좌표계와 DOCX 구조 메타데이터를 추가합니다.
실패는 기존 응답 그대로 전달하고, 성공은 원문·부모 관계·확인된 위치를 보존한
내부 객체를 반환합니다. [형식별 규칙](docs/common_document_structure.md#8-실행용-파서-연동)과
[합성 입출력](docs/examples/parser_document_structures.json)을 참고하세요.

```bash
python -m pip install pytest
python -m pytest -q
```

### 텍스트 정제와 원문 복원

```python
from preprocessing import preprocess_document, recover_source

result = preprocess_document(parsed, document_id="unique-attempt/document")
# result["views"]의 complete 매핑에서 선택한 범위를 원문에 연결합니다.
# recover_source(result, document_id=result["document_id"],
#                element_id=element_id, cleaned_range={"start": start, "end": end})
```

기본값은 줄바꿈·NFC만 정규화하며 정렬 공백을 보존합니다. 일반 문장임을 검수한
요소만 `prose_contexts={element_id: "검수 근거"}`로 지정합니다. 손상 매핑은 보존 원문에서
재구성하며, 연결할 수 없는 뷰는 분할·추출에 사용하지 않습니다.
[정제·복원 API와 검증](docs/text_cleaning_and_source_mapping.md#8-실행용-정제복원-api)을 참고하세요.

검수된 템플릿의 전체 문구가 상·하단의 서로 다른 원본 페이지 두 개 이상에서 확인될 때만
입력에서 제외합니다. 원문·정제 뷰·매핑은 유지합니다.
[입력 선택 규칙과 API](docs/text_cleaning_and_source_mapping.md#10-검수된-반복-머리말꼬리말의-입력-제외)를 참고하세요.

### 청크 생성과 원문 복원

`chunk_document(cleaned, budget=..., measure=..., template=..., annotations=..., contexts=...)`는
검수된 경계와 호출자 예산으로 분할하고 안전하게 나눌 수 없는 범위를 보류합니다.
예산 미확정 상태는 모델 호출 준비 완료가 아닙니다. `recover_chunk()`는 원본 요소·범위로
돌아가며 합성 구분자를 근거로 사용하지 않습니다.
[분할 API·주석·계측 규칙](docs/document_chunking_rules.md#8-실행용-청크-api)을 참고하세요.
## Gemini AI 정보 추출 모듈

전처리된 문서에서 Gemini API를 이용해 신청 자격, 기간, 마감일, 필수 서류, 신청 방법, 실행사항을 추출합니다.

### 실행 방법

프로젝트 루트에서 가상환경을 활성화하고 패키지를 설치합니다.

```powershell
python -m pip install -r requirements.txt
```

`.env.example`을 복사해 `.env` 파일을 생성하고 Gemini API 키를 입력합니다. 실제 API 키는 Git에 올리지 않습니다.

### Gemini 추출 실행

```powershell
python -m ai.gemini_extractor multiple_schedules
python -m ai.gemini_extractor conflicting_deadlines
python -m ai.gemini_extractor missing_information
```

실행 시 Gemini API가 호출되며, 결과는 `debug_outputs/`에 저장됩니다.

### 오프라인 테스트 (API 호출 없음)

```powershell
python -m ai.test_extraction_normalizer
python -m ai.test_grounding
python -m ai.test_api_errors
```

### 추출 품질 평가

Gemini 추출에 성공해 저장된 JSON을 정답 데이터와 비교합니다.

```powershell
python -m ai.evaluate_extraction multiple_schedules
python -m ai.evaluate_extraction conflicting_deadlines
python -m ai.evaluate_extraction missing_information
```

### 테스트 현황

- 합성 문서 3개에서 JSON 구조 및 원문 근거 검증 통과
- API 서버 오류, 시간초과, 사용량 초과 모의 테스트 통과
- 충돌 날짜 판단, 상대적 마감일 및 필수 서류 추출에 개선 필요
- 실제 공고문에 대한 추가 검증 필요

### 주요 파일

- `ai/gemini_extractor.py`: Gemini API 호출 및 정보 추출
- `ai/extraction_normalizer.py`: 추출 결과 정규화
- `ai/extraction_validator.py`: 원문 근거 및 날짜 일관성 검증
- `ai/evaluate_extraction.py`: 추출 결과 평가
- `ai/test_api_errors.py`: API 오류 처리 모의 테스트
