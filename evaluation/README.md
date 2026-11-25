# Evaluation

Zette AI의 문서 정보 추출 결과를 검증하기 위한 평가 데이터셋과 도구를 관리합니다.

## 데이터셋 현황

| 구분 | 학교 | 청년 | 기업 | 합계 |
|---|---:|---:|---:|---:|
| PDF | 1 | 1 | 1 | 3 |
| DOCX | 1 | 1 | 1 | 3 |
| HWP | 1 | 1 | 1 | 3 |
| 이미지 | 1 | 1 | 1 | 3 |
| 합계 | 4 | 4 | 4 | 12 |

- 정답 라벨: 총 309개 항목
- JSON Schema: v1.0.0
- 핵심 필드: 신청 자격, 기간, 최종 마감일, 제출서류, 신청 방법, 필수 행동

## 디렉터리 구조

| 디렉터리 | 용도 |
|---|---|
| `documents/` | 공개 등록표와 비공개 `originals/` 원본 관리 |
| `schemas/` | 정답표 JSON Schema와 작성 지침 |
| `labels/` | 공개 항목 통계와 비공개 `ground_truth/` 정답 라벨 관리 |
| `examples/` | 공개 가능한 합성 예시 |
| `validators/` | 정답표의 구조·의미·무결성 검사 |
| `scripts/` | 공개 안전성 검사를 통과한 범용 도구와 비공개 생성 코드 관리 |
| `evidence_text/` | 원문에서 추출한 근거 텍스트 |
| `validation_baselines/` | 비공개 V1 재생 기준선(원시 모델 응답·결합 전 결과·추적 자료) |
| `labels/validation/` | 비공개 원문 기준 기대 검증 라벨과 동결 매니페스트 |
| `validation_reports/` | 비공개 V1/V2 효과 측정 결과 |

## 데이터 관리 정책

공개 GitHub에는 평가 코드, 스키마, 문서 등록표, 통계 및 공개 가능한 합성 예시만 포함합니다.

외부 기관 원본 문서, 실제 정답 라벨, 원문 추출 텍스트는 Git에서 제외하고 접근 권한이 제한된 별도 저장 공간에 관리합니다.

V1/V2 검증에는 기존 정답표와 별도로 원문 기준 기대 검증 라벨을 사용합니다. 실제
기준선은 모델 ID·실행 설정·프롬프트·전처리·규칙 버전, 원시 모델 응답, 검증 전
결합 결과, 원문 복원·날짜 후보·결합 추적을 보존하며 각 파일의 SHA-256으로
동결합니다. 이 자산은 `validation_baselines/`, `labels/validation/`,
`validation_reports/`에만 두고 Git에 추가하지 않습니다. 원본은 백엔드 소유 저장소에
계속 보존하며 기준선 도구는 원본을 복사하지 않습니다. 실제 사용자 업로드 문서는
평가 기준선·라벨·보고서 자산으로 사용할 수 없습니다.

기준선·라벨 기록 도구는 디렉터리 이름만 검사하지 않고 프로젝트의
`evaluation/validation_baselines/`와 `evaluation/labels/validation/` 실제 경로를
검사한다. 같은 이름의 외부 디렉터리, 경로 순회, 심볼릭 링크와 기존 묶음·동결
매니페스트 덮어쓰기는 거부한다. `.gitignore`는 신규 추가를 막는 보조 경계일 뿐이며,
실행 전후 `git ls-files`로 이미 추적 중인 비공개 자산이 없는지도 별도로 확인한다.

저장 승인 주체, 저장소 암호화, 파일시스템 접근 권한과 보존 기간은 아직 운영 합의가
필요하다. 현재 코드의 경로·무결성 검증이 이 정책을 대신하거나 충족 완료를 뜻하지
않는다.

`examples/validation_scenarios.json`은 위 동결·검증 동작을 재현하는 공개 합성
라벨입니다. 실제 문서·원시 모델 응답·성능 수치를 포함하지 않습니다.

## 검증 효과 측정

`validation_effect.py`는 모델 성능이 아니라 검증 판정과 서비스 결과 손실을
분리해 M1–M6을 계산합니다. M1은 비지원 값 탐지, M2는 정상 항목의 기대 판정과
다른 오검출, M3은 V1/V2 성공 문서에서의 값 손실, M4는 V2 문서 거부로 인한 값
손실, M5는 날짜 충돌 판정, M6은 검토 필요 판정입니다. M5·M6은 각각 정밀도와
재현율을 별도로 기록하고 분모가 0이면 `not_applicable`으로 남깁니다.

V2 문서가 `success`인데 V1에서 존재한 필수 항목이 완전히 누락되면 성공 계약을
완화하지 않고 `outcome_contract_integrity.violations`에 계약 위반으로 남깁니다.
동시에 그 V1 지원 값은 M3의 `missing_item` 손실로 한 번만 집계합니다. 값 상태가
`not_found`, `insufficient_evidence`, `unverified`로 명시된 손실과 누락을
`loss_breakdown`에서 구분하며, V2 문서 전체 실패는 M3가 아니라 M4에만 집계합니다.
항목 자체가 없는 경우 M1·M2·M5·M6에는 관측 판정을 임의 생성하지 않고 제외 수를
기록합니다.

합성 시나리오는 계약·기대 동작을 검증하는 데만 사용합니다. 실제 측정은 V2 실행
전에 동결된 원문 기준 라벨과 V1 기준선의 SHA-256을 검증하고, 측정 시에도 다시
검증합니다. 실제 보고서는 문서별 원문 SHA-256, V1 기준선 매니페스트 해시, V1/V2
상태와 문서 단위 제외 사유를 함께 기록합니다. 실제 12개 기준선과 라벨이 없는
환경에서는 합성 검증만 실행하며 성능 측정 완료로 표시하지 않습니다.

`examples/synthetic_example.json`과 `examples/synthetic_notice.txt`는 가상의
기관·사업만으로 작성한 공개 검증용 데이터입니다. 실제 정답표 309개 항목을
대체하거나 실제 문서의 내용을 재현하지 않습니다. 기존
`edge_case_examples.json`도 스키마 특수 상태를 보여 주는 합성 데이터입니다.

`examples/extraction_prompt_examples.json`은 프롬프트 검토를 위한 합성 입력과
수작업 예상 응답 3건입니다. 전체 문단·원문 위치·수작업 날짜 후보를 함께 포함하며,
실제 Gemini 호출이나 규칙 추출기의 결과가 아닙니다. 사용 방법과 사례별 확인 사항은
[`프롬프트 문서`](../docs/extraction_prompt.md#합성-입력과-예상-응답)를 참고하세요.
공개 예시 검증 명령은 이 파일의 예상 응답 구조·의미 규칙·인용 위치·날짜 후보
대응도 검사합니다. 입력용 예시 형식은 운영 공통 문서 구조를 확정하지 않습니다.
`python docs/validators/validate_contract_examples.py`는 예상 응답을 기존 합성
메타데이터의 동기·비동기 성공 봉투 6건에 넣어 계약 연결을 검사합니다.
실제 파일이나 모델 호출을 실행하거나 측정한 결과가 아닙니다.

`examples/date_rule_examples.json`은 날짜 규칙 PoC용 공개 합성 표현 63건(기존 60건·괄호형 외국 시간대 3건)과
수작업 예상 후보다. 기존 프롬프트의 수작업 날짜 후보와 구분하며 실제
평가 문서·Gemini 응답은 포함하지 않는다. 원문·실행 결과·미지원 범위는
[규칙 PoC 문서](../docs/extraction_prompt.md#날짜기간-규칙-추출-poc)에 기록한다.
아래 테스트로 추출값·원문 문자 범위·기존 날짜 스키마와 의미 규칙을 확인한다.
이 fixture는 기존 `validate_examples.py`의 검사 대상에 자동 포함되지 않는다.

```bash
.venv/bin/python -m unittest discover -s tests -p 'test_date_rules.py' -v
```

## A/B/C 합성 기능 재생

`RULE_ONLY`, `GEMINI_ONLY`, `HYBRID` 세 경로를 같은 공개 합성 문서 3건에서
재생할 수 있다. A는 실제 규칙 후보, B는 합성 Gemini 응답의 검증 결과, C는 실제
결합 함수의 결과다. A와 B는 운영 성공 응답이 아니며 C만 별도 어댑터에서 기존 성공
계약을 검증한다.

```bash
.venv/bin/python -m ai.evaluate_extraction replay all --preprocessing on --output /tmp/zette-replay-on.json
.venv/bin/python -m ai.evaluate_extraction replay all --preprocessing off --output /tmp/zette-replay-off.json
.venv/bin/python -m ai.evaluate_extraction replay all --preprocessing both --output /tmp/zette-replay-both.json
```

`both`는 C 경로의 전처리 ON/OFF 입력 경계를 추가로 비교한다. 비교 범위는 설정과
버전, 선택 텍스트, 문서 완전성, 원문 위치, 날짜 후보 값·근거·청크 중복 정보다.
결합 결과의 우열, 정확도, 토큰, 지연, 비용은 비교하지 않는다.

모든 출력은 공개 합성 데이터의 `FIXTURE_REPLAY`이며 `synthetic=true`,
`measurement_status=not_measured`, `performance_evaluation=false`로 표시된다. API 키와
네트워크를 사용하지 않는다. 영속 대표 fixture는
[`pipeline_comparison_examples.json`](examples/pipeline_comparison_examples.json),
공통 스키마는 [`pipeline_comparison.schema.json`](schemas/pipeline_comparison.schema.json),
정책과 실호출 경계는 [결합 문서](../docs/extraction_combination.md)를 참고한다.

`LIVE_GEMINI`는 별도 provider의 실제 네트워크 경로다. 운영 토큰 계측기·예산,
모델 ID와 전체 deadline이 모두 필요하며 위 replay 명령으로 실행되지 않는다. 실제
Gemini 호출, 백엔드 봉투 연동과 성능 평가는 현재 검증 범위가 아니다.

실제 정답 내용을 하드코딩한 `scripts/build_labels.py`와 실제 Y01 정답 예시는
로컬에 보존하되 Git 공개 대상에서 제외합니다. 파일별 판단과 조치는
[`PUBLIC_SAFETY_REVIEW.md`](PUBLIC_SAFETY_REVIEW.md)에 기록합니다.

실제 평가 데이터는 내부 공유본의 동일한 버전을 사용하며, 원본 SHA-256과 등록표·정답표의 참조 일치 여부를 검사합니다.

## 환경 설정

프로젝트 루트에서 의존성을 설치합니다.

```bash
pip install -r requirements.txt
```

기본 `requirements.txt`는 공개/비공개 검증기에 필요한 의존성만 설치합니다.
비공개 원문에서 근거 텍스트를 다시 추출할 때는 파일 형식에 따라
`pdfplumber`, `python-docx`, `Pillow`, `olefile`을 별도로 설치해야 합니다.

## 검증 실행

공개용 합성 예시 검증:

```bash
python evaluation/validators/validate_examples.py
```

실제 데이터셋 검증:

```bash
python evaluation/validators/validate_dataset.py
```

실제 데이터셋 검증은 비공개 원본 문서를 `documents/originals/`, 정답 라벨을
`labels/ground_truth/`에 배치한 후 실행해야 합니다. 파일이 없거나 12건보다
적으면 검증기는 성공으로 처리하지 않고 필요한 데이터가 누락되었다고 종료합니다.

## 평가 활용

정답 라벨은 AI 추출 결과를 평가하기 위한 기준 데이터입니다.

Gemini 단독, 규칙 기반 처리, 전체 파이프라인 등의 추출 결과와 비교할 수 있도록 관리합니다.

현재 완료된 범위는 초기 평가 데이터셋 구축과 검증이며, AI 추출 성능의 실측 평가 결과는 포함하지 않습니다.

## 전처리 전후 비교

프로젝트 루트에서 파서 의존성·pytest와 Tesseract `kor+eng`를 준비하고 실행합니다.
비공개 원본은 기존 `documents/originals/`에 있어야 합니다. 누락·해시 불일치·검증
실패는 비정상 종료하며 원문이나 예외 메시지는 출력하지 않습니다.

```bash
python evaluation/validators/validate_preprocessing.py
python -m pytest -q
python evaluation/validators/validate_examples.py
python evaluation/validators/validate_dataset.py
python docs/validators/validate_common_document_examples.py
python docs/validators/validate_text_cleaning_examples.py
python docs/validators/validate_document_chunking_examples.py
python docs/validators/validate_contract_examples.py
python docs/validators/validate_failure_examples.py
```

검증기는 등록표의 SHA-256을 확인하고 문서별로 한 번 파싱합니다. 같은 출력에서
공통 구조 변환, 기본 CRLF·NFC 정제, 제외 off/on, 청크 생성과 원문 복원을 검사합니다.
파서 입력의 페이지·좌표, DOCX 계층·격자·문단·표·셀, HWP 절·문단 번호를
공통 구조와 직접 대조합니다. 원본 요소 문자열·ID·부모 관계·위치를 보존하고 입력 객체를 변경하지 않는지,
본문·보류 범위의 누락·중복, 전체 직렬화 크기, 합성 구분자의 인용 거부도 검사합니다.
기준 문자 수는 파서의 **원문 요소 문자열 합계**이며 DOCX의 기존 평탄화 문자열에
붙인 구분자는 포함하지 않습니다. 구조 컨테이너의 `null` 텍스트도 합계에서 제외합니다.

예산은 `2000`, 계측 함수는 Python `len`(Unicode 코드 포인트)인 **검증용 설정**입니다.
운영 모델 토큰·일반 본문 겹침·처리량 기준이 아닙니다. 문장 경계나 반복 문맥을
추정해 주입하지 않으며, 안전한 경계가 없는 초과 구간은 이유·원문 위치와 함께 보류합니다.
실제 문서의 무의미 반복 문구를 승인한 템플릿은 이번 비교에 없으므로 제외 off/on은
같은 결과입니다. 반복 머리말이 없다고 판정한 것은 아닙니다. 제외 양성 검증은
`tests/test_input_selection.py`의 합성 다중 페이지 PDF와 공개 합성 예시에서 수행합니다.

### 실제 실행 결과 (2026-11-12)

Python 3.12.16, PyMuPDF 2.1, python-docx 1.2.0, Pillow 12.3.0,
pytesseract 0.3.13, olefile 0.47, pytest 9.2.0, Tesseract `kor`·`eng` 환경.
모두 같은 공통 구조 버전 `0.1.0`을 사용했습니다.

| ID | 형식 | 원본 요소 수 전→후 | 원문→정제 문자 | 청크 직렬화 문자 | 청크 / 본문 조각 | 제외 / 보류 | 원문·위치 복원 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| S01 | PDF | 465→465 | 14124→14124 | 14124 | 465 / 465 | 0 / 0 | 465/465 통과 |
| Y02 | DOCX | 587→587 | 3809→3809 | 4038 | 51 / 232 | 0 / 0 | 232/232 통과 |
| B04 | 이미지 | 60→60 | 158→158 | 158 | 60 / 60 | 0 / 0 | 60/60 통과 |
| S03 | HWP 별도 연동 | 33→33 | 632→632 | 632 | 33 / 33 | 0 / 0 | 33/33 통과 |

Y02는 표 13개·셀 240개·문단 334개의 계층(빈 요소 포함)을 유지하며, 직렬화에서
추가한 229자는 합성 구분자입니다. PDF는 확보된 페이지·영역, 이미지는 원본 pixel 영역,
DOCX는 문단·표·셀, HWP는 절·문단 위치로 복원했습니다. 실제 문서에서는 이번 예산의
초과 보류가 없었으며, 보류·빈 요소·깨진 문자·긴 문서 처리는 합성 회귀로 확인했습니다.
B04의 158자는 기존 OCR이 인식한 텍스트입니다. 이 검증은 인식 결과의 보존·위치
연결만 확인하며 OCR 누락·오인식, HWP의 미추출 구조, 실제 신청 정보 추출 정확도를
보장하지 않습니다. 모델이나 정답 라벨과의 품질 비교는 실행하지 않았습니다.

| ID | 파싱 초 | 구조 초 | 정제 초 | 제외 off 초 | 제외 on 초 | 청크(선택 재검증 포함) 초 |
| --- | --- | --- | --- | --- | --- | --- |
| S01 | 3.224629 | 0.001247 | 0.043843 | 0.025945 | 0.025782 | 0.035959 |
| Y02 | 0.033695 | 0.001140 | 0.018523 | 0.013115 | 0.013161 | 0.017796 |
| B04 | 3.313310 | 0.000105 | 0.001669 | 0.001492 | 0.001332 | 0.001777 |
| S03 | 0.002282 | 0.000091 | 0.002031 | 0.001311 | 0.001238 | 0.001425 |

시간은 `perf_counter`로 한 회차 실측한 값이며 검증·복원 시간은 제외했습니다.
주입한 `len` 계측값은 시간이 아닙니다. 위 시간은 모델 지연이나 성능 개선의 근거로
사용하지 않으며 실행 환경·동시 작업에 따라 달라집니다.

공개 합성 입력·예상 출력은 기존 [파서 구조 예시](../docs/examples/parser_document_structures.json),
[정제 예시](../docs/examples/text_cleaning_examples.json),
[분할 예시](../docs/examples/document_chunking_examples.json)의 실행용 사례를 재사용합니다.
전체 pytest 218건(건너뜀 0, 기존 SWIG 경고 5개), 공개 검증기 6개,
비공개 데이터셋 12문서·309항목 정합성 검증이 통과했습니다.
현재 브랜치에는 Gemini 실행 모듈이 없으므로 모델 호출 회귀는 대상이 없습니다.
프롬프트 합성 예상 응답·성공/실패 계약의 오프라인 검증은 공개 검증기에 포함됩니다.
